"""
Motet - Live output from a running tool call

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    A tool that runs for a while can show what it is doing while it runs:
    each piece of output goes onto the task's stream as a ``tool_output``
    event, which chat and the task route send to the client as a frame of
    the same name, with the call's ``tool_call_id`` so the client puts it
    on that call's card. The model never sees these events; it gets the
    tool's result as before.

    ``core.tool_execution`` marks the call it runs (``running_tool_call``:
    the tool's name, its ``tool_call_id`` and the stream key) for the
    duration of the tool; ``tool_output_sink`` gives the code inside the
    tool a sink for that call, or None when it runs outside one (a direct
    call in a test, a fixed-command run with no turn). The workspace
    shells hand it the output their seat streams.

Dependencies:
    - contextvars: the running call, task-local like the Motet context
    - motet.core.commands.context: ``stream_event`` on the running command's context

Usage:
    with running_tool_call("core.code_shell", "call-1", stream_key):
        sink = tool_output_sink()
        if sink is not None:
            sink("stdout", "building...\\n", skipped=0)
            sink.truncated()                    # the live view stopped short; the result has the rest

Notes:
    - ``send_live_output`` passes one piece through the running call's sink
      within a ``motet_sdk.streams.ToolOutputBudget`` (a piece keeps its last
      4 KiB, a call stops at 1 MiB): ``motet.tool_output`` on the runtime
      context and a bundle tool's ``tool_output.send`` upcall both use it.
    - The event body is ``{tool_name, tool_call_id, stream, text, skipped}``
      (``skipped``: bytes the source dropped before ``text`` to keep the
      view current), or
      ``{tool_name, tool_call_id, truncated: true}`` once when the source
      stopped sending. It rides the task's stream like tokens, sealed in
      the stream envelope under the tenant's key.
    - ``stream`` is ``stdout`` or ``stderr`` for what a command printed and
      ``progress`` for an MCP server's report of how far its call is (one
      line each).
    - A sink never raises into the tool: a stream write that fails is
      logged and the tool goes on.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional

import structlog

logger = structlog.get_logger(__name__)

@dataclass(frozen=True)
class ToolCall:
    """The tool call ``core.tool_execution`` is running: what its live output is tagged with."""

    tool_name: str
    tool_call_id: str
    stream_key: Optional[str] = None


_RUNNING: ContextVar[Optional[ToolCall]] = ContextVar("motet_running_tool_call", default=None)


@contextmanager
def running_tool_call(tool_name: str, tool_call_id: str, stream_key: Optional[str] = None) -> Iterator[ToolCall]:
    """Mark the tool call that runs inside the block, so its live output is tagged with it."""
    call = ToolCall(tool_name, tool_call_id, stream_key)
    token = _RUNNING.set(call)
    try:
        yield call
    finally:
        _RUNNING.reset(token)


class ToolOutputSink:
    """Sends one tool call's live output to the task's stream as ``tool_output`` events."""

    def __init__(self, motet: Any, call: ToolCall) -> None:
        self._motet, self._call = motet, call

    def __call__(self, stream: str, text: str, skipped: int = 0) -> None:
        if text or skipped:
            call = self._call
            self._guarded(lambda: self._motet.stream_event(
                "tool_output", stream_key=call.stream_key,
                data=json.dumps({"tool_name": call.tool_name, "tool_call_id": call.tool_call_id,
                                 "stream": stream, "text": text, "skipped": skipped}),
            ))

    def truncated(self) -> None:
        """Say once that the live view stopped short (the result carries the rest)."""
        call = self._call
        self._guarded(lambda: self._motet.stream_event(
            "tool_output", stream_key=call.stream_key,
            data=json.dumps({"tool_name": call.tool_name, "tool_call_id": call.tool_call_id, "truncated": True}),
        ))

    def _guarded(self, send: Callable[[], Any]) -> None:
        try:
            send()
        except Exception as exc:  # a live view must never fail the tool
            logger.warning("tool_output_emit_failed", tool_name=self._call.tool_name,
                           tool_call_id=self._call.tool_call_id, error_type=type(exc).__name__, error=str(exc))


def tool_output_sink() -> Optional[ToolOutputSink]:
    """A sink for the running tool call's live output; None outside ``core.tool_execution`` or a command."""
    from motet.core.commands.context import get_motet_context_optional

    call, motet = _RUNNING.get(), get_motet_context_optional()
    if call is None or motet is None:
        return None
    return ToolOutputSink(motet, call)


def send_live_output(budget: Any, stream: str, text: str, skipped: int = 0, *, truncated: bool = False) -> bool:
    """One piece of the running tool call's live output, within ``budget`` (``motet_sdk.streams.ToolOutputBudget``).

    ``truncated`` passes on a sender's own cap marker (once). Returns False
    outside a tool call, where there is no card to show it on.
    """
    sink = tool_output_sink()
    if sink is None:
        return False
    if truncated:
        if not budget.truncated:
            budget.truncated = True
            sink.truncated()
        return True
    for piece in budget.take(stream, text, skipped):
        if piece.get("truncated"):
            sink.truncated()
        else:
            sink(piece["stream"], piece["text"], piece["skipped"])
    return True


__all__ = ["ToolCall", "ToolOutputSink", "running_tool_call", "send_live_output", "tool_output_sink"]
