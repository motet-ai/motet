"""
Motet - Platform migration 0043: each parked workspace's last reading in the storage sample

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Adds ``seat_bytes`` to ``audit.workspace_storage_samples``: the bytes
    each of the tenant's parked kept workspaces used at the sample, by seat
    id (a JSON object). The storage meter writes it with every sample; while
    the tenant's Valkey sleeps the meter cannot read the workspaces'
    reports there, and charges from this column instead, for the
    workspaces the seat registry still shows parked.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate --phase expand

Notes:
    - On the ``expand`` branch: a column with a default, which a build that
      does not write it leaves at ``{}``. A sample with ``{}`` charges a
      sleeping tenant its ``held_bytes``.
    - The ingest role already has SELECT, INSERT and UPDATE on the table.
"""

from alembic import op

revision = "0043_storage_sample_seat_bytes"
down_revision = "0041_data_migration_pending"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE audit.workspace_storage_samples "
        "ADD COLUMN IF NOT EXISTS seat_bytes jsonb NOT NULL DEFAULT '{}'::jsonb"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE audit.workspace_storage_samples DROP COLUMN IF EXISTS seat_bytes")
