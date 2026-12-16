"""
Motet - Installed MCP Servers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    Which mcp bundle versions a tenant has installed, as its workers, the
    platform and the API read them. The platform writes each owner's
    projection (``{owner}:mcp:installed``: server id -> the installed
    version's server definition, with its ``bundle_publisher`` and
    ``bundle_version``, and the tool list its publish stored) beside the
    bundle name index, from the installs the owner sees (its own and the
    platform's shared ones). Seats only read it.

    A tenant's workers register each server's tools from its stored list
    and start its seat, which runs the version's own image, on the first
    call. A write that changes an owner's projection tells its running
    workers which servers to register again or drop (``announce_installed``).

Dependencies:
    - motet.core.bundles.registry_views / bundle_registry: the installs and their packages
    - motet.core.distributed.redis_manager: the projection's store
    - motet.core.mcp.gallery: the tool list a version's publish stored (stored_tools)
    - motet.core.mcp.server_control: the disabled servers and the workers' signal channel

    ``server_definitions`` is the platform's published servers' definitions,
    which the OAuth and vault paths read for a server's ``auth``.

Usage:
    from motet.core.bundles.mcp_installs import installed_mcp_services, publish_installed

    publish_installed(redis, "acme")             # platform: rewrite acme's projection
    installed_mcp_services("acme")["weather"]    # {"config": {...}, "tools": [...], "list_version": "..."}

Notes:
    - A server whose publisher says it acts as each person or as the
      organization is resolved by its installed visibility: per user acts
      as each person, per project as the organization, any other acts as
      nobody (the list is left as it is).
    - The tools an install's review turned off (``tools_off``) are left out
      of ``tools`` and named in the entry's ``tools_off``, which the
      seat's hold refuses.
    - An install the owner trusts to change its tools while it runs
      (``InstallRecord.trust_changes``) carries ``trust_changes: true`` in
      its entry: its seat's hold and the worker's refresh follow what the
      running server lists (``mcp.tool_review``, ``mcp.link_tool_view``).
    - An install the owner keeps from asking its people questions
      (``InstallRecord.questions_off``) carries ``questions_off: true`` in
      its entry, which a worker reads before it shows a server's question
      (``mcp.asks.cannot_ask``).
    - An install's ``instance`` (the owner's choice of who shares an
      instance and how long it lives) replaces the package's
      ``visibility`` and ``lifecycle_duration`` when the package's floor
      allows it (``mcp.instance_scope``); a wider one is logged and the
      package's own scope runs.
    - Reads are cached per tenant for ``INSTALLED_TTL_SECONDS``;
      ``fresh=True`` reads past the cache.
    - A server the owner's operator disabled
      (``mcp.server_control``) is left out of the projection.
    - ``publish_installed`` reads the owner's own installs: while its Valkey
      sleeps, or is falling asleep and still answers, the read
      raises ``ASLEEP`` and the projection is left as it is (the catalog
      pass skips the owner), so a sleep's memory file never keeps an empty one.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

import structlog

logger = structlog.get_logger(__name__)

INSTALLED_KEY = "mcp:installed"
INSTALLED_TTL_SECONDS = 5.0

_cache: Dict[str, Tuple[float, Dict[str, Dict[str, Any]]]] = {}


def installed_key(owner: Optional[str]) -> str:
    """``{owner}:mcp:installed``: the projection the platform writes and seats read."""
    from motet.core.bundles.bundle_registry import normalize_owner
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(normalize_owner(owner), INSTALLED_KEY)


def entries_for(redis_client: Any, owner: Optional[str]) -> Dict[str, Dict[str, Any]]:
    """Server id -> installed entry for the mcp bundle versions ``owner`` sees.

    Raises an ``ASLEEP`` answer while ``owner``'s Valkey sleeps or is falling asleep
    (``registry_views.installs(own=True)``): its own installs are not read.
    """
    return {name: entry for name, (entry, _catalog) in _installed(redis_client, owner).items()}


def installed_package(redis_client: Any, owner: Optional[str],
                      server_id: str) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """One installed server's entry and its version's stored catalog, read from ``owner``'s installs; None when
    ``owner`` does not run it (or its operator disabled it). Only that server's package is read."""
    return _installed(redis_client, owner, only=server_id).get(server_id)


