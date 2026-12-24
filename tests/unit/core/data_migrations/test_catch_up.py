"""
Motet - Stored-data migration catch-up tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Unit tests for ``motet.core.data_migrations.catch_up`` over an
    in-memory record: a tenant's catch-up wakes its Valkey if it sleeps,
    runs only its pending migrations (and the index check when pending)
    over that tenant, clears each row as it succeeds, stamps the stack's
    generation only when nothing is left, and puts back to sleep only a
    tenant that slept. A held lease skips the tenant; a failure keeps the
    rows not run and logs the alarm while the others go on; an id this
    build lacks fails the tenant. The pass picks up to K tenants, least
    recently tried first, asleep or awake; it does nothing with sleep off,
    turned off, outside its hours, or while a run holds the stack's lock.
    The behind report (what finish-deploy waits on) lists every tenant with
    pending rows and says whether the pass runs now, later or never.

Dependencies:
    - pytest, structlog.testing
    - motet.core.data_migrations: catch_up, record, base

Usage:
    pytest tests/unit/core/data_migrations/test_catch_up.py -q
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set

import pytest
from structlog.testing import capture_logs

from motet.core.data_migrations import catch_up
from motet.core.data_migrations.base import DataMigration, MigrationContext
from motet.core.data_migrations.record import MemoryDataMigrationRecord
from motet.core.data_migrations.tenant_level import STACK_KEY

pytestmark = pytest.mark.unit

CURRENT = {"store": "memory", "key": "acme:mem:default:m1", "status": "current"}


class _Valkey:
    """The platform keys the catch-up reads and writes: the stack's generation and the tried set."""

    def __init__(self) -> None:
        self.data: Dict[str, Any] = {}
        self.zsets: Dict[str, Dict[str, float]] = {}

    def get(self, key: str) -> Any:
        return self.data.get(key)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value

    def zrange(self, key: str, start: int, end: int, withscores: bool = False) -> List[Any]:
        return sorted(self.zsets.get(key, {}).items(), key=lambda kv: (kv[1], kv[0]))

    def zadd(self, key: str, mapping: Dict[str, float]) -> None:
        self.zsets.setdefault(key, {}).update(mapping)

    def zrem(self, key: str, *members: str) -> None:
        for member in members:
            self.zsets.get(key, {}).pop(member, None)

    def hset(self, key: str, field: str, value: str) -> None:
        self.data.setdefault(key, {})[field] = value

    def hgetall(self, key: str) -> Dict[str, str]:
        return dict(self.data.get(key) or {})

    def hdel(self, key: str, *fields: str) -> None:
        for name in fields:
            self.data.get(key, {}).pop(name, None)


