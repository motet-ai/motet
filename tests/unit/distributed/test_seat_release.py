"""
Motet - One seat's release and the tenant Valkey's sleep on demand

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    ``tenant_idle.release_seat`` releases one seat under its tenant's seat
    lock through the idle release's own paths, and each role keeps its
    refusals: the tenant's last worker hibernates (its quiesce finishes its
    commands) while another is stopped and is refused while it runs a
    command a stop would cut off; a backend that cannot hibernate refuses a busy worker
    too; a seat whose role has no release is refused; a kept
    workspace hibernates and a fresh one is discarded; bundle, media and
    device broker seats go through ``release_side_seats`` with the seat named (refused
    while their ensure runs or when a command woke them again); an MCP
    server seat through ``release_mcp_server_seat``; the tenant's own Valkey
    through ``sleep_now``, asked again while undrained entries settle, and
    refused for its plan, another seat or sleep off; a wait that runs out
    says what still kept it up and for how long, and the wait defaults to
    120 s on the command, the API and the CLI. Every role's
    ``outcome`` is its VM's or container's (the Valkey's too); the
    Valkey's sleep is its own ``valkey.status``. An unknown seat, an
    already released one and a starting one each answer their own way.
    ``release_tenant(include_valkey=True)`` releases to zero and then puts
    the Valkey to sleep, and needs keep 0. ``core.release_seat`` turns a
    refusal and an unknown seat into answers and lets a failure raise.

Dependencies:
    - motet.core.distributed.tenant_idle: release_seat, sleep_tenant_valkey, release_tenant
    - motet.core.distributed.seats.tenant: release_tenant_seats(seat_id=...), the side seat parks
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore
    - fakes: _Info (readiness rows), _Backend (Firecracker-shaped), _Docker (no hibernate), _Lifecycle

Usage:
    pytest tests/unit/distributed/test_seat_release.py -q

Notes:
    - _wire monkeypatches the readiness service, the lifecycle service, the
      domain registry, _running_seat_ids, the tenant seat lock (lock_held:
      another change holds it) and the sleeps.
    - backend.log records each host call in order.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from motet.core.distributed import tenant_idle as ti
from motet.core.distributed.seats import tenant as ts
from motet.core.distributed.seats.backends import Capability
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.distributed.seats.roles import valkey_seat_id
from motet.core.distributed.worker_readiness import WorkerState
from motet.core.tenancy.tenant_domains import TenantDomainRecord
from tests.fixtures.readiness_listings import listings


class _Info:
    def __init__(self, worker_id: str, assigned: Optional[str], active: int = 0) -> None:
        self.worker_id = worker_id
        self.assigned_tenant_id = assigned
        self.active_commands = active
        self.state = WorkerState.READY
        self.lifecycle_backend = "firecracker"


class _Backend:
    """Firecracker-shaped: shelves any seat onto a warm snapshot."""

    registry_host_id = "h1"
    capabilities = frozenset({Capability.HIBERNATE, Capability.HOST_OBSERVATION})

    def seat_capabilities(self, seat_id):
        return frozenset(self.capabilities)

    def __init__(self, running: Optional[set]) -> None:
        self.running = running
        self.log: List[tuple] = []

    def hibernate_seat(self, seat_id: str, tenant_id: str, *, force: bool = False) -> Dict[str, Any]:
        self.log.append(("hibernate", seat_id))
        return {"success": True, "snapshot_id": f"{seat_id}-1", "outcome": "hibernated"}

    def stop_seat(self, seat_id: str, timeout_seconds: int = 30, *, tenant_id: str = "", force: bool = False) -> Dict[str, Any]:
        self.log.append(("stop", seat_id))
        return {"success": True, "outcome": "discarded"}

    def running_seat_ids(self) -> Optional[set]:
        return self.running


class _Docker(_Backend):
    """Docker-shaped: no hibernate, so a worker's release is a discard."""

    registry_host_id = "docker-local"
    capabilities = frozenset({Capability.HOST_OBSERVATION})

    def seat_capabilities(self, seat_id):
        return frozenset(self.capabilities)

    def stop_seat(self, seat_id: str, timeout_seconds: int = 30, *, tenant_id: str = "", force: bool = False) -> Dict[str, Any]:
        self.log.append(("discard", seat_id))
        return {"success": True, "container": seat_id, "outcome": "discarded"}


