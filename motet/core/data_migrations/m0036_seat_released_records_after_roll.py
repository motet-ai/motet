"""
Motet - Stored-data migration 0036: released seat records after the roll

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    The rewrite of migration 0035 once more, in the contract phase: during
    a deploy, platform workers on the previous build keep recording a
    release that keeps no memory as ``hibernated`` until the seat roll
    ends. After it, no worker writes that shape, and this run leaves the
    registry with ``hibernated`` only where a memory file is on a shelf.

Dependencies:
    - motet.core.data_migrations.m0035_seat_released_records: the rewrite

Usage:
    python -m motet.core.data_migrations plan --only 0036_seat_released_records_after_roll
    python -m motet.core.data_migrations apply --phase contract

Notes:
    - Report rows are 0035's. On a stack whose 0035 run found every record
      and no old worker released a seat since, it finds nothing.
"""

from __future__ import annotations

from motet.core.data_migrations.base import PHASE_CONTRACT, DataMigration
from motet.core.data_migrations.m0035_seat_released_records import rewrite_released_records

MIGRATION_ID = "0036_seat_released_records_after_roll"

MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="After the roll: hibernated seat records that keep no memory become stopped or are discarded",
    run=rewrite_released_records,
    phase=PHASE_CONTRACT,
    reaches_tenant_valkeys=False,
)
