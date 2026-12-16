"""
Motet - Platform migration 0019: projects in the catalog

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    Creates ``catalog.projects``: one row per project inside a tenant
    (name, status, description, ISO ``created_at`` / ``updated_at``
    strings as the registry writes them); deleting the tenant deletes
    them. Every tenant already in ``catalog.tenants`` gets its ``default``
    project. Drops ``catalog.motets`` without copying its rows. Names the
    project column ``project_id`` on ``audit.command_events``,
    ``catalog.service_accounts`` and ``catalog.schedules``.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Same grants as the other catalog tables (``catalog_rw``).
    - A tenant created later gets its ``default`` project from the
      registry (``TenantRegistry.create_tenant``).
"""

from alembic import op

revision = "0019_catalog_projects"
down_revision = "0018_catalog_principals"
branch_labels = None
depends_on = None

_RENAMED = ("audit.command_events", "catalog.service_accounts", "catalog.schedules")


def upgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.motets")
    op.execute(
        """
        CREATE TABLE catalog.projects (
            tenant_id   text NOT NULL REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE,
            project_id  text NOT NULL,
            name        text NOT NULL,
            status      text NOT NULL,
            description text NOT NULL DEFAULT '',
            created_at  text NOT NULL,
            updated_at  text NOT NULL,
            PRIMARY KEY (tenant_id, project_id)
        )
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.projects TO catalog_rw")
    op.execute(
        """
        INSERT INTO catalog.projects (tenant_id, project_id, name, status, description, created_at, updated_at)
        SELECT tenant_id, 'default', 'Default', 'active', '',
               to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"'),
               to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"')
        FROM catalog.tenants
        """
    )
    for table in _RENAMED:
        op.execute(f"ALTER TABLE {table} RENAME COLUMN motet_id TO project_id")


def downgrade() -> None:
    for table in _RENAMED:
        op.execute(f"ALTER TABLE {table} RENAME COLUMN project_id TO motet_id")
    op.execute("DROP TABLE IF EXISTS catalog.projects")
    op.execute(
        """
        CREATE TABLE catalog.motets (
            tenant_id   text NOT NULL REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE,
            motet_id    text NOT NULL,
            name        text NOT NULL,
            status      text NOT NULL,
            description text NOT NULL DEFAULT '',
            created_at  text NOT NULL,
            updated_at  text NOT NULL,
            PRIMARY KEY (tenant_id, motet_id)
        )
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.motets TO catalog_rw")
