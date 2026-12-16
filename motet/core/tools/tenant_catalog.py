"""
Motet - Tenant Discovery Catalog Materialization

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    Gets a tenant's function-discovery catalog ready for its seats. A
    tenant's catalog is two parts: its own tools (bundles, MCP servers)
    in its search index (``{tenant}:fd:*``, index ``{base}_{tenant}``)
    with its manifest (``{tenant}:function_discovery:manifest``), and its
    copy of the platform catalog blob (``catalog_blob``), which its seats
    search in memory. ``materialize_tenant_catalog``:

    1. creates the tenant's search index when absent;
    2. writes the tenant manifest when absent, and drops any platform
       document a tenant catalog still holds (entry and ``{tenant}:fd:``
       key), so the index holds only the tenant's own tools;
    3. writes the current platform blob into the tenant's keys.

    Runs at tenant provision (``core.provision_tenant``), as the platform's
    fallback when a tenant's catalog is missing at boot, and for every
    provisioned tenant whenever the platform catalog changes
    (``refresh_tenant_catalogs``).

Dependencies:
    - motet.core.distributed.redis_manager: sync Redis client, the tenant writer lock
    - motet.core.tools.catalog_blob: the platform blob and its tenant copy
    - motet.core.tools.function_discovery_vector_store: the manifest codec and entry schema version
    - motet.core.tools.fd_vector_retriever: the tenant index's schema
    - structlog: structured logging

Usage:
    from motet.core.tools.tenant_catalog import materialize_tenant_catalog, refresh_tenant_catalogs

    stats = materialize_tenant_catalog("acme")
    # {'manifest_written': True, 'index_version': 3, 'platform_docs_dropped': 0, 'blob_version': '9f…'}
    refresh_tenant_catalogs()   # the platform catalog changed: every tenant's blob copy

Notes:
    - Idempotent: a tenant manifest that is present and holds no platform
      document is left as it is, and a blob copy already at the current
      version is not rewritten.
    - Never on a worker's request path.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

import structlog

from ..distributed.redis_manager import get_sync_redis_client
from ..distributed.tenant_keys import scoped_lock_key
from ..constants import DEFAULT_FUNCTION_DISCOVERY_INDEX

logger = structlog.get_logger(__name__)

REDIS_CLIENT_ID = "tenant_catalog_publisher"


def base_index_name() -> str:
    """Base FT index name shared by platform and tenant indexes."""
    return os.getenv("MOTET_FUNCTION_DISCOVERY_VALKEY_INDEX", DEFAULT_FUNCTION_DISCOVERY_INDEX)


def tenant_index_name(tenant_id: str) -> str:
    """FT index name for one tenant's discovery catalog."""
    return f"{base_index_name()}_{tenant_id}"


def tenant_fd_prefix(tenant_id: str) -> str:
    """HASH key prefix for one tenant's discovery docs."""
    return f"{tenant_id}:fd:"


def tenant_manifest_key(tenant_id: str) -> str:
    """Authoritative manifest key for one tenant's discovery catalog."""
    return f"{tenant_id}:function_discovery:manifest"


def _write_tenant_manifest(redis_client: Any, tenant_id: str, embedding_model: str) -> Dict[str, Any]:
    """Write the tenant manifest when absent, holding only the tenant's own documents.

    A platform document still in the tenant catalog (entry ``origin:
    platform``) is dropped with its ``{tenant}:fd:`` key; tenant documents
    stay. A present manifest with nothing to drop is not rewritten.
    """
    from .function_discovery_vector_store import FunctionDiscoveryVectorStore as Store

    dest_key = tenant_manifest_key(tenant_id)
    existing = Store._decode_manifest(redis_client.get(dest_key))
    entries: Dict[str, Dict[str, Any]] = {}
    dropped = []
    for doc_id, entry in dict((existing or {}).get("id_to_entry") or {}).items():
        if str((entry or {}).get("origin") or "tenant") == "platform":
            dropped.append(doc_id)
        else:
            entries[doc_id] = entry
    if dropped:
        redis_client.delete(*[f"{tenant_fd_prefix(tenant_id)}{doc_id}" for doc_id in dropped])
    written = existing is None or bool(dropped)
    if written:
        redis_client.set(dest_key, Store._encode_manifest({
            "embedding_model": str((existing or {}).get("embedding_model") or embedding_model),
            "entry_schema_version": Store._ENTRY_SCHEMA_VERSION,
            "index_name": tenant_index_name(tenant_id),
            "index_version": len(entries),
            "id_to_entry": entries,
        }))
    return {"manifest_written": written, "index_version": len(entries), "platform_docs_dropped": len(dropped)}


