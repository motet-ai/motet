"""
Motet - Task start: answer a run request at once, with its ids or its stream

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-18

Description:
    The execute routes (``POST /api/v1/commands/{type}/execute``,
    ``POST /api/v1/workflows/execute``) answer when the run finishes by
    default. With ``wait: false`` they answer ``202`` at once with the
    task's ids, its stream URL and its result URL; with
    ``Accept: text/event-stream`` they answer with the task's stream itself:
    ``task_created`` with the same ids, then the run's frames, then
    ``task_end`` (a turn's: ``end`` or ``suspended``). Either way the task's live row is written before dispatch, so
    the caller can watch a run its worker refuses before it registers, and
    leaving the stream does not cancel the run.

Dependencies:
    - motet.core.distributed.task_control: register_live_task (status ``starting``)
    - motet.core.workers: the invoker's ``start`` (no wait)
    - interfaces.api.shared.task_stream_sse / client_frames: the stream
    - interfaces.api.shared.errors: dispatch failures as public errors

Usage:
    from ..shared.task_start import start_without_waiting, wants_event_stream

    if not req.wait or wants_event_stream(request):
        return await start_without_waiting(command, global_invoker, request, stream=wants_event_stream(request))
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from ....core.commands.public_errors import PublicErrorCode
from .errors import raise_for_dispatch_failure


def wants_event_stream(request: Request) -> bool:
    """The client asked for the task's stream (``Accept: text/event-stream``)."""
    return "text/event-stream" in (request.headers.get("accept") or "").lower()


async def start_without_waiting(command: Any, invoker: Any, request: Request, *, stream: bool) -> Any:
    """Start a root command and answer at once: 202 with its ids, or the task's stream as SSE.

    The task's live row is written before dispatch (status ``starting``),
    so the caller can watch the task even when the worker refuses it before
    it registers; the stream's first frame is ``task_created`` with the
    same ids. Leaving the stream does not cancel the command.
    """
    from ....core.distributed.task_control import register_live_task
    from ....core.distributed.task_stream import terminal_events
    from ..shared.client_frames import sse_line
    from ..shared.task_stream_sse import SSE_HEADERS, task_stream_frames

    ctx = command.distributed_context
    task_id, tenant_id = str(ctx.task_id), str(ctx.tenant_id or "")
    command_type = str(command.get_command_type())
    await asyncio.to_thread(
        register_live_task, task_id, tenant_id=tenant_id, project_id=ctx.project_id, principal_id=ctx.principal_id,
        conversation_id=ctx.conversation_id, command_type=command_type, root_command_id=command.command_id,
        status="starting",
    )
    try:
        await asyncio.to_thread(invoker.start, command)
    except Exception as e:
        raise_for_dispatch_failure(e, operation="start_command", default=PublicErrorCode.INTERNAL_ERROR,
                                   command_type=command_type, task_id=task_id)
    ids = {
        "task_id": task_id,
        "command_id": command.command_id,
        "command_type": command_type,
        "conversation_id": ctx.conversation_id,
        "stream_url": f"/api/v1/tasks/{task_id}/events",
        "result_url": f"/api/v1/tasks/{task_id}/result",
    }
    if not stream:
        return JSONResponse(ids, status_code=202)

    async def frames() -> Any:
        yield sse_line("task_created", ids)
        async for chunk in task_stream_frames(task_id, tenant_id, terminal=terminal_events(command_type),
                                              is_disconnected=request.is_disconnected):
            yield chunk

    return StreamingResponse(frames(), media_type="text/event-stream", headers=SSE_HEADERS)


__all__ = ["start_without_waiting", "wants_event_stream"]
