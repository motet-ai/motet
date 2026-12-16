"""
Motet - Events API

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Events API for the Motet distributed framework.
    Provides REST API endpoints for real-time event streaming and event statistics.

Dependencies:
    - fastapi: Web framework for REST API
    - fastapi.responses: StreamingResponse for SSE
    - motet.core.distributed: Redis managers and event bus

Usage:
    from motet.interfaces.api.v1.events import router
    
    # Include in FastAPI app
    app.include_router(router)

Notes:
    - Provides real-time SSE stream of tenant EventBus events from Redis pub/sub
    - Subscribes to ``{tenant_id}:events:channel`` only (issue #233), through
      the process's event hub (``..shared.event_hub``): one Valkey
      subscription per API process, shared by every stream
    - ``event_kinds`` naming ``records.changed`` also delivers the
      organization's ``{tenant_id}:records:changed`` messages (a record a
      page shows was written: ``data.records``, ``data.task_ids``) as events
      of that kind, and one with ``data.resync`` after the hub reconnected
      to Valkey (messages may have been missed: refetch). Every client of
      the organization that asks receives them; they name no person.
      ``tenant_id`` picks the organization for them (a platform admin's
      Manage showing another organization); other events stay the caller's
    - A ``: connected`` comment as soon as the stream is subscribed (so a
      proxy that holds headers until the body starts passes them at once),
      and a ``: keepalive`` comment every 20 seconds, keep a quiet stream
      open and visibly connected
    - Fail-closed: events with missing or mismatched tenant_id are dropped
    - Then ``event_visible_to``: an event goes to the person and project it
      names (``event_owner``: its ``data``, else the publisher's
      ``provenance``, which ``publish_event`` always stamps), a project's
      event with no person to that project's members, and an event naming
      neither to tenant admins only
    - ``POST /api/v1/events/{source}`` receives a tenant's webhook source's
      deliveries (``motet.core.event_handlers.webhooks.receive``): signed by the
      sender (``tenant_id`` names the tenant) or posted with a service
      account's or tenant admin's token, appended to the tenant's event
      stream as ``webhook.{source}.{type}``
    - Command lifecycle events carry no result. ``unpack_result=true`` reads
      a ``*_completed`` event's result from the command's stored outcome
      (``cmd:outcome`` in the caller's tenant), only for events that name
      the caller's principal, and merges its ``data`` into the event. When
      that read fails the event still goes out with ``result_error``:
      ``record_unreadable`` (the outcome is stored but does not decrypt) or
      ``unavailable`` (the read failed)
"""

from motet.core.distributed.tenant_keys import normalize_tenant_id
from typing import Any, AsyncGenerator, Dict, Optional, Tuple
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
import structlog
import json
import asyncio

from ..shared.auth import get_current_principal, is_tenant_admin, require_tenant_access
from ..shared.identity import get_principal_context
from ....core.distributed.tenant_keys import event_bus_channel
from ....core.types import Principal
from ....core.commands.public_errors import PublicErrorCode
from ....core.security.record_errors import RecordUnreadable
from ....core.records.changed import EVENT_KIND as RECORDS_CHANGED, records_changed_channel
from ..shared.event_hub import RESYNC, get_event_hub

#: A quiet stream sends an SSE comment this often, so proxies keep it open.
HEARTBEAT_SECONDS = 20.0
#: How long a new stream waits for the hub to subscribe its channels before it says connected anyway.
READY_TIMEOUT_SECONDS = 2.0


def records_changed_event(tenant_id: str, data: Optional[str] = None, *, resync: bool = False) -> Dict[str, Any]:
    """The ``records.changed`` event for a ``{tenant}:records:changed`` message (or a resync)."""
    body: Dict[str, Any] = {}
    if data:
        try:
            parsed = json.loads(data)
            body = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            body = {}
    return {
        "kind": RECORDS_CHANGED,
        "source": "records",
        "data": {"tenant_id": tenant_id, "records": list(body.get("records") or []),
                 "task_ids": list(body.get("task_ids") or []), "resync": resync},
        "timestamp": body.get("at") or "",
    }

