"""
Motet - Workers API

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    Worker management API for the Motet distributed framework.
    Provides REST API endpoints for monitoring, managing, and terminating workers.
    GET /managers/status reports the local-inference managers and their health.
    Readiness rows include each worker's Motet product version and tenant
    compute-domain assignment and lifecycle seat stamp (backend, shelf,
    snapshot, slot): every worker's for a platform admin, only its own
    tenant's workers for a tenant admin, and states and health without
    those fields for any other signed-in caller. A caller who is not signed
    in gets readiness and health counts only, from one fleet read per API
    process at most ten seconds old, shared by every such caller; every
    fleet read runs off the event loop. POST /{worker_id}/claim converts a blank
    checkout-pool worker into a tenant worker (one-way). POST /ensure-seat wakes or
    claims a seat for a tenant on the lifecycle worker. Start, stop, and
    restart stamp the authenticated principal's tenant_id and project_id onto
    the lifecycle command (encryption and audit), not the target worker's
    assigned tenant.

Dependencies:
    - fastapi: Web framework for REST API
    - motet.core.distributed: Worker management and monitoring
    - interfaces.api.shared.auth: Principal authentication and role checks
    - motet.core.distributed.worker_tenancy: the trusted tenant a tenant admin's rows are chosen by
    - interfaces.api.shared.identity: Caller tenant/project/principal for command encryption

Usage:
    from motet.interfaces.api.v1.workers import router
    
    # Include in FastAPI app
    app.include_router(router)

Notes:
    - Provides worker readiness, health, and termination endpoints
    - Integrates with worker readiness and termination services
    - Lifecycle start/stop/restart encrypt under the caller's tenant, not
      the target worker's assigned compute-domain tenant
    - Ensure-seat and claim for a tenant are ``api.platform_action`` rows on
      that tenant's audit record when they succeed
"""

from motet.core.distributed.tenant_keys import normalize_tenant_id
import asyncio
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple
from fastapi import APIRouter, HTTPException, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
import structlog
import time

from ..shared.auth import get_current_principal, require_platform_admin
from ..shared.platform_actions import note_platform_action
from ..shared.lifecycle_dispatch import (
    EnsureSeatOptions,
    lifecycle_command_identity,
    run_lifecycle_command,
)
from ....core.types import Principal
from ....core.workers.worker_utils import PLATFORM_TARGET

logger = structlog.get_logger(__name__)

# Note: Authentication not required for readiness/health checks (monitoring)
# but required for termination operations

router = APIRouter(prefix="/api/v1/workers", tags=["workers"])

_LIFECYCLE_ADMIN_DETAIL = "Worker lifecycle actions need the platform role"


def _normalize_lifecycle_result(result: Any) -> Dict[str, Any]:
    from motet.core.commands.builtin.worker_lifecycle import lifecycle_result_dict

    parsed = lifecycle_result_dict(result)
    if parsed is not None:
        return parsed
    raise HTTPException(
        status_code=500,
        detail="Worker lifecycle command returned unexpected response type",
    )


def _build_lifecycle_command(worker_id: str, action: Any, principal: Principal) -> Any:
    """Build a worker_lifecycle command stamped with the caller's identity."""
    from uuid import uuid4
    from motet.core.commands.builtin.worker_lifecycle import (
        WorkerLifecycleData,
        worker_lifecycle,
    )

    project_id, tenant_id, principal_id = lifecycle_command_identity(principal)
    task_id = str(uuid4())
    return worker_lifecycle(
        task_id=task_id,
        conversation_id=f"platform-worker-{task_id}",
        tenant_id=tenant_id,
        project_id=project_id,
        principal_id=principal_id,
        data=WorkerLifecycleData(
            worker_id=worker_id,
            action=action,
            requested_by=principal_id,
        ),
    )


def _lifecycle_error_message(normalized: Dict[str, Any], fallback: str) -> str:
    error = normalized.get("error")
    if isinstance(error, dict):
        return error.get("message", fallback)
    if isinstance(error, str):
        return error or fallback
    return fallback


class WorkerTerminateRequest(BaseModel):
    """Request to terminate a worker."""
    reason: str = Field(
        default="manual_request",
        description="Reason for termination",
        json_schema_extra={"example": "manual_request"}
    )
    method: str = Field(
        default="graceful_shutdown",
        description="Termination method (graceful_shutdown, forced_kill, docker_restart)",
        json_schema_extra={"example": "graceful_shutdown"}
    )
    timeout_seconds: int = Field(
        default=60,
        description="Timeout in seconds for graceful shutdown",
        json_schema_extra={"example": 60}
    )


class WorkerClaimRequest(BaseModel):
    """Request to claim a blank checkout-pool worker for a tenant."""

    tenant_id: str = Field(
        ...,
        description="Tenant to claim this worker for (must have a provisioned compute domain)",
        json_schema_extra={"example": "acme"},
    )
    timeout_seconds: int = Field(
        default=300,
        description="Seconds to wait for the claim to complete (discovery adoption and bundle load included)",
        json_schema_extra={"example": 300},
    )


