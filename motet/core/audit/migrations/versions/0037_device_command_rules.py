"""
Motet - Catalog migration: command patterns in the tool policy, and who decides an approval

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    ``catalog.tool_rules`` gains ``command``: a command pattern on a
    ``core.device_shell`` rule (``''`` for a rule on the tool itself), the
    ``ask`` effect (the person whose device it is decides), and one rule per
    tool, command, project and agent.

    ``catalog.approvals`` gains ``deciders``: ``approvers`` (the
    organization's approvers), ``person_or_approvers`` (a workflow step its
    author asked the person to confirm; either decides), ``person`` (a
    command on the person's own device) or ``person_then_approvers`` (the
    person first, then the approvers, for a command an organization
    ``approve`` rule matches). ``person_decided_by`` and
    ``person_decided_at`` hold the person's approval while the approvers
    still decide. Rows that let the person decide take
    ``person_or_approvers``. An additive change on the ``expand`` branch;
    0038 drops ``person_may_decide``.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - Rows written before it are rules on a tool (``command = ''``).
"""

from alembic import op

# Every unique and check constraint 0031 put on catalog.tool_rules (its scope, its effect).
_DROP_CONSTRAINTS = """
DO $$
DECLARE c record;
BEGIN
    FOR c IN SELECT conname FROM pg_constraint
             WHERE conrelid = 'catalog.tool_rules'::regclass AND contype IN ('u', 'c')
    LOOP
        EXECUTE format('ALTER TABLE catalog.tool_rules DROP CONSTRAINT %I', c.conname);
    END LOOP;
END $$
"""

revision = "0037_device_command_rules"
down_revision = "0036_provider_tool_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE catalog.tool_rules ADD COLUMN IF NOT EXISTS command text NOT NULL DEFAULT ''")
    # 0031 declared both constraints inline: drop them by what they are, not by a generated name.
    op.execute(_DROP_CONSTRAINTS)
    op.execute("ALTER TABLE catalog.tool_rules ADD CONSTRAINT tool_rules_effect_check "
               "CHECK (effect IN ('allow', 'ask', 'approve', 'deny'))")
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS tool_rules_scope ON catalog.tool_rules "
               "(tenant_id, tool, command, project_id, agent_id)")
    op.execute("ALTER TABLE catalog.tool_rules ADD CONSTRAINT tool_rules_scope_key UNIQUE USING INDEX tool_rules_scope")
    op.execute("ALTER TABLE catalog.approvals ADD COLUMN IF NOT EXISTS deciders text NOT NULL DEFAULT 'approvers' "
               "CHECK (deciders IN ('approvers', 'person_or_approvers', 'person', 'person_then_approvers'))")
    op.execute("ALTER TABLE catalog.approvals ADD COLUMN IF NOT EXISTS person_decided_by text")
    op.execute("ALTER TABLE catalog.approvals ADD COLUMN IF NOT EXISTS person_decided_at timestamptz")
    op.execute("UPDATE catalog.approvals SET deciders = 'person_or_approvers' WHERE person_may_decide")


def downgrade() -> None:
    op.execute("ALTER TABLE catalog.approvals DROP COLUMN IF EXISTS person_decided_at")
    op.execute("ALTER TABLE catalog.approvals DROP COLUMN IF EXISTS person_decided_by")
    op.execute("ALTER TABLE catalog.approvals DROP COLUMN IF EXISTS deciders")
    op.execute("ALTER TABLE catalog.tool_rules DROP CONSTRAINT IF EXISTS tool_rules_scope_key")
    op.execute("DELETE FROM catalog.tool_rules WHERE command <> '' OR effect = 'ask'")
    op.execute("ALTER TABLE catalog.tool_rules ADD CONSTRAINT tool_rules_tenant_id_tool_project_id_agent_id_key "
               "UNIQUE (tenant_id, tool, project_id, agent_id)")
    op.execute("ALTER TABLE catalog.tool_rules DROP CONSTRAINT IF EXISTS tool_rules_effect_check")
    op.execute("ALTER TABLE catalog.tool_rules ADD CONSTRAINT tool_rules_effect_check "
               "CHECK (effect IN ('allow', 'approve', 'deny'))")
    op.execute("ALTER TABLE catalog.tool_rules DROP COLUMN IF EXISTS command")
