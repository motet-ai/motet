"""
Motet - Schedule API

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    Schedule API for the Motet distributed framework.
    Provides REST API endpoints for schedule management and execution.

Dependencies:
    - fastapi: Web framework for REST API
    - pydantic: Data validation and serialization
    - datetime: Time and date handling
    - Schedule management system

Usage:
    from motet.interfaces.api.v1.schedules import router
    
    # Include in FastAPI app
    app.include_router(router)

Notes:
    - Provides comprehensive schedule management
    - Includes CRUD operations for schedules
    - Supports cron expressions and one-time schedules
    - Integrates with distributed command system
    - Delayed schedules accept scheduled_at (absolute ISO 8601) or delay_seconds (relative)
    - max_executions and recurring_until stop a schedule after that many runs or
      after that time (completed when the last run is recorded, expired when the
      hourly cleanup finds it past its end); a recurring_until without an offset
      is UTC and must be in the future. List and detail show
      execution_count beside max_executions and recurring_until
    - command_data is validated against the target command's data class on create; a
      schedule is immutable and may be recurring, so a payload that only fails at
      execution time would keep failing on every firing
    - A core command as the target must be one any member may run
      (``api_exposure.schedule_target_refusal``): create answers 400 for a
      platform or runtime command, and ``command-types`` lists none
    - tenant_id and created_by on create are names, not permission (issue #214).
      Foreign values 403 unless is_platform_admin; lists default to the
      caller's tenant.
    - A schedule belongs to the principal that created it. Get, cancel,
      delete, suspend and resume answer 404 for another member's schedule
      (never saying whether it exists); the list shows the caller's own. A
      tenant admin sees and changes every schedule in its tenant, a platform
      admin in any.
    - Resume takes a paused schedule and one that ended failed. A failed
      schedule starts again with no failed runs counted and counts toward
      the schedule caps again: 409 when that would pass one.
    - A schedule stores no roles (``principal_roles`` in ``schedule_context``
      is dropped): each run carries the roles its owner holds when it fires,
      read from the identity provider.
    - List and stats accept optional tenant_id / project_id for the manage-app
      scope selector; the tenant goes through require_tenant_access, and the
      project filters inside it (omitted is every project).
    - ``mine=true`` on the list holds a tenant or platform admin to its own
      schedules too, for Chat Explorer's Automations view. The list and the
      detail show a schedule the same way (``_schedule_view``; the detail
      adds ``command_data``), with ``last_error``, the ``conversation_id``
      the schedule was made in and a ``summary`` (the last user message of
      an agent turn, or the tool a tool run calls), so a person can tell
      their schedules apart.
    - A list row and the detail also carry ``created_by``, ``made_by`` (who
      made it: the owner, or a platform admin who made it for them, whose
      runs then get none of the owner's Lockbox entries), ``target`` (the
      digest of what the schedule runs) and ``accounts``: for the caller's
      own schedule that can still fire (``requests.own_schedule``'s rule),
      what its runs need of their accounts (``scheduling.accounts``),
      with the Lockbox read once per project; ``[]`` for any other
      schedule, ``None`` when the Lockbox cannot be read (logged), so the
      schedules still list. The list carries ``principals``, the names of
      the people its schedules run as (``created_by``), for Manage's "Runs as".
"""

from typing import Dict, List, Optional, Any
from datetime import datetime, timezone
import asyncio

import structlog
from fastapi import APIRouter, HTTPException, Query, Depends
from pydantic import BaseModel, Field, field_validator

from ..shared.auth import (
    is_platform_admin,
    is_tenant_admin,
    get_current_principal,
    require_tenant_access,
)
from ..shared.models import PrincipalLabel
from ..shared.principals import resolve_principals
from ..shared.scope import ManageAppScope, get_manage_app_scope
from ....core.types import Principal
from ....core.orchestration.scheduling.manager import ScheduledCommandManager
from ....core.orchestration.scheduling.models import (
    ScheduleFilter, ScheduleMetadata, ScheduleStatus, ScheduleType, schedule_target_digest,
)

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/schedules", tags=["schedules"])

