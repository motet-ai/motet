"""
Motet - Seat Backend Contract Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Every seat backend keeps the one contract: the three backends answer
    every method the protocol declares (``check_backend`` passes them, and
    refuses a stand-in that lacks one), each declares its capabilities, a
    method behind a capability a backend does not declare raises
    ``SeatBackendUnsupported`` naming it, and the selector checks the
    backend it builds. The role table agrees with the guest's roles, with
    the worker boot path's id prefixes and with Manage's labels, and a
    ``SeatStart`` is checked against its role's fields before any host is
    asked.

Dependencies:
    - motet.core.distributed.seats.backends: the protocol, ``Capability``, ``check_backend``
    - motet.core.distributed.seats.backends_docker / backends_firecracker / backends_fleet
    - motet.core.distributed.seats.roles: ``SEAT_ROLES``, ``SeatStart``
    - motet.core.seat.roles: the guest's table
    - motet.core.workers.worker_utils: ``ROLE_PREFIXES``

Usage:
    pytest tests/unit/distributed/test_seat_backend_contract.py -q

Notes:
    - No host is reached: the unsupported methods raise before any call.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from motet.core.distributed.seats import roles as platform_roles
from motet.core.distributed.seats.backends import (
    PROTOCOL_METHODS,
    Capability,
    SeatBackendUnsupported,
    SeatStart,
    check_backend,
    get_lifecycle_backend,
)
from motet.core.distributed.seats.backends_docker import DockerSeatBackend
from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend
from motet.core.distributed.seats.backends_fleet import FirecrackerSeatFleet
from motet.core.distributed.seats.registry import DEFAULT_HOST_ID, MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.seat import roles as guest_roles
from motet.core.workers.worker_utils import ROLE_PREFIXES

pytestmark = pytest.mark.unit

BACKENDS = {
    "docker": lambda: DockerSeatBackend(),
    "firecracker": lambda: FirecrackerSeatBackend("http://kvm:9400"),
    "fleet": lambda: FirecrackerSeatFleet(),
}


@pytest.mark.parametrize("name", sorted(BACKENDS))
def test_every_backend_answers_the_whole_protocol(name: str) -> None:
    backend = BACKENDS[name]()
    assert check_backend(backend) is backend
    for method in PROTOCOL_METHODS:
        assert callable(getattr(backend, method)), f"{name} lacks {method}"
    assert isinstance(backend.capabilities, frozenset) and all(isinstance(c, Capability) for c in backend.capabilities)


def test_a_stand_in_that_lacks_a_method_is_refused_by_name() -> None:
    with pytest.raises(TypeError, match="lacks .*hibernate_seat"):
        check_backend(SimpleNamespace(registry_host_id="h", registry_agent_url="", capabilities=frozenset()))


def test_the_selector_checks_what_it_builds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_BACKEND", "docker")
    assert isinstance(get_lifecycle_backend(), DockerSeatBackend)
    monkeypatch.setattr("motet.core.distributed.seats.backends.check_backend",
                        lambda backend: (_ for _ in ()).throw(TypeError("lacks x")))
    with pytest.raises(TypeError, match="lacks x"):
        get_lifecycle_backend()


def test_capabilities_say_what_each_backend_provides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(DockerSeatBackend, "tenant_valkeys_sleep", property(lambda self: False))
    assert DockerSeatBackend().capabilities == {Capability.HOST_OBSERVATION}
    monkeypatch.setattr(DockerSeatBackend, "tenant_valkeys_sleep", property(lambda self: True))
    assert DockerSeatBackend().seat_capabilities("valkey_acme") == {Capability.HOST_OBSERVATION, Capability.VALKEY_SLEEP}
    host = FirecrackerSeatBackend("http://kvm:9400").capabilities
    assert host == {Capability.HIBERNATE, Capability.HOST_OBSERVATION, Capability.SEAT_LOGS, Capability.BUNDLE_DISK,
                    Capability.VALKEY_SLEEP}
    assert FirecrackerSeatFleet().capabilities == host | {Capability.PLACE_BY_LOAD, Capability.MULTI_HOST}


@pytest.mark.parametrize("method,args,capability", [
    ("seat_log_tail", (["core_w1"],), Capability.SEAT_LOGS),
    ("build_bundle_disk", ("reg/x@sha256:1",), Capability.BUNDLE_DISK),
    ("backends", (), Capability.MULTI_HOST),
    ("move_tenant", ("acme",), Capability.MULTI_HOST),
    ("push_snapshot", ("tenant-acme-1",), Capability.MULTI_HOST),
])
def test_docker_names_the_capability_it_does_not_provide(method: str, args: tuple, capability: Capability) -> None:
    with pytest.raises(SeatBackendUnsupported, match=capability.value) as caught:
        getattr(DockerSeatBackend(), method)(*args)
    assert caught.value.capability is capability
    assert "Capability." + capability.name in str(caught.value)


def test_one_firecracker_host_is_not_a_fleet() -> None:
    backend = FirecrackerSeatBackend("http://kvm:9400")
    with pytest.raises(SeatBackendUnsupported, match="multi_host"):
        backend.backends()
    with pytest.raises(SeatBackendUnsupported, match="multi_host"):
        backend.move_tenant("acme")


def test_docker_has_no_shelf_and_cannot_hibernate() -> None:
    backend = DockerSeatBackend()
    assert backend.tenant_snapshot_id("acme") is None and not hasattr(backend, "manager_snapshot_id")
    assert backend.forget_tenant_snapshot("acme") is None
    with pytest.raises(SeatBackendUnsupported, match="hibernate"):
        backend.hibernate_seat("core_x", "acme")
    assert backend.seat_capabilities("core_x") == backend.capabilities


@pytest.mark.parametrize("role,seat_id,fields,outcome", [
    ("worker", "core_x", {}, "discarded"),
    ("bundle", "bundle_x", {}, "discarded"),
    ("workspace", "workspace_x", {"volume_id": "ws-acme-x", "image_stack": "py", "workspace_key": "k", "owner_seat_id": "core_w"},
     "stopped"),
    ("valkey", "valkey_x", {"volume_id": "valkey_x"}, "stopped"),
])
def test_a_docker_stop_keeps_only_a_seat_with_a_volume(monkeypatch: pytest.MonkeyPatch, role: str, seat_id: str,
                                                       fields: dict, outcome: str) -> None:
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        registry.record_start(seat_id, role=role, tenant_id="acme", host_id="docker-local", fields=fields)
        backend = DockerSeatBackend()
        monkeypatch.setattr(backend, "_get_seat_container", lambda sid: f"motet-seat-{sid}")
        monkeypatch.setattr(backend, "_paired_container", lambda container: None)
        monkeypatch.setattr(backend, "_withdraw_valkey_handoff", lambda sid: None)
        monkeypatch.setattr("motet.core.distributed.seats.backends_docker._valkey_control_socket", lambda: "")
        monkeypatch.setattr("motet.core.distributed.seats.backends_docker._run_docker_cli",
                            lambda args, timeout=0, **_: SimpleNamespace(returncode=0, stdout="", stderr=""))
        answer = backend.stop_seat(seat_id, tenant_id="acme")
        assert answer["success"] and answer["outcome"] == outcome
        record = registry.get(seat_id)
        if outcome == "stopped":
            assert record.state == "stopped" and record.snapshot_id == "" and record.fields["container"] == f"motet-seat-{seat_id}"
        else:
            assert record is None
    finally:
        set_seat_registry(None)


def test_a_docker_volume_seat_whose_container_is_gone_stays_stopped_for_its_discard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its volume is still there: dropping the record would leave the volume with nothing to find it by."""
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        registry.record_start("workspace_x", role="workspace", tenant_id="acme", host_id="docker-local",
                              fields={"volume_id": "ws-acme-x", "image_stack": "py", "workspace_key": "k", "owner_seat_id": "core_w"})
        registry.record_start("core_x", role="worker", tenant_id="acme", host_id="docker-local")
        backend = DockerSeatBackend()
        monkeypatch.setattr(backend, "_get_seat_container", lambda sid: None)
        monkeypatch.setattr(backend, "_withdraw_valkey_handoff", lambda sid: None)
        assert backend.stop_seat("workspace_x")["outcome"] == "stopped" and registry.get("workspace_x").state == "stopped"
        assert backend.stop_seat("workspace_x")["outcome"] == "stopped"  # already released: as it is
        assert backend.stop_seat("core_x")["outcome"] == "discarded" and registry.get("core_x") is None
    finally:
        set_seat_registry(None)


