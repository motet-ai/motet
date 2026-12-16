"""
Motet - Platform migration 0025: a tenant's surfaces and agent surface overrides

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-14

Description:
    Creates ``catalog.surfaces`` (one row per surface in a tenant's
    catalog: a surface the tenant's admin created, ``source`` ``tenant``,
    or one an installed bundle declares, ``source`` ``bundle:<id>``) and
    ``catalog.surface_overrides`` (one row per agent whose surface
    allow-list the tenant's admin set; ``surface_ids`` NULL allows every
    surface). The surfaces and agents APIs write them and move the
    ``surfaces`` revision; the platform projects a tenant's rows to
    ``{tenant}:surfaces:*`` for seats.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Same grants as ``catalog.memory_policies`` (``catalog_rw``).
    - The built-in surfaces (``demo_chat``, ``openai_compat``,
      ``ops_dashboard``, ``cli``) are code, never rows.
"""

from alembic import op

revision = "0025_catalog_surfaces"
down_revision = "0024_bundle_names_declined_only"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog.surfaces (
            tenant_id    text        NOT NULL,
            surface_id   text        NOT NULL,
            display_name text        NOT NULL,
            description  text        NOT NULL DEFAULT '',
            source       text        NOT NULL,
            created_by   text        NOT NULL DEFAULT '',
            created_at   timestamptz NOT NULL DEFAULT now(),
            updated_at   timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, surface_id),
            CONSTRAINT surfaces_source_check CHECK (source = 'tenant' OR source LIKE 'bundle:%')
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog.surface_overrides (
            tenant_id   text        NOT NULL,
            agent_id    text        NOT NULL,
            surface_ids jsonb,
            updated_by  text        NOT NULL DEFAULT '',
            updated_at  timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, agent_id)
        )
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.surfaces TO catalog_rw")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.surface_overrides TO catalog_rw")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.surface_overrides")
    op.execute("DROP TABLE IF EXISTS catalog.surfaces")
