"""
Motet - Task stream entries: one decoded record as the event every reader yields

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    A task response stream record is plaintext routing fields plus an
    encrypted ``_envelope`` (``stream_event``), or, for a few records task
    control writes, plaintext fields only. ``entry_event`` turns one
    decoded record into the event dict a reader yields: the chat
    orchestrator for a turn, and ``GET /api/v1/tasks/{task_id}/events`` for
    any task. Routing fields never reach an event; the agent ids are copied
    from the record; a failed loop's text and a raw error are replaced by
    the public error (``turn_error_event``).

Dependencies:
    - motet.core.commands.public_errors: the public error an ``error`` event carries
    - motet.core.reasoning.react.loop_results: priced usage cost
    - motet.core.security.envelope_decode_helpers: JSON bodies in ``data``
    - motet.core.utils.redis_decode: decoded record fields

Usage:
    from motet.core.orchestration.stream_entries import entry_event, TERMINAL_TURN_EVENTS

    ev = entry_event(event_name, payload, fields, task_id=task_id)

Notes:
    - ``DATA_EVENTS`` are a subset of ``motet_sdk.streams.MOTET_STREAM_EVENTS``,
      the names Motet's own code writes, which bundle code may not write.
    - ``TERMINAL_TURN_EVENTS`` (``end``, ``error``, ``suspended``) end a
      turn's stream for the chat reader; a task's stream ends on the
      worker's ``task_end`` (``task_stream.terminal_events``), since a
      command's own ``error`` is followed by it.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import structlog

from motet.core.commands.public_errors import (
    PublicError,
    PublicErrorCode,
    public_error,
    public_error_for,
)
from motet.core.conversations.transcript_storage import coerce_thinking_ms
from motet.core.reasoning.react.loop_results import priced_cost_usd
from motet.core.security.envelope_decode_helpers import parse_json_maybe
from motet.core.utils.redis_decode import normalize_redis_mapping, stream_field_text

logger = structlog.get_logger(__name__)

TERMINAL_TURN_EVENTS = frozenset({"end", "error", "suspended"})

# Events whose producers send the body as JSON in ``data``.
DATA_EVENTS = frozenset({
    "conversation_analyzed", "reasoning_step", "workflow_step",
    "tool_execution_started", "tool_execution_completed", "tool_execution_failed", "tool_output",
    "tool_question",
    "activity",
})

# Plaintext routing fields every task stream record carries (for decryption
# and AAD). They are internal: never copied onto an event. ``task_id`` is
# added back by the events that carry it; the agent ids by
# ``with_stream_agent_id``.
RECORD_ROUTING_FIELDS = frozenset(
    {"event", "_envelope", "timestamp", "command_id", "task_id", "tenant_id", "project_id", "agent_id", "parent_agent_id"}
)


def with_stream_agent_id(event_dict: Dict[str, Any], fields_map: Any) -> Dict[str, Any]:
    """Attach plaintext agent_id / parent_agent_id from Redis fields when present."""
    aid = stream_field_text(fields_map, "agent_id")
    parent = stream_field_text(fields_map, "parent_agent_id")
    if not aid and not parent:
        return event_dict
    out = dict(event_dict)
    if aid:
        out["agent_id"] = aid
    if parent:
        out["parent_agent_id"] = parent
    return out


def stream_extras(fields_map: Any) -> Dict[str, Any]:
    """A plaintext record's own fields, decoded, without the routing fields.

    Only records written without an envelope (``task_cancelled`` from task
    control) have any; ``stream_event`` always encrypts its fields.
    """
    if not isinstance(fields_map, dict):
        return {}
    extras = normalize_redis_mapping(fields_map)
    for key in RECORD_ROUTING_FIELDS:
        extras.pop(key, None)
    return extras


def turn_error_event(
    error: Any,
    *,
    task_id: Optional[str] = None,
    agent_id: Optional[str] = None,
) -> Dict[str, Any]:
    """An ``error`` stream event for a failed turn; the raw reason goes to the log only."""
    err = error if isinstance(error, PublicError) else public_error_for(error, default=PublicErrorCode.TURN_FAILED)
    logger.warning(
        "chat_turn_error",
        code=err.code.value,
        task_id=task_id,
        agent_id=agent_id,
        error=str(error) if not isinstance(error, PublicError) else err.message,
        error_type=type(error).__name__,
    )
    event: Dict[str, Any] = {"event": "error", **err.sse_body()}
    if task_id:
        event["task_id"] = task_id
    return event


def public_error_from_event(ev: Dict[str, Any]) -> PublicError:
    """The ``PublicError`` an ``error`` event from ``turn_error_event`` carries."""
    return public_error(
        PublicErrorCode(ev["code"]),
        message=ev["error"],
        retryable=ev["retryable"],
        retry_after_seconds=ev.get("retry_after_seconds"),
        error_type=ev.get("error_type"),
    )


def entry_event(event: str, payload: Dict[str, Any], fields: Any, *, task_id: str) -> Dict[str, Any]:
    """The event a reader yields for one decoded record (``payload`` is the opened envelope)."""
    if event == "turn":
        body: Dict[str, Any] = {"event": "turn", "state": payload.get("state", "")}
    elif event == "token":
        body = {"event": "token", "data": payload.get("data", "")}
    elif event == "end":
        content = payload.get("content", "") or ""
        if payload.get("stop_reason") == "error":
            # The loop's failure text is internal; the error event before
            # this one carried the user-safe message.
            logger.info("chat_turn_error_end_content_withheld", task_id=task_id, content_len=len(content))
            content = ""
        body = {"event": "end", **payload, "content": content}
    elif event == "task_end":
        # A task's last frame, written by its worker: status, task_id, and the result or the public error.
        body = {"event": "task_end", **payload}
    elif event in DATA_EVENTS:
        body = {"event": event, "data": parse_json_maybe(payload.get("data"))}
    elif event == "thinking":
        body = {"event": "thinking", "text": payload.get("text", ""), "is_complete": payload.get("is_complete", False)}
        thinking_ms = coerce_thinking_ms(payload.get("thinking_ms"))
        if thinking_ms is not None:
            body["thinking_ms"] = thinking_ms
    elif event == "usage":
        usage_data: Dict[str, Any] = dict(payload)
        cost = priced_cost_usd(usage_data.get("cost_usd"))
        if cost is not None:
            usage_data["cost_usd"] = cost
        else:
            usage_data.pop("cost_usd", None)
        body = {"event": "usage", **usage_data}
    elif event == "tool_call_delta":
        # Argument fragments for a tool call still being generated; the
        # authoritative call arrives with the loop's result.
        body = {
            "event": "tool_call_delta",
            "call_id": payload.get("call_id", ""),
            "tool_name": payload.get("tool_name"),
            "arguments_delta": payload.get("arguments_delta"),
        }
    elif event in ("suspended", "auth_required", "mcp_not_installed", "seat_budget_full", "keep_awake_offer",
                   "conversation_offer", "steered", "steer_taken"):
        body = {"event": event, **payload}
    elif event == "agent_turn_start":
        body = {"event": "agent_turn_start", **payload, "task_id": task_id}
    elif event == "agent_turn_complete":
        complete_data: Dict[str, Any] = dict(payload)
        if complete_data.get("stop_reason") == "error":
            # As on ``end``: a failed nested loop's text is internal.
            complete_data["final_response"] = ""
        body = {"event": "agent_turn_complete", **complete_data, "task_id": task_id}
    elif event in ("error", "agentic_loop_error", "model_error"):
        # ``error`` ends a turn's stream; the other two are a failure inside it,
        # shown as an ``error`` frame while the stream goes on to its end.
        body = turn_error_event(str(payload.get("error") or "unknown error"), task_id=task_id)
    else:
        # Unnamed events pass through: the decrypted fields, or a plaintext record's own fields.
        body = {"event": event, **stream_extras(fields), **payload}
    return with_stream_agent_id(body, fields)


__all__ = [
    "DATA_EVENTS",
    "RECORD_ROUTING_FIELDS",
    "TERMINAL_TURN_EVENTS",
    "entry_event",
    "public_error_from_event",
    "stream_extras",
    "turn_error_event",
    "with_stream_agent_id",
]
