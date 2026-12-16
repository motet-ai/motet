"""
Motet - Bundle Names

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Which installed bundle serves a qualified name. A name says only its
    namespace (``sales.lookup`` is in ``sales``); the namespace's bundles
    share it, so which of them serves the name is a lookup in the
    tenant's installed catalog, never read from the string. Routing (a
    call's ``bundle:<id>`` component), permissions (``depends_on`` names
    bundles), tool offload and descriptors all call ``serving_bundle``.

    The index maps every name a tenant's installed versions declare
    (commands, tools, event handlers, agents, workflows, skills, model
    profiles and surfaces) to its bundle. The platform writes it per owner
    (``{owner}:bundle_names``, ``publish_index``) from the catalogs the
    owner sees, whenever the owner's installs change and on every
    projection pass; seats read it, since a bundle seat may not read other
    bundles' registry rows. A process that serves every tenant builds it
    from the registries. It is kept per tenant for ``INDEX_TTL_SECONDS``; a
    miss in a bundle namespace reads again at most once per
    ``MISS_REFRESH_SECONDS``, so a version installed since the last read is
    found. ``invalidate`` drops it (a worker's bundle sync calls it).

Dependencies:
    - motet.core.bundles.registry_views: the installed catalogs a tenant sees (writing the index)
    - motet.core.distributed.tenant_keys: the index key under the owner
    - motet.core.distributed.redis_manager: the sync Redis client
    - motet_sdk.bundle_types: ``namespace_of``, which names have no bundle

Usage:
    from motet.core.bundles.bundle_names import serving_bundle

    serving_bundle("sales.lookup")                    # "sales-tools", for this process's tenant
    serving_bundle("sales.lookup", tenant_id="acme")  # in acme's installed catalog
    serving_bundle("core.agent_turn")                 # None: a runtime name
    publish_indexes(redis, ["acme"])                  # the platform, after acme's installs change

Notes:
    - Two installed bundles that declare one name are refused at publish
      and install (names are unique across a namespace); should a catalog
      hold one anyway, the first bundle by id serves it and the clash is
      logged.
    - A Redis failure is raised to the caller: a name whose bundle cannot
      be read is not guessed. A tenant's index is written at provision and
      on every projection pass, with the platform's shared installs in it,
      so a seat reads only its tenant's index; an empty one reads as no
      names.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Iterable, Optional, Tuple

import structlog

from motet.core.workers.concurrency_primitives import WorkerLock
from motet_sdk.bundle_types import declared_namespace, namespace_of

logger = structlog.get_logger(__name__)

INDEX_TTL_SECONDS = 5.0
# ``{owner}:bundle_names``: name to bundle, for the catalogs the owner sees.
NAMES_KEY = "bundle_names"
MISS_REFRESH_SECONDS = 1.0
# Catalog lists of qualified names, and lists of entries whose id is under the namespace.
_NAME_LISTS = ("commands", "tools", "agents", "workflows", "model_ids")
_ENTRY_LISTS = (("skills", "id"), ("handlers", "name"))

# {tenant key: (read at, {name: bundle})}
_indexes: Dict[str, Tuple[float, Dict[str, str]]] = {}
_lock = WorkerLock()


def catalog_names(catalog: Dict[str, Any]) -> Iterable[str]:
    """Every qualified name one bundle version's catalog declares."""
    for key in _NAME_LISTS:
        for name in catalog.get(key) or []:
            if isinstance(name, str) and name:
                yield name
    for key, field in _ENTRY_LISTS:
        for entry in catalog.get(key) or []:
            if isinstance(entry, dict) and entry.get(field):
                yield str(entry[field])
    namespace = declared_namespace(catalog)
    for surface in catalog.get("surfaces") or []:
        if isinstance(surface, dict) and surface.get("id"):
            yield f"{namespace}.{surface['id']}"