class _Lifecycle:
    def __init__(self, backend: Any) -> None:
        self._backend = backend

    def stop_worker(self, worker_id: str) -> Dict[str, Any]:
        return self._backend.stop_seat(worker_id)


@pytest.fixture()
def registry() -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


def _wire(monkeypatch: pytest.MonkeyPatch, *, backend: Any, infos: List[_Info], lock_held: bool = False,
          domain: Optional[TenantDomainRecord] = None) -> None:
    rows = {i.worker_id: i for i in infos}
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: SimpleNamespace(**listings(lambda: rows), get_worker_info=lambda wid: rows.get(wid),
                                remove_worker=lambda wid: rows.pop(wid, None)),
    )
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: _Lifecycle(backend))
    domain = domain or TenantDomainRecord(tenant_id="acme", status="ready")
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry",
                        lambda: SimpleNamespace(get_domain=lambda tid: domain if tid == "acme" else None, list_domains=lambda: [domain]))
    running = backend.running_seat_ids()
    monkeypatch.setattr(ti, "_running_seat_ids", lambda: running)
    monkeypatch.setattr(ts, "_running_seat_ids", lambda: running)
    monkeypatch.setattr(ts, "_acquire_seat_lock", lambda _tid, _ttl: None if lock_held else SimpleNamespace(release_sync=lambda: None))
    monkeypatch.setattr(ts, "_acquire_one_seat_lock", lambda _sid, _ttl: SimpleNamespace(release_sync=lambda: None))
    monkeypatch.setattr(ts, "worker_sleep", lambda _s: None)
    monkeypatch.setattr(ti, "worker_sleep", lambda _s: None)
    monkeypatch.setattr(ts, "unread_commands", lambda _sid: 0)


def _record(registry: SeatRegistry, seat_id: str, role: str = "worker", **fields: Any) -> None:
    registry.record_start(seat_id, role=role, tenant_id="acme", host_id="h1", fields=fields or None)


# --- workers ---


