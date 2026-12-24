"""
Motet - Client stream frames: the event names and fields a client receives

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    One builder for every stream a client reads: the chat route's SSE and
    WebSocket frames and ``GET /api/v1/tasks/{task_id}/events``.
    ``client_frame`` turns a reader's event (``stream_entries.entry_event``)
    into ``(event name, JSON body)``: the documented events with their own
    fields and the agent ids, the public error contract for ``error``, and
    ``task_id`` on ``error``, ``suspended``, ``end`` and ``task_end`` (the
    worker's last frame on a task that is not a turn). The chat route's
    first frame, ``task_created``, is the route's own (``chat._turn_frames``);
    the name is reserved here so a command cannot write one. Any other event is
    dropped (None) on chat; on a task stream a name a command chose itself
    (``^[a-z][a-z0-9_.]*$``, not a reserved one) is forwarded with its own
    fields, less routing ids and raw error fields, under a 16 KiB cap. Routing fields (tenant,
    project, command id, timestamp) never reach a frame.

Dependencies:
    - motet.core.orchestration.stream_entries: public_error_from_event, and
      ``DATA_EVENTS`` (the one table of events whose body travels as ``data``)

Usage:
    from motet.interfaces.api.shared.client_frames import client_frame, sse_line

    frame = client_frame(ev, task_id)
    if frame:
        yield sse_line(*frame)

Notes:
    - ``sse_line`` writes ``id:`` when given an entry id, for
      ``Last-Event-ID`` reattach.
    - A ``suspended`` frame's ``approval`` is the card a client shows
      (``approvals.approval_frame``: who decides, the commands, the routes
      that decide). ``note_shown`` records that a client received it, so the
      person's device is not told about it as well.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Optional, Tuple

import asyncio

import structlog

from motet.core.orchestration.stream_entries import DATA_EVENTS, public_error_from_event
from motet_sdk.streams import is_motet_stream_event

logger = structlog.get_logger(__name__)

# A name a command chose itself (``motet.stream_event("rows_loaded", count=3)``):
# forwarded on a task stream only, never on chat, and never a name Motet's own
# code writes (``motet_sdk.streams.MOTET_STREAM_EVENTS``).
CUSTOM_EVENT_RE = re.compile(r"^[a-z][a-z0-9_.]*$")
CUSTOM_EVENT_CAP_BYTES = 16 * 1024
# Never on a frame: routing ids, and raw error fields that carry exception text.
STRIPPED_FIELDS = frozenset({
    "tenant_id", "project_id", "command_id", "principal_id", "worker_id", "timestamp",
    "error_message", "error_type", "traceback", "exception", "stack_trace", "error_summary",
})


_STREAM_AGENT_FIELD_KEYS = ("agent_id", "parent_agent_id")


def _with_agent_fields(ev: Dict[str, Any], body: Dict[str, Any]) -> Dict[str, Any]:
    """Copy the orchestrator event's agent_id / parent_agent_id onto a client JSON body."""
    out = dict(body)
    for key in _STREAM_AGENT_FIELD_KEYS:
        val = ev.get(key)
        if val:
            out[key] = val
    return out


def _orchestrator_data_with_agent_id(ev: Dict[str, Any]) -> Dict[str, Any]:
    """The event's ``data`` object plus its agent ids (tool, reasoning and workflow frames)."""
    raw = ev.get("data")
    return _with_agent_fields(ev, dict(raw) if isinstance(raw, dict) else {})


# Orchestrator events whose client body is the event's own fields plus the agent ids.
_ORCHESTRATOR_FLAT_EVENTS = frozenset(
    {
        "usage",
        "auth_required",
        "mcp_not_installed",
        "seat_budget_full",
        "keep_awake_offer",
        "conversation_offer",
        "steered",
        "steer_taken",
        "agent_turn_start",
        "agent_turn_complete",
    }
)


def _flat_stream_event_body(ev: Dict[str, Any]) -> Dict[str, Any]:
    """Top-level event fields minus the event name, the agent ids (added back by ``_with_agent_fields``)
    and private keys (``_entry_id``: the reader's stream entry id, carried by the SSE ``id:`` line instead)."""
    return {
        key: value
        for key, value in ev.items()
        if key not in {"event", "agent_id", "parent_agent_id"} and not key.startswith("_")
    }