class WorkerEnsureSeatRequest(EnsureSeatOptions):
    """Request to wake or claim one worker seat for a tenant (the seat options plus the tenant)."""

    tenant_id: str = Field(
        ...,
        description="Tenant whose compute domain should have a listening worker",
        json_schema_extra={"example": "acme"},
    )



# Per-worker fields that describe the tenant layout: shown to a platform admin
# for every worker and to a tenant admin for its own tenant's workers (anyone
# else, signed in or not, sees states and health).
_TENANT_LAYOUT_FIELDS = (
    "assigned_tenant_id", "lifecycle_backend", "lifecycle_shelf", "lifecycle_snapshot_id", "lifecycle_slot",
    "tools", "tool_count", "instance_managers", "serves", "implements",
)
# Readiness scope of a signed-in caller who is neither admin: every worker, without the tenant layout.
_MEMBER = "__member__"
# Readiness scope of a platform admin: every worker, every field.
_ALL_TENANTS = "*"

# What a caller who is not signed in gets from readiness and health: the
# fleet's counts, read at most once per this many seconds per API process
# and shared by every such caller. Reading the fleet touches every awake
# tenant's Valkey, so an unauthenticated request never drives that read
# itself.
_ANONYMOUS_COUNTS_TTL_SECONDS = 10.0
_anonymous_counts: Dict[str, Dict[str, Any]] = {}


