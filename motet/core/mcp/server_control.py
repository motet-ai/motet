"""
Motet - MCP server control and status

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    What an operator's disable, enable and restart of an MCP server mean,
    and what Manage and the health check show for one. A tenant's disabled
    servers are a set in its own Valkey (``{tenant}:mcp:disabled``). A
    disabled server is left out of the tenant's installed servers
    (``bundles.mcp_installs``), so workers drop its tools, the platform's
    sweep discards its seats, and a new seat for it is refused
    (``refuse_disabled``). Enabling it puts it back and tells the tenant's
    running workers.

    ``end_seats`` records the moment a server's running seats stopped
    being wanted (a restart, a disable, a credential every caller shares
    was replaced, its seat class changed): the platform's sweep
    (``distributed.tenant_idle.sweep_stream_link_seats``) discards the
    seats started before it, and the next call starts a new one.

    ``server_statuses`` is one ``MCPServiceStatus`` per server: read from
    the installed servers, the disabled set, the seat registry, the
    instances that did not start (``mcp.start_failures``) and the people
    whose sign-in stopped working (``security.connection_health``).

    ``signals_channel`` is the tenant's channel its running workers hear
    ``service_ready:{id}`` and ``service_removed:{id}`` on
    (``{tenant}:mcp:signals``); ``bundles.mcp_installs.announce_installed``
    publishes there.

Dependencies:
    - motet.core.distributed.redis_manager: the tenant's Valkey
    - motet.core.distributed.seats.registry: the server's running seats
    - motet.core.bundles.mcp_installs: the installed servers and the signal to running workers

Usage:
    from motet.core.mcp import server_control

    server_control.set_disabled("acme", "weather", True)    # drops its tools and ends its seats
    server_control.disabled_servers("acme")                 # {"weather"}
    server_control.set_disabled("acme", "weather", False)
    server_control.end_seats("acme", "weather")             # a restart
    server_control.server_statuses("acme")                  # [MCPServiceStatus(...), ...]

Notes:
    - ``set_disabled`` rewrites the tenant's installed servers at once; a
      tenant whose Valkey sleeps is rewritten by the platform's next pass
      after it wakes, from the same set.
    - Only the platform and the API write here; a worker reads the
      installed servers, and the set only to say why a call cannot run.
    - ``server_statuses`` answers nothing for a tenant whose Valkey sleeps.
    - The seats-end moment is kept for a day (``SEATS_END_TTL_SECONDS``) at
      ``{tenant}:mcp:seats_end:{service}``.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Set

import structlog
from pydantic import BaseModel, Field

logger = structlog.get_logger(__name__)

_CLIENT_ID = "mcp_server_control"
# The moment a server's seats were last told to end is kept this long.
SEATS_END_TTL_SECONDS = 86400


class MCPServiceStatus(BaseModel):
    """Operator-visible state of one MCP server an organization installed or disabled (no secrets)."""

    service_id: str = Field(..., description="The MCP server's id", json_schema_extra={"example": "weather"})
    status: str = Field(
        ...,
        description="running | not_started | failed | disabled. failed: no instance runs and the last start did not succeed",
        json_schema_extra={"example": "running"},
    )
    healthy: bool = Field(..., description="False for a disabled server and for one that failed to start",
                          json_schema_extra={"example": True})
    transport: str = Field(
        default="stdio", description="stdio | http | remote (a server the organization added by URL)",
        json_schema_extra={"example": "stdio"})
    visibility: Optional[str] = Field(default=None, description="Who shares one instance of the server",
                                      json_schema_extra={"example": "project"})
    lifecycle_duration: Optional[str] = Field(default=None, description="How long an instance lives",
                                              json_schema_extra={"example": "permanent"})
    state_model: Optional[str] = Field(default=None, description="Whether an instance keeps state between calls",
                                       json_schema_extra={"example": "stateless"})
    auth_type: str = Field(default="none", description="none | oauth2 | api_key | service_account",
                           json_schema_extra={"example": "none"})
    instance_count: int = Field(default=0, description="The server's running seats",
                                json_schema_extra={"example": 1})
    instance_ids: List[str] = Field(default_factory=list, description="The ids of the server's running seats")
    last_error: Optional[str] = Field(
        default=None, description="Why the newest instance that did not start failed; no traceback")
    last_failed_at: Optional[float] = Field(default=None, description="Unix time an instance last did not start")
    failed_instances: int = Field(default=0, description="Instances whose last start did not succeed",
                                  json_schema_extra={"example": 0})
    needs_sign_in: int = Field(default=0, description="People whose sign-in to this server stopped working",
                               json_schema_extra={"example": 0})
    last_ready_at: Optional[float] = Field(default=None, description="Unix time the server last became ready")
    last_removed_at: Optional[float] = Field(default=None, description="Unix time the server was last removed")
    tool_names: List[str] = Field(
        default_factory=list,
        description="The tool names the installed version's publish stored",
    )
    updated_at: float = Field(..., description="Unix time this record was read")
    disabled: bool = Field(default=False, description="True when the organization's operator disabled the server")


class ServerDisabled(RuntimeError):
    """A seat was asked for a server its tenant's operator has disabled."""