def _installed(redis_client: Any, owner: Optional[str], *,
               only: Optional[str] = None) -> Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Server id -> (installed entry, the version's catalog) for ``owner``'s mcp installs, or just ``only``'s."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import registry_views
    from motet.core.mcp.gallery import stored_tools
    from motet.core.mcp.remote_servers import is_remote
    from motet_sdk.bundle_types import TYPE_MCP, declared_type

    from motet.core.mcp.server_control import disabled_servers

    out: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {}
    # Its own installs, or an ASLEEP answer: never the shared ones alone (an empty projection for a sleeping owner).
    installs = list(registry_views.installs(redis_client, owner, own=True))
    # A server its operator disabled is left out.
    disabled = disabled_servers(owner, redis_client=redis_client)
    for registry_owner, install in installs:
        if install.name in disabled or (only is not None and install.name != only):
            continue
        package = registry.get_package(redis_client, registry_owner, install.name, install.bundle_version)
        catalog = dict(package.catalog or {}) if package is not None else {}
        server = dict(catalog.get("server") or {})
        if declared_type(catalog) != TYPE_MCP:
            continue
        if not is_remote(server) and "@sha256:" not in str(server.get("exec_image") or ""):
            continue
        server.pop("image_source", None)
        server.update(_chosen_scope(owner, install.name, server, install.instance))
        _resolve_entry_from(server)
        found = catalog.get("server_tools")
        listed: Dict[str, Any] = found if isinstance(found, dict) else {}
        off = set(install.tools_off)
        out[install.name] = ({
            "config": {**server, "bundle_publisher": install.publisher, "bundle_version": install.bundle_version},
            "tools": [t for t in stored_tools(catalog) if t["name"] not in off],
            "list_version": str(listed.get("version") or ""),
            **({"tools_off": sorted(off)} if off else {}),
            **({"trust_changes": True} if install.trust_changes else {}),
            **({"questions_off": True} if install.questions_off else {}),
        }, catalog)
    return out


def _resolve_entry_from(server: Dict[str, Any]) -> None:
    """A server whose publisher says it acts as a person or as the organization (``auth.from: [person,
    organization]``) acts as the one its installed visibility gives: each person for one instance per user, the
    organization for a shared one. The installing admin chose that with the install's instance scope."""
    from motet.core.mcp.server_config import resolved_entry_from

    auth = server.get("auth")
    if isinstance(auth, dict) and isinstance(auth.get("from"), list):
        server["auth"] = {**auth, "from": resolved_entry_from(auth["from"], server.get("visibility") or "project")}


def _chosen_scope(owner: Optional[str], name: str, server: Dict[str, Any], chosen: Dict[str, str]) -> Dict[str, str]:
    """The instance scope the owner chose for an installed server, when the package allows it; {} keeps the package's."""
    from motet.core.mcp.instance_scope import InstanceScope, scope_problem

    if not chosen:
        return {}
    scope = InstanceScope.of(chosen)
    problem = scope_problem(scope, InstanceScope.of(server), server)
    if problem:
        logger.warning("mcp_install_scope_refused", owner=owner, server_id=name, chosen=chosen, problem=problem)
        return {}
    return scope.as_config()


def installed_changes(redis_client: Any, owner: Optional[str]) -> Tuple[List[str], List[str]]:
    """Rewrite ``owner``'s projection in one transaction: the server ids added or changed, and those removed."""
    key = installed_key(owner)
    wanted = {sid: json.dumps(entry, sort_keys=True) for sid, entry in entries_for(redis_client, owner).items()}
    held = {(k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
            for k, v in (redis_client.hgetall(key) or {}).items()}
    if held == wanted:
        return [], []
    pipe = redis_client.pipeline(transaction=True)
    pipe.delete(key)
    if wanted:
        pipe.hset(key, mapping=wanted)
    pipe.execute()
    _cache.pop(str(owner or ""), None)
    logger.info("mcp_installed_projection_written", owner=owner, servers=sorted(wanted))
    return sorted(sid for sid in wanted if held.get(sid) != wanted[sid]), sorted(set(held) - set(wanted))


def publish_installed(redis_client: Any, owner: Optional[str]) -> bool:
    """Rewrite ``owner``'s projection in one transaction; True when it changed."""
    changed, removed = installed_changes(redis_client, owner)
    return bool(changed or removed)


def announce_installed(owner: str, changed: Iterable[str], removed: Iterable[str]) -> int:
    """Tell ``owner``'s running workers which servers to register again or drop; how many signals it sent.

    A worker registers a server's tools from this projection when it
    starts, so the signal is only for workers that are running now; an
    owner whose Valkey sleeps has none and is skipped.
    """
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_keys import is_platform_tenant_id
    from motet.core.mcp.server_control import signals_channel

    if not owner or is_platform_tenant_id(owner):
        return 0
    signals = [f"service_ready:{sid}" for sid in changed] + [f"service_removed:{sid}" for sid in removed]
    if not signals:
        return 0
    try:
        client = get_sync_redis_client("mcp_installs")
        channel = signals_channel(owner)
        for signal in signals:
            client.publish(channel, signal)
    except Exception as exc:
        logger.warning("mcp_installed_announce_failed", owner=owner, error=str(exc), error_type=type(exc).__name__)
        return 0
    logger.info("mcp_installed_announced", owner=owner, signals=signals)
    return len(signals)


def installed_mcp_services(tenant_id: Optional[str], *, fresh: bool = False) -> Dict[str, Dict[str, Any]]:
    """Server id -> installed entry for ``tenant_id``, read from its projection ({} when it has none)."""
    from motet.core.distributed.redis_manager import get_sync_redis_client

    tenant = str(tenant_id or "")
    if not tenant:
        return {}
    now = time.monotonic()
    cached = _cache.get(tenant)
    if not fresh and cached is not None and now - cached[0] < INSTALLED_TTL_SECONDS:
        return cached[1]
    raw = get_sync_redis_client().hgetall(installed_key(tenant)) or {}
    out: Dict[str, Dict[str, Any]] = {}
    for sid, value in raw.items():
        try:
            out[sid.decode() if isinstance(sid, bytes) else sid] = json.loads(value)
        except (TypeError, ValueError) as exc:
            logger.warning("mcp_installed_entry_unreadable", tenant_id=tenant, server_id=sid, error=str(exc))
    _cache[tenant] = (now, out)
    return out


_definitions_cache: Dict[str, Tuple[float, Dict[str, Dict[str, Any]]]] = {}


def server_definitions() -> Dict[str, Dict[str, Any]]:
    """Server id -> definition (``service_id`` and the ``server.yaml`` fields) of the platform's mcp bundles.

    The newest version of each mcp bundle the platform publishes: the
    operator's servers, whose ``auth`` names the platform's OAuth apps. The
    OAuth and vault paths read servers' ``auth`` here, whatever tenant
    asks. Cached for ``INSTALLED_TTL_SECONDS``.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet_sdk.bundle_types import TYPE_MCP, declared_type

    now = time.monotonic()
    cached = _definitions_cache.get(PLATFORM_TENANT_ID)
    if cached is not None and now - cached[0] < INSTALLED_TTL_SECONDS:
        return cached[1]
    client = get_sync_redis_client()
    out: Dict[str, Dict[str, Any]] = {}
    for name in registry.list_packages(client, PLATFORM_TENANT_ID):
        version = registry.latest_version(client, PLATFORM_TENANT_ID, name)
        record = registry.get_package(client, PLATFORM_TENANT_ID, name, version) if version else None
        catalog = dict(record.catalog or {}) if record is not None else {}
        if declared_type(catalog) == TYPE_MCP and isinstance(catalog.get("server"), dict):
            out[name] = {**dict(catalog["server"]), "service_id": name}
    _definitions_cache[PLATFORM_TENANT_ID] = (now, out)
    return out


def installed_mcp_service(tenant_id: Optional[str], server_id: str) -> Optional[Dict[str, Any]]:
    """One installed server's entry for ``tenant_id``, or None."""
    return installed_mcp_services(tenant_id).get(server_id)


__all__ = [
    "INSTALLED_KEY", "entries_for", "installed_key", "installed_mcp_service", "installed_mcp_services",
    "installed_package",
    "announce_installed", "installed_changes", "publish_installed", "server_definitions",
]
