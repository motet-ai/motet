"""
Motet - Stored-data migration 0028: standing instructions get their own index

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    Every turn injects its owner's standing instructions (current
    ``instruction`` facts from a trusted source), which the turn reads from
    the instruction indexes: a principal's in
    ``principal:<id>:instructions:idx``, the project's in
    ``idx:project_instructions`` (``RedisStore.instruction_facts``). A
    write files an instruction there; this migration files the
    instructions stored before the indexes existed. Each is written back
    through ``RedisStore.upsert``, still sealed, so the index entry and the
    change log's index list follow (a rebuild after a loss restores it).

Dependencies:
    - motet.core.data_migrations.m0006_pinned_fact_index: ``file_in_owner_index``, the per-row step
    - motet.core.data_migrations.m0002_fact_record: the memory item key scan

Usage:
    python -m motet.core.data_migrations plan --only 0028_instruction_index
    python -m motet.core.data_migrations apply

Notes:
    - An instruction already in its owner's index is ``current``, so a
      second run reports every row ``current``.
    - Report rows name the key, the fact's kind and source, never its text.
    - A row that does not decrypt is reported ``unreadable`` and left in
      place; an outage fails the run.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from motet.core.data_migrations.base import DataMigration, MigrationContext, Report
from motet.core.data_migrations.m0002_fact_record import memory_item_keys
from motet.core.data_migrations.m0006_pinned_fact_index import file_in_owner_index
from motet.core.memory.facts import INSTRUCTION_INDEX

MIGRATION_ID = "0028_instruction_index"


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every memory item in every tenant (or ``ctx.tenants``); one report row per item."""
    stores: Dict[Tuple[str, str], Any] = {}
    return [file_in_owner_index(ctx.redis, key, ctx.encryption_service, apply=apply, stores=stores,
                                owner=INSTRUCTION_INDEX)
            for key in memory_item_keys(ctx.redis, ctx.tenants)]


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="File current instructions from a trusted source in their owner's instruction index",
    run=run,
)
