"""
Motet - Platform migration 0024: bundle names hold declined names only

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-14

Description:
    ``catalog.bundle_names`` keeps one kind of row: a name an owner
    declined. Whether a bundle runs on its bundle seat follows from its
    installed catalog (a bundle with code is hosted), so no row records it.
    This migration deletes the ``hosted`` rows and narrows the ``kind``
    check to ``declined``.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - The platform's registry projection deletes the matching Valkey keys
      on its next pass over each owner (it removes keys it no longer
      writes).
    - The downgrade widens the check again; the deleted rows are not
      restored.
"""

from alembic import op

revision = "0024_bundle_names_declined_only"
down_revision = "0023_catalog_memory_policies"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM catalog.bundle_names WHERE kind = 'hosted'")
    op.execute("ALTER TABLE catalog.bundle_names DROP CONSTRAINT IF EXISTS bundle_names_kind_check")
    op.execute(
        "ALTER TABLE catalog.bundle_names ADD CONSTRAINT bundle_names_kind_check CHECK (kind IN ('declined'))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE catalog.bundle_names DROP CONSTRAINT IF EXISTS bundle_names_kind_check")
    op.execute(
        "ALTER TABLE catalog.bundle_names ADD CONSTRAINT bundle_names_kind_check "
        "CHECK (kind IN ('declined', 'hosted'))"
    )
