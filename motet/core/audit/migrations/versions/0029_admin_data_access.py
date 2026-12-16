"""
Motet - Catalog and audit migration: admin access to members' data, its grants and its access rows

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Adds ``catalog.tenants.admin_data_access`` (``with_reason`` or ``off``;
    default ``with_reason``) and ``catalog.access_grants``: one row per
    standing a reader has to another person's content beyond the owner and
    a project share. A grant's ``kind`` is a case's access or diagnostics
    part, an approver or reviewer role, or a support share from the person;
    its scope is the organization, a project or agent, or named people (a
    share: its shared items); it has who granted it, why, when it starts and
    ends (open for a role), and when it was ended early. The audit record's
    rows gain the access columns: ``subject_id`` (whose content was read),
    ``access_basis`` (case, reason, support share, approval or review),
    ``grant_id`` and ``item_ref`` (``<kind>:<id>``), with an index for the
    "Access to people's data" view. An additive change on the ``expand``
    branch: the previous build reads tenants without the column, never
    reads the table and writes rows without the access columns.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - The catalog login (``catalog_rw``) reads and writes grants; nothing
      deletes one: an ended grant keeps its row for the record.
"""

from alembic import op

revision = "0029_admin_data_access"
down_revision = "0028_audit_command_subject"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE catalog.tenants ADD COLUMN IF NOT EXISTS admin_data_access text NOT NULL DEFAULT 'with_reason' "
        "CHECK (admin_data_access IN ('with_reason', 'off'))"
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog.access_grants (
            grant_id    text PRIMARY KEY,
            tenant_id   text NOT NULL REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE,
            kind        text NOT NULL CHECK (kind IN
                            ('case_access', 'case_diagnostics', 'approver', 'reviewer', 'support_share')),
            holder_id   text NOT NULL,
            granted_by  text NOT NULL,
            case_id     text,
            name        text NOT NULL DEFAULT '',
            reason      text NOT NULL DEFAULT '',
            project_id  text,
            agent_id    text,
            people      text[] NOT NULL DEFAULT '{}',
            items       jsonb NOT NULL DEFAULT '[]',
            starts_at   timestamptz NOT NULL,
            ends_at     timestamptz,
            ended_at    timestamptz,
            created_at  timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS access_grants_holder ON catalog.access_grants (tenant_id, holder_id, kind)")
    op.execute("CREATE INDEX IF NOT EXISTS access_grants_case ON catalog.access_grants (tenant_id, case_id)")
    op.execute("GRANT SELECT, INSERT, UPDATE ON catalog.access_grants TO catalog_rw")
    op.execute(
        "ALTER TABLE audit.command_events "
        "ADD COLUMN IF NOT EXISTS subject_id text, "
        "ADD COLUMN IF NOT EXISTS access_basis text, "
        "ADD COLUMN IF NOT EXISTS grant_id text, "
        "ADD COLUMN IF NOT EXISTS item_ref text"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS command_events_tenant_subject_time ON audit.command_events "
        "(tenant_id, subject_id, created_at DESC) WHERE subject_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS audit.command_events_tenant_subject_time")
    op.execute(
        "ALTER TABLE audit.command_events DROP COLUMN IF EXISTS subject_id, DROP COLUMN IF EXISTS access_basis, "
        "DROP COLUMN IF EXISTS grant_id, DROP COLUMN IF EXISTS item_ref"
    )
    op.execute("DROP TABLE IF EXISTS catalog.access_grants")
    op.execute("ALTER TABLE catalog.tenants DROP COLUMN IF EXISTS admin_data_access")
