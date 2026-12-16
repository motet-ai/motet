"""
Motet - A Bundle Worker's Proxies for the Tenant's Other Bundles

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    A bundle worker loads only its own bundle, so its registries hold
    ``core`` and that bundle. This module registers, on a bundle worker, a
    proxy for each command and tool of the other bundles in its tenant's
    discovery catalog, so the bundle's code can list them
    (``motet.commands.list``, ``motet.tools.list``) and call them
    (``motet.commands.get`` / ``run``, ``do`` / ``join`` / ``apply`` /
    ``maybe`` / ``dispatch``, ``motet.tools.execute``) as code on a standard
    worker does.

    The tenant's discovery catalog is the source: its manifest
    (``{T}:function_discovery:manifest``) names the bundle sources published
    for the tenant, and each source's intent
    (``{T}:function_discovery:source:bundle:<id>``) holds that bundle's
    descriptors. A bundle in the platform's catalog reaches the tenant
    through its copy of the platform blob (``{T}:fd_blob``), which carries
    those sources' descriptors, so a bundle worker reads only its tenant's
    keys.

Dependencies:
    - motet.core.bundles.hosted_proxies: proxy registration from descriptors
    - motet.core.bundles.hosting: whether this process is a bundle worker
    - motet.core.workers.worker_assignment: the tenant this worker serves
    - motet.core.distributed.redis_manager: the sync client
    - motet.core.bundles.bundle_names: which bundle serves a missed name
    - motet.core.tools.catalog_blob: the tenant's blob copy (the platform catalog's bundle sources)

Usage:
    from motet.core.bundles.tenant_proxies import refresh_tenant_proxies

    summary = refresh_tenant_proxies()     # no-op unless this is a bundle worker
    # {"bundles": ["get-news"], "commands": [...], "tools": [...], "removed": []}

    if refresh_for_missing("get-news.fetch_articles"):
        ...  # registered now; look it up again

Notes:
    - Runs after the worker loads its own bundle, at the end of startup
      sync (a registry notice may mean another bundle changed), and when a
      lookup misses a name under another bundle. A miss refreshes at most once per
      ``MISS_REFRESH_SECONDS`` so an unknown name cannot make every call read
      the catalog.
    - A refresh for a named bundle reads that bundle's source even when the
      manifest does not list it yet, and drops its proxies when the source
      is withdrawn.
    - A bundle that left the catalog loses its proxies on the next refresh.
    - A proxy is registered only for a name the tenant's name index says
      that bundle serves (``serving_bundle``), so a source an older version
      left behind never shadows a name another bundle, or this worker's own,
      now serves.
    - Only commands and tools get proxies. Workflows, agents and skills of
      other bundles run on standard workers and are reached through their
      commands (``core.workflow_execution``, ``core.agent_turn``).
    - The catalog is read without the discovery store, which a bundle
      worker's image does not carry.
"""

from __future__ import annotations

import base64
import gzip
import json
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import structlog
from motet.core.bundles.bundle_names import serving_bundle
from motet_sdk.bundle_types import namespace_of

from motet.core.workers.concurrency_primitives import WorkerLock

logger = structlog.get_logger(__name__)

BUNDLE_SOURCE_PREFIX = "bundle:"
MISS_REFRESH_SECONDS = 10.0
REDIS_CLIENT_ID = "bundle_tenant_proxies"

_lock = WorkerLock()
# Bundles this worker holds proxies for.
_proxied: Set[str] = set()
_last_miss_refresh = 0.0


def _decode_manifest(blob: Any) -> Dict[str, Any]:
    """The tenant manifest (JSON, gzipped, base64), or an empty dict when absent."""
    if not blob:
        return {}
    data = blob.encode("ascii") if isinstance(blob, str) else bytes(blob)
    payload = json.loads(gzip.decompress(base64.b64decode(data)).decode("utf-8"))
    return payload if isinstance(payload, dict) else {}


# The blob copy this process last loaded per tenant, as (version, blob): a refresh at the same version
# reads only the version key, not the whole blob.
_BLOB_CACHE: Dict[str, Tuple[str, Any]] = {}


