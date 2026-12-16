"""
Motet - Stored-data migration catch-up at a tenant's wake: tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    Unit tests for ``motet.core.data_migrations.at_wake`` and the two
    places it runs: a woken tenant whose stamp equals the stack's
    generation costs one comparison (no record read, no lease); one behind
    runs its pending ``at_wake`` migrations under its lease before the seat
    starts, leaves ``background`` ones for the pass, and is stamped only
    when nothing at all is left; a lease the pass holds is waited for and
    the pass's work is seen; a failure raises (fail closed) and the wake
    parks the Valkey again; with sleep off nothing runs and the gate keeps
    its one ``EXISTS``; the wake runs it the same way whatever backend
    started the Valkey. Also the registry's classification and the
    runner's generation (written even when a stamp fails, salted by a
    rerun that leaves tenants pending).

Dependencies:
    - pytest, structlog.testing
    - motet.core.data_migrations: at_wake, catch_up, record, runner, tenant_level
    - motet.core.records.tenant_restore: the gate at every seat start
    - motet.core.distributed.tenant_valkeys: the wake (``provision_tenant_valkey``)

Usage:
    pytest tests/unit/core/data_migrations/test_at_wake.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set

import pytest
from structlog.testing import capture_logs

from motet.core.data_migrations import at_wake
from motet.core.data_migrations.base import BACKGROUND, DataMigration, MigrationContext
from motet.core.data_migrations.record import MemoryDataMigrationRecord
from motet.core.data_migrations.runner import INDEX_CHECK_ID
from motet.core.data_migrations.tenant_level import STACK_KEY, tenant_level_key

pytestmark = pytest.mark.unit

CURRENT = {"store": "memory", "key": "acme:mem:default:m1", "status": "current"}
GEN = "gen-9"


class _Valkey:
    """Get/set/mget over one dict, counting each call (a call is one round trip)."""

    def __init__(self) -> None:
        self.data: Dict[str, Any] = {}
        self.calls: List[str] = []

    def get(self, key: str) -> Any:
        self.calls.append("get")
        return self.data.get(key)

    def set(self, key: str, value: Any, nx: bool = False) -> None:
        self.calls.append("set")
        self.data[key] = value

    def mget(self, keys: List[str]) -> List[Any]:
        self.calls.append("mget")
        return [self.data.get(k) for k in keys]

    def exists(self, *keys: str) -> int:
        self.calls.append("exists")
        return sum(1 for k in keys if k in self.data)


class _Record(MemoryDataMigrationRecord):
    """The memory record, counting reads of the pending rows."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    def pending(self, tenant_id: Optional[str] = None) -> Dict[str, List[str]]:
        self.reads += 1
        return super().pending(tenant_id)


