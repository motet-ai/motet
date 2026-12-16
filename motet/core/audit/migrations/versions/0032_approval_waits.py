"""
Motet - Catalog migration: what an approval request holds up

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    Adds to ``catalog.approvals``: ``waits``, what the request holds up
    (``turn``: a chat turn's own call; ``subagent``: a sub-agent's call,
    whose parent turn waits for it; ``workflow``: a workflow run's step),
    which decides how a decision resumes it; ``root_conversation_id``, the
    conversation the person sees (a sub-agent's request lives in its own
    conversation); and ``workflow_run_id`` for a run's step. An additive
    change on the ``expand`` branch: rows written before it are turns.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - The catalog login (``catalog_rw``) already reads and writes the table.
"""

from alembic import op

revision = "0032_approval_waits"
down_revision = "0031_tool_policy_approvals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE catalog.approvals "
        "ADD COLUMN IF NOT EXISTS waits text NOT NULL DEFAULT 'turn' "
        "CHECK (waits IN ('turn', 'subagent', 'workflow')), "
        "ADD COLUMN IF NOT EXISTS root_conversation_id text NOT NULL DEFAULT '', "
        "ADD COLUMN IF NOT EXISTS workflow_run_id text NOT NULL DEFAULT ''"
    )
    op.execute("CREATE INDEX IF NOT EXISTS approvals_tenant_root ON catalog.approvals "
               "(tenant_id, root_conversation_id) WHERE root_conversation_id <> ''")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS catalog.approvals_tenant_root")
    op.execute("ALTER TABLE catalog.approvals DROP COLUMN IF EXISTS waits, DROP COLUMN IF EXISTS root_conversation_id, "
               "DROP COLUMN IF EXISTS workflow_run_id")
