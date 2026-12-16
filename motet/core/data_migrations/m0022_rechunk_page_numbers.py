"""
Motet - Migration 0022: Re-chunk for Correct Page Numbers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-23

Description:
    Queues for reindex every artifact chunked by an earlier version of a
    built-in preparation strategy, for the text (1.4.0) and office document
    (1.2.0) strategies' page numbers. The chunker found each chunk by
    searching the whole text for its opening words, so in a document whose
    boilerplate repeats it matched a later copy and labelled every chunk
    after it with one of the last pages (a 120-page agreement: 323 of 341
    chunks on page 120). Chunks are now found in order, from where the
    previous one started, and take the page their own text starts on. The
    artifacts go into the reindex queue the platform drains
    (``imf.artifacts.reindex_lost``); nothing is opened or embedded here.

Dependencies:
    - motet.core.data_migrations.m0016_rechunk_for_embedding_window: the chunk-row scan and queueing
    - motet.core.data_migrations.m0021_rechunk_builtin_strategies: the built-in strategies' current versions

Usage:
    python -m motet.core.data_migrations plan --only 0022_rechunk_page_numbers
    python -m motet.core.data_migrations apply

Notes:
    - The same scan as 0021 under the new versions: report rows per tenant,
      artifacts queued and artifacts already current; a registered
      (non-built-in) strategy's chunks are current.
    - Runs in the expand phase.
"""

from __future__ import annotations

from typing import List

from motet.core.data_migrations.base import DataMigration, MigrationContext, Report
from motet.core.data_migrations.m0016_rechunk_for_embedding_window import queue_outdated_artifacts
from motet.core.data_migrations.m0021_rechunk_builtin_strategies import builtin_strategy_versions

MIGRATION_ID = "0022_rechunk_page_numbers"


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every tenant's chunk rows (or ``ctx.tenants``); outdated artifacts queued for reindex when ``apply``."""
    binary = ctx.redis_binary if ctx.redis_binary is not None else ctx.redis
    return queue_outdated_artifacts(ctx.redis, binary, tenants=ctx.tenants, apply=apply,
                                    versions=builtin_strategy_versions())


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Queue every artifact chunked before the page-number fix (text 1.4.0, office 1.2.0) for reindex",
    run=run,
)
