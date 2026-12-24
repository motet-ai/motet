"""
Motet SDK - Stream rules: what bundle code may write to a task stream

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    One policy, applied in three places: the bundle's own context refuses a
    write before it leaves the process, the local runtime refuses it the
    same way, and the hosted runtime's servicer enforces it.

    A bundle writes its own event names and ``token`` (``stream_token``'s
    frame). Motet's frame names (``MOTET_STREAM_EVENTS``: ``end``,
    ``suspended``, ``error``, ``reasoning_step``, ``tool_output``,
    ``activity``, ...) and the runtime's lifecycle prefixes are refused: a
    client takes them as Motet's own. A stream it names must not be another
    task's response stream (``task:{id}:response``). The TTL it sets with
    ``ensure_stream`` is held between a minute and a day.

    A command's ``@motet.command(activity="Looking up orders")`` label names
    its row in a client's activity view; the runtime writes the ``activity``
    frame. ``activity_label_problem`` holds the label to plain text on one
    line, at most ``ACTIVITY_LABEL_MAX_CHARS``: the decorator raises on a bad
    one, bundle lint reports it, and the runtime drops it.

    A bundle tool's live output (``motet.tool_output(text)``) is held to the
    workspace shells' rules (``ToolOutputBudget``): sent about every
    ``TOOL_OUTPUT_INTERVAL_S``, a piece keeps its last 4 KiB, and past 1 MiB
    one ``truncated`` marker ends it.

    ``TASK_RESPONSE_STREAM`` is the logical shape of a task's response
    stream and its children (``task:{id}:response[:{loop_id}]``); the
    runtime's key rules use the same pattern.

Dependencies:
    - re: the task response stream shape
    - motet_sdk.process.runner: the live output pace and caps the workspace shells use

Usage:
    from motet_sdk.streams import bundle_stream_ttl, stream_refusal

    refusal = stream_refusal("end", tenant_id="acme", task_id="t1", stream_key=None)
    if refusal:
        raise PermissionError(refusal)
    ttl = bundle_stream_ttl(1)  # 60

Notes:
    - The runtime keeps ``MOTET_STREAM_EVENTS`` in step with the frames it
      documents; a test holds every name chat forwards to this set.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from motet_sdk.process.runner import OUTPUT_BATCH_BYTES, OUTPUT_CAP_BYTES, OUTPUT_INTERVAL_S

#: A task's response stream and its children, without the tenant prefix.
TASK_RESPONSE_STREAM = re.compile(r"^task:([^:]+):response(?::.+)?$")

#: Names Motet's own code writes on a task stream: the documented frames,
#: the reader's internal events and the runtime's lifecycle events.
MOTET_STREAM_EVENTS = frozenset({
    "token", "thinking", "turn", "usage", "auth_required", "mcp_not_installed", "seat_budget_full", "agent_turn_start",
    "agent_turn_complete", "keep_awake_offer", "conversation_offer", "steered", "steer_taken",
    "error", "suspended", "end", "task_end", "task_created", "task_cancelled",
    "model_error", "stream_complete", "tool_call_delta", "tool_use", "citations", "start",
    "lint_file", "lint_complete", "lint_error",
    "conversation_analyzed", "reasoning_step", "workflow_step",
    "tool_execution_started", "tool_execution_completed", "tool_execution_failed", "tool_output",
    "tool_question",
    "activity",
})
MOTET_STREAM_EVENT_PREFIXES = ("agentic_loop_", "agent_turn_", "command_", "turn_")
#: The one Motet name bundle code writes: reply text, through ``stream_token``.
BUNDLE_WRITABLE_EVENTS = frozenset({"token"})
#: The TTL bounds, in seconds, for a stream a bundle writes.
BUNDLE_STREAM_TTL_SECONDS = (60, 86400)
#: The longest ``@motet.command(activity=...)`` label.
ACTIVITY_LABEL_MAX_CHARS = 80


def is_motet_stream_event(name: str) -> bool:
    """A name Motet's own code writes on a task stream."""
    return name in MOTET_STREAM_EVENTS or name.startswith(MOTET_STREAM_EVENT_PREFIXES)


def response_stream_task(stream_key: str, tenant_id: Optional[str] = None) -> Optional[str]:
    """The task id a key names when it is a task's response stream (``task:{id}:response[:…]``), else None."""
    key = (stream_key or "").strip()
    if tenant_id and key.startswith(f"{tenant_id}:"):
        key = key[len(tenant_id) + 1:]
    match = TASK_RESPONSE_STREAM.match(key)
    return match.group(1) if match else None