class _World:
    """Leases, sleeping Valkeys, wakes, parks and stamps, as the catch-up reaches them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, asleep: Set[str] = frozenset()) -> None:
        import motet.core.data_migrations.tenant_level as tenant_level
        import motet.core.distributed.redis_manager as redis_manager
        import motet.core.distributed.tenant_valkey_sleep as sleep

        self.asleep = set(asleep)
        self.held: Set[str] = set()
        self.woken: List[str] = []
        self.parked: List[str] = []
        self.stamped: List[tuple] = []
        self.awake_during: List[bool] = []
        monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "1")
        for name in (catch_up.ENV_ON, catch_up.ENV_BATCH, catch_up.ENV_HOURS):
            monkeypatch.delenv(name, raising=False)

        world = self

        class _Lease:
            def __init__(self, key: str) -> None:
                self.key = key

            def release_sync(self) -> None:
                world.held.discard(self.key)

        def _acquire(client_id: str, lock_key: str, lock_value: Any = None, ttl_seconds: int = 90) -> Any:
            if lock_key in world.held:
                return None
            world.held.add(lock_key)
            return _Lease(lock_key)

        def _wake(tid: str) -> Dict[str, Any]:
            world.woken.append(tid)
            world.asleep.discard(tid)
            return {"tenant_id": tid}

        def _park(tid: str, registry: Any = None) -> str:
            world.parked.append(tid)
            world.asleep.add(tid)
            return "asleep"

        monkeypatch.setattr(redis_manager, "acquire_distributed_lock_sync", _acquire)
        monkeypatch.setattr(sleep, "valkey_asleep", lambda tid, registry=None: tid in world.asleep)
        monkeypatch.setattr(sleep, "wake", _wake)
        monkeypatch.setattr(sleep, "sleep_now", _park)
        monkeypatch.setattr(tenant_level, "stamp",
                            lambda redis, tenants, gen: world.stamped.append((sorted(tenants), gen)) or 1)


class _Migration:
    """A migration that remembers the tenants it was given and raises for those in ``fails``."""

    def __init__(self, migration_id: str, fails: Set[str] = frozenset()) -> None:
        self.id = migration_id
        self.fails = set(fails)
        self.tenants: List[Any] = []

    def as_migration(self) -> DataMigration:
        from motet.core.distributed.tenant_valkey_sleep import waking_scope

        def _run(ctx: MigrationContext, apply: bool) -> List[Dict[str, Any]]:
            # The tenant's own upkeep: its logins wake its Valkey, and no other tenant's.
            assert apply and waking_scope() == frozenset(ctx.tenants or ())
            self.tenants.append(ctx.tenants)
            if set(ctx.tenants or ()) & self.fails:
                raise RuntimeError("boom")
            return [dict(CURRENT)]

        return DataMigration(id=self.id, description=self.id, run=_run)


def _indexes(calls: List[Any]):
    def _check(redis: Any, apply: bool, tenants: Any = None) -> List[Dict[str, Any]]:
        calls.append(tenants)
        return []

    return _check


def _ctx() -> MigrationContext:
    redis = _Valkey()
    redis.set(STACK_KEY, "gen-7")
    return MigrationContext(redis=redis, encryption_service=object())


def test_a_sleeping_tenant_runs_only_what_it_missed_then_goes_back_to_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, asleep={"globex"})
    record = MemoryDataMigrationRecord()
    one, two, three = _Migration("0001_a"), _Migration("0002_b"), _Migration("0003_c")
    record.add_pending("0003_c", ["globex"])
    record.add_pending("0001_a", ["globex"])
    record.add_pending("search_index_schema", ["globex"])
    index_calls: List[Any] = []

    result = catch_up.catch_up_tenant(_ctx(), record, "globex",
                                      registry=[one.as_migration(), two.as_migration(), three.as_migration()],
                                      check_indexes=_indexes(index_calls))

    assert result.caught_up and result.was_asleep and world.woken == ["globex"]
    assert result.ran == ["0001_a", "0003_c", "search_index_schema"]  # registry order, the index check last
    assert one.tenants == [["globex"]] and two.tenants == [] and three.tenants == [["globex"]]
    assert index_calls == [["globex"]]
    assert record.pending() == {} and result.stamped and world.stamped == [(["globex"], "gen-7")]
    assert result.reslept == "asleep" and world.parked == ["globex"] and not world.held


def test_an_awake_tenant_with_pending_rows_is_caught_up_and_left_awake(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, asleep=set())
    record = MemoryDataMigrationRecord()
    record.add_pending("0001_a", ["acme"])

    result = catch_up.catch_up_tenant(_ctx(), record, "acme", registry=[_Migration("0001_a").as_migration()],
                                      check_indexes=_indexes([]))
    assert result.caught_up and not result.was_asleep and result.reslept is None
    assert world.woken == [] and world.parked == [] and record.pending() == {}


def test_only_runs_the_named_pending_rows_and_leaves_the_rest_unstamped(monkeypatch: pytest.MonkeyPatch) -> None:
    """An emergency key rotation runs its own step and leaves the tenant's other rows to its wake."""
    world = _World(monkeypatch, asleep=set())
    record = MemoryDataMigrationRecord()
    record.add_pending("0001_a", ["acme"])
    record.add_pending("0002_b", ["acme"])
    first, second = _Migration("0001_a"), _Migration("0002_b")

    result = catch_up.catch_up_tenant(_ctx(), record, "acme", check_indexes=_indexes([]), only=["0002_b"],
                                      registry=[first.as_migration(), second.as_migration()])
    assert first.tenants == [] and second.tenants == [["acme"]]
    assert record.pending() == {"acme": ["0001_a"]} and not result.caught_up and world.stamped == []