def custom_frame(ev: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, Any]]]:
    """A command's own event as a frame: its fields less the routing and error ones, under the cap; None when its name is not allowed."""
    name = str(ev.get("event") or "")
    if is_motet_stream_event(name) or not CUSTOM_EVENT_RE.match(name):
        return None
    body = {k: v for k, v in _flat_stream_event_body(ev).items() if k not in STRIPPED_FIELDS and not k.startswith("_")}
    try:
        encoded = json.dumps(body, default=str)
    except (TypeError, ValueError):
        return None
    if len(encoded) > CUSTOM_EVENT_CAP_BYTES:
        body = {"truncated": True}
    return name, _with_agent_fields(ev, body)


def client_frame(ev: Dict[str, Any], task_id: Optional[str], *, custom: bool = False) -> Optional[Tuple[str, Dict[str, Any]]]:
    """The ``(event name, JSON body)`` a client receives for a reader's event.

    One builder for chat (SSE and the WebSocket) and the task stream route,
    so every transport sends the same frames with the same fields. ``None``
    drops the event (it stays on the task stream). With ``custom`` (the task
    route), an event name a command chose itself is forwarded too
    (``custom_frame``); chat never forwards one.
    """
    if ev.get("event") == "token":
        return "token", _with_agent_fields(ev, {"t": ev.get("data")})
    if ev.get("event") == "thinking":
        body = {"text": ev.get("text", ""), "is_complete": ev.get("is_complete", False)}
        if ev.get("thinking_ms") is not None:
            # The frame that ends a model call's thinking says how long it took.
            body["thinking_ms"] = ev["thinking_ms"]
        return "thinking", _with_agent_fields(ev, body)
    if ev.get("event") == "turn":
        return "turn", _with_agent_fields(ev, {"state": ev.get("state")})
    if ev.get("event") in DATA_EVENTS:  # the reader's table: body is ``data`` plus the agent ids
        return str(ev["event"]), _orchestrator_data_with_agent_id(ev)
    if ev.get("event") in _ORCHESTRATOR_FLAT_EVENTS:
        return str(ev["event"]), _with_agent_fields(ev, _flat_stream_event_body(ev))
    if ev.get("event") == "error":
        # Public error contract: code, user-safe message, retry hint.
        error_body = public_error_from_event(ev).sse_body()
        if task_id or ev.get("task_id"):
            error_body["task_id"] = task_id or ev.get("task_id")
        return "error", _with_agent_fields(ev, error_body)
    if ev.get("event") == "suspended":
        suspend_body = _flat_stream_event_body(ev)
        if task_id:
            suspend_body["task_id"] = task_id
        return "suspended", _with_agent_fields(ev, suspend_body)
    if ev.get("event") == "end":
        end_body = _flat_stream_event_body(ev)
        if task_id:
            end_body["task_id"] = task_id
        return "end", _with_agent_fields(ev, end_body)
    if ev.get("event") == "task_end":
        # The worker's last frame on a command's or workflow's stream: status and the result or public error.
        task_end_body = _flat_stream_event_body(ev)
        if task_id:
            task_end_body["task_id"] = task_id
        return "task_end", _with_agent_fields(ev, task_end_body)
    return custom_frame(ev) if custom else None


async def note_shown(name: str, body: Dict[str, Any], tenant_id: str) -> None:
    """Record a ``suspended`` frame's approval as shown to a client (``approvals.mark_seen``); never raises."""
    approval = body.get("approval") if name == "suspended" else None
    if not isinstance(approval, dict) or not tenant_id:
        return
    ids = [str(i) for i in (approval.get("approval_ids") or [approval.get("approval_id")]) if i]
    try:
        from motet.core.oversight.approvals import mark_seen

        await asyncio.to_thread(mark_seen, tenant_id, ids)
    except Exception as exc:  # the card reached the client; only the person's device may be told as well
        logger.warning("approval_seen_not_recorded", tenant_id=tenant_id, error=str(exc), error_type=type(exc).__name__)


def sse_line(event: str, data: Dict[str, Any], *, entry_id: Optional[str] = None) -> bytes:
    """Single Server-Sent Event frame (event + JSON data line), with the stream entry's id when given."""
    head = f"id: {entry_id}\n" if entry_id else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, default=str)}\n\n".encode("utf-8")


__all__ = ["CUSTOM_EVENT_CAP_BYTES", "STRIPPED_FIELDS", "client_frame", "custom_frame", "note_shown", "sse_line"]
