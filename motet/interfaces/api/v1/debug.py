"""
Motet - Debug API

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    Developer-stack debugging: one command's decrypted metadata, data and
    result, the routing statistics, and the trace store. The operational
    views (the task list and a task's flow, metadata only) are the audit
    API's and serve every stack; this API serves only a developer stack in
    debug mode (``motet.core.utils.env.debug_mode``).

Dependencies:
    - fastapi: Web framework for REST API
    - structlog: Structured logging
    - motet.core.distributed: Redis managers and command data management
    - motet.core.observability: Trace store for trace management
    - motet.core.config: Configuration management

Usage:
    from motet.interfaces.api.v1.debug import router
    
    # Include in FastAPI app
    app.include_router(router)

Notes:
    - Provides debugging and developer tools
    - Integrates with distributed architecture
    - Requires debug mode (a developer stack with MOTET_DEBUG_MODE on) and a
      platform admin; a production stack never runs in debug mode.
    - Trace endpoints return JSON (``/traces.json``, ``/traces/{trace_id}.json``)
    - There is no memory route: people's facts are read only through the
      memories API's audited View.
    - GET /commands/{id} answers ``read_errors``: each part (``metadata``,
      ``command_data``, ``result``) that is stored but does not decrypt maps
      to ``record_unreadable`` and reads as null; an absent part is null with
      no entry. An outage answers 503, never "not found".
    - GET /commands/{id} reads command data and result under the identity
      the command's ``cmd:meta`` row stores: the tenant whose keyspace holds
      the row and the row's ``project_id`` (bound into the row's own
      envelope). The blob's plaintext metadata never chooses the binding.
      Without a ``cmd:meta`` row naming a project, data and result are not
      read and answer null.
    - GET /commands/{id} covers one tenant: the selector's, else the
      caller's own. A command of another tenant is 404. Reading a tenant other than the
      caller's writes an Audit row ``api.debug_read`` under that tenant
      first (strict: when it cannot be written nothing is read, 503), so
      the organization's Audit page shows it.
"""


import asyncio
import inspect
import structlog
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from fastapi import APIRouter, HTTPException, Request, Header, Query, Depends
from fastapi.responses import JSONResponse

from ....core.distributed.redis_manager import get_redis_manager
from ....core.commands.public_errors import PublicErrorCode
from ....core.security.record_errors import RecordUnreadable, unreadable_record
from ....core.distributed.tenant_keys import tenant_id_from_cmd_key
from ....core.observability import trace_store as tracing
from ..shared.auth import get_current_principal, require_platform_admin
from ..shared.scope import ManageAppScope, get_manage_app_scope
from ....core.types import Principal
from motet.core.utils.env import debug_mode
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)


async def _maybe_await_redis(value: Any) -> Any:
    """Await Redis client results when stubs/runtime expose an awaitable; pass through otherwise."""
    if inspect.isawaitable(value):
        return await value  # type: ignore[unused-awaitable]
    return value


async def _fleet_tenants(redis_client: Any) -> list[str]:
    """The platform tenant and every tenant in the index: the tenants a debug read looks in, one at a time."""
    from ....core.tenancy.tenant_projection import TENANT_INDEX_KEY, fleet_tenants_from

    return fleet_tenants_from(await _maybe_await_redis(redis_client.smembers(TENANT_INDEX_KEY)) or ())


async def _hgetall_cmd_meta(command_id: str) -> tuple[str, Optional[Dict[Any, Any]]]:
    """Load ``{tenant}:cmd:meta:{command_id}`` for whichever tenant holds it (each tenant's key in turn)."""
    redis_client = redis_manager.get_client("debug")
    logical = f"cmd:meta:{command_id}"
    for tenant_id in await _fleet_tenants(redis_client):
        key = f"{tenant_id}:{logical}"
        raw = await _maybe_await_redis(redis_client.hgetall(key))
        if raw:
            return key, raw
    return logical, None


# Debug mode configuration
DEBUG_MODE = debug_mode()


