"""
Motet - Stored-data migration 0018: sealed term index for facts

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    Long-term recall offers the facts the project's sealed term index names
    for a question (``surface`` ``fact``) beside the KNN's hits and the
    newest rows, so a name or an identifier said once in a fact is found
    among thousands however the embedding placed it. A fact written before
    the surface existed has no postings; this migration gives every such row
    its postings the way migration 0015 did for transcript records: each
    fact row of a project is written back through its store, which seals it
    again and logs it with its postings.

    A fact already in the surface's ``docs`` set is current and skipped, so
    a second run reports every project current. A row that does not open is
    reported unreadable and left as it is.

Dependencies:
    - motet.core.data_migrations.m0015_term_index_backfill: ``backfill_memory_surface``
    - motet.core.memory.redis_store: the memory store (fact rows)
    - motet.core.retrieval.term_index: the postings

Usage:
    python -m motet.core.data_migrations plan --only 0018_fact_term_backfill
    python -m motet.core.data_migrations apply

Notes:
    - Report rows are per project: ``{tenant}:{project}:fact`` with the rows
      indexed and skipped.
    - Runs in the expand phase, before the new build serves recall.
"""

from __future__ import annotations

from typing import List

from motet.core.data_migrations.base import DataMigration, MigrationContext, Report
from motet.core.data_migrations.m0015_term_index_backfill import backfill_memory_surface

MIGRATION_ID = "0018_fact_term_backfill"


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Fact rows of every project (or ``ctx.tenants``); postings written when ``apply``."""
    from motet.core.memory.constants import FACT_ROW_TYPE
    from motet.core.retrieval.term_index import SURFACE_FACT

    return backfill_memory_surface(ctx.redis, ctx.encryption_service, row_type=FACT_ROW_TYPE, surface=SURFACE_FACT,
                                   tenants=ctx.tenants, apply=apply)


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Give every memory fact its sealed term postings",
    run=run,
)
