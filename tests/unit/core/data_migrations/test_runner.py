"""
Motet - Stored-data migration runner tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Unit tests for ``motet.core.data_migrations.runner`` over an in-memory
    record: a plan writes nothing; an apply runs each pending migration
    under the lock, records it, then runs the index check; a recorded
    migration is skipped unless rerun; a migration that raises, or reports
    an unreadable record, stops the run unrecorded (later ones and the
    index check do not run) unless its unreadable records are accepted, and
    then their keys are in its report (a failed run's result keeps the
    rows, for the operator); an apply limited to tenants records
    nothing; a plan on a stack without the record table plans everything
    and an apply there fails; an unknown id is refused; the registry ids are unique and
    ordered.

Dependencies:
    - pytest
    - motet.core.data_migrations: runner, record, base, REGISTRY

Usage:
    pytest tests/unit/core/data_migrations/test_runner.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations.base import DataMigration, MigrationContext
from motet.core.data_migrations.record import MemoryDataMigrationRecord
from motet.core.data_migrations.runner import run_migrations

pytestmark = pytest.mark.unit


class _Migration:
    """A migration that reports ``rows`` (or raises ``error``) and remembers each call."""

    def __init__(self, migration_id: str, rows: List[Dict[str, Any]], error: Exception = None) -> None:
        self.id = migration_id
        self.rows = rows
        self.error = error
        self.calls: List[bool] = []
        self.locked_during: List[bool] = []

    def as_migration(self, record: MemoryDataMigrationRecord) -> DataMigration:
        def _run(ctx: MigrationContext, apply: bool) -> List[Dict[str, Any]]:
            self.calls.append(apply)
            self.locked_during.append(record.lock_held)
            if self.error is not None:
                raise self.error
            return [dict(r, status=r["status"] if apply or r["status"] == "current" else "would_" + r["status"])
                    for r in self.rows]

        return DataMigration(id=self.id, description=self.id, run=_run)


def _indexes(calls: List[bool], rows: List[Dict[str, Any]] = ()):
    def _check(redis: Any, apply: bool, tenants: Any = None) -> List[Dict[str, Any]]:
        calls.append(apply)
        return list(rows)

    return _check


class _Valkey:
    """The platform Valkey reads and writes the runner makes itself (the stack's migration generation)."""

    def __init__(self) -> None:
        self.data: Dict[str, Any] = {}

    def get(self, key: str) -> Any:
        return self.data.get(key)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value


CTX = MigrationContext(redis=_Valkey(), encryption_service=object())
CHANGED = {"store": "memory", "key": "acme:mem:default:m1", "status": "resealed"}
CURRENT = {"store": "memory", "key": "acme:mem:default:m2", "status": "current"}
UNREADABLE = {"store": "memory", "key": "acme:mem:default:m3", "status": "unreadable", "reason": "InvalidTag"}


def test_a_plan_writes_nothing_and_an_apply_records_each_migration_once() -> None:
    record = MemoryDataMigrationRecord()
    one, two = _Migration("0001_a", [CHANGED, CURRENT]), _Migration("0002_b", [CURRENT])
    registry = [one.as_migration(record), two.as_migration(record)]
    index_calls: List[bool] = []

    plan = run_migrations(CTX, record, apply=False, registry=registry, check_indexes=_indexes(index_calls))
    assert plan.ok and record.rows == {} and one.calls == [False] and index_calls == [False]
    assert [r["status"] for r in plan.rows["0001_a"]] == ["would_resealed", "current"]

    applied = run_migrations(CTX, record, apply=True, registry=registry, check_indexes=_indexes(index_calls))
    assert applied.ok and applied.applied == ["0001_a", "0002_b"]
    assert one.locked_during == [False, True] and index_calls == [False, True]
    assert record.rows["0001_a"]["report"]["counts"] == {"memory:current": 1, "memory:resealed": 1}
    assert record.rows["0001_a"]["report"]["per_tenant"]["acme"] == {"memory:current": 1, "memory:resealed": 1}

    again = run_migrations(CTX, record, apply=True, registry=registry, check_indexes=_indexes(index_calls))
    assert again.ok and again.applied == [] and again.skipped == ["0001_a", "0002_b"]
    assert one.calls == [False, True] and index_calls == [False, True, True]

    rerun = run_migrations(CTX, record, apply=True, registry=registry, rerun=["0002_b"],
                           check_indexes=_indexes(index_calls))
    assert rerun.applied == ["0002_b"] and two.calls == [False, True, True]


def test_a_migration_that_raises_stops_the_run_unrecorded() -> None:
    record = MemoryDataMigrationRecord()
    bad, later = _Migration("0001_a", [], error=RuntimeError("Valkey went away")), _Migration("0002_b", [])
    index_calls: List[bool] = []
    result = run_migrations(CTX, record, apply=True, registry=[bad.as_migration(record), later.as_migration(record)],
                            check_indexes=_indexes(index_calls))
    assert not result.ok and result.failure.migration_id == "0001_a" and "Valkey went away" in result.failure.reason
    assert record.rows == {} and later.calls == [] and index_calls == [] and not record.lock_held


def test_unreadable_records_fail_the_run_unless_accepted_and_then_are_in_the_report() -> None:
    record = MemoryDataMigrationRecord()
    migration = _Migration("0001_a", [CHANGED, UNREADABLE])
    registry = [migration.as_migration(record)]

    failed = run_migrations(CTX, record, apply=True, registry=registry, check_indexes=_indexes([]))
    assert not failed.ok and "acme:mem:default:m3" in failed.failure.reason and record.rows == {}
    assert [r["key"] for r in failed.rows["0001_a"] if r["status"] == "unreadable"] == ["acme:mem:default:m3"]

    accepted = run_migrations(CTX, record, apply=True, registry=registry, accept_unreadable=["0001_a"],
                              check_indexes=_indexes([]))
    assert accepted.ok and accepted.applied == ["0001_a"]
    assert record.rows["0001_a"]["report"]["accepted_unreadable"] == [
        {"store": "memory", "key": "acme:mem:default:m3", "reason": "InvalidTag"}
    ]


def test_an_unreadable_index_fails_the_run() -> None:
    record = MemoryDataMigrationRecord()
    rows = [{"store": "search_index", "key": "artifact_chunks:acme", "status": "unreadable", "reason": "no dim"}]
    result = run_migrations(CTX, record, apply=True, registry=[], check_indexes=_indexes([], rows))
    assert not result.ok and result.failure.migration_id == "search_index_schema"


def test_an_apply_limited_to_tenants_records_nothing() -> None:
    record = MemoryDataMigrationRecord()
    migration = _Migration("0001_a", [CHANGED])
    ctx = MigrationContext(redis=object(), encryption_service=object(), tenants=["acme"])
    result = run_migrations(ctx, record, apply=True, registry=[migration.as_migration(record)],
                            check_indexes=_indexes([]))
    assert result.ok and migration.calls == [True] and result.applied == [] and record.rows == {}


def test_a_plan_without_the_record_table_plans_everything_and_an_apply_fails() -> None:
    from motet.core.data_migrations.record import DataMigrationRecordMissing

    class _NoTable(MemoryDataMigrationRecord):
        def applied(self) -> Dict[str, Dict[str, Any]]:
            raise DataMigrationRecordMissing("catalog.data_migrations does not exist")

    record = _NoTable()
    migration = _Migration("0001_a", [CHANGED])
    plan = run_migrations(CTX, record, apply=False, registry=[migration.as_migration(record)],
                          check_indexes=_indexes([]))
    assert plan.ok and plan.record_missing and migration.calls == [False]
    applied = run_migrations(CTX, record, apply=True, registry=[migration.as_migration(record)],
                             check_indexes=_indexes([]))
    assert not applied.ok and applied.failure.migration_id == "record" and migration.calls == [False]


def test_an_unknown_migration_id_is_refused() -> None:
    with pytest.raises(ValueError, match="no stored-data migration"):
        run_migrations(CTX, MemoryDataMigrationRecord(), apply=False, registry=[], rerun=["0099_nope"],
                       check_indexes=_indexes([]))


def test_the_registry_is_ordered_with_unique_ids() -> None:
    ids = [m.id for m in REGISTRY]
    assert ids[0] == "0001_project_label"
    assert ids == sorted(ids) and len(ids) == len(set(ids))
    assert all(id_[:4].isdigit() and id_[4] == "_" for id_ in ids)


def test_a_phase_runs_only_its_own_migrations_and_contract_waits_for_the_roll() -> None:
    from dataclasses import replace

    record = MemoryDataMigrationRecord()
    adds, removes = _Migration("0001_add", [CHANGED]), _Migration("0002_drop", [CHANGED])
    registry = [adds.as_migration(record), replace(removes.as_migration(record), phase="contract")]

    deploy = run_migrations(CTX, record, apply=True, registry=registry, check_indexes=_indexes([]), phase="expand")
    assert deploy.applied == ["0001_add"] and removes.calls == []  # the previous build may still read it
    after_roll = run_migrations(CTX, record, apply=True, registry=registry, check_indexes=_indexes([]), phase="contract")
    assert after_roll.applied == ["0002_drop"] and adds.calls == [True]


def test_a_migration_names_a_known_phase() -> None:
    with pytest.raises(ValueError, match="phase must be one of"):
        DataMigration(id="0099_x", description="x", run=lambda ctx, apply: [], phase="later")
    assert {m.phase for m in REGISTRY} <= {"expand", "contract"}


def test_the_platform_schema_has_an_expand_and_a_contract_branch() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from motet.core.audit.migrate import MIGRATIONS_DIR, PHASE_TARGETS

    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    script = ScriptDirectory.from_config(cfg)
    branch_heads = {script.get_revisions(f"{branch}@head")[0].revision for branch in ("expand", "contract")}
    assert set(script.get_heads()) == branch_heads  # every migration after 0025 is on one of them
    assert PHASE_TARGETS == {"expand": "expand@head", "contract": "contract@head", "all": "heads"}


class _Sleep:
    """Sleeping tenants and the map, as the runner reads them; the tenants it stamps and wakes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, asleep: set, mapped: set) -> None:
        import motet.core.data_migrations.tenant_level as tenant_level
        import motet.core.distributed.plane_router as plane_router
        import motet.core.distributed.tenant_valkey_sleep as sleep

        self.stamped: List[List[str]] = []
        self.woken: List[Any] = []
        monkeypatch.setattr(sleep, "asleep_strict", lambda: frozenset(asleep))
        monkeypatch.setattr(sleep, "wake_asleep", lambda tenants=None, **_: self.woken.append(tenants) or [])
        monkeypatch.setattr(plane_router, "tenants_with_valkeys", lambda: set(mapped))
        monkeypatch.setattr(tenant_level, "stamp",
                            lambda redis, tenants, gen: self.stamped.append(sorted(tenants)) or len(list(tenants)))


class _Seen(_Migration):
    """A migration that remembers the tenants each call was given."""

    def __init__(self, migration_id: str, *, reaches: bool = True) -> None:
        super().__init__(migration_id, [CURRENT])
        self.tenants: List[Any] = []
        self.left_asleep: List[List[str]] = []
        self.reaches = reaches

    def as_migration(self, record: MemoryDataMigrationRecord) -> DataMigration:
        from motet.core.distributed.tenant_valkey_sleep import left_asleep

        def _run(ctx: MigrationContext, apply: bool) -> List[Dict[str, Any]]:
            self.tenants.append(ctx.tenants)
            self.left_asleep.append(sorted(left_asleep()))
            return [dict(CURRENT)]

        return DataMigration(id=self.id, description=self.id, run=_run, reaches_tenant_valkeys=self.reaches)


def test_a_deploy_wakes_no_sleeping_tenant_and_records_it_as_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = _Sleep(monkeypatch, asleep={"globex"}, mapped={"acme", "globex"})
    record = MemoryDataMigrationRecord()
    tenant_data, platform_data = _Seen("0001_tenant"), _Seen("0002_platform", reaches=False)
    ctx = MigrationContext(redis=_Valkey(), encryption_service=object())

    result = run_migrations(ctx, record, apply=True, registry=[tenant_data.as_migration(record),
                                                                platform_data.as_migration(record)],
                            check_indexes=_indexes([]), index_fingerprint=lambda: "fp1")

    assert result.ok and result.applied == ["0001_tenant", "0002_platform"] and sleep.woken == []
    assert tenant_data.tenants == [["acme", "discovery-tenant", "platform"]]
    assert tenant_data.left_asleep == [["globex"]]  # every pass over tenants leaves it out
    assert platform_data.tenants == [None] and platform_data.left_asleep == [[]]
    assert result.asleep == ["globex"]
    assert record.pending() == {"globex": ["0001_tenant", "search_index_schema"]}
    assert record.rows["0001_tenant"]["report"]["pending_tenants"] == ["globex"]
    assert "pending_tenants" not in record.rows["0002_platform"]["report"]
    assert record.rows["search_index_schema"]["report"]["fingerprint"] == "fp1"
    # Only a tenant with a Valkey of its own and nothing pending is stamped; the stack's generation is written.
    assert sleep.stamped == [["acme"]]
    assert ctx.redis.get("motet:data_migrations:generation")


def test_the_index_check_is_pending_for_a_sleeping_tenant_only_when_the_schema_changed(
        monkeypatch: pytest.MonkeyPatch) -> None:
    _Sleep(monkeypatch, asleep={"globex"}, mapped={"acme", "globex"})
    record = MemoryDataMigrationRecord({"search_index_schema": {"report": {"fingerprint": "fp1"}}})
    ctx = MigrationContext(redis=_Valkey(), encryption_service=object())

    same = run_migrations(ctx, record, apply=True, registry=[], check_indexes=_indexes([]),
                          index_fingerprint=lambda: "fp1")
    assert same.ok and record.pending() == {}

    changed = run_migrations(ctx, record, apply=True, registry=[], check_indexes=_indexes([]),
                             index_fingerprint=lambda: "fp2")
    assert changed.ok and record.pending() == {"globex": ["search_index_schema"]}


def test_an_awake_tenant_still_behind_is_not_stamped(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = _Sleep(monkeypatch, asleep=set(), mapped={"acme", "globex"})
    record = MemoryDataMigrationRecord()
    record.add_pending("0001_tenant", ["globex"])
    ctx = MigrationContext(redis=_Valkey(), encryption_service=object())

    result = run_migrations(ctx, record, apply=True, registry=[], check_indexes=_indexes([]),
                            index_fingerprint=lambda: "fp1")
    assert result.ok and sleep.stamped == [["acme"]] and record.pending() == {"globex": ["0001_tenant"]}


def test_a_run_for_named_tenants_wakes_them_and_records_no_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = _Sleep(monkeypatch, asleep={"globex"}, mapped={"acme", "globex"})
    record = MemoryDataMigrationRecord()
    seen = _Seen("0001_tenant")
    ctx = MigrationContext(redis=_Valkey(), encryption_service=object(), tenants=["globex"])

    result = run_migrations(ctx, record, apply=True, registry=[seen.as_migration(record)],
                            check_indexes=_indexes([]), index_fingerprint=lambda: "fp1")
    assert result.ok and sleep.woken == [["globex"]] and seen.tenants == [["globex"]]
    assert record.pending() == {} and record.rows == {} and sleep.stamped == []


def test_a_plan_leaves_sleeping_tenants_out_names_them_and_records_nothing(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    """A dry run reaches the tenants a deploy would: reading a sleeping one fails it on that Valkey's ASLEEP."""
    from motet.core.data_migrations.__main__ import _print_result

    sleep = _Sleep(monkeypatch, asleep={"globex"}, mapped={"acme", "globex"})
    record = MemoryDataMigrationRecord()
    tenant_data, platform_data = _Seen("0001_tenant"), _Seen("0002_platform", reaches=False)
    checked: List[Any] = []
    ctx = MigrationContext(redis=_Valkey(), encryption_service=object())

    result = run_migrations(ctx, record, apply=False, registry=[tenant_data.as_migration(record),
                                                                 platform_data.as_migration(record)],
                            check_indexes=lambda _r, apply, tenants: checked.append((apply, tenants)) or [],
                            index_fingerprint=lambda: "fp1")

    awake = ["acme", "discovery-tenant", "platform"]
    assert result.ok and result.asleep == ["globex"] and sleep.woken == []
    assert tenant_data.tenants == [awake] and tenant_data.left_asleep == [["globex"]]
    assert platform_data.tenants == [None] and checked == [(False, awake)]
    assert record.rows == {} and record.pending() == {} and result.pending == {} and sleep.stamped == []
    assert ctx.redis.get("motet:data_migrations:generation") is None
    _print_result(result, limited=False)
    assert "1 tenant(s) slept through this run and were not looked at (--tenant wakes and plans one): globex" in (
        capsys.readouterr().out)


def test_a_plan_for_named_tenants_wakes_them(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.tenant_valkey_sleep import waking_scope

    sleep = _Sleep(monkeypatch, asleep={"globex"}, mapped={"acme", "globex"})
    scopes: List[Any] = []
    migration = DataMigration(id="0001_tenant", description="", reaches_tenant_valkeys=True,
                              run=lambda ctx, apply: scopes.append((ctx.tenants, apply, waking_scope())) or [])
    record = MemoryDataMigrationRecord()
    result = run_migrations(MigrationContext(redis=_Valkey(), encryption_service=object(), tenants=["globex"]), record,
                            apply=False, registry=[migration], check_indexes=_indexes([]))
    assert result.ok and result.asleep == [] and sleep.woken == [["globex"]]
    assert scopes == [(["globex"], False, frozenset({"globex"}))] and record.rows == {}


def test_a_stamp_the_gateway_refuses_does_not_fail_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Host gateways on the previous build refuse the stamp key: the migrations are still recorded."""
    import motet.core.data_migrations.tenant_level as tenant_level

    _Sleep(monkeypatch, asleep=set(), mapped={"acme"})

    def _refused(redis: Any, tenants: Any, gen: str) -> int:
        raise PermissionError("set: no key family covers 'acme:tenant_valkey:migrations'")

    monkeypatch.setattr(tenant_level, "stamp", _refused)
    record = MemoryDataMigrationRecord()
    ctx = MigrationContext(redis=_Valkey(), encryption_service=object())
    result = run_migrations(ctx, record, apply=True, registry=[_Seen("0001_tenant").as_migration(record)],
                            check_indexes=_indexes([]), index_fingerprint=lambda: "fp1")
    assert result.ok and result.applied == ["0001_tenant"] and "0001_tenant" in record.rows
    # Written all the same: a tenant that slept through this run must not find its older stamp equal to it.
    assert ctx.redis.get("motet:data_migrations:generation")


def test_the_index_check_names_every_tenant_when_none_sleeps(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unnamed check lists the Valkeys the process has reached: a deploy's new process has reached none."""
    _Sleep(monkeypatch, asleep=set(), mapped={"acme", "globex"})
    checked: List[Any] = []
    run_migrations(MigrationContext(redis=_Valkey(), encryption_service=object()), MemoryDataMigrationRecord(),
                   apply=True, registry=[], check_indexes=lambda _r, _a, tenants: checked.append(tenants) or [],
                   index_fingerprint=lambda: "fp1")
    assert checked == [["acme", "discovery-tenant", "globex", "platform"]]
