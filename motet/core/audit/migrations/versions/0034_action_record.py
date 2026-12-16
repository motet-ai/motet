"""
Motet - Catalog and audit migration: the action record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    Adds ``catalog.action_record_scopes``: where an organization keeps the
    action record (the organization, a project, an agent, or an agent in a
    project) and for how many days (7 to 365). Adds three clear columns to
    ``audit.activity_entries`` for the actions level: ``agent_id`` (the
    agent whose call or turn it was), ``target`` (the system a tool call
    reached: an MCP server, a bundle, ``core``) and ``approval_id`` (the
    approval the call ran under). An additive change on the ``expand``
    branch: the previous build neither reads nor writes them.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - The catalog login reads and writes the scopes; the platform projects
      them to ``{tenant}:policy:oversight`` for seats to read.
    - Entries written before it carry blank values in the new columns.
"""

from alembic import op

revision = "0034_action_record"
down_revision = "0033_approval_person_decides"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog.action_record_scopes (
            scope_id        text PRIMARY KEY,
            tenant_id       text NOT NULL REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE,
            project_id      text NOT NULL DEFAULT '',
            agent_id        text NOT NULL DEFAULT '',
            retention_days  integer NOT NULL CHECK (retention_days BETWEEN 7 AND 365),
            created_by      text NOT NULL DEFAULT '',
            created_at      timestamptz NOT NULL DEFAULT now(),
            UNIQUE (tenant_id, project_id, agent_id)
        )
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.action_record_scopes TO catalog_rw")
    for column in ("agent_id", "target", "approval_id"):
        op.execute(f"ALTER TABLE audit.activity_entries ADD COLUMN IF NOT EXISTS {column} text NOT NULL DEFAULT ''")
    op.execute(
        "CREATE INDEX IF NOT EXISTS activity_entries_level_created ON audit.activity_entries "
        "(tenant_id, level, created_at DESC)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS audit.activity_entries_level_created")
    for column in ("approval_id", "target", "agent_id"):
        op.execute(f"ALTER TABLE audit.activity_entries DROP COLUMN IF EXISTS {column}")
    op.execute("DROP TABLE IF EXISTS catalog.action_record_scopes")
