"""
Motet - Stored-data migration 0021: re-chunk artifacts prepared by an earlier built-in strategy

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    Queues for reindex every artifact with a chunk row whose
    ``prep_strategy_version`` is not the current version of the built-in
    strategy that wrote it (text, DOCX, office documents, JSON, video). The
    DOCX strategy keeps a heading with the content under it instead of
    emitting it as a chunk of its own, and the text and office strategies
    take extraction page separators out of chunk text, so chunks written
    before those versions are re-prepared. The artifacts go into the reindex
    queue the platform drains (``imf.artifacts.reindex_lost``), which runs
    ``core.prepare_artifact_index`` with ``force_reindex`` as each owner;
    nothing is opened or embedded here.

Dependencies:
    - motet.core.data_migrations.m0016_rechunk_for_embedding_window: the chunk-row scan and queueing
    - motet.core.artifacts.preparation.strategies: the built-in strategies and their current versions

Usage:
    python -m motet.core.data_migrations plan --only 0021_rechunk_builtin_strategies
    python -m motet.core.data_migrations apply

Notes:
    - Report rows are per tenant: artifacts queued and artifacts already
      current. A chunk from a registered (non-built-in) strategy is current.
      A second run before the drain finishes queues the same artifacts again
      (the queue is keyed by artifact id, so nothing doubles).
    - Runs in the expand phase.
"""

from __future__ import annotations

from typing import Dict, List

from motet.core.data_migrations.base import DataMigration, MigrationContext, Report
from motet.core.data_migrations.m0016_rechunk_for_embedding_window import queue_outdated_artifacts

MIGRATION_ID = "0021_rechunk_builtin_strategies"


def builtin_strategy_versions() -> Dict[str, str]:
    """Each built-in preparation strategy's id and current version."""
    from motet.core.artifacts.preparation.strategies import builtin_strategies

    return {s.manifest.strategy_id: s.manifest.strategy_version for s in builtin_strategies()}


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every tenant's chunk rows (or ``ctx.tenants``); outdated artifacts queued for reindex when ``apply``."""
    binary = ctx.redis_binary if ctx.redis_binary is not None else ctx.redis
    return queue_outdated_artifacts(ctx.redis, binary, tenants=ctx.tenants, apply=apply,
                                    versions=builtin_strategy_versions())


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Queue every artifact chunked by an earlier built-in preparation strategy for reindex",
    run=run,
)
