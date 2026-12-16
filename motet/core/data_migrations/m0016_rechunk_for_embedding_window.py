"""
Motet - Stored-data migration 0016: re-chunk indexed artifacts for the embedding window

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    Artifact chunks are sized to the embedding model's window (about 1,000
    characters) and a chunk's embedding input leads with its section's
    heading path (text strategy 1.1.0). Chunks written by an earlier
    strategy version are longer than the model reads and carry no
    headings in their vectors, so their artifacts are re-indexed: this
    migration finds every chunk row whose ``prep_strategy_version`` is not
    the current one and queues its artifact, as its owner, in the reindex
    queue the platform drains (``imf.artifacts.reindex_lost``), which runs
    ``core.prepare_artifact_index`` with ``force_reindex``. Nothing is
    opened or embedded here; the drain does the work a few artifacts per
    tenant per pass, and each re-index replaces the old chunks and their
    postings.

Dependencies:
    - motet.core.rag.reindex_queue: the queue (``queue_artifacts``)
    - motet.core.artifacts.preparation.strategies.text: the current strategy version

Usage:
    python -m motet.core.data_migrations plan --only 0016_rechunk_for_embedding_window
    python -m motet.core.data_migrations apply

Notes:
    - Report rows are per tenant: how many artifacts were queued and how
      many are already on the current version. A second run before the
      drain has finished queues the same artifacts again (the queue is a
      hash keyed by artifact id, so nothing doubles).
    - Runs in the expand phase.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

from motet.core.data_migrations.base import CURRENT, DataMigration, MigrationContext, Report
from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

MIGRATION_ID = "0016_rechunk_for_embedding_window"


def queue_outdated_artifacts(redis: Any, binary: Any, *, tenants: Optional[Iterable[str]] = None,
                             apply: bool, versions: Optional[Mapping[str, str]] = None) -> List[Report]:
    """Every artifact with a chunk from an earlier strategy version is queued for reindex; one report row per tenant.

    ``versions`` maps a strategy id to its current version (the text strategy's when omitted); a chunk of a
    strategy not in it is current.
    """
    from motet.core.artifacts.preparation.strategies.text import TEXT_STRATEGY_ID, TEXT_STRATEGY_VERSION
    from motet.core.rag.reindex_queue import queue_artifacts

    current_versions = dict(versions) if versions is not None else {TEXT_STRATEGY_ID: TEXT_STRATEGY_VERSION}
    wanted = set(tenants) if tenants else None
    outdated: Dict[str, Dict[str, Tuple[str, str, str]]] = {}
    current: Dict[str, Set[str]] = {}
    for raw in scan_each_tenant(redis, "artifact_chunk:*", platform=True, count=1000):
        key = redis_text(raw)
        tenant_id = key.split(":", 1)[0]
        if wanted is not None and tenant_id not in wanted:
            continue
        if redis_text(redis.type(key)) != "hash":
            continue
        fields = [redis_text(v) if v is not None else "" for v in
                  (binary.hmget(key, "source_artifact_id", "principal_id", "project_id", "prep_strategy_id",
                                "prep_strategy_version") or [None] * 5)]
        source_id, principal_id, project_id, strategy_id, version = fields
        if not source_id:
            continue
        if strategy_id in current_versions and version != current_versions[strategy_id]:
            outdated.setdefault(tenant_id, {})[source_id] = (source_id, principal_id, project_id)
        else:
            current.setdefault(tenant_id, set()).add(source_id)
    reports: List[Report] = []
    for tenant_id in sorted(set(outdated) | set(current)):
        stale = outdated.get(tenant_id, {})
        queued = queue_artifacts(redis, tenant_id, list(stale.values())) if (apply and stale) else 0
        status = CURRENT if not stale else ("queued" if apply else "would_queue")
        reports.append({"store": "artifact_chunk", "key": tenant_id, "status": status,
                        "outdated": len(stale), "queued": queued,
                        "current": len(current.get(tenant_id, set()) - set(stale))})
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every tenant's chunk rows (or ``ctx.tenants``); outdated artifacts queued for reindex when ``apply``."""
    binary = ctx.redis_binary if ctx.redis_binary is not None else ctx.redis
    return queue_outdated_artifacts(ctx.redis, binary, tenants=ctx.tenants, apply=apply)


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Queue every artifact chunked by an earlier text strategy for reindex at the embedding window",
    run=run,
)
