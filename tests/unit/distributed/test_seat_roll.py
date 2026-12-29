"""
Motet - The seat roll: running seats on an older build are replaced without cutting their work

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    Hosts report running seats on a build older than their own
    (``stale_seat_ids``); the registry reads them from fresh observations
    only, and roll a host's seats only once it lists no golden still to
    recut (a host that does not say waits). A pass replaces one worker per tenant by surge then drain (a
    replacement that cannot start keeps the old worker). A worker with commands running leaves routing and is
    stopped by a later pass, once they ended or their time is up, beside one replacement and no more than the
    fleet's limit; a bundle, media, device or workspace seat with commands running keeps serving until then. A pass
    drains and wakes bundle seats, drains media and
    device broker seats (each with its own kind's hibernate, not started
    again), releases an MCP server seat once its tenant has no command in
    flight, stops a seat whose role has no guest runtime, and retires blanks.
    Nothing is guessed: an answer without the new worker's id, or a release
    that fails, keeps the seat with its error. ``roll_status`` reads the
    observations once and names what no record names.

Dependencies:
    - motet.core.distributed.seats.roll: roll_pass, roll_status
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore
    - motet.core.distributed.seats.tenant: the ensure and drain helpers, faked

Usage:
    pytest tests/unit/distributed/test_seat_roll.py -q
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

import pytest

from motet.core.distributed.seats import roll
from motet.core.distributed.seats.backends import Capability
from motet.core.distributed.seats import tenant as tenant_mod
from motet.core.distributed.seats.registry import (
    HOST_STATE_LOST,
    MemorySeatStore,
    SeatHost,
    SeatRegistry,
    set_seat_registry,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def registry() -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    reg.upsert_host(SeatHost(host_id="h1", agent_url="http://h1:9400"))
    reg.upsert_host(SeatHost(host_id="h2", agent_url="http://h2:9400"))
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


def _seat(reg: SeatRegistry, seat_id: str, role: str, tenant: str = "acme", host: str = "h1", **kw: Any) -> None:
    reg.record_start(seat_id, role=role, tenant_id=tenant, host_id=host, **kw)


def _observe(reg: SeatRegistry, host: str, stale: List[str], *, age: float = 0.0,
             goldens: Optional[List[str]] = None) -> None:
    """``goldens``: the host's ``stale_goldens`` ([] by default: recut; None: the host does not say)."""
    reg.record_observation(host, {"running_seat_ids": stale, "stale_seat_ids": stale, "observed_at": time.time() - age,
                                  "stale_goldens": [] if goldens is None else goldens})


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Dict[str, List[Any]]:
    seen: Dict[str, Any] = {"ensure": [], "drain": [], "bundle": [], "stop": [], "leave": [], "running": {}}

    def _ensure(tid: str, worker_id: str) -> Dict[str, Any]:
        seen["ensure"].append({"tenant_id": tid, "worker_id": worker_id})
        return {"worker_id": worker_id}

    def _drain(tid: str, seat_id: str) -> Dict[str, Any]:
        seen["drain"].append(seat_id)
        return {"seat_id": seat_id, "success": True, "error": ""}

    def _bundle(tid: str, seat_id: str) -> Dict[str, Any]:
        seen["bundle"].append(seat_id)
        return {"success": True, "woken": True, "error": ""}

    def _leave(tid: str, seat_id: str) -> int:
        seen["leave"].append(seat_id)
        return seen["running"].get(seat_id, 0)

    monkeypatch.setattr(roll, "ensure_replacement_worker", _ensure)
    monkeypatch.setattr(tenant_mod, "leave_routing_for_roll", _leave)
    monkeypatch.setattr(tenant_mod, "seat_commands", lambda tid, seat_id: seen["running"].get(seat_id, 0))
    monkeypatch.setattr(tenant_mod, "drain_worker_seat", _drain)
    monkeypatch.setattr(tenant_mod, "drain_and_rewake_bundle_seat", _bundle)
    monkeypatch.setattr(roll, "_quiet", lambda tid, reg: True)
    return seen


def test_only_fresh_observations_of_live_hosts_name_stale_seats(registry: SeatRegistry) -> None:
    assert registry.observed_roll_hosts() is None  # no host has said anything
    _observe(registry, "h1", ["core_a"])
    _observe(registry, "h2", ["core_b"], age=120)  # too old to say anything
    assert registry.observed_roll_hosts() == {"h1": {"stale_seat_ids": ["core_a"], "waiting": ""}}
    from dataclasses import replace

    registry.upsert_host(replace(registry.get_host("h1"), state=HOST_STATE_LOST))
    assert registry.observed_roll_hosts() is None


