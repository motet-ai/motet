"""
Motet - Task stream as SSE: one reader for every route that streams a task or a run

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    ``task_stream_frames`` reads a task's response stream
    (``{tenant}:task:{task_id}:response``) from the start, or from a
    ``Last-Event-ID``, then live, and yields SSE bytes: each entry decoded
    and opened, turned into an event (``stream_entries.entry_event``) and a
    client frame (``client_frames.client_frame``), with the entry id as the
    SSE ``id`` so a client can reattach without losing a frame. It ends
    after the task's terminal frame (``task_end``; a turn's ``end`` or
    ``suspended``), on a record that does not
    open (an ``error`` frame with ``record_unreadable``), when the client
    leaves, or when the stream and the task's row are both gone. A comment line
    every ``HEARTBEAT_SECONDS`` keeps proxies from closing a quiet
    connection. Leaving never cancels the task.

    ``workflow_run_frames`` follows a workflow run across its tasks: the
    checkpoint names the run's current task, a resume records the next,
    and each frame's id is ``{task_id}:{entry_id}`` so ``Last-Event-ID``
    resumes on the right task.

Dependencies:
    - motet.core.distributed.redis_manager: the async client; a reader holds one pooled connection at a time
    - motet.core.workflow.checkpoint: the run's current task and status
    - motet.core.distributed.tenant_keys: the stream and live-row keys
    - motet.core.security.envelope_decode_helpers: open an entry's ``_envelope``
    - motet.core.orchestration.stream_entries: entry_event, turn_error_event
    - motet.interfaces.api.shared.client_frames: client_frame, sse_line

Usage:
    from motet.interfaces.api.shared.task_stream_sse import task_stream_frames

    return StreamingResponse(task_stream_frames(task_id, tenant_id, start_id=last_event_id,
                                                is_disconnected=request.is_disconnected),
                             media_type="text/event-stream", headers=SSE_HEADERS)

Notes:
    - A name a command chose itself is forwarded here (``custom_frame``):
      chat drops it, the task route sends it.
    - A command's own ``error`` event does not end the stream: its worker
      writes ``task_end`` after it. A child turn's ``end`` inside a workflow
      does not end it either: only the task's own terminal frames do.
"""

from __future__ import annotations

import time
from contextlib import aclosing
from typing import Any, AsyncGenerator, AsyncIterator, Awaitable, Callable, Dict, Optional, Tuple

import structlog

logger = structlog.get_logger(__name__)

HEARTBEAT_SECONDS = 15.0
READ_BLOCK_MS = 1000
READ_COUNT = 100
SSE_HEADERS: Dict[str, str] = {"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"}


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value or "")


async def task_frames(
    task_id: str,
    tenant_id: str,
    *,
    start_id: Optional[str] = None,
    terminal: Optional[frozenset] = None,
    is_disconnected: Optional[Callable[[], Awaitable[bool]]] = None,
    client: Any = None,
    custom: bool = False,
) -> AsyncGenerator[Optional[Tuple[str, Dict[str, Any], str]], None]:
    """``task_id``'s client frames from ``start_id`` (exclusive): name, body and entry id; None after a quiet
    ``HEARTBEAT_SECONDS``. Ends after a frame in ``terminal``, or once the stream and the task are gone."""
    from motet.core.distributed.redis_manager import get_redis_client
    from motet.core.distributed.task_stream import END_EVENT
    from motet.core.distributed.tenant_keys import task_live_key, task_response_stream
    from motet.core.orchestration.stream_entries import entry_event, turn_error_event
    from motet.core.security.envelope_decode_helpers import decode_command_stream_envelope
    from motet.core.security.record_errors import RecordUnreadable
    from motet.core.utils.redis_decode import stream_field_text
    from motet.interfaces.api.shared.client_frames import client_frame, note_shown

    ends = terminal if terminal is not None else frozenset({END_EVENT})
    redis = client or get_redis_client("task_stream_sse")
    stream_key = task_response_stream(tenant_id, task_id)
    row_key = task_live_key(tenant_id, task_id)
    last_id = (start_id or "").strip() or "0"
    last_sent = time.monotonic()
    while True:
        if is_disconnected is not None and await is_disconnected():
            logger.info("task_stream_client_left", task_id=task_id, last_id=last_id)
            return
        streams: Any = await redis.xread({stream_key: last_id}, count=READ_COUNT, block=READ_BLOCK_MS)
        if not streams:
            if time.monotonic() - last_sent >= HEARTBEAT_SECONDS:
                if not await redis.exists(stream_key) and not await redis.exists(row_key):
                    logger.info("task_stream_gone", task_id=task_id, last_id=last_id)
                    return
                last_sent = time.monotonic()
                yield None
            continue
        for _name, entries in streams:
            for entry_id, fields in entries:
                last_id = _text(entry_id)
                event = stream_field_text(fields, "event")
                envelope = stream_field_text(fields, "_envelope")
                payload: Dict[str, Any] = {}
                if envelope:
                    try:
                        payload = decode_command_stream_envelope(
                            envelope_json=envelope, stream_key=stream_key, event=event, task_id=task_id,
                            command_id=stream_field_text(fields, "command_id"),
                            tenant_id=stream_field_text(fields, "tenant_id") or "",
                            project_id=stream_field_text(fields, "project_id") or "default",
                        )
                    except RecordUnreadable as exc:
                        frame = client_frame(turn_error_event(exc, task_id=task_id), task_id)
                        if frame:
                            yield frame[0], frame[1], last_id
                        return
                frame = client_frame(entry_event(event, payload, fields, task_id=task_id), task_id, custom=custom)
                if frame:
                    last_sent = time.monotonic()
                    yield frame[0], frame[1], last_id
                    await note_shown(frame[0], frame[1], tenant_id)
                if event in ends:
                    return


