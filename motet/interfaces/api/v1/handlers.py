"""
Motet - Handlers API: a tenant's bundle event handlers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    The tenant's event handlers (each ``@motet.on`` function of each
    installed bundle) with their delivery state, and the admin's three
    verbs on them:

    GET   /api/v1/handlers                      every handler of the tenant, with counters and backlog
    GET   /api/v1/handlers/{id}                 one handler and its dead letter
    PATCH /api/v1/handlers/{id}                 pause or resume it ({"paused": true | false})
    POST  /api/v1/handlers/{id}/replay          put dead batches back on their project's queue (all, or batch_ids)

    The tenant is the Manage scope's (``tenant_id``); a tenant admin reads
    and changes their own tenant's, a platform admin any tenant's, one at a
    time. A handler's id is ``{bundle}:{handler}``.

Dependencies:
    - ....core.event_handlers: views, set_paused, replay
    - ..shared.auth / ..shared.scope: the caller and the Manage scope
    - ....core.distributed.redis_manager: the Valkey client the reads use

Usage:
    curl -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/v1/handlers?tenant_id=acme"
    curl -X PATCH -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
        -d '{"paused": true}' "http://localhost:8000/api/v1/handlers/shop:review?tenant_id=acme"
    curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
        -d '{}' "http://localhost:8000/api/v1/handlers/shop:review/replay?tenant_id=acme"

Notes:
    - A paused handler's events wait in its queue and are delivered
      when it resumes; a replayed batch gets a fresh set of tries.
    - The list names the handlers that left the tenant (``removed``) while
      their counters and dead letter are kept; they have no detail, pause or
      replay until their bundle brings them back.
    - Consumers: Manage's Handlers page and ``motet handlers``.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
import structlog

from ....core.types import Principal
from ..shared.auth import get_authenticated_principal, is_tenant_admin
from ..shared.scope import ManageAppScope, authorize_manage_app_scope, get_manage_app_scope

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/handlers", tags=["handlers"])



class Handler(BaseModel):
    """One handler: a bundle event handler's interest in event kinds for the tenant, and its delivery state."""

    id: str = Field(..., description="The handler id: {bundle}:{handler}", json_schema_extra={"example": "shop:review"})
    bundle_id: str = Field(..., description="The bundle that declares the handler", json_schema_extra={"example": "shop"})
    handler: str = Field(..., description="The handler's name", json_schema_extra={"example": "review"})
    kinds: List[str] = Field(default_factory=list, description="The event kinds it receives",
                             json_schema_extra={"example": ["core.tool_execution_completed"]})
    where: Dict[str, Any] = Field(default_factory=dict, description="Its field conditions",
                                  json_schema_extra={"example": {"tool_name": "mcp.github.*"}})
    batch: int = Field(..., description="The most events one call receives", json_schema_extra={"example": 20})
    window_seconds: float = Field(..., description="How long the oldest waiting event waits for a fuller batch",
                                  json_schema_extra={"example": 5})
    run_as: str = Field(..., description="The principal the handler runs as", json_schema_extra={"example": "shop/reviewer"})
    concurrency: int = Field(..., description="Batches that may be in flight at once", json_schema_extra={"example": 1})
    scope: str = Field(..., description="The bundle's observe scope: own or tenant", json_schema_extra={"example": "tenant"})
    event_model: str = Field(..., description="The SDK model its batches carry", json_schema_extra={"example": "CommandCompleted"})
    bundle_version: str = Field("", description="The installed package version")
    paused: bool = Field(..., description="Paused: its events wait in its queue", json_schema_extra={"example": False})
    paused_by: Optional[str] = Field(None, description="Who paused it")
    matched: int = Field(0, description="Events matched to it")
    delivered: int = Field(0, description="Events delivered to the handler")
    invocations: int = Field(0, description="Handler calls that succeeded")
    failed_tries: int = Field(0, description="Calls that failed (each try counts)")
    dead: int = Field(0, description="Batches that used every try")
    replayed: int = Field(0, description="Dead batches put back on the queue")
    dropped_queue_full: int = Field(0, description="Events dropped because its queue was full")
    held_waking: int = Field(0, description="Times its next batch waited while its bundle's seat woke",
                             json_schema_extra={"example": 1})
    held_invoke_rate: int = Field(0, description="Times its next batch waited because it was past "
                                                 "MOTET_EVENT_INVOKE_PER_MINUTE invocations this minute",
                                  json_schema_extra={"example": 0})
    last_held_reason: Optional[str] = Field(None, description="Why its next batch last waited: waking or invoke_rate",
                                            json_schema_extra={"example": "waking"})
    last_held_at: Optional[float] = Field(None, description="When its next batch last waited (epoch seconds)")
    queued: int = Field(0, description="Events waiting for a batch, across its projects")
    queued_by_project: Dict[str, int] = Field(default_factory=dict, description="Events waiting, by the project they "
                                              "came from (each project's events are batched and run in that project)",
                                              json_schema_extra={"example": {"default": 3, "sales": 1}})
    retrying: int = Field(0, description="Batches waiting to be tried again")
    in_flight: int = Field(0, description="Batches being delivered now")
    dead_letter: int = Field(0, description="Batches in its dead letter")
    last_delivery_at: Optional[float] = Field(None, description="When it last delivered (epoch seconds)")
    last_status: Optional[str] = Field(None, description="delivered or failed")
    last_error: Optional[str] = Field(None, description="The last failure's error")
    last_failure_at: Optional[float] = Field(None, description="When it last failed (epoch seconds)")
    first_seen_ms: Optional[int] = Field(None, description="When the platform first saw it (epoch ms); older events never reach it")


