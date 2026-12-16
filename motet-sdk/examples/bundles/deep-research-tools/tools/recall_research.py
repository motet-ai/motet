"""
Motet SDK - Deep Research Example: Recall Research Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
Recall previously completed deep research reports by topic. Completes the
research lifecycle: the research workflow's synthesize step keeps each
report in the bundle's user-scoped state, and this tool reads it back
without re-running the full pipeline.

Demonstrates @motet.tool for custom bundle tool registration and reading
the bundle's own motet.state from a tool (reports survive across
conversations).

Dependencies:
- motet_sdk: @motet.tool decorator, get_motet_context
- pydantic: tool parameter schema
- commands._reports: the shared report store (keys, topic matching)

Usage:
The agent can call this tool when the user asks about previously
researched topics:
  "What did we find about quantum computing?"
  → deep-research.recall_research(topic="quantum computing")

Notes:
- Registered as deep-research.recall_research via the bundle loader.
- Reads ``report:<topic-slug>`` in the ``user`` scope: the topic's own key
  first (``recall_path: "exact"``), then topics whose words cover at least
  80% of the query's words (``recall_path: "topic_match"``).
- Each result carries ``state_key``, the key it was read from.
"""

from __future__ import annotations

from typing import Any, Dict

from pydantic import BaseModel, Field

from motet_sdk import get_motet_context, motet

from ..commands._reports import recall_reports


class RecallResearchParams(BaseModel):
    """Input for recall_research tool."""

    topic: str = Field(..., description="Topic or keywords to search for in past research reports")
    limit: int = Field(default=3, ge=1, le=10, description="Maximum number of reports to return")


def _fmt(res: Dict[str, Any]) -> str:
    count = res.get("result_count", 0)
    topic = res.get("topic", "?")
    return f"recall_research(topic={topic!r}, found={count})"


@motet.tool(
    description=(
        "Recall a previously completed deep research report. Use when the "
        "user asks about a topic that was already researched. Do not use it to "
        "research a new topic; run workflow_deep-research.research instead. Accepts "
        "'topic' (string, required) and 'limit' (int, default 3). Returns the matching "
        "reports as results, with result_count."
    ),
    name="recall_research",
    schema=RecallResearchParams,
    observation_formatter=_fmt,
    category="research",
    cost_class="low",
    keywords=["research", "recall", "report", "findings"],
)
def recall_research(params: Dict[str, Any]) -> Dict[str, Any]:
    """Recall previously stored research reports by topic."""
    parsed = RecallResearchParams(**(params or {}))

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
        results, path = recall_reports(ctx, parsed.topic, parsed.limit)
    except Exception as exc:
        return {
            "topic": parsed.topic,
            "results": [],
            "result_count": 0,
            "error": f"Report lookup failed: {exc}",
        }
    return {
        "topic": parsed.topic,
        "results": results,
        "result_count": len(results),
        "recall_path": path,
    }
