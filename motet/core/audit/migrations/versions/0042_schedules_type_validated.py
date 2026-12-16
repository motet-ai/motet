"""
Motet - Platform migration 0042: every schedule row passes schedules_supported_type

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Validates the CHECK ``schedules_supported_type`` on
    ``catalog.schedules`` (a row's ``schedule_type`` is ``immediate``,
    ``delayed`` or ``recurring``), so it holds for every row and not only
    for rows written since it was added. Any row of another type still
    there is deleted first.

Dependencies:
    - alembic (op.execute)

Usage:
    python -m motet.core.audit.migrate --phase contract

Notes:
    - On the ``contract`` branch: a deploy runs it after the ``expand``
      stored-data migrations, of which ``0033_conditional_schedules``
      deletes those rows with their due-set members. The delete here
      covers a stack that runs every platform migration before the
      stored-data migrations (the local stack); a due-set member it
      leaves reads as no schedule and leaves on the due check that
      finds it.
    - Here and not in the stored-data migration: ``ALTER TABLE`` needs
      the table's owner, the migrator's login.
"""

from alembic import op

revision = "0042_schedules_type_validated"
down_revision = "0038_drop_person_may_decide"
branch_labels = None
depends_on = None

DELETE_SQL = "DELETE FROM catalog.schedules WHERE schedule_type NOT IN ('immediate', 'delayed', 'recurring')"
VALIDATE_SQL = "ALTER TABLE catalog.schedules VALIDATE CONSTRAINT schedules_supported_type"


def upgrade() -> None:
    op.execute(DELETE_SQL)
    op.execute(VALIDATE_SQL)


def downgrade() -> None:
    op.execute("ALTER TABLE catalog.schedules DROP CONSTRAINT IF EXISTS schedules_supported_type")
    op.execute(
        "ALTER TABLE catalog.schedules ADD CONSTRAINT schedules_supported_type "
        "CHECK (schedule_type IN ('immediate', 'delayed', 'recurring')) NOT VALID"
    )