# Initialize schedule manager
schedule_manager = ScheduledCommandManager()


def _utc_now_naive_iso() -> str:
    """The current UTC time as ISO 8601 without an offset, the format these responses carry."""
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def _manages_tenant_schedules(principal: Principal, tenant_id: Optional[str]) -> bool:
    """True when the caller sees every schedule of ``tenant_id``: its tenant admin, or a platform admin."""
    return is_platform_admin(principal) or is_tenant_admin(principal, tenant_id)


def _require_schedule_access(principal: Principal, schedule: ScheduleMetadata) -> None:
    """403 for another tenant's schedule; 404 for another member's in the caller's own tenant.

    A schedule is its creator's. The 404 never says whether a schedule by
    that id exists for someone else.
    """
    if not schedule.tenant_id:
        if not is_platform_admin(principal):
            raise HTTPException(
                status_code=403,
                detail="Not authorized to access another tenant",
            )
        return
    require_tenant_access(principal, schedule.tenant_id)
    if _manages_tenant_schedules(principal, schedule.tenant_id):
        return
    if (schedule.created_by or "") != (principal.id or ""):
        raise HTTPException(status_code=404, detail=f"Schedule {schedule.schedule_id} not found")

SUMMARY_CHARS = 160


def _schedule_summary(schedule: ScheduleMetadata) -> Optional[str]:
    """What the schedule does in a line: an agent turn's last user message, or the tool a tool run calls."""
    data = (schedule.metadata or {}).get("original_command_data")
    if not isinstance(data, dict):
        return None
    text = ""
    for message in reversed(data.get("messages") or []):
        if isinstance(message, dict) and message.get("role") == "user":
            text = str(message.get("content") or "")
            break
    if not text:
        text = str(data.get("tool_name") or "")
    text = " ".join(text.split())
    if len(text) > SUMMARY_CHARS:
        text = text[: SUMMARY_CHARS - 1].rstrip() + "…"
    return text or None


#: The command a schedule runs when it runs a saved workflow.
WORKFLOW_COMMAND = "core.workflow_execution"


def _schedule_workflow_id(schedule: ScheduleMetadata) -> Optional[str]:
    """The saved workflow a schedule runs, for one that runs ``core.workflow_execution``; None for any other."""
    if schedule.command_type != WORKFLOW_COMMAND:
        return None
    data = (schedule.metadata or {}).get("original_command_data")
    workflow_id = data.get("workflow_id") if isinstance(data, dict) else None
    return str(workflow_id) if workflow_id else None


def _schedule_conversation_id(schedule: ScheduleMetadata) -> Optional[str]:
    """The conversation the schedule was created in, when it was made from one."""
    context = (schedule.metadata or {}).get("distributed_context")
    if not isinstance(context, dict):
        return None
    return str(context.get("conversation_id") or "") or None


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def _schedule_view(schedule: ScheduleMetadata) -> Dict[str, Any]:
    """A schedule as the list and the detail show it (the detail adds its command_data)."""
    context = (schedule.metadata or {}).get("distributed_context")
    context_meta = context.get("metadata") if isinstance(context, dict) else None
    return {
        "schedule_id": schedule.schedule_id,
        "name": schedule.name or None,
        "command_type": schedule.command_type,
        "schedule_type": schedule.schedule_type.value,
        "status": schedule.status.value,
        "created_at": _iso(schedule.created_at),
        "scheduled_at": _iso(schedule.scheduled_at),
        "next_execution_at": _iso(schedule.next_execution_at),
        "last_execution_at": _iso(schedule.last_execution_at),
        "execution_count": schedule.execution_count,
        "max_executions": schedule.max_executions,
        "recurring_until": _iso(schedule.recurring_until),
        "consecutive_failures": schedule.consecutive_failures,
        "max_consecutive_failures": schedule.max_consecutive_failures,
        "last_error": schedule.last_error,
        "tenant_id": schedule.tenant_id,
        "created_by": schedule.created_by,
        # Who made it: the owner, or a platform admin who made it for them (its runs then use none of their accounts).
        "made_by": schedule.made_by or None,
        "conversation_id": _schedule_conversation_id(schedule),
        "summary": _schedule_summary(schedule),
        # The saved workflow it runs, so a screen can name it.
        "workflow_id": _schedule_workflow_id(schedule),
        # The digest of what it runs, which its creator's approval of it for an account names.
        "target": schedule_target_digest(schedule),
        # Worker targeting info
        "target_worker_id": schedule.target_worker_id,
        "preferred_worker_ids": schedule.preferred_worker_ids,
        "worker_affinity": schedule.worker_affinity,
        "avoid_worker_ids": schedule.avoid_worker_ids,
        # Schedule-specific info
        "cron_expression": schedule.cron_expression,
        "timezone": schedule.timezone,
        "interval_seconds": schedule.interval_seconds,
        "timeout_seconds": schedule.timeout_seconds,
        "priority": schedule.priority,
        "schedule_context": context_meta or None,
    }


