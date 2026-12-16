"""
Motet - Hosted Bundle Seat Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    A tenant's seat for a hosted bundle (motet.core.distributed.seats.tenant):
    ``ensure_bundle_seat`` starts it from the bundle's pinned image on a
    backend that can, and waits until it serves ``bundle:<id>``; the
    tenant's worker-seat accounting skips it; ``release_side_seats`` releases it
    with the tenant. Both publish the roster groups (ensure once the seat is
    ready; park once the seat is marked terminating and before the stop,
    removing its row after). A park
    that finds commands the seat never read on its stream wakes it again;
    ``unread_commands`` counts only entries past the group's last delivery.
    A bundle seat's ensure, retire and park take the seat's own lock, not
    the tenant's: a release holding the tenant's lock does not hold a wake
    back, a park skips a seat whose ensure is under way (``kept``), and a
    park the backend refuses puts the seat back in routing. A seat the
    host runs that routing skips (a drain that failed part way) is drained
    and started again by the ensure, not waited on; when that drain fails
    the ensure fails at once. A tools package on several seats starts them
    side by side, each under its own lock (``bundle_seat_ids``: the first
    keeps the one-seat id); an extra that does not start is reported and
    the first one's failure fails the ensure; seats past a lower count are
    retired; retiring the bundle retires every seat; a released extra wakes
    by its own id. An extra seat starts only within the organization's seat
    budget; the first always starts.

Dependencies:
    - pytest: test runner
    - tests/fixtures/memory_redis.MemoryRedis: the bundle registry, the catalog and the seat registry

Usage:
    pytest tests/unit/distributed/test_bundle_seats.py -q

Notes:
    - The tenant lock and the seat locks are fakes: a name in ``held`` is
      taken by someone else; readiness and the lifecycle backend are fakes.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Set
from unittest.mock import Mock

import pytest

from motet.core.distributed.seats import tenant as seats
from motet.core.distributed.seats.backends import Capability, SeatStart
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.distributed.worker_readiness import WorkerState
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.readiness_listings import fleet_readiness

IMAGE = "localhost:5050/motet-bundle-worker-sales@sha256:" + "a" * 64


class _Info:
    def __init__(self, worker_id: str, assigned: str, serves: List[str], state: WorkerState = WorkerState.READY):
        self.worker_id = worker_id
        self.assigned_tenant_id = assigned
        self.serves = serves
        self.state = state


class _Backend:
    """Docker-shaped: starts bundle seats and discards them at release (no hibernate)."""

    registry_host_id = "docker-local"
    capabilities = frozenset({Capability.HOST_OBSERVATION})

    def seat_capabilities(self, seat_id):
        return frozenset(self.capabilities)

    def __init__(self) -> None:
        self.started: List[Dict[str, Any]] = []
        self.stopped: List[str] = []

    def start_seat(self, start: SeatStart) -> Dict[str, Any]:
        self.started.append({"seat_id": start.seat_id, "tenant_id": start.tenant_id, "concurrency": start.concurrency,
                             **start.options})
        return {"success": True, "method": "docker_run", "container": f"motet-seat-{start.seat_id}"}

    def stop_seat(self, seat_id: str, timeout_seconds: int = 30, *, tenant_id: str = "", force: bool = False) -> Dict[str, Any]:
        self.stopped.append(seat_id)
        return {"success": True, "outcome": "discarded"}


# The tenant lock and each seat's own lock: a name in ``held`` is taken by someone else.
held: Set[str] = set()
taken: List[str] = []


def _lock(name: str) -> Any:
    if name in held:
        return None
    taken.append(name)
    return Mock()


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    held.clear()
    taken.clear()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: client)
    monkeypatch.setattr(seats, "_acquire_seat_lock", lambda tid, _ttl: _lock(f"tenant:{tid}"))
    monkeypatch.setattr(seats, "_acquire_one_seat_lock", lambda sid, _ttl: _lock(f"seat:{sid}"))
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry.__init__", lambda self, *a, **k: None)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry.get_domain",
                        lambda self, tid: SimpleNamespace(tenant_id=tid, slots_per_worker=2) if tid == "acme" else None)
    return client


def _hosted(redis: MemoryRedis, image: str = IMAGE) -> None:
    """acme has the hosted bundle installed, pinned to ``image``."""
    from tests.fixtures.bundle_installs import install_bundle

    install_bundle(redis, "sales", "1.0.0", tenants=["acme"], hosted=True,
                   catalog={"type": "tools", "namespace": "sales", "exec": {"worker_image_ref": image}})


def _lifecycle(monkeypatch: pytest.MonkeyPatch, backend: Any) -> Mock:
    lifecycle = Mock()
    lifecycle._backend = backend
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)
    return lifecycle


def _readiness(monkeypatch: pytest.MonkeyPatch, workers: Dict[str, _Info]) -> Mock:
    readiness = fleet_readiness(workers)
    readiness.get_worker_info.side_effect = lambda wid: workers.get(wid)
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
    monkeypatch.setattr(seats, "_trusted_assignments", lambda ws: {w: i.assigned_tenant_id for w, i in ws.items()})
    monkeypatch.setattr(seats, "_is_ghost_seat", lambda info: False)
    return readiness


def test_a_bundle_seat_starts_from_the_pinned_image_and_waits_for_its_bundle(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _hosted(redis)
    backend = _Backend()
    lifecycle = _lifecycle(monkeypatch, backend)
    seat_id = seats.bundle_seat_id("acme", "sales")
    _readiness(monkeypatch, {seat_id: _Info(seat_id, "acme", ["bundle:sales"])})

    out = seats.ensure_bundle_seat(tenant_id="ACME", bundle_id="sales", requested_by="publish", wait_timeout_seconds=1)
    assert out["worker_id"] == seat_id and seat_id.startswith("bundle_") and out["image_ref"] == IMAGE
    assert backend.started == [{"seat_id": seat_id, "tenant_id": "acme", "bundle_id": "sales",
                                "image_ref": IMAGE, "namespace": "sales", "concurrency": 2, "size_class": "medium"}]
    lifecycle._stamp_lifecycle.assert_called_once()
    assert seats.bundle_seat_id("acme", "sales") == seat_id != seats.bundle_seat_id("globex", "sales")


def test_a_bundle_seat_that_does_not_serve_its_bundle_fails(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _hosted(redis)
    _lifecycle(monkeypatch, _Backend())
    seat_id = seats.bundle_seat_id("acme", "sales")
    _readiness(monkeypatch, {seat_id: _Info(seat_id, "acme", ["core", "mcp"])})
    with pytest.raises(RuntimeError, match="does not serve bundle:sales"):
        seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales", wait_timeout_seconds=1)


def test_ensure_refuses_what_it_cannot_start(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _lifecycle(monkeypatch, _Backend())
    with pytest.raises(RuntimeError, match="no install of bundle 'sales' with code"):
        seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales")
    _hosted(redis, image="localhost:5050/motet-bundle-worker-sales:1.0.0")
    with pytest.raises(RuntimeError, match="no pinned worker image"):
        seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales")
    with pytest.raises(RuntimeError, match="no compute domain"):
        seats.ensure_bundle_seat(tenant_id="globex", bundle_id="sales")


def test_a_bundle_seat_is_not_one_of_the_tenants_worker_seats(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _readiness(monkeypatch, {
        "bundle_1": _Info("bundle_1", "acme", ["bundle:sales"]),
        "core_w_1": _Info("core_w_1", "acme", ["core", "mcp"]),
    })
    assert seats.tenant_ready_seats("acme") == ["core_w_1"]
    assert seats._find_existing_seat("acme", None).worker_id == "core_w_1"
    _readiness(monkeypatch, {"bundle_1": _Info("bundle_1", "acme", ["bundle:sales"])})
    assert seats.tenant_ready_seats("acme") == [] and seats._find_existing_seat("acme", None) is None


def test_bundle_seats_park_with_the_tenant(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        registry.record_start("bundle_1", role="bundle", tenant_id="acme", host_id="docker-local",
                              fields={"bundle_id": "sales"})
        registry.record_start("bundle_2", role="bundle", tenant_id="globex", host_id="docker-local",
                              fields={"bundle_id": "sales"})
        registry.record_start("core_w_1", role="worker", tenant_id="acme", host_id="docker-local")
        readiness = _readiness(monkeypatch, {})
        backend = _Backend()
        out = seats.release_side_seats("acme", backend, role="bundle")["bundle"]
        assert out == {"released": ["bundle_1"], "outcomes": {"bundle_1": "discarded"}, "errors": {}}
        assert backend.stopped == ["bundle_1"]
        readiness.remove_worker.assert_called_once_with("bundle_1")
    finally:
        set_seat_registry(None)


def test_a_backend_that_hibernates_bundle_seats_hibernates_them_on_release(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        registry.record_start("bundle_1", role="bundle", tenant_id="acme", host_id="fc-host-1",
                              fields={"bundle_id": "sales"})
        _readiness(monkeypatch, {})
        hibernated: List[str] = []
        backend = SimpleNamespace(
            registry_host_id="fc-host-1", capabilities={Capability.HIBERNATE},
            seat_capabilities=lambda sid: {Capability.HIBERNATE},
            hibernate_seat=lambda sid, tid, force=False: hibernated.append(sid) or {"success": True, "outcome": "hibernated"},
        )
        assert seats.release_side_seats("acme", backend, role="bundle")["bundle"] == {
            "released": ["bundle_1"], "outcomes": {"bundle_1": "hibernated"}, "errors": {}}
        assert hibernated == ["bundle_1"]
    finally:
        set_seat_registry(None)


def test_ensure_and_park_publish_the_roster_so_routing_sees_them(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    order: List[str] = []
    monkeypatch.setattr(seats, "publish_now", lambda reason, **_kw: order.append(f"publish:{reason}"))
    _hosted(redis)
    backend = _Backend()
    _lifecycle(monkeypatch, backend)
    seat_id = seats.bundle_seat_id("acme", "sales")
    readiness = _readiness(monkeypatch, {seat_id: _Info(seat_id, "acme", ["bundle:sales"])})
    seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales", wait_timeout_seconds=1)
    assert order == ["publish:ensure_bundle_seat"]

    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        registry.record_start(seat_id, role="bundle", tenant_id="acme", host_id="docker-local", fields={"bundle_id": "sales"})
        readiness.update_worker_state.side_effect = lambda wid, state: order.append(f"{state.value}:{wid}")
        readiness.remove_worker.side_effect = lambda wid: order.append(f"retire:{wid}")
        backend.stop_seat = lambda sid, *a, **k: order.append(f"stop:{sid}") or {"success": True, "outcome": "discarded"}
        seats.release_side_seats("acme", backend, role="bundle")["bundle"]
    finally:
        set_seat_registry(None)
    # Out of routing and published before the stop; the row goes once it has stopped.
    assert order[1:] == [f"terminating:{seat_id}", "publish:release_bundle_seats", f"stop:{seat_id}", f"retire:{seat_id}"]


def test_a_park_that_raced_a_command_wakes_the_seat_again(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(seats, "publish_now", lambda reason, **_kw: None)
    _hosted(redis)
    backend = _Backend()
    _lifecycle(monkeypatch, backend)
    seat_id = seats.bundle_seat_id("acme", "sales")
    _readiness(monkeypatch, {seat_id: _Info(seat_id, "acme", ["bundle:sales"])})
    monkeypatch.setattr(seats, "unread_commands", lambda sid, redis_client=None: 2 if sid == seat_id else 0)
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        registry.record_start(seat_id, role="bundle", tenant_id="acme", host_id="docker-local", fields={"bundle_id": "sales"})
        out = seats.release_side_seats("acme", backend, role="bundle")["bundle"]
    finally:
        set_seat_registry(None)
    assert out == {"released": [], "outcomes": {seat_id: "discarded"}, "rewoken": [seat_id], "errors": {}}
    assert backend.stopped == [seat_id] and [s["seat_id"] for s in backend.started] == [seat_id]


def test_a_bundle_seat_ensure_and_retire_take_the_seats_own_lock_not_the_tenants(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release holding the tenant's lock (its workers draining) does not hold a bundle wake back."""
    _hosted(redis)
    backend = _Backend()
    backend.discard_seat = lambda sid, volume_id="": {"success": True, "method": "docker_rm", "outcome": "discarded"}
    _lifecycle(monkeypatch, backend)
    seat_id = seats.bundle_seat_id("acme", "sales")
    _readiness(monkeypatch, {seat_id: _Info(seat_id, "acme", ["bundle:sales"])})
    held.add("tenant:acme")

    seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales", wait_timeout_seconds=1)
    seats.discard_bundle_seat(tenant_id="acme", bundle_id="sales", wait_timeout_seconds=1)
    assert taken == [f"seat:{seat_id}", f"seat:{seat_id}"]