class DeadEvent(BaseModel):
    """An event in a dead batch: its id and kind (its data stays with the batch)."""

    event_id: Optional[str] = Field(None, description="The event's id")
    kind: Optional[str] = Field(None, description="The event's kind")


class DeadBatch(BaseModel):
    """A batch that used every try."""

    batch_id: str = Field(..., description="The batch's id")
    project_id: str = Field("default", description="The project its events came from; a replay runs it there",
                            json_schema_extra={"example": "sales"})
    attempts: int = Field(..., description="How many tries it had")
    error: str = Field("", description="The last try's error")
    at: Optional[float] = Field(None, description="When it went to the dead letter (epoch seconds)")
    events: List[DeadEvent] = Field(default_factory=list, description="Its events")


class HandlerDetail(Handler):
    """One handler and its dead letter, newest first."""

    dead_batches: List[DeadBatch] = Field(default_factory=list, description="The dead letter, newest first")


class RemovedHandler(BaseModel):
    """A handler that left the tenant (its bundle uninstalled, or a version without it), with what is kept of it."""

    id: str = Field(..., description="The handler id: {bundle}:{handler}", json_schema_extra={"example": "shop:review"})
    bundle_id: str = Field(..., description="The bundle that declared the handler", json_schema_extra={"example": "shop"})
    handler: str = Field(..., description="The handler's name", json_schema_extra={"example": "review"})
    removed_at: float = Field(..., description="When the platform found it gone (epoch seconds)")
    kept_until: float = Field(..., description="When its counters and dead letter are deleted (epoch seconds); "
                                               "a handler that comes back before then keeps them")
    delivered: int = Field(0, description="Events delivered to the handler")
    invocations: int = Field(0, description="Handler calls that succeeded")
    failed_tries: int = Field(0, description="Calls that failed (each try counts)")
    dead: int = Field(0, description="Batches that used every try")
    dropped_removed: int = Field(0, description="Events that were waiting for it when its queue, retries and "
                                                "batches in flight were deleted")
    dead_letter: int = Field(0, description="Batches in its dead letter")
    last_delivery_at: Optional[float] = Field(None, description="When it last delivered (epoch seconds)")
    last_error: Optional[str] = Field(None, description="The last failure's error")


class HandlerList(BaseModel):
    """A tenant's handlers and its own delivery counters."""

    tenant_id: str = Field(..., description="The tenant", json_schema_extra={"example": "acme"})
    handlers: List[Handler] = Field(default_factory=list, description="Its handlers")
    stream_backlog: int = Field(0, description="Events in the tenant's stream not yet matched")
    dropped_depth: int = Field(0, description="Events dropped because handlers caused them past the depth cap")
    held_publish_rate: int = Field(0, description="Times matching waited because a bundle was past its publish rate")
    removed: List[RemovedHandler] = Field(default_factory=list,
                                          description="Handlers that left the tenant whose counters and dead letter "
                                                      "are still kept, newest first")