_LIVE = (ScheduleStatus.ACTIVE, ScheduleStatus.PAUSED)


async def _read_accounts(principal: Principal, tenant_id: str,
                         schedules: List[ScheduleMetadata]) -> Dict[str, List[Dict[str, Any]]]:
    """``{schedule_id: accounts}`` for each of the caller's own schedules that can still fire
    (``scheduling.accounts.schedule_accounts``). The Lockbox is read once per project: which entries the caller
    has connected, and whether the project lets the agent's own code use them. Raises what the Lockbox raises."""
    import asyncio

    from ....core.orchestration.scheduling.accounts import schedule_accounts
    from ....core.orchestration.scheduling.requests import is_own_schedule
    from ....core.security.lockbox import STATE_CONNECTED, get_lockbox, person_refusal
    from ....core.security.lockbox_services import proxy_parts
    from ....core.security.lockbox_uses import DEFAULT_PROJECT

    own = [s for s in schedules if s.status in _LIVE and is_own_schedule(s, tenant_id, s.project_id, principal.id)]
    if not own or person_refusal(tenant_id, principal.id):
        return {}
    lockbox = get_lockbox()
    projects: Dict[str, Any] = {}
    found: Dict[str, List[Dict[str, Any]]] = {}
    for schedule in own:
        project = schedule.project_id or DEFAULT_PROJECT
        if project not in projects:
            connected: Dict[str, str] = {}
            for entry in sorted(proxy_parts(tenant_id)):
                described = await lockbox.describe(entry, tenant_id, project, principal.id)
                if described.state == STATE_CONNECTED:
                    connected[entry] = described.title
            allowed = await asyncio.to_thread(lockbox.project_allows_code, tenant_id, project)
            projects[project] = (connected, allowed)
        connected, allowed = projects[project]
        found[schedule.schedule_id] = await asyncio.to_thread(schedule_accounts, schedule, connected,
                                                              code_allowed=allowed)
    return found