async def _anonymous_fleet_counts(name: str, read: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    """``read()``'s answer from the last ``_ANONYMOUS_COUNTS_TTL_SECONDS``, else one fresh read off the event loop.

    Concurrent callers share the read in flight; a failed read is not kept,
    so the next caller tries again.
    """
    entry = _anonymous_counts.setdefault(name, {"at": 0.0, "value": None, "pending": None})
    cached: Optional[Dict[str, Any]] = entry["value"]
    if cached is not None and time.monotonic() - entry["at"] < _ANONYMOUS_COUNTS_TTL_SECONDS:
        return cached
    loop = asyncio.get_running_loop()
    pending = entry["pending"]
    if pending is None or pending.done() or pending.get_loop() is not loop:
        async def _refresh() -> Dict[str, Any]:
            value = await asyncio.to_thread(read)
            entry.update(at=time.monotonic(), value=value)
            return value

        pending = entry["pending"] = loop.create_task(_refresh())
    fresh: Dict[str, Any] = await asyncio.shield(pending)
    return fresh


def _readiness_scope(request: Request) -> Optional[str]:
    """Which workers' tenant layout this caller may see.

    ``_ALL_TENANTS`` for a platform admin; the caller's own tenant for a
    ``tenant-admin`` of a product tenant; ``_MEMBER`` for any other
    signed-in caller; None for a caller who is not signed in.
    """
    try:
        from ....core.config import get_config
        from ....core.security.auth import extract_principal
        from ....core.workers.worker_assignment import ASSIGNMENT_UNASSIGNED
        from ..shared.auth import is_platform_admin, is_tenant_admin

        principal = extract_principal(get_config(), request)
        if principal is None:
            return None
        if is_platform_admin(principal):
            return _ALL_TENANTS
        own = normalize_tenant_id(principal.tenant_id)
        if own and own not in (PLATFORM_TARGET, ASSIGNMENT_UNASSIGNED) and is_tenant_admin(principal, own):
            return own
        return _MEMBER
    except Exception as exc:
        logger.warning("worker_readiness_scope_unresolved", error=str(exc))
    return None


def _tenant_workers(all_workers: Dict[str, Any], tenant_id: str) -> Dict[str, Any]:
    """The workers serving ``tenant_id``, by the tenant routing trusts (the seat registry over a seat's own claim)."""
    from ....core.distributed.worker_tenancy import routing_tenants

    trusted = routing_tenants({wid: getattr(info, "assigned_tenant_id", None) for wid, info in all_workers.items()})
    return {wid: info for wid, info in all_workers.items() if trusted.get(wid) == tenant_id}


def _readiness_stats(worker_details: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """System stats over the rows a scoped caller sees (same shape as the fleet stats)."""
    states: Dict[str, int] = {}
    for details in worker_details.values():
        states[details["state"]] = states.get(details["state"], 0) + 1
    capacity = sum(d["max_concurrency"] or 0 for d in worker_details.values())
    active = sum(d["active_commands"] or 0 for d in worker_details.values())
    count = len(worker_details)
    return {
        "total_workers": count,
        "ready_workers": states.get("ready", 0) + states.get("accepting", 0),
        "state_distribution": states,
        "total_capacity": capacity,
        "active_commands": active,
        "utilization_percent": (active / capacity * 100) if capacity > 0 else 0,
        "average_tools_per_worker": sum(d["tool_count"] or 0 for d in worker_details.values()) / count if count else 0,
    }


def _readiness_view(scope: str) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]:
    """(system stats, worker rows) a signed-in caller of ``scope`` sees; reads the fleet, so run off the event loop."""
    from ....core.distributed.worker_readiness import get_readiness_service
    from ....core.distributed.seats.lifecycle import get_lifecycle_service

    readiness_service = get_readiness_service()
    lifecycle_service = get_lifecycle_service()
    # Get individual worker details
    all_workers = readiness_service.get_all_workers()
    if scope not in (_MEMBER, _ALL_TENANTS):
        all_workers = _tenant_workers(all_workers, scope)
    worker_details: Dict[str, Dict[str, Any]] = {}

    for worker_id, worker_info in all_workers.items():
        # Get health metrics from lifecycle service (which reads utilization data)
        health_metrics = lifecycle_service.get_worker_health_metrics(worker_id)
        
        # Calculate uptime from startup time
        uptime_seconds = time.time() - worker_info.startup_time if worker_info.startup_time > 0 else 0
        
        worker_details[worker_id] = {
            'state': worker_info.state.value,
            'serves': list(worker_info.serves or []),
            'implements': list(worker_info.implements or []),
            'active_commands': worker_info.active_commands,
            'max_concurrency': worker_info.max_concurrency,
            'utilization_percent': (worker_info.active_commands / worker_info.max_concurrency * 100) if worker_info.max_concurrency > 0 else 0,
            'tool_count': worker_info.tool_count,
            'mcp_tool_count': worker_info.mcp_tool_count,
            # Detailed roster from the worker:tools side key; registrations
            # that still carry an inline list are honored as-is.
            'tools': readiness_service.get_worker_tools(worker_id) or worker_info.tools,
            'instance_managers': worker_info.instance_managers or {},
            'warmup_completed': worker_info.warmup_completed,
            'warmup_duration_ms': worker_info.warmup_duration_ms,
            'pool_type': worker_info.pool_type,  # ADR-0033: Worker concurrency model
            'last_heartbeat': worker_info.last_heartbeat,
            'heartbeat_age_seconds': time.time() - worker_info.last_heartbeat if worker_info.last_heartbeat > 0 else None,
            
            # Health metrics from lifecycle service (reads utilization data)
            'memory_usage_mb': health_metrics.memory_usage_mb if health_metrics else 0.0,
            'cpu_usage_percent': health_metrics.cpu_usage_percent if health_metrics else 0.0,
            'uptime_seconds': health_metrics.uptime_seconds if health_metrics else uptime_seconds,
            'is_healthy': health_metrics.is_healthy() if health_metrics else True,
            'motet_version': worker_info.motet_version,
            'assigned_tenant_id': worker_info.assigned_tenant_id,
            'lifecycle_backend': worker_info.lifecycle_backend,
            'lifecycle_shelf': worker_info.lifecycle_shelf,
            'lifecycle_snapshot_id': worker_info.lifecycle_snapshot_id,
            'lifecycle_slot': worker_info.lifecycle_slot,
        }
    
    if scope == _MEMBER:
        stats = readiness_service.get_readiness_stats()
        for details in worker_details.values():
            for key in _TENANT_LAYOUT_FIELDS:
                details.pop(key, None)
    elif scope == _ALL_TENANTS:
        stats = readiness_service.get_readiness_stats()
    else:
        # The row's own claim can differ from the trusted tenant it was kept for.
        for details in worker_details.values():
            details['assigned_tenant_id'] = scope
        stats = _readiness_stats(worker_details)
    return stats, worker_details


@router.get(
    "/readiness",
    summary="Get worker readiness status",
    description="Get comprehensive worker readiness status including system stats and individual worker details",
    response_description="Worker readiness status and statistics"
)
async def worker_readiness_status(request: Request):
    """
    Get worker readiness status and statistics.
    
    Returns comprehensive information about all workers including:
    - System-wide readiness statistics
    - Individual worker details (state, served components, utilization)
    - Health metrics (memory, CPU, uptime)
    - Tool inventory per worker
    
    This endpoint is used by monitoring systems and the operations dashboard.
    Without credentials it answers the system statistics only (counts), no
    worker ids, components or inventory, from a fleet read shared by every
    such caller and at most ten seconds old. A signed-in member sees states,
    heartbeats and health for every worker. A platform admin also sees which
    tenant each worker serves, how its seat was started, and its tool and
    MCP inventory. A tenant admin sees only the workers and seats serving its
    own tenant, with those fields, and system stats over them.
    """
    try:
        scope = await asyncio.to_thread(_readiness_scope, request)
        if scope is None:
            # Not signed in: the fleet's counts, nothing that names a worker.
            from ....core.distributed.worker_readiness import get_readiness_service

            stats = await _anonymous_fleet_counts("readiness", lambda: get_readiness_service().get_readiness_stats())
            worker_details: Dict[str, Dict[str, Any]] = {}
        else:
            stats, worker_details = await asyncio.to_thread(_readiness_view, scope)
        return JSONResponse({
            'status': 'success',
            'timestamp': datetime.now().isoformat(),
            'system_stats': stats,
            'workers': worker_details
        })
        
    except Exception as e:
        logger.error("Failed to get worker readiness status", error=str(e), exc_info=True)
        return JSONResponse({
            'status': 'error',
            'error': str(e),
            'timestamp': datetime.now().isoformat()
        })


@router.post(
    "/ensure-seat",
    summary="Ensure a tenant worker seat",
    description=(
        "Wake or claim one worker seat for a provisioned tenant compute domain. "
        "On Firecracker, restores a tenant snapshot (already claimed) or a blank "
        "golden then claims it. "
        "On Docker, claims an already-running blank worker. Dispatched to the "
        "lifecycle management worker. Requires admin."
    ),
    response_description="Seat worker id and restore/claim path",
    responses={
        200: {"description": "Seat is listening and assigned to the tenant"},
        401: {"description": "Unauthorized"},
        403: {"description": "Admin required"},
        408: {"description": "Ensure-seat timed out"},
        500: {"description": "Ensure-seat failed"},
    },
)
async def ensure_tenant_seat(
    request: WorkerEnsureSeatRequest,
    principal: Principal = Depends(get_current_principal),
):
    """
    Ensure a listening worker is assigned to the tenant.

    Dispatches ``core.ensure_tenant_seat`` to the lifecycle management
    worker. Firecracker wakes seats; Docker claims a running blank.

    Args:
        request: Tenant id, optional seat id, timeout
        principal: Authenticated principal (admin required)

    Returns:
        Seat result with worker_id and path (already_seated, restore_tenant,
        restore_blank_and_claim, or claim_running_blank)
    """
    require_platform_admin(principal, detail=_LIFECYCLE_ADMIN_DETAIL)
    note_platform_action(principal, request.tenant_id)
    try:
        payload = await run_lifecycle_command(
            "core.ensure_tenant_seat",
            {
                "tenant_id": request.tenant_id,
                "worker_id": request.worker_id,
                "timeout_seconds": request.timeout_seconds,
            },
            principal,
            timeout_seconds=request.timeout_seconds,
            action="worker_ensure_seat",
        )
        return JSONResponse({
            "status": "success",
            "tenant_id": request.tenant_id,
            "result": payload,
            "timestamp": datetime.now().isoformat(),
        })
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Failed to ensure tenant seat",
            tenant_id=request.tenant_id,
            error=str(e),
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=f"Failed to ensure tenant seat: {str(e)}")


