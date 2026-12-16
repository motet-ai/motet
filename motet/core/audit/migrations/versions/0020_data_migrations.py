"""
Motet - Platform migration 0020: the stored-data migration record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Creates ``catalog.data_migrations``: one row per stored-data migration
    this stack has applied (``motet.core.data_migrations``), with when it
    ran, the release that ran it, how long it took and its report (counts
    per store and status, and the keys it accepted as unreadable).

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Same grants as the other catalog tables (``catalog_rw``): the
      platform service runs the data migrations with the catalog login.
"""

from alembic import op

revision = "0020_data_migrations"
down_revision = "0019_catalog_projects"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE catalog.data_migrations (
            id            text PRIMARY KEY,
            applied_at    timestamptz NOT NULL DEFAULT now(),
            motet_version text NOT NULL DEFAULT '',
            duration_ms   bigint NOT NULL DEFAULT 0,
            report        jsonb NOT NULL DEFAULT '{}'::jsonb
        )
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.data_migrations TO catalog_rw")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.data_migrations")