async def _require_debug_mode_and_auth(principal: Principal = Depends(get_current_principal)):
    """Require debug mode and an admin principal for debug endpoints.

    MOTET_DEBUG_MODE is a dedicated-stack kill switch. Even when it is on,
    debug routes stay platform-admin-only so a hosted or design-partner stack cannot
    expose command blobs to an ordinary authenticated user (issue #214).
    """
    if not DEBUG_MODE:
        raise HTTPException(status_code=403, detail="Debug mode not enabled. Set MOTET_DEBUG_MODE=true to enable debug features.")
    require_platform_admin(
        principal,
        detail="Debug routes need the platform role",
    )
    return principal


router = APIRouter(
    prefix="/api/v1/debug",
    tags=["debug"],
    dependencies=[Depends(_require_debug_mode_and_auth)],
)

# Get Redis managers
redis_manager = get_redis_manager()


async def _content_tenant(principal: Principal, scope: ManageAppScope, what: str, target: str) -> str:
    """The one tenant whose decrypted command data a read may return: the selector's, else the caller's own.

    A read of a tenant other than the caller's writes an Audit row
    (``api.debug_read``, filed under that tenant so its organization sees it)
    before anything is read; when the row cannot be written the read is
    refused (503).
    """
    import uuid

    from ....core.audit.events import record_api_action

    own = normalize_tenant_id(getattr(principal, "tenant_id", None))
    tenant = normalize_tenant_id(scope.tenant_id) or own
    if not tenant:
        raise HTTPException(status_code=400, detail="Choose an organization to read its commands")
    if tenant != own:
        try:
            await asyncio.to_thread(record_api_action, {
                "command_id": str(uuid.uuid4()), "command_type": "api.debug_read", "task_id": target,
                "tenant_id": tenant, "principal_id": principal.id,
                "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                "detail": f"{what} {target}",
            }, strict=True)
        except Exception as exc:
            logger.error("debug_read_audit_unavailable", tenant_id=tenant, what=what, error=str(exc),
                         error_type=type(exc).__name__)
            raise HTTPException(status_code=503, detail="The Audit record cannot be written; nothing was read")
    return tenant


