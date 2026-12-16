"""
Motet - Catalog migration: drop catalog.approvals.person_may_decide

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    Drops ``catalog.approvals.person_may_decide``: ``deciders`` (0037)
    says who decides a request. On the ``contract`` branch: the previous
    build reads the column, so it goes once no seat runs that build.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase contract
"""

from alembic import op

revision = "0038_drop_person_may_decide"
down_revision = "0026_contract_branch"
branch_labels = None
depends_on = "0037_device_command_rules"


def upgrade() -> None:
    op.execute("ALTER TABLE catalog.approvals DROP COLUMN IF EXISTS person_may_decide")


def downgrade() -> None:
    op.execute("ALTER TABLE catalog.approvals ADD COLUMN IF NOT EXISTS person_may_decide boolean NOT NULL DEFAULT false")
    op.execute("UPDATE catalog.approvals SET person_may_decide = true WHERE deciders = 'person_or_approvers'")