class _World:
    """Sleep on, the platform Valkey, leases, stamps and the order things happen in."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, sleep: bool = True) -> None:
        import motet.core.data_migrations.tenant_level as tenant_level
        import motet.core.distributed.redis_manager as redis_manager
        import motet.core.workers.concurrency_primitives as primitives

        if sleep:
            monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "1")
        else:
            monkeypatch.delenv("MOTET_TENANT_VALKEY_SLEEP", raising=False)
        monkeypatch.delenv(at_wake.ENV_WAIT, raising=False)
        self.platform = _Valkey()
        self.platform.data[STACK_KEY] = GEN
        self.held: Set[str] = set()
        self.lease_tries = 0
        self.order: List[str] = []
        self.stamped: List[tuple] = []
        # Called on each failed try for a held lease (the holder's work).
        self.while_held: Any = None
        self.record = _Record()
        world = self

        class _Lease:
            def __init__(self, key: str) -> None:
                self.key = key

            def release_sync(self) -> None:
                world.held.discard(self.key)

        def _acquire(client_id: str, lock_key: str, lock_value: Any = None, ttl_seconds: int = 90) -> Any:
            world.lease_tries += 1
            if lock_key in world.held:
                if world.while_held is not None:
                    world.while_held(lock_key)
                return None
            world.held.add(lock_key)
            return _Lease(lock_key)

        monkeypatch.setattr(redis_manager, "acquire_distributed_lock_sync", _acquire)
        monkeypatch.setattr(primitives, "worker_sleep", lambda seconds: None)
        monkeypatch.setattr(at_wake, "_platform_client", lambda: world.platform)
        monkeypatch.setattr(tenant_level, "stamp",
                            lambda redis, tenants, gen: world.stamped.append((sorted(tenants), gen)) or 1)
        monkeypatch.setattr(at_wake, "_GENERATION", {"at": -1e9, "value": None})

    def migration(self, migration_id: str, *, background: bool = False, fails: bool = False) -> DataMigration:
        world = self

        def _run(ctx: MigrationContext, apply: bool) -> List[Dict[str, Any]]:
            from motet.core.distributed.tenant_valkey_sleep import waking_scope

            assert apply and waking_scope() == frozenset({"acme"}) and ctx.tenants == ["acme"]
            world.order.append(f"migrate:{migration_id}")
            if fails:
                raise RuntimeError("boom")
            return [dict(CURRENT)]

        return DataMigration(id=migration_id, description=migration_id, run=_run,
                             catch_up=BACKGROUND if background else "at_wake")

    def ctx(self) -> MigrationContext:
        return MigrationContext(redis=self.platform, encryption_service=object())

    def wire(self, monkeypatch: pytest.MonkeyPatch, registry: List[DataMigration]) -> None:
        """What the gate and the wake reach without arguments: this record, registry and stores."""
        import motet.core.data_migrations.runner as runner

        monkeypatch.setattr(at_wake, "_record", lambda record: self.record)
        monkeypatch.setattr(at_wake, "_registry", lambda registry_=None: registry)
        monkeypatch.setattr(runner, "stack_context", lambda tenants=None: self.ctx())


def _call(world: _World, registry: List[DataMigration], stamp: Optional[str], **kw: Any) -> at_wake.WakeCatchUp:
    return at_wake.catch_up_at_wake("acme", stamp=stamp, record=world.record, ctx=world.ctx(), registry=registry,
                                    check_indexes=lambda redis, apply, tenants: [], **kw)


# --- the common case: one comparison ---


def test_a_tenant_whose_stamp_is_the_stacks_generation_reads_no_record_and_takes_no_lease(
        monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    world.record.add_pending("0035_a", ["acme"])  # never read: the stamp says nothing is pending

    result = _call(world, [world.migration("0035_a")], GEN, stack=GEN, stack_fresh=True)
    assert result.outcome == "current"
    assert world.record.reads == 0 and world.lease_tries == 0 and world.platform.calls == []

    # At a seat start the generation comes from the cache: one platform read per cache window, then none.
    assert _call(world, [], GEN).outcome == "current" and world.platform.calls == []  # the wake's read filled it
    monkeypatch.setattr(at_wake, "_GENERATION", {"at": -1e9, "value": None})
    assert _call(world, [], GEN).outcome == "current" and world.platform.calls == ["get"]
    assert _call(world, [], GEN).outcome == "current" and world.platform.calls == ["get"]


def test_a_cached_generation_older_than_the_stamp_is_checked_fresh_before_any_row_is_read(
        monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    at_wake.remember_generation("gen-8")  # cached before a run wrote gen-9
    assert _call(world, [], GEN).outcome == "current"
    assert world.platform.calls == ["get"] and world.record.reads == 0


def test_a_tenant_behind_with_nothing_pending_is_stamped_so_its_next_wake_is_one_read(
        monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    result = _call(world, [], None, stack=GEN, stack_fresh=True)  # a new tenant, or a Valkey that lost its data
    assert result.outcome == "stamped" and result.stamped and world.stamped == [(["acme"], GEN)]
    assert world.record.reads == 1 and world.lease_tries == 0


# --- behind: at_wake runs, background waits ---


def test_pending_at_wake_migrations_run_in_registry_order_under_the_lease_then_the_tenant_is_stamped(
        monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    registry = [world.migration("0035_a"), world.migration("0036_b"), world.migration("0037_c")]
    for mid in ("0037_c", INDEX_CHECK_ID, "0035_a"):
        world.record.add_pending(mid, ["acme"])

    result = _call(world, registry, "gen-8", stack=GEN, stack_fresh=True)
    assert result.outcome == "caught_up" and result.ran == ["0035_a", "0037_c", INDEX_CHECK_ID]
    assert world.order == ["migrate:0035_a", "migrate:0037_c"]
    assert world.record.pending() == {} and result.stamped and world.stamped == [(["acme"], GEN)]
    assert not world.held  # the lease is released


def test_background_migrations_are_left_for_the_pass_and_the_tenant_is_not_stamped(
        monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    registry = [world.migration("0035_a"), world.migration("0036_reembed", background=True),
                world.migration("0037_c")]
    for mid in ("0035_a", "0036_reembed", "0037_c"):
        world.record.add_pending(mid, ["acme"])

    result = _call(world, registry, "gen-8", stack=GEN, stack_fresh=True)
    assert result.ran == ["0035_a", "0037_c"] and result.left == ["0036_reembed"]
    assert "migrate:0036_reembed" not in world.order
    assert world.record.pending() == {"acme": ["0036_reembed"]} and not result.stamped and world.stamped == []

    # Only background rows (and one this build does not hold): no lease, nothing run.
    world.record.add_pending("0099_newer_build", ["acme"])
    tries = world.lease_tries
    again = _call(world, registry, "gen-8", stack=GEN, stack_fresh=True)
    assert again.outcome == "background_left" and again.left == ["0036_reembed", "0099_newer_build"]
    assert world.lease_tries == tries and world.stamped == []


def test_a_wake_waits_for_the_lease_the_pass_holds_and_then_sees_its_work_done(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.data_migrations.catch_up import lease_key

    world = _World(monkeypatch)
    registry = [world.migration("0035_a")]
    world.record.add_pending("0035_a", ["acme"])
    world.held.add(lease_key("acme"))
    tries: List[int] = []

    def _pass_working(key: str) -> None:
        tries.append(1)
        if len(tries) == 3:  # the pass finishes the tenant and releases its lease
            world.record.clear_pending("acme", ["0035_a"])
            world.held.discard(key)

    world.while_held = _pass_working
    result = _call(world, registry, "gen-8", stack=GEN, stack_fresh=True)
    assert result.outcome == "caught_up" and result.ran == [] and world.order == []
    assert len(tries) == 3 and result.stamped and world.stamped == [(["acme"], GEN)]


def test_a_lease_held_past_the_wait_fails_the_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.data_migrations.catch_up import lease_key

    world = _World(monkeypatch)
    world.record.add_pending("0035_a", ["acme"])
    world.held.add(lease_key("acme"))
    with pytest.raises(at_wake.TenantWakeMigrationFailed) as failed:
        _call(world, [world.migration("0035_a")], "gen-8", stack=GEN, stack_fresh=True, wait_seconds=0)
    assert failed.value.migration_id == "lease" and failed.value.code == "tenant_wake_failed"
    assert world.order == [] and world.record.pending() == {"acme": ["0035_a"]}


# --- failure: fail closed ---


def test_a_failing_at_wake_migration_fails_the_wake_keeps_its_rows_and_raises_the_alarm(
        monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    registry = [world.migration("0035_a"), world.migration("0036_b", fails=True), world.migration("0037_c")]
    for mid in ("0035_a", "0036_b", "0037_c"):
        world.record.add_pending(mid, ["acme"])

    with capture_logs() as logs, pytest.raises(at_wake.TenantWakeMigrationFailed) as failed:
        _call(world, registry, "gen-8", stack=GEN, stack_fresh=True)
    assert failed.value.migration_id == "0036_b" and failed.value.retryable
    assert world.order == ["migrate:0035_a", "migrate:0036_b"]
    assert world.record.pending() == {"acme": ["0036_b", "0037_c"]} and world.stamped == [] and not world.held
    alarms = [e for e in logs if e["event"] == "tenant_valkey_migration_failed"]
    assert alarms and alarms[0]["log_level"] == "error" and alarms[0]["at"] == "wake"


def test_a_record_that_cannot_be_read_fails_the_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)

    def _down(tenant_id: Optional[str] = None) -> Dict[str, List[str]]:
        raise ConnectionError("catalog unavailable")

    monkeypatch.setattr(world.record, "pending", _down)
    with pytest.raises(at_wake.TenantWakeMigrationFailed) as failed:
        _call(world, [], "gen-8", stack=GEN, stack_fresh=True)
    assert "catalog unavailable" in failed.value.reason


# --- sleep off, the platform's own, the pass's own wake ---


def test_with_sleep_off_nothing_is_read_or_run(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, sleep=False)
    world.record.add_pending("0035_a", ["acme"])
    assert _call(world, [world.migration("0035_a")], None).outcome == "sleep_off"
    assert world.record.reads == 0 and world.platform.calls == [] and world.lease_tries == 0


def test_the_platforms_own_tenants_and_the_passs_own_wake_are_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    assert at_wake.catch_up_at_wake("platform", stamp=None).outcome == "platform_own"
    with at_wake.catching_up("acme"):
        assert _call(world, [], None).outcome == "own_catch_up"
    assert world.record.reads == 0 and world.lease_tries == 0


def test_the_passs_catch_up_wakes_its_tenant_without_waiting_on_its_own_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    import motet.core.distributed.tenant_valkey_sleep as sleep
    from motet.core.data_migrations import catch_up

    world = _World(monkeypatch)
    world.wire(monkeypatch, [world.migration("0035_a")])
    world.record.add_pending("0035_a", ["acme"])
    outcomes: List[str] = []

    def _wake(tid: str) -> Dict[str, Any]:  # the real wake runs the catch-up after its fence
        outcomes.append(at_wake.catch_up_at_wake(tid, stamp=None).outcome)
        return {"tenant_id": tid}

    monkeypatch.setattr(sleep, "valkey_asleep", lambda tid, registry=None: True)
    monkeypatch.setattr(sleep, "wake", _wake)
    monkeypatch.setattr(sleep, "sleep_now", lambda tid, registry=None: "asleep")
    result = catch_up.catch_up_tenant(world.ctx(), world.record, "acme", registry=[world.migration("0035_a")],
                                      check_indexes=lambda redis, apply, tenants: [])
    assert outcomes == ["own_catch_up"] and result.caught_up and result.ran == ["0035_a"]


# --- the gate at every seat start ---


def test_the_gate_is_one_mget_with_sleep_on_and_one_exists_with_it_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.records import change_log, tenant_restore

    world = _World(monkeypatch)
    world.wire(monkeypatch, [])
    tenant = _Valkey()
    tenant.data[change_log.built_marker_key("acme")] = "1"
    tenant.data[tenant_level_key("acme")] = GEN
    world.platform.calls.clear()
    assert tenant_restore.gate_tenant("acme", redis=tenant) is None
    assert tenant.calls == ["mget"] and world.platform.calls == ["get"] and world.record.reads == 0
    assert tenant_restore.gate_tenant("acme", redis=tenant) is None
    assert tenant.calls == ["mget", "mget"] and world.platform.calls == ["get"]  # the generation is cached

    monkeypatch.delenv("MOTET_TENANT_VALKEY_SLEEP")
    tenant.calls.clear()
    assert tenant_restore.gate_tenant("acme", redis=tenant) is None
    assert tenant.calls == ["exists"] and world.record.reads == 0


def test_a_seat_starts_only_after_its_tenants_pending_at_wake_migrations_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    import motet.core.distributed.redis_manager as redis_manager
    from motet.core.distributed.seats import lifecycle
    from motet.core.distributed.seats.backends import SeatStart
    from motet.core.records import change_log

    world = _World(monkeypatch)
    world.wire(monkeypatch, [world.migration("0035_a"), world.migration("0036_reembed", background=True)])
    world.record.add_pending("0035_a", ["acme"])
    world.record.add_pending("0036_reembed", ["acme"])
    tenant = _Valkey()
    tenant.data[change_log.built_marker_key("acme")] = "1"
    tenant.data[tenant_level_key("acme")] = "gen-8"  # slept through the run that wrote gen-9
    monkeypatch.setattr(redis_manager, "get_portal_redis_client", lambda name: tenant)
    backend = SimpleNamespace(start_seat=lambda start: world.order.append(f"start:{start.seat_id}") or
                              {"success": True})

    assert lifecycle.start_gated(backend, SeatStart(role="worker", seat_id="core_acme1", tenant_id="acme"))["success"]
    assert world.order == ["migrate:0035_a", "start:core_acme1"]
    assert world.record.pending() == {"acme": ["0036_reembed"]} and world.stamped == []


def test_a_seat_start_fails_closed_when_a_pending_migration_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    import motet.core.distributed.redis_manager as redis_manager
    from motet.core.distributed.seats import lifecycle
    from motet.core.distributed.seats.backends import SeatStart
    from motet.core.records import change_log

    world = _World(monkeypatch)
    world.wire(monkeypatch, [world.migration("0035_a", fails=True)])
    world.record.add_pending("0035_a", ["acme"])
    tenant = _Valkey()
    tenant.data[change_log.built_marker_key("acme")] = "1"
    monkeypatch.setattr(redis_manager, "get_portal_redis_client", lambda name: tenant)
    backend = SimpleNamespace(start_seat=lambda start: world.order.append("start") or {"success": True})

    with pytest.raises(at_wake.TenantWakeMigrationFailed):
        lifecycle.start_gated(backend, SeatStart(role="worker", seat_id="core_acme1", tenant_id="acme"))
    assert "start" not in world.order


# --- the wake: every backend, fail closed ---


def _wake_world(monkeypatch: pytest.MonkeyPatch, world: _World, backend_answer: Dict[str, Any],
                stamp: Optional[str]) -> Dict[str, Any]:
    """Patch a Valkey start (on a backend answering ``backend_answer``) and its fence; what happened."""
    import motet.core.distributed.seats.lifecycle as lifecycle
    import motet.core.distributed.seats.tenant as seats_tenant
    import motet.core.distributed.tenant_valkey_sleep as sleep
    import motet.core.distributed.tenant_valkeys as tv
    from tests.fixtures.memory_redis import MemoryRedis

    seen: Dict[str, Any] = {"parked": [], "started": 0}
    platform = MemoryRedis()

    class _Backend:
        def start_seat(self, start: Any) -> Dict[str, Any]:
            seen["started"] += 1
            world.order.append("valkey_started")
            return dict(backend_answer)

        def seat_capabilities(self, seat_id: str) -> frozenset:
            from motet.core.distributed.seats.backends import Capability

            return frozenset({Capability.HIBERNATE}) if backend_answer.get("shelve_as") == "hibernate" else frozenset()

        def _sleep(self, tenant_id: str, force: bool, outcome: str) -> Dict[str, Any]:
            seen["parked"].append((tenant_id, force))
            world.order.append("parked")
            return {"success": True, "outcome": outcome}

        def hibernate_seat(self, seat_id: str, tenant_id: str, *, force: bool = False) -> Dict[str, Any]:
            return self._sleep(tenant_id, force, "hibernated")

        def stop_seat(self, seat_id: str, timeout_seconds: int = 30, *, tenant_id: str = "", force: bool = False) -> Dict[str, Any]:
            return self._sleep(tenant_id, force, "stopped")

    class _NoLock:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        def __enter__(self) -> "_NoLock":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

    service = SimpleNamespace(_backend=_Backend())
    monkeypatch.setattr(lifecycle, "get_lifecycle_service", lambda: service)
    monkeypatch.setattr(seats_tenant, "_TenantSeatLock", _NoLock)
    monkeypatch.setattr(tv, "_platform", lambda: platform)
    monkeypatch.setattr(tv, "ensure_password", lambda tid, vault=None: "pw")
    entry = SimpleNamespace(seat_id="valkey_acme", host_id="h1", fleet_address=("10.99.0.2", 6390), size_class="xsmall")

    def _start_and_map(tid: str, password: str, size_class: str) -> Any:
        seats_tenant.ensure_tenant_valkey_seat(tenant_id=tid, password=password, size_class=size_class or "xsmall")
        return entry

    def _fence(tid: str, *, fresh: bool = False, levels: Optional[Dict[str, Any]] = None) -> str:
        if levels is not None:
            levels.update(stack=GEN, stamp=stamp, read=True)
        return "ok"

    monkeypatch.setattr(tv, "_start_and_map", _start_and_map)
    monkeypatch.setattr(tv, "advance_fence", _fence)
    seen["platform"] = platform
    seen["sleep"] = sleep
    return seen


BACKENDS = {
    "firecracker": {"success": True, "note": "restored", "snapshot_id": "snap-1", "service": {"host": "10.77.6.2"},
                    "shelve_as": "hibernate"},
    "docker": {"success": True, "method": "docker_start", "container": "motet-seat-valkey_acme",
               "service": {"host": "motet-seat-valkey_acme"}, "shelve_as": "park"},
}


@pytest.mark.parametrize("backend", sorted(BACKENDS))
def test_every_wake_runs_the_catch_up_after_its_fence_whatever_backend_started_it(
        monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    import motet.core.distributed.tenant_valkeys as tv

    world = _World(monkeypatch)
    world.wire(monkeypatch, [world.migration("0035_a")])
    world.record.add_pending("0035_a", ["acme"])
    seen = _wake_world(monkeypatch, world, BACKENDS[backend], stamp="gen-8")

    tv.provision_tenant_valkey("acme")
    assert world.order == ["valkey_started", "migrate:0035_a"] and seen["parked"] == []
    assert world.record.pending() == {} and world.stamped == [(["acme"], GEN)]

    # Woken again with its stamp current: the fence's reads were the only reads.
    world.order.clear()
    reads = world.record.reads
    seen2 = _wake_world(monkeypatch, world, BACKENDS[backend], stamp=GEN)
    tv.provision_tenant_valkey("acme")
    assert world.order == ["valkey_started"] and world.record.reads == reads and seen2["parked"] == []


@pytest.mark.parametrize("backend", sorted(BACKENDS))
def test_a_wake_whose_migration_fails_parks_the_valkey_again_and_raises(
        monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    import motet.core.distributed.tenant_valkeys as tv

    world = _World(monkeypatch)
    world.wire(monkeypatch, [world.migration("0035_a", fails=True)])
    world.record.add_pending("0035_a", ["acme"])
    seen = _wake_world(monkeypatch, world, BACKENDS[backend], stamp="gen-8")

    with pytest.raises(at_wake.TenantWakeMigrationFailed):
        tv.provision_tenant_valkey("acme")
    assert world.order == ["valkey_started", "migrate:0035_a", "parked"]
    assert seen["parked"] == [("acme", True)]  # forced: its gateway holds the tenant's clients again
    assert "acme" in seen["platform"].smembers(seen["sleep"].ASLEEP_KEY)
    assert world.record.pending() == {"acme": ["0035_a"]}


def test_a_wake_with_sleep_off_reads_nothing_beyond_the_fence(monkeypatch: pytest.MonkeyPatch) -> None:
    import motet.core.distributed.tenant_valkeys as tv

    world = _World(monkeypatch, sleep=False)
    world.wire(monkeypatch, [world.migration("0035_a")])
    world.record.add_pending("0035_a", ["acme"])
    _wake_world(monkeypatch, world, BACKENDS["docker"], stamp=None)
    tv.provision_tenant_valkey("acme")
    assert world.order == ["valkey_started"] and world.record.reads == 0 and world.platform.calls == []


def test_the_fence_carries_the_stamp_and_the_generation_in_its_own_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    import motet.core.distributed.tenant_valkey_sleep as sleep
    import motet.core.distributed.tenant_valkeys as tv
    from tests.fixtures.memory_redis import MemoryRedis

    platform, tenant = MemoryRedis(), MemoryRedis()
    tenant.close = lambda: None  # type: ignore[attr-defined]
    platform.set(STACK_KEY, GEN)
    platform.set(sleep.fence_key("acme"), "3")
    tenant.set(sleep.epoch_key("acme"), "3")
    tenant.set(tenant_level_key("acme"), "gen-8")
    monkeypatch.setattr(tv, "_platform", lambda: platform)
    monkeypatch.setattr(tv, "_tenant_client", lambda tid: tenant)
    levels: Dict[str, Any] = {}
    assert tv.advance_fence("acme", levels=levels) == "ok"
    assert levels == {"stack": GEN, "stamp": "gen-8", "read": True}
    assert tenant.get(sleep.epoch_key("acme")) == "4"


# --- the registry's classification, the runner's generation ---


def test_the_registry_marks_the_migrations_that_re_embed_or_rewrite_every_record_background() -> None:
    from motet.core.data_migrations import REGISTRY

    background = sorted(m.id for m in REGISTRY if m.catch_up == BACKGROUND)
    assert background == ["0005_exchange_index", "0008_discovery_catalog_sources", "0011_sealed_chunk_text",
                          "0015_term_index_backfill", "0017_text_model_reembed", "0019_vector_transform",
                          "0020_discovery_catalog_model"]
    assert all(m.catch_up in ("at_wake", BACKGROUND) for m in REGISTRY)
    with pytest.raises(ValueError):
        DataMigration(id="0035_x", description="x", run=lambda ctx, apply: [], catch_up="sometime")


def test_split_pending_keeps_registry_order_with_the_index_check_last() -> None:
    def _m(mid: str, bg: bool = False) -> DataMigration:
        return DataMigration(id=mid, description=mid, run=lambda ctx, apply: [], catch_up=BACKGROUND if bg else "at_wake")

    registry = [_m("0001_a"), _m("0002_b", bg=True), _m("0003_c")]
    assert at_wake.split_pending([INDEX_CHECK_ID, "0003_c", "0002_b", "0009_unknown", "0001_a"], registry) == (
        ["0001_a", "0003_c", INDEX_CHECK_ID], ["0002_b", "0009_unknown"])


def test_a_rerun_that_leaves_sleeping_tenants_pending_writes_a_new_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    import motet.core.data_migrations.tenant_level as tenant_level
    import motet.core.distributed.plane_router as plane_router
    import motet.core.distributed.tenant_valkey_sleep as sleep
    from motet.core.data_migrations.runner import run_migrations

    monkeypatch.setattr(sleep, "asleep_strict", lambda: frozenset({"globex"}))
    monkeypatch.setattr(plane_router, "tenants_with_valkeys", lambda: {"acme", "globex"})
    monkeypatch.setattr(tenant_level, "stamp", lambda redis, tenants, gen: len(list(tenants)))
    record = MemoryDataMigrationRecord({INDEX_CHECK_ID: {"report": {"fingerprint": "fp1"}}})
    redis = _Valkey()
    ctx = MigrationContext(redis=redis, encryption_service=object())
    migration = DataMigration(id="0035_a", description="a", run=lambda c, apply: [dict(CURRENT)])

    def _run(**kw: Any) -> Any:
        return run_migrations(ctx, record, apply=True, registry=[migration], check_indexes=lambda r, a, t: [],
                              index_fingerprint=lambda: "fp1", **kw)

    assert _run().ok
    first = redis.data[STACK_KEY]
    record.clear_pending("globex", ["0035_a"])
    assert _run().ok and redis.data[STACK_KEY] == first  # nothing new: the same generation
    assert _run(rerun=["0035_a"]).ok and record.pending() == {"globex": ["0035_a"]}
    assert redis.data[STACK_KEY] != first  # globex's older stamp no longer passes its wake's one read
