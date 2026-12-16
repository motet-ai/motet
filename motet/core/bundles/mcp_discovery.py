"""
Motet - An Installed MCP Server's Entries in Its Organization's Tool Search

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    What an installed MCP server puts in its organization's
    function-discovery catalog (the source ``bundle:<server>``, which the
    ranked ``core.tools_search`` reads): the same effective list the
    organization's workers register for the server
    (``workers.mcp_watcher``), not the version's whole list.

    ``tenant_entries`` gives the source's descriptors and its marker for
    one organization:

    - the installed version's tools without the ones the organization's
      review turned off;
    - when a running shared instance listed differently and the
      organization's view of the server is stored for the installed
      version: that view, held to the install's review
      (``tool_review.view_under_review``). Under trust, tools the server
      added are there with the server's text and schema, removed ones are
      gone, changed descriptions are the server's; held to the review, a
      tool the server removed or whose parameters changed shape is gone.

    Every writer of a bundle's source goes through
    ``bundle_discovery.publish_version``, which asks here, so a publish, an
    install, a propagate and a repair all write the same entries.

    ``sync_server`` writes one server's source again from the records: the
    platform runs it when a worker stored or cleared the organization's
    view (``core.announce_mcp_tools_changed``) and when the organization
    turned its trust in the server on or off. When the entries changed, the
    organization's workers are told to adopt the catalog.

Dependencies:
    - motet.core.bundles.mcp_installs: the organization's installed entry and its version's catalog
    - motet.core.bundles.bundle_discovery: the one writer of a bundle's source and its marker
    - motet.core.bundles.catalog_descriptors: the version's own descriptors
    - motet.core.mcp.tool_lists / tool_review: the organization's view and the review it is held to
    - motet.core.tools.catalog_publisher: descriptors from listed tools

Usage:
    from motet.core.bundles.mcp_discovery import sync_server, tenant_entries

    sync_server(redis, "acme", "weather")                                # "published" | "present" | ...
    descriptors, marker = tenant_entries(redis, "acme", "weather", version, version_descriptors)

Notes:
    - Only an organization's own catalog is written, and only for a server
      it installed itself: the platform's catalog, which every organization
      reads a copy of, always holds the version's own list.
    - The entries are the catalog's ordinary tool descriptors
      (``mcp_descriptors_from_listed_tools``); only which tools a source
      holds, and their text and schema, differ per organization. New or
      changed text is embedded by the publish that writes it.
    - The marker is the bundle version when the entries are the version's
      own, else the version with a digest of the entries, so a publish of
      the same version writes again exactly when the entries changed.
    - A server with one instance per person has no organization view: its
      entries are its installed list.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

import structlog

logger = structlog.get_logger(__name__)

# What ``sync_server`` did beyond ``bundle_discovery``'s outcomes.
NOT_INSTALLED = "not_installed"
# A sync waits this long for the server's source lock (a deploy may be writing it), so the platform's answer to
# the worker that asked stays well inside that worker's wait.
SYNC_LOCK_WAIT_SECONDS = 15.0


def tool_prefix(server_id: str) -> str:
    """The canonical name prefix of one server's tools."""
    return f"mcp.{server_id}."


def effective_tools(tenant_id: str, server_id: str, entry: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], bool]:
    """What the organization's workers register for an installed server, and whether that is its view.

    The organization's view for the installed version held to the install's review, else the entry's own list
    (the version's tools without the ones turned off). A view that cannot be read raises: the catalog is then
    left as it is.
    """
    from motet.core.distributed.redis_manager import retrieve_structured_data_sync
    from motet.core.mcp.tool_lists import TOOL_LIST_SERVICE, service_version, tool_view_key
    from motet.core.mcp.tool_review import review_for_installed, view_under_review

    installed = [t for t in entry.get("tools") or [] if isinstance(t, dict)]
    config = dict(entry.get("config") or {})
    if not config.get("bundle_version"):
        return installed, False
    version = service_version({**config, "service_id": server_id})
    record = retrieve_structured_data_sync(TOOL_LIST_SERVICE, tool_view_key(server_id, tenant_id),
                                           format_type="json_string")
    if not isinstance(record, dict) or record.get("version") != version or not isinstance(record.get("tools"), list):
        return installed, False
    view = [t for t in record["tools"] if isinstance(t, dict)]
    return view_under_review(view, review_for_installed(entry)), True


