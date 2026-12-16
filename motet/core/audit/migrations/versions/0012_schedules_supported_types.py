"""
Motet - Platform migration 0012: schedules are immediate, delayed or recurring

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Adds the CHECK constraint ``schedules_supported_type`` on
    ``catalog.schedules``: a row's ``schedule_type`` is ``immediate``,
    ``delayed`` or ``recurring``. Conditional schedules are not supported,
    so the record refuses a new one whatever writes it.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate

Notes:
    - Schema only. The constraint is added ``NOT VALID``: it binds every
      insert and update and leaves rows already present unchecked until
      ``0042_schedules_type_validated`` validates it.
"""

from alembic import op

revision = "0012_schedules_supported_types"
down_revision = "0011_records_change_log"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE catalog.schedules ADD CONSTRAINT schedules_supported_type "
        "CHECK (schedule_type IN ('immediate', 'delayed', 'recurring')) NOT VALID"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE catalog.schedules DROP CONSTRAINT IF EXISTS schedules_supported_type")