def test_a_docker_seat_whose_container_is_gone_still_stops_the_seats_it_owned(monkeypatch: pytest.MonkeyPatch) -> None:
    """A vanished seat's owned seats hold what it handed them: they go with it."""
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="docker-local")
        registry.record_start("workspace_x", role="workspace", tenant_id="acme", host_id="docker-local", owner="core_w1")
        backend = DockerSeatBackend()
        stopped = []
        monkeypatch.setattr(backend, "_get_seat_container", lambda sid: stopped.append(sid) and None)
        monkeypatch.setattr(backend, "_withdraw_valkey_handoff", lambda sid: None)
        answer = backend.stop_seat("core_w1")
        assert answer == {"success": True, "note": "not_running", "outcome": "discarded"}
        assert stopped == ["core_w1", "workspace_x"] and registry.get("workspace_x") is None
    finally:
        set_seat_registry(None)


def test_a_firecracker_hibernate_answers_its_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    set_seat_registry(SeatRegistry(MemorySeatStore()))
    try:
        backend = FirecrackerSeatBackend("http://kvm:9400")
        monkeypatch.setattr(backend, "_request", lambda payload: {"success": True, "snapshot_id": "tenant-acme-1", "sent": payload})
        answer = backend.hibernate_seat("core_x", "acme")
        assert answer["outcome"] == "hibernated" and answer["sent"] == {"seat_id": "core_x", "action": "stop", "hibernate": True, "tenant_id": "acme"}
    finally:
        set_seat_registry(None)