@router.post(
    "/{worker_id}/terminate",
    summary="Terminate a specific worker",
    description="Terminate a worker with specified reason and method (requires API key authentication)",
    response_description="Termination result"
)
async def terminate_worker(
    worker_id: str,
    request: WorkerTerminateRequest,
    principal: Principal = Depends(get_current_principal)
):
    """
    Terminate a specific worker.
    
    Allows manual termination of a worker with configurable method:
    - `graceful_shutdown`: SIGTERM and wait for the process to exit
    - `forced_kill`: SIGKILL
    - `docker_restart`: restart the worker container via the lifecycle backend
    
    Requires authentication (destructive operation).
    
    Args:
        worker_id: ID of the worker to terminate
        request: Termination request with reason, method, and timeout
        principal: Authenticated principal (from JWT, service account, or headers)
        
    Returns:
        Termination result with success status and details
    """
    
    try:
        from ....core.distributed.seats.lifecycle import (
            get_lifecycle_service,
            TerminationReason,
            TerminationMethod,
        )

        require_platform_admin(principal, detail=_LIFECYCLE_ADMIN_DETAIL)

        # Validate inputs
        try:
            termination_reason = TerminationReason(request.reason)
            termination_method = TerminationMethod(request.method)
        except ValueError as e:
            raise HTTPException(
                status_code=400,
                detail={
                    'error': f'Invalid parameter: {e}',
                    'valid_reasons': [r.value for r in TerminationReason],
                    'valid_methods': [m.value for m in TerminationMethod],
                },
            )
        
        lifecycle_service = get_lifecycle_service()
        result = lifecycle_service.terminate_worker(
            worker_id=worker_id,
            reason=termination_reason,
            method=termination_method,
            timeout_seconds=request.timeout_seconds
        )
        logger.info(
            "admin_audit",
            action="worker_terminated",
            worker_id=worker_id,
            reason=request.reason,
            method=request.method,
            principal_id=principal.id,
            tenant_id=principal.tenant_id,
        )
        
        return JSONResponse({
            'status': 'success',
            'termination_result': result,
            'timestamp': datetime.now().isoformat()
        })
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to terminate worker", worker_id=worker_id, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to terminate worker: {str(e)}")


