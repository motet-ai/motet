"""
Motet - Catalog migration: each project's file sharing setting

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Adds ``catalog.projects.file_sharing``: who may share a file with the
    project (``members``, ``admins`` or ``off``; default ``members``). An
    additive change on the ``expand`` branch: the previous build reads the
    rows without it.

Dependencies:
    - alembic

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - The tenant projection writes every project's setting to
      ``{tenant}:tenant:catalog_file_sharing`` (``motet.core.tenancy.project_sharing``).
"""

from alembic import op

revision = "0027_project_file_sharing"
down_revision = "0026_expand_branch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE catalog.projects ADD COLUMN IF NOT EXISTS file_sharing text NOT NULL DEFAULT 'members' "
        "CHECK (file_sharing IN ('members', 'admins', 'off'))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE catalog.projects DROP COLUMN IF EXISTS file_sharing")