def _platform_blob(tenant_id: str) -> Any:
    """The tenant's copy of the platform blob (its bundle sources), or None; loaded once per version.

    A copy missing from the tenant's Valkey (a loss, a copy not yet repaired) leaves the one held.
    """
    from motet.core.tools.catalog_blob import load_tenant_blob

    held_version, held = _BLOB_CACHE.get(tenant_id, ("", None))
    version, blob = load_tenant_blob(tenant_id, known_version=held_version)
    if blob is not None:
        _BLOB_CACHE[tenant_id] = (version, blob)
        return blob
    return held


def catalog_bundle_ids(tenant_id: str, redis_client: Any, *, blob: Any = None) -> List[str]:
    """Bundles with a source in ``tenant_id``'s discovery catalog: its own sources and the platform blob's.

    ``blob`` is the tenant's blob copy a caller already loaded; otherwise it is loaded here.
    """
    from motet.core.tools.tenant_catalog import tenant_manifest_key

    manifest = _decode_manifest(redis_client.get(tenant_manifest_key(tenant_id)))
    blob = blob if blob is not None else _platform_blob(tenant_id)
    entries = [*dict(manifest.get("id_to_entry") or {}).values(), *(blob.entries.values() if blob else ())]
    bundles: Set[str] = set()
    for entry in entries:
        source_id = str((entry or {}).get("source_id") or "") if isinstance(entry, dict) else ""
        if source_id.startswith(BUNDLE_SOURCE_PREFIX):
            bundle_id = source_id[len(BUNDLE_SOURCE_PREFIX):].strip()
            if bundle_id:
                bundles.add(bundle_id)
    return sorted(bundles)


def _intent(redis_client: Any, key: str) -> Dict[str, Any]:
    raw = redis_client.get(key)
    if not raw:
        return {}
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    payload = json.loads(raw)
    return payload if isinstance(payload, dict) else {}


def bundle_descriptors(tenant_id: str, bundle_id: str, redis_client: Any, *, blob: Any = None) -> List[Dict[str, Any]]:
    """``bundle_id``'s command and tool descriptors as published for ``tenant_id`` (empty when withdrawn).

    The tenant's own source first; otherwise the platform catalog's, from
    the tenant's blob copy (``blob`` when the caller loaded it). Every key
    read is the tenant's.
    """
    from motet.core.tools.catalog_publisher import source_intent_key

    source_id = f"{BUNDLE_SOURCE_PREFIX}{bundle_id}"
    intent = _intent(redis_client, source_intent_key(tenant_id, source_id))
    if intent:
        if intent.get("tombstone"):
            return []
        return [
            d for d in (intent.get("descriptors") or [])
            if isinstance(d, dict) and str(d.get("kind") or "") in ("command", "tool")
        ]
    blob = blob if blob is not None else _platform_blob(tenant_id)
    return list((blob.sources if blob else {}).get(source_id) or [])


def _remove_proxies(bundle_id: str) -> None:
    """Drop the proxies this worker holds for the bundle ``bundle_id`` (its hosted-proxy commands, its tools)."""
    from motet.core.bundles.hosted_proxies import is_hosted_proxy
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.core.tools import registry as tool_registry

    for command_type in command_type_registry.get_command_types(bundle_id=bundle_id):
        registration = command_type_registry.get(command_type)
        if registration is not None and is_hosted_proxy(registration.implementation):
            command_type_registry.unregister(command_type)
    tool_registry.unregister_bundle(bundle_id)