@pytest.mark.parametrize("answer", [
    {"success": True, "note": "workspace_terminated", "snapshot_id": "workspace.small"},  # a host that answers no outcome
    {"success": True, "note": "workspace_terminated", "outcome": "stopped", "snapshot_id": "workspace.small"},
])
def test_a_firecracker_workspace_kept_without_memory_is_recorded_stopped(monkeypatch: pytest.MonkeyPatch, answer: dict) -> None:
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        registry.record_start("workspace_x", role="workspace", tenant_id="acme", host_id=DEFAULT_HOST_ID,
                              fields={"volume_id": "ws-acme-x", "image_stack": "py", "workspace_key": "k", "owner_seat_id": "core_w"})
        backend = FirecrackerSeatBackend("http://kvm:9400")
        monkeypatch.setattr(backend, "_request", lambda payload: dict(answer))
        assert backend.hibernate_seat("workspace_x", "acme")["outcome"] == "stopped"
        record = registry.get("workspace_x")
        assert record.state == "stopped" and record.snapshot_id == "" and record.fields["volume_id"] == "ws-acme-x"
    finally:
        set_seat_registry(None)


@pytest.mark.parametrize("host_answer,outcome", [
    ({"success": True, "outcome": "stopped", "volume_id": "ws-acme-x"}, "stopped"),
    ({"success": True}, "discarded"),  # a host that does not hold the volume: a discard, as before
])
def test_a_firecracker_stop_asks_the_host_to_keep_a_workspace_volume(monkeypatch: pytest.MonkeyPatch, host_answer: dict,
                                                                     outcome: str) -> None:
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        registry.record_start("workspace_x", role="workspace", tenant_id="acme", host_id=DEFAULT_HOST_ID,
                              fields={"volume_id": "ws-acme-x", "image_stack": "py", "workspace_key": "k", "owner_seat_id": "core_w"})
        backend = FirecrackerSeatBackend("http://kvm:9400")
        sent: list = []
        monkeypatch.setattr(backend, "_request", lambda payload: sent.append(payload) or dict(host_answer))
        assert backend.stop_seat("workspace_x")["outcome"] == outcome
        assert sent[0]["keep_volume"] is True
        record = registry.get("workspace_x")
        assert (record.state if record else None) == ("stopped" if outcome == "stopped" else None)
    finally:
        set_seat_registry(None)


class _AgentAnswer:
    """What ``httpx`` hands back for one host agent call: just enough for ``_request``."""

    def __init__(self, body: dict) -> None:
        self._body = body
        self.content = b"{}"

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return dict(self._body)


@pytest.mark.parametrize("call", ["stop", "hibernate"])
def test_a_firecracker_host_answer_keeps_its_outcome_through_the_request(monkeypatch: pytest.MonkeyPatch, call: str) -> None:
    """The host's ``outcome: stopped`` reaches the record through the real ``_request``, so the volume's record stays."""
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        registry.record_start("workspace_x", role="workspace", tenant_id="acme", host_id=DEFAULT_HOST_ID,
                              fields={"volume_id": "ws-acme-x", "image_stack": "py", "workspace_key": "k", "owner_seat_id": "core_w"})
        backend = FirecrackerSeatBackend("http://kvm:9400")
        answer = {"success": True, "outcome": "stopped", "volume_id": "ws-acme-x"}
        monkeypatch.setattr(backend, "_agent", lambda method, path, **kw: _AgentAnswer(answer))
        result = backend.stop_seat("workspace_x") if call == "stop" else backend.hibernate_seat("workspace_x", "acme")
        assert result["outcome"] == "stopped"
        record = registry.get("workspace_x")
        assert record is not None and record.state == "stopped" and record.fields["volume_id"] == "ws-acme-x"
    finally:
        set_seat_registry(None)