logger = structlog.get_logger(__name__)


def completed_command_result(event_data: Dict[str, Any], tenant_id: str, project_id: str) -> Any:
    """The result of the command a ``*_completed`` event names, from its stored outcome; None when absent.

    Read in the caller's tenant keyspace, so another tenant's command is
    never found. An outcome that is stored but does not decrypt raises
    ``RecordUnreadable``.
    """
    command_id = str(event_data.get("command_id") or "").strip()
    if not command_id:
        return None
    from ....core.distributed.redis_command_data_manager import get_redis_command_data_manager

    envelope = get_redis_command_data_manager().find_command_wait_outcome(
        command_id, tenant_id=tenant_id, project_id=project_id or None,
    )
    return envelope.get("result") if isinstance(envelope, dict) else None


def _mapping(value: Any) -> Dict[str, Any]:
    """``value`` when it is a dict, else an empty one."""
    return value if isinstance(value, dict) else {}


def event_matches_caller_tenant(event: Dict[str, Any], caller_tenant: str) -> bool:
    """
    Fail-closed tenant check for SSE (issue #233).

    Returns True only when ``data.tenant_id`` is present and equals the
    authenticated caller tenant. Missing or mismatched tenant_id is dropped.
    """
    event_data = _mapping(event.get("data"))
    event_tenant_id = normalize_tenant_id(event_data.get("tenant_id"))
    return bool(event_tenant_id) and event_tenant_id == caller_tenant


def event_owner(event: Dict[str, Any]) -> Tuple[str, str]:
    """The principal and project an event belongs to: its ``data``'s, else the publisher's ``provenance``.

    ``publish_event`` stamps the publishing command's principal and project
    under ``provenance``; lifecycle events also carry them in ``data``.
    """
    data = _mapping(event.get("data"))
    provenance = _mapping(event.get("provenance"))
    principal = str(data.get("principal_id") or provenance.get("principal_id") or "")
    project = str(data.get("project_id") or provenance.get("project_id") or "")
    return principal, project


def event_visible_to(event: Dict[str, Any], *, principal_id: str, project_id: str, tenant_admin: bool) -> bool:
    """Whether a caller's stream receives an event of its own tenant.

    An event of a person goes to that person, in its project; an event of a
    project and no person to that project's members; an event that names
    neither (the organization's own: webhooks, registry notices) to tenant
    admins only. Never fails open to every member.
    """
    owner, project = event_owner(event)
    if owner and owner != principal_id:
        return False
    if project and project != project_id:
        return False
    return bool(owner or project) or tenant_admin


router = APIRouter(prefix="/api/v1/events", tags=["events"])


class EventStatsResponse(BaseModel):
    """Response model for event statistics."""
    published: int = Field(..., description="Total events published", json_schema_extra={"example": 1234})
    failures: int = Field(..., description="Total event publishing failures", json_schema_extra={"example": 5})


