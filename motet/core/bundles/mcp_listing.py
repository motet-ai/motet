"""
Motet - mcp Bundle Tool Lists at Publish

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    An mcp bundle version's tool list is taken once, when it is published,
    and stored with the version: every tenant that installs the version
    reads the same list, and nothing lists it again.

    The listing runs in the publisher's listing tenant: the operator
    tenant for the platform's publishes (``listing_tenant``), a tenant's
    own for its servers. ``list_version_tools`` (on the platform worker)
    ensures an MCP server seat for the version's discovery instance there,
    sends it a ``spawn`` over its stream link
    (``motet.core.mcp.stream_link``), pages through ``tools/list`` and
    discards the seat. A server that does not start, lists no tools or
    does not answer in time fails the publish.

    The stored list (``catalog["server_tools"]``) is
    ``{"tools": [...], "version": "<bundle version>:<image digest>:<format>",
    "listed_by": "seat:<seat id>"}``: the version names what was listed, so a
    stored version published again keeps its list (``stored_list_current``).

Dependencies:
    - motet.core.distributed.seats.tenant: the listing seat's ensure and discard
    - motet.core.distributed.seats.registry: the hold that keeps the listing tenant awake while it lists
    - motet.core.mcp.stream_link_client: the link the listing is asked over
    - motet.core.mcp.tool_lists: TOOL_LIST_FORMAT, what a stored list keeps
    - motet.core.utils.async_helpers: the listing runs off the command portal's loop

Usage:
    from motet.core.bundles.mcp_listing import list_version_tools, stored_list_current

    if not stored_list_current(catalog, bundle_version):
        catalog["server_tools"] = list_version_tools(bundle_id="weather", bundle_version=v,
                                                     server=catalog["server"], publisher="platform")

Notes:
    - ``MOTET_MCP_PUBLISH_LIST_TIMEOUT_SECONDS`` (default 300) bounds the
      server's start and its listing; the seat's start has its own timeout.
    - The listing holds the listing tenant (``SeatRegistry.hold_tenant``)
      from the seat's start to the answer, so the idle release does not
      put the tenant away mid-listing; the hold lapses on its own if the
      publish dies.
    - The discovery instance gets the discovery placeholder for a server
      that needs a token, no vault read, and a project of its own.
    - A server that runs in no seat (reached only by a URL, with nothing
      to start) is refused before a seat is started.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Dict, List, Optional

import structlog

from motet.core.utils.env import env_int

logger = structlog.get_logger(__name__)

ENV_LIST_TIMEOUT = "MOTET_MCP_PUBLISH_LIST_TIMEOUT_SECONDS"
DEFAULT_LIST_TIMEOUT_SECONDS = 300
# The listing tenant's hold outlasts the listing by the seat's start.
_HOLD_MARGIN_SECONDS = 120


class VersionListingError(RuntimeError):
    """The version could not be listed: why, for the publish's refusal."""


def listing_tenant(publisher: str) -> str:
    """Where a version is listed: the operator tenant for the platform's publishes, else the publisher's own."""
    from motet.core.distributed.tenant_keys import OPERATOR_TENANT_ID, is_platform_tenant_id, normalize_tenant_id

    return OPERATOR_TENANT_ID if is_platform_tenant_id(publisher) else normalize_tenant_id(publisher)


def image_digest(image_ref: str) -> str:
    """The ``sha256:...`` of a pinned ref, or ""."""
    _, sep, digest = str(image_ref or "").partition("@")
    return digest if sep and digest.startswith("sha256:") else ""


def list_version_key(bundle_version: str, image_ref: str) -> str:
    """What a stored list was taken of: the version, its image digest and what Motet keeps of each tool."""
    from motet.core.mcp.tool_lists import TOOL_LIST_FORMAT

    return f"{bundle_version}:{image_digest(image_ref)}:{TOOL_LIST_FORMAT}"


def stored_list_current(catalog: Optional[Dict[str, Any]], bundle_version: str) -> bool:
    """Whether the catalog already holds the list of this version's pinned image (a stored version published again)."""
    found = (catalog or {}).get("server_tools")
    stored: Dict[str, Any] = found if isinstance(found, dict) else {}
    image = str(((catalog or {}).get("server") or {}).get("exec_image") or "")
    return bool(stored.get("tools")) and stored.get("version") == list_version_key(bundle_version, image)