def test_the_tenants_last_worker_hibernates_even_while_it_runs_a_command(monkeypatch, registry) -> None:
    backend = _Backend(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme", active=1)])
    _record(registry, "core_w1")
    report = ti.release_seat("core_w1", reason="bench", requested_by="admin-user")
    assert (report["outcome"], report["changed"], report["role"], report["tenant_id"]) == ("hibernated", True, "worker", "acme")
    assert report["requested_by"] == "admin-user"
    assert backend.log == [("hibernate", "core_w1")]  # the quiesce finishes the command; nothing is stopped


def test_another_worker_is_discarded_and_the_others_stay(monkeypatch, registry) -> None:
    backend = _Backend(running={"core_w1", "core_w2"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme"), _Info("core_w2", "acme")])
    _record(registry, "core_w1")
    _record(registry, "core_w2")
    report = ti.release_seat("core_w1")
    assert report["outcome"] == "discarded" and report["workers"]["kept"] == ["core_w2"]
    assert backend.log == [("stop", "core_w1")]


def test_a_worker_a_stop_would_cut_off_is_refused(monkeypatch, registry) -> None:
    backend = _Backend(running={"core_w1", "core_w2"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme", active=2), _Info("core_w2", "acme")])
    _record(registry, "core_w1")
    _record(registry, "core_w2")
    with pytest.raises(ts.SeatReleaseRefused, match="busy: 2 command"):
        ti.release_seat("core_w1")
    assert backend.log == []


def test_a_backend_that_cannot_hibernate_discards_an_idle_worker_and_refuses_a_busy_one(monkeypatch, registry) -> None:
    backend = _Docker(running=None)
    infos = [_Info("core_d1", "acme")]
    _wire(monkeypatch, backend=backend, infos=infos)
    _record(registry, "core_d1")
    infos[0].active_commands = 1
    with pytest.raises(ts.SeatReleaseRefused, match="discarded"):
        ti.release_seat("core_d1")
    infos[0].active_commands = 0
    assert ti.release_seat("core_d1")["outcome"] == "discarded"
    assert backend.log == [("discard", "core_d1")]


def test_a_worker_that_is_not_the_tenants_running_seat_is_refused(monkeypatch, registry) -> None:
    backend = _Backend(running=set())
    _wire(monkeypatch, backend=backend, infos=[])
    _record(registry, "core_gone")
    with pytest.raises(ts.SeatReleaseRefused, match="not one of acme's running worker seats"):
        ti.release_seat("core_gone")


def test_a_worker_that_fails_to_leave_is_a_failure_not_a_refusal(monkeypatch, registry) -> None:
    class _Failing(_Backend):
        def hibernate_seat(self, seat_id: str, tenant_id: str, *, force: bool = False) -> Dict[str, Any]:
            return {"success": False, "error": "host unreachable"}

    backend = _Failing(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")])
    _record(registry, "core_w1")
    with pytest.raises(RuntimeError, match="host unreachable") as caught:
        ti.release_seat("core_w1")
    assert not isinstance(caught.value, ts.SeatReleaseRefused)


# --- a role with no release ---


def test_a_seat_whose_role_has_no_release_is_refused(monkeypatch, registry) -> None:
    backend = _Backend(running={"manager_acme"})
    _wire(monkeypatch, backend=backend, infos=[])
    _record(registry, "manager_acme", role="manager")
    with pytest.raises(ts.SeatReleaseRefused, match="manager_acme is a manager seat, which has no release"):
        ti.release_seat("manager_acme")
    assert backend.log == []


# --- linked and side seats route to their own release ---


def test_a_kept_workspace_hibernates_and_a_fresh_one_is_discarded(monkeypatch, registry) -> None:
    backend = _Backend(running=set())
    _wire(monkeypatch, backend=backend, infos=[])
    calls: List[Dict[str, Any]] = []

    def release_workspace_seat(**kwargs: Any) -> Dict[str, Any]:
        calls.append(kwargs)
        return {"success": True, "snapshot_id": "workspace-v-1", "outcome": "hibernated"}

    monkeypatch.setattr(ti, "release_workspace_seat", release_workspace_seat)
    _record(registry, "workspace_k", role="workspace")
    _record(registry, "workspace_f", role="workspace", call_id="cmd-1")
    assert ti.release_seat("workspace_k")["outcome"] == "hibernated"
    assert ti.release_seat("workspace_f")["outcome"] == "discarded"
    assert [(c["seat_id"], c["keep_memory"]) for c in calls] == [("workspace_k", True), ("workspace_f", True)]
    assert calls[0]["generation"] == registry.get("workspace_k").generation


def test_a_superseded_workspace_release_is_unchanged(monkeypatch, registry) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[])
    monkeypatch.setattr(ti, "release_workspace_seat", lambda **_k: {"success": True, "note": "superseded_by_a_newer_ensure"})
    _record(registry, "workspace_k", role="workspace")
    report = ti.release_seat("workspace_k")
    assert (report["outcome"], report["changed"]) == ("unchanged", False)


@pytest.mark.parametrize("fields,keep_memory", [
    ({}, True),                    # unrecorded: kept
    ({"warm": "true"}, True),
    ({"warm": "false"}, False),    # x-seat: {warm: false}: discarded
])
def test_an_mcp_server_seat_goes_through_its_own_release_with_its_warm(monkeypatch, registry, fields, keep_memory) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[])
    seen: List[Dict[str, Any]] = []
    monkeypatch.setattr(ts, "release_mcp_server_seat",
                        lambda **k: seen.append(k) or {"success": True, "snapshot_id": "x-i-1", "outcome": "hibernated"})
    _record(registry, "mcp_one", role="mcp_server", **fields)
    assert ti.release_seat("mcp_one")["outcome"] == "hibernated"
    assert seen[0]["seat_id"] == "mcp_one" and seen[0]["tenant_id"] == "acme"
    assert seen[0]["keep_memory"] is keep_memory


@pytest.mark.parametrize("role,seat", [("bundle", "bundle_aaa"), ("media", "media_bbb"), ("device_broker", "broker_ccc")])
def test_side_seats_go_through_their_release_with_the_seat_named(monkeypatch, registry, role: str, seat: str) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[])
    seen: List[tuple] = []

    def release_side(tid: str, backend: Any, *, role: str = "", seat_id: str = "") -> Dict[str, Any]:
        seen.append((role, seat_id))
        return {role: {"released": [seat_id], "outcomes": {seat_id: "hibernated"}, "errors": {}}}

    monkeypatch.setattr(ti, "release_side_seats", release_side)
    _record(registry, seat, role=role)
    assert ti.release_seat(seat)["outcome"] == "hibernated"
    assert seen == [(role, seat)]


@pytest.mark.parametrize("parked,error", [
    ({"released": [], "kept": ["bundle_aaa"], "errors": {}}, ts.SeatReleaseRefused),
    ({"released": [], "rewoken": ["bundle_aaa"], "errors": {}}, ts.SeatReleaseRefused),
    ({"released": [], "errors": {"bundle_aaa": "host unreachable"}}, RuntimeError),
])
def test_a_side_seat_release_that_did_not_happen_is_refused_or_failed(monkeypatch, registry, parked, error) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[])
    monkeypatch.setattr(ti, "release_side_seats", lambda *_a, **_k: {"bundle": parked})
    _record(registry, "bundle_aaa", role="bundle")
    with pytest.raises(error):
        ti.release_seat("bundle_aaa")


def test_a_named_bundle_release_releases_that_seat_only(monkeypatch, registry) -> None:
    backend = _Backend(running={"bundle_aaa", "bundle_bbb"})
    _wire(monkeypatch, backend=backend, infos=[])
    _record(registry, "bundle_aaa", role="bundle")
    _record(registry, "bundle_bbb", role="bundle")
    result = ts.release_side_seats("acme", backend, role="bundle", seat_id="bundle_aaa")["bundle"]
    assert result["released"] == ["bundle_aaa"] and backend.log == [("hibernate", "bundle_aaa")]


# --- the tenant's own Valkey ---


def _valkey(registry: SeatRegistry) -> str:
    seat = valkey_seat_id("acme")
    registry.record_start(seat, role="valkey", tenant_id="acme", host_id="h1")
    return seat


def test_the_valkey_sleeps_through_sleep_now_once_its_streams_drain(monkeypatch, registry) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[])
    seat = _valkey(registry)
    answers = iter(["undrained: 2 entries", "undrained: 1 entries", "asleep"])

    def sleep_now(tid: str, registry: Any = None) -> str:
        answer = next(answers)
        if answer == "asleep":
            registry.record_release(seat, "hibernated", snapshot_id="valkey-v-1")
        return answer

    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.sleep_now", sleep_now)
    report = ti.release_seat(seat, valkey_wait_seconds=30.0)
    # The outcome is the VM's, as for every role; the sleep is the Valkey's own answer.
    assert (report["outcome"], report["changed"]) == ("hibernated", True)
    assert report["valkey"]["status"] == "asleep" and report["valkey"]["changed"] is True


def test_the_valkey_without_a_wait_refuses_on_undrained_entries(monkeypatch, registry) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[])
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.sleep_now", lambda tid, registry=None: "undrained: 2 entries")
    with pytest.raises(ts.SeatReleaseRefused, match="undrained: 2 entries"):
        ti.release_seat(_valkey(registry), valkey_wait_seconds=0.0)


