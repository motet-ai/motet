"""
Motet - Catalog migration: each project's workflow sharing setting

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Adds ``catalog.projects.workflow_sharing``: who may share an authored
    workflow with the project (``members``, ``admins`` or ``off``; default
    ``members``), the same values as ``file_sharing``. An additive change
    on the ``expand`` branch: the previous build reads the rows without it.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - The tenant projection writes every project's setting to
      ``{tenant}:tenant:catalog_workflow_sharing`` (``motet.core.tenancy.project_sharing``).
"""

from alembic import op

revision = "0050_project_workflow_sharing"
down_revision = "0049_approval_notice_marks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE catalog.projects ADD COLUMN IF NOT EXISTS workflow_sharing text NOT NULL DEFAULT 'members' "
        "CHECK (workflow_sharing IN ('members', 'admins', 'off'))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE catalog.projects DROP COLUMN IF EXISTS workflow_sharing")