def test_a_host_whose_goldens_are_not_recut_rolls_nothing(registry: SeatRegistry, calls: Dict[str, List[Any]]) -> None:
    """dev-ovh 2026-10-15: the roll drained seats mid re-bake and the old agent failed the hibernate and the surge."""
    _seat(registry, "core_w1", "worker")
    _seat(registry, "bundle_1", "bundle", host="h2")
    _observe(registry, "h1", ["core_w1"], goldens=["blank", "bundle"])
    _observe(registry, "h2", ["bundle_1"])
    report = roll.roll_pass()
    assert calls["ensure"] == [] and calls["drain"] == []  # h1 waits
    assert calls["bundle"] == ["bundle_1"]  # h2's goldens are recut: it rolls
    assert report["waiting"] == {"h1": "goldens not recut yet: blank, bundle"}
    status = roll.roll_status()
    assert sorted(s["seat_id"] for s in status["seats"]) == ["bundle_1", "core_w1"]  # still the deploy's to wait for
    assert status["waiting"] == {"h1": "goldens not recut yet: blank, bundle"}

    _observe(registry, "h1", ["core_w1"])  # recut
    roll.roll_pass()
    assert calls["drain"] == ["core_w1"]


def test_a_host_that_does_not_report_its_goldens_waits(registry: SeatRegistry, calls: Dict[str, List[Any]]) -> None:
    """An agent from before the re-bake says nothing of its goldens: the roll does not guess they are current."""
    _seat(registry, "core_w1", "worker")
    registry.record_observation("h1", {"running_seat_ids": ["core_w1"], "stale_seat_ids": ["core_w1"],
                                       "observed_at": time.time()})
    report = roll.roll_pass()
    assert report["stale"] == 0 and calls["ensure"] == []
    assert report["waiting"] == {"h1": "the host does not report its goldens"}


def test_nothing_stale_is_one_read(registry: SeatRegistry, calls: Dict[str, List[Any]]) -> None:
    _observe(registry, "h1", [])
    assert roll.roll_pass() == {"stale": 0, "tenants": {}, "waiting": {}}
    assert not any(calls.values())


def test_a_worker_is_replaced_by_surge_then_drain_one_per_pass(registry: SeatRegistry,
                                                               calls: Dict[str, List[Any]]) -> None:
    _seat(registry, "core_w1", "worker")
    _seat(registry, "core_w2", "worker")
    _observe(registry, "h1", ["core_w1", "core_w2"])

    report = roll.roll_pass()

    assert calls["ensure"] == [{"tenant_id": "acme", "worker_id": calls["ensure"][0]["worker_id"]}]
    assert calls["drain"] == ["core_w1"]  # the replacement first, then the old one
    (done,) = report["tenants"]["acme"]
    assert done["action"] == "replaced" and done["replacement"] == calls["ensure"][0]["worker_id"]


