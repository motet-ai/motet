"""
Motet SDK - Expert Panel Example: Recall Discussion Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Recall past expert panel discussions by topic.  Reads the panels the
    discuss workflow's record_discussion step keeps in the bundle's
    user-scoped state and returns every perspective (optimist, skeptic,
    synthesizer) for a complete picture of prior analyses on a subject.

    Demonstrates:
    - @motet.tool for custom bundle tool registration
    - Reading the bundle's own motet.state from a tool, across conversations

Dependencies:
    - motet_sdk: @motet.tool decorator, get_motet_context
    - pydantic: tool parameter schema
    - commands._panels: the shared panel store (keys, topic matching)

Usage:
    The agent can call this tool when the user asks about past discussions:
      "What did the panel say about remote work?"
      → expert-panel.recall_discussion(topic="remote work")

Notes:
    - Reads ``panel:<topic-slug>`` in the ``user`` scope: the topic's own key
      first (``recall_path: "exact"``), then topics whose words cover at least
      80% of the query's words (``recall_path: "topic_match"``).
    - Rows are newest panel first, perspectives in panel order; each carries
      ``state_key``, the key it was read from.
"""

from __future__ import annotations

from typing import Any, Dict, List

from pydantic import BaseModel, Field

from motet_sdk import get_motet_context, motet

from ..commands._panels import PERSPECTIVES, recall_discussions


class RecallDiscussionParams(BaseModel):
    """Input for recall_discussion tool."""

    topic: str = Field(
        ...,
        description="Topic or keywords to search for in past panel discussions",
    )
    perspective: str = Field(
        default="all",
        description="Filter by perspective: 'optimist', 'skeptic', 'synthesizer', or 'all'",
    )
    limit: int = Field(
        default=6, ge=1, le=20,
        description="Maximum number of results to return",
    )


def _fmt(res: Dict[str, Any]) -> str:
    count = res.get("result_count", 0)
    topic = res.get("topic", "?")
    perspectives = res.get("perspectives_found", [])
    return f"recall_discussion(topic={topic!r}, found={count}, perspectives={perspectives})"


_PERSPECTIVE_ALIASES = {"synthesis": "synthesizer", "moderator": "synthesizer", "critic": "skeptic"}


def _perspectives_for(perspective: str) -> List[str]:
    """Map a requested perspective onto the panel's perspectives."""
    name = (perspective or "all").strip().lower()
    name = _PERSPECTIVE_ALIASES.get(name, name)
    if name in PERSPECTIVES:
        return [name]
    return list(PERSPECTIVES)


@motet.tool(
    description=(
        "Recall past expert panel discussions. Searches across all panel "
        "agents (optimist, skeptic, synthesizer) by topic. Use when the user asks "
        "about previously discussed topics. Do not use it to hold a new discussion; "
        "run workflow_expert-panel.discuss instead. Accepts 'topic' (string, "
        "required), 'perspective' ('optimist', 'skeptic', 'synthesizer', or 'all'), "
        "and 'limit' (int, default 6). Returns the matching contributions as results, "
        "with the perspectives found."
    ),
    name="recall_discussion",
    schema=RecallDiscussionParams,
    observation_formatter=_fmt,
    category="panel",
    cost_class="low",
    # Keep these past-tense. Bare "panel"/"discussion"/"debate" made this tool
    # outrank workflow_expert-panel.discuss for "run a panel on X", so the agent
    # searched for a way to recall a discussion that had never been held.
    keywords=[
        "past panel discussion",
        "prior panel analysis",
        "previously discussed topic",
        "recall past panel",
    ],
)
def recall_discussion(params: Dict[str, Any]) -> Dict[str, Any]:
    """Recall past expert panel discussions by topic."""
    parsed = RecallDiscussionParams(**(params or {}))

    try:
        ctx = get_motet_context()
    except Exception:
        ctx = None

    if not ctx or not getattr(ctx, "state", None):
        return {
            "topic": parsed.topic,
            "results": [],
            "result_count": 0,
            "perspectives_found": [],
            "error": "Bundle state not available in current context.",
        }

    try:
        results, path = recall_discussions(
            ctx, parsed.topic, _perspectives_for(parsed.perspective), parsed.limit
        )
    except Exception as exc:
        return {
            "topic": parsed.topic,
            "results": [],
            "result_count": 0,
            "perspectives_found": [],
            "error": f"Panel lookup failed: {exc}",
        }

    return {
        "topic": parsed.topic,
        "results": results,
        "result_count": len(results),
        "perspectives_found": sorted({r["perspective"] for r in results}),
        "recall_path": path,
    }
