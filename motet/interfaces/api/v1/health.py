"""
Motet - Health API: is it working for an organization's people

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    ``GET /api/v1/health`` answers an organization admin's "is everything
    OK?" in their terms, for Manage's Home: how its agents are answering
    (turns, failures, median reply), its runs in the window and why the
    failed ones failed, how often an agent could not start, and how many
    approval requests wait, and what the admin can act on now (people who
    must reconnect a service, MCP servers whose tools changed since
    review, bundles
    that failed to start, seats refused at the organization's seat budget
    this week, packages whose seats ran out of memory or came near their
    class this week). ``GET /api/v1/health/agents``
    gives each agent's numbers for a longer window (Manage's Agents);
    ``GET /api/v1/health/connections`` lists who must reconnect what.

    Metadata only, from the command audit record and the approvals
    record: nothing about seats, hosts or workers, and no command data.

Dependencies:
    - motet.core.audit.health: agent stats and the run summary
    - motet.core.oversight.approvals: the waiting count
    - motet.core.security.connection_health: connections to reconnect
    - motet.core.mcp.server_control, motet.core.bundles: servers
      and bundles that need the admin (organization views, no machines)
    - motet.core.mcp.tenant_server_admin: remote servers' tool change reports
    - ..shared.auth / ..shared.scope: the caller and the organization

Usage:
    GET /api/v1/health                      # the caller's organization, last 24 hours
    GET /api/v1/health?tenant_id=acme       # a platform admin, one organization
    GET /api/v1/health/agents?hours=168     # each agent over 7 days

Notes:
    - The organization's admin reads its own; a platform admin names one
      (its read is put on the audit record). Anyone else is refused.
    - A platform admin on "All organizations" is asked to pick one: the
      numbers are an organization's.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ....core.types import Principal
from ..shared.auth import get_authenticated_principal
from ..shared.models import PrincipalLabel
from ..shared.principals import resolve_principals
from ..shared.scope import ManageAppScope, get_manage_app_scope, organization_admin

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/health", tags=["health"])

DEFAULT_HOURS = 24
MAX_HOURS = 24 * 30


class AgentHealth(BaseModel):
    """One agent's turns in the window."""

    agent_id: str = Field(..., description="The agent", json_schema_extra={"example": "core.default"})
    turns: int = Field(..., description="Turns it ran in the window", json_schema_extra={"example": 42})
    failed: int = Field(..., description="Turns that ended failed", json_schema_extra={"example": 1})
    median_reply_seconds: Optional[float] = Field(
        None, description="Median time from a turn's start to its reply, over turns that completed (a turn that "
                          "waited for an approval counts the wait); null when none completed",
        json_schema_extra={"example": 3.2})


class AgentsHealth(BaseModel):
    """The organization's agents and their turns in the window."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    since: datetime = Field(..., description="Start of the window")
    agents: List[AgentHealth] = Field(default_factory=list, description="Each agent with turns, busiest first")


class RunsHealth(BaseModel):
    """The organization's runs in the window: tasks started by people's work."""

    total: int = Field(..., description="Runs started in the window (agent turns, workflows, direct tool calls, "
                                        "event handlers, file indexing, bundle commands)",
                       json_schema_extra={"example": 120})
    failed: int = Field(..., description="Runs that ended failed", json_schema_extra={"example": 3})
    by_cause: Dict[str, int] = Field(
        ..., description="Failed runs by what failed first in them: agents (a turn, a model call or an agent "
                         "start), tools (a tool, MCP server or bundle), files (reading or indexing a file), "
                         "handlers (an event handler) or other",
        json_schema_extra={"example": {"agents": 1, "tools": 2, "files": 0, "handlers": 0, "other": 0}})
    starts: int = Field(..., description="Times an agent or its tools had to be started", json_schema_extra={"example": 30})
    start_failures: int = Field(..., description="Starts that failed (an agent could not start)",
                                json_schema_extra={"example": 0})


class Attention(BaseModel):
    """Something the organization's admin can act on."""

    kind: str = Field(..., description="connection (people must reconnect a service), mcp_server (a server that "
                                       "failed to start, or lists tools that changed since review), "
                                       "bundle (a bundle that failed to start), seat_budget (seats refused at the "
                                       "organization's seat budget this week) or package_size (a package whose seats "
                                       "ran out of memory or came near their class's this week)",
                      json_schema_extra={"example": "connection"})
    name: str = Field(..., description="The service, server, bundle or package; empty for seat_budget",
                      json_schema_extra={"example": "github"})
    state: str = Field(..., description="needs_reconnect, failed, tool_changes, refused, out_of_memory, "
                                        "near_limit", json_schema_extra={"example": "needs_reconnect"})
    count: int = Field(default=1, description="People who must reconnect (connections), tools that changed "
                                              "(tool_changes), seats refused (seat_budget), runs killed for memory "
                                              "(package_size); 1 otherwise",
                       json_schema_extra={"example": 2})
    detail: str = Field(default="", description="A short reason when there is one (a server's last error, a bundle's start "
                                        "failure, the kinds of tool change)", json_schema_extra={"example": ""})


