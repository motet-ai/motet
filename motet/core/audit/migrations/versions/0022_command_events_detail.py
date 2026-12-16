"""
Motet - Platform migration 0022: audit rows get a detail

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    ``audit.command_events`` gains ``detail`` (text, nullable): a short
    human-written note an API action records with its row, such as the
    reason an admin gave for viewing a person's memory facts. Commands
    leave it empty.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Altering the partitioned parent alters every partition.
    - The table's grants are table-wide, so every audit role reads the new
      column as it reads the others.
"""

from alembic import op

revision = "0022_command_events_detail"
down_revision = "0021_drop_model_usage_api_mode"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE audit.command_events ADD COLUMN IF NOT EXISTS detail text")


def downgrade() -> None:
    op.execute("ALTER TABLE audit.command_events DROP COLUMN IF EXISTS detail")
