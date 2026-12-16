"""
Motet - Catalog migration: an approval its own person may decide

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    Adds ``catalog.approvals.person_may_decide``: true for a workflow step
    its author marked ``requires_confirmation`` (the person running the
    workflow confirms it, as well as the organization's approvers); false
    for a call the organization's tool policy put behind approval (its
    approvers only). An additive change on the ``expand`` branch.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - Rows written before it are the tool policy's (false).
"""

from alembic import op

revision = "0033_approval_person_decides"
down_revision = "0032_approval_waits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE catalog.approvals ADD COLUMN IF NOT EXISTS person_may_decide boolean NOT NULL DEFAULT false")


def downgrade() -> None:
    op.execute("ALTER TABLE catalog.approvals DROP COLUMN IF EXISTS person_may_decide")