def test_a_failure_keeps_the_rows_not_run_stamps_nothing_and_raises_the_alarm(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, asleep={"globex"})
    record = MemoryDataMigrationRecord()
    for mid in ("0001_a", "0002_b", "search_index_schema"):
        record.add_pending(mid, ["globex"])
    registry = [_Migration("0001_a").as_migration(), _Migration("0002_b", fails={"globex"}).as_migration()]

    with capture_logs() as logs:
        result = catch_up.catch_up_tenant(_ctx(), record, "globex", registry=registry, check_indexes=_indexes([]))

    assert not result.ok and result.failure.migration_id == "0002_b" and result.ran == ["0001_a"]
    assert record.pending() == {"globex": ["0002_b", "search_index_schema"]} == {"globex": result.left}
    assert not result.stamped and world.stamped == []
    assert world.parked == ["globex"]  # it slept, so it goes back to sleep even when it failed
    alarms = [e for e in logs if e["event"] == "tenant_valkey_migration_failed"]
    assert alarms and alarms[0]["log_level"] == "error" and alarms[0]["tenant_id"] == "globex"


def test_nothing_is_stamped_before_the_stack_has_a_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch)
    record = MemoryDataMigrationRecord()
    record.add_pending("0001_a", ["acme"])
    ctx = MigrationContext(redis=_Valkey(), encryption_service=object())
    result = catch_up.catch_up_tenant(ctx, record, "acme", registry=[_Migration("0001_a").as_migration()],
                                      check_indexes=_indexes([]))
    assert result.caught_up and not result.stamped and world.stamped == []


def test_a_pending_id_this_build_lacks_fails_the_tenant_and_keeps_its_row(monkeypatch: pytest.MonkeyPatch) -> None:
    _World(monkeypatch)
    record = MemoryDataMigrationRecord()
    record.add_pending("0001_a", ["acme"])
    record.add_pending("0099_future", ["acme"])
    result = catch_up.catch_up_tenant(_ctx(), record, "acme", registry=[_Migration("0001_a").as_migration()],
                                      check_indexes=_indexes([]))
    assert result.failure.migration_id == "0099_future" and result.ran == ["0001_a"]
    assert record.pending() == {"acme": ["0099_future"]}


def test_a_held_lease_skips_the_tenant_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, asleep={"globex"})
    world.held.add(catch_up.lease_key("globex"))
    assert catch_up.lease_key("globex") == "lock:platform:tenant_migrate:globex"
    record = MemoryDataMigrationRecord()
    record.add_pending("0001_a", ["globex"])
    seen = _Migration("0001_a")

    result = catch_up.catch_up_tenant(_ctx(), record, "globex", registry=[seen.as_migration()],
                                      check_indexes=_indexes([]))
    assert result.skipped and not result.ok and seen.tenants == []
    assert world.woken == [] and world.parked == [] and record.pending() == {"globex": ["0001_a"]}


def test_pick_takes_k_least_recently_tried_first() -> None:
    pending = {t: ["0001_a"] for t in ("a", "b", "c", "d")}
    assert catch_up.pick_tenants(pending, {}, 2) == ["a", "b"]
    assert catch_up.pick_tenants(pending, {"a": 50.0, "b": 10.0}, 3) == ["c", "d", "b"]
    assert catch_up.pick_tenants(pending, {}, 0) == []


