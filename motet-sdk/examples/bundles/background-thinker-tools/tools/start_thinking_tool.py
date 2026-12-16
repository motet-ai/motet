"""
Motet SDK - Background Thinker Example: Start Thinking Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
LLM-callable tool that creates a recurring background thinking schedule
directly from conversation context.  When the agent decides a topic
deserves ongoing autonomous reflection, it calls this tool to start the
schedule without requiring explicit user API interaction.

Demonstrates @motet.tool combined with get_motet_context().schedules.create()
for creating scheduled commands from a tool context (ADR-0089).

Dependencies:
- motet_sdk: @motet.tool decorator, get_motet_context
- pydantic: tool parameter schema
- commands._insights: the shared store that keeps the schedule id by topic

Usage:
The agent calls this tool proactively during conversation:
  "I'll start thinking about this in the background."
  → background-thinker.start_thinking_tool(
        topic="distributed consensus algorithms",
        interval_minutes=60
    )

Notes:
- Registered as background-thinker.start_thinking_tool via the bundle loader.
- Creates a recurring schedule targeting background-thinker.reflect.
- The tool keeps the schedule id under ``schedule:<topic-slug>`` in the
  bundle's user-scoped state, where stop_thinking_tool finds it by topic.
- For more options (cron, delayed mode, max_reflections), use the
  start_thinking command directly.
"""

from __future__ import annotations

from typing import Any, Dict

from pydantic import BaseModel, Field

from motet_sdk import get_motet_context, motet

from ..commands._insights import remember_schedule


class StartThinkingToolParams(BaseModel):
    """Input for start_thinking_tool."""

    topic: str = Field(..., description="Topic to think about in the background")
    interval_minutes: int = Field(
        default=30,
        ge=1,
        le=1440,
        description="Minutes between reflection cycles (default 30)",
    )


def _fmt(res: Dict[str, Any]) -> str:
    topic = res.get("topic", "?")
    status = res.get("status", "?")
    return f"start_thinking_tool(topic={topic!r}, status={status})"


@motet.tool(
    description=(
        "Start autonomous background thinking on a topic. Creates a recurring schedule "
        "that periodically reflects on the topic, building progressively deeper "
        "insights it keeps for later recall. Use when the user mentions wanting ongoing "
        "analysis or when a topic deserves deeper thought over time. Do not use it for "
        "a one-off answer, or to read what has been found so far (call "
        "background-thinker.recall_insights instead). Accepts 'topic' (string, "
        "required) and 'interval_minutes' (int, default 30). Returns the schedule_id "
        "and schedule_name of the new schedule."
    ),
    name="start_thinking_tool",
    schema=StartThinkingToolParams,
    observation_formatter=_fmt,
    category="background-thinking",
    cost_class="low",
    keywords=["think", "schedule", "background", "recurring", "reflect"],
)
def start_thinking_tool(params: Dict[str, Any]) -> Dict[str, Any]:
    """Create a recurring schedule for background reflection on a topic."""
    parsed = StartThinkingToolParams(**(params or {}))

    try:
        ctx = get_motet_context()
    except Exception:
        ctx = None

    if not ctx or not getattr(ctx, "schedules", None):
        return {
            "topic": parsed.topic,
            "status": "error",
            "error": "Scheduling not available in current context.",
        }

    schedule_name = f"Background Thinking: {parsed.topic}"
    target_data = {"topic": parsed.topic}

    try:
        result = ctx.schedules.create(
            target_command_type="background-thinker.reflect",
            target_command_data=target_data,
            schedule_type="recurring",
            interval_seconds=parsed.interval_minutes * 60,
            name=schedule_name,
        )
        schedule_id = result.get("schedule_id") if isinstance(result, dict) else str(result)
    except Exception as exc:
        return {
            "topic": parsed.topic,
            "status": "error",
            "error": f"Failed to create schedule: {exc}",
        }

    # Keep the schedule id for later lookup by topic. The schedule already
    # exists, so a failed write is reported rather than raised.
    warning = None
    try:
        remember_schedule(ctx, parsed.topic, schedule_id, "recurring")
    except Exception as exc:
        warning = (
            f"Schedule created but its topic record was not stored ({exc}); "
            "stop it by schedule_id."
        )

    return {
        "topic": parsed.topic,
        "schedule_id": schedule_id,
        "schedule_name": schedule_name,
        "interval_minutes": parsed.interval_minutes,
        "status": "created",
        **({"warning": warning} if warning else {}),
    }
