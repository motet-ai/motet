"""
Motet - Function-Discovery Catalog Publisher

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Source-owned publication for tenant and platform function-discovery
    catalogs. Deployers (a bundle's install, the platform's own sources) and
    user-workflow mutations persist a source intent (snapshot or tombstone plus a monotonic revision). This
    module applies that intent under the catalog writer lock: hash-skip
    unchanged documents, embed only new or embedding-input changes, and
    delete only documents owned by that source.

    Workers do not call this on boot. They adopt the published catalog. A
    worker that loads a bundle version the catalog lacks publishes that
    bundle's source through ``motet.core.bundles.bundle_discovery``.

Dependencies:
    - FunctionDiscoveryVectorStore: document write / adopt surface
    - create_embedding_service: vectors for new or changed embedding text
      (sibling HTTP when MOTET_EMBEDDING_ENDPOINT is set)
    - UnifiedRedisManager: source-intent keys
    - motet.core.records.change_log: a tenant's source intents are change-logged (family ``catalog_source``)

Usage:
    from motet.core.tools.catalog_publisher import persist_and_publish_source

    persist_and_publish_source(
        tenant_id="acme",
        source_id="bundle:weather",
        descriptors=[...],
    )
    rebuild_catalog("acme", store=store)          # under the catalog writer lock
    rebuild_catalog_if_missing("acme")            # after a lost Valkey: takes the lock itself

Notes:
    - Failed listing / capture must not call this with an empty snapshot.
    - Explicit unregister / undeploy / delete pass tombstone=True.
    - Tenancy is resolved from the tenant domain record, not MCP_DISCOVERY_TENANT_ID.
    - An MCP tool's row label (``presentation.activity``) is the service
      config's, else the server's own title when it passes the label rule.
    - Embeddings use the process EmbeddingService topology (sibling HTTP when
      MOTET_EMBEDDING_ENDPOINT is set).
    - A catalog is the platform's entries (a tenant's copy) plus its stored
      sources. A publish into a catalog with no current manifest (none yet,
      or one of an older entry shape) rebuilds it from those
      (``rebuild_catalog``) instead of publishing one source over an empty
      catalog. ``sources_missing_from_catalog`` says which stored sources a
      catalog's manifest lacks documents of.
    - A tenant's source intents are its catalog's record: each write is
      change-logged with it (family ``catalog_source``), so a tenant whose
      Valkey is lost gets them back from the rebuild, and
      ``rebuild_catalog_if_missing`` re-embeds the documents from them. The
      platform's intents are not: the platform republishes ``builtin:core``
      at boot and its bundle sources at deploy.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import structlog

from motet.core.distributed.redis_manager import (
    acquire_distributed_lock_sync,
    retrieve_structured_data_sync,
    store_structured_data_sync,
)
from motet.core.types import MemoryItem
from motet.core.constants import DEFAULT_FUNCTION_DISCOVERY_PERSIST_DIR
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

CATALOG_SOURCE_SERVICE = "function_discovery_source"
SOURCE_KEY_PREFIX = "function_discovery:source"
# The change-log family of a tenant's source intents.
CATALOG_SOURCE_FAMILY = "catalog_source"


def source_intent_key(tenant_id: Optional[str], source_id: str) -> str:
    """Redis logical key (service-scoped) for one source intent."""
    sid = (source_id or "").strip()
    tid = normalize_tenant_id(tenant_id)
    if tid:
        return f"{tid}:{SOURCE_KEY_PREFIX}:{sid}"
    return f"motet:{SOURCE_KEY_PREFIX}:{sid}"


def descriptor_hash(descriptor: Dict[str, Any]) -> str:
    """Stable hash of discovery / invocation fields (not the embedding blob)."""
    payload = {
        "kind": descriptor.get("kind"),
        "name": descriptor.get("name"),
        "description": descriptor.get("description") or "",
        "keywords": list(descriptor.get("keywords") or []),
        "category": descriptor.get("category") or "",
        "schema": descriptor.get("schema") or {},
        "scope_keys": list(descriptor.get("scope_keys") or ["*:*:*:*"]),
        "presentation": descriptor.get("presentation") or {},
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def embedding_input_hash(text: str, *, model: str, dim: int) -> str:
    """Hash of the exact embedding input plus model configuration."""
    payload = {"text": text, "model": model, "dim": int(dim)}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def persist_source_intent(
    *,
    tenant_id: Optional[str],
    source_id: str,
    descriptors: List[Dict[str, Any]],
    tombstone: bool = False,
    revision: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Persist a source snapshot or tombstone. Bumps revision unless ``revision``
    is supplied (repair of a known generation).
    """
    key = source_intent_key(tenant_id, source_id)
    existing = retrieve_structured_data_sync(CATALOG_SOURCE_SERVICE, key, format_type="json_string") or {}
    if not isinstance(existing, dict):
        existing = {}
    if revision is None:
        revision = int(existing.get("desired_revision") or 0) + 1
    payload = {
        "tenant_id": normalize_tenant_id(tenant_id) or None,
        "source_id": source_id,
        "desired_revision": int(revision),
        "applied_revision": int(existing.get("applied_revision") or 0),
        "tombstone": bool(tombstone),
        "descriptors": [] if tombstone else list(descriptors),
        "updated_at": time.time(),
        "status": "pending",
    }
    _store_intent(tenant_id, key, payload)
    return payload