def test_a_failed_firecracker_hibernate_names_no_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hibernate the host refused leaves the seat running: its answer is not labelled discarded."""
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        registry.record_start("core_w", role="worker", tenant_id="acme", host_id=DEFAULT_HOST_ID)
        backend = FirecrackerSeatBackend("http://kvm:9400")
        monkeypatch.setattr(backend, "_request", lambda payload: {"success": False, "error": "agent down"})
        result = backend.hibernate_seat("core_w", "acme")
        assert result["success"] is False and "outcome" not in result
        assert registry.get("core_w").state == "running"
    finally:
        set_seat_registry(None)


# --- the role table ---


def test_the_platforms_roles_are_the_guests_roles() -> None:
    assert set(platform_roles.SEAT_ROLES) == set(guest_roles.ROLES)
    assert "manager" not in platform_roles.SEAT_ROLES
    for name, spec in platform_roles.SEAT_ROLES.items():
        assert spec.name == name
        assert spec.prefix.endswith("_") and spec.label and spec.shelf


def test_the_boot_paths_id_prefixes_are_the_tables_plus_the_platforms() -> None:
    prefixes = {spec.prefix for spec in platform_roles.SEAT_ROLES.values()}
    assert set(ROLE_PREFIXES) == prefixes | {"platform_"}


def test_manage_shows_the_tables_labels() -> None:
    from motet.core.distributed.seats.views import ROLE_LABELS, seat_label as role_label

    assert ROLE_LABELS == {name: spec.label for name, spec in platform_roles.SEAT_ROLES.items()}
    assert role_label("worker", "acme") == "Core" and role_label("device_broker", "acme") == "Device broker"


def test_on_demand_roles_name_their_seats_and_component() -> None:
    assert set(platform_roles.ON_DEMAND_ROLES) == {"media", "device_broker"}
    domain = SimpleNamespace(media_seats=2)
    assert platform_roles.MEDIA.ids_for("acme", domain) == platform_roles.media_seat_ids("acme", 2)
    assert platform_roles.DEVICE_BROKER.ids_for("acme", domain) == [platform_roles.device_broker_seat_id("acme")]
    assert platform_roles.MEDIA.component == "core.media" and platform_roles.DEVICE_BROKER.component == "core.device"
    with pytest.raises(ValueError, match="not started per tenant on demand"):
        platform_roles.WORKER.ids_for("acme", domain)


def test_a_start_is_checked_against_its_roles_fields() -> None:
    start = SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "b", "image_ref": "r@sha256:1", "namespace": "b"})
    assert start.shelf == "bundle" and start.spec is platform_roles.BUNDLE and start.option("bundle_id") == "b"
    assert SeatStart(role="worker", seat_id="core_1", blank=True).shelf == "blank"
    assert SeatStart(role="worker", seat_id="core_1", tenant_id="acme").shelf == "tenant"
    with pytest.raises(ValueError, match="takes no cpu"):
        SeatStart(role="media", seat_id="media_1", tenant_id="acme", options={"cpu": 2})
    with pytest.raises(ValueError, match="needs instance_key"):
        SeatStart(role="mcp_server", seat_id="mcp_1", tenant_id="acme", options={"service_id": "weather"})
    with pytest.raises(ValueError, match="takes no manager_id"):
        SeatStart(role="mcp_server", seat_id="mcp_1", tenant_id="acme",
                  options={"service_id": "weather", "instance_key": "k", "manager_id": "m"})
    with pytest.raises(ValueError, match="only a worker seat starts from the blank shelf"):
        SeatStart(role="bundle", seat_id="bundle_1", blank=True, options={"bundle_id": "b", "image_ref": "r", "namespace": "b"})
    with pytest.raises(ValueError, match="unknown seat role"):
        SeatStart(role="edge", seat_id="edge_1")
    hinted = start.with_hint("bundle-bundle_1-1")
    assert hinted.snapshot_hint == "bundle-bundle_1-1" and hinted.options == start.options and start.snapshot_hint == ""


def test_warm_versions_are_told_from_goldens_by_role() -> None:
    rec = lambda role, snapshot, seat="s", tenant="acme": SimpleNamespace(role=role, snapshot_id=snapshot, seat_id=seat, tenant_id=tenant)
    roles = platform_roles.SEAT_ROLES
    assert roles["worker"].warm_version(rec("worker", "tenant-acme-1726400000"))
    assert not roles["worker"].warm_version(rec("worker", "blank-1726400000"))
    assert roles["mcp_server"].warm_version(rec("mcp_server", "mcp-server-github-i-c07a-1726400000"))
    assert roles["workspace"].warm_version(rec("workspace", "workspace-ws-acme-k1-1726400000"))
    assert roles["bundle"].warm_version(rec("bundle", "bundle-bundle_1-1726400000", seat="bundle_1"))
    assert not roles["bundle"].warm_version(rec("bundle", "bundle-1726400000", seat="bundle_1"))


def test_no_role_needs_anything_of_a_host_today() -> None:
    """A mixed fleet is a role naming its needs and a host offering them; until then every host takes every role."""
    assert all(spec.needs == frozenset() for spec in platform_roles.SEAT_ROLES.values())
    assert "needs" in {f.name for f in __import__("dataclasses").fields(platform_roles.SeatRoleSpec)}