def _ensure_tenant_ft_index(redis_client: Any, tenant_id: str, embedding_dim: int) -> None:
    """Create the tenant FT index (PREFIX {tenant}:fd:) when absent."""
    from .fd_vector_retriever import _ValkeyVectorRetriever

    # _ValkeyVectorRetriever.__init__ runs FT.INFO / FT.CREATE and nothing
    # else; without an embedding function it can neither index nor query,
    # which the publisher never asks of it.
    _ValkeyVectorRetriever(
        redis_client=redis_client,
        index_name=tenant_index_name(tenant_id),
        key_prefix=tenant_fd_prefix(tenant_id),
        dim=int(embedding_dim),
    )


def materialize_tenant_catalog(
    tenant_id: str,
    *,
    redis_client: Optional[Any] = None,
    embedding_dim: Optional[int] = None,
    prepared: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Get one tenant's catalog ready: its index, its manifest, its platform blob copy.

    ``prepared`` is a ``catalog_blob.PreparedBlob`` a caller already built
    (one build for every tenant); without it the blob is built here. The
    blob copy goes through ``platform_copies`` (the copy and its version in
    one transaction). Returns
    ``{"manifest_written", "index_version", "platform_docs_dropped", "blob_version"}``.
    """
    from motet.core.tenancy.tenant_domains import normalize_domain_tenant_id
    from .catalog_blob import copy_blob_to_tenants, prepare_platform_blob

    tid = normalize_domain_tenant_id(tenant_id)
    if embedding_dim is None:
        from motet.core.tenancy.search_indexes import model_dimension

        embedding_dim = model_dimension()
    dim = int(embedding_dim)

    r = redis_client if redis_client is not None else get_sync_redis_client(REDIS_CLIENT_ID)

    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync

    if prepared is None:
        prepared = prepare_platform_blob()
    lock = acquire_distributed_lock_sync(
        REDIS_CLIENT_ID,
        scoped_lock_key(tid, "function_discovery:index_writer"),
        ttl_seconds=90,
    )
    try:
        _ensure_tenant_ft_index(r, tid, dim)
        model = prepared.blob.embedding_model if prepared is not None else ""
        stats: Dict[str, Any] = _write_tenant_manifest(r, tid, model)
        if prepared is not None:
            copy_blob_to_tenants([tid])
        stats["blob_version"] = prepared.version if prepared is not None else ""
    finally:
        if lock is not None:
            try:
                lock.release_sync()
            except Exception as exc:
                logger.warning("tenant_catalog_lock_release_failed", tenant_id=tid, error=str(exc))

    logger.info("tenant_discovery_catalog_materialized", tenant_id=tid, **stats)

    # Record the tenant catalog's version on the tenant domain (best-effort).
    try:
        from motet.core.tenancy.tenant_domains import TenantDomainRegistry

        registry = TenantDomainRegistry()
        if registry.get_domain(tid) is not None:
            registry.set_catalog_version(tid, int(stats.get("index_version") or 0))
    except Exception as e:
        logger.debug("tenant_domain_catalog_version_update_skipped", tenant_id=tid, error=str(e))

    return stats


def refresh_tenant_catalogs(
    *,
    redis_client: Optional[Any] = None,
    embedding_dim: Optional[int] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    The platform catalog changed: build its blob once and get every tenant's catalog ready with it.

    A tenant whose copy is already at the blob's version was made ready with
    it and is skipped (``{"blob_version": ..., "unchanged": True}``). A
    tenant whose catalog fails is logged and reported; the others still get
    theirs.
    """
    from motet.core.tenancy.tenant_projection import for_each_tenant
    from .catalog_blob import prepare_platform_blob, tenant_copy_version

    prepared = prepare_platform_blob()
    r = redis_client if redis_client is not None else get_sync_redis_client(REDIS_CLIENT_ID)
    results: Dict[str, Dict[str, Any]] = {}
    for tenant_id in for_each_tenant(r):
        try:
            if prepared is not None and tenant_copy_version(tenant_id) == prepared.version:
                results[tenant_id] = {"blob_version": prepared.version, "unchanged": True}
                continue
            results[tenant_id] = materialize_tenant_catalog(
                tenant_id,
                redis_client=redis_client,
                embedding_dim=embedding_dim,
                prepared=prepared,
            )
        except Exception as e:
            logger.error(
                "tenant_catalog_refresh_failed",
                tenant_id=tenant_id,
                error=str(e),
                exc_info=True,
            )
            results[tenant_id] = {"error": str(e)}
    return results