def _store_intent(tenant_id: Optional[str], key: str, payload: Dict[str, Any]) -> None:
    """Write one source intent; a tenant's goes into its change log in the same transaction."""
    tid = normalize_tenant_id(tenant_id)
    if not tid:
        store_structured_data_sync(CATALOG_SOURCE_SERVICE, key, payload, format_type="json_string")
        return
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_keys import strip_tenant_prefix
    from motet.core.records import change_log

    text = json.dumps(payload)
    pipe = get_sync_redis_client(CATALOG_SOURCE_SERVICE).pipeline(transaction=True)
    pipe.set(key, text)
    change_log.put_string(pipe, tid, strip_tenant_prefix(tid, key), text, family=CATALOG_SOURCE_FAMILY)
    pipe.execute()


def load_source_intent(tenant_id: Optional[str], source_id: str) -> Dict[str, Any]:
    """Return the persisted source intent, or an empty dict."""
    key = source_intent_key(tenant_id, source_id)
    payload = retrieve_structured_data_sync(CATALOG_SOURCE_SERVICE, key, format_type="json_string") or {}
    return payload if isinstance(payload, dict) else {}


def mark_source_applied(
    *,
    tenant_id: Optional[str],
    source_id: str,
    revision: int,
    stats: Optional[Dict[str, Any]] = None,
) -> None:
    """Record that ``revision`` was committed to the catalog."""
    key = source_intent_key(tenant_id, source_id)
    payload = load_source_intent(tenant_id, source_id)
    if int(payload.get("desired_revision") or 0) != int(revision):
        return
    payload["applied_revision"] = int(revision)
    payload["status"] = "applied"
    payload["applied_at"] = time.time()
    if stats:
        payload["last_stats"] = stats
    _store_intent(tenant_id, key, payload)


def _tool_like(descriptor: Dict[str, Any]) -> Any:
    return SimpleNamespace(
        description=str(descriptor.get("description") or ""),
        category=str(descriptor.get("category") or "general"),
        keywords=list(descriptor.get("keywords") or []),
        tool_schema=descriptor.get("schema"),
        name=str(descriptor.get("name") or ""),
        presentation=descriptor.get("presentation") or {},
    )


def descriptors_to_items(
    store: Any,
    descriptors: List[Dict[str, Any]],
    *,
    source_id: str,
    source_revision: int,
) -> Tuple[Dict[str, MemoryItem], Dict[str, Dict[str, Any]]]:
    """Build MemoryItems + manifest entries from publisher descriptors."""
    items: Dict[str, MemoryItem] = {}
    entries: Dict[str, Dict[str, Any]] = {}
    model = str(getattr(store, "embedding_model", "") or "")
    dim = int(store._embedding_dim)

    for raw in descriptors:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or "tool").strip().lower()
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        dhash = descriptor_hash(raw)
        scope_keys = list(raw.get("scope_keys") or ["*:*:*:*"])

        item: Optional[MemoryItem] = None
        entry: Optional[Dict[str, Any]] = None
        if kind == "tool":
            item = store._build_tool_item(
                name,
                _tool_like(raw),
                record_entry=False,
                scope_keys=scope_keys,
            )
            if item is not None:
                entry = store._tool_entry_from_item(item)
        elif kind == "workflow":
            workflow = SimpleNamespace(
                workflow_id=name,
                name=raw.get("title") or name,
                description=raw.get("description") or "",
                use_for=raw.get("use_for") or "tool",
                metadata=raw.get("metadata") or {},
                keywords=list(raw.get("keywords") or []),
            )
            if not hasattr(workflow, "is_used_for_tool"):
                workflow.is_used_for_tool = lambda: True  # type: ignore[method-assign]
            doc_id, item, entry = store._build_workflow_item(
                workflow,
                scope_keys=scope_keys,
                tenant_id=raw.get("tenant_id") or getattr(store, "tenant_id", None),
            )
            item.id = doc_id
        elif kind == "command":
            raw_schema = raw.get("schema")
            doc_id, item, entry = store._build_command_item(
                name,
                scope_keys=scope_keys,
                description=raw.get("description"),
                schema=raw_schema if isinstance(raw_schema, dict) else None,
            )
        elif kind == "skill":
            doc_id, item, entry = store._build_skill_item(
                name,
                skill_name=str(raw["title"]),
                description=str(raw.get("description") or ""),
                scope_keys=scope_keys,
            )
        else:
            continue

        if item is None or entry is None:
            logger.warning(
                "function_discovery_descriptor_skipped",
                kind=kind,
                name=name,
                source_id=source_id,
            )
            continue
        ehash = embedding_input_hash(item.content, model=model, dim=dim)
        entry = dict(entry)
        entry["source_id"] = source_id
        entry["source_revision"] = int(source_revision)
        entry["descriptor_hash"] = dhash
        entry["embedding_hash"] = ehash
        entry["origin"] = store._owned_origin()
        items[item.id] = item
        entries[item.id] = entry
    return items, entries


