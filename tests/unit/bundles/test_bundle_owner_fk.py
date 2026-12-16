"""
Motet - Bundle registry owners are tenants by foreign key (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    ``PostgresBundleRecord.write`` sends no tenant lookup of its own: a
    write for an owner with no ``catalog.tenants`` row fails on one of the
    owner foreign keys, which it raises as ``BundleOwnerUnknown``; any
    other error passes through unchanged. Platform migration
    ``0044_bundle_owner_fk`` locks the tables, reports and deletes the
    orphan rows before it adds the constraints, adds each constraint so
    that a second run succeeds, covers every bundle registry table the
    tenant delete clears, and names the constraints the writer knows.

Dependencies:
    - motet.core.bundles.bundle_record: the writer
    - motet.core.audit.migrations.versions 0044: the migration (loaded from its file)

Usage:
    pytest tests/unit/bundles/test_bundle_owner_fk.py -q

Notes:
    - No Postgres: the cursor and the migration's ``execute`` are fakes. The
      constraints themselves are exercised in
      ``tests/integration/test_catalog_bundles_postgres.py``.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, List, Optional, Sequence, Tuple

import pytest

from motet.core.bundles import bundle_record

pytestmark = pytest.mark.unit

MIGRATION = (Path(__file__).resolve().parents[3] / "motet" / "core" / "audit" / "migrations" / "versions"
             / "0044_bundle_owner_fk.py")


def _migration() -> Any:
    spec = importlib.util.spec_from_file_location("migration_0044", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _FkViolation(Exception):
    sqlstate = "23503"

    def __init__(self, constraint: str) -> None:
        super().__init__(f"violates foreign key constraint {constraint!r}")
        self.diag = SimpleNamespace(constraint_name=constraint)


class _Transaction:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: Any) -> bool:
        return False


class _Cursor:
    def __init__(self, fail_on: Optional[Callable[[str], Optional[Exception]]] = None) -> None:
        self.sql: List[str] = []
        self.fail_on = fail_on
        self.connection = SimpleNamespace(transaction=_Transaction)
        self._last: List[Tuple[Any, ...]] = []

    def execute(self, sql: str, params: Tuple[Any, ...] = ()) -> None:
        self.sql.append(sql)
        failure = self.fail_on(sql) if self.fail_on else None
        if failure is not None:
            raise failure
        self._last = [(7,)] if "RETURNING rev" in sql else []

    def fetchone(self) -> Optional[Tuple[Any, ...]]:
        return self._last[0] if self._last else None

    def fetchall(self) -> List[Tuple[Any, ...]]:
        return list(self._last)


class _Pool:
    def __init__(self, cur: _Cursor) -> None:
        self.cur = cur

    def run(self, op: str, fn: Callable[[Any], Any]) -> Any:
        return fn(self.cur)


def _record(cur: _Cursor) -> bundle_record.PostgresBundleRecord:
    return bundle_record.PostgresBundleRecord(_Pool(cur))  # type: ignore[arg-type]


def test_a_write_reads_no_tenant_row_of_its_own() -> None:
    cur = _Cursor()
    rev, state, result = _record(cur).write("acme", lambda tx: "done")
    assert rev == 7 and result == "done" and state.owner == "acme"
    assert not any("catalog.tenants" in sql for sql in cur.sql)
    assert "catalog.revisions" in cur.sql[0]  # the revision bump is the write's first statement


@pytest.mark.parametrize("constraint", sorted(bundle_record.OWNER_CONSTRAINTS))
def test_an_owner_foreign_key_violation_is_bundle_owner_unknown(constraint: str) -> None:
    cur = _Cursor(fail_on=lambda sql: _FkViolation(constraint) if "INSERT" in sql else None)
    with pytest.raises(bundle_record.BundleOwnerUnknown, match="'ghost' is not a tenant") as refused:
        _record(cur).write("ghost", lambda tx: tx.put_install("sales", {}))
    assert isinstance(refused.value.__cause__, _FkViolation)


def test_another_constraint_or_error_passes_through() -> None:
    cur = _Cursor(fail_on=lambda sql: _FkViolation("some_other_fk") if "INSERT" in sql else None)
    with pytest.raises(_FkViolation):
        _record(cur).write("acme", lambda tx: None)

    cur = _Cursor(fail_on=lambda sql: RuntimeError("boom") if "INSERT" in sql else None)
    with pytest.raises(RuntimeError, match="boom"):
        _record(cur).write("acme", lambda tx: None)


def test_the_writer_and_the_migration_name_the_same_constraints() -> None:
    assert set(_migration().CONSTRAINTS) == set(bundle_record.OWNER_CONSTRAINTS)


def test_the_migration_covers_every_bundle_table_the_tenant_delete_clears() -> None:
    from motet.core.tenancy.tenant_purge import CATALOG_TABLES

    purged = {(t.split(".", 1)[1], c) for t, c in CATALOG_TABLES if t.startswith("catalog.bundle_")}
    assert set(_migration().OWNER_TABLES) == purged


def test_it_is_on_the_contract_branch_after_0042() -> None:
    assert _migration().down_revision == "0042_schedules_type_validated"


class _Db:
    """Answers the orphan SELECTs from ``orphans`` and records every statement."""

    def __init__(self, orphans: dict) -> None:
        self.orphans = dict(orphans)
        self.sql: List[str] = []

    def __call__(self, sql: str) -> Sequence[Tuple[Any, ...]]:
        self.sql.append(sql)
        table = sql.split("FROM ", 1)[1].split()[0] if " FROM catalog." in sql else ""
        if sql.startswith("SELECT"):
            return list(self.orphans.get(table, []))
        if sql.startswith("DELETE"):
            self.orphans.pop(table, None)
        return []


def test_orphans_are_reported_and_deleted_before_the_constraints_and_a_second_run_succeeds() -> None:
    m = _migration()
    db = _Db({"catalog.bundle_installs": [("gone", 2)], "catalog.revisions": [("gone", 1)]})

    deleted = m.apply(db)

    assert deleted == [("catalog.bundle_installs", "gone", 2), ("catalog.revisions", "gone", 1)]
    assert db.sql[0].startswith("LOCK TABLE catalog.tenants, catalog.revisions")
    first_alter = next(i for i, sql in enumerate(db.sql) if sql.startswith("ALTER"))
    assert all(not sql.startswith(("SELECT", "DELETE")) for sql in db.sql[first_alter:])
    revisions_where = [sql for sql in db.sql if sql.startswith("DELETE FROM catalog.revisions")]
    assert revisions_where and all("family = 'bundle'" in sql for sql in revisions_where)
    adds = [sql for sql in db.sql if "ADD CONSTRAINT" in sql]
    assert len(adds) == len(m.CONSTRAINTS)
    assert all("REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE" in sql for sql in adds)
    for name in m.CONSTRAINTS:  # each constraint is dropped if present before it is added: a rerun succeeds
        drop = next(i for i, sql in enumerate(db.sql) if f"DROP CONSTRAINT IF EXISTS {name}" in sql)
        add = next(i for i, sql in enumerate(db.sql) if f"ADD CONSTRAINT {name} " in sql)
        assert drop < add
    assert any("ADD COLUMN IF NOT EXISTS bundle_owner" in sql for sql in db.sql)

    again = _Db({})
    assert m.apply(again) == []
    assert [s for s in again.sql if s.startswith("ALTER")] == [s for s in db.sql if s.startswith("ALTER")]
