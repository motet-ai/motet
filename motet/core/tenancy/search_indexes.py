"""
Motet - Tenant search indexes: the platform creates what seats only use

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Seats never create, drop or probe Valkey Search indexes. The platform
    makes sure every provisioned tenant has them:

    - the artifact chunk index (``artifact_chunks:{tenant}``);
    - the memory vector index (``imf_memory_vectors_idx:{tenant}``);
    - the discovery catalog (``{tenant}:fd:`` and its index, its manifest
      and its copy of the platform blob), written for a tenant that lacks
      the manifest or the blob copy (a tenant seeded without
      ``provision_tenant``, as local compose seeds ``acme``).

    ``create_tenant_indexes`` creates the first two. ``provision_tenant``
    runs it for a new tenant; ``ensure_tenant_search_indexes`` runs it for
    the rest, at boot of the platform (lifecycle) worker, in
    a background thread. It ends with one empty
    search per index (``drain_search_multi_queues``), so no index keeps
    changes queued from MULTI/EXEC writes.

Dependencies:
    - motet.core.rag: ensure_tenant_artifact_indexes
    - motet.core.tools.tenant_catalog / catalog_blob: materialize_tenant_catalog, the manifest and blob keys
    - motet.core.tenancy.tenant_domains: provisioned tenants
    - motet.core.data_migrations.search_index_schema: drift logging
    - motet.core.distributed.valkey_search: ``drain_multi_queues``

Usage:
    from motet.core.tenancy.search_indexes import ensure_tenant_search_indexes_in_background
    ensure_tenant_search_indexes_in_background()

Notes:
    - Materializing builds the platform blob, so it runs only for a tenant
      missing its manifest or blob copy; a platform catalog change refreshes
      every tenant separately.
    - Failures are logged per tenant and never stop the worker's boot.
    - The drain waits for a running save or AOF rewrite to finish (a search
      during a fork can wedge Valkey while a MULTI queue is non-empty) and
      logs ``search_multi_queue_drain_incomplete`` for an index it skipped.
    - An existing index is never changed. One whose schema differs from the
      code's is logged as ``search_index_schema_drift`` (error); the
      stored-data migration run on the next deploy rebuilds it
      (``motet.core.data_migrations.search_index_schema``).
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Sequence

import structlog

logger = structlog.get_logger(__name__)


def model_dimension() -> int:
    """The dimension of the stack's embedding model (``Config.embedding_model``), from the known-model table."""
    from motet.core.config import get_config
    from motet.core.embedding.backends import KNOWN_MODEL_DIMENSIONS

    model = get_config().embedding_model
    dim = KNOWN_MODEL_DIMENSIONS.get(model)
    if not dim:
        raise ValueError(f"the embedding model {model!r} has no known dimension; add it to KNOWN_MODEL_DIMENSIONS")
    return dim


def create_tenant_indexes(tenant_ids: Sequence[str], *, embedding_dim: Optional[int] = None) -> Dict[str, Dict[str, str]]:
    """Create each tenant's missing artifact and memory indexes; tenant -> index -> ``ready`` or ``failed: <error>``.

    The one list of the indexes a tenant's seats read: tenant provision and
    the platform's boot both run it, so a new tenant has what an old one has.
    A failure is logged and reported, never raised.
    """
    from motet.core.memory.valkey_vector_store import ValkeyVectorStore
    from motet.core.rag import ensure_tenant_artifact_indexes

    dim = int(embedding_dim or model_dimension())
    report: Dict[str, Dict[str, str]] = {
        tenant_id: {"artifact_index": outcome}
        for tenant_id, outcome in ensure_tenant_artifact_indexes(tenant_ids, embedding_dim=dim).items()
    }
    memory_store: Optional[ValkeyVectorStore] = None
    for tenant_id in tenant_ids:
        outcome = "ready"
        try:
            if memory_store is None:
                memory_store = ValkeyVectorStore(embedding_fn=lambda _text: [0.0] * dim, embedding_dim=dim)
            memory_store._ensure_tenant_index(tenant_id)
        except Exception as e:
            logger.error("tenant_memory_index_ensure_failed", tenant_id=tenant_id, error=str(e), exc_info=True)
            outcome = f"failed: {type(e).__name__}"
        report.setdefault(tenant_id, {})["memory_index"] = outcome
    return report


