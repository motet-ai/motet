"""
Motet - Per-User MCP Tool Filter

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Which of a service's tools this user's own server offers. A per-user MCP
    instance (``visibility: user``) can list fewer tools than the service's
    stored list, for example when the user's token grants fewer scopes; the
    worker that starts the instance stores what it listed as the user's view
    (``motet.core.mcp.tool_lists``). Where a turn chooses tools, this filter
    hides a service's tools the user's server did not list, for the services
    the user has a view of in the context's project, at the service's
    current version. The list
    filter also hides the device tools none of the user's connected devices
    offers (``motet.core.devices.presence``). Every other tool passes.

    It is presentation of what the server offers, not a permission: the
    server itself answers a call to a tool it does not offer.

    The same view carries each offered tool's parameters as the user's
    own server listed them (``UserToolFilter.schema_for``) and the
    description the view holds for it (``description_for``). For a server
    held to its review those are the allowed values of that user's
    account under the words the review read (``mcp.link_tool_view``); for
    a server the organization trusts to change they are the user's own
    server's. The schema export shows a user those in place of the
    service's stored ones.

    A view can also hold tools the service's stored list lacks (added
    tools, ``UserToolFilter.added``: the tool as the user's server listed
    it and the content hash its embedding is kept under). Only a trusted
    server's view, or one of a server that is not held, has any. They are
    this user's alone: the tool search ranks them beside the catalog
    (``mcp.person_tool_search``), the schema export shows one a turn
    names (``added_tool``), and ``core.tool_describe`` and
    ``core.tools_list`` describe them, for this user and nobody else.

Dependencies:
    - motet.core.mcp.tool_lists: the user's views, service versions
    - motet.core.workers.mcp_watcher: the catalog entries the versions are computed from
    - motet.core.workers.concurrency_primitives: WorkerLock for the cache

Usage:
    from motet.core.mcp.user_tool_views import tool_offered_to_user, drop_tools_not_offered_to_user

    if not tool_offered_to_user("mcp.github.create_repo", motet):
        ...
    items = drop_tools_not_offered_to_user(items, motet)   # dicts with "name"

Notes:
    - The filter is read once per user and project per 10 s
      (``CACHE_SECONDS``), in one round trip for every per-user service,
      and is empty (everything passes) for a context with no tenant or
      principal.
    - When a user's views cannot be read the filter is ``unavailable``: no
      MCP tool passes for that user (warning ``mcp_user_tool_filter_unavailable``),
      so a read error never offers or calls a tool the user's server may not
      list. Non-MCP tools still pass.
    - A tool a user's server offers that the service's registered list
      lacks is not registered: workers register one list per service for
      everyone (``workers.mcp_watcher``). The filter passes it for its
      user (it is in the user's view) and carries it in ``added``. A
      call to one that no review read asks an approver first
      (``oversight.tool_policy.effect_for_call``).
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

import structlog

logger = structlog.get_logger(__name__)

CACHE_SECONDS = 10.0
# Principals that are not a user: their instances are never a user's view.
NOT_A_USER = frozenset({"", "*", "system", "discovery-user"})

_cache: Dict[Tuple[str, str, str], Tuple[float, "UserToolFilter"]] = {}
_cache_lock: Optional[Any] = None


@dataclass(frozen=True)
class UserToolFilter:
    """``{service_id: names the user's server offers}`` for services the user has a current view of."""

    offered: Dict[str, Set[str]] = field(default_factory=dict)
    # The user's views could not be read: no MCP tool passes.
    unavailable: bool = False
    # ``{service_id: {tool: inputSchema}}``: each offered tool's parameters as the user's own server listed them.
    schemas: Dict[str, Dict[str, Dict[str, Any]]] = field(default_factory=dict)
    # ``{service_id: {tool: (the tool as the user's server listed it, its embedding's content hash or "")}}``:
    # the view's tools the service's stored list lacks.
    added: Dict[str, Dict[str, Tuple[Dict[str, Any], str]]] = field(default_factory=dict)
    # ``{service_id: {tool: description}}``: each offered tool's description as the view holds it (the reviewed
    # words for a server held to its review, the user's own server's for one the organization trusts).
    texts: Dict[str, Dict[str, str]] = field(default_factory=dict)

    def _of_tool(self, by_service: Dict[str, Dict[str, Any]], tool_name: str) -> Any:
        name = str(tool_name or "")
        if not name.startswith("mcp."):
            return None
        for service_id, by_tool in by_service.items():
            prefix = f"mcp.{service_id}."
            if name.startswith(prefix):
                return by_tool.get(name[len(prefix):])
        return None

    def description_for(self, tool_name: str) -> Optional[str]:
        """The description the user's view holds for ``tool_name`` (``mcp.{service}.{tool}``), or None."""
        found = self._of_tool(self.texts, tool_name)
        return str(found) if found is not None else None

    def added_tool(self, tool_name: str) -> Optional[Dict[str, Any]]:
        """``tool_name`` as the user's own server listed it when the service's stored list lacks it, else None."""
        found = self._of_tool(self.added, tool_name)
        return dict(found[0]) if found is not None else None

    def added_names(self) -> List[str]:
        """The canonical names of every tool the user's views add."""
        return [f"mcp.{service_id}.{name}" for service_id, by_tool in self.added.items() for name in by_tool]

    def schema_for(self, tool_name: str) -> Optional[Dict[str, Any]]:
        """The parameters the user's own server listed for ``tool_name`` (``mcp.{service}.{tool}``), or None."""
        found = self._of_tool(self.schemas, tool_name)
        return found if isinstance(found, dict) else None

    @property
    def filters(self) -> bool:
        """Whether this filter can drop anything."""
        return bool(self.offered) or self.unavailable

    def permits(self, tool_name: str) -> bool:
        name = str(tool_name or "")
        if not name.startswith("mcp."):
            return True
        if self.unavailable:
            return False
        if not self.offered:
            return True
        for service_id, names in self.offered.items():
            prefix = f"mcp.{service_id}."
            if name.startswith(prefix):
                return name[len(prefix):] in names
        return True


def _lock() -> Any:
    global _cache_lock
    if _cache_lock is None:
        from motet.core.workers.concurrency_primitives import WorkerLock

        _cache_lock = WorkerLock()
    return _cache_lock


def _per_user_versions() -> Dict[str, str]:
    """The current tool-list version of every installed service that runs one instance per user."""
    from motet.core.mcp.tool_lists import service_version
    from motet.core.workers.mcp_watcher import _load_services_config

    configs = _load_services_config()
    out: Dict[str, str] = {}
    for service_id, entry in (configs.items() if isinstance(configs, dict) else ()):
        if not isinstance(entry, dict):
            continue
        found = entry.get("catalog")
        catalog: Dict[str, Any] = found if isinstance(found, dict) else entry
        # Only an installed version has a tool-list version, and only a per-user service has a user's view.
        if catalog.get("bundle_version") and str(catalog.get("visibility") or "") == "user":
            out[str(service_id)] = service_version(catalog)
    return out


def user_tool_filter(tenant_id: Optional[str], principal_id: Optional[str],
                     project_id: Optional[str] = None) -> UserToolFilter:
    """The filter for one user in one project (cached ``CACHE_SECONDS``); empty when there is no user or no view.

    Raises when the user's views cannot be read.
    """
    from motet.core.mcp.tool_lists import DEFAULT_PROJECT, load_user_views_sync, tool_dicts

    tenant = normalize_tenant_id(tenant_id)
    principal = str(principal_id or "").strip()
    if not tenant or principal in NOT_A_USER:
        return UserToolFilter()
    project = str(project_id or "").strip() or DEFAULT_PROJECT
    key = (tenant, principal, project)
    now = time.monotonic()
    with _lock():
        hit = _cache.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
    versions = _per_user_versions()
    offered: Dict[str, Set[str]] = {}
    schemas: Dict[str, Dict[str, Dict[str, Any]]] = {}
    added: Dict[str, Dict[str, Tuple[Dict[str, Any], str]]] = {}
    texts: Dict[str, Dict[str, str]] = {}
    for service_id, view in load_user_views_sync(tenant, principal, versions, project_id=project).items():
        if view.get("version") != versions.get(service_id):
            continue  # a view of another version says nothing about this one
        tools = view.get("tools")
        if isinstance(tools, list):
            listed = tool_dicts(tools)
            offered[service_id] = {str(t.get("name")) for t in listed if t.get("name")}
            schemas[service_id] = {str(t["name"]): t["inputSchema"] for t in listed
                                   if isinstance(t.get("inputSchema"), dict)}
            texts[service_id] = {str(t["name"]): str(t.get("description") or "") for t in listed if t.get("name")}
            named = view.get("added")
            if isinstance(named, dict) and named:
                by_name = {str(t["name"]): t for t in listed}
                added[service_id] = {str(name): (by_name[str(name)], str(digest or ""))
                                     for name, digest in named.items() if str(name) in by_name}
    result = UserToolFilter(offered=offered, schemas=schemas, added=added, texts=texts)
    with _lock():
        _cache[key] = (now + CACHE_SECONDS, result)
    return result


def user_tool_filter_from_context(motet: Any) -> UserToolFilter:
    """The filter for the context's tenant, principal and project (empty without a context, ``unavailable`` on a
    read error)."""
    if motet is None:
        return UserToolFilter()
    tenant_id = getattr(motet, "tenant_id", None)
    principal_id = getattr(motet, "principal_id", None)
    try:
        return user_tool_filter(tenant_id, principal_id, getattr(motet, "project_id", None))
    except Exception as exc:
        # Fail closed: an unreadable view hides (and refuses) the user's MCP tools.
        logger.warning("mcp_user_tool_filter_unavailable", tenant_id=tenant_id, principal_id=principal_id,
                       error=str(exc), error_type=type(exc).__name__, note="no MCP tools offered to this user")
        return UserToolFilter(unavailable=True)


def tool_offered_to_user(tool_name: str, motet: Any) -> bool:
    """Whether the context's user is offered ``tool_name`` (always True outside MCP and without a view)."""
    return user_tool_filter_from_context(motet).permits(tool_name)


def drop_tools_not_offered_to_user(items: List[Dict[str, Any]], motet: Any, *,
                                   note_device: bool = False) -> List[Dict[str, Any]]:
    """``items`` (dicts with a ``name``) without the MCP and device tools the context's user is not offered.

    With ``note_device`` (search results) the first device tool taken out stays as its name and a
    note that says why it cannot run and how the person connects a device.
    """
    from motet.core.devices.presence import drop_unoffered_for, note_unoffered

    flt = user_tool_filter_from_context(motet)
    if flt.filters:
        items = [item for item in items if not isinstance(item, dict) or flt.permits(str(item.get("name") or ""))]
    if note_device:
        return note_unoffered(items, tenant_id=getattr(motet, "tenant_id", None),
                              principal_id=getattr(motet, "principal_id", None))
    return drop_unoffered_for(motet, items,
                              name_of=lambda item: str(item.get("name") or "") if isinstance(item, dict) else "")


def clear_cache() -> None:
    """Forget cached filters (tests)."""
    with _lock():
        _cache.clear()
