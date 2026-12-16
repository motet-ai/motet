"""
Motet - Stored-data migration 0033 unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    0033 deletes ``catalog.schedules`` rows of an unsupported type
    (``conditional``) and their due-set members. A plan reports
    ``would_delete`` and changes nothing; an apply deletes the rows and
    the members and leaves every immediate, delayed and recurring
    schedule as it was; a second run finds nothing. The SQL itself runs
    against Postgres in
    ``tests/integration/test_data_migration_0033_postgres.py``.

Dependencies:
    - motet.core.data_migrations.m0033_conditional_schedules: the migration
    - motet.core.orchestration.scheduling.due: the due set's key
    - tests.fixtures.memory_redis: the platform Valkey

Usage:
    pytest tests/unit/core/data_migrations/test_m0033_conditional_schedules.py -q

Notes:
    - The catalog pool is a stand-in that answers the migration's two
      statements from a list of rows.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, List, Tuple

import pytest

from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0033_conditional_schedules as m
from motet.core.data_migrations.base import PHASE_EXPAND, MigrationContext
from motet.core.orchestration.scheduling import due
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

Row = Tuple[str, str, str]  # schedule_id, tenant_id, schedule_type


class _Cursor:
    def __init__(self, rows: List[Row]) -> None:
        self.rows = rows
        self.connection = self
        self._result: List[Row] = []

    @contextmanager
    def transaction(self) -> Iterator[None]:
        yield

    def execute(self, sql: str, params: tuple) -> None:
        if sql.startswith("SELECT"):
            (supported,) = params
            self._result = sorted(r for r in self.rows if r[2] not in supported)
        elif sql.startswith("DELETE"):
            ids, supported = params
            self.rows[:] = [r for r in self.rows if not (r[0] in ids and r[2] not in supported)]
        else:
            raise AssertionError(f"unexpected SQL: {sql}")

    def fetchall(self) -> List[Row]:
        return self._result


class _Pool:
    def __init__(self, rows: List[Row]) -> None:
        self.rows = rows

    def run(self, op: str, fn: Any) -> Any:
        return fn(_Cursor(self.rows))


@pytest.fixture
def pool() -> _Pool:
    return _Pool([
        ("cond-1", "acme", "conditional"),
        ("cond-2", "globex", "conditional"),
        ("daily", "acme", "recurring"),
        ("later", "acme", "delayed"),
    ])


@pytest.fixture
def redis() -> MemoryRedis:
    store = MemoryRedis()
    now = datetime.now(timezone.utc)
    for schedule_id in ("cond-1", "cond-2", "daily", "later"):
        due.set_next(store, schedule_id, now)
    return store


def _run(pool: _Pool, redis: MemoryRedis, apply: bool) -> List[dict]:
    return m.run(MigrationContext(redis=redis, encryption_service=None, extra={"catalog_pool": pool}), apply)


def test_a_plan_reports_the_rows_and_changes_nothing(pool: _Pool, redis: MemoryRedis) -> None:
    rows = _run(pool, redis, apply=False)

    assert [(r["store"], r["key"], r["tenant_id"], r["schedule_type"], r["status"]) for r in rows] == [
        ("catalog.schedules", "cond-1", "acme", "conditional", "would_delete"),
        ("catalog.schedules", "cond-2", "globex", "conditional", "would_delete"),
    ]
    assert len(pool.rows) == 4
    assert redis.zscore(due.DUE_KEY, "cond-1") is not None


def test_an_apply_deletes_the_rows_and_their_due_members_and_a_second_run_finds_nothing(
    pool: _Pool, redis: MemoryRedis,
) -> None:
    rows = _run(pool, redis, apply=True)

    assert {(r["key"], r["status"]) for r in rows} == {("cond-1", "deleted"), ("cond-2", "deleted")}
    assert [r[0] for r in pool.rows] == ["daily", "later"]
    assert redis.zscore(due.DUE_KEY, "cond-1") is None and redis.zscore(due.DUE_KEY, "cond-2") is None
    assert redis.zscore(due.DUE_KEY, "daily") is not None and redis.zscore(due.DUE_KEY, "later") is not None

    assert _run(pool, redis, apply=False) == []
    assert _run(pool, redis, apply=True) == []


def test_it_is_registered_as_an_expand_migration_of_platform_data_only() -> None:
    assert m.MIGRATION in REGISTRY
    assert m.MIGRATION.id == "0033_conditional_schedules"
    assert m.MIGRATION.phase == PHASE_EXPAND and m.MIGRATION.reaches_tenant_valkeys is False


def test_the_supported_types_are_the_schedule_types() -> None:
    """What it keeps is what the runtime schedules: a new schedule type would need a new CHECK and migration."""
    from motet.core.commands.distributed_types import ScheduleType

    assert set(m.SUPPORTED_TYPES) == {t.value for t in ScheduleType}