@router.post(
    "/{worker_id}/claim",
    summary="Claim a blank worker for a tenant",
    description=(
        "Convert a blank checkout-pool worker into a tenant worker (one-way checkout). "
        "The worker re-registers with the tenant assignment, narrows event subscriptions, "
        "registers the tenant's MCP servers' tools, adopts the tenant discovery catalog, and loads the "
        "tenant's bundles. The tenant must already have a provisioned compute domain. "
        "Requires admin."
    ),
    response_description="Per-step claim results from the worker",
    responses={
        200: {"description": "Worker claimed"},
        401: {"description": "Unauthorized"},
        403: {"description": "Admin required"},
        404: {"description": "Worker not found"},
        408: {"description": "Claim timed out"},
        409: {"description": "Worker is not in the blank checkout pool"},
        500: {"description": "Claim failed"},
    },
)
async def claim_worker(
    worker_id: str,
    request: WorkerClaimRequest,
    principal: Principal = Depends(get_current_principal),
):
    """
    Claim a blank checkout-pool worker for a tenant.

    Dispatches the ``core.claim_tenant_worker`` command pinned to the target
    worker. The claim is one-way: a claimed worker never returns to the blank
    pool (recycle by terminating the process).

    Args:
        worker_id: ID of the blank worker to claim
        request: Claim request with the tenant id and wait timeout
        principal: Authenticated principal (admin required)

    Returns:
        Claim result with per-step details (assignment, events, MCP, discovery, bundles)
    """
    require_platform_admin(principal, detail=_LIFECYCLE_ADMIN_DETAIL)
    note_platform_action(principal, request.tenant_id)

    try:
        from ....core.distributed.worker_readiness import get_readiness_service

        worker_info = get_readiness_service().get_all_workers().get(worker_id)
    except Exception as e:
        logger.error("claim_worker_readiness_lookup_failed", worker_id=worker_id, error=str(e))
        raise HTTPException(status_code=500, detail=f"Worker lookup failed: {e}")

    if worker_info is None:
        raise HTTPException(status_code=404, detail=f"Worker '{worker_id}' not found")
    assigned = getattr(worker_info, "assigned_tenant_id", None)
    if assigned != "unassigned":
        raise HTTPException(
            status_code=409,
            detail=(
                f"Worker '{worker_id}' is not in the blank checkout pool "
                f"(assigned_tenant_id={assigned!r}); checkout is one-way"
            ),
        )

    try:
        from motet.core.commands.command_type_registry import command_type_registry
        from motet.core.commands.distributed import DistributedCommand
        from ....core.workers import global_invoker

        DistributedCommand._ensure_commands_registered()
        reg = command_type_registry.get("core.claim_tenant_worker")
        if reg is None or reg.data_class is None:
            raise HTTPException(
                status_code=500, detail="claim_tenant_worker command is not registered"
            )

        try:
            data_instance = reg.data_class.model_validate(
                {"tenant_id": request.tenant_id, "requested_by": principal.id or ""}
            )
        except Exception as ve:
            raise HTTPException(status_code=422, detail=f"Invalid claim payload: {ve}")

        project_id, tenant_id, principal_id = lifecycle_command_identity(principal)
        task_id = str(uuid.uuid4())
        command = reg.implementation(
            task_id=task_id,
            conversation_id=f"worker-claim-{task_id}",
            tenant_id=tenant_id,
            project_id=project_id,
            principal_id=principal_id,
            data=data_instance,
            target_worker_id=worker_id,
            timeout_seconds=request.timeout_seconds,
        )

        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(global_invoker.execute_command, command),
                timeout=float(request.timeout_seconds),
            )
        except asyncio.TimeoutError:
            raise HTTPException(
                status_code=408,
                detail=f"Worker claim timed out after {request.timeout_seconds}s",
            )

        if isinstance(result, dict) and result.get("status") == "error":
            raise HTTPException(
                status_code=500,
                detail=f"Worker claim failed: {result.get('message') or result.get('error') or result}",
            )

        logger.info(
            "admin_audit",
            action="worker_claimed",
            worker_id=worker_id,
            tenant_id=request.tenant_id,
            principal_id=principal.id,
        )
        return JSONResponse({
            "status": "success",
            "worker_id": worker_id,
            "tenant_id": request.tenant_id,
            "result": result,
            "timestamp": datetime.now().isoformat(),
        })
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to claim worker", worker_id=worker_id, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to claim worker: {str(e)}")


@router.post(
    "/{worker_id}/start",
    summary="Start a specific worker",
    description="Start a worker container by worker ID (requires authentication)",
    response_description="Start result",
    responses={
        200: {"description": "Worker started"},
        401: {"description": "Unauthorized"},
        404: {"description": "Worker container not found"},
        500: {"description": "Start failed"},
    },
)
async def start_worker(
    worker_id: str,
    principal: Principal = Depends(get_current_principal),
):
    """
    Start a specific worker.

    Requires authentication (destructive operation).
    """
    try:
        require_platform_admin(principal, detail=_LIFECYCLE_ADMIN_DETAIL)
        from motet.core.commands.builtin.worker_lifecycle import WorkerLifecycleAction
        from ....core.workers import global_invoker

        command = _build_lifecycle_command(
            worker_id, WorkerLifecycleAction.START, principal
        )

        result = await asyncio.to_thread(
            global_invoker.execute_command,
            command,
            PLATFORM_TARGET,
        )
        normalized = _normalize_lifecycle_result(result)

        if normalized.get("status") == "error":
            raise HTTPException(
                status_code=404,
                detail=_lifecycle_error_message(normalized, "Failed to start worker"),
            )

        return JSONResponse({
            'status': 'success',
            'start_result': normalized.get("data", normalized),
            'timestamp': datetime.now().isoformat()
        })

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to start worker", worker_id=worker_id, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to start worker: {str(e)}")