def stream_refusal(event: str, *, tenant_id: Optional[str], task_id: Optional[str],
                   stream_key: Optional[str]) -> str:
    """Why bundle code may not write ``event`` to ``stream_key``, or "" when it may."""
    if event and is_motet_stream_event(event) and event not in BUNDLE_WRITABLE_EVENTS:
        return f"event {event!r} is one of Motet's own frames"
    if stream_key:
        named = response_stream_task(str(stream_key), tenant_id)
        if named is not None and named != (task_id or ""):
            return "the stream is another task's response stream"
    return ""


def activity_label_problem(label: object) -> str:
    """What is wrong with an ``activity=`` label, or "" when it is fine: plain text, one line, at most 80 characters."""
    if not isinstance(label, str):
        return "must be a string"
    text = label.strip()
    if not text:
        return "is empty"
    if len(text) > ACTIVITY_LABEL_MAX_CHARS:
        return f"is {len(text)} characters; the limit is {ACTIVITY_LABEL_MAX_CHARS}"
    if any(ch in text for ch in "<>`") or any(ord(ch) < 32 for ch in text):
        return "must be plain text on one line (no markup, no line breaks)"
    return ""


def check_stream_write(event: str, *, tenant_id: Optional[str], task_id: Optional[str],
                       stream_key: Optional[str]) -> None:
    """Raise ``PermissionError`` for a write ``stream_refusal`` refuses (bundle code's context, before it leaves)."""
    refusal = stream_refusal(event, tenant_id=tenant_id, task_id=task_id, stream_key=stream_key)
    if refusal:
        raise PermissionError(refusal)


#: The streams a tool's live output is shown under.
TOOL_OUTPUT_STREAMS = ("stdout", "stderr")
#: How often a tool's held output is sent (the workspace shells' pace).
TOOL_OUTPUT_INTERVAL_S = OUTPUT_INTERVAL_S


def keep_tail(text: str, limit_bytes: int = OUTPUT_BATCH_BYTES) -> Tuple[str, int]:
    """``text``'s last ``limit_bytes`` (never cutting a character) and how many bytes were dropped before it."""
    data = text.encode("utf-8")
    if len(data) <= limit_bytes:
        return text, 0
    kept = data[-limit_bytes:].decode("utf-8", errors="ignore")
    return kept, len(data) - len(kept.encode("utf-8"))


class ToolOutputBudget:
    """One tool call's live output, held to the workspace shells' rules.

    A piece keeps its last ``OUTPUT_BATCH_BYTES`` (``skipped`` counts what
    was dropped before it); past ``OUTPUT_CAP_BYTES`` sent in all, one
    ``{"truncated": True}`` and nothing more. The bundle's context applies
    it before sending, and the seat's runtime applies it again.
    """

    def __init__(self) -> None:
        self._sent = 0
        self.truncated = False

    def take(self, stream: str, text: str, skipped: int = 0) -> List[Dict[str, Any]]:
        """The messages to send for one piece: ``{"stream", "text", "skipped"}``, then ``{"truncated": True}`` once at the cap."""
        if self.truncated:
            return []
        text, dropped = keep_tail(text)
        skipped += dropped
        data = text.encode("utf-8")
        if self._sent + len(data) > OUTPUT_CAP_BYTES:
            text = data[:OUTPUT_CAP_BYTES - self._sent].decode("utf-8", errors="ignore")
            self.truncated = True
        out: List[Dict[str, Any]] = []
        if text or skipped:
            self._sent += len(text.encode("utf-8"))
            out.append({"stream": stream, "text": text, "skipped": skipped})
        if self.truncated:
            out.append({"truncated": True})
        return out


def bundle_stream_ttl(ttl_seconds: int) -> int:
    """``ttl_seconds`` held to ``BUNDLE_STREAM_TTL_SECONDS``."""
    low, high = BUNDLE_STREAM_TTL_SECONDS
    return min(max(int(ttl_seconds), low), high)


__all__ = [
    "ACTIVITY_LABEL_MAX_CHARS",
    "TOOL_OUTPUT_INTERVAL_S",
    "TOOL_OUTPUT_STREAMS",
    "ToolOutputBudget",
    "keep_tail",
    "BUNDLE_STREAM_TTL_SECONDS",
    "BUNDLE_WRITABLE_EVENTS",
    "MOTET_STREAM_EVENTS",
    "MOTET_STREAM_EVENT_PREFIXES",
    "TASK_RESPONSE_STREAM",
    "activity_label_problem",
    "bundle_stream_ttl",
    "check_stream_write",
    "is_motet_stream_event",
    "response_stream_task",
    "stream_refusal",
]