@pytest.mark.parametrize("answer", ["a seat of the tenant runs: core_w1", "sleep off", "held: publish"])
def test_the_valkey_refuses_what_keeps_it_up(monkeypatch, registry, answer: str) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[])
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.sleep_now", lambda tid, registry=None: answer)
    with pytest.raises(ts.SeatReleaseRefused, match=answer.split(":")[0]):
        ti.release_seat(_valkey(registry))


def test_a_valkey_its_plan_keeps_awake_is_refused_before_sleep_now(monkeypatch, registry) -> None:
    keep = TenantDomainRecord(tenant_id="acme", status="ready", valkey_keep_awake=True)
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[], domain=keep)
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.sleep_now", MagicMock(side_effect=AssertionError("asked")))
    with pytest.raises(ts.SeatReleaseRefused, match="kept awake by its plan"):
        ti.release_seat(_valkey(registry))


def test_a_valkey_park_that_failed_is_a_failure(monkeypatch, registry) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[])
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.sleep_now", lambda tid, registry=None: "sleep failed: host down")
    with pytest.raises(RuntimeError, match="sleep failed") as caught:
        ti.release_seat(_valkey(registry))
    assert not isinstance(caught.value, ts.SeatReleaseRefused)


def test_a_sleeping_valkey_answers_asleep_unchanged(monkeypatch, registry) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[])
    seat = _valkey(registry)
    registry.record_release(seat, "hibernated", snapshot_id="valkey-v-1")
    report = ti.release_seat(seat)
    assert (report["outcome"], report["changed"], report["valkey"]["status"]) == ("hibernated", False, "asleep")


