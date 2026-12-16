"""
Motet - Tenant Valkey seat tests (the platform side)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A tenant's own Valkey seen from the platform: one stable seat id per
    tenant, an ensure that starts it with its password and returns where
    the gateway reaches it (and raises when the host refuses), a deploy's
    roll that leaves it alone, a memory file kept for its own TTL, and a
    Docker seat backend that refuses to start one.

Dependencies:
    - motet.core.distributed.seats.tenant: ensure / park / discard_tenant_valkey_seat, holds_memory_file
    - motet.core.distributed.seats.roll: roll_status
    - motet.core.distributed.tenant_idle: memory_ttl_seconds
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore

Usage:
    pytest tests/unit/distributed/test_tenant_valkey_seats.py -q

Notes:
    - The lifecycle backend is a recording fake; the seat lock is the
      in-memory one the tests below patch in.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.distributed import tenant_idle
from motet.core.distributed.seats import roll
from motet.core.distributed.seats import tenant as tenant_mod
from motet.core.distributed.seats.backends import SeatStart
from motet.core.distributed.seats.registry import (
    STATE_HIBERNATED, MemorySeatStore, SeatHost, SeatRegistry, set_seat_registry,
)
from motet.core.distributed.seats.roles import VALKEY_SEAT_ROLE, valkey_seat_id

pytestmark = pytest.mark.unit


@pytest.fixture
def registry() -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    reg.upsert_host(SeatHost(host_id="h1", agent_url="http://h1:9400"))
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


class _Backend:
    def __init__(self, answer: Dict[str, Any]) -> None:
        self.answer = answer
        self.starts: List[SeatStart] = []

    def start_seat(self, start: SeatStart) -> Dict[str, Any]:
        self.starts.append(start)
        return dict(self.answer)


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> _Backend:
    fake = _Backend({"success": True, "snapshot_id": "valkey.small-1", "service": {"host": "10.77.6.2", "port": 6379}})
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service",
                        lambda: SimpleNamespace(_backend=fake))

    class _Lock:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        def __enter__(self) -> "_Lock":
            return self

        def __exit__(self, *_exc: Any) -> None:
            return None

    monkeypatch.setattr(tenant_mod, "_TenantSeatLock", _Lock)
    return fake


def test_a_tenant_has_one_valkey_seat_by_a_stable_id() -> None:
    assert valkey_seat_id("acme") == valkey_seat_id("acme") != valkey_seat_id("globex")
    assert valkey_seat_id("acme").startswith("valkey_")


def test_the_ensure_starts_it_with_its_password_on_its_own_volume_and_says_where_it_is(backend: _Backend) -> None:
    answer = tenant_mod.ensure_tenant_valkey_seat(tenant_id="acme", password="pw")
    start = backend.starts[0]
    seat_id = valkey_seat_id("acme")
    assert (start.role, start.seat_id, start.tenant_id) == (VALKEY_SEAT_ROLE, seat_id, "acme")
    assert start.options == {"volume_id": seat_id, "size_class": "small", "valkey_password": "pw"}
    assert answer == {"tenant_id": "acme", "seat_id": seat_id, "service": {"host": "10.77.6.2", "port": 6379},
                      "snapshot_id": "valkey.small-1", "note": "started"}
    backend.answer = {"success": False, "error": "no valkey.small golden"}
    with pytest.raises(RuntimeError, match="no valkey.small golden"):
        tenant_mod.ensure_tenant_valkey_seat(tenant_id="acme", password="pw")


def test_a_deploys_roll_leaves_a_tenant_valkey_alone(registry: SeatRegistry) -> None:
    """A host names one stale only when its valkey-bundle pin moved: that upgrade is not the deploy's roll."""
    seat_id = valkey_seat_id("acme")
    registry.record_start(seat_id, role=VALKEY_SEAT_ROLE, tenant_id="acme", host_id="h1")
    registry.record_start("core_a", role="worker", tenant_id="acme", host_id="h1")
    registry.record_observation("h1", {"running_seat_ids": [seat_id, "core_a"], "stale_seat_ids": [seat_id, "core_a"],
                                       "observed_at": time.time(), "stale_goldens": []})
    assert [s["seat_id"] for s in roll.roll_status()["seats"]] == ["core_a"]