class Connection(BaseModel):
    """A person's connection to a service that needs them to sign in to it again."""

    server_id: str = Field(..., description="The service", json_schema_extra={"example": "github"})
    project_id: str = Field(..., description="The project the connection belongs to", json_schema_extra={"example": "default"})
    principal_id: str = Field(..., description="The person", json_schema_extra={"example": "ada"})
    since: float = Field(..., description="Unix time it first failed", json_schema_extra={"example": 1793140000.0})
    reason: str = Field(..., description="refresh_refused (the provider refused to renew it) or validation_failed "
                                         "(it no longer works)", json_schema_extra={"example": "refresh_refused"})


class Connections(BaseModel):
    """The organization's connections that need reconnecting, and the people's names."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    connections: List[Connection] = Field(default_factory=list, description="Oldest first")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict, description="Names for the people listed")


class Health(BaseModel):
    """An organization's health in the window, for Manage's Home."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    since: datetime = Field(..., description="Start of the window")
    agents: List[AgentHealth] = Field(default_factory=list, description="Each agent with turns, busiest first")
    runs: RunsHealth = Field(..., description="Runs and failed runs by cause")
    approvals_waiting: int = Field(..., description="Approval requests waiting for a decision",
                                   json_schema_extra={"example": 2})
    attention: List[Attention] = Field(default_factory=list, description="What the admin can act on now")


def _organization(principal: Principal, scope: ManageAppScope, *, audit: bool = True) -> Tuple[str, bool]:
    """(organization, platform admin): an admin of it, or a platform admin who named one.

    ``audit``: the read needs the audit record, so this API process must be able to read it.
    """
    from ....core.audit.reader import read_database_url

    tenant_id, platform_admin = organization_admin(principal, scope)
    if audit and not read_database_url():
        raise HTTPException(status_code=503, detail="The audit record is not readable from this API process")
    return tenant_id, platform_admin


