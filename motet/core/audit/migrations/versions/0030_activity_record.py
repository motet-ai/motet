"""
Motet - Audit migration: the activity record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    Adds ``audit.activity_entries``: what agents did, one entry per
    command recorded at the diagnostics level (and, later, per tool call at
    the actions level), each in two parts. In clear, the metadata: tenant,
    project, principal, conversation, task, command and its parent, the
    command type and tool, the outcome and error class, timing, the level,
    the grant that turned recording on and when the entry expires. Sealed
    under the tenant's key, the content (the command's data and result):
    ``sealed`` holds the encrypted payload store's mapping (its envelope and
    clear labels), opened only through the access check. An additive change
    on the ``expand`` branch: the previous build never reads or writes it.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - The ingest login writes and deletes entries (a conversation's or a
      person's deletion arrives as a tombstone on the same stream); the
      readers select under the same row policies as the command record; the
      retention login deletes entries past ``expires_at``.
"""

from alembic import op

revision = "0030_activity_record"
down_revision = "0029_admin_data_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS audit.activity_entries (
            entry_id          text NOT NULL,
            tenant_id         text NOT NULL,
            project_id        text NOT NULL DEFAULT '',
            principal_id      text NOT NULL DEFAULT '',
            conversation_id   text NOT NULL DEFAULT '',
            task_id           text NOT NULL DEFAULT '',
            command_id        text NOT NULL,
            parent_command_id text NOT NULL DEFAULT '',
            command_type      text NOT NULL DEFAULT '',
            tool_name         text NOT NULL DEFAULT '',
            level             text NOT NULL CHECK (level IN ('diagnostics', 'actions')),
            status            text NOT NULL DEFAULT '',
            error_class       text NOT NULL DEFAULT '',
            duration_ms       integer,
            grant_id          text NOT NULL DEFAULT '',
            created_at        timestamptz NOT NULL,
            expires_at        timestamptz NOT NULL,
            sealed            jsonb,
            PRIMARY KEY (tenant_id, entry_id)
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS activity_entries_command ON audit.activity_entries (tenant_id, command_id)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS activity_entries_conversation ON audit.activity_entries "
        "(tenant_id, conversation_id) WHERE conversation_id <> ''"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS activity_entries_principal ON audit.activity_entries (tenant_id, principal_id)"
    )
    op.execute("CREATE INDEX IF NOT EXISTS activity_entries_expiry ON audit.activity_entries (expires_at)")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON audit.activity_entries TO motet_audit_ingest")
    op.execute("GRANT SELECT ON audit.activity_entries TO motet_audit_reader, motet_audit_admin")
    op.execute("GRANT SELECT, DELETE ON audit.activity_entries TO motet_audit_retention")
    op.execute("ALTER TABLE audit.activity_entries ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY ingest_all ON audit.activity_entries TO motet_audit_ingest USING (true) WITH CHECK (true)"
    )
    op.execute(
        "CREATE POLICY reader_own_tenant ON audit.activity_entries FOR SELECT TO motet_audit_reader "
        "USING (tenant_id = current_setting('motet.tenant_id', true))"
    )
    op.execute(
        "CREATE POLICY admin_all_tenants ON audit.activity_entries FOR SELECT TO motet_audit_admin USING (true)"
    )
    op.execute("CREATE POLICY retention_all ON audit.activity_entries TO motet_audit_retention USING (true)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS audit.activity_entries")