def test_a_pass_catches_up_k_tenants_asleep_or_awake_and_the_others_go_on(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, asleep={"a", "c"})
    monkeypatch.setenv(catch_up.ENV_BATCH, "3")
    record = MemoryDataMigrationRecord()
    record.add_pending("0001_a", ["a", "b", "c", "d"])
    ctx = _ctx()
    migration = _Migration("0001_a", fails={"c"})

    report = catch_up.migrate_asleep_pass(ctx, record, registry=[migration.as_migration()],
                                          check_indexes=_indexes([]))

    assert report["status"] == "partial" and report["tenants"] == 3
    assert report["caught_up"] == ["a", "b"] and list(report["failed"]) == ["c"]
    assert sorted(t[0] for t in migration.tenants) == ["a", "b", "c"]  # d waits for the next pass
    assert record.pending() == {"c": ["0001_a"], "d": ["0001_a"]} and report["pending_tenants"] == 2
    assert sorted(world.woken) == ["a", "c"] and sorted(world.parked) == ["a", "c"]  # b was awake: left awake
    assert report["reslept"] == {"a": "asleep", "c": "asleep"}
    assert set(ctx.redis.zsets[catch_up.TRIED_KEY]) == {"c"}  # the caught-up leave the tried set
    assert not record.lock_held

    # The next pass takes d (never tried) before c (failed last pass).
    monkeypatch.setenv(catch_up.ENV_BATCH, "1")
    later = catch_up.migrate_asleep_pass(ctx, record, now=datetime(2030, 1, 1, tzinfo=timezone.utc),
                                         registry=[migration.as_migration()], check_indexes=_indexes([]))
    assert later["caught_up"] == ["d"] and record.pending() == {"c": ["0001_a"]}


def test_a_pass_does_nothing_with_sleep_off_turned_off_out_of_hours_or_under_a_run(
        monkeypatch: pytest.MonkeyPatch) -> None:
    _World(monkeypatch, asleep={"a"})
    record = MemoryDataMigrationRecord()
    record.add_pending("0001_a", ["a"])
    seen = _Migration("0001_a")

    def _pass(now: Optional[datetime] = None) -> Dict[str, Any]:
        return catch_up.migrate_asleep_pass(_ctx(), record, now=now, registry=[seen.as_migration()],
                                            check_indexes=_indexes([]))

    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "0")
    assert _pass()["status"] == "skipped"
    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "1")
    monkeypatch.setenv(catch_up.ENV_ON, "0")
    assert _pass()["status"] == "skipped"
    monkeypatch.delenv(catch_up.ENV_ON)
    monkeypatch.setenv(catch_up.ENV_HOURS, "22-4")
    assert _pass(datetime(2026, 11, 6, 12, tzinfo=timezone.utc))["status"] == "skipped"
    monkeypatch.setenv(catch_up.ENV_HOURS, "noon")
    assert _pass()["status"] == "error"
    monkeypatch.delenv(catch_up.ENV_HOURS)
    with record.locked():  # a deploy's run
        assert _pass()["status"] == "skipped"
    assert seen.tenants == [] and record.pending() == {"a": ["0001_a"]}
    monkeypatch.setenv(catch_up.ENV_HOURS, "22-4")
    assert _pass(datetime(2026, 11, 6, 23, tzinfo=timezone.utc))["caught_up"] == ["a"]


def test_hours_wrap_past_midnight() -> None:
    at = lambda hour: datetime(2026, 11, 6, hour, tzinfo=timezone.utc)  # noqa: E731
    assert catch_up.parse_hours("") is None and catch_up.within_hours(None, at(12))
    assert catch_up.within_hours(catch_up.parse_hours("1-6"), at(1))
    assert not catch_up.within_hours(catch_up.parse_hours("1-6"), at(6))
    night = catch_up.parse_hours("22-4")
    assert catch_up.within_hours(night, at(23)) and catch_up.within_hours(night, at(3))
    assert not catch_up.within_hours(night, at(4)) and not catch_up.within_hours(night, at(21))
    assert catch_up.within_hours(catch_up.parse_hours("20-24"), at(23))
    for bad in ("6", "5-5", "0-24", "25-3", "a-b"):
        with pytest.raises(ValueError):
            catch_up.parse_hours(bad)


