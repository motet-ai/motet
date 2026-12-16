"""
Motet - Platform migration 0026: the contract branch

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-15

Description:
    The root of the ``contract`` branch. Migrations after 0025 go on one of
    two branches, by what they do to the previous build:
    ``contract`` holds removals: dropping or deleting what the previous
    build reads. A deploy runs this branch after the seat roll, once no
    seat runs the previous build.

Dependencies:
    - alembic (branch labels)

Usage:
    python -m motet.core.audit.migrate --phase contract

Notes:
    - A new contract migration names the branch's newest revision as its
      ``down_revision``; a contract migration that drops what an expand
      migration replaced also names that one in ``depends_on``.
    - This revision changes nothing.
"""

revision = "0026_contract_branch"
down_revision = "0025_catalog_surfaces"
branch_labels = ("contract",)
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