@router.get(
    "",
    summary="Stream real-time events",
    description="Get a real-time SSE stream of EventBus events for the caller tenant",
    response_description="SSE stream of events"
)
async def stream_events(
    request: Request,
    unpack_result: bool = Query(
        False,
        description=(
            "If true, read each command completion event's result from the command's stored outcome (only for "
            "the caller's own commands) and merge its data into event.data"
        )
    ),
    event_kinds: Optional[str] = Query(
        None,
        description="Comma-separated list of event kinds to filter (e.g., 'create_artifact_completed,derive_upload_image_completed'). If not provided, all events are streamed (subject to tenant/principal filtering)."
    ),
    tenant_id: Optional[str] = Query(
        None,
        description=(
            "With records.changed: the organization whose record changes to follow. A platform admin may name "
            "any organization, anyone else only their own. Other events are always the caller's own."
        )
    ),
    principal: Principal = Depends(get_current_principal)
) -> StreamingResponse:
    """
    Stream real-time events from the event bus.
    
    Subscribes to the caller tenant EventBus channel and streams events as SSE.
    
    **Security:**
    - Subscribes only to ``{tenant_id}:events:channel`` (issue #233)
    - Events with missing or mismatched tenant_id are dropped (fail-closed)
    - Further filtered by principal_id and project_id when those fields are present
    - Authentication required via JWT, service account, or API key
    
    **Features:**
    - `unpack_result=true`: for a command completion event of the caller's own command, reads the command's
      result from its stored outcome, sets it as `event.data.result` and merges `result.data` into `event.data`,
      so fields like `source_artifact_id` and `artifact_id` are directly accessible. Broadcast events never
      carry results.
    - `event_kinds`: Filter to specific event types (comma-separated) to reduce bandwidth
    - `event_kinds` naming `records.changed`: also the organization's "a record changed" events
      (`data.records`, `data.task_ids`; `data.resync` after a reconnect: refetch everything); `tenant_id`
      names the organization to follow for these (a platform admin's choice; anyone else only their own)
    
    Args:
        unpack_result: If True, reads the result of the caller's completed commands and merges result.data into event.data
        event_kinds: Optional comma-separated list of event kinds to filter (e.g., 'create_artifact_completed')
        principal: Authenticated principal (from JWT, service account, or headers)
        
    Returns:
        StreamingResponse with text/event-stream media type
        
    Example:
        ```bash
        # Basic stream (all events for current tenant/principal)
        curl -N -H "Authorization: Bearer <token>" http://localhost:8000/api/v1/events
        
        # With result unpacking for easier frontend consumption
        curl -N -H "Authorization: Bearer <token>" "http://localhost:8000/api/v1/events?unpack_result=true"
        
        # Filter to specific event types
        curl -N -H "Authorization: Bearer <token>" "http://localhost:8000/api/v1/events?event_kinds=create_artifact_completed,derive_upload_image_completed"
        ```
    """
    # Parse event kinds filter
    allowed_kinds = None
    if event_kinds:
        allowed_kinds = {kind.strip() for kind in event_kinds.split(",") if kind.strip()}
    requested_tenant = tenant_id
    project_id, tenant_id, principal_id = get_principal_context(principal)
    caller_is_admin = is_tenant_admin(principal, tenant_id)
    records_tenant = require_tenant_access(principal, requested_tenant) if requested_tenant else tenant_id
    
    wants_records = bool(allowed_kinds and RECORDS_CHANGED in allowed_kinds)
    # A stream that asked only for records.changed needs nothing from the event channel.
    wants_events = not allowed_kinds or bool(allowed_kinds - {RECORDS_CHANGED})
    caller_channel = event_bus_channel(tenant_id)
    records_channel = records_changed_channel(records_tenant)
    channels = ({caller_channel} if wants_events else set()) | ({records_channel} if wants_records else set())

    async def event_stream() -> AsyncGenerator[bytes, None]:
        """Generate SSE stream for event bus events with security filtering."""
        import time

        hub = get_event_hub()
        sub = await hub.subscribe(channels)
        last_sent = time.monotonic()
        try:
            # Connected once the hub listens on this stream's channels (a change published after
            # this byte reaches it), and at once: a proxy that holds the headers until the body
            # starts would otherwise leave a quiet stream looking unconnected until its first event.
            await sub.wait_ready(READY_TIMEOUT_SECONDS)
            yield b": connected\n\n"
            while True:
                if await request.is_disconnected() or sub.dropped:
                    logger.debug(
                        "Event stream client disconnected",
                        tenant_id=tenant_id,
                        principal_id=principal_id,
                        project_id=project_id,
                        dropped=sub.dropped,
                    )
                    break

                # The hub's next message for this stream, a resync, or None after a second.
                item = await sub.get(timeout=1.0)
                if item is None:
                    if time.monotonic() - last_sent >= HEARTBEAT_SECONDS:
                        last_sent = time.monotonic()
                        yield b": keepalive\n\n"
                    continue
                if item == RESYNC or (isinstance(item, tuple) and item[0] == records_channel):
                    if wants_records:
                        update = records_changed_event(records_tenant, None if item == RESYNC else item[1],
                                                       resync=item == RESYNC)
                        last_sent = time.monotonic()
                        yield f"event: event_bus\ndata: {json.dumps(update)}\n\n".encode("utf-8")
                    continue
                if isinstance(item, tuple):
                    event_json = item[1]
                    event = json.loads(event_json)
                    
                    # SECURITY: fail-closed tenant isolation (issue #233), then the
                    # event's person and project (event_visible_to).
                    event_data = event.get("data", {}) if isinstance(event.get("data"), dict) else {}
                    if not event_matches_caller_tenant(event, tenant_id):
                        continue
                    if not event_visible_to(event, principal_id=principal_id, project_id=project_id,
                                            tenant_admin=caller_is_admin):
                        continue
                    event_principal_id = event_owner(event)[0]
                    
                    # Filter by event kind if specified
                    if allowed_kinds and event.get("kind") not in allowed_kinds:
                        continue
                    
                    # Unpack the result of the caller's own completed command, read
                    # from its stored outcome: broadcast events carry none.
                    if (unpack_result and event.get("kind", "").endswith("_completed")
                            and event_principal_id and event_principal_id == principal_id):
                        try:
                            result = await asyncio.to_thread(completed_command_result, event_data, tenant_id, project_id)
                        except Exception as e:
                            # The event still goes out, saying why it has no result: an
                            # outcome that does not decrypt is never "no result".
                            logger.warning(
                                "events_sse_result_read_failed",
                                event_kind=event.get("kind"),
                                command_id=event_data.get("command_id"),
                                error=str(e),
                                error_type=type(e).__name__,
                            )
                            code = (PublicErrorCode.RECORD_UNREADABLE if isinstance(e, RecordUnreadable)
                                    else PublicErrorCode.UNAVAILABLE)
                            event_data = {**event_data, "result_error": code.value}
                            event["data"] = event_data
                            result = None
                        if isinstance(result, dict):
                            event_data = {**event_data, "result": result}
                            result_data = result.get("data") if result.get("status") == "success" else None
                            if isinstance(result_data, dict) and result_data:
                                event_data = {**event_data, **result_data}
                            else:
                                for key in ["source_artifact_id", "artifact_id", "total_pages", "page_num"]:
                                    if key in result:
                                        event_data[key] = result[key]
                            event["data"] = event_data

                    # Send with event name for proper SSE format
                    last_sent = time.monotonic()
                    yield f"event: event_bus\ndata: {json.dumps(event)}\n\n".encode("utf-8")
        except asyncio.CancelledError:
            logger.debug(
                "Event stream cancelled",
                tenant_id=tenant_id,
                principal_id=principal_id,
                project_id=project_id,
            )
            raise
        except Exception as e:
            logger.error(
                "Event stream error",
                error=str(e),
                tenant_id=tenant_id,
                principal_id=principal_id,
                project_id=project_id,
                exc_info=True
            )
            yield f"data: {json.dumps({'kind': 'error', 'message': str(e)})}\n\n".encode("utf-8")
        finally:
            await hub.unsubscribe(sub)
    
    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )


