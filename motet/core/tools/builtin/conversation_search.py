"""
Motet - Conversation Search Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    Agent-facing search over the user's own past conversations in this
    project ("what did we decide about the boat?", "what did you tell me
    about visas last week?"). Wraps ``motet.conversations.search``:
    the user's exchanges (their message and the agent's reply) and
    conversation summaries, found by meaning and keywords, the date
    phrases in the query ranking what was said then first (or keeping to
    it, when the query asks what was said then). Results are passages labelled with who said
    them (``you`` is the user, ``agent`` the agent), the date and the
    conversation, as ``motet.conversations.search`` returns them (the
    SDK's ``ConversationSearchResult``, dumped to JSON). Searches run only
    when the model calls the tool; nothing is injected into a turn.

Dependencies:
    - pydantic: Tool parameter schema
    - MotetContext: identity and ``motet.conversations.search``
      (``core.conversation_search``)

Usage:
    from motet.core.tools.builtin.conversation_search import run

    result = run({"query": "what did we decide about the boat last week?"})
    result["results"][0]["passages"]   # [{"speaker": "you", "text": ...}, {"speaker": "agent", "text": ...}]

Notes:
    - A result from outside the query's dates is marked so in the
      observation; the model reads its date beside the others.
    - The conversation the call is made from is left out (its recent turns
      are in context) unless ``include_current``, which reaches its earlier
      turns that the history leaves out.
    - A conversation with no turn for 30 days is shelved: ``include_older``
      compares each of its exchanges with the query, which also happens on
      its own when nothing else matches; the observation says when older
      conversations were searched or a limit refused it.
    - Scope is the user's own conversations in the current project; a
      conversation marked "don't remember this chat" is never searched.
    - Facts (what the user told the agent to remember) come from the turn's
      memory block and ``core.memory_recall``; this tool is for what was
      said.
    - Bundle code that executes this tool needs ``conversations: read`` as
      well as the tool under ``tools`` (``motet_sdk.permissions.TOOL_AREAS``).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, ValidationError

from ..registry import ToolRegistry
from motet.core.commands.context import get_motet_context_optional


class Params(BaseModel):
    """Parameters for searching the user's past conversations."""

    query: str = Field(
        ...,
        description=(
            "What to find: the user's question in their own words with its specifics (e.g. 'what did we decide "
            "about the boat', 'what answer did you give me to the multiplication'), never one keyword: a single "
            "word ('multiplication') misses a chat that never used it. Keep date words in it ('last week', "
            "'in August', 'before I moved'): what was said then comes first."
        ),
    )
    limit: int = Field(default=5, ge=1, le=20, description="Maximum passages to return")
    include_current: bool = Field(
        default=False,
        description="Also search this conversation: on for its earlier turns that are left out of your context",
    )
    include_older: bool = Field(
        default=False,
        description=(
            "Also search the user's conversations with no turn for 30 days, exchange by exchange (a few seconds). "
            "It runs on its own when nothing else matches; turn it on when the results miss what the user means "
            "and the chat is older than a month"
        ),
    )


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Search the user's own past conversations."""
    try:
        parsed = Params.model_validate(params or {})
    except ValidationError as exc:
        return {"error": str(exc)}

    motet = get_motet_context_optional()
    if motet is None or getattr(motet, "conversations", None) is None:
        return {"error": "Motet context is required to search conversations"}
    query = parsed.query.strip()
    if not query:
        return {"error": "query is required and cannot be empty"}
    try:
        found = motet.conversations.search(query, limit=parsed.limit, include_current=parsed.include_current,
                                           include_older=parsed.include_older)
    except Exception as exc:
        return {"error": str(exc)}
    return {"status": "success", **found.model_dump(mode="json"), "count": len(found.results)}


def _fmt(res: Dict[str, Any]) -> str:
    if "error" in res:
        return f"conversation_search(error={res['error']})"
    results = res.get("results") or []
    window = res.get("date_range")
    head = f"conversation_search(n={len(results)}"
    if window:
        head += f", dates {window.get('start') or '…'} to {window.get('end') or 'now'}"
    older = res.get("older") or {}
    if older.get("searched"):
        head += ", older conversations searched"
    head += ")"
    lines: List[str] = [head]
    if older.get("refused"):
        lines.append("Older conversations (no turn for 30 days) were not searched: too many searches of them are "
                     "running; try include_older again shortly.")
    if not results:
        lines.append("Nothing in the user's past conversations matched.")
        return "\n".join(lines)
    for result in results[:8]:
        title = result.get("title") or "untitled"
        outside = "" if _inside(result.get("at"), window) else ", outside the dates"
        lines.append(f"[{result.get('date')}, conversation {result.get('conversation_id')} \"{title}\"{outside}]")
        for passage in result.get("passages") or []:
            who = {"you": "user", "agent": "you (agent)", "summary": "summary"}.get(passage.get("speaker"), "?")
            lines.append(f"  {who}: {passage.get('text')}")
    return "\n".join(lines)[:2400]


def _moment(value: Optional[str]) -> Optional[datetime]:
    """An ISO time from the JSON result, or None."""
    return datetime.fromisoformat(value) if value else None


def _inside(at: Any, window: Optional[Dict[str, Any]]) -> bool:
    """Whether a result's time is inside the date range (no range, or no time: inside)."""
    moment = _moment(at)
    if not window or moment is None:
        return True
    start, end = _moment(window.get("start")), _moment(window.get("end"))
    return (start is None or moment >= start) and (end is None or moment < end)


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.conversation_search",
        description=(
            "Search the user's own past conversations in this project for what was said. Use when the user "
            "asks about an earlier chat: 'what did we decide about...', 'what did you tell me about...', 'what "
            "did I say last week about...'. Pass the user's question as the query, not a keyword. Returns passages "
            "with who said them (the user or you), the date and the conversation. Put date words in the query "
            "('last week', 'in August', 'before I moved'): matches from then come first, and a result from other "
            "dates is marked. For facts the user asked you to remember, use what you know from memory or "
            "core.memory_recall instead."
        ),
        func=run,
        tool_schema=Params,
        priority=6,
        observation_formatter=_fmt,
        category="memory",
        keywords=["conversation", "history", "decided", "discussed", "last time", "earlier chat", "said"],
        presentation={"activity": "Searching your past conversations"},
    )


__all__ = ["register"]