async def _with_accounts(principal: Principal, tenant_id: str, schedules: List[ScheduleMetadata],
                         views: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Each view with ``accounts``: what its runs need of the caller's accounts, for the caller's own schedules
    that can still fire; ``[]`` for any other; ``None`` for all when the Lockbox cannot be read (logged), so the
    schedules still show."""
    try:
        read = await _read_accounts(principal, tenant_id, schedules)
    except Exception as exc:
        logger.error("schedule_accounts_not_read", tenant_id=tenant_id, principal_id=principal.id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return [{**view, "accounts": None} for view in views]
    return [{**view, "accounts": read.get(view["schedule_id"], [])} for view in views]


class ScheduleListResponse(BaseModel):
    """Response model for schedule listing."""
    total_schedules: int = Field(..., description="Total number of schedules matching the filter")
    schedules: List[Dict[str, Any]] = Field(..., description="List of schedule summary objects")
    last_updated: str = Field(..., description="ISO 8601 timestamp of the most recent schedule update")
    principals: Dict[str, PrincipalLabel] = Field(
        default_factory=dict, description="Names of the people the listed schedules run as, by principal id")

class ScheduleDetailResponse(BaseModel):
    """Response model for individual schedule details."""
    schedule: Dict[str, Any] = Field(..., description="Full schedule configuration and status, with its run count, last run and last error")

class CreateScheduleRequest(BaseModel):
    """Request model for creating a new scheduled command."""
    command_type: str = Field(..., description="Registered command type to execute")
    command_data: Dict[str, Any] = Field(..., description="Command-specific payload")
    schedule_type: ScheduleType = Field(
        ...,
        description="Schedule trigger type: immediate, delayed or recurring. conditional is refused.",
        json_schema_extra={"example": "recurring"},
    )
    name: Optional[str] = Field(default=None, description="Human-readable name for the schedule")
    schedule_context: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Execution context for scheduled runs (agent_id, surface_id, model_provider, model_name, model_profile_name, enable_thinking, reasoning_effort). Written to the target command envelope metadata. principal_roles and role here are dropped: each run carries the roles its owner holds when it fires.",
        json_schema_extra={"example": {"model_provider": "openai", "model_name": "gpt-4.1-mini", "model_profile_name": "default"}},
    )
    scheduled_at: Optional[datetime] = Field(
        default=None,
        description="Absolute execution time for DELAYED schedules (ISO 8601). Provide scheduled_at or delay_seconds, not both.",
        json_schema_extra={"example": "2026-07-27T14:30:00Z"},
    )
    delay_seconds: Optional[int] = Field(
        default=None,
        description="Relative delay in seconds from now for DELAYED schedules. Alternative to scheduled_at.",
        json_schema_extra={"example": 30},
    )
    cron_expression: Optional[str] = Field(default=None, description="Cron expression of five fields, read to the minute (for RECURRING schedules); six fields are refused")
    timezone: Optional[str] = Field(default=None, description="The IANA time zone the cron expression is read in, "
                                    "across daylight saving; UTC when omitted",
                                    json_schema_extra={"example": "America/New_York"})
    interval_seconds: Optional[int] = Field(default=None, description="Repeat interval in seconds, at least 60 (for RECURRING schedules)")
    max_executions: Optional[int] = Field(
        default=None,
        ge=1,
        description="Stop the schedule after this many runs; the last run marks it completed. Omitted: no limit.",
        json_schema_extra={"example": 10},
    )
    recurring_until: Optional[datetime] = Field(
        default=None,
        description=(
            "Stop the schedule after this time (ISO 8601; a time without an offset is UTC); "
            "it no longer fires and is marked completed or expired. Must be in the future. Omitted: no end."
        ),
        json_schema_extra={"example": "2026-12-31T00:00:00Z"},
    )
    timeout_seconds: int = Field(default=300, description="Maximum execution time in seconds")
    priority: int = Field(default=5, description="Execution priority (1=highest, 10=lowest)")
    max_retries: int = Field(default=3, description="Maximum retry attempts on failure")
    target_worker_id: Optional[str] = Field(default=None, description="Pin execution to a specific worker")
    preferred_worker_ids: List[str] = Field(default_factory=list, description="Preferred workers for execution")
    worker_affinity: Optional[str] = Field(default=None, description="Worker affinity key for sticky routing")
    avoid_worker_ids: List[str] = Field(default_factory=list, description="Workers to exclude from execution")
    tenant_id: Optional[str] = Field(
        default=None,
        description=(
            "Tenant scope. Omitted uses the authenticated principal's tenant. "
            "A different tenant requires global tenant access; otherwise 403."
        ),
    )
    created_by: Optional[str] = Field(
        default=None,
        description=(
            "Principal ID of the schedule's owner, whom its runs run as. Omitted uses the authenticated "
            "principal. A different id requires global tenant access; otherwise 403. The caller is recorded as "
            "the schedule's made_by, and a schedule made for another principal runs without that principal's "
            "Lockbox entries."
        ),
    )

    @field_validator("schedule_type", mode="before")
    @classmethod
    def _schedule_type_is_supported(cls, v: Any) -> ScheduleType:
        """immediate, delayed or recurring (any case); conditional and anything else are refused."""
        from ....core.commands.distributed_types import parse_schedule_type

        return parse_schedule_type(v)


class CreateScheduleResponse(BaseModel):
    """Response model for schedule creation."""
    status: str = Field(..., description="Creation status (e.g. 'created')")
    schedule_id: str = Field(..., description="Unique identifier of the new schedule")
    message: str = Field(..., description="Human-readable result message")
    created_at: str = Field(..., description="ISO 8601 timestamp of creation")


@router.get("", response_model=ScheduleListResponse)
@router.get("/", response_model=ScheduleListResponse)
async def list_schedules(
    status: Optional[ScheduleStatus] = Query(None, description="Filter by schedule status"),
    schedule_type: Optional[ScheduleType] = Query(None, description="Filter by schedule type"),
    limit: int = Query(50, description="Maximum number of schedules to return"),
    offset: int = Query(0, description="Number of schedules to skip"),
    mine: bool = Query(False, description="Only the caller's own schedules, also for a tenant or platform admin"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal)
) -> ScheduleListResponse:
    """List schedules visible to the caller, optionally filtered."""
    try:
        authorized_tenant = require_tenant_access(principal, scope.tenant_id)
        authorized_project = scope.project_id or None
        filters = ScheduleFilter(
            status=status,
            schedule_type=schedule_type,
            tenant_id=authorized_tenant,
            project_id=authorized_project,
            # A member lists its own schedules; a tenant or platform admin the tenant's, unless it asks for its own.
            created_by=None if _manages_tenant_schedules(principal, authorized_tenant) and not mine else principal.id,
            limit=limit,
            offset=offset
        )
        
        # Get schedules
        schedules = schedule_manager.list_schedules(filters)
        
        # Convert to display format
        schedule_data = await _with_accounts(principal, authorized_tenant or "", schedules,
                                             [_schedule_view(schedule) for schedule in schedules])
        
        names = await resolve_principals([authorized_tenant] if authorized_tenant else None,
                                         (row.get("created_by") for row in schedule_data))
        return ScheduleListResponse(
            total_schedules=len(schedule_data),
            schedules=schedule_data,
            last_updated=_utc_now_naive_iso(),
            principals=names,
        )
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to list schedules: {str(e)}")

@router.get("/command-types")
async def get_available_command_types(
    principal: Principal = Depends(get_current_principal),
) -> Dict[str, Any]:
    """Get list of available command types for scheduling."""
    try:
        # Import command data classes to get available command types
        from motet.core.commands.command_data_classes import get_command_types, get_all_command_data_classes
        
        # Get available command types
        command_type_list = get_command_types()
        command_data_classes = get_all_command_data_classes()
        
        # Format command types with descriptions: the core commands a schedule may run, and every other type
        from motet.core.commands.api_exposure import schedule_target_refusal

        command_types = []
        for command_type in command_type_list:
            if schedule_target_refusal(command_type):
                continue
            data_class = command_data_classes.get(command_type)
            command_types.append({
                "type": command_type,
                "description": getattr(data_class, '__doc__', 'No description available') if data_class else 'No description available',
                "class_name": data_class.__name__ if data_class else 'Unknown'
            })
        
        return {
            "command_types": command_types,
            "total_count": len(command_types)
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get command types: {str(e)}")

@router.get("/stats/summary")
async def get_schedule_stats(
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> Dict[str, Any]:
    """Get summary statistics about schedules in the caller's tenant."""
    try:
        authorized_tenant = require_tenant_access(principal, scope.tenant_id)
        authorized_project = scope.project_id or None
        all_schedules = schedule_manager.list_schedules(
            ScheduleFilter(
                tenant_id=authorized_tenant,
                project_id=authorized_project,
                limit=10_000,
            )
        )
        
        # Calculate stats
        total_schedules = len(all_schedules)
        active_schedules = len([s for s in all_schedules if s.status == ScheduleStatus.ACTIVE])
        paused_schedules = len([s for s in all_schedules if s.status == ScheduleStatus.PAUSED])
        completed_schedules = len([s for s in all_schedules if s.status == ScheduleStatus.COMPLETED])
        failed_schedules = len([s for s in all_schedules if s.status == ScheduleStatus.FAILED])
        
        # Count by type
        immediate_count = len([s for s in all_schedules if s.schedule_type == ScheduleType.IMMEDIATE])
        delayed_count = len([s for s in all_schedules if s.schedule_type == ScheduleType.DELAYED])
        recurring_count = len([s for s in all_schedules if s.schedule_type == ScheduleType.RECURRING])
        
        # Count by command type
        command_types = {}
        for schedule in all_schedules:
            cmd_type = schedule.command_type
            command_types[cmd_type] = command_types.get(cmd_type, 0) + 1
        
        return {
            "total_schedules": total_schedules,
            "status_breakdown": {
                "active": active_schedules,
                "paused": paused_schedules,
                "completed": completed_schedules,
                "failed": failed_schedules
            },
            "type_breakdown": {
                "immediate": immediate_count,
                "delayed": delayed_count,
                "recurring": recurring_count,
            },
            "command_type_breakdown": command_types,
            "last_updated": _utc_now_naive_iso()
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get schedule stats: {str(e)}")

@router.get("/{schedule_id}", response_model=ScheduleDetailResponse)
async def get_schedule_details(
    schedule_id: str,
    principal: Principal = Depends(get_current_principal),
) -> ScheduleDetailResponse:
    """Get detailed information about a specific schedule."""
    try:
        # Get schedule
        schedule = schedule_manager.get_schedule(schedule_id)
        if not schedule:
            raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found")
        _require_schedule_access(principal, schedule)

        [schedule_info] = await _with_accounts(principal, schedule.tenant_id or "", [schedule],
                                               [_schedule_view(schedule)])
        schedule_info["command_data"] = (schedule.metadata or {}).get("original_command_data", {})
        
        return ScheduleDetailResponse(schedule=schedule_info)
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get schedule details: {str(e)}")

@router.delete("/{schedule_id}", responses={404: {"description": "Schedule not found"}})
async def cancel_schedule(
    schedule_id: str,
    principal: Principal = Depends(get_current_principal),
) -> Dict[str, Any]:
    """Cancel a schedule: it keeps its row with status ``cancelled`` and never fires again. ``DELETE /{schedule_id}/delete`` removes the row."""
    try:
        schedule = schedule_manager.get_schedule(schedule_id)
        if not schedule:
            raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found or already cancelled")
        _require_schedule_access(principal, schedule)
        success = schedule_manager.cancel_schedule(schedule_id)
        if not success:
            raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found or already cancelled")
        
        return {
            "status": "success",
            "message": f"Schedule {schedule_id} cancelled successfully",
            "cancelled_at": _utc_now_naive_iso()
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to cancel schedule: {str(e)}")

@router.delete("/{schedule_id}/delete", responses={404: {"description": "Schedule not found"}})
async def delete_schedule(
    schedule_id: str,
    principal: Principal = Depends(get_current_principal)
) -> Dict[str, Any]:
    """Permanently delete a schedule and its row. ``DELETE /{schedule_id}`` cancels instead and keeps the row."""
    try:
        schedule = schedule_manager.get_schedule(schedule_id)
        if not schedule:
            raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found")
        _require_schedule_access(principal, schedule)
        success = schedule_manager.delete_schedule(schedule_id)
        if not success:
            raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found")
        
        return {
            "status": "success",
            "message": f"Schedule {schedule_id} deleted successfully",
            "deleted_at": _utc_now_naive_iso()
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete schedule: {str(e)}")

@router.post("/{schedule_id}/suspend", responses={404: {"description": "Schedule not found or cannot be suspended"}})
async def suspend_schedule(
    schedule_id: str,
    principal: Principal = Depends(get_current_principal),
) -> Dict[str, Any]:
    """Suspend a scheduled command (pause execution)."""
    try:
        schedule = schedule_manager.get_schedule(schedule_id)
        if not schedule:
            raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found or cannot be suspended")
        _require_schedule_access(principal, schedule)
        success = schedule_manager.suspend_schedule(schedule_id)
        if not success:
            raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found or cannot be suspended")
        
        return {
            "status": "success",
            "message": f"Schedule {schedule_id} suspended successfully",
            "suspended_at": _utc_now_naive_iso()
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to suspend schedule: {str(e)}")

@router.post("/{schedule_id}/resume", responses={
    404: {"description": "Schedule not found or cannot be resumed"},
    409: {"description": "Resuming a failed schedule would pass the person's or the organization's schedule cap"},
})
async def resume_schedule(
    schedule_id: str,
    principal: Principal = Depends(get_current_principal)
) -> Dict[str, Any]:
    """Resume a suspended schedule, or start one that ended failed again.

    A failed schedule starts with no failed runs counted: a recurring one at
    its next time, a one-time one now. It counts toward the schedule caps
    again, so the call answers 409 when that would pass one.
    """
    try:
        schedule = schedule_manager.get_schedule(schedule_id)
        if not schedule:
            raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found or cannot be resumed")
        _require_schedule_access(principal, schedule)
        from ....core.orchestration.scheduling import caps as schedule_caps

        try:
            success = await asyncio.to_thread(schedule_manager.resume_schedule, schedule_id)
        except schedule_caps.ScheduleCapReached as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not success:
            raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found or cannot be resumed")
        
        return {
            "status": "success",
            "message": f"Schedule {schedule_id} resumed successfully",
            "resumed_at": _utc_now_naive_iso()
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to resume schedule: {str(e)}")

@router.post("/", response_model=CreateScheduleResponse, responses={
    400: {"description": "Invalid schedule: a timing more often than once a minute, a six-field cron, a core "
                         "command that is not a member command as the target, ..."},
    403: {"description": "Naming another owner or pinning a worker needs the platform role"},
    409: {"description": "The owner or the organization has as many schedules as its cap allows"},
})
async def create_schedule(
    request: CreateScheduleRequest,
    principal: Principal = Depends(get_current_principal)
) -> CreateScheduleResponse:
    """Create a new scheduled command."""
    try:
        # Import the schedule command service
        from motet.core.commands.builtin.schedule import ScheduleCommandService
        from uuid import uuid4
        
        tenant_id = require_tenant_access(principal, request.tenant_id)
        if (
            request.created_by
            and request.created_by != principal.id
            and not is_platform_admin(principal)
        ):
            raise HTTPException(
                status_code=403,
                detail="Not authorized to impersonate another principal",
            )
        created_by = request.created_by or principal.id
        # Pinning a schedule to a worker is a control-plane choice: a tenant
        # caller could otherwise aim recurring commands at another tenant's
        # worker (the router only honors such pins for platform work anyway).
        if (request.target_worker_id or request.preferred_worker_ids) and not is_platform_admin(principal):
            raise HTTPException(
                status_code=403,
                detail=(
                    "target_worker_id / preferred_worker_ids need the platform role; "
                    "tenant schedules are routed within the tenant's pool"
                ),
            )

        # A schedule's core target is a member command (core.schedule holds every create to this; checked
        # here first so the caller gets 400).
        from motet.core.commands.api_exposure import schedule_target_refusal
        from motet_sdk.permissions import schedule_target

        not_schedulable = schedule_target_refusal(schedule_target(request.command_type))
        if not_schedulable:
            raise HTTPException(status_code=400, detail=not_schedulable)

        if request.scheduled_at is not None and request.delay_seconds is not None:
            raise HTTPException(
                status_code=400,
                detail="Provide either scheduled_at or delay_seconds for DELAYED schedules, not both",
            )
        if (
            request.schedule_type == ScheduleType.DELAYED
            and request.scheduled_at is None
            and request.delay_seconds is None
        ):
            raise HTTPException(
                status_code=400,
                detail="DELAYED schedules require scheduled_at or delay_seconds",
            )
        if request.delay_seconds is not None and request.delay_seconds <= 0:
            raise HTTPException(
                status_code=400,
                detail="delay_seconds must be a positive integer",
            )
        recurring_until = request.recurring_until
        if recurring_until is not None:
            if recurring_until.tzinfo is None:
                recurring_until = recurring_until.replace(tzinfo=timezone.utc)
            if recurring_until <= datetime.now(timezone.utc):
                raise HTTPException(
                    status_code=400,
                    detail="recurring_until must be in the future",
                )

        # At most once a minute, and within the caps (ScheduledCommandManager holds every create to both;
        # checked here first so the caller gets 400 and 409).
        from motet_sdk.schedule_files import cadence_problem

        cadence = cadence_problem(request.cron_expression or None, request.interval_seconds)
        if cadence:
            raise HTTPException(status_code=400, detail=cadence)
        from ....core.orchestration.scheduling import caps as schedule_caps

        try:
            await asyncio.to_thread(schedule_caps.check, tenant_id, created_by, schedule_manager.storage)
        except schedule_caps.ScheduleCapReached as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        # Reject payloads the target command cannot consume, so a recurring schedule
        # is never created against a command_data shape that fails on every firing.
        from motet.core.commands.command_data_classes import validate_command_data
        command_data_error = validate_command_data(request.command_type, request.command_data)
        if command_data_error:
            raise HTTPException(status_code=400, detail=command_data_error)

        schedule_command = ScheduleCommandService.create_schedule(
            task_id=str(uuid4()),
            target_command_type=request.command_type,
            target_command_data=request.command_data,
            schedule_type=request.schedule_type,
            name=request.name,
            schedule_context=request.schedule_context,
            scheduled_at=request.scheduled_at,
            delay_seconds=request.delay_seconds,
            cron_expression=request.cron_expression,
            timezone=request.timezone,
            interval_seconds=request.interval_seconds,
            max_executions=request.max_executions,
            recurring_until=recurring_until,
            timeout_seconds=request.timeout_seconds,
            priority=request.priority,
            max_retries=request.max_retries,
            target_worker_id=request.target_worker_id,
            preferred_worker_ids=request.preferred_worker_ids,
            worker_affinity=request.worker_affinity,
            avoid_worker_ids=request.avoid_worker_ids,
            conversation_id="",
            tenant_id=tenant_id,
            principal_id=created_by,
            trace_id=None,
            # The caller made it, whoever owns it: a schedule made for someone else runs without their accounts.
            metadata={"made_by": principal.id},
        )
        
        # Execute the schedule command using the distributed invoker
        from ....core.workers import global_invoker
        
        # Initialize the invoker if needed
        global_invoker.initialize()
        
        # Execute the schedule command
        result = global_invoker.execute_command(schedule_command)
        
        # The command answers a BaseCommandResponse inside the invoker's transport layer.
        from ....core.commands.response_models import parse_command_envelope, strip_transport_envelope

        if not result or result.get("status") != "completed":
            error_msg = result.get("error", "Unknown error occurred") if result else "No result returned"
            raise Exception(error_msg)
        envelope = parse_command_envelope(strip_transport_envelope(result))
        if envelope.status != "success":
            raise Exception(envelope.error.message if envelope.error else "Unknown error occurred")
        return CreateScheduleResponse(
            status="success",
            schedule_id=(envelope.data or {}).get("schedule_id"),
            message="Schedule created successfully",
            created_at=_utc_now_naive_iso()
        )
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create schedule: {str(e)}")