def open_discovery_store(
    tenant_id: Optional[str],
    *,
    embedding_fn: Optional[Any] = None,
    query_embedding_fn: Optional[Any] = None,
    embedding_dim: Optional[int] = None,
    embedding_model: Optional[str] = None,
) -> Any:
    """Open a store pointed at the tenant or platform catalog.

    ``embedding_fn`` / ``query_embedding_fn`` / ``embedding_dim`` /
    ``embedding_model`` reuse an embedding service the caller already holds
    (a worker's store's); without them one is created on the catalog model
    (``Config.embedding_model``).
    """
    from motet.core.config import get_config
    from motet.core.tools.function_discovery_vector_store import FunctionDiscoveryVectorStore

    catalog_model = embedding_model or get_config().embedding_model
    if embedding_fn is None:
        from motet.core.embedding.service import create_embedding_service

        embedding = create_embedding_service(default_model=catalog_model)
        embedding_fn = embedding.embed
        query_embedding_fn = embedding.embed_query
        embedding_dim = embedding.get_embedding_dimension()
    persist_dir = os.getenv("MOTET_FUNCTION_DISCOVERY_PERSIST_DIR") or DEFAULT_FUNCTION_DISCOVERY_PERSIST_DIR
    store = FunctionDiscoveryVectorStore(
        persist_dir=persist_dir,
        embedding_model=catalog_model,
        embedding_fn=embedding_fn,
        query_embedding_fn=query_embedding_fn,
        embedding_dim=embedding_dim,
        enable_embedding_cache=True,
        enable_result_cache=True,
        tenant_id=tenant_id,
    )
    if not store._load_existing_index():
        store._initialize_hybrid_retriever()
        store._initialized = True
        store._id_to_entry = dict(store._id_to_entry or {})
    return store