async def task_stream_frames(
    task_id: str,
    tenant_id: str,
    *,
    start_id: Optional[str] = None,
    terminal: Optional[frozenset] = None,
    is_disconnected: Optional[Callable[[], Awaitable[bool]]] = None,
    client: Any = None,
    id_prefix: str = "",
) -> AsyncIterator[bytes]:
    """SSE bytes for ``task_id``'s stream in ``tenant_id``, from ``start_id`` (exclusive) or the start.

    ``terminal`` names the frames that end this task's stream
    (``task_stream.terminal_events``): ``task_end`` for a command or
    workflow, ``end`` and ``suspended`` for a turn. ``id_prefix`` goes in
    front of each entry id (a run stream prefixes the task's id).
    """
    from motet.interfaces.api.shared.client_frames import sse_line

    async with aclosing(task_frames(task_id, tenant_id, start_id=start_id, terminal=terminal,
                                    is_disconnected=is_disconnected, client=client, custom=True)) as frames:
        async for frame in frames:
            if frame is None:
                yield b": keepalive\n\n"
            else:
                yield sse_line(frame[0], frame[1], entry_id=f"{id_prefix}{frame[2]}")


FOLLOW_POLL_SECONDS = 2.0
RUN_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


def split_run_event_id(value: Optional[str]) -> Tuple[str, str]:
    """A run stream's ``Last-Event-ID`` (``{task_id}:{entry_id}``) as ``(task_id, entry_id)``; empty when absent."""
    text = (value or "").strip()
    if ":" not in text:
        return "", ""
    task_id, entry_id = text.rsplit(":", 1)
    return task_id, entry_id


async def workflow_run_frames(
    workflow_run_id: str,
    tenant_id: str,
    project_id: str,
    *,
    start_id: Optional[str] = None,
    follow: bool = False,
    is_disconnected: Optional[Callable[[], Awaitable[bool]]] = None,
    client: Any = None,
) -> AsyncIterator[bytes]:
    """SSE bytes for a workflow run across its tasks, each frame's id ``{task_id}:{entry_id}``.

    Streams the run's current task (the checkpoint's ``task_id``) to its
    ``task_end``, then reads the checkpoint again: a run that ended
    (completed, failed, cancelled) closes; one that paused closes too unless
    ``follow``, in which case the reader waits for the resume's task (the
    claim records it) and streams that one, until the run ends, the client
    leaves, or the stream TTL passes. ``start_id`` resumes after an entry
    of the task it names; another task's starts from the beginning.
    """
    import asyncio

    from motet.core.distributed.task_stream import terminal_events
    from motet.core.distributed.tenant_keys import TASK_RESPONSE_STREAM_TTL_SECONDS
    from motet.core.workflow.checkpoint import load_workflow_checkpoint

    ends = terminal_events("core.workflow_execution")
    after_task, after_entry = split_run_event_id(start_id)
    streamed: set = set()
    deadline = time.monotonic() + TASK_RESPONSE_STREAM_TTL_SECONDS
    while True:
        checkpoint = await asyncio.to_thread(
            load_workflow_checkpoint, tenant_id=tenant_id, project_id=project_id, workflow_run_id=workflow_run_id,
        )
        if checkpoint is None:
            return
        task_id = str(getattr(checkpoint, "task_id", "") or "")
        status = getattr(checkpoint.status, "value", str(checkpoint.status or "")).lower()
        if task_id and task_id not in streamed:
            streamed.add(task_id)
            async for chunk in task_stream_frames(
                task_id, tenant_id, start_id=after_entry if task_id == after_task else None, terminal=ends,
                is_disconnected=is_disconnected, client=client, id_prefix=f"{task_id}:",
            ):
                yield chunk
            continue  # the task ended: is there a next one?
        if status in RUN_TERMINAL_STATUSES or not follow:
            return
        if is_disconnected is not None and await is_disconnected():
            return
        if time.monotonic() > deadline:
            logger.info("workflow_run_stream_timed_out", workflow_run_id=workflow_run_id)
            return
        yield b": keepalive\n\n"
        await asyncio.sleep(FOLLOW_POLL_SECONDS)


__all__ = ["FOLLOW_POLL_SECONDS", "HEARTBEAT_SECONDS", "SSE_HEADERS", "split_run_event_id", "task_frames",
           "task_stream_frames",
           "workflow_run_frames"]