class PauseRequest(BaseModel):
    """Pause or resume a handler."""

    paused: bool = Field(..., description="true to pause, false to resume", json_schema_extra={"example": True})


class ReplayRequest(BaseModel):
    """Which dead batches to put back on the queue."""

    batch_ids: Optional[List[str]] = Field(None, description="The batches; every dead batch when omitted")


class ReplayResponse(BaseModel):
    """What a replay put back."""

    handler_id: str = Field(..., description="The handler", json_schema_extra={"example": "shop:review"})
    replayed: int = Field(..., description="Batches put back on the queue", json_schema_extra={"example": 2})


def _tenant(principal: Principal, scope: ManageAppScope) -> str:
    """The tenant the caller administers here: their own as a tenant admin, any selected one as a platform admin."""
    authorized = authorize_manage_app_scope(principal, scope)
    if not authorized.tenant_id:
        raise HTTPException(status_code=400, detail="Select a tenant: handlers are read one tenant at a time")
    if not is_tenant_admin(principal, authorized.tenant_id):
        raise HTTPException(status_code=403, detail="Handlers are for a tenant admin or a platform admin")
    return authorized.tenant_id


def _redis() -> Any:
    from ....core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client("handlers")


async def _detail_or_404(tenant_id: str, handler_id: str) -> Dict[str, Any]:
    from ....core.event_handlers.views import handler_detail

    found = await asyncio.to_thread(handler_detail, _redis(), tenant_id, handler_id)
    if found is None:
        raise HTTPException(status_code=404, detail=f"No handler {handler_id!r} in tenant {tenant_id!r}")
    return found


@router.get(
    "",
    response_model=HandlerList,
    summary="List a tenant's handlers",
    responses={200: {"description": "The handlers"}, 400: {"description": "No tenant selected"},
               403: {"description": "Not a tenant admin or platform admin"}},
)
async def list_handlers(
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> HandlerList:
    """Every event handler of the tenant's installed bundles, with counters and backlog."""
    from ....core.event_handlers.views import handlers_view

    tenant_id = _tenant(principal, scope)
    return HandlerList(**await asyncio.to_thread(handlers_view, _redis(), tenant_id))


@router.get(
    "/{handler_id}",
    response_model=HandlerDetail,
    summary="Get one handler and its dead letter",
    responses={200: {"description": "The handler"}, 404: {"description": "No such handler"}},
)
async def get_handler(
    handler_id: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> HandlerDetail:
    """One handler's state and its dead batches (event ids and kinds, not their data)."""
    tenant_id = _tenant(principal, scope)
    return HandlerDetail(**await _detail_or_404(tenant_id, handler_id))


@router.patch(
    "/{handler_id}",
    response_model=HandlerDetail,
    summary="Pause or resume a handler",
    responses={200: {"description": "The handler after the change"}, 404: {"description": "No such handler"}},
)
async def pause_handler(
    handler_id: str,
    body: PauseRequest,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> HandlerDetail:
    """Pause (events wait in its queue) or resume (they are delivered) without touching the bundle."""
    from ....core.event_handlers.installed import set_paused

    tenant_id = _tenant(principal, scope)
    await _detail_or_404(tenant_id, handler_id)
    await asyncio.to_thread(set_paused, _redis(), tenant_id, handler_id, body.paused,
                            by=str(principal.id or ""))
    return HandlerDetail(**await _detail_or_404(tenant_id, handler_id))


@router.post(
    "/{handler_id}/replay",
    response_model=ReplayResponse,
    summary="Replay a handler's dead letter",
    responses={200: {"description": "How many batches went back on the queue"},
               404: {"description": "No such handler"}},
)
async def replay_handler(
    handler_id: str,
    body: ReplayRequest,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> ReplayResponse:
    """Put dead batches (all, or ``batch_ids``) back at the head of the queue for a fresh set of tries."""
    from ....core.event_handlers.delivery import replay

    tenant_id = _tenant(principal, scope)
    await _detail_or_404(tenant_id, handler_id)
    count = await asyncio.to_thread(replay, _redis(), tenant_id, handler_id, body.batch_ids,
                                    by=str(principal.id or ""))
    return ReplayResponse(handler_id=handler_id, replayed=count)