def test_a_bundle_seat_ensure_waits_for_another_change_to_the_same_seat(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _hosted(redis)
    _lifecycle(monkeypatch, _Backend())
    seat_id = seats.bundle_seat_id("acme", "sales")
    _readiness(monkeypatch, {seat_id: _Info(seat_id, "acme", ["bundle:sales"])})
    held.add(f"seat:{seat_id}")
    with pytest.raises(seats.SeatLockBusy, match="already in progress"):
        seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales", wait_timeout_seconds=0)


def test_a_park_keeps_a_seat_whose_ensure_is_under_way(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ensure wins: the seat stays up and in routing, and the idle sweep parks it later."""
    monkeypatch.setattr(seats, "publish_now", lambda reason, **_kw: None)
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        for sid, bundle in (("bundle_busy", "sales"), ("bundle_idle", "crm")):
            registry.record_start(sid, role="bundle", tenant_id="acme", host_id="docker-local", fields={"bundle_id": bundle})
        readiness = _readiness(monkeypatch, {})
        backend = _Backend()
        held.add("seat:bundle_busy")
        out = seats.release_side_seats("acme", backend, role="bundle")["bundle"]
    finally:
        set_seat_registry(None)
    assert out == {"released": ["bundle_idle"], "outcomes": {"bundle_idle": "discarded"}, "kept": ["bundle_busy"], "errors": {}}
    assert backend.stopped == ["bundle_idle"]
    assert [c.args[0] for c in readiness.update_worker_state.call_args_list] == ["bundle_idle"]


def test_a_park_the_backend_refuses_puts_the_seat_back_in_routing(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(seats, "publish_now", lambda reason, **_kw: None)
    back: List[List[str]] = []
    monkeypatch.setattr(seats, "_back_to_routing", lambda _tenant, ids: back.append(ids) or ids)
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        registry.record_start("bundle_1", role="bundle", tenant_id="acme", host_id="docker-local",
                              fields={"bundle_id": "sales"})
        _readiness(monkeypatch, {})
        backend = _Backend()
        backend.stop_seat = lambda sid, *a, **k: {"success": False, "error": "host unreachable"}
        out = seats.release_side_seats("acme", backend, role="bundle")["bundle"]
    finally:
        set_seat_registry(None)
    assert out == {"released": [], "errors": {"bundle_1": "host unreachable"}}
    assert back == [["bundle_1"]]


class _Streams:
    """XINFO GROUPS / XRANGE / XLEN over one stream of ids, as Valkey answers them."""

    def __init__(self, ids: List[str], delivered: Any) -> None:
        self.ids, self.delivered = ids, delivered

    def exists(self, key: str) -> int:
        return 1 if self.ids else 0

    def xinfo_groups(self, key: str) -> List[Dict[str, Any]]:
        return [] if self.delivered is None else [{"name": b"motet", "last-delivered-id": self.delivered.encode()}]

    def xlen(self, key: str) -> int:
        return len(self.ids)

    def xrange(self, key: str, min: str, max: str, count: int) -> List[Any]:
        after = min.lstrip("(")
        return [(i, {}) for i in self.ids if tuple(map(int, i.split("-"))) > tuple(map(int, after.split("-")))][:count]


def test_unread_commands_counts_only_what_the_group_never_delivered() -> None:
    assert seats.unread_commands("s", _Streams([], None)) == 0
    assert seats.unread_commands("s", _Streams(["1-0", "2-0"], "2-0")) == 0
    assert seats.unread_commands("s", _Streams(["1-0", "2-0", "3-0"], "1-0")) == 2
    assert seats.unread_commands("s", _Streams(["1-0"], None)) == 1  # queued before the seat ever listened



# --- retiring a withdrawn bundle's seat ---


def test_retiring_a_bundle_seat_takes_it_out_of_routing_then_removes_it(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: List[str] = []
    monkeypatch.setattr(seats, "publish_now", lambda reason, **_kw: order.append(f"publish:{reason}"))
    backend = _Backend()
    backend.discard_seat = lambda sid, volume_id="": order.append(f"discard_seat:{sid}") or {  # type: ignore[attr-defined]
        "success": True, "method": "docker_rm", "outcome": "discarded",
    }
    _lifecycle(monkeypatch, backend)
    seat_id = seats.bundle_seat_id("acme", "sales")
    readiness = _readiness(monkeypatch, {seat_id: _Info(seat_id, "acme", ["bundle:sales"])})
    readiness.update_worker_state.side_effect = lambda wid, state: order.append(f"{state.value}:{wid}")
    readiness.remove_worker.side_effect = lambda wid: order.append(f"row:{wid}")

    out = seats.discard_bundle_seat(tenant_id="ACME", bundle_id="Sales", requested_by="undeploy")

    assert out["worker_id"] == seat_id and out["retire"]["outcome"] == "discarded"
    assert order == [
        f"terminating:{seat_id}", "publish:discard_bundle_seat",
        f"discard_seat:{seat_id}", f"row:{seat_id}", "publish:discard_bundle_seat",
    ]


def test_a_retire_the_backend_refuses_raises_and_keeps_the_row(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(seats, "publish_now", lambda reason, **_kw: None)
    backend = _Backend()
    backend.discard_seat = lambda sid, volume_id="": {"success": False, "error": "docker rm failed"}  # type: ignore[attr-defined]
    _lifecycle(monkeypatch, backend)
    seat_id = seats.bundle_seat_id("acme", "sales")
    readiness = _readiness(monkeypatch, {seat_id: _Info(seat_id, "acme", ["bundle:sales"])})

    with pytest.raises(RuntimeError, match="docker rm failed"):
        seats.discard_bundle_seat(tenant_id="acme", bundle_id="sales")

    readiness.remove_worker.assert_not_called()


def test_a_retire_needs_a_tenant_and_a_bundle(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _lifecycle(monkeypatch, _Backend())
    with pytest.raises(ValueError, match="a tenant and a bundle"):
        seats.discard_bundle_seat(tenant_id="acme", bundle_id="")


class _StuckBackend(_Backend):
    """The host runs the seat but its guest takes no work: a drain that failed part way."""

    capabilities = frozenset({Capability.HIBERNATE, Capability.HOST_OBSERVATION})

    def seat_capabilities(self, seat_id):
        return frozenset(self.capabilities)

    def __init__(self, workers: Dict[str, _Info], *, drain_ok: bool = True) -> None:
        super().__init__()
        self.workers = workers
        self.drain_ok = drain_ok
        self.hibernated: List[str] = []

    def start_seat(self, start: SeatStart) -> Dict[str, Any]:
        self.started.append({"seat_id": start.seat_id})
        if start.seat_id not in self.hibernated:
            return {"success": True, "note": "already_running"}
        self.workers[start.seat_id] = _Info(start.seat_id, start.tenant_id, ["bundle:sales"])  # the woken guest registers
        return {"success": True, "method": "firecracker"}

    def hibernate_seat(self, seat_id: str, tenant_id: str, *, force: bool = False) -> Dict[str, Any]:
        if not self.drain_ok:
            return {"success": False, "error": "All connection attempts failed"}
        self.hibernated.append(seat_id)
        return {"success": True, "method": "hibernate", "outcome": "hibernated"}


@pytest.mark.parametrize("row", [None, WorkerState.TERMINATING])
def test_a_running_bundle_seat_out_of_routing_is_drained_and_started_again(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch, row: Any,
) -> None:
    """dev-ovh 2026-10-15: two ensures each waited 90 s for a row that never came, holding the seat's lock."""
    _hosted(redis)
    seat_id = seats.bundle_seat_id("acme", "sales")
    workers: Dict[str, _Info] = {} if row is None else {seat_id: _Info(seat_id, "acme", ["bundle:sales"], row)}
    backend = _StuckBackend(workers)
    _lifecycle(monkeypatch, backend)
    readiness = _readiness(monkeypatch, workers)
    readiness.remove_worker.side_effect = lambda wid: workers.pop(wid, None)

    out = seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales", wait_timeout_seconds=1)

    assert out["worker_id"] == seat_id and out["start"]["method"] == "firecracker"
    assert backend.hibernated == [seat_id] and len(backend.started) == 2


def test_a_running_bundle_seat_in_routing_is_kept_as_it_is(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _hosted(redis)
    seat_id = seats.bundle_seat_id("acme", "sales")
    workers = {seat_id: _Info(seat_id, "acme", ["bundle:sales"])}
    backend = _StuckBackend(workers)
    _lifecycle(monkeypatch, backend)
    _readiness(monkeypatch, workers)

    out = seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales", wait_timeout_seconds=1)
    assert out["start"]["note"] == "already_running" and backend.hibernated == [] and len(backend.started) == 1


def test_a_stuck_bundle_seat_whose_drain_fails_fails_the_ensure_at_once(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    _hosted(redis)
    backend = _StuckBackend({}, drain_ok=False)
    _lifecycle(monkeypatch, backend)
    _readiness(monkeypatch, {})
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="runs but takes no work, and its release failed: All connection"):
        seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales", wait_timeout_seconds=30)
    assert time.monotonic() - started < 5 and len(backend.started) == 1


# --- several seats per tools package ---


@pytest.fixture
def seat_records() -> Any:
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    yield registry
    set_seat_registry(None)


def _two_seats(redis: MemoryRedis, count: int = 2) -> None:
    """acme runs the hosted tools bundle on ``count`` seats (its version allows 4)."""
    from motet.core.bundles import bundle_registry
    from tests.fixtures.bundle_installs import install_bundle

    install_bundle(redis, "sales", "1.0.0", tenants=["acme"], hosted=True,
                   catalog={"type": "tools", "namespace": "sales", "exec": {"worker_image_ref": IMAGE},
                            "resources": {"min_size": "", "max_seats": 4}})
    bundle_registry.set_seat_settings(redis, "acme", "sales", {"count": count})


def _record(registry: SeatRegistry, seat_id: str, *, bundle_id: str = "sales") -> None:
    registry.record_start(seat_id, role="bundle", tenant_id="acme", host_id="docker-local", size_class="medium",
                          fields={"bundle_id": bundle_id})


def test_a_bundle_seats_ids_keep_the_first_and_hash_the_rest() -> None:
    ids = seats.bundle_seat_ids("acme", "sales", 3)
    assert ids[0] == seats.bundle_seat_id("acme", "sales") and len(set(ids)) == 3
    assert all(i.startswith("bundle_") for i in ids)
    assert seats.bundle_seat_ids("acme", "sales", 2) == ids[:2]  # stable: a higher count adds, never renames
    assert seats.bundle_seat_ids("acme", "sales", 0) == ids[:1]
    assert set(seats.bundle_seat_ids("globex", "sales", 3)).isdisjoint(ids)


def test_a_tools_package_on_two_seats_starts_both_side_by_side(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch, seat_records: SeatRegistry,
) -> None:
    _two_seats(redis)
    backend = _Backend()
    _lifecycle(monkeypatch, backend)
    first, second = seats.bundle_seat_ids("acme", "sales", 2)
    _readiness(monkeypatch, {s: _Info(s, "acme", ["bundle:sales"]) for s in (first, second)})

    out = seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales", wait_timeout_seconds=1)

    assert out["worker_id"] == first and sorted(out["seats"]) == sorted([first, second]) and out["errors"] == {}
    assert sorted(s["seat_id"] for s in backend.started) == sorted([first, second])
    assert {f"seat:{first}", f"seat:{second}"} <= set(taken)  # each under its own lock
    assert all(s["bundle_id"] == "sales" and s["image_ref"] == IMAGE for s in backend.started)


def test_an_extra_seat_that_does_not_start_is_reported_and_the_package_runs_on_the_first(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch, seat_records: SeatRegistry,
) -> None:
    _two_seats(redis)
    first, second = seats.bundle_seat_ids("acme", "sales", 2)
    backend = _Backend()
    start = backend.start_seat
    backend.start_seat = lambda s: {"success": False, "error": "no room"} if s.seat_id == second else start(s)  # type: ignore[method-assign]
    _lifecycle(monkeypatch, backend)
    _readiness(monkeypatch, {first: _Info(first, "acme", ["bundle:sales"])})

    out = seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales", wait_timeout_seconds=1)

    assert out["worker_id"] == first and out["seats"] == [first]
    assert list(out["errors"]) == [second] and "no room" in out["errors"][second]


def test_an_extra_seat_past_the_seat_budget_is_not_started_and_the_first_always_is(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch, seat_records: SeatRegistry,
) -> None:
    from motet.core.distributed.seats import seat_budget

    _two_seats(redis)
    first, second = seats.bundle_seat_ids("acme", "sales", 2)
    seat_records.record_start("core_1", role="worker", tenant_id="acme", host_id="docker-local", size_class="large")
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.get_tenant_domain",
                        lambda tid: SimpleNamespace(tenant_id=tid, tier="standard", seat_budget_gib=2))
    monkeypatch.setattr(seat_budget, "_acquire_budget_lock", lambda tid: Mock())
    backend = _Backend()
    _lifecycle(monkeypatch, backend)
    _readiness(monkeypatch, {first: _Info(first, "acme", ["bundle:sales"])})

    out = seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales", wait_timeout_seconds=1)

    assert [s["seat_id"] for s in backend.started] == [first] and out["seats"] == [first]
    assert list(out["errors"]) == [second] and "seat_budget_full" in out["errors"][second]


def test_the_first_seat_starting_beside_an_extra_counts_against_the_budget(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch, seat_records: SeatRegistry,
) -> None:
    """motet_dev 2026-11-09: a Docker first seat has no record until it is up, so the extra did not count it."""
    from motet.core.distributed.seats import seat_budget

    _two_seats(redis)
    first, second = seats.bundle_seat_ids("acme", "sales", 2)
    seat_records.record_start("valkey_1", role="valkey", tenant_id="acme", host_id="docker-local", size_class="xsmall")
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.get_tenant_domain",
                        lambda tid: SimpleNamespace(tenant_id=tid, tier="standard", seat_budget_gib=2))
    monkeypatch.setattr(seat_budget, "_acquire_budget_lock", lambda tid: Mock())
    backend = _Backend()
    _lifecycle(monkeypatch, backend)
    _readiness(monkeypatch, {first: _Info(first, "acme", ["bundle:sales"])})

    out = seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales", wait_timeout_seconds=1)

    assert out["seats"] == [first] and "seat_budget_full" in out["errors"][second]
    assert "another seat for sales needs 1 GiB. The package runs on fewer seats" in out["errors"][second]


def test_the_first_seat_that_does_not_start_fails_the_ensure(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch, seat_records: SeatRegistry,
) -> None:
    _two_seats(redis)
    first, second = seats.bundle_seat_ids("acme", "sales", 2)
    backend = _Backend()
    start = backend.start_seat
    backend.start_seat = lambda s: {"success": False, "error": "host full"} if s.seat_id == first else start(s)  # type: ignore[method-assign]
    _lifecycle(monkeypatch, backend)
    _readiness(monkeypatch, {second: _Info(second, "acme", ["bundle:sales"])})

    with pytest.raises(RuntimeError, match="host full"):
        seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales", wait_timeout_seconds=1)


def test_a_lower_count_retires_the_surplus_seats_at_the_next_ensure(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch, seat_records: SeatRegistry,
) -> None:
    _two_seats(redis, count=1)
    first, second, third = seats.bundle_seat_ids("acme", "sales", 3)
    for seat_id in (second, third):
        _record(seat_records, seat_id)
    _record(seat_records, seats.bundle_seat_ids("acme", "crm", 2)[1], bundle_id="crm")  # another bundle's: kept
    monkeypatch.setattr(seats, "publish_now", lambda reason, **_kw: None)
    backend = _Backend()
    discarded: List[str] = []
    backend.discard_seat = lambda sid, volume_id="": discarded.append(sid) or {"success": True}  # type: ignore[attr-defined]
    _lifecycle(monkeypatch, backend)
    _readiness(monkeypatch, {first: _Info(first, "acme", ["bundle:sales"])})

    out = seats.ensure_bundle_seat(tenant_id="acme", bundle_id="sales", wait_timeout_seconds=1)

    assert [s["seat_id"] for s in backend.started] == [first]
    assert sorted(out["retired"]) == sorted(discarded) == sorted([second, third])


def test_retiring_a_bundle_retires_every_one_of_its_seats(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch, seat_records: SeatRegistry,
) -> None:
    first, second = seats.bundle_seat_ids("acme", "sales", 2)
    _record(seat_records, second)  # the first seat never started: it is retired by its id all the same
    monkeypatch.setattr(seats, "publish_now", lambda reason, **_kw: None)
    backend = _Backend()
    discarded: List[str] = []
    backend.discard_seat = lambda sid, volume_id="": discarded.append(sid) or {  # type: ignore[attr-defined]
        "success": True, "method": "docker_rm", "outcome": "discarded"}
    _lifecycle(monkeypatch, backend)
    _readiness(monkeypatch, {})

    out = seats.discard_bundle_seat(tenant_id="acme", bundle_id="sales")

    assert discarded == [first, second] and out["retired"] == [first, second] and out["worker_id"] == first


def test_a_released_extra_seat_wakes_again_by_its_own_id(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch, seat_records: SeatRegistry,
) -> None:
    _two_seats(redis)
    second = seats.bundle_seat_ids("acme", "sales", 2)[1]
    backend = _Backend()
    _lifecycle(monkeypatch, backend)
    _readiness(monkeypatch, {second: _Info(second, "acme", ["bundle:sales"])})

    seats._rewake_bundle_seat("acme", SimpleNamespace(seat_id=second, fields={"bundle_id": "sales"}), backend)

    assert [s["seat_id"] for s in backend.started] == [second]