def disabled_key(tenant_id: str) -> str:
    """The set of a tenant's disabled MCP servers, in its own Valkey."""
    return f"{tenant_id}:mcp:disabled"


def signals_channel(tenant_id: str) -> str:
    """The channel a tenant's running workers hear its servers' ``service_ready`` and ``service_removed`` on."""
    return f"{tenant_id}:mcp:signals"


def seats_end_key(tenant_id: str, service_id: str) -> str:
    """Where the moment a server's seats were last told to end is kept, in the tenant's working set."""
    return f"{tenant_id}:mcp:seats_end:{service_id}"


def seats_ended_at(tenant_id: str, service_id: str, *, redis_client: Any = None) -> float:
    """When ``service_id``'s seats were last told to end (a restart, a disable); 0.0 when never."""
    raw = _client(redis_client).get(seats_end_key(tenant_id, service_id))
    try:
        return float(raw.decode() if isinstance(raw, bytes) else raw) if raw else 0.0
    except (TypeError, ValueError):
        return 0.0


def _client(redis_client: Any = None) -> Any:
    if redis_client is not None:
        return redis_client
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client(_CLIENT_ID)


def disabled_servers(tenant_id: Optional[str], *, redis_client: Any = None) -> Set[str]:
    """The server ids ``tenant_id``'s operator has disabled (empty for no tenant)."""
    if not tenant_id:
        return set()
    raw = _client(redis_client).smembers(disabled_key(tenant_id)) or set()
    return {(m.decode() if isinstance(m, bytes) else str(m)) for m in raw}


def refuse_disabled(tenant_id: str, service_id: str, *, redis_client: Any = None) -> None:
    """Raise ``ServerDisabled`` when ``service_id`` is disabled for ``tenant_id``."""
    if service_id in disabled_servers(tenant_id, redis_client=redis_client):
        raise ServerDisabled(f"MCP server {service_id} is disabled for this organization")


def end_seats(tenant_id: str, service_id: str, *, at: Optional[float] = None, redis_client: Any = None) -> float:
    """Record that ``service_id``'s running seats are no longer wanted; the moment recorded."""
    moment = float(at if at is not None else time.time())
    _client(redis_client).set(seats_end_key(tenant_id, service_id), str(moment), ex=SEATS_END_TTL_SECONDS)
    # A restart, a disable or a new version: what did not start before says nothing about what starts next.
    from motet.core.mcp.start_failures import clear_failed_start

    clear_failed_start(tenant_id, service_id, redis_client=redis_client)
    logger.info("mcp_server_seats_ended", tenant_id=tenant_id, service_id=service_id)
    return moment


def set_disabled(tenant_id: str, service_id: str, disabled: bool, *, redis_client: Any = None) -> bool:
    """Disable or enable ``service_id`` for ``tenant_id``; True when that changed anything.

    The tenant's installed servers are rewritten and its running workers
    told, and a disable ends the server's seats.
    """
    from motet.core.bundles import mcp_installs

    client = _client(redis_client)
    key = disabled_key(tenant_id)
    changed = bool(client.sadd(key, service_id) if disabled else client.srem(key, service_id))
    if disabled:
        end_seats(tenant_id, service_id, redis_client=client)
    added, removed = mcp_installs.installed_changes(client, tenant_id)
    mcp_installs.announce_installed(tenant_id, added, removed)
    logger.info("mcp_server_disabled" if disabled else "mcp_server_enabled", tenant_id=tenant_id,
                service_id=service_id, changed=changed)
    return changed