def test_a_parked_tenant_valkey_keeps_its_memory_file_for_its_own_ttl(
    registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat_id = valkey_seat_id("acme")
    registry.record_start(seat_id, role=VALKEY_SEAT_ROLE, tenant_id="acme", host_id="h1",
                          fields={"volume_id": seat_id, "size_class": "small"})
    registry.record_release(seat_id, "hibernated", snapshot_id=f"valkey-{seat_id}-1726400900")
    record = registry.get(seat_id)
    assert record.state == STATE_HIBERNATED and tenant_mod.holds_memory_file(record)
    monkeypatch.delenv("MOTET_VALKEY_MEMORY_TTL_S", raising=False)
    assert tenant_idle.memory_ttl_seconds(VALKEY_SEAT_ROLE) == 7 * 86400
    assert tenant_idle.memory_ttl_seconds("workspace") == 86400
    dropped: List[str] = []
    monkeypatch.setattr(tenant_idle, "drop_memory_file", lambda seat_id, tenant_id: dropped.append(seat_id) or {
        "success": True, "snapshot_id": "valkey.small-1"})
    assert tenant_idle.drop_memory_files(now=record.updated_at + 86400 + 1)["dropped"] == []  # a workspace's day: kept
    assert tenant_idle.drop_memory_files(now=record.updated_at + 7 * 86400 + 1)["dropped"] == [seat_id]


def test_a_docker_tenant_valkey_is_a_pinned_container_on_its_own_volume_and_tells_the_gateway(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import json

    import motet.core.distributed.seats.backends_docker as docker_mod
    from motet.core.distributed.seats.backends_docker import DockerSeatBackend

    seat_id = valkey_seat_id("acme")
    ran: List[List[str]] = []
    state = {"container": "", "running": False, "labels": {}}

    def _docker(args, timeout=0):
        ran.append(list(args))
        if args[:3] == ["docker", "run", "-d"]:
            state.update(container=f"motet-seat-{seat_id}", running=True,
                         labels={a.split("=", 1)[0]: a.split("=", 1)[1] for i, a in enumerate(args) if args[i - 1] == "--label"})
        if args[:2] == ["docker", "rm"]:
            state.update(container="", running=False)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    backend = DockerSeatBackend.__new__(DockerSeatBackend)
    recorded: List[Dict[str, Any]] = []
    monkeypatch.setattr(docker_mod, "_run_docker_cli", _docker)
    monkeypatch.setattr(docker_mod, "_wait_valkey_ready", lambda host, password: "")
    monkeypatch.setattr(docker_mod, "_docker_inspect", lambda name: {"Config": {"Labels": state["labels"]}})
    monkeypatch.setattr(docker_mod, "_valkey_handoff_dir", lambda: str(tmp_path))
    monkeypatch.setattr(DockerSeatBackend, "_get_seat_container", lambda self, sid: state["container"])
    monkeypatch.setattr(DockerSeatBackend, "_is_container_running", lambda self, name: state["running"])
    monkeypatch.setattr(DockerSeatBackend, "_registry_start", lambda self, sid, outcome, **kw: recorded.append(kw))
    start = SeatStart(role=VALKEY_SEAT_ROLE, seat_id=seat_id, tenant_id="acme",
                      options={"volume_id": seat_id, "valkey_password": "pw", "size_class": "small"})
    answer = DockerSeatBackend.start_seat(backend, start)
    assert answer["success"] and answer["service"] == {"host": f"motet-seat-{seat_id}", "port": 6379}
    run = next(a for a in ran if a[:3] == ["docker", "run", "-d"])
    assert run[run.index("--memory") + 1] == "512m" and f"{seat_id}:/data" in run
    assert run[run.index("--maxmemory") + 1] == str(int(512 * 1024 * 1024 * 0.6)) and "noeviction" in run
    assert json.loads((tmp_path / "acme.json").read_text()) == {"host": f"motet-seat-{seat_id}", "port": 6379, "password": "pw"}
    assert recorded[0]["fields"]["service_host"] == f"motet-seat-{seat_id}" and "pw" not in json.dumps(recorded)
    # A running one is kept; a step-up to another class re-mints it on the same volume.
    ran.clear()
    assert DockerSeatBackend.start_seat(backend, start)["note"] == "already_running" and ran == []
    bigger = SeatStart(role=VALKEY_SEAT_ROLE, seat_id=seat_id, tenant_id="acme",
                       options={"volume_id": seat_id, "valkey_password": "pw", "size_class": "medium"})
    DockerSeatBackend.start_seat(backend, bigger)
    assert ["docker", "rm", "-f", f"motet-seat-{seat_id}"] in ran
    assert next(a for a in ran if a[:3] == ["docker", "run", "-d"])[run.index("--memory") + 1] == "1024m"


def test_a_stopped_docker_tenant_valkey_sleeps_behind_its_gateway(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Quiesced first (busy keeps it up), its hand-off asleep with the password while its container is stopped."""
    import json

    import motet.core.distributed.seats.backends_docker as docker_mod
    from motet.core.distributed.seats.backends_docker import DockerSeatBackend
    from motet.core.valkey_gateway.handoff import write_handoff

    seat_id = valkey_seat_id("acme")
    said: List[str] = []
    answers = {"quiesce": {"ok": False, "error": "busy: 1 connection(s) in use"}}
    monkeypatch.setattr("motet.core.valkey_gateway.control.ask_gateway",
                        lambda path, op, tenant, force=False: said.append(op) or answers.get(op, {"ok": True}))
    monkeypatch.setattr(docker_mod, "_valkey_handoff_dir", lambda: str(tmp_path))
    monkeypatch.setenv("MOTET_LIFECYCLE_DOCKER_VALKEY_CONTROL_SOCKET", str(tmp_path / "control.sock"))
    monkeypatch.setenv("MOTET_LIFECYCLE_DOCKER_VALKEY_GATEWAY_URL", "redis://valkey-gateway:6390/1")
    parks: List[str] = []
    monkeypatch.setattr(DockerSeatBackend, "_stop_kept", lambda self, sid, tid: parks.append(sid) or {
        "success": True, "container": f"motet-seat-{sid}", "outcome": "stopped"})
    monkeypatch.setattr(DockerSeatBackend, "_get_seat_container", lambda self, sid: f"motet-seat-{sid}")
    record = SimpleNamespace(seat_id=seat_id, role="valkey", tenant_id="acme", state="running", fields={"volume_id": seat_id})
    monkeypatch.setattr(DockerSeatBackend, "_registry", lambda self: SimpleNamespace(get=lambda sid: record))
    write_handoff(str(tmp_path), "acme", host=f"motet-seat-{seat_id}", port=6379, password="pw")
    backend = DockerSeatBackend.__new__(DockerSeatBackend)
    assert backend.tenant_valkeys_sleep
    busy = backend.stop_seat(seat_id, tenant_id="acme")
    assert busy["outcome"] == "busy" and parks == [] and said == ["quiesce"]
    answers.clear()
    stopped = backend.stop_seat(seat_id, tenant_id="acme")
    assert stopped["success"] and stopped["outcome"] == "stopped" and parks == [seat_id] and said[1:] == ["quiesce", "asleep"]
    assert json.loads((tmp_path / "acme.json").read_text()) == {"state": "asleep", "password": "pw"}
    monkeypatch.delenv("MOTET_LIFECYCLE_DOCKER_VALKEY_CONTROL_SOCKET")
    assert not backend.tenant_valkeys_sleep


def test_a_docker_tenant_valkey_answers_the_gateway_the_platform_reaches_it_through(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the gateway named, the map's fleet URL goes there; without it nothing holds a stopped container's clients."""
    import motet.core.distributed.seats.backends_docker as docker_mod
    from motet.core.distributed.seats.backends_docker import DockerSeatBackend

    monkeypatch.setenv("MOTET_LIFECYCLE_DOCKER_VALKEY_GATEWAY_URL", "redis://valkey-gateway:6390/1")
    assert docker_mod._valkey_gateway() == {"host": "valkey-gateway", "port": 6390, "db": 1}
    backend = DockerSeatBackend.__new__(DockerSeatBackend)
    monkeypatch.setenv("MOTET_LIFECYCLE_DOCKER_VALKEY_CONTROL_SOCKET", "/run/motet-valkey-gateway/control.sock")
    assert backend.tenant_valkeys_sleep
    monkeypatch.delenv("MOTET_LIFECYCLE_DOCKER_VALKEY_GATEWAY_URL")
    assert docker_mod._valkey_gateway() is None and not backend.tenant_valkeys_sleep


def test_a_seat_record_names_no_manager_and_one_that_does_still_reads(registry: SeatRegistry) -> None:
    """A record's fields are what its start gave it; a stored record with a ``manager_id`` field loads and its lease verifies."""
    registry.record_start("core_a", role="worker", tenant_id="acme", host_id="h1")
    assert registry.get("core_a").fields == {}
    registry.record_start("core_blank", role="worker", tenant_id="", host_id="h1")
    registry.set_tenant("core_blank", "globex")
    assert registry.get("core_blank").fields == {} and registry.get("core_blank").tenant_id == "globex"
    registry.record_start("core_old", role="worker", tenant_id="acme", host_id="h1", fields={"manager_id": "mcp-tenant-acme"})
    session = registry.verify_lease(registry.issue_lease("core_old"))
    assert session is not None and (session.seat_id, session.tenant_id) == ("core_old", "acme")
    assert not hasattr(session, "manager_id")
