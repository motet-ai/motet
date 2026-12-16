"""
Motet SDK - Background Thinker Example: Stop Thinking Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-13

Description:
LLM-callable counterpart to start_thinking_tool: cancels, suspends, or
resumes a background thinking schedule from conversation context.  The
agent can only invoke tools, so this wrapper makes the schedule lifecycle
reachable from chat (the stop_thinking command remains available for API
and CLI callers).

Demonstrates @motet.tool combined with get_motet_context() for a lookup in
the bundle's own state and a change to the bundle's own schedule through
ctx.schedules.

Dependencies:
- motet_sdk: @motet.tool decorator, get_motet_context
- pydantic: tool parameter schema
- motet.schedules: suspend / resume / cancel of the bundle's own schedule
- commands._insights: the shared store that keeps the schedule id by topic
  and the schedule change (``change_schedule``)

Usage:
The agent calls this tool when the user wants thinking to stop:
  "Stop thinking about distributed consensus."
  → background-thinker.stop_thinking_tool(
        topic="distributed consensus",
        action="cancel"
    )

Notes:
- Registered as background-thinker.stop_thinking_tool via the bundle loader.
- Resolves schedule_id from ``schedule:<topic-slug>`` in the bundle's
  user-scoped state (kept by start_thinking / start_thinking_tool), unless
  one is supplied. A successful cancel drops that record.
- ``motet.schedules`` acts only on schedules this bundle created and raises
  when the runtime refuses the change; the tool reports that as an error
  and keeps the topic record.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from motet_sdk import get_motet_context, motet

from ..commands._insights import change_schedule, find_schedule_id, forget_schedule


class StopThinkingToolParams(BaseModel):
    """Input for stop_thinking_tool."""

    topic: str = Field(..., description="Topic whose background thinking should change state")
    action: str = Field(
        default="cancel",
        description="Lifecycle action: cancel, suspend, or resume",
    )
    schedule_id: Optional[str] = Field(
        default=None,
        description="Schedule ID to act on directly, skipping topic lookup",
    )


def _fmt(res: Dict[str, Any]) -> str:
    topic = res.get("topic", "?")
    action = res.get("action", "?")
    status = res.get("status", "?")
    return f"stop_thinking_tool(topic={topic!r}, action={action}, status={status})"


@motet.tool(
    description=(
        "Stop, pause, or resume autonomous background thinking on a topic. Use when "
        "the user asks to stop thinking about something, pause reflections, or resume "
        "paused reflections. Do not use it to start thinking on a new topic; call "
        "background-thinker.start_thinking_tool instead. Accepts 'topic' (string, "
        "required), 'action' (cancel, suspend, or resume — default cancel), and "
        "optional 'schedule_id'. Returns the action taken and the schedule_id."
    ),
    name="stop_thinking_tool",
    schema=StopThinkingToolParams,
    observation_formatter=_fmt,
    category="background-thinking",
    cost_class="low",
    keywords=["stop", "cancel", "suspend", "resume", "schedule", "background"],
)
def stop_thinking_tool(params: Dict[str, Any]) -> Dict[str, Any]:
    """Cancel, suspend, or resume a background thinking schedule by topic."""
    parsed = StopThinkingToolParams(**(params or {}))
    action = (parsed.action or "cancel").strip().lower()

    try:
        ctx = get_motet_context()
    except Exception:
        ctx = None

    if not ctx or not getattr(ctx, "schedules", None):
        return {
            "topic": parsed.topic,
            "action": action,
            "status": "error",
            "error": "Schedule management not available in current context.",
        }

    try:
        sid = parsed.schedule_id or find_schedule_id(ctx, parsed.topic)
    except Exception as exc:
        return {
            "topic": parsed.topic,
            "action": action,
            "status": "error",
            "error": f"Schedule lookup failed: {exc}",
        }
    if not sid:
        return {
            "topic": parsed.topic,
            "action": action,
            "status": "error",
            "error": f"No active background thinking schedule found for topic: {parsed.topic}",
        }

    try:
        result = change_schedule(ctx, sid, action)
    except Exception as exc:
        return {
            "topic": parsed.topic,
            "action": action,
            "schedule_id": sid,
            "status": "error",
            "error": f"Failed to {action} schedule: {exc}",
        }

    warning = None
    if action == "cancel":
        try:
            forget_schedule(ctx, parsed.topic, sid)
        except Exception as exc:
            warning = f"Schedule cancelled but its topic record was not dropped: {exc}"
    return {
        "topic": parsed.topic,
        "action": action,
        "schedule_id": sid,
        "status": "success",
        "result": result,
        **({"warning": warning} if warning else {}),
    }