def test_a_docker_valkey_sleeps_stopped(monkeypatch, registry) -> None:
    _wire(monkeypatch, backend=_Docker(running=None), infos=[])
    seat = _valkey(registry)

    def sleep_now(tid: str, registry: Any = None) -> str:
        registry.record_release(seat, "stopped")  # Docker keeps its volume, not its memory
        return "asleep"

    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.sleep_now", sleep_now)
    report = ti.release_seat(seat)
    assert (report["outcome"], report["valkey"]["status"]) == ("stopped", "asleep")


def test_an_already_released_seat_answers_its_records_state(monkeypatch, registry) -> None:
    _wire(monkeypatch, backend=_Backend(running=None), infos=[])
    _record(registry, "bundle_aaa", role="bundle")
    registry.record_release("bundle_aaa", "hibernated", snapshot_id="bundle-bundle_aaa-1")
    report = ti.release_seat("bundle_aaa")
    assert (report["outcome"], report["changed"]) == ("hibernated", False) and "valkey" not in report


def _as_stopped(registry: SeatRegistry, seat_id: str) -> None:
    """Write the record as a released seat that kept only its volume, the way a ``stopped`` writer will."""
    def change(record: Any) -> bool:
        record.state, record.snapshot_id, record.lease_hash = "stopped", "", ""
        return True

    registry._update(seat_id, change)


def test_a_stopped_workspace_answers_stopped_unchanged_not_a_start_under_way(monkeypatch, registry) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[])
    _record(registry, "workspace_k1", role="workspace", volume_id="ws-acme-k1")
    _as_stopped(registry, "workspace_k1")
    report = ti.release_seat("workspace_k1")
    assert (report["outcome"], report["changed"], report["note"]) == ("stopped", False, "already released")


def test_a_stopped_valkey_answers_asleep_unchanged(monkeypatch, registry) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[])
    seat = _valkey(registry)
    _as_stopped(registry, seat)
    report = ti.release_seat(seat)
    assert (report["outcome"], report["changed"], report["valkey"]["status"]) == ("stopped", False, "asleep")


# --- what every role answers the same way ---


def test_an_unknown_seat_a_starting_one_and_a_busy_lock(monkeypatch, registry) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[], lock_held=True)
    with pytest.raises(ti.SeatUnknown):
        ti.release_seat("core_nobody")
    registry.reserve("core_new", role="worker", tenant_id="acme", host_id="h1")
    with pytest.raises(ts.SeatLockBusy):
        ti.release_seat("core_new", wait_seconds=0.0)
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[])
    with pytest.raises(ts.SeatReleaseRefused, match="starting"):
        ti.release_seat("core_new")


# --- a tenant's release, then its Valkey ---


def test_include_valkey_releases_to_zero_then_sleeps_the_valkey(monkeypatch, registry) -> None:
    backend = _Backend(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")])
    _record(registry, "core_w1")
    _valkey(registry)
    order: List[str] = []
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.sleep_now",
                        lambda tid, registry=None: order.append(f"sleep_now:{[e[1] for e in backend.log]}") or "asleep")
    report = ti.release_tenant("acme", reason="bench", include_valkey=True)
    assert report["workers"]["hibernated"] == "core_w1" and report["valkey"]["status"] == "asleep"
    assert order == ["sleep_now:['core_w1']"]  # last, after the workers


def test_include_valkey_needs_keep_zero(monkeypatch, registry) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[])
    with pytest.raises(ValueError, match="keep must be 0"):
        ti.release_tenant("acme", keep=1, include_valkey=True)


def test_without_include_valkey_the_release_never_asks_the_valkey(monkeypatch, registry) -> None:
    _wire(monkeypatch, backend=_Backend(running={"core_w1"}), infos=[_Info("core_w1", "acme")])
    _record(registry, "core_w1")
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.sleep_now", MagicMock(side_effect=AssertionError("asked")))
    assert "valkey" not in ti.release_tenant("acme")


# --- the command ---