def test_a_replacement_that_cannot_start_keeps_the_old_worker(registry: SeatRegistry, calls: Dict[str, List[Any]],
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    def _fails(tid: str, worker_id: str) -> Dict[str, Any]:
        raise RuntimeError("no capacity")

    monkeypatch.setattr(roll, "ensure_replacement_worker", _fails)
    _seat(registry, "core_w1", "worker")
    _observe(registry, "h1", ["core_w1"])
    (done,) = roll.roll_pass()["tenants"]["acme"]
    assert done["action"] == "kept" and "no capacity" in done["error"]
    assert calls["drain"] == []


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Dict[str, float]:
    """The roll's clock, moved by the test; the observations stay fresh on the real one."""
    now = {"at": time.time()}
    monkeypatch.setattr(roll.time, "time", lambda: now["at"])
    return now


def _pass(reg: SeatRegistry, stale: List[str], tenant: str = "acme") -> List[Dict[str, Any]]:
    _observe(reg, "h1", stale)
    return roll.roll_pass().get("tenants", {}).get(tenant, [])


def test_a_busy_worker_leaves_routing_and_stops_once_its_commands_ended(
        registry: SeatRegistry, calls: Dict[str, Any], clock: Dict[str, float]) -> None:
    _seat(registry, "core_w1", "worker")
    calls["running"]["core_w1"] = 2
    (first,) = _pass(registry, ["core_w1"])
    assert first["action"] == "waiting" and first["reason"] == "commands in flight: 2" and first["replacement"]
    assert calls["leave"] == ["core_w1"] and calls["drain"] == []

    clock["at"] += 200
    (second,) = _pass(registry, ["core_w1"])  # another process may run this pass: what it knows is in the registry
    assert second["action"] == "waiting" and calls["drain"] == []

    calls["running"].clear()
    (third,) = _pass(registry, ["core_w1"])
    assert third["action"] == "replaced" and calls["drain"] == ["core_w1"]
    assert len(calls["ensure"]) == 1  # one replacement for the whole wait


def test_a_worker_whose_commands_never_end_is_stopped_at_the_limit(
        registry: SeatRegistry, calls: Dict[str, Any], clock: Dict[str, float]) -> None:
    _seat(registry, "core_w1", "worker")
    calls["running"]["core_w1"] = 1
    _pass(registry, ["core_w1"])
    clock["at"] += roll.BUSY_WAIT_S - 1
    assert _pass(registry, ["core_w1"])[0]["action"] == "waiting"
    clock["at"] += 1
    assert _pass(registry, ["core_w1"])[0]["action"] == "replaced"
    assert calls["drain"] == ["core_w1"] and len(calls["ensure"]) == 1


def test_a_worker_that_waits_does_not_hold_up_the_tenants_next_one(
        registry: SeatRegistry, calls: Dict[str, Any]) -> None:
    _seat(registry, "core_w1", "worker")
    _seat(registry, "core_w2", "worker")
    calls["running"]["core_w1"] = 1
    stale = ["core_w1", "core_w2"]
    assert [d["seat_id"] for d in _pass(registry, stale)] == ["core_w1"]  # one replacement started per pass
    assert [(d["seat_id"], d["action"]) for d in _pass(registry, stale)] == [
        ("core_w1", "waiting"), ("core_w2", "replaced")]
    assert calls["drain"] == ["core_w2"] and len(calls["ensure"]) == 2


def test_the_fleet_holds_only_so_many_waiting_workers(registry: SeatRegistry, calls: Dict[str, Any],
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """Each waits beside its replacement: the hosts must keep room for the tenants that wake."""
    monkeypatch.setattr(roll, "MAX_WAITING_WORKERS", 2)
    stale = [f"core_{t}" for t in "abc"]
    for seat_id in stale:
        _seat(registry, seat_id, "worker", tenant=seat_id[-1])
        calls["running"][seat_id] = 1
    _observe(registry, "h1", stale)
    for _ in range(2):  # the same on the pass that finds them waiting
        report = roll.roll_pass()
        assert report["tenants"]["c"][0]["reason"] == "2 workers are already finishing their commands"
        assert [e["tenant_id"] for e in calls["ensure"]] == ["a", "b"]
    del calls["running"]["core_c"]  # an idle one takes no place: it is replaced in the pass
    roll.roll_pass()
    assert calls["drain"] == ["core_c"]
    registry.record_discard("core_c")

    _seat(registry, "core_c", "worker", tenant="c")
    calls["running"]["core_c"] = 1
    calls["ensure"].clear()
    roll.roll_pass()
    assert calls["ensure"] == []
    del calls["running"]["core_a"]
    roll.roll_pass()
    registry.record_discard("core_a")
    roll.roll_pass()
    assert [e["tenant_id"] for e in calls["ensure"]] == ["c"]


def test_a_worker_whose_drain_failed_is_tried_again_without_another_replacement(
        registry: SeatRegistry, calls: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tenant_mod, "drain_worker_seat",
                        lambda tid, seat_id: {"seat_id": seat_id, "success": False, "error": "quiesce timed out"})
    _seat(registry, "core_w1", "worker")
    for _ in range(2):
        assert _pass(registry, ["core_w1"])[0]["error"] == "quiesce timed out"
    assert len(calls["ensure"]) == 1


def test_one_tenants_worker_that_fails_does_not_end_the_pass(registry: SeatRegistry, calls: Dict[str, Any],
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    def _leave(tid: str, seat_id: str) -> int:
        if tid == "acme":
            raise RuntimeError("the tenant's lock is held")
        return 0

    monkeypatch.setattr(tenant_mod, "leave_routing_for_roll", _leave)
    _seat(registry, "core_w1", "worker")
    _seat(registry, "core_z1", "worker", tenant="zed")
    _observe(registry, "h1", ["core_w1", "core_z1"])
    report = roll.roll_pass()
    assert report["tenants"]["acme"][0]["action"] == "kept" and calls["drain"] == ["core_z1"]


@pytest.mark.parametrize("role", ["bundle", "media", "device_broker"])
def test_a_side_seat_with_commands_running_keeps_serving_until_they_end(
        registry: SeatRegistry, calls: Dict[str, Any], clock: Dict[str, float], monkeypatch: pytest.MonkeyPatch,
        role: str) -> None:
    """Nothing stands in for it: it stays in routing, so its callers are not made to wait too."""
    monkeypatch.setattr(tenant_mod, "drain_side_seat",
                        lambda kind, tid, seat_id: calls["bundle"].append(seat_id) or {"success": True, "error": ""})
    _seat(registry, "side_1", role)
    calls["running"]["side_1"] = 1
    assert _pass(registry, ["side_1"])[0]["action"] == "waiting"
    assert calls["bundle"] == [] and calls["leave"] == []
    clock["at"] += roll.BUSY_WAIT_S
    assert _pass(registry, ["side_1"])[0]["action"] in ("replaced", "released")
    assert calls["bundle"] == ["side_1"]


def test_a_workspace_is_released_when_its_tenant_is_quiet_or_its_time_is_up(
        registry: SeatRegistry, calls: Dict[str, Any], clock: Dict[str, float], monkeypatch: pytest.MonkeyPatch) -> None:
    """dev-ovh 2026-12-26: a release ends the call a workspace runs at once; its caller gets an error."""
    released: List[str] = []
    monkeypatch.setattr(tenant_mod, "release_workspace_seat",
                        lambda **kw: released.append(kw["seat_id"]) or {"success": True})
    monkeypatch.setattr(roll, "_quiet", lambda tid, reg: tid == "zed")
    _seat(registry, "workspace_1", "workspace")
    _seat(registry, "workspace_2", "workspace", tenant="zed")
    assert _pass(registry, ["workspace_1", "workspace_2"])[0]["action"] == "waiting"
    assert released == ["workspace_2"]
    clock["at"] += roll.BUSY_WAIT_S
    assert _pass(registry, ["workspace_1"])[0]["action"] == "released"
    assert released == ["workspace_2", "workspace_1"]


def test_a_wait_belongs_to_the_seats_run(registry: SeatRegistry) -> None:
    """A bundle seat keeps its id across a restart: its next run does not inherit an old wait."""
    _seat(registry, "bundle_1", "bundle")
    first = registry.get("bundle_1")
    assert registry.begin_roll_wait(first, 100.0) == 100.0 and registry.begin_roll_wait(first, 200.0) == 100.0
    time.sleep(0.001)
    _seat(registry, "bundle_1", "bundle")
    second = registry.get("bundle_1")
    assert registry.roll_waits([second]) == {} and registry.begin_roll_wait(second, 300.0) == 300.0


def test_leaving_routing_is_asked_again_only_when_the_row_went_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """A heartbeat that read the row before the change writes the old state back; a pass puts it right."""
    from types import SimpleNamespace

    row = SimpleNamespace(state="ready", active_commands=3)
    left: List[str] = []

    class _Readiness:
        def get_worker_info(self, seat_id: str, tenant_id: str) -> Any:
            return row

        def get_worker_active_commands(self, seat_id: str, tenant_id: str) -> int:
            return row.active_commands

    def _leave(tid: str, ids: List[str], reason: str) -> None:
        left.extend(ids)
        row.state = "terminating"

    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", _Readiness)
    monkeypatch.setattr(tenant_mod, "_TenantSeatLock", _NoLock)
    monkeypatch.setattr(tenant_mod, "_leave_routing", _leave)
    assert [tenant_mod.leave_routing_for_roll("acme", "core_w1") for _ in range(2)] == [3, 3]
    assert left == ["core_w1"]
    row.state = "accepting"
    tenant_mod.leave_routing_for_roll("acme", "core_w1")
    assert left == ["core_w1", "core_w1"]


def test_a_seat_whose_role_has_no_guest_runtime_is_stopped(registry: SeatRegistry, calls: Dict[str, List[Any]],
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """A record names a role this build runs no seat of: nothing drains or wakes it, so it is stopped."""
    stopped: List[Any] = []

    class _StopBackend:
        def stop_seat(self, seat_id: str, *, tenant_id: str = "") -> Dict[str, Any]:
            stopped.append((seat_id, tenant_id))
            return {"success": True, "outcome": "discarded"}

    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service",
                        lambda: type("L", (), {"_backend": _StopBackend()})())
    _seat(registry, "manager_acme", "manager")
    _observe(registry, "h1", ["manager_acme"])
    (done,) = roll.roll_pass()["tenants"]["acme"]
    assert done == {"seat_id": "manager_acme", "role": "manager", "action": "retired"}
    assert stopped == [("manager_acme", "acme")]


def test_bundle_seats_drain_and_wake_and_blanks_are_retired(registry: SeatRegistry, calls: Dict[str, List[Any]],
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    stopped: List[str] = []

    class _Lifecycle:
        def stop_worker(self, seat_id: str) -> Dict[str, Any]:
            stopped.append(seat_id)
            return {"success": True}

    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: _Lifecycle())
    monkeypatch.setattr(tenant_mod, "_retire_row", lambda readiness, seat_id: None)
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: object())
    _seat(registry, "bundle_1", "bundle")
    _seat(registry, "core_blank", "worker", tenant="", host="h2")
    _observe(registry, "h1", ["bundle_1"])
    _observe(registry, "h2", ["core_blank"])

    report = roll.roll_pass()

    assert calls["bundle"] == ["bundle_1"] and report["tenants"]["acme"][0]["action"] == "replaced"
    assert stopped == ["core_blank"] and report["tenants"]["(blank)"][0]["action"] == "retired"
    assert registry.get("core_blank") is None
    assert [s["seat_id"] for s in roll.roll_status()["seats"]] == ["bundle_1"]  # until the host's next observation


def test_media_and_device_broker_seats_drain_by_their_kind(registry: SeatRegistry, calls: Dict[str, List[Any]],
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    drained: List[Any] = []

    def _drain_side(kind: Any, tid: str, seat_id: str) -> Dict[str, Any]:
        drained.append((kind.name, seat_id))
        return {"seat_id": seat_id, "success": True, "error": ""}

    monkeypatch.setattr(tenant_mod, "drain_side_seat", _drain_side)
    _seat(registry, "media_1", "media")
    _seat(registry, "broker_1", "device_broker")
    _observe(registry, "h1", ["media_1", "broker_1"])

    report = roll.roll_pass()

    assert sorted(drained) == [("device_broker", "broker_1"), ("media", "media_1")]
    assert {o["action"] for o in report["tenants"]["acme"]} == {"released"}


class _NoLock:
    def __init__(self, *_a: Any, **_k: Any) -> None:
        pass

    def __enter__(self) -> "_NoLock":
        return self

    def __exit__(self, *_a: Any) -> None:
        return None


class _Backend:
    capabilities = frozenset({Capability.HIBERNATE})

    def seat_capabilities(self, seat_id):
        return frozenset(self.capabilities)

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.calls: List[Any] = []

    def hibernate_seat(self, seat_id: str, tid: str, *, force: bool = False) -> Dict[str, Any]:
        self.calls.append(("hibernate_worker", seat_id))
        return {"success": self.ok, "outcome": "hibernated" if self.ok else "", "error": None if self.ok else "quiesce timed out"}


def test_a_drained_worker_leaves_routing_first_and_its_record_goes(registry: SeatRegistry,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _Backend()
    order: List[Any] = []
    monkeypatch.setattr(tenant_mod, "_TenantSeatLock", _NoLock)
    monkeypatch.setattr(tenant_mod, "publish_now", lambda reason, **_kw: None)
    monkeypatch.setattr(tenant_mod, "_leave_routing", lambda _tenant, ids, reason: order.append(("leave", ids)))
    monkeypatch.setattr(tenant_mod, "_retire_row", lambda readiness, seat_id: order.append(("retire", seat_id)))
    monkeypatch.setattr(tenant_mod, "_back_to_routing", lambda _tenant, ids: order.append(("back", ids)) or ids)
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: object())
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service",
                        lambda: type("L", (), {"_backend": backend})())
    _seat(registry, "core_w1", "worker")

    out = tenant_mod.drain_worker_seat("acme", "core_w1")

    assert out["success"] and out["method"] == "hibernated"
    assert order == [("leave", ["core_w1"]), ("retire", "core_w1")] and backend.calls == [("hibernate_worker", "core_w1")]
    assert registry.get("core_w1") is None  # its snapshot is the older build: nothing restores it

    backend.ok = False
    _seat(registry, "core_w2", "worker")
    out = tenant_mod.drain_worker_seat("acme", "core_w2")
    assert not out["success"] and "quiesce timed out" in out["error"]
    assert order[-1] == ("back", ["core_w2"]) and registry.get("core_w2") is not None


def test_the_replacement_is_the_ensure_command_sent_as_the_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """A blank restored for the tenant needs the command's claim; the seat function alone cannot claim it."""
    from motet.core.workers.command_invoker import new_global_invoker

    sent: List[Any] = []

    def _execute(command: Any, target_worker_id: Any = None, **_kw: Any) -> Dict[str, Any]:
        sent.append((command, target_worker_id))
        return {"status": "completed", "result": {"status": "success", "data": {"worker_id": "core_new", "path": "claim"}}}

    monkeypatch.setattr(new_global_invoker, "execute_command", _execute)
    monkeypatch.setattr(new_global_invoker, "initialize", lambda: None)
    assert roll.ensure_replacement_worker("acme", "core_new") == {"worker_id": "core_new", "path": "claim"}
    (command, target), = sent
    ctx = command.distributed_context
    assert target == "platform" and ctx.tenant_id == "platform" and ctx.principal_id == "system:seat-roll"
    assert command.data.tenant_id == "acme" and command.data.worker_id == "core_new"

    monkeypatch.setattr(new_global_invoker, "execute_command", lambda c, target_worker_id=None, **k: {
        "status": "completed", "result": {"status": "error", "error": {"type": "x", "message": "no blank"}}})
    with pytest.raises(RuntimeError, match="no blank"):
        roll.ensure_replacement_worker("acme", "core_new")


def test_a_replacement_answer_without_its_worker_keeps_the_old_one(registry: SeatRegistry, calls: Dict[str, List[Any]],
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """No guessing the new worker's id from what was asked: an answer without it is a failed surge."""
    monkeypatch.setattr(roll, "ensure_replacement_worker", lambda tid, worker_id: {})
    _seat(registry, "core_w1", "worker")
    _observe(registry, "h1", ["core_w1"])
    (done,) = roll.roll_pass()["tenants"]["acme"]
    assert done["action"] == "kept" and "worker_id" in done["error"] and calls["drain"] == []


def test_a_release_that_fails_is_kept_with_its_error(registry: SeatRegistry, calls: Dict[str, List[Any]],
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tenant_mod, "release_workspace_seat",
                        lambda **kw: {"success": False, "error": "host unreachable"})
    _seat(registry, "workspace_1", "workspace")
    _observe(registry, "h1", ["workspace_1"])
    (done,) = roll.roll_pass()["tenants"]["acme"]
    assert done == {"seat_id": "workspace_1", "role": "workspace", "action": "kept", "error": "host unreachable"}


def test_the_status_reads_the_observations_once_and_names_what_no_record_names(registry: SeatRegistry,
                                                                               capsys: Any) -> None:
    import json

    assert roll.roll_status() == {"observed": False, "seats": [], "waiting": {}, "unknown": []}
    _seat(registry, "core_w1", "worker")
    _seat(registry, "core_w2", "worker")
    registry.record_release("core_w2", "hibernated")  # stopping, not unknown
    _observe(registry, "h1", ["core_w1", "core_w2", "core_ghost"])
    status = roll.roll_status()
    assert status["observed"] and [s["seat_id"] for s in status["seats"]] == ["core_w1"]
    assert status["unknown"] == ["core_ghost"]
    assert roll.main(["status"]) == 0
    line = capsys.readouterr().out.strip().splitlines()[-1]
    assert line.startswith("ROLL_STATUS ") and json.loads(line[len("ROLL_STATUS "):]) == status
    assert roll.main([]) == 2



def test_an_mcp_server_seat_is_released_when_its_tenant_is_quiet(
        registry: SeatRegistry, calls: Dict[str, List[Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """It serves its own link; the next call's ensure starts it on this build."""
    released: List[Any] = []

    def _release(**kw: Any) -> Dict[str, Any]:
        released.append((kw["seat_id"], kw["keep_memory"]))
        return {"success": True}

    monkeypatch.setattr(tenant_mod, "release_mcp_server_seat", _release)
    _seat(registry, "mcp_link", "mcp_server", instance_key="weather:acme")
    _observe(registry, "h1", ["mcp_link"])

    monkeypatch.setattr(roll, "_quiet", lambda tid, reg: False)
    (waiting,) = roll.roll_pass()["tenants"]["acme"]
    assert waiting["action"] == "waiting" and released == []

    monkeypatch.setattr(roll, "_quiet", lambda tid, reg: True)
    (done,) = roll.roll_pass()["tenants"]["acme"]
    assert done["action"] == "released" and released == [("mcp_link", False)]