def refresh_tenant_proxies(redis_client: Any = None, named: Optional[List[str]] = None) -> Dict[str, Any]:
    """Register proxies for the tenant's other bundles on this bundle worker.

    ``named`` are bundles to read whatever the manifest lists: the ones a
    publish or an undeploy just changed. Returns what it registered and
    removed. Does nothing, and says so, on a worker that is not a bundle
    worker or serves no tenant.
    """
    from motet.core.bundles.hosted_proxies import register_hosted_proxies
    from motet.core.bundles.hosting import worker_bundle_id
    from motet.core.workers.worker_assignment import assigned_product_tenant_id

    own_bundle = worker_bundle_id()
    if not own_bundle:
        return {"skipped": "not a bundle worker"}
    tenant_id = assigned_product_tenant_id()
    if not tenant_id:
        return {"skipped": "bundle worker serves no tenant"}
    if redis_client is None:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        redis_client = get_sync_redis_client(REDIS_CLIENT_ID)

    with _lock:
        started = time.monotonic()
        extra = [str(b).strip() for b in (named or []) if str(b or "").strip()]
        blob = _platform_blob(tenant_id)
        wanted = sorted({*catalog_bundle_ids(tenant_id, redis_client, blob=blob), *extra} - {own_bundle})
        commands: List[str] = []
        tools: List[str] = []
        registered: List[str] = []
        withdrawn: List[str] = []
        for bundle_id in wanted:
            # Only names the tenant's name index says the bundle serves: a descriptor left in a catalog
            # source by an older version (a split moved its commands to another bundle, perhaps this
            # worker's own) must never shadow the bundle that serves the name now.
            descriptors = [d for d in bundle_descriptors(tenant_id, bundle_id, redis_client, blob=blob)
                           if serving_bundle(str(d.get("name") or ""), tenant_id=tenant_id) == bundle_id]
            if not descriptors:
                withdrawn.append(bundle_id)
                continue
            _remove_proxies(bundle_id)
            proxy_commands, proxy_tools = register_hosted_proxies(bundle_id, descriptors)
            commands.extend(proxy_commands)
            tools.extend(proxy_tools)
            registered.append(bundle_id)
        removed = sorted((_proxied | set(withdrawn)) - set(registered))
        for bundle_id in removed:
            _remove_proxies(bundle_id)
        _proxied.clear()
        _proxied.update(registered)
        summary = {
            "tenant_id": tenant_id,
            "own_bundle": own_bundle,
            "bundles": registered,
            "commands": sorted(commands),
            "tools": sorted(tools),
            "removed": removed,
        }
        logger.info(
            "bundle_tenant_proxies_refreshed",
            tenant_id=tenant_id,
            own_bundle=own_bundle,
            bundles=registered,
            command_count=len(commands),
            tool_count=len(tools),
            removed=removed,
            seconds=round(time.monotonic() - started, 3),
        )
        return summary


def _names_another_bundle(name: str, own_bundle: str) -> bool:
    """True for a ``<namespace>.<name>`` (the shape a proxy registers) that ``own_bundle`` does not serve.

    A name no installed bundle serves counts as another bundle's unless it is in ``own_bundle``'s own
    namespace.
    """
    from motet.core.bundles.permissions import declared

    namespace = namespace_of(name)
    if str(name or "").count(".") != 1 or not namespace:
        return False
    other = serving_bundle(name)
    if other is not None:
        return other != own_bundle
    return namespace != declared(own_bundle).namespace


def refresh_for_missing(name: str, redis_client: Any = None) -> bool:
    """After a lookup missed ``name``: refresh when it names another bundle; True when that ran.

    At most one refresh per ``MISS_REFRESH_SECONDS`` comes from misses.
    """
    global _last_miss_refresh
    from motet.core.bundles.hosting import worker_bundle_id

    own_bundle = worker_bundle_id()
    if not own_bundle or not _names_another_bundle(name, own_bundle):
        return False
    now = time.monotonic()
    if _last_miss_refresh and now - _last_miss_refresh < MISS_REFRESH_SECONDS:
        return False
    _last_miss_refresh = now
    summary = refresh_tenant_proxies(redis_client)
    return "skipped" not in summary


def proxied_bundles() -> List[str]:
    """The bundles this worker holds proxies for."""
    with _lock:
        return sorted(_proxied)


def reset_for_tests() -> None:
    """Forget what this process registered and when it last refreshed."""
    global _last_miss_refresh
    _proxied.clear()
    _last_miss_refresh = 0.0


__all__ = [
    "bundle_descriptors",
    "catalog_bundle_ids",
    "proxied_bundles",
    "refresh_for_missing",
    "refresh_tenant_proxies",
    "reset_for_tests",
]