@router.get(
    "/stats",
    summary="Get event statistics",
    description="Get statistics about event bus publishing (total published, failures)",
    response_model=EventStatsResponse,
    response_description="Event bus statistics"
)
async def get_event_stats(
    principal: Principal = Depends(get_current_principal)
) -> EventStatsResponse:
    """
    Get event bus statistics.
    
    Returns statistics about the distributed event bus including:
    - Total events published
    - Total publishing failures
    
    Useful for monitoring event bus health and throughput.
    
    Args:
        principal: Authenticated principal (from JWT, service account, or headers)
        
    Returns:
        EventStatsResponse with published and failure counts
    """
    try:
        from ....core.workers import global_bus as _bus
        return EventStatsResponse(
            published=_bus.published_count,
            failures=_bus.failure_count
        )
    except Exception as e:
        logger.warning("Failed to get event stats", error=str(e))
        return EventStatsResponse(published=0, failures=0)



class WebhookReceipt(BaseModel):
    """What the platform did with a webhook delivery."""

    accepted: bool = Field(..., description="True when the delivery was appended to the tenant's event stream",
                           json_schema_extra={"example": True})
    duplicate: bool = Field(False, description="True when this delivery id was already received (nothing appended)")
    kind: Optional[str] = Field(None, description="The event kind it was appended as",
                                json_schema_extra={"example": "webhook.github.pull_request"})
    event_id: Optional[str] = Field(None, description="The event's id: the same for every retry of the delivery")
    delivery_id: Optional[str] = Field(None, description="The sender's delivery id")


