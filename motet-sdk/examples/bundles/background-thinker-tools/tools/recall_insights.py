"""
Motet SDK - Background Thinker Example: Recall Insights Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
Recall previously generated background thinking insights by topic.
Completes the knowledge loop: the reflect command appends insights to the
bundle's user-scoped state, and this tool reads them on demand during
conversation.

Demonstrates @motet.tool for custom bundle tool registration and reading
the bundle's own motet.state from a tool context.

Dependencies:
- motet_sdk: @motet.tool decorator, get_motet_context
- pydantic: tool parameter schema
- commands._insights: the shared insight store (keys, topic matching)

Usage:
The agent calls this tool when the user asks about background thinking:
  "What have you been thinking about quantum computing?"
  → background-thinker.recall_insights(topic="quantum computing")

Notes:
- Registered as background-thinker.recall_insights via the bundle loader.
- Reads ``insights:<topic-slug>`` in the ``user`` scope: the topic's own
  key first (``recall_path: "exact"``), then topics whose words cover the
  query (``recall_path: "topic_match"``).
- Each result carries ``state_key``, the key it was read from.
- Returns raw insight content — for a synthesized summary, use the
  check_insights command instead.
"""

from __future__ import annotations

from typing import Any, Dict

from pydantic import BaseModel, Field

from motet_sdk import get_motet_context, motet

from ..commands._insights import recall_insights as _recall


class RecallInsightsParams(BaseModel):
    """Input for recall_insights tool."""

    topic: str = Field(..., description="Topic or keywords to search for in background insights")
    limit: int = Field(default=5, ge=1, le=20, description="Maximum number of insights to return")


def _fmt(res: Dict[str, Any]) -> str:
    count = res.get("result_count", 0)
    topic = res.get("topic", "?")
    return f"recall_insights(topic={topic!r}, found={count})"


@motet.tool(
    description=(
        "Recall stored background thinking insights. Use when the user asks what "
        "the system has been thinking about a topic that has active or past background "
        "thinking. Do not use it to start or stop thinking on a topic; call "
        "background-thinker.start_thinking_tool or "
        "background-thinker.stop_thinking_tool instead. Accepts 'topic' (string, "
        "required) and 'limit' (int, default 5). Returns the matching insights as "
        "results, with result_count."
    ),
    name="recall_insights",
    schema=RecallInsightsParams,
    observation_formatter=_fmt,
    category="background-thinking",
    cost_class="low",
    keywords=["think", "insight", "reflect", "background", "recall"],
)
def recall_insights(params: Dict[str, Any]) -> Dict[str, Any]:
    """Recall background thinking insights by topic."""
    parsed = RecallInsightsParams(**(params or {}))

    try:
        ctx = get_motet_context()
    except Exception:
        ctx = None

    if not ctx or not getattr(ctx, "state", None):
        return {
            "topic": parsed.topic,
            "results": [],
            "result_count": 0,
            "error": "Bundle state not available in current context.",
        }

    try:
        results, path = _recall(ctx, parsed.topic, parsed.limit)
    except Exception as exc:
        return {
            "topic": parsed.topic,
            "results": [],
            "result_count": 0,
            "error": f"Insight lookup failed: {exc}",
        }
    return {
        "topic": parsed.topic,
        "results": results,
        "result_count": len(results),
        "recall_path": path,
    }