def ensure_tenant_search_indexes(
    *,
    embedding_dim: Optional[int] = None,
    redis_client: Any = None,
    tenant_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Create each tenant's (``for_each_tenant``, or ``tenant_ids``') missing search indexes at the text model's dimension;
    tenant -> what was done."""
    embedding_dim = int(embedding_dim or model_dimension())
    from motet.core.tenancy.tenant_projection import for_each_tenant
    from motet.core.tools.catalog_blob import tenant_blob_version_key
    from motet.core.tools.tenant_catalog import materialize_tenant_catalog, tenant_manifest_key

    if redis_client is None:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        redis_client = get_sync_redis_client("tenant_search_indexes")

    if tenant_ids is not None:
        tenants = [t for t in tenant_ids if t]
    else:
        tenants = list(for_each_tenant(redis_client))
    report: Dict[str, Dict[str, Any]] = {t: {} for t in tenants}
    for tenant_id, indexes in create_tenant_indexes(tenants, embedding_dim=embedding_dim).items():
        report[tenant_id].update(indexes)
    for tenant_id in tenants:
        try:
            if redis_client.exists(tenant_manifest_key(tenant_id), tenant_blob_version_key(tenant_id)) == 2:
                report[tenant_id]["catalog"] = "present"
                continue
            stats = materialize_tenant_catalog(tenant_id, redis_client=redis_client, embedding_dim=embedding_dim)
            report[tenant_id]["catalog"] = "materialized" if stats.get("blob_version") else "no platform catalog yet"
        except Exception as e:
            logger.error("tenant_catalog_materialize_failed", tenant_id=tenant_id, error=str(e), exc_info=True)
            report[tenant_id]["catalog"] = f"failed: {type(e).__name__}"
    # An existing index is never changed here; one whose schema drifted is
    # logged, and the next stored-data migration run rebuilds it.
    from motet.core.data_migrations.search_index_schema import log_drift

    log_drift(redis_client, tenants)
    # No index may keep changes queued from MULTI/EXEC: an AOF load would turn them into a save abort.
    drained = drain_search_multi_queues(redis_client)
    logger.info("tenant_search_indexes_ensured", tenants=report, multi_queues=drained)
    return report


def drain_search_multi_queues(redis_client: Any) -> Dict[str, str]:
    """``drain_multi_queues`` over every index, logged; index -> outcome (empty when it could not run)."""
    from motet.core.distributed.valkey_search import drain_multi_queues

    try:
        outcomes = drain_multi_queues(redis_client)
    except Exception as e:
        logger.error("search_multi_queue_drain_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
        return {}
    skipped = {name: outcome for name, outcome in outcomes.items() if outcome != "drained"}
    if skipped:
        logger.warning("search_multi_queue_drain_incomplete", indexes=skipped)
    return outcomes


def ensure_tenant_search_indexes_in_background(*, before: Optional[Callable[[], None]] = None, **kwargs: Any) -> None:
    """``ensure_tenant_search_indexes`` on a daemon thread, after ``before`` (a tenant to create first), so a worker's boot does not wait on it."""
    from motet.core.workers.concurrency_primitives import WorkerThread

    def _run() -> None:
        try:
            if before is not None:
                before()
            ensure_tenant_search_indexes(**kwargs)
        except Exception as e:
            logger.error("tenant_search_indexes_ensure_failed", error=str(e), exc_info=True)

    try:
        WorkerThread(target=_run, daemon=True).start()
    except Exception as e:
        # Never fail a worker's boot over index maintenance.
        logger.error("tenant_search_indexes_thread_start_failed", error=str(e), exc_info=True)


__all__ = ["create_tenant_indexes", "ensure_tenant_search_indexes", "ensure_tenant_search_indexes_in_background"]