def apply_source_intent(
    *,
    tenant_id: Optional[str],
    source_id: str,
    store: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Apply the persisted intent for one source under the catalog writer lock.

    Rejects stale desired revisions. Identical desired==applied is a no-op
    unless status is still pending (repair).
    """
    intent = load_source_intent(tenant_id, source_id)
    if not intent:
        return {"status": "missing", "source_id": source_id}

    desired = int(intent.get("desired_revision") or 0)
    applied = int(intent.get("applied_revision") or 0)
    if desired < applied:
        logger.info(
            "function_discovery_source_stale_revision",
            tenant_id=tenant_id,
            source_id=source_id,
            desired_revision=desired,
            applied_revision=applied,
        )
        return {"status": "stale", "desired_revision": desired, "applied_revision": applied}
    if desired == applied and str(intent.get("status") or "") == "applied":
        return {"status": "unchanged", "desired_revision": desired}

    opened = store
    if opened is None:
        opened = open_discovery_store(tenant_id)

    lock = acquire_distributed_lock_sync(
        "function_discovery_publisher",
        opened.writer_lock_key,
        ttl_seconds=120,
    )
    if lock is None:
        logger.warning(
            "function_discovery_publisher_lock_unavailable",
            tenant_id=tenant_id,
            source_id=source_id,
            desired_revision=desired,
        )
        return {"status": "lock_unavailable", "desired_revision": desired}

    try:
        latest = load_source_intent(tenant_id, source_id)
        latest_desired = int(latest.get("desired_revision") or 0)
        if latest_desired != desired:
            return {
                "status": "superseded",
                "desired_revision": desired,
                "current_desired": latest_desired,
            }
        if not opened._load_existing_index():
            # No current manifest (none yet, or an older entry shape): this
            # source alone would replace the catalog. Rebuild it from what it
            # is made of, this source included.
            rebuilt = rebuild_catalog(tenant_id, store=opened)
            result: Dict[str, Any] = {"status": "rebuilt", "desired_revision": desired, "sources": len(rebuilt)}
        else:
            result = _publish_latest(opened, tenant_id, source_id, desired, latest)
    finally:
        try:
            lock.release_sync()
        except Exception as e:
            logger.warning("function_discovery_publisher_lock_release_failed", tenant_id=tenant_id,
                           source_id=source_id, error=str(e))
    # Outside the writer lock: every tenant's catalog follows a platform change, and a tenant that
    # fails there does not turn the applied source into a failed publish.
    result.update(_refresh_tenants_after(tenant_id, opened))
    return result


def _publish_latest(opened: Any, tenant_id: Optional[str], source_id: str, desired: int,
                    latest: Dict[str, Any]) -> Dict[str, Any]:
    """Write one source's latest descriptors into the open catalog and mark the intent applied."""
    descriptors = [] if latest.get("tombstone") else list(latest.get("descriptors") or [])
    items, entries = descriptors_to_items(
        opened,
        descriptors,
        source_id=source_id,
        source_revision=desired,
    )
    stats = opened.publish_source_snapshot(
        source_id=source_id,
        revision=desired,
        items=items,
        entries=entries,
    )
    mark_source_applied(
        tenant_id=tenant_id,
        source_id=source_id,
        revision=desired,
        stats=stats,
    )
    return {"status": "applied", "desired_revision": desired, **stats}


def _refresh_tenants_after(tenant_id: Optional[str], store: Any) -> Dict[str, Any]:
    """A change to the platform catalog reaches every tenant as a new blob; a tenant catalog's change needs nothing more.

    A failed refresh is logged and reported (``tenants_refresh_error``); the
    platform's catalog projection pass repairs the tenants' copies.
    """
    if tenant_id:
        return {}
    from motet.core.tools.tenant_catalog import refresh_tenant_catalogs

    try:
        return {"tenants_refreshed": len(refresh_tenant_catalogs(embedding_dim=store._embedding_dim))}
    except Exception as e:
        logger.error("function_discovery_tenant_refresh_failed", error=str(e), error_type=type(e).__name__,
                     exc_info=True)
        return {"tenants_refresh_error": str(e)}


def stored_source_ids(tenant_id: Optional[str], *, redis_client: Optional[Any] = None) -> List[str]:
    """The sources with a stored intent in the tenant's (or the platform's) catalog, sorted."""
    from motet.core.distributed.redis_manager import get_sync_redis_client

    client = redis_client if redis_client is not None else get_sync_redis_client(CATALOG_SOURCE_SERVICE)
    prefix = source_intent_key(tenant_id, "")
    found = {(k.decode() if isinstance(k, bytes) else str(k))[len(prefix):]
             for k in client.scan_iter(match=f"{prefix}*", count=500)}
    return sorted(sid for sid in found if sid)


def live_source_intents(tenant_id: Optional[str], *, redis_client: Optional[Any] = None) -> Dict[str, Dict[str, Any]]:
    """The catalog's stored source intents that are not tombstones, by source id."""
    intents = {sid: load_source_intent(tenant_id, sid) for sid in stored_source_ids(tenant_id, redis_client=redis_client)}
    return {sid: intent for sid, intent in intents.items() if intent and not intent.get("tombstone")}


def rebuild_catalog(tenant_id: Optional[str], *, store: Any) -> Dict[str, Dict[str, Any]]:
    """Rebuild a catalog from what it is made of: every stored source.

    ``store`` is opened on the catalog; the caller holds its writer lock.
    The manifest starts empty (a tenant catalog holds only the tenant's own
    sources; the platform's reach its seats as the platform blob) and each
    live source intent is published into it at its stored revision and
    marked applied. Returns each source's stats.
    """
    store._initialize_hybrid_retriever()
    store._initialized = True
    store._id_to_entry = {}
    results: Dict[str, Dict[str, Any]] = {}
    for sid, intent in live_source_intents(tenant_id).items():
        revision = int(intent.get("desired_revision") or 0)
        items, entries = descriptors_to_items(store, list(intent.get("descriptors") or []), source_id=sid,
                                              source_revision=revision)
        results[sid] = store.publish_source_snapshot(source_id=sid, revision=revision, items=items, entries=entries)
        mark_source_applied(tenant_id=tenant_id, source_id=sid, revision=revision, stats=results[sid])
    store._save_manifest(authoritative=True)  # the rebuilt set replaces whatever was published
    logger.warning("function_discovery_catalog_rebuilt_from_sources", tenant_id=tenant_id, sources=len(results),
                   entries=len(store._id_to_entry))
    return results


def rebuild_catalog_if_missing(tenant_id: Optional[str], *, lock_owner: str = "catalog_rebuild") -> Dict[str, Any]:
    """Rebuild ``tenant_id``'s catalog from its stored sources when its manifest lacks a source's documents.

    Takes the catalog's writer lock. ``status`` is ``whole`` (nothing missing), ``rebuilt`` (with the
    sources and their documents missing before), or ``writer_lock_held``.
    """
    store = open_discovery_store(tenant_id)
    missing = sources_missing_from_catalog(tenant_id, store=store)
    if not missing:
        return {"status": "whole"}
    lock = acquire_distributed_lock_sync(lock_owner, store.writer_lock_key, ttl_seconds=300)
    if lock is None:
        return {"status": "writer_lock_held", "sources_missing": missing}
    try:
        rebuilt = rebuild_catalog(tenant_id, store=store)
    finally:
        lock.release_sync()
    return {"status": "rebuilt", "sources_missing": missing, "sources": len(rebuilt)}


def sources_missing_from_catalog(tenant_id: Optional[str], *, store: Any) -> Dict[str, int]:
    """Per live source, how many of its documents the catalog's manifest lacks (sources with none missing left out)."""
    missing: Dict[str, int] = {}
    present = set(store._id_to_entry or {})
    for sid, intent in live_source_intents(tenant_id).items():
        items, _entries = descriptors_to_items(store, list(intent.get("descriptors") or []), source_id=sid,
                                               source_revision=int(intent.get("desired_revision") or 0))
        absent = [doc_id for doc_id in items if doc_id not in present]
        if absent:
            missing[sid] = len(absent)
    return missing


def persist_and_publish_source(
    *,
    tenant_id: Optional[str],
    source_id: str,
    descriptors: List[Dict[str, Any]],
    tombstone: bool = False,
) -> Dict[str, Any]:
    """Persist intent then attempt to apply it. Embed failures leave pending."""
    persist_source_intent(
        tenant_id=tenant_id,
        source_id=source_id,
        descriptors=descriptors,
        tombstone=tombstone,
    )
    try:
        return apply_source_intent(tenant_id=tenant_id, source_id=source_id)
    except Exception as exc:
        logger.error(
            "function_discovery_source_publish_failed",
            tenant_id=tenant_id,
            source_id=source_id,
            error=str(exc),
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return {"status": "pending", "error": str(exc), "source_id": source_id}


def mcp_descriptors_from_listed_tools(
    service_id: str,
    tools: List[Any],
    *,
    presentation_config: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Normalize manager ``tools/list`` results into publisher descriptors.

    A tool's row label (``presentation.activity``) is the service config's
    when it sets one, else the server's own title when that passes the label
    rule, else none (the row shows the tool's name).
    """
    from motet.core.mcp.transports.base import mcp_tool_title
    from motet.core.workers.mcp_watcher import _infer_mcp_tool_capabilities, mcp_tool_presentation

    out: List[Dict[str, Any]] = []
    for tool in tools or []:
        if isinstance(tool, dict):
            raw_name = tool.get("name")
            description = tool.get("description") or ""
            schema = tool
            title = mcp_tool_title(tool)
        else:
            raw_name = getattr(tool, "name", None)
            description = getattr(tool, "description", None) or ""
            title = getattr(tool, "title", None)
            schema = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None) or {}
            if hasattr(tool, "model_dump"):
                try:
                    # MCP's own spelling (inputSchema): what the exporter and
                    # the worker's registration read.
                    dumped = tool.model_dump(by_alias=True, exclude_none=True)
                    if isinstance(dumped, dict):
                        schema = dumped
                except Exception:
                    pass
        name = str(raw_name or "").strip()
        if not name:
            continue
        canonical = f"mcp.{service_id}.{name}"
        keywords, _data_types = _infer_mcp_tool_capabilities(service_id, name, str(description))
        presentation = mcp_tool_presentation(presentation_config, name, title) or {}
        out.append(
            {
                "kind": "tool",
                "name": canonical,
                "description": str(description or ""),
                "keywords": keywords,
                "category": "mcp",
                "schema": schema if isinstance(schema, dict) else {},
                "scope_keys": ["*:*:*:*"],
                "presentation": presentation,
            }
        )
    return out