def _since(hours: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def _noted(principal: Principal, tenant_id: str, platform_admin: bool) -> None:
    """A platform admin's read of another organization goes on the audit record."""
    from ....core.audit.reader import note_cross_tenant_read

    note_cross_tenant_read(principal.id, principal.tenant_id, tenant_id, platform_admin=platform_admin,
                           command_type="api.health_read")


def _attention(tenant_id: str) -> List[Attention]:
    """Connections to reconnect, MCP servers that list tools that changed since
    review, bundles that failed to start, seats refused at the seat budget, packages that need a larger class."""
    from ....core.bundles.bundle_registry_ops import _list_all_bundles
    from ....core.bundles.registry_views import BUNDLE_FAILED, bundle_state, worker_states
    from ....core.distributed.redis_manager import get_sync_redis_client
    from ....core.security.connection_health import needs_reconnect
    from ....core.mcp.tenant_server_admin import tenant_servers
    from .mcp import organization_statuses, short_error

    items: List[Attention] = []
    from ....core.security.lockbox_services import is_organization_id, own_server

    people: Dict[str, set] = {}
    for entry in needs_reconnect(tenant_id):
        # A remote server's sign-in (org_<server>) is named by its server, as the admin added it.
        name = str(entry["server_id"])
        if is_organization_id(name):
            name = own_server(name, tenant_id) or name
        people.setdefault(name, set()).add(entry["principal_id"])
    items += [Attention(kind="connection", name=server, state="needs_reconnect", count=len(who))
              for server, who in sorted(people.items())]
    # A server none of whose instances runs and whose last start did not succeed. (People who must sign in
    # again are the connection items above.)
    for rec in organization_statuses(tenant_id):
        if rec.status == "failed" and not rec.disabled:
            items.append(Attention(kind="mcp_server", name=rec.service_id, state=rec.status,
                                   detail=short_error(rec.last_error)))
    for server in tenant_servers(tenant_id):
        changes = server.get("changes") or {}
        if changes:
            items.append(Attention(kind="mcp_server", name=server["server_id"], state="tool_changes",
                                   count=len({n for names in changes.values() for n in names}),
                                   detail=", ".join(f"{len(v)} {k.replace('_', ' ')}" for k, v in sorted(changes.items()))))
    redis = get_sync_redis_client()
    installs = _list_all_bundles(redis, tenant_id=tenant_id)
    states = worker_states(redis, [str(b.get("bundle_id") or "") for b in installs], tenant_id)
    for bundle in installs:
        bundle_id = str(bundle.get("bundle_id") or "")
        rollup = bundle_state(states[bundle_id], str(bundle.get("bundle_version") or ""))
        if rollup["state"] == BUNDLE_FAILED:
            items.append(Attention(kind="bundle", name=bundle_id, state=BUNDLE_FAILED, detail=rollup["state_error"]))
    return items + _seat_attention(tenant_id)


def _seat_attention(tenant_id: str) -> List[Attention]:
    """This week's refusals at the seat budget, and packages whose seats ran out of memory or came near their class.

    Never fails the health read: a part that cannot be read is logged and left out.
    """
    import time as _time

    from ....core.bundles.seat_settings import size_suggestion
    from ....core.distributed.seats.roles import VALKEY_DEFAULT_CLASS
    from ....core.distributed.seats.seat_budget import recent_refusals

    items: List[Attention] = []
    try:
        refused = recent_refusals(tenant_id, since=_time.time() - 7 * 86400, limit=500)
        if refused:
            last = refused[0]
            what = f" for {last['what']}" if last.get("what") else ""
            grown = (f"; its Valkey has grown to {last['valkey_class']}"
                     if last.get("valkey_class") not in ("", VALKEY_DEFAULT_CLASS) else "")
            items.append(Attention(kind="seat_budget", name="", state="refused", count=len(refused),
                                   detail=f"last: {last['role'].replace('_', ' ')}{what}{grown}"))
    except Exception as exc:
        logger.warning("health_seat_refusals_unread", tenant_id=tenant_id, error=str(exc), error_type=type(exc).__name__)
    try:
        from ....core.cost import get_cost_tracking_service

        start = (datetime.now(timezone.utc) - timedelta(days=6)).strftime("%Y-%m-%d")
        for row in get_cost_tracking_service().get_seat_packages(tenant_id, start, 7):
            hint = size_suggestion(row["role"], row["size_class"], row.get("peak_mib"), int(row.get("oom_kills") or 0))
            if hint is None:
                continue
            used = f"uses {hint['percent']}% of {hint['size_class']} at peak" if hint["percent"] is not None else ""
            raise_to = f"raise it to {hint['raise_to']}" if hint["raise_to"] else "it is at the largest class"
            items.append(Attention(kind="package_size", name=row["package"], state=hint["reason"],
                                   count=max(1, hint["oom_kills"]),
                                   detail="; ".join(p for p in (used, raise_to) if p)))
    except Exception as exc:
        logger.warning("health_package_sizes_unread", tenant_id=tenant_id, error=str(exc), error_type=type(exc).__name__)
    return items


async def _waiting(tenant_id: str) -> int:
    from ....core.oversight.approvals import get_approval_record

    return await asyncio.to_thread(get_approval_record().count_pending, tenant_id)


@router.get(
    "",
    response_model=Health,
    summary="An organization's health",
    description=(
        "How the organization's agents are answering and its runs are going in the window (24 hours unless "
        "hours is given): each agent's turns, failures and median reply; runs, failed runs by cause and agents "
        "that could not start; approval requests waiting. Metadata only. The organization's admin reads its own; "
        "a platform admin names one."
    ),
    responses={
        200: {"description": "The organization's health"},
        400: {"description": "No organization chosen (a platform admin on all organizations)"},
        401: {"description": "Unauthorized"},
        403: {"description": "Not an admin of the organization"},
        503: {"description": "The audit record could not be read"},
    },
)
async def get_health(
    hours: int = Query(DEFAULT_HOURS, ge=1, le=MAX_HOURS, description="The window, in hours"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> Health:
    """The organization's agents, runs and waiting approvals in the window."""
    from ....core.audit.health import organization_health

    tenant_id, platform_admin = _organization(principal, scope)
    since = _since(hours)
    try:
        (agents, runs), waiting, attention = await asyncio.gather(
            asyncio.to_thread(organization_health, tenant_id, since, admin=platform_admin),
            _waiting(tenant_id),
            asyncio.to_thread(_attention, tenant_id),
        )
    except Exception as exc:
        logger.error("health_read_failed", tenant_id=tenant_id, error=str(exc), error_type=type(exc).__name__,
                     exc_info=True)
        raise HTTPException(status_code=503, detail="The organization's health could not be read")
    _noted(principal, tenant_id, platform_admin)
    return Health(tenant_id=tenant_id, since=since, agents=[AgentHealth(**a) for a in agents],
                  runs=RunsHealth(**runs), approvals_waiting=waiting, attention=attention)


@router.get(
    "/agents",
    response_model=AgentsHealth,
    summary="Each agent's turns",
    description=(
        "Each of the organization's agents with its turns, failures and median reply over the window (7 days "
        "unless hours is given). Metadata only. The organization's admin reads its own; a platform admin names one."
    ),
    responses={
        200: {"description": "The organization's agents"},
        400: {"description": "No organization chosen (a platform admin on all organizations)"},
        401: {"description": "Unauthorized"},
        403: {"description": "Not an admin of the organization"},
        503: {"description": "The audit record could not be read"},
    },
)
async def get_agents_health(
    hours: int = Query(24 * 7, ge=1, le=MAX_HOURS, description="The window, in hours"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> AgentsHealth:
    """Each agent's turns, failures and median reply in the window."""
    from ....core.audit.health import agent_stats

    tenant_id, platform_admin = _organization(principal, scope)
    since = _since(hours)
    try:
        agents = await asyncio.to_thread(agent_stats, tenant_id, since, admin=platform_admin)
    except Exception as exc:
        logger.error("health_agents_read_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The organization's agents could not be read")
    _noted(principal, tenant_id, platform_admin)
    return AgentsHealth(tenant_id=tenant_id, since=since, agents=[AgentHealth(**a) for a in agents])


@router.get(
    "/connections",
    response_model=Connections,
    summary="Connections that need reconnecting",
    description=(
        "The organization's people whose connection to a service (GitHub, Google, ...) no longer works and who "
        "must sign in to it again: the service, the project, the person, since when and why. Never a token. The "
        "organization's admin reads its own; a platform admin names one."
    ),
    responses={
        200: {"description": "The connections that need reconnecting"},
        400: {"description": "No organization chosen (a platform admin on all organizations)"},
        401: {"description": "Unauthorized"},
        403: {"description": "Not an admin of the organization"},
    },
)
async def get_connections(
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> Connections:
    """The organization's connections that need reconnecting, oldest first."""
    from ....core.security.connection_health import needs_reconnect

    tenant_id, platform_admin = _organization(principal, scope, audit=False)
    try:
        entries = await asyncio.to_thread(needs_reconnect, tenant_id)
    except Exception as exc:
        logger.error("health_connections_read_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The organization's connections could not be read")
    _noted(principal, tenant_id, platform_admin)
    names = await resolve_principals([tenant_id], [e["principal_id"] for e in entries])
    return Connections(tenant_id=tenant_id, connections=[Connection(**e) for e in entries], principals=names)


__all__ = ["router"]