def entries_marker(bundle_version: str, descriptors: List[Dict[str, Any]]) -> str:
    """The marker of a source whose entries are an organization's own: the version and a digest of the entries."""
    from motet.core.tools.catalog_publisher import descriptor_hash

    digest = hashlib.sha256(json.dumps(sorted(descriptor_hash(d) for d in descriptors)).encode("utf-8")).hexdigest()
    return f"{bundle_version}+{digest[:16]}"


def tenant_entries(redis_client: Any, tenant_id: Optional[str], server_id: str, bundle_version: str,
                   descriptors: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], str]:
    """The descriptors and marker of ``server_id``'s source in ``tenant_id``'s catalog.

    ``descriptors`` are the version's own. They and the bare version come back unchanged for the platform's
    catalog, for a bundle that is no MCP server, for a server the organization does not run at that version, and
    for one whose effective list is the version's whole list.
    """
    from motet.core.bundles.mcp_installs import installed_package
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, normalize_tenant_id
    from motet.core.tools.catalog_publisher import mcp_descriptors_from_listed_tools

    tenant = normalize_tenant_id(tenant_id)
    prefix = tool_prefix(server_id)
    if not tenant or tenant == PLATFORM_TENANT_ID or not any(
            str(d.get("name") or "").startswith(prefix) for d in descriptors):
        return descriptors, bundle_version
    found = installed_package(redis_client, tenant, server_id)
    if found is None:
        return descriptors, bundle_version
    entry, _catalog = found
    config = dict(entry.get("config") or {})
    if str(config.get("bundle_version") or "") != bundle_version:
        return descriptors, bundle_version
    tools, from_view = effective_tools(tenant, server_id, entry)
    if not from_view and not entry.get("tools_off"):
        return descriptors, bundle_version
    presentation = config.get("presentation")
    own = mcp_descriptors_from_listed_tools(server_id, tools,
                                            presentation_config=presentation if isinstance(presentation, dict) else None)
    others = [d for d in descriptors if not str(d.get("name") or "").startswith(prefix)]
    logger.info("mcp_discovery_tenant_entries", tenant_id=tenant, server_id=server_id, bundle_version=bundle_version,
                tools=len(own), from_view=from_view, tools_off=len(entry.get("tools_off") or []))
    return others + own, entries_marker(bundle_version, own)


def sync_server(redis_client: Any, tenant_id: str, server_id: str, *, writer: str = "tools_changed",
                wait_seconds: float = SYNC_LOCK_WAIT_SECONDS) -> str:
    """Write ``server_id``'s source in ``tenant_id``'s catalog again from the records; what was done.

    ``bundle_discovery``'s outcome (``published`` when the entries changed, ``present`` when they were already
    these, ``busy``, ``failed``, ``superseded``), or ``not_installed``. After a ``published`` the organization's
    workers are told to adopt the catalog.
    """
    from motet.core.bundles import bundle_discovery
    from motet.core.bundles.bundle_converge import _notify
    from motet.core.bundles.catalog_descriptors import version_descriptors
    from motet.core.bundles.mcp_installs import installed_package

    found = installed_package(redis_client, tenant_id, server_id)
    if found is None:
        return NOT_INSTALLED
    entry, catalog = found
    bundle_version = str((entry.get("config") or {}).get("bundle_version") or "")
    # An mcp bundle is its manifest and server.yaml: its descriptors come from the catalog alone.
    descriptors = version_descriptors(server_id, catalog, {})
    outcome = bundle_discovery.publish_version(redis_client, tenant_id, server_id, bundle_version, descriptors,
                                               wait_seconds=wait_seconds, writer=writer)
    if outcome == bundle_discovery.PUBLISHED:
        _notify(redis_client, [tenant_id], bundle_id=server_id, reason="discovery")
    logger.info("mcp_discovery_synced", tenant_id=tenant_id, server_id=server_id, bundle_version=bundle_version,
                outcome=outcome, writer=writer)
    return outcome


__all__ = ["NOT_INSTALLED", "SYNC_LOCK_WAIT_SECONDS", "effective_tools", "entries_marker", "sync_server",
           "tenant_entries", "tool_prefix"]
