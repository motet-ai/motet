"""
Motet - Memory Recall Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Agent-facing query recall over the user's and the project's facts
    (issue #217). Wraps MemoryManager.hybrid_retrieve / the memory_recall
    command. Unlike the turn's automatic recall it also returns facts a
    newer fact replaced, so questions about the past ("where did I live
    before?") can be answered; every fact comes back as ``motet.memory``
    returns it (the SDK's ``Fact``: id, text, status, source, owner,
    dates), most relevant first.

Dependencies:
    - pydantic: Tool parameter schema
    - MotetContext: identity and MemoryManager / MotetMemoryHelper facade

Usage:
    from motet.core.tools.builtin.memory_recall import run

    result = run({"query": "what do I know about the user's kids?"})

Notes:
    - The turn's memory stage already injects the relevant current facts.
      Call this when that injection is not enough or the user asked to look up
      a specific fact.
    - Recall searches the principal's long-term memory in this project
      across all their conversations; it takes no conversation filter.
    - ``include_superseded`` defaults to true for this tool; the observation
      lists each fact as ``[current|held, unconfirmed|replaced, source, date]
      text``. A held fact contradicts a current one and waits for the person.
"""

from __future__ import annotations

from typing import Any, Dict, List

from pydantic import BaseModel, Field, ValidationError

from motet.core.memory.facts import FACT_STATE_CURRENT, FACT_STATE_HELD

from ..registry import ToolRegistry
from motet.core.commands.context import get_motet_context_optional


class Params(BaseModel):
    """Parameters for query-based hybrid memory recall."""

    query: str = Field(
        ...,
        description="Natural-language question or topic to look up in memory",
    )
    limit: int = Field(default=5, ge=1, le=50, description="Maximum memories to return")
    include_superseded: bool = Field(
        default=True,
        description="Also return facts a newer fact replaced (for questions about the past)",
    )


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Recall memories by natural-language query via hybrid retrieve."""
    try:
        parsed = Params.model_validate(params or {})
    except ValidationError as exc:
        return {"error": str(exc)}

    motet = get_motet_context_optional()
    if motet is None or getattr(motet, "memory", None) is None:
        return {"error": "Motet context is required to recall memory"}

    query = parsed.query.strip()
    if not query:
        return {"error": "query is required and cannot be empty"}

    try:
        recalled = motet.memory.recall(query, parsed.limit, include_superseded=parsed.include_superseded)
    except Exception as exc:
        return {"error": str(exc)}

    items = [fact.model_dump(mode="json") for fact in recalled]
    return {"status": "success", "items": items, "count": len(items)}


_STATUS_LABELS = {FACT_STATE_CURRENT: "current", FACT_STATE_HELD: "held, unconfirmed"}


def _fact_label(item: Dict[str, Any]) -> str:
    """``status, source, date`` for a recalled fact."""
    status = _STATUS_LABELS.get(item["status"], "replaced")
    return ", ".join((status, item["source"], str(item["valid_from"])[:10]))


def _fmt(res: Dict[str, Any]) -> str:
    if "error" in res:
        return f"memory_recall(error={res['error']})"
    items = res.get("items") or []
    if not items:
        return "memory_recall(n=0)"
    lines: List[str] = []
    for item in items[:8]:
        content = str(item.get("text") or "")
        snippet = content[:200].replace("\n", " ")
        lines.append(f"[{_fact_label(item)}] {snippet}")
    body = "\n".join(lines)[:1200]
    return f"memory_recall(n={len(items)})\n{body}"


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.memory_recall",
        description=(
            "Look up facts already stored about the user and the project, by meaning, "
            "with a natural-language query such as 'user's kids'. Chat already gives you "
            "the relevant current facts each turn; use when those are not enough, the user "
            "asks what you know about them or what they told you before, or the question is "
            "about the past (facts a newer one replaced come back marked replaced; a held "
            "fact contradicts a current one and is not confirmed). Do not use to save "
            "something new: that is core.memory_store. Returns facts with ids, status, "
            "source and date."
        ),
        func=run,
        tool_schema=Params,
        priority=6,
        observation_formatter=_fmt,
        category="memory",
        keywords=["recall", "memory", "lookup", "what do you know about me", "what did I tell you"],
        presentation={"activity": "Searching memory"},
    )


__all__ = ["register"]