@router.post(
    "/{source}",
    response_model=WebhookReceipt,
    summary="Receive a webhook delivery",
    description=(
        "A tenant's registered webhook source receives a delivery here. The request carries the sender's own "
        "signature (GitHub X-Hub-Signature-256, Stripe-Signature, or X-Motet-Signature with X-Motet-Timestamp for "
        "a generic source) and names the tenant in `tenant_id`; or it carries the bearer token of a service account "
        "or tenant admin of the tenant, and no signature. The payload is appended to the tenant's event stream as "
        "`webhook.{source}.{type}` for the bundles' event handlers."
    ),
    responses={
        200: {"description": "Accepted, or a duplicate delivery acknowledged"},
        400: {"description": "No tenant named, or the delivery lacks its id"},
        401: {"description": "The signature is missing, wrong or too old"},
        403: {"description": "The token's principal may not post to the source"},
        404: {"description": "No such source in the tenant, or it is disabled"},
        413: {"description": "The body is too large"},
        429: {"description": "The source is past its rate"},
    },
)
async def receive_webhook(
    source: str,
    request: Request,
    tenant_id: Optional[str] = Query(None, description="The tenant whose source this is (required without a bearer token)",
                                     json_schema_extra={"example": "acme"}),
) -> WebhookReceipt:
    """Verify a delivery for one of a tenant's webhook sources and append it to the tenant's event stream."""
    from fastapi import HTTPException

    from motet_sdk.webhooks import WebhookRefused

    from ....core.event_handlers.webhooks import receive
    from ....core.distributed.redis_manager import get_sync_redis_client

    body = await request.body()
    authenticated_by = ""
    tenant = normalize_tenant_id(tenant_id)
    if request.headers.get("authorization"):
        principal = await get_current_principal(request)
        claims = principal.claims or {}
        if not (claims.get("type") == "service_account" or is_tenant_admin(principal, principal.tenant_id)):
            raise HTTPException(status_code=403, detail="Only a service account or a tenant admin posts to a webhook "
                                                        "source with a token; senders sign their requests")
        if tenant and tenant != str(principal.tenant_id or "").lower():
            raise HTTPException(status_code=403, detail="The token belongs to another tenant")
        tenant, authenticated_by = str(principal.tenant_id or "").lower(), str(principal.id or "")
    if not tenant:
        raise HTTPException(status_code=400, detail="Name the tenant: POST /api/v1/events/{source}?tenant_id=<tenant>")
    try:
        receipt = await asyncio.to_thread(receive, get_sync_redis_client("webhooks"), tenant, source,
                                          dict(request.headers), body, authenticated_by=authenticated_by)
    except WebhookRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.reason) from None
    return WebhookReceipt(**receipt)
