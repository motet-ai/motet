"""
Motet - Stored-data migrations: which ones this stack has applied

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    The record of stored-data migrations, one row per migration per stack
    in ``catalog.data_migrations`` (when it ran, the release, how long, its
    report). ``PostgresDataMigrationRecord`` reads and writes it with the
    catalog login and serializes runners with a Postgres advisory lock held
    on its own connection, so two runs never overlap. It also keeps, in
    ``catalog.data_migration_pending``, each migration a tenant still needs
    because its Valkey slept through the run that applied it.
    ``MemoryDataMigrationRecord`` is the same contract in memory, for tests.

Dependencies:
    - motet.core.records.catalog: the catalog pool and its database URL
    - motet.core.records.postgres: jsonb parameters and values
    - psycopg: the lock's own connection

Usage:
    from motet.core.data_migrations.record import PostgresDataMigrationRecord

    record = PostgresDataMigrationRecord()
    with record.locked():
        if "0001_project_label" not in record.applied():
            ...
            record.put("0001_project_label", motet_version="0.5.0", duration_ms=1200, report={...})

Notes:
    - A migration's row is per stack: the run over every awake tenant
      records it, and a tenant created later has no older data. A tenant
      whose Valkey slept through that run has a pending row for it until
      it has had the migration (``add_pending`` / ``pending`` /
      ``clear_pending``).
    - The lock is ``pg_advisory_lock`` on a session that lives for the run;
      a second runner waits, then finds the row recorded. ``try_locked``
      takes it only when it is free (the scheduled catch-up of sleeping
      tenants, which gives way to a deploy's run).
    - ``applied`` raises ``DataMigrationRecordMissing`` on a stack whose
      migrator has not created the table yet; a plan reads that as nothing
      applied, an apply fails.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Iterator, List, Optional

from motet.core.records.catalog import CATALOG_DATABASE_URL_ENV, CatalogTable, CatalogUnavailable
from motet.core.records.postgres import RecordError, json_value, jsonb

# pg_advisory_lock key: any constant the stack uses for nothing else.
_LOCK_KEY = 0x6D6F7465_64617461  # "motedata"


class DataMigrationRecordMissing(RecordError):
    """``catalog.data_migrations`` does not exist yet: the migrator has not run its migration."""


class DataMigrationRecord:
    """Which stored-data migrations this stack applied."""

    def applied(self) -> Dict[str, Dict[str, Any]]:
        """Migration id -> its row (``applied_at``, ``motet_version``, ``duration_ms``, ``report``)."""
        raise NotImplementedError

    def put(self, migration_id: str, *, motet_version: str, duration_ms: int, report: Dict[str, Any]) -> None:
        """Record ``migration_id`` as applied (replacing an earlier row for it)."""
        raise NotImplementedError

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Hold the stack's migration lock for the body."""
        raise NotImplementedError
        yield  # pragma: no cover

    @contextmanager
    def try_locked(self) -> Iterator[bool]:
        """Hold the stack's migration lock for the body when it is free; yields whether it was taken."""
        raise NotImplementedError
        yield False  # pragma: no cover

    def add_pending(self, migration_id: str, tenant_ids: Iterable[str]) -> None:
        """Record that ``tenant_ids`` still need ``migration_id`` (a tenant already pending keeps its row)."""
        raise NotImplementedError

    def pending(self, tenant_id: Optional[str] = None) -> Dict[str, List[str]]:
        """Tenant -> the migrations it still needs, oldest recorded first (only ``tenant_id``'s when given)."""
        raise NotImplementedError

    def clear_pending(self, tenant_id: str, migration_ids: Iterable[str]) -> None:
        """``tenant_id`` has had ``migration_ids``."""
        raise NotImplementedError