@router.post(
    "/{worker_id}/stop",
    summary="Stop a specific worker",
    description="Stop a worker container by worker ID (requires authentication)",
    response_description="Stop result",
    responses={
        200: {"description": "Worker stopped"},
        401: {"description": "Unauthorized"},
        404: {"description": "Worker container not found"},
        500: {"description": "Stop failed"},
    },
)
async def stop_worker(
    worker_id: str,
    principal: Principal = Depends(get_current_principal),
):
    """
    Stop a specific worker.

    Requires authentication (destructive operation).
    """
    try:
        require_platform_admin(principal, detail=_LIFECYCLE_ADMIN_DETAIL)
        from motet.core.commands.builtin.worker_lifecycle import WorkerLifecycleAction
        from ....core.workers import global_invoker

        command = _build_lifecycle_command(
            worker_id, WorkerLifecycleAction.STOP, principal
        )

        result = await asyncio.to_thread(
            global_invoker.execute_command,
            command,
            PLATFORM_TARGET,
        )
        normalized = _normalize_lifecycle_result(result)

        if normalized.get("status") == "error":
            raise HTTPException(
                status_code=404,
                detail=_lifecycle_error_message(normalized, "Failed to stop worker"),
            )

        return JSONResponse({
            'status': 'success',
            'stop_result': normalized.get("data", normalized),
            'timestamp': datetime.now().isoformat()
        })

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to stop worker", worker_id=worker_id, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to stop worker: {str(e)}")


@router.post(
    "/{worker_id}/restart",
    summary="Restart a specific worker",
    description="Restart a worker container by worker ID (requires authentication)",
    response_description="Restart result",
    responses={
        200: {"description": "Worker restarted"},
        401: {"description": "Unauthorized"},
        404: {"description": "Worker container not found"},
        500: {"description": "Restart failed"},
    },
)
async def restart_worker(
    worker_id: str,
    principal: Principal = Depends(get_current_principal),
):
    """
    Restart a specific worker.

    Requires authentication (destructive operation).
    """
    try:
        require_platform_admin(principal, detail=_LIFECYCLE_ADMIN_DETAIL)
        from motet.core.commands.builtin.worker_lifecycle import WorkerLifecycleAction
        from ....core.workers import global_invoker

        command = _build_lifecycle_command(
            worker_id, WorkerLifecycleAction.RESTART, principal
        )

        result = await asyncio.to_thread(
            global_invoker.execute_command,
            command,
            PLATFORM_TARGET,
        )
        normalized = _normalize_lifecycle_result(result)

        if normalized.get("status") == "error":
            raise HTTPException(
                status_code=404,
                detail=_lifecycle_error_message(normalized, "Failed to restart worker"),
            )

        return JSONResponse({
            'status': 'success',
            'restart_result': normalized.get("data", normalized),
            'timestamp': datetime.now().isoformat()
        })

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to restart worker", worker_id=worker_id, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to restart worker: {str(e)}")


def _worker_health_view(signed_in: bool) -> Dict[str, Any]:
    """The health answer (no timestamp): counts, and per-worker metrics when ``signed_in``; run off the event loop."""
    from ....core.distributed.seats.lifecycle import get_lifecycle_service
    from ....core.distributed.worker_readiness import get_readiness_service

    lifecycle_service = get_lifecycle_service()
    all_workers = get_readiness_service().get_all_workers()
    worker_health: Dict[str, Dict[str, Any]] = {}
    unhealthy_workers: List[str] = []
    for worker_id in all_workers.keys():
        metrics = lifecycle_service.get_worker_health_metrics(worker_id)
        if metrics:
            term_reason = metrics.get_termination_reason()
            worker_health[worker_id] = {
                'healthy': metrics.is_healthy(),
                'last_heartbeat': metrics.last_heartbeat,
                'heartbeat_age_seconds': time.time() - metrics.last_heartbeat,
                'active_tasks': metrics.active_tasks,
                'memory_usage_mb': metrics.memory_usage_mb,
                'cpu_usage_percent': metrics.cpu_usage_percent,
                'uptime_seconds': metrics.uptime_seconds,
                'termination_reason': term_reason.value if term_reason is not None else None,
            }
            if not metrics.is_healthy():
                unhealthy_workers.append(worker_id)
    body: Dict[str, Any] = {
        'status': 'success',
        'total_workers': len(worker_health),
        'healthy_workers': len(worker_health) - len(unhealthy_workers),
        'unhealthy_workers': len(unhealthy_workers),
    }
    if signed_in:
        body['unhealthy_worker_ids'] = unhealthy_workers
        body['worker_health'] = worker_health
    return body