def index_of(catalogs: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
    """``{name: bundle}`` for ``{bundle: catalog}``."""
    index: Dict[str, str] = {}
    for bundle in sorted(catalogs):
        for name in catalog_names(catalogs[bundle] or {}):
            held = index.setdefault(name, bundle)
            if held != bundle:
                logger.warning("bundle_name_declared_twice", name=name, serving=held, also=bundle)
    return index


def names_key(owner: Optional[str]) -> str:
    """``{owner}:bundle_names``: the index the platform writes for ``owner`` and its seats read."""
    from motet.core.bundles.bundle_registry import normalize_owner
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(normalize_owner(owner), NAMES_KEY)


def publish_index(redis_client: Any, owner: Optional[str]) -> int:
    """Write ``owner``'s index from the catalogs it sees (its installs and the platform's shared ones).

    Returns the number of names. The key is replaced in one transaction.
    While ``owner``'s Valkey sleeps or is falling asleep the read raises an ``ASLEEP``
    answer and nothing is written.
    """
    from motet.core.bundles import registry_views

    # Its own catalogs, or an ASLEEP answer: never the shared ones alone as a sleeping owner's index.
    index = index_of(registry_views.catalogs(redis_client, owner, own=True))
    key = names_key(owner)
    pipe = redis_client.pipeline(transaction=True)
    pipe.delete(key)
    if index:
        pipe.hset(key, mapping=index)
    pipe.execute()
    return len(index)


def publish_indexes(redis_client: Any, owners: Iterable[str]) -> Dict[str, int]:
    """Write the index of each owner; a change to the platform's registry rewrites every tenant's too.

    Returns ``{owner: names}``. Logs and skips an owner whose write fails: the
    platform's next projection pass (``imf.catalog.project``) writes it again.
    A change to the platform's registry reaches the tenants whose Valkey is
    awake; one that sleeps is written by the first pass after it wakes, and
    one that falls asleep mid-pass is skipped, not failed. One in the
    asleep set that is still falling asleep (its Valkey still answers) is
    skipped too: its own installs are not read, so neither its index nor
    its MCP projection is rewritten from the platform's shared installs
    alone (the sleep's memory file would keep that, and its wake would serve a
    tenant with no MCP servers and no bundle names until the next full pass).
    Each owner's installed MCP servers (``mcp_installs``) are written beside
    its index, and a change tells its running workers.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import registry_views
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet.core.distributed.tenant_valkey_sleep import awake_only, skipped_asleep

    wanted = list(dict.fromkeys(registry.normalize_owner(o) for o in owners))
    if PLATFORM_TENANT_ID in wanted:
        wanted.extend(t for t in awake_only(registry_views.known_tenants(redis_client)) if t not in wanted)
    from motet.core.bundles import mcp_installs

    written: Dict[str, int] = {}
    for owner in wanted:
        try:
            written[owner] = publish_index(redis_client, owner)
        except Exception as exc:
            if skipped_asleep(exc, what="bundle_names_index", tenant_id=owner):
                continue
            logger.error("bundle_names_index_write_failed", owner=owner, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
        # Beside the name index: the owner's installed MCP servers, which its workers register.
        try:
            changed, removed = mcp_installs.installed_changes(redis_client, owner)
            if changed or removed:
                mcp_installs.announce_installed(owner, changed, removed)
        except Exception as exc:
            if skipped_asleep(exc, what="mcp_installed_projection", tenant_id=owner):
                continue
            logger.error("mcp_installed_projection_write_failed", owner=owner, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
    return written


def _read(tenant_id: Optional[str]) -> Dict[str, str]:
    from motet.core.bundles import registry_views
    from motet.core.bundles.bundle_registry import normalize_owner
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.utils.redis_decode import redis_text

    redis_client = get_sync_redis_client()
    owner = normalize_owner(tenant_id) if tenant_id else registry_views.process_owner()
    if owner is None:
        # A process that serves every tenant reads the registries themselves.
        return index_of(registry_views.catalogs(redis_client, None))
    # A tenant's index already holds the platform's shared installs (``publish_index``); it is
    # written at provision and on every projection pass, so a seat never reads the platform's.
    raw = redis_client.hgetall(names_key(owner)) or {}
    return {redis_text(name): redis_text(bundle) for name, bundle in raw.items()}


def _index(tenant_id: Optional[str], *, fresher_than: float) -> Dict[str, str]:
    key = str(tenant_id or "")
    now = time.monotonic()
    with _lock:
        held = _indexes.get(key)
    if held is not None and now - held[0] < fresher_than:
        return held[1]
    index = _read(tenant_id)
    with _lock:
        _indexes[key] = (time.monotonic(), index)
    return index


def serving_bundle(name: str, *, tenant_id: Optional[str] = None) -> Optional[str]:
    """The installed bundle that serves ``name`` for ``tenant_id`` (else this process's tenant), or None."""
    if not namespace_of(name):
        return None
    found = _index(tenant_id, fresher_than=INDEX_TTL_SECONDS).get(name)
    if found is None:
        found = _index(tenant_id, fresher_than=MISS_REFRESH_SECONDS).get(name)
    return found


def invalidate(tenant_id: Optional[str] = None) -> None:
    """Drop the index (one tenant's, or all) so the next lookup reads the catalogs again."""
    with _lock:
        if tenant_id is None:
            _indexes.clear()
        else:
            _indexes.pop(str(tenant_id), None)


__all__ = ["INDEX_TTL_SECONDS", "NAMES_KEY", "catalog_names", "index_of", "invalidate", "names_key", "publish_index",
           "publish_indexes", "serving_bundle"]