def _list_over_stream_link(*, bundle_id: str, bundle_version: str, server: Dict[str, Any], publisher: str,
                           tenant: str) -> Dict[str, Any]:
    """List one version: a seat of its own in the listing tenant, asked over its stream link.

    The platform worker ensures an MCP server seat for a discovery instance
    of the version (the discovery placeholder for a server that needs a
    token, no vault read, a project of its own), sends its ``spawn``,
    pages through ``tools/list`` and discards the seat. Raises
    ``VersionListingError`` when the server cannot run in a seat, its seat
    does not start, or it does not list.
    """
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.seats.tenant import discard_mcp_server_seat, ensure_mcp_server_seat
    from motet.core.distributed.tenant_valkey_sleep import wake_cause, wake_if_asleep
    from motet.core.mcp.server_config import (
        MCPInstanceConfig, apply_stdio_discovery_bearer_placeholder, normalize_server_config_dict,
    )
    from motet.core.mcp.protocol import (
        MCP_DISCOVERY_CONVERSATION_ID, MCP_DISCOVERY_PRINCIPAL_ID, MCP_DISCOVERY_SESSION_ID, MCP_DISCOVERY_TASK_ID,
        MCP_DISCOVERY_TENANT_ID, Visibility, generate_instance_key,
    )
    from motet.core.mcp.stream_link import LinkSpawn, forget_link_key
    from motet.core.mcp.stream_link_client import StreamLink, StreamLinkError, _resolved_env, in_seat_http_url
    from motet.core.mcp.link_tool_view import list_pages
    from motet.core.mcp.tool_lists import tool_dicts
    from motet.core.utils.async_helpers import run_blocking_io

    image = str((server or {}).get("exec_image") or "")
    details = {"bundle_id": bundle_id, "bundle_version": bundle_version, "listing_tenant": tenant, "carrier": "stream_link"}
    started = time.monotonic()
    timeout_s = int(env_int(ENV_LIST_TIMEOUT, DEFAULT_LIST_TIMEOUT_SECONDS))
    config = {**dict(server or {}), "bundle_publisher": publisher, "bundle_version": bundle_version}
    config.pop("image_source", None)
    cfg = MCPInstanceConfig(**normalize_server_config_dict(bundle_id, config))
    try:
        http_url = in_seat_http_url(bundle_id, config)
    except StreamLinkError as e:
        logger.error("mcp_publish_listing_not_seatable", error=str(e), **details)
        raise VersionListingError(str(e)) from e
    env = _resolved_env(dict(cfg.env or {}))
    apply_stdio_discovery_bearer_placeholder(discovery_mode=True, service_id=bundle_id, service_config=cfg, env_vars=env)
    project = f"publish-{bundle_version[:16]}"
    instance_key = generate_instance_key(
        bundle_id, cfg.visibility, cfg.lifecycle_duration, project_id=project, tenant_id=MCP_DISCOVERY_TENANT_ID,
        principal_id=MCP_DISCOVERY_PRINCIPAL_ID if cfg.visibility == Visibility.USER else None,
        # A server that runs once per conversation, task or session lists under the discovery one.
        conversation_id=MCP_DISCOVERY_CONVERSATION_ID, task_id=MCP_DISCOVERY_TASK_ID,
        session_id=MCP_DISCOVERY_SESSION_ID,
    )
    seats = get_seat_registry()
    holder = f"mcp_listing:{uuid.uuid4()}"
    seats.hold_tenant(tenant, holder, ttl_seconds=timeout_s + _HOLD_MARGIN_SECONDS)
    seat_id = ""
    try:
        with wake_cause("mcp_publish_listing"):
            wake_if_asleep(tenant)  # the link's streams are in the listing tenant's own Valkey
        try:
            answer = ensure_mcp_server_seat(
                service_id=bundle_id, instance_key=instance_key, tenant_id=tenant,
                bundle_publisher=publisher, bundle_version=bundle_version, warm=False)
        except Exception as e:
            logger.error("mcp_publish_listing_seat_failed", error=str(e), exc_info=True, **details)
            raise VersionListingError(f"the listing seat could not be started: {e}") from e
        seat_id = str(answer.get("seat_id") or "")
        secret = str((answer.get("link") or {}).get("secret") or "")
        if not seat_id or not secret:
            raise VersionListingError("the listing seat's start answered no seat or no link secret")
        link = StreamLink(service_id=bundle_id, instance_key=instance_key, routing_prefix=seat_id, secret=secret,
                          tenant_id=tenant, project_id=project)

        def _list() -> List[Dict[str, Any]]:
            link.spawn(LinkSpawn(command=str(cfg.command), args=[str(arg) for arg in (cfg.args or [])],
                                 working_dir=cfg.working_dir, env=env, revision=bundle_version,
                                 http_url=http_url),
                       timeout_seconds=timeout_s)
            return tool_dicts(tool for page in list_pages(link) for tool in (page.get("tools") or []))

        try:
            tools = run_blocking_io(_list)
        except Exception as e:
            logger.error("mcp_publish_listing_failed", seconds=round(time.monotonic() - started, 2), error=str(e),
                         exc_info=True, **details)
            raise VersionListingError(f"the server did not list: {type(e).__name__}: {e}") from e
    finally:
        if seat_id:
            forget_link_key(seat_id)
            try:
                discard_mcp_server_seat(seat_id=seat_id, tenant_id=tenant, wait_seconds=30)
            except Exception as e:
                logger.error("mcp_publish_listing_seat_kept", seat_id=seat_id, error=str(e), exc_info=True, **details)
        seats.release_hold(tenant, holder)
    seconds = round(time.monotonic() - started, 2)
    if not tools:
        logger.error("mcp_publish_listing_empty", seconds=seconds, **details)
        raise VersionListingError("the server listed no tools")
    logger.info("mcp_publish_listed", seconds=seconds, tools=len(tools), **details)
    return {"tools": tools, "version": list_version_key(bundle_version, image), "listed_by": f"seat:{seat_id}"}


def list_version_tools(*, bundle_id: str, bundle_version: str, server: Dict[str, Any], publisher: str) -> Dict[str, Any]:
    """List one mcp bundle version in its publisher's listing tenant; the list to store with the version.

    Raises ``VersionListingError`` when the listing seat cannot be started,
    the server does not start or lists no tools, or no answer comes in time.
    """
    return _list_over_stream_link(bundle_id=bundle_id, bundle_version=bundle_version, server=server,
                                  publisher=publisher, tenant=listing_tenant(publisher))


__all__ = [
    "VersionListingError", "image_digest", "list_version_key", "list_version_tools", "listing_tenant",
    "stored_list_current",
]