def server_statuses(tenant_id: str, *, redis_client: Any = None) -> List[MCPServiceStatus]:
    """One status record per MCP server ``tenant_id`` has installed or disabled.

    ``running`` while at least one of the server's seats runs and serves
    (a seat whose server did not start does not count); else
    ``failed`` when an instance's last start did not succeed
    (``start_failures``), ``not_started`` otherwise (its seat starts on the
    first call); or ``disabled``. A running server still reports the
    instances that did not start (``failed_instances``, ``last_error``).
    ``needs_sign_in`` counts the people whose entry the server uses as each
    caller (``vault_mcp_integration.person_entry``: its ``auth.entry``, a
    remote server's sign-in ``org_<server>``, or an ``oauth2`` server's own
    id) is marked for reconnect (``connection_health``). The instances are the server's running
    seats, read from the seat registry; the tools are the list its publish
    stored.
    """
    from motet.core.mcp.start_failures import failed_starts
    from motet.core.security.connection_health import needs_reconnect
    from motet.core.bundles.mcp_installs import installed_mcp_services
    from motet.core.distributed.seats.registry import STATE_RUNNING, get_seat_registry
    from motet.core.distributed.seats.roles import MCP_SERVER
    from motet.core.distributed.tenant_valkey_sleep import skipped_asleep
    from motet.core.mcp.remote_servers import is_remote, remote_auth_config
    from motet.core.security.vault_mcp_integration import person_entry

    try:
        installed = installed_mcp_services(tenant_id, fresh=True)
        disabled = disabled_servers(tenant_id, redis_client=redis_client)
    except Exception as exc:
        # A tenant whose Valkey sleeps runs nothing and is never woken to be asked.
        if skipped_asleep(exc, what="mcp_server_statuses", tenant_id=tenant_id):
            return []
        raise
    now = time.time()
    seats: Dict[str, List[str]] = {}
    instances: Dict[str, str] = {}  # a running seat's id -> the instance it serves
    for record in get_seat_registry().list(tenant_id=tenant_id, role=MCP_SERVER.name, state=STATE_RUNNING):
        seats.setdefault(str(record.service_id), []).append(str(record.seat_id))
        instances[str(record.seat_id)] = str(getattr(record, "instance_key", "") or "")
    failures = failed_starts(tenant_id, sorted(installed), redis_client=redis_client)
    people: Dict[str, Set[str]] = {}
    for marked in needs_reconnect(tenant_id):
        people.setdefault(str(marked["server_id"]), set()).add(str(marked["principal_id"]))
    rows: List[MCPServiceStatus] = []
    for service_id, entry in sorted(installed.items()):
        config = dict(entry.get("config") or {})
        running = sorted(seats.get(service_id, []))
        auth: Dict[str, Any] = config["auth"] if isinstance(config.get("auth"), dict) else {}
        runs_with: Dict[str, Any] = (remote_auth_config(service_id, config) or {}) if is_remote(config) else auth
        asks_for = person_entry(service_id, runs_with) or service_id
        failed = failures.get(service_id) or []
        # A seat can run while the server in it did not start: such a seat serves nothing.
        did_not_start = {row["instance_key"] for row in failed}
        serving = [seat for seat in running if instances.get(seat, "") not in did_not_start]
        rows.append(MCPServiceStatus(
            service_id=service_id, status="running" if serving else ("failed" if failed else "not_started"),
            healthy=bool(serving) or not failed,
            last_error=failed[0]["error"] if failed else None,
            last_failed_at=failed[0]["at"] if failed else None, failed_instances=len(failed),
            needs_sign_in=len(people.get(asks_for, ())), transport="remote" if is_remote(config) else str(config.get("transport") or "stdio"),
            visibility=config.get("visibility"), lifecycle_duration=config.get("lifecycle_duration"),
            state_model=config.get("state_model"), auth_type=str(auth.get("type") or "none"),
            instance_count=len(running), instance_ids=running,
            tool_names=[str(t.get("name")) for t in entry.get("tools") or [] if t.get("name")], updated_at=now))
    for service_id in sorted(disabled):
        rows.append(MCPServiceStatus(service_id=service_id, status="disabled", healthy=False, disabled=True,
                                     updated_at=now))
    return rows


__all__ = ["MCPServiceStatus", "SEATS_END_TTL_SECONDS", "ServerDisabled", "disabled_key", "disabled_servers",
           "end_seats", "refuse_disabled", "seats_end_key", "seats_ended_at", "server_statuses", "set_disabled",
           "signals_channel"]