@router.get("/commands/{command_id}")
async def get_command_debug_data(
    command_id: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> Dict[str, Any]:
    """One command's metadata, data and result, decrypted; the selected tenant's (else the caller's) only."""

    tenant = await _content_tenant(principal, scope, "command", command_id)
    # A part that is stored but does not decrypt is named here, never shown as absent.
    read_errors: Dict[str, str] = {}
    unreadable = PublicErrorCode.RECORD_UNREADABLE.value
    try:
        # Get command metadata from Redis (cmd:meta stored as Redis hash with encrypted `_envelope`)
        metadata_key, raw = await _hgetall_cmd_meta(command_id)
        metadata = None
        if raw:
            from ....core.security.envelope_decode_helpers import decode_cmd_meta_envelope
            from ....core.utils.redis_decode import normalize_redis_str_mapping

            normalized = normalize_redis_str_mapping(raw)

            envelope_json = normalized.get("_envelope") or ""
            if envelope_json:
                tenant_id = normalize_tenant_id(normalized.get("tenant_id"))
                project_id = (normalized.get("project_id") or "").strip()
                try:
                    if not (tenant_id and project_id):
                        raise unreadable_record("cmd_meta", metadata_key, tenant_id, ValueError(
                            "no tenant_id or project_id to bind its envelope"))
                    sensitive = decode_cmd_meta_envelope(
                        envelope_json=str(envelope_json),
                        command_id=command_id,
                        tenant_id=tenant_id,
                        project_id=project_id,
                    )
                    if isinstance(sensitive, dict):
                        normalized.update(sensitive)
                except RecordUnreadable:
                    read_errors["metadata"] = unreadable

            normalized.pop("_envelope", None)
            metadata = normalized
        
        # Command data and result open under the identity the command's
        # cmd:meta row stores: the tenant whose keyspace holds the row (the
        # admin reads across tenants, so the caller's own scope is not the
        # command's) and the row's project, which the row's envelope binds.
        # Never the blob's plaintext metadata, which would vouch for itself.
        tenant_id_for_decrypt = tenant_id_from_cmd_key(metadata_key) if raw else ""
        if raw and normalize_tenant_id(tenant_id_for_decrypt) != tenant:
            raise HTTPException(status_code=404, detail="Command not found in this organization")
        project_id_for_decrypt = str((metadata or {}).get("project_id") or "").strip()
        command_data = None
        command_result = None
        if tenant_id_for_decrypt and project_id_for_decrypt:
            from ....core.activity.content import working_state

            state = await asyncio.to_thread(working_state, tenant_id_for_decrypt, project_id_for_decrypt, command_id)
            command_data, command_result = state["data"], state["result"]
            read_errors.update({"command_data" if k == "data" else k: v for k, v in state["read_errors"].items()})

        # Get TTL information (async client; do not use redis_manager.redis_client)
        ttl_remaining = None
        try:
            ttl_client = redis_manager.get_client("debug")
            ttl_remaining = await _maybe_await_redis(ttl_client.ttl(metadata_key))
        except Exception as e:
            # TTL lookup is optional; Redis may be unavailable.
            logger.warning("debug_command_ttl_lookup_failed", command_id=command_id, error=str(e),
                           error_type=type(e).__name__)

        # command_data["metadata"] is often None (payload field), not storage metadata.
        # Use `or {}` so an explicit null does not raise AttributeError and 404 the whole response.
        stored_at = None
        if isinstance(command_data, dict):
            payload_meta = command_data.get("metadata")
            if isinstance(payload_meta, dict):
                stored_at = payload_meta.get("stored_at")
        
        return {
            "command_id": command_id,
            "metadata": metadata,
            "command_data": command_data,
            "result": command_result,
            "read_errors": read_errors,
            "debug_info": {
                "ttl_remaining": ttl_remaining,
                "stored_at": stored_at,
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        # An outage (Valkey, a tenant key that could not be fetched) is not "not found".
        logger.error("Failed to get command debug data", command_id=command_id, error=str(e),
                     error_type=type(e).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="Command debug data could not be read right now")


#: Keys of a flow-graph edge: the parent command and the child it triggered.
@router.get("/routing/stats")
async def get_routing_stats(days: int = Query(default=7, ge=1, le=30)) -> Dict[str, Any]:
    """
    Get conversation-analysis routing decision counters (debug mode only, requires authentication).

    Aggregates every tenant's daily ``{tenant}:routing:analysis_decisions:{YYYY-MM-DD}``
    hashes written by ``conversation_analysis`` (one increment per turn, field
    ``{mode}:{reason}``). Supports the routing eval loop: skip-rate and
    fallback-rate trends, and spotting reasons that dominate unexpectedly.
    """
    from ....core.commands.builtin.conversation_analysis.conversation_analysis import routing_decision_key
    from ....core.utils.redis_decode import normalize_redis_str_mapping

    try:
        redis_client = redis_manager.get_client("debug")
        today = datetime.now(timezone.utc).date()

        daily: Dict[str, Dict[str, int]] = {}
        totals_by_field: Dict[str, int] = {}
        totals_by_mode: Dict[str, int] = {}
        total = 0

        tenant_ids = await _fleet_tenants(redis_client)
        for offset in range(days):
            date_key = (today - timedelta(days=offset)).strftime("%Y-%m-%d")
            counts: Dict[str, int] = {}
            for tenant_id in tenant_ids:
                raw = await _maybe_await_redis(redis_client.hgetall(routing_decision_key(tenant_id, date_key)))
                for field, value in normalize_redis_str_mapping(raw or {}).items():
                    counts[field] = counts.get(field, 0) + int(value)
            if not counts:
                continue
            daily[date_key] = counts
            for field, count in counts.items():
                if field == "total":
                    total += count
                    continue
                totals_by_field[field] = totals_by_field.get(field, 0) + count
                mode = field.split(":", 1)[0]
                totals_by_mode[mode] = totals_by_mode.get(mode, 0) + count

        return {
            "days": days,
            "total_decisions": total,
            "by_mode": totals_by_mode,
            "by_mode_reason": totals_by_field,
            "daily": daily,
        }
    except Exception as e:
        logger.error(
            "routing_stats_failed",
            operation="get_routing_stats",
            days=days,
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=f"Failed to load routing stats: {e}")


# Trace endpoints


@router.get(
    "/traces/{trace_id}.json",
    summary="Get trace as JSON",
    description="Get a specific trace by ID in JSON format",
    response_description="Trace events as JSON array"
)
async def get_trace_json(
    trace_id: str,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    principal: Principal = Depends(get_current_principal)
) -> JSONResponse:
    """
    Get a specific trace by ID in JSON format.
    
    Returns all events for the specified trace ID as a JSON array.
    Each event includes timestamp, kind, and event data.
    
    Args:
        trace_id: The trace identifier
        x_api_key: API key for authentication (optional, JWT/service account can be used instead)
        principal: Authenticated principal (from JWT, service account, or headers)
        
    Returns:
        JSONResponse with trace events array
        
    Raises:
        HTTPException: 401 if authentication fails, 500 if trace loading fails
    """
    try:
        from ....core.security.ratelimit import RateLimiter
        from ....core.config import get_config
        
        cfg = get_config()
        rate_limiter = RateLimiter(
            backend=cfg.rate_limit_backend,
            redis_url=cfg.redis_url if cfg.rate_limit_backend == "redis" else None,
            limit_per_minute=cfg.rate_limit_per_minute,
        )
        rate_limiter.check(principal.id if principal else (x_api_key or "public"))
        
        events = tracing.load_trace(trace_id)
        return JSONResponse(events)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to load trace", trace_id=trace_id, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to load trace: {str(e)}")


@router.get(
    "/traces.json",
    summary="List traces as JSON",
    description="List recent traces with optional filtering",
    response_description="List of trace metadata"
)
async def list_traces_json(
    request: Request,
    limit: int = Query(20, description="Maximum number of traces to return", ge=1, le=100),
    q: Optional[str] = Query(None, description="Search query to filter traces by trace_id"),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    principal: Principal = Depends(get_current_principal)
) -> JSONResponse:
    """
    List recent traces with optional filtering.
    
    Returns a list of trace metadata including trace_id, creation time, and size.
    Supports filtering by trace_id search query and tenant isolation.
    
    Args:
        limit: Maximum number of traces to return (1-100)
        q: Optional search query to filter traces by trace_id
        request: FastAPI request object for tenant extraction
        x_api_key: API key for authentication (optional, JWT/service account can be used instead)
        principal: Authenticated principal (from JWT, service account, or headers)
        
    Returns:
        JSONResponse with list of trace metadata
        
    Raises:
        HTTPException: 401 if authentication fails, 500 if trace listing fails
    """
    try:
        from ....core.security.ratelimit import RateLimiter
        from ....core.config import get_config
        
        cfg = get_config()
        rate_limiter = RateLimiter(
            backend=cfg.rate_limit_backend,
            redis_url=cfg.redis_url if cfg.rate_limit_backend == "redis" else None,
            limit_per_minute=cfg.rate_limit_per_minute,
        )
        rate_limiter.check(principal.id if principal else (x_api_key or "public"))
        
        items = tracing.list_traces(limit=limit)
        
        # Filter by search query if provided
        if q:
            ql = q.lower()
            items = [it for it in items if ql in str(it.get("trace_id", "")).lower()]
        
        # Apply tenant filtering if enabled
        try:
            if getattr(cfg, "tenant_enforce_trace_filter", False) and request:
                tenant_id = getattr(request.state, "tenant_id", None) or (principal.tenant_id if principal else None)
                if tenant_id:
                    # Load and check tenant metadata in trace start events
                    filtered = []
                    for it in items:
                        tid = it.get("trace_id")
                        if not tid:
                            continue
                        evs = tracing.load_trace(str(tid))
                        allowed = False
                        for ev in evs:
                            if ev.get("kind") == "start":
                                meta = ev.get("metadata", {}) or {}
                                if meta.get("tenant_id") == tenant_id:
                                    allowed = True
                                    break
                        if allowed:
                            filtered.append(it)
                    items = filtered
        except Exception as e:
            logger.warning("debug_trace_tenant_filter_failed", error=str(e), error_type=type(e).__name__)
        
        return JSONResponse(items)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to list traces", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to list traces: {str(e)}")
