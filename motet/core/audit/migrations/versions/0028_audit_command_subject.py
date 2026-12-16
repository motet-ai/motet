"""
Motet - Audit migration: what a command acted on, as metadata

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Adds three metadata columns to ``audit.command_events``: ``tool_name``
    (the tool a ``core.tool_execution`` ran), ``workflow_id`` (the workflow
    a workflow command ran) and ``loop_iteration`` (the agent loop round
    that issued the command). They name what a command acted on, never its
    arguments, so the task flow can label a step without reading content.
    An additive change on the ``expand`` branch: the previous build writes
    rows without them.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - The table is partitioned by month; a column added to the parent is
      added to every partition.
"""

from alembic import op

revision = "0028_audit_command_subject"
down_revision = "0027_project_file_sharing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE audit.command_events "
        "ADD COLUMN IF NOT EXISTS tool_name text, "
        "ADD COLUMN IF NOT EXISTS workflow_id text, "
        "ADD COLUMN IF NOT EXISTS loop_iteration integer"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE audit.command_events "
        "DROP COLUMN IF EXISTS tool_name, DROP COLUMN IF EXISTS workflow_id, DROP COLUMN IF EXISTS loop_iteration"
    )
