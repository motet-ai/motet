"""
Motet SDK - Background Thinker Example: Reflect Command

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-14

Description:
The core scheduled command: read the topic's past insights from the
bundle's state, use LLM inference to generate deeper analysis, then
append the new insight to the same state key.  Each reflection cycle
builds on prior thinking, creating an evolving chain of progressively
deeper understanding.

Demonstrates motet.models.infer() for autonomous LLM reasoning and
motet.state for persistent knowledge loops (write → schedule tick →
read → think → write).

Dependencies:
- motet_sdk: command decorator and MotetContext typing
- pydantic: structured command inputs
- _insights: the user-scoped insight list in motet.state

Usage:
Typically invoked by the scheduler (not called directly):
  # The schedule created by start_thinking calls this automatically
  background-thinker.reflect(topic="quantum computing")

Can also be called manually for a single ad-hoc reflection:
  motet.do(reflect, data=ReflectData(topic="AI safety"))

Notes:
- Insights for a topic live under ``insights:<topic-slug>`` in the
  ``user`` state scope, where recall_insights and check_insights read them.
- Each insight records its iteration number so the LLM can reference how
  many reflection cycles have occurred.
- The result carries ``state_key`` (the key the insight was appended to)
  and ``store_status`` (``stored`` or ``error: ...``).
- The reflection prompt encourages the LLM to go beyond surface analysis:
  identify contradictions, form hypotheses, and suggest questions worth
  investigating further.
"""

from __future__ import annotations

from typing import Any, Dict, List

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet

from . import _insights as store


class ReflectData(BaseCommandData):
    """Input for background-thinker.reflect."""

    topic: str = Field(..., description="Topic to reflect on")
    provider: str = Field(default="openai", description="LLM provider")
    model_name: str = Field(default="gpt-4o-mini", description="LLM model name")


_PRIOR_LIMIT = 5

_SYSTEM_PROMPT = """\
You are a deep thinker engaged in ongoing background reflection.  Your job \
is to build progressively deeper understanding of a topic over multiple \
thinking sessions.  Each session you receive your prior insights and must \
advance the thinking — don't repeat what you already know.

Guidelines:
- Identify patterns, contradictions, or gaps in your prior thinking.
- Form hypotheses worth testing or questions worth investigating.
- Connect ideas across different facets of the topic.
- Be specific and concrete — avoid generic platitudes.
- If this is your first reflection, lay the foundational framework.
- Output a concise insight (3-5 paragraphs) with a clear thesis.\
"""


def _format_prior_insights(items: List[Dict[str, Any]]) -> str:
    """Format stored insights (oldest first) into a text block for the reflection prompt."""
    parts = [f"--- Reflection #{i.get('iteration', '?')} ---\n{i.get('content', '')}" for i in items]
    return "\n\n".join(parts) if parts else "(No prior thinking on this topic.)"


@motet.command(
    timeout_seconds=120,
)
def reflect(data: ReflectData, motet: MotetContext) -> Dict[str, Any]:
    """Run one reflection cycle: recall prior thinking, generate new insight, store it."""

    stored = store.load_insights(motet, data.topic)
    prior_items = stored[-_PRIOR_LIMIT:]

    iteration = store.next_iteration(stored)
    prior_text = _format_prior_insights(prior_items)

    user_prompt = (
        f"TOPIC: {data.topic}\n\n"
        f"REFLECTION CYCLE: #{iteration}\n\n"
        f"PRIOR THINKING:\n{prior_text}\n\n"
        "Generate your next insight.  Build on what came before — go deeper, "
        "challenge assumptions, or explore a new angle."
    )

    result = motet.models.infer(
        provider=data.provider,
        model_name=data.model_name,
        messages=[
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.7,
        max_tokens=1500,
    )

    insight = result.get("content") or result.get("response") or ""

    state_key = None
    try:
        state_key = store.append_insight(motet, data.topic, insight, iteration)
        store_status = "stored"
    except Exception as exc:
        store_status = f"error: {exc}"

    return {
        "topic": data.topic,
        "iteration": iteration,
        "insight": insight,
        "prior_count": len(prior_items),
        "state_key": state_key,
        "store_status": store_status,
    }