def test_the_behind_report_lists_pending_tenants_and_whether_the_pass_will_reach_them(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    import json

    from motet.core.data_migrations import __main__ as cli

    record, redis = MemoryDataMigrationRecord(), _Valkey()
    noon = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)
    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "1")
    monkeypatch.delenv(catch_up.ENV_ON, raising=False)
    monkeypatch.delenv(catch_up.ENV_HOURS, raising=False)
    assert catch_up.behind_report(record, redis, now=noon) == {
        "tenants": {}, "pass_runs": True, "pass_will_run": True, "pass_reason": "", "failed": {}}
    record.add_pending("0001_a", ["globex", "acme"])
    record.add_pending(catch_up.INDEX_CHECK_ID, ["acme"])
    report = catch_up.behind_report(record, redis, now=noon)
    assert report["tenants"] == {"acme": ["0001_a", "search_index_schema"], "globex": ["0001_a"]}

    monkeypatch.setenv(catch_up.ENV_HOURS, "1-6")  # it runs later today
    later = catch_up.behind_report(record, redis, now=noon)
    assert (later["pass_runs"], later["pass_will_run"]) == (False, True)
    assert later["pass_reason"] == "outside its hours (1-6 UTC)"
    monkeypatch.setenv(catch_up.ENV_HOURS, "noon")  # malformed: never
    assert catch_up.behind_report(record, redis, now=noon)["pass_will_run"] is False
    monkeypatch.delenv(catch_up.ENV_HOURS)
    monkeypatch.setenv(catch_up.ENV_ON, "0")
    assert catch_up.behind_report(record, redis, now=noon)["pass_will_run"] is False
    monkeypatch.delenv(catch_up.ENV_ON)
    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "0")  # only the catch-up command clears the rows
    off = catch_up.behind_report(record, redis, now=noon)
    assert off["pass_will_run"] is False and "do not sleep" in off["pass_reason"]

    monkeypatch.setattr("motet.core.data_migrations.record.PostgresDataMigrationRecord", lambda: record)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda _name: redis)
    assert cli.main(["behind"]) == 0
    line = capsys.readouterr().out.strip().splitlines()[-1]
    assert line.startswith(catch_up.BEHIND_MARKER + " ")
    assert json.loads(line[len(catch_up.BEHIND_MARKER) + 1:])["tenants"]["globex"] == ["0001_a"]


def test_why_a_tenants_catch_up_failed_is_reported_until_it_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    _World(monkeypatch)
    redis, record = _Valkey(), MemoryDataMigrationRecord()
    record.add_pending("0001_a", ["acme", "globex"])
    ctx = MigrationContext(redis=redis, encryption_service=object())

    def _run(one: MigrationContext, apply: bool) -> List[Dict[str, Any]]:
        if one.tenants == ["acme"]:
            raise RuntimeError("no room " + "x" * 400)
        return [dict(CURRENT)]

    failing = DataMigration(id="0001_a", description="a", run=_run)
    for tenant in ("acme", "globex"):
        catch_up.catch_up_tenant(ctx, record, tenant, registry=[failing])
    report = catch_up.behind_report(record, redis)
    assert list(report["failed"]) == ["acme"] and len(report["failed"]["acme"]) == catch_up.FAILURE_CHARS
    assert report["failed"]["acme"].startswith("0001_a: RuntimeError: no room")

    working = DataMigration(id="0001_a", description="a", run=lambda _ctx, _apply: [dict(CURRENT)])
    assert catch_up.catch_up_tenant(ctx, record, "acme", registry=[working]).caught_up
    assert redis.hgetall(catch_up.FAILED_KEY) == {} and catch_up.behind_report(record, redis)["failed"] == {}


def test_a_platform_members_migration_lease_names_the_member(monkeypatch: pytest.MonkeyPatch) -> None:
    """So the other members drop it within seconds of its loss (``test_platform_member``), at a pass and at a wake."""
    from motet.core.data_migrations import at_wake

    holders: List[Any] = []
    monkeypatch.setattr("motet.core.workers.platform_member.member_lock_holder", lambda: "platform/member/a")
    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda **kw: holders.append((kw["lock_key"], kw["lock_value"])) or object())
    catch_up.take_lease("acme")
    at_wake._take_lease("acme", 1.0)
    assert holders == [("lock:platform:tenant_migrate:acme", "platform/member/a")] * 2
