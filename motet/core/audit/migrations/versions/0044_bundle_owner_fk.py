"""
Motet - Platform migration 0044: every bundle registry owner is a tenant, by foreign key

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    Makes ``catalog.tenants`` the parent of every bundle registry row:

    - ``catalog.bundle_installs``, ``_history``, ``_packages``, ``_images``,
      ``_names`` and ``_publishers`` by ``owner``, ``catalog.bundle_withdrawn``
      and ``_claims`` by ``publisher``: a foreign key to
      ``catalog.tenants (tenant_id)`` with ``ON DELETE CASCADE``;
    - the bundle family's ``catalog.revisions`` rows: a stored generated
      column ``bundle_owner`` (the owner when ``family = 'bundle'``, else
      NULL) with the same foreign key. The other families' revisions are
      not constrained (NULL is not checked).

    A registry write for an owner with no tenant row is refused by
    Postgres at the write's first statement (the revision bump), and
    deleting a tenant row deletes its registry and its bundle revision.

    Before the constraints are added, every row naming an owner that is
    not a tenant is reported (one warning per table and owner, with the
    row count) and deleted, under locks that keep a writer from adding
    one in between.

Dependencies:
    - alembic (op.execute, op.get_bind)
    - sqlalchemy (text)
    - structlog: the orphan report

Usage:
    python -m motet.core.audit.migrate --phase contract

Notes:
    - On the ``contract`` branch: the deploy's contract phase runs it after
      the seat roll, before the contract stored-data migrations.
    - Safe to run again: the deletes find nothing, the column is added
      ``IF NOT EXISTS`` and each constraint is dropped ``IF EXISTS`` and
      added again.
    - ``motet.core.bundles.bundle_record.OWNER_CONSTRAINTS`` names these
      constraints; the writer turns their violation into
      ``BundleOwnerUnknown``.
    - Schema and rows of the catalog only; the migration reads no other
      store. The Valkey keys such owners left are
      ``0032_orphan_tenant_data``'s.
"""

from typing import Any, Callable, List, Sequence, Tuple

import structlog
from alembic import op
from sqlalchemy import text

revision = "0044_bundle_owner_fk"
down_revision = "0042_schedules_type_validated"
branch_labels = None
depends_on = None

logger = structlog.get_logger("motet.core.audit.migrations")

# (table, column naming the owner) of the bundle registry.
OWNER_TABLES: Tuple[Tuple[str, str], ...] = (
    ("bundle_installs", "owner"),
    ("bundle_history", "owner"),
    ("bundle_packages", "owner"),
    ("bundle_images", "owner"),
    ("bundle_names", "owner"),
    ("bundle_publishers", "owner"),
    ("bundle_withdrawn", "publisher"),
    ("bundle_claims", "publisher"),
)
REVISIONS_COLUMN = "bundle_owner"
REVISIONS_CONSTRAINT = "revisions_bundle_owner_tenant"


def constraint_name(table: str, column: str) -> str:
    return f"{table}_{column}_tenant"


CONSTRAINTS: Tuple[str, ...] = tuple(constraint_name(t, c) for t, c in OWNER_TABLES) + (REVISIONS_CONSTRAINT,)

_NOT_A_TENANT = "NOT IN (SELECT tenant_id FROM catalog.tenants)"

# (table, column, extra condition) a row of which names an owner that must be a tenant.
_TARGETS: Tuple[Tuple[str, str, str], ...] = (
    tuple((t, c, "") for t, c in OWNER_TABLES) + (("revisions", "owner", " AND family = 'bundle'"),)
)


def statements() -> List[str]:
    """The DDL after the orphan delete, in order."""
    out = [
        f"ALTER TABLE catalog.revisions ADD COLUMN IF NOT EXISTS {REVISIONS_COLUMN} text "
        "GENERATED ALWAYS AS (CASE WHEN family = 'bundle' THEN owner END) STORED",
    ]
    for table, column in OWNER_TABLES:
        name = constraint_name(table, column)
        out.append(f"ALTER TABLE catalog.{table} DROP CONSTRAINT IF EXISTS {name}")
        out.append(f"ALTER TABLE catalog.{table} ADD CONSTRAINT {name} FOREIGN KEY ({column}) "
                   "REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE")
    out.append(f"ALTER TABLE catalog.revisions DROP CONSTRAINT IF EXISTS {REVISIONS_CONSTRAINT}")
    out.append(f"ALTER TABLE catalog.revisions ADD CONSTRAINT {REVISIONS_CONSTRAINT} FOREIGN KEY "
               f"({REVISIONS_COLUMN}) REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE")
    return out


def apply(execute: Callable[[str], Sequence[Tuple[Any, ...]]]) -> List[Tuple[str, str, int]]:
    """Lock, report and delete the orphans, then add the constraints; ``(table, owner, rows)`` deleted.

    ``execute(sql)`` runs one statement in the migration's transaction and
    returns its rows (an empty list for a statement that returns none).
    """
    tables = ", ".join(["catalog.tenants", "catalog.revisions"] + [f"catalog.{t}" for t, _ in OWNER_TABLES])
    # A tenant delete or a registry write between the delete and the constraint would fail it.
    execute(f"LOCK TABLE {tables} IN SHARE ROW EXCLUSIVE MODE")
    deleted: List[Tuple[str, str, int]] = []
    for table, column, extra in _TARGETS:
        where = f"{column} {_NOT_A_TENANT}{extra}"
        for owner, count in execute(f"SELECT {column}, count(*) FROM catalog.{table} WHERE {where} "
                                    f"GROUP BY {column} ORDER BY {column}"):
            deleted.append((f"catalog.{table}", str(owner), int(count)))
            logger.warning("bundle_owner_not_a_tenant_deleted", table=f"catalog.{table}", owner=str(owner),
                           rows=int(count))
        execute(f"DELETE FROM catalog.{table} WHERE {where}")
    for sql in statements():
        execute(sql)
    return deleted


def _bind_execute(sql: str) -> Sequence[Tuple[Any, ...]]:
    result = op.get_bind().execute(text(sql))
    return [tuple(row) for row in result] if result.returns_rows else []


def upgrade() -> None:
    apply(_bind_execute)


def downgrade() -> None:
    for table, column in OWNER_TABLES:
        op.execute(f"ALTER TABLE catalog.{table} DROP CONSTRAINT IF EXISTS {constraint_name(table, column)}")
    op.execute(f"ALTER TABLE catalog.revisions DROP CONSTRAINT IF EXISTS {REVISIONS_CONSTRAINT}")
    op.execute(f"ALTER TABLE catalog.revisions DROP COLUMN IF EXISTS {REVISIONS_COLUMN}")
