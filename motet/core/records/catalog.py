"""
Motet - Records: the catalog database

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-05

Description:
    The process's pool for the ``catalog`` schema (service accounts, tenant
    records and compute domains, bundle registries), opened from
    ``MOTET_CATALOG_DATABASE_URL`` with the ``motet_catalog_service`` login
    (role ``catalog_rw``: rows of the ``catalog`` tables only). Only
    platform services hold that URL: the API, the platform worker and
    vault-init.

Dependencies:
    - motet.core.records.postgres: PostgresPool, RecordError
    - motet.core.records.slot: RecordSlot
    - motet.core.records.slot: the pool slot, dropped before a snapshot

    ``CatalogTable`` is the base of each family's Postgres record (its pool,
    the catalog pool unless a test gives one); ``bump_revision`` moves an
    owner's revision in ``catalog.revisions`` inside the caller's
    transaction, and ``family_revisions`` lists every owner's revision for a
    family's projection rebuild.

Usage:
    from motet.core.records.catalog import CatalogTable, bump_revision, catalog_pool
    rows = catalog_pool().run("op", lambda cur: ...)

    class PostgresBudgetRecord(CatalogTable, BudgetRecord):
        def put(self, tenant_id, fields):
            def _fn(cur):
                with cur.connection.transaction():
                    cur.execute("INSERT INTO catalog.budgets ...", (...))
                    bump_revision(cur, "budget", tenant_id)
            self.pool.run("budget_put", _fn)

Notes:
    - ``CatalogUnavailable`` (a ``RecordError``) when this process has no
      catalog database URL: the caller is a process that must not write the
      catalog (a seat, a Compose worker).
"""

from __future__ import annotations

import os
from typing import Any, List, Optional, Tuple

from motet.core.records.postgres import PostgresPool, RecordError
from motet.core.records.slot import RecordSlot

CATALOG_DATABASE_URL_ENV = "MOTET_CATALOG_DATABASE_URL"

_BUMP_SQL = (
    "INSERT INTO catalog.revisions (family, owner, rev) VALUES (%s, %s, 1) "
    "ON CONFLICT (family, owner) DO UPDATE SET rev = catalog.revisions.rev + 1 RETURNING rev"
)


class CatalogUnavailable(RecordError):
    """This process has no catalog database URL."""


def _open_pool() -> PostgresPool:
    dsn = (os.environ.get(CATALOG_DATABASE_URL_ENV) or "").strip()
    if not dsn:
        raise CatalogUnavailable(
            f"This process has no catalog database ({CATALOG_DATABASE_URL_ENV} is not set); "
            "only the API, the platform worker and vault-init write the catalogs"
        )
    return PostgresPool(dsn, name="catalog")


_pool_slot: RecordSlot[PostgresPool] = RecordSlot(_open_pool)


def catalog_pool() -> PostgresPool:
    """The process's catalog pool, opened on first use."""
    return _pool_slot.get()


def bump_revision(cur: Any, family: str, owner: str) -> int:
    """Move ``owner``'s revision of ``family`` by one in the caller's transaction; the new revision."""
    cur.execute(_BUMP_SQL, (family, owner))
    return int(cur.fetchone()[0])


def family_revisions(pool: PostgresPool, family: str) -> List[Tuple[str, int]]:
    """Every owner's revision of ``family``, by owner."""
    def _fn(cur: Any) -> List[Tuple[str, int]]:
        cur.execute("SELECT owner, rev FROM catalog.revisions WHERE family = %s ORDER BY owner", (family,))
        return [(str(owner), int(rev)) for owner, rev in cur.fetchall()]

    return pool.run(f"{family}_revisions", _fn)


class CatalogTable:
    """A family's Postgres record: the catalog pool, or the one a test passes."""

    def __init__(self, pool: Optional[PostgresPool] = None) -> None:
        self._pool = pool

    @property
    def pool(self) -> PostgresPool:
        return self._pool or catalog_pool()


_pool_slot.register_snapshot_unsafe("catalog_pool", close=lambda pool: pool.close())

__all__ = [
    "CATALOG_DATABASE_URL_ENV", "CatalogTable", "CatalogUnavailable", "bump_revision", "catalog_pool",
    "family_revisions",
]