def _command(monkeypatch: pytest.MonkeyPatch, outcome: Any) -> Dict[str, Any]:
    from motet.core.commands.builtin import tenancy
    from motet.core.commands.command_data_classes import ReleaseSeatData

    monkeypatch.setattr(tenancy, "require_platform_caller", lambda *a, **k: None)
    monkeypatch.setattr(tenancy, "_require_platform_worker", lambda _c: None)

    def release(seat_id: str, **kwargs: Any) -> Dict[str, Any]:
        if isinstance(outcome, BaseException):
            raise outcome
        return {"seat_id": seat_id, **kwargs, **outcome}

    monkeypatch.setattr(ti, "release_seat", release)
    impl = getattr(tenancy.release_seat, "__wrapped__", tenancy.release_seat)
    return impl(data=ReleaseSeatData(seat_id="core_w1", requested_by="admin-user", valkey_wait_seconds=5), motet=MagicMock())


def test_the_command_answers_released_refused_or_unknown_and_raises_a_failure(monkeypatch) -> None:
    done = _command(monkeypatch, {"outcome": "hibernated", "changed": True})
    assert done["status"] == "released" and done["outcome"] == "hibernated"
    assert done["reason"] == "operator (admin-user)" and done["requested_by"] == "admin-user" and done["valkey_wait_seconds"] == 5.0
    assert _command(monkeypatch, ts.SeatReleaseRefused("busy: 1"))["status"] == "refused"
    assert _command(monkeypatch, ts.SeatLockBusy("held"))["status"] == "refused"
    assert _command(monkeypatch, ti.SeatUnknown("no seat"))["status"] == "unknown"
    with pytest.raises(RuntimeError, match="host down"):
        _command(monkeypatch, RuntimeError("host down"))


@pytest.mark.parametrize("answer,hint", [
    ("a seat of the tenant runs: core_w1", "reads running until the host observation retires it"),
    ("undrained: 2 entries", "not yet drained"),
])
def test_a_wait_that_runs_out_says_what_still_kept_the_valkey_up(monkeypatch, registry, answer: str, hint: str) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), infos=[])
    clock = iter(range(0, 1000, 3))
    monkeypatch.setattr(ti.time, "monotonic", lambda: float(next(clock)))
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.sleep_now", lambda tid, registry=None: answer)
    with pytest.raises(ts.SeatReleaseRefused) as refused:
        ti.release_seat(_valkey(registry), valkey_wait_seconds=10.0)
    reason = str(refused.value)
    assert answer in reason and hint in reason and "still so after waiting" in reason


def test_the_valkey_wait_defaults_to_two_minutes_everywhere() -> None:
    from motet.core.commands.command_data_classes import ReleaseSeatData, ReleaseTenantSeatsData
    from motet.interfaces.api.v1.seats import OneSeatReleaseRequest, SeatReleaseRequest

    assert ReleaseSeatData(seat_id="valkey_x").valkey_wait_seconds == 120.0
    assert ReleaseTenantSeatsData(tenant_id="acme").valkey_wait_seconds == 120.0
    assert OneSeatReleaseRequest().valkey_wait_seconds == 120.0 and SeatReleaseRequest().valkey_wait_seconds == 120.0


def test_the_release_commands_take_keep_memory_only() -> None:
    from motet.core.commands.command_data_classes import ReleaseMcpServerSeatData, ReleaseWorkspaceSeatData

    for model in (ReleaseMcpServerSeatData, ReleaseWorkspaceSeatData):
        assert model(seat_id="s", tenant_id="acme").keep_memory is True
        assert model(seat_id="s", tenant_id="acme", keep_memory=False).keep_memory is False
        assert "hibernate" not in model.model_fields


def test_release_on_backend_hibernates_only_when_the_caller_wants_it_and_the_host_can() -> None:
    hibernating, docker = _Backend(running=set()), _Docker(running=set())
    assert ts.release_on_backend(hibernating, "mcp_a", "acme")["outcome"] == "hibernated"
    assert ts.release_on_backend(hibernating, "mcp_b", "acme", keep_memory=False)["outcome"] == "discarded"
    assert ts.release_on_backend(docker, "core_c", "acme")["outcome"] == "discarded"
    assert hibernating.log == [("hibernate", "mcp_a"), ("stop", "mcp_b")] and docker.log == [("discard", "core_c")]
