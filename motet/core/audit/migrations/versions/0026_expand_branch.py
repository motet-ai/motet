"""
Motet - Platform migration 0026: the expand branch

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-15

Description:
    The root of the ``expand`` branch. Migrations after 0025 go on one of
    two branches, by what they do to the previous build:
    ``expand`` holds additive changes (new tables, columns, keys and
    grants), which the previous build ignores. A deploy runs this branch
    before the new platform starts.

Dependencies:
    - alembic (branch labels)

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - A new expand migration names the branch's newest revision as its
      ``down_revision``.
    - This revision changes nothing.
"""

revision = "0026_expand_branch"
down_revision = "0025_catalog_surfaces"
branch_labels = ("expand",)
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