@router.get(
    "/health",
    summary="Get worker health status",
    description="Get health status of all workers including metrics and unhealthy worker identification",
    response_description="Health status for all workers"
)
async def get_worker_health(request: Request):
    """
    Get health status of all workers.
    
    Returns comprehensive health metrics for all workers including:
    - Overall health status (healthy/unhealthy)
    - Heartbeat status and age
    - Task success rate
    - Active and stuck tasks
    - Memory and CPU usage
    - Error counts
    - Uptime
    - Termination reason (if unhealthy)
    
    This endpoint is used for health monitoring and alerting. Without
    credentials it answers the counts only (total, healthy, unhealthy),
    from a fleet read shared by every such caller and at most ten seconds
    old; a signed-in caller gets the per-worker metrics and the unhealthy
    ids, read for its request.
    """
    try:
        signed_in = await asyncio.to_thread(_readiness_scope, request) is not None
        if signed_in:
            body = await asyncio.to_thread(_worker_health_view, True)
        else:
            body = dict(await _anonymous_fleet_counts("health", lambda: _worker_health_view(False)))
        body['timestamp'] = datetime.now().isoformat()
        return JSONResponse(body)
        
    except Exception as e:
        logger.error("Failed to get worker health", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to get worker health: {str(e)}")


@router.post(
    "/terminate-unhealthy",
    summary="Terminate all unhealthy workers",
    description="Automatically terminate all workers that are identified as unhealthy (requires API key authentication)",
    response_description="Termination results for all unhealthy workers"
)
async def terminate_unhealthy_workers(
    principal: Principal = Depends(get_current_principal),
):
    """
    Automatically terminate all unhealthy workers.
    
    Identifies all workers that fail health checks and terminates them automatically.
    Useful for automated recovery and maintenance operations.
    
    Destructive: an admin, or the platform's configured API key (which
    authenticates as its own principal), may call it; any other caller is 403.

    Args:
        principal: The authenticated caller (a JWT, or a matching X-API-Key)
        
    Returns:
        Termination results for all unhealthy workers including success/failure counts
    """
    from ..shared.auth import is_platform_admin

    is_api_key = (getattr(principal, "claims", None) or {}).get("type") == "api_key"
    if not (is_platform_admin(principal) or is_api_key):
        raise HTTPException(status_code=403, detail="Terminating workers needs the platform role or the platform API key")
    
    try:
        from ....core.distributed.seats.lifecycle import get_lifecycle_service
        
        lifecycle_service = get_lifecycle_service()
        results = lifecycle_service.auto_terminate_unhealthy_workers()
        
        successful_terminations = [r for r in results if r.get('success')]
        failed_terminations = [r for r in results if not r.get('success')]
        
        return JSONResponse({
            'status': 'success',
            'timestamp': datetime.now().isoformat(),
            'total_terminations': len(results),
            'successful_terminations': len(successful_terminations),
            'failed_terminations': len(failed_terminations),
            'termination_results': results
        })
        
    except Exception as e:
        logger.error("Failed to terminate unhealthy workers", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to terminate unhealthy workers: {str(e)}")


@router.get(
    "/termination-history",
    summary="Get worker termination history",
    description="Get historical records of worker terminations (requires API key authentication)",
    response_description="List of historical worker terminations"
)
async def get_termination_history(
    limit: int = 50,
    principal: Principal = Depends(get_current_principal)
):
    """
    Get history of worker terminations.
    
    Returns historical records of worker terminations including:
    - Worker ID
    - Termination timestamp
    - Termination reason
    - Termination method
    - Success status
    
    Useful for debugging and understanding worker lifecycle issues.
    
    Requires authentication.
    
    Args:
        limit: Maximum number of records to return (default: 50)
        principal: Authenticated principal (from JWT, service account, or headers)
        
    Returns:
        List of termination history records
    """
    
    try:
        from ....core.distributed.seats.lifecycle import get_lifecycle_service
        
        lifecycle_service = get_lifecycle_service()
        history = lifecycle_service.get_termination_history(limit)
        
        return JSONResponse({
            'status': 'success',
            'timestamp': datetime.now().isoformat(),
            'termination_history': history,
            'total_records': len(history)
        })
        
    except Exception as e:
        logger.error("Failed to get termination history", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to get termination history: {str(e)}")


class ManagerInstances(BaseModel):
    """How many inference processes a manager runs, and how many are alive."""

    total: int = Field(0, description="Inference processes the manager started", json_schema_extra={"example": 2})
    healthy: int = Field(0, description="Processes that are alive", json_schema_extra={"example": 2})
    unhealthy: int = Field(0, description="Processes that have exited", json_schema_extra={"example": 0})


class ManagerStats(BaseModel):
    """A manager's request counters since it started."""

    total_requests: int = Field(0, description="Requests the manager has taken", json_schema_extra={"example": 120})
    active_requests: int = Field(0, description="Requests in flight now", json_schema_extra={"example": 1})
    errors: int = Field(0, description="Requests that failed", json_schema_extra={"example": 0})
    uptime_seconds: float = Field(0.0, description="Seconds since the manager started", json_schema_extra={"example": 3600.0})


class ManagerResources(BaseModel):
    """What a manager process uses on its host."""

    memory_mb: float = Field(0.0, description="Resident memory of the manager process, in MB", json_schema_extra={"example": 512.0})
    cpu_percent: float = Field(0.0, description="CPU use of the manager process, in percent", json_schema_extra={"example": 3.5})


class ManagerEntry(BaseModel):
    """One local-inference manager: its identity, the workers it serves, health and counters."""

    manager_id: str = Field(..., description="The manager's id, the one workers route local inference to", json_schema_extra={"example": "local-inference-default"})
    tenant_id: str = Field(..., description="The organization the manager serves", json_schema_extra={"example": "acme"})
    served_workers: List[str] = Field(default_factory=list, description="Workers whose readiness row names this manager", json_schema_extra={"example": ["core_w1"]})
    worker_id: str = Field(..., description="The process tag the manager started under; not a served worker", json_schema_extra={"example": "local-inference"})
    type: str = Field(..., description="Manager type: local_inference", json_schema_extra={"example": "local_inference"})
    status: str = Field(..., description="starting | running | stopping | stopped | error, or stale when the manager has not reported within its status lifetime", json_schema_extra={"example": "running"})
    pid: Optional[int] = Field(None, description="The manager's process id", json_schema_extra={"example": 4242})
    last_update: float = Field(..., description="Unix time of the manager's last report", json_schema_extra={"example": 1794000000.0})
    instances: ManagerInstances = Field(..., description="The manager's inference processes")
    stats: ManagerStats = Field(..., description="Request counters")
    resources: ManagerResources = Field(..., description="Memory and CPU of the manager process")
    metadata: Dict[str, Any] = Field(default_factory=dict, description="What else the manager reports about itself (loaded models, queue depth)", json_schema_extra={"example": {"models": ["qwen2.5-7b"]}})


class ManagersStatusResponse(BaseModel):
    """The local-inference managers the caller may see, keyed by ``{manager_id}-{type}``."""

    status: str = Field("success", description="Always success on a 200", json_schema_extra={"example": "success"})
    managers: Dict[str, ManagerEntry] = Field(default_factory=dict, description="Managers keyed by ``{manager_id}-{type}``; empty when no local-inference manager runs")
    timestamp: float = Field(..., description="Unix time the answer was built", json_schema_extra={"example": 1794000000.0})


@router.get(
    "/managers/status",
    response_model=ManagersStatusResponse,
    summary="Local-inference managers and their health",
    description=(
        "The local-inference managers that report to this deployment: the workers each serves, "
        "its inference processes, request counters and resource use. A manager that has stopped "
        "reporting reads ``stale``. A platform admin gets every organization's and the platform's, "
        "or one organization's with ``tenant_id``; any other caller gets their own organization's. "
        "A deployment that runs no local inference answers an empty ``managers``."
    ),
    response_description="Managers keyed by manager id and type",
    responses={
        200: {"description": "The managers the caller may see (possibly none)"},
        401: {"description": "No valid credentials"},
        403: {"description": "A caller who is not a platform admin named another organization"},
        500: {"description": "The manager registry could not be read"},
    },
)
async def get_managers_status(
    tenant_id: Optional[str] = Query(
        None,
        description="The organization whose managers to return. A platform admin may name any organization and "
                    "gets every organization's when omitted; any other caller gets their own.",
        json_schema_extra={"example": "acme"},
    ),
    principal: Principal = Depends(get_current_principal),
) -> ManagersStatusResponse:
    """
    Report the local-inference managers and their health.

    A platform admin sees every organization's managers and the platform's,
    or one organization's with ``tenant_id``; any other caller sees the
    managers of their own organization, and is refused (403) another's.
    Each manager names its organization (``tenant_id``) and the workers whose
    readiness row names it (``served_workers``).

    **Authentication:** JWT or service account. ``/readiness`` and
    ``/health`` stay unauthenticated for process probes.
    """
    from ....core.distributed.manager_status import ManagerStatusRegistry
    from ....core.distributed.worker_readiness import WorkerReadinessService

    from ..shared.auth import is_platform_admin

    asked = normalize_tenant_id(tenant_id)
    own = normalize_tenant_id(principal.tenant_id)
    tenants: Optional[List[str]]
    if is_platform_admin(principal):
        tenants = [asked] if asked else None
    elif asked and asked != own:
        raise HTTPException(status_code=403, detail="You can see the managers of your own organization only")
    else:
        tenants = [own] if own else []

    try:
        registry = ManagerStatusRegistry()
        all_statuses = registry.get_statuses_by_tenant(tenants)

        # A manager cannot name the workers it serves: they post to its
        # streams anonymously. The served set is each worker's published
        # local_inference_manager_id, inverted.
        served_by_manager: Dict[str, List[str]] = {}
        for w in WorkerReadinessService().get_all_workers().values():
            if w.local_inference_manager_id:
                served_by_manager.setdefault(w.local_inference_manager_id, []).append(w.worker_id)

        managers: Dict[str, ManagerEntry] = {}
        for manager_tenant, mgr_status in all_statuses:
            manager_id = mgr_status.manager_id
            # The manager's own worker_id is the tag it started under, never a served worker.
            served_workers = sorted(served_by_manager.get(manager_id, [])) or list(mgr_status.served_workers)
            managers[f"{manager_id}-{mgr_status.manager_type.value}"] = ManagerEntry(
                manager_id=manager_id,
                tenant_id=manager_tenant,
                served_workers=served_workers,
                worker_id=mgr_status.worker_id,
                type=mgr_status.manager_type.value,
                status="stale" if registry.is_stale(mgr_status) else mgr_status.status,
                pid=mgr_status.pid,
                last_update=mgr_status.last_update,
                instances=ManagerInstances(
                    total=mgr_status.instances_total,
                    healthy=mgr_status.instances_healthy,
                    unhealthy=mgr_status.instances_unhealthy,
                ),
                stats=ManagerStats(
                    total_requests=mgr_status.total_requests,
                    active_requests=mgr_status.active_requests,
                    errors=mgr_status.errors,
                    uptime_seconds=mgr_status.uptime_seconds,
                ),
                resources=ManagerResources(
                    memory_mb=mgr_status.memory_mb,
                    cpu_percent=mgr_status.cpu_percent,
                ),
                metadata=mgr_status.metadata,
            )

        return ManagersStatusResponse(status="success", managers=managers, timestamp=time.time())

    except Exception as e:
        logger.error("Failed to get manager status", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to get manager status: {str(e)}")
