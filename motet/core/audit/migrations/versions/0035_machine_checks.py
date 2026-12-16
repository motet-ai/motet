"""
Motet - Catalog and audit migration: machine checks

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    Adds ``catalog.check_settings``: how an organization runs each machine
    check (``secrets``, ``personal_data``, ``tool_injection``) for the
    organization, a project, an agent, or an agent in a project: ``off``,
    ``flag`` or ``block``. Adds ``audit.check_outcomes``: one row per hit,
    metadata only (the check, its verdict, the categories found, where it
    looked, the tool, and the person, agent, conversation, task and command
    ids), never the content it read. An additive change on the ``expand``
    branch: the previous build neither reads nor writes them.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - The catalog login reads and writes the settings; the platform projects
      them with the action record's scopes to ``{tenant}:policy:oversight``.
    - The ingest login writes outcomes from ``{tenant}:checks:outcomes``;
      readers select under the same row policies as the activity record;
      the retention login deletes rows past ``expires_at``.
"""

from alembic import op

revision = "0035_machine_checks"
down_revision = "0034_action_record"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog.check_settings (
            setting_id  text PRIMARY KEY,
            tenant_id   text NOT NULL REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE,
            check_name  text NOT NULL CHECK (check_name IN ('secrets', 'personal_data', 'tool_injection')),
            mode        text NOT NULL CHECK (mode IN ('off', 'flag', 'block')),
            project_id  text NOT NULL DEFAULT '',
            agent_id    text NOT NULL DEFAULT '',
            created_by  text NOT NULL DEFAULT '',
            created_at  timestamptz NOT NULL DEFAULT now(),
            UNIQUE (tenant_id, check_name, project_id, agent_id)
        )
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.check_settings TO catalog_rw")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS audit.check_outcomes (
            outcome_id       text NOT NULL,
            tenant_id        text NOT NULL,
            project_id       text NOT NULL DEFAULT '',
            principal_id     text NOT NULL DEFAULT '',
            agent_id         text NOT NULL DEFAULT '',
            conversation_id  text NOT NULL DEFAULT '',
            task_id          text NOT NULL DEFAULT '',
            command_id       text NOT NULL DEFAULT '',
            check_name       text NOT NULL,
            verdict          text NOT NULL CHECK (verdict IN ('flag', 'block')),
            categories       text[] NOT NULL DEFAULT '{}',
            location         text NOT NULL DEFAULT '',
            tool_name        text NOT NULL DEFAULT '',
            created_at       timestamptz NOT NULL,
            expires_at       timestamptz NOT NULL,
            PRIMARY KEY (tenant_id, outcome_id)
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS check_outcomes_created ON audit.check_outcomes (tenant_id, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS check_outcomes_conversation ON audit.check_outcomes "
        "(tenant_id, conversation_id) WHERE conversation_id <> ''"
    )
    op.execute("CREATE INDEX IF NOT EXISTS check_outcomes_expiry ON audit.check_outcomes (expires_at)")
    op.execute("GRANT SELECT, INSERT, DELETE ON audit.check_outcomes TO motet_audit_ingest")
    op.execute("GRANT SELECT ON audit.check_outcomes TO motet_audit_reader, motet_audit_admin")
    op.execute("GRANT SELECT, DELETE ON audit.check_outcomes TO motet_audit_retention")
    op.execute("ALTER TABLE audit.check_outcomes ENABLE ROW LEVEL SECURITY")
    op.execute("CREATE POLICY ingest_all ON audit.check_outcomes TO motet_audit_ingest USING (true) WITH CHECK (true)")
    op.execute(
        "CREATE POLICY reader_own_tenant ON audit.check_outcomes FOR SELECT TO motet_audit_reader "
        "USING (tenant_id = current_setting('motet.tenant_id', true))"
    )
    op.execute("CREATE POLICY admin_all_tenants ON audit.check_outcomes FOR SELECT TO motet_audit_admin USING (true)")
    op.execute("CREATE POLICY retention_all ON audit.check_outcomes TO motet_audit_retention USING (true)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS audit.check_outcomes")
    op.execute("DROP TABLE IF EXISTS catalog.check_settings")