class PostgresDataMigrationRecord(CatalogTable, DataMigrationRecord):
    """``catalog.data_migrations`` over the catalog login."""

    def applied(self) -> Dict[str, Dict[str, Any]]:
        def _fn(cur: Any) -> Dict[str, Dict[str, Any]]:
            cur.execute("SELECT id, applied_at, motet_version, duration_ms, report FROM catalog.data_migrations")
            return {
                str(row[0]): {"applied_at": row[1].isoformat() if row[1] else "", "motet_version": str(row[2]),
                              "duration_ms": int(row[3]), "report": json_value(row[4]) or {}}
                for row in cur.fetchall()
            }

        try:
            return self.pool.run("data_migrations_applied", _fn)
        except RecordError as exc:
            from psycopg.errors import UndefinedTable

            if isinstance(exc.__cause__, UndefinedTable):
                raise DataMigrationRecordMissing(
                    "catalog.data_migrations does not exist: run the migrator (Alembic 0020) first"
                ) from exc
            raise

    def put(self, migration_id: str, *, motet_version: str, duration_ms: int, report: Dict[str, Any]) -> None:
        def _fn(cur: Any) -> None:
            cur.execute(
                "INSERT INTO catalog.data_migrations (id, applied_at, motet_version, duration_ms, report) "
                "VALUES (%s, now(), %s, %s, %s) ON CONFLICT (id) DO UPDATE SET applied_at = now(), "
                "motet_version = EXCLUDED.motet_version, duration_ms = EXCLUDED.duration_ms, "
                "report = EXCLUDED.report",
                (migration_id, motet_version, int(duration_ms), jsonb(report)),
            )

        self.pool.run("data_migrations_put", _fn)

    def add_pending(self, migration_id: str, tenant_ids: Iterable[str]) -> None:
        tenants = sorted({str(t) for t in tenant_ids if t})
        if not tenants:
            return

        def _fn(cur: Any) -> None:
            cur.executemany(
                "INSERT INTO catalog.data_migration_pending (tenant_id, migration_id) VALUES (%s, %s) "
                "ON CONFLICT (tenant_id, migration_id) DO NOTHING",
                [(tenant, migration_id) for tenant in tenants],
            )

        self.pool.run("data_migrations_add_pending", _fn)

    def pending(self, tenant_id: Optional[str] = None) -> Dict[str, List[str]]:
        def _fn(cur: Any) -> Dict[str, List[str]]:
            if tenant_id is None:
                cur.execute("SELECT tenant_id, migration_id FROM catalog.data_migration_pending "
                            "ORDER BY tenant_id, recorded_at, migration_id")
            else:
                cur.execute("SELECT tenant_id, migration_id FROM catalog.data_migration_pending "
                            "WHERE tenant_id = %s ORDER BY recorded_at, migration_id", (tenant_id,))
            out: Dict[str, List[str]] = {}
            for tenant, migration in cur.fetchall():
                out.setdefault(str(tenant), []).append(str(migration))
            return out

        return self.pool.run("data_migrations_pending", _fn)

    def clear_pending(self, tenant_id: str, migration_ids: Iterable[str]) -> None:
        ids = sorted({str(m) for m in migration_ids})
        if not ids:
            return

        def _fn(cur: Any) -> None:
            cur.execute("DELETE FROM catalog.data_migration_pending WHERE tenant_id = %s AND migration_id = ANY(%s)",
                        (tenant_id, ids))

        self.pool.run("data_migrations_clear_pending", _fn)

    @contextmanager
    def locked(self) -> Iterator[None]:
        import psycopg

        dsn = (os.environ.get(CATALOG_DATABASE_URL_ENV) or "").strip()
        if not dsn:
            raise CatalogUnavailable(f"stored-data migrations need {CATALOG_DATABASE_URL_ENV} (the platform service)")
        with psycopg.connect(dsn, autocommit=True, connect_timeout=10) as conn:
            conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_KEY,))
            try:
                yield
            finally:
                conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))

    @contextmanager
    def try_locked(self) -> Iterator[bool]:
        import psycopg

        dsn = (os.environ.get(CATALOG_DATABASE_URL_ENV) or "").strip()
        if not dsn:
            raise CatalogUnavailable(f"stored-data migrations need {CATALOG_DATABASE_URL_ENV} (the platform service)")
        with psycopg.connect(dsn, autocommit=True, connect_timeout=10) as conn:
            row = conn.execute("SELECT pg_try_advisory_lock(%s)", (_LOCK_KEY,)).fetchone()
            taken = bool(row and row[0])
            try:
                yield taken
            finally:
                if taken:
                    conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))


class MemoryDataMigrationRecord(DataMigrationRecord):
    """The record in memory (tests)."""

    def __init__(self, rows: Optional[Dict[str, Dict[str, Any]]] = None) -> None:
        self.rows: Dict[str, Dict[str, Any]] = dict(rows or {})
        self.lock_held = False
        # tenant -> migration ids, in the order recorded
        self.pending_rows: Dict[str, List[str]] = {}

    def applied(self) -> Dict[str, Dict[str, Any]]:
        return {k: dict(v) for k, v in self.rows.items()}

    def put(self, migration_id: str, *, motet_version: str, duration_ms: int, report: Dict[str, Any]) -> None:
        self.rows[migration_id] = {"applied_at": datetime.now(timezone.utc).isoformat(),
                                   "motet_version": motet_version, "duration_ms": int(duration_ms), "report": report}

    @contextmanager
    def locked(self) -> Iterator[None]:
        assert not self.lock_held, "the migration lock is not re-entrant"
        self.lock_held = True
        try:
            yield
        finally:
            self.lock_held = False

    @contextmanager
    def try_locked(self) -> Iterator[bool]:
        if self.lock_held:
            yield False
            return
        self.lock_held = True
        try:
            yield True
        finally:
            self.lock_held = False

    def add_pending(self, migration_id: str, tenant_ids: Iterable[str]) -> None:
        for tenant in sorted({str(t) for t in tenant_ids if t}):
            ids = self.pending_rows.setdefault(tenant, [])
            if migration_id not in ids:
                ids.append(migration_id)

    def pending(self, tenant_id: Optional[str] = None) -> Dict[str, List[str]]:
        return {t: list(ids) for t, ids in sorted(self.pending_rows.items())
                if ids and (tenant_id is None or t == tenant_id)}

    def clear_pending(self, tenant_id: str, migration_ids: Iterable[str]) -> None:
        done = set(migration_ids)
        left = [m for m in self.pending_rows.get(tenant_id, []) if m not in done]
        if left:
            self.pending_rows[tenant_id] = left
        else:
            self.pending_rows.pop(tenant_id, None)


__all__ = ["DataMigrationRecord", "DataMigrationRecordMissing", "MemoryDataMigrationRecord",
           "PostgresDataMigrationRecord"]
