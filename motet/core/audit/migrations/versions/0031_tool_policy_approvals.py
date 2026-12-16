"""
Motet - Catalog migration: an organization's tool policy and its approval requests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    Adds ``catalog.tool_rules``: an organization's rules for its agents'
    tools, each naming a tool or a group (``mcp.github.*``), a project or
    every project (``''``), an agent or every agent (``''``), and its
    effect: ``allow``, ``approve`` or ``deny``. The tool policy API writes
    rows and moves the ``tool_policy`` revision; the platform projects each
    tenant's rules to ``{tenant}:policy:tools`` for seats.

    Adds ``catalog.approvals``: one row per turn suspended for approval,
    ingested from the tenant's ``approvals:requests`` stream. In clear: who,
    where (project, agent, conversation, task, checkpoint), the tool names,
    the status (``pending``, ``approved``, ``rejected``, ``expired``), who
    decided and when, and when it expires. Sealed under the tenant's key:
    the calls' arguments (``sealed``) and an approver's edited arguments
    (``decision_sealed``). An additive change on the ``expand`` branch.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - The catalog login (``catalog_rw``) reads and writes both tables.
"""

from alembic import op

revision = "0031_tool_policy_approvals"
down_revision = "0030_activity_record"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog.tool_rules (
            rule_id     text PRIMARY KEY,
            tenant_id   text NOT NULL REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE,
            tool        text NOT NULL,
            project_id  text NOT NULL DEFAULT '',
            agent_id    text NOT NULL DEFAULT '',
            effect      text NOT NULL CHECK (effect IN ('allow', 'approve', 'deny')),
            note        text NOT NULL DEFAULT '',
            created_by  text NOT NULL DEFAULT '',
            created_at  timestamptz NOT NULL DEFAULT now(),
            UNIQUE (tenant_id, tool, project_id, agent_id)
        )
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.tool_rules TO catalog_rw")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog.approvals (
            approval_id      text PRIMARY KEY,
            tenant_id        text NOT NULL REFERENCES catalog.tenants (tenant_id) ON DELETE CASCADE,
            project_id       text NOT NULL DEFAULT '',
            principal_id     text NOT NULL,
            agent_id         text NOT NULL DEFAULT '',
            conversation_id  text NOT NULL DEFAULT '',
            task_id          text NOT NULL DEFAULT '',
            checkpoint_id    text NOT NULL,
            tool_names       text[] NOT NULL DEFAULT '{}',
            status           text NOT NULL DEFAULT 'pending'
                                 CHECK (status IN ('pending', 'approved', 'rejected', 'expired')),
            sealed           jsonb,
            decided_by       text,
            decided_at       timestamptz,
            decision_note    text NOT NULL DEFAULT '',
            edited           boolean NOT NULL DEFAULT false,
            decision_sealed  jsonb,
            resume_task_id   text,
            created_at       timestamptz NOT NULL,
            expires_at       timestamptz NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS approvals_tenant_status ON catalog.approvals (tenant_id, status, created_at DESC)")
    op.execute("CREATE INDEX IF NOT EXISTS approvals_tenant_person ON catalog.approvals (tenant_id, principal_id, created_at DESC)")
    op.execute("GRANT SELECT, INSERT, UPDATE ON catalog.approvals TO catalog_rw")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS catalog.approvals")
    op.execute("DROP TABLE IF EXISTS catalog.tool_rules")
