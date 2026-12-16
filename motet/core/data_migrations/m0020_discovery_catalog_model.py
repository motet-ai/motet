"""
Motet - Stored-data migration 0020: the discovery catalogs at the catalog model's dimension

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    The tool catalog's embedding model is the stack's model
    (``Config.embedding_model``, EmbeddingGemma 2, 768 dimensions). A
    discovery index created for an earlier model has another dimension, and
    its documents hold that model's vectors, so a question embedded by the
    current model matches nothing in it. This migration brings every
    discovery catalog to the current model:

    1. The platform catalog (``motet:fd:*``, index ``imf_function_discovery_idx``)
       when its live index dimension differs: the index is dropped, its
       documents deleted and the index created again at the model's
       dimension (``_ValkeyVectorRetriever.clear_all``), then the catalog is
       rebuilt from its stored sources (``rebuild_catalog``: the builtins
       and every MCP source, re-embedded by the current model). Its blob is
       built again and every provisioned tenant gets the new version
       (``refresh_tenant_catalogs``).
    2. Each tenant catalog the same way, after the platform's: cleared,
       its manifest and blob copy written (``materialize_tenant_catalog``)
       and the tenant's own sources re-embedded.

    A catalog whose index already has the model's dimension is current, so
    a second run reports every catalog current.

Dependencies:
    - motet.core.tools.catalog_publisher: open_discovery_store, rebuild_catalog
    - motet.core.tools.tenant_catalog: materialize_tenant_catalog, refresh_tenant_catalogs, the index names
    - motet.core.data_migrations.search_index_schema: live_schema (the live dimension)

Usage:
    python -m motet.core.data_migrations plan --only 0020_discovery_catalog_model
    python -m motet.core.data_migrations apply

Notes:
    - Report rows: one per catalog (``discovery_catalog``), keyed by the
      index name, with the live and wanted dimensions and the sources rebuilt.
    - Runs in the expand phase on the platform worker, which holds the
      embedding service; a rebuild re-embeds every catalog entry, so a
      catalog of a few hundred tools takes seconds.
    - Caught up by the scheduled pass only (``catch_up=BACKGROUND``):
      it re-embeds a discovery catalog (seconds a tenant), a per-tenant cost a first message
      would feel at a wake.
"""

from __future__ import annotations

from typing import Any, List, Optional, Set

import structlog

from motet.core.data_migrations.base import BACKGROUND, CURRENT, DataMigration, MigrationContext, Report
from motet.core.data_migrations.search_index_schema import live_dimension
from motet.core.tenancy.search_indexes import model_dimension
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

MIGRATION_ID = "0020_discovery_catalog_model"


def discovery_catalogs(redis: Any, tenants: Optional[Set[str]]) -> List[Optional[str]]:
    """The catalogs with a live discovery index: ``None`` for the platform's first, then tenant ids."""
    from motet.core.tools.tenant_catalog import base_index_name

    base = base_index_name()
    scopes: List[Optional[str]] = []
    names = sorted(redis_text(n) for n in (redis.execute_command("FT._LIST") or []))
    if base in names:
        scopes.append(None)
    for name in names:
        if name.startswith(base + "_"):
            tenant_id = name[len(base) + 1:]
            if tenant_id and (tenants is None or tenant_id in tenants):
                scopes.append(tenant_id)
    return scopes


def rebuild_at_dimension(redis: Any, scope: Optional[str], *, dim: int, apply: bool) -> Report:
    """One catalog brought to ``dim``; its report row."""
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync
    from motet.core.tools import catalog_publisher as publisher
    from motet.core.tools.tenant_catalog import (
        base_index_name,
        materialize_tenant_catalog,
        refresh_tenant_catalogs,
        tenant_index_name,
    )

    index = tenant_index_name(scope) if scope else base_index_name()
    live = live_dimension(redis, index)
    row: Report = {"store": "discovery_catalog", "key": index, "tenant_id": scope or "platform", "from_dim": live,
                   "dim": dim}
    if live == dim:
        row["status"] = CURRENT
        return row
    if not apply:
        row["status"] = "would_rebuild"
        return row
    store = publisher.open_discovery_store(scope)
    lock = acquire_distributed_lock_sync(MIGRATION_ID, store.writer_lock_key, ttl_seconds=600)
    if lock is None:
        row["status"] = "writer_lock_held"
        return row
    try:
        store._initialize_hybrid_retriever()
        store._hybrid_retriever.clear_all()  # drop the index, delete its documents, create it at the new dimension
        if scope:
            materialize_tenant_catalog(scope, embedding_dim=dim)
        rebuilt = publisher.rebuild_catalog(scope, store=store)
        if scope is None:
            refresh_tenant_catalogs(embedding_dim=dim)  # every tenant gets the re-embedded platform blob
    finally:
        lock.release_sync()
    row["status"] = "rebuilt"
    row["sources"] = len(rebuilt)
    row["entries"] = len(store._id_to_entry or {})
    return row


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """The platform catalog, then each tenant's (``ctx.tenants`` or all), at the catalog model's dimension."""
    wanted = set(ctx.tenants) if ctx.tenants else None
    dim = model_dimension()
    reports: List[Report] = []
    for scope in discovery_catalogs(ctx.redis, wanted):
        if scope is None and wanted is not None:
            continue  # a tenant-limited run leaves the platform catalog alone
        reports.append(rebuild_at_dimension(ctx.redis, scope, dim=dim, apply=apply))
    return reports


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Rebuild every discovery catalog whose index is not at the catalog model's dimension",
    run=run,
    catch_up=BACKGROUND,
)
