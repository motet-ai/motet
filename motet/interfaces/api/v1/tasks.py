"""
Motet - Live Tasks API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Product task surface: list in-flight orchestration tasks, fetch a live
    summary, request cooperative task cancel, watch a task's stream, and
    read its result. Authz is the owning principal; the tenant's admin
    (``tenant-admin``, or a platform admin) may cancel any of its tenant's
    tasks, by id even when live meta is missing (runaway-tree backstop).
    A task's stream and result carry conversation content, so they are the
    owner's alone; an admin reads a conversation through the organization's
    admin data access rules, not here. A task's history is the audit API's
    task flow (``GET /api/v1/audit/tasks/{task_id}``).

    ``GET /{task_id}/events`` serves the task's response stream as SSE (a
    command, a workflow or an agent turn), from the start or from
    ``Last-Event-ID``, then live, until the ``task_end`` frame its worker
    writes (a turn's stream ends with the turn's ``end`` or ``suspended``).
    Frames are chat's frames, each with the
    stream entry id. Leaving does not cancel the task. Ownership comes from
    the task's live row, which keeps the final status for the stream's hour;
    a task the caller may not watch is 404. ``GET /{task_id}/result`` reads
    the stored outcome of a task whose ``end`` frame left a large result
    out (``result_truncated``).

Dependencies:
    - fastapi: REST API
    - motet.core.distributed.task_control: sticky cancel + live index
    - motet.core.distributed.task_stream: classify_result and the end payload
    - interfaces.api.shared.task_stream_sse: the SSE reader
    - interfaces.api.shared.auth: principal authentication / is_tenant_admin

Usage:
    from motet.interfaces.api.v1.tasks import router
    app.include_router(router)

Notes:
    - The live index is ephemeral Redis: registered on root start (or by the
      API that starts a run without waiting), out of the listing when the
      root ends, the row kept with its final status for the stream's hour
    - Cancel writes sticky ``task:control:{task_id}`` and push wake
    - ``GET /live`` omits ``status=cancelled`` unless ``include_cancelled=true``
    - Part of URL standardization: ``/api/v1/tasks``
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import structlog
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ....core.types import Principal
from ..shared.auth import get_current_principal, is_tenant_admin
from ..shared.identity import get_principal_context

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/tasks", tags=["tasks"])


class TaskCancelRequest(BaseModel):
    """Optional body for operator task cancel."""

    reason: Optional[str] = Field(
        default=None,
        description="Optional operator reason for the cancel.",
        json_schema_extra={"example": "user requested stop"},
    )


def _require_task_id(task_id: str) -> str:
    tid = (task_id or "").strip()
    if not tid:
        raise HTTPException(status_code=400, detail="task_id is required")
    return tid


@router.get(
    "/live",
    summary="List in-flight tasks",
    description=(
        "Returns orchestration tasks currently registered in the live index "
        "for the calling principal. Gone when the task leaves the live set."
    ),
    responses={
        200: {"description": "Live tasks for the caller"},
        401: {"description": "Unauthorized"},
    },
)
async def list_live_tasks(
    conversation_id: Optional[str] = Query(
        default=None,
        description="Optional conversation filter",
    ),
    include_cancelled: bool = Query(
        default=False,
        description="Include live-index rows marked cancelled (TTL linger).",
    ),
    principal: Principal = Depends(get_current_principal),
) -> Dict[str, Any]:
    """List in-flight tasks visible to the calling principal."""
    from motet.core.distributed.task_control import list_live_tasks as _list

    _project_id, tenant_id, principal_id = get_principal_context(principal)
    tasks = _list(
        tenant_id=tenant_id,
        principal_id=principal_id,
        conversation_id=conversation_id,
        include_cancelled=include_cancelled,
    )
    return {"tasks": tasks, "count": len(tasks)}


@router.get(
    "/{task_id}",
    summary="Get a task",
    description="The task's row: status running while it runs, then its final status (completed, failed, cancelled, paused) for an hour after it ended; 404 when gone.",
    responses={
        200: {"description": "The task's row"},
        403: {"description": "Not the owning principal"},
        404: {"description": "No such task, or it ended more than an hour ago"},
    },
)
async def get_live_task(
    task_id: str,
    principal: Principal = Depends(get_current_principal),
) -> Dict[str, Any]:
    """The task's row: running, cancelled, or ended with its final status within the last hour."""
    from motet.core.distributed.task_control import (
        get_live_task as _get,
        live_task_owned_by,
    )

    tid = _require_task_id(task_id)
    _project_id, tenant_id, principal_id = get_principal_context(principal)
    meta = _get(tid, tenant_id=tenant_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Task not found in live index")
    if not live_task_owned_by(meta, principal_id=principal_id, tenant_id=tenant_id):
        raise HTTPException(status_code=403, detail="Not authorized to view this task")
    return meta


@router.post(
    "/{task_id}/cancel",
    summary="Cancel a live task",
    description=(
        "Request cooperative cancel for an orchestration task (sticky Redis "
        "control + push wake). Owning principal only (v1)."
    ),
    responses={
        200: {"description": "Cancel requested"},
        403: {"description": "Not the owning principal"},
        404: {"description": "Task not found in live index"},
    },
)
async def cancel_task(
    task_id: str,
    req: TaskCancelRequest = Body(default_factory=TaskCancelRequest),
    principal: Principal = Depends(get_current_principal),
) -> Dict[str, Any]:
    """Sticky cancel + wake for the given Motet task_id."""
    from motet.core.distributed.task_control import (
        get_live_task,
        live_task_owned_by,
        request_task_cancel,
    )

    tid = _require_task_id(task_id)
    _project_id, tenant_id, principal_id = get_principal_context(principal)
    meta = get_live_task(tid, tenant_id=tenant_id)
    is_admin = is_tenant_admin(principal, tenant_id)
    if not meta:
        # Ownership proof normally comes from the live index. Admins may still
        # cancel by id when register failed / TTL expired (runaway-tree backstop).
        if not is_admin:
            raise HTTPException(
                status_code=404,
                detail="Task not found in live index",
            )
        logger.info(
            "task_cancel_admin_without_live_meta",
            task_id=tid,
            principal_id=principal_id,
        )
    elif not live_task_owned_by(
        meta, principal_id=principal_id, tenant_id=tenant_id
    ) and not is_admin:
        raise HTTPException(status_code=403, detail="Not authorized to cancel this task")

    try:
        payload = request_task_cancel(
            tid,
            reason=req.reason,
            principal_id=principal_id,
            source="api" if meta else "api_admin_no_live_meta",
            tenant_id=(meta or {}).get("tenant_id") or tenant_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error(
            "task_cancel_api_failed",
            task_id=tid,
            error=str(e),
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=f"Failed to cancel task: {e}") from e

    return {
        "task_id": tid,
        "status": "cancelled",
        "control": payload,
    }


def _owned_task(task_id: str, principal: Principal) -> Dict[str, Any]:
    """The task's row when the caller started it; 404 otherwise.

    The row outlives the task for its stream's hour, so a finished task is
    still watchable and readable by its owner. The stream and result carry
    conversation content (a turn's reply and thinking), so a tenant admin
    does not pass: admins keep status listing and cancel only.
    """
    from motet.core.distributed.task_control import get_live_task, live_task_owned_by

    tid = _require_task_id(task_id)
    _project_id, tenant_id, principal_id = get_principal_context(principal)
    meta = get_live_task(tid, tenant_id=tenant_id)
    if not meta or not live_task_owned_by(meta, principal_id=principal_id, tenant_id=tenant_id):
        # Never say whether another principal's task exists.
        raise HTTPException(status_code=404, detail="Task not found")
    return {**meta, "task_id": tid, "tenant_id": tenant_id}


class TaskResultResponse(BaseModel):
    """A finished task's outcome: its result, or the public error it failed with."""

    task_id: str = Field(description="The task", json_schema_extra={"example": "5f0c2b1e-7d7a-4d3b-9a39-2f4b1c9e8a10"})
    status: str = Field(description="completed, failed, cancelled or paused", json_schema_extra={"example": "completed"})
    result: Any = Field(default=None, description="The root command's data when it completed")
    code: Optional[str] = Field(default=None, description="Public error code when it did not complete")
    error: Optional[str] = Field(default=None, description="User-safe message when it did not complete")
    retryable: Optional[bool] = Field(default=None, description="Whether the same request may succeed if sent again")
    workflow_run_id: Optional[str] = Field(default=None, description="The workflow run a paused task belongs to")


@router.get(
    "/{task_id}/events",
    summary="Watch a task's stream",
    description=(
        "Server-sent events for a task (a command, a workflow or an agent turn): its frames from the start, "
        "or after Last-Event-ID, then live, ending with the `task_end` frame (status, and the result or a public "
        "error), or a turn's `end` / `suspended`. Each frame's SSE id is its stream entry id. Closing the connection "
        "does not cancel the task."
    ),
    response_class=StreamingResponse,
    responses={
        200: {"description": "text/event-stream of the task's frames", "content": {"text/event-stream": {}}},
        404: {"description": "No task by that id that the caller may watch"},
    },
)
async def task_events(
    task_id: str,
    request: Request,
    last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
    principal: Principal = Depends(get_current_principal),
) -> StreamingResponse:
    """Stream a task's frames as SSE until its terminal frame; the task's owner only."""
    from motet.core.distributed.task_stream import terminal_events

    from ..shared.task_stream_sse import SSE_HEADERS, task_stream_frames

    head = _owned_task(task_id, principal)
    return StreamingResponse(
        task_stream_frames(head["task_id"], head["tenant_id"], start_id=last_event_id,
                           terminal=terminal_events(str(head.get("command_type") or "")),
                           is_disconnected=request.is_disconnected),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.get(
    "/{task_id}/result",
    response_model=TaskResultResponse,
    summary="Read a finished task's result",
    responses={
        200: {"description": "The task's result, or the public error it ended with"},
        404: {"description": "No task by that id that the caller may read, or no stored outcome (not finished, or expired)"},
    },
)
async def task_result(task_id: str, principal: Principal = Depends(get_current_principal)) -> TaskResultResponse:
    """A finished task's outcome, in full: what a ``task_end`` frame left out (``result_truncated``) is here."""
    import asyncio

    from motet.core.distributed.redis_command_data_manager import get_redis_command_data_manager
    from motet.core.distributed.task_stream import classify_result, end_payload

    head = _owned_task(task_id, principal)
    root = str(head.get("root_command_id") or "")
    if not root:
        raise HTTPException(status_code=404, detail="Task has no stored outcome")
    outcome = await asyncio.to_thread(
        get_redis_command_data_manager().find_command_wait_outcome,
        root, tenant_id=head["tenant_id"], project_id=str(head.get("project_id") or "") or None,
    )
    if outcome is None:
        raise HTTPException(status_code=404, detail="Task has no stored outcome: not finished, or expired")
    return TaskResultResponse(**end_payload(head["task_id"], *classify_result(outcome), result=outcome, cap_bytes=None))
