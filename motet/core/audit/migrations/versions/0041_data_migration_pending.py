"""
Motet - Platform migration 0041: stored-data migrations a tenant still needs

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    Creates ``catalog.data_migration_pending``: one row per stored-data
    migration and tenant that the stack has recorded as applied but that
    tenant has not had yet, because its Valkey slept through the deploy
    that ran it. The row goes when the tenant has had the migration; it
    counts the attempts and keeps the last error of one that failed.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Same grants as the other catalog tables (``catalog_rw``): the
      platform service runs the data migrations with the catalog login.
    - The primary key leads with the tenant (what a waking tenant reads);
      the second index answers "who is left" for one migration.
"""

from alembic import op

revision = "0041_data_migration_pending"
down_revision = "0040_workspace_storage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE catalog.data_migration_pending (
            tenant_id       text        NOT NULL,
            migration_id    text        NOT NULL,
            recorded_at     timestamptz NOT NULL DEFAULT now(),
            attempts        integer     NOT NULL DEFAULT 0,
            last_attempt_at timestamptz,
            last_error      text        NOT NULL DEFAULT '',
            PRIMARY KEY (tenant_id, migration_id)
        )
        """
    )
    op.execute("CREATE INDEX data_migration_pending_migration ON catalog.data_migration_pending (migration_id)")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.data_migration_pending TO catalog_rw")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.data_migration_pending")
