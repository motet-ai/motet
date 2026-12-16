"""
Motet - Catalog migration: each project's setting for agents' own code and members' accounts

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    Adds ``catalog.projects.agent_accounts``: whether members of the
    project may give agents' own code in a workspace their Lockbox entries
    (``off`` or ``on``; default ``off``). An additive change on the
    ``expand`` branch: the previous build reads the rows without it.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - The tenant projection writes every project's setting to
      ``{tenant}:tenant:catalog_agent_accounts`` (``motet.core.tenancy.agent_accounts``).
"""

from alembic import op

revision = "0047_project_agent_accounts"
down_revision = "0046_people_invitations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE catalog.projects ADD COLUMN IF NOT EXISTS agent_accounts text NOT NULL DEFAULT 'off' "
        "CHECK (agent_accounts IN ('off', 'on'))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE catalog.projects DROP COLUMN IF EXISTS agent_accounts")
