"""
Motet - Memory Forget Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Agent memory forget tool. Deletes the caller's targeted memories from KV
    and the long-term vector index; rows of other principals in the project
    are skipped. ``description`` forgets the caller's own long-term facts
    that match a sentence by meaning, and ``subject`` the current facts
    about a subject ("home city"), which is how "please forget that ..." and
    "forget where I live" are handled in one call: the facts injected into
    a turn carry no ids. When neither matches, the result lists the
    closest facts with their ids for a second call. ``memory_ids`` deletes
    exact rows. Deleting other people's facts is the tenant-admin memories
    routes' alone.

Dependencies:
    - pydantic: Tool parameter schema
    - MotetContext: ``motet.memory.forget`` (the SDK's ``ForgetResult``)
    - structlog: Structured error logging

Usage:
    from motet.core.tools.builtin.memory_forget import run

    result = run({"description": "my favourite fruit is the persimmon"})
    # {"status": "success", "forgotten": [{"id": ..., "text": ...}], "cascaded": [], "message": ...}
    result = run({"description": "where I live", "subject": "home city"})
    # the current home city fact and the cities it replaced
    result = run({"memory_ids": ["mem_123"]})

Notes:
    - Not on the default store/recall pin list. Separate forget-intent pins
      admit this tool when the user says "forget that" / "please forget".
    - ``description`` uses long-term recall's retrieval (the caller's own
      facts in this tenant and project, never filtered by conversation)
      with stricter forget bars, deletes every fact within a small margin of
      the best match, and returns their text so the reply can say what was
      forgotten. ``subject`` matches the caller's current facts by their
      stored subject (the same subject, or one's words containing the
      other's, when that names one subject); a text match on one value of
      that subject keeps its other current facts. No match is a success
      with ``deleted: 0``, a message that nothing was forgotten, and
      ``candidates`` (the closest current facts, with ids).
    - Forgetting a fact also forgets the facts it superseded (``cascaded``,
      named in the message); the conversation it was learned in stays.
    - The tenant-admin memories routes (``POST /facts/people/{id}/forget``,
      ``DELETE /facts/project/{id}``) are the only path that deletes other
      principals' rows or project facts.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import structlog
from pydantic import BaseModel, Field, ValidationError

from ..registry import ToolRegistry
from motet.core.commands.context import get_motet_context_optional

logger = structlog.get_logger(__name__)


class Params(BaseModel):
    """Parameters for deleting existing memory items."""

    description: Optional[str] = Field(
        default=None,
        description=(
            "What to forget, as a sentence about the fact. When the fact is in what "
            "you know from memory, copy its text (e.g. 'You moved to Lisbon last "
            "month'); otherwise restate it (e.g. 'my favourite fruit is the "
            "persimmon'). Forgets the user's own stored facts that match it by meaning."
        ),
    )
    subject: Optional[str] = Field(
        default=None,
        description=(
            "What the fact is about, as a short phrase like the subject it was stored "
            "with (e.g. 'home city', 'job', 'usual coffee order'). Forgets the user's "
            "current facts on that subject and the older ones they replaced. Pass it "
            "with description when the user names only what to forget ('forget where "
            "I live': description 'where I live', subject 'home city')."
        ),
    )
    memory_ids: Optional[List[str]] = Field(
        default=None,
        description="Exact memory IDs to delete, when you already have them from core.memory_recall.",
    )


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Forget the user's facts by description, subject or ids."""
    try:
        parsed = Params.model_validate(params or {})
    except ValidationError as exc:
        return {"error": str(exc)}

    motet = get_motet_context_optional()
    if motet is None or getattr(motet, "memory", None) is None:
        return {"error": "Motet context is required to forget memory"}

    memory_ids = list(parsed.memory_ids or []) or None
    description = (parsed.description or "").strip() or None
    subject = (parsed.subject or "").strip() or None
    by_fact = bool(description or subject)
    if not memory_ids and not by_fact:
        return {"error": "description, subject or memory_ids is required"}
    if by_fact and memory_ids:
        return {"error": "Use description and subject alone, without memory_ids"}

    try:
        result = motet.memory.forget(memory_ids, description=description, subject=subject)
    except Exception as exc:
        logger.error(
            "memory_forget_failed",
            error=str(exc),
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return {"error": str(exc)}

    forgotten = [ref.model_dump() for ref in result.forgotten]
    cascaded = [ref.model_dump() for ref in result.cascaded]
    candidates = [fact.model_dump(mode="json") for fact in result.candidates]
    if forgotten:
        message = f"Forgot {len(forgotten)} stored fact(s): " + "; ".join(ref["text"] for ref in forgotten)
    elif by_fact:
        message = "No stored fact matched the request; nothing was forgotten"
        if candidates:
            message += (
                ". The user's closest stored facts: " + "; ".join(
                    f"{fact['text']} (id {fact['id']}"
                    + (f", subject {fact['subject']}" if fact.get("subject") else "") + ")"
                    for fact in candidates
                )
                + ". If one of them is what the user asked to forget, call core.memory_forget "
                "again with its id in memory_ids; otherwise tell the user nothing was forgotten."
            )
    else:
        message = "No stored fact has those ids; nothing was forgotten"
    if cascaded:
        message += "; with the older facts they replaced: " + "; ".join(ref["text"] for ref in cascaded)
    out: Dict[str, Any] = {
        "status": "success",
        "forgotten": forgotten,
        "cascaded": cascaded,
        "message": message,
    }
    if candidates:
        out["candidates"] = candidates
    return out


def _fmt(res: Dict[str, Any]) -> str:
    if "error" in res:
        return f"memory_forget(error={res['error']})"
    return f"memory_forget(forgotten={len(res.get('forgotten') or [])}, cascaded={len(res.get('cascaded') or [])})"


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.memory_forget",
        description=(
            "Delete the user's stored memories. Use when the user asks you to "
            "forget something: pass description with what to forget (copy the "
            "fact's text when it is in what you know from memory, e.g. 'You "
            "moved to Lisbon last month'), and subject too when the user names only "
            "what it is about ('forget where I live': subject 'home city'). The "
            "user's own matching facts are deleted, with no need to recall ids "
            "first. Facts the forgotten one replaced go with it. Returns what "
            "was forgotten (text and ids); when nothing matched, it lists the "
            "closest facts with ids so you can forget one by memory_ids. "
            "memory_ids deletes exact items."
        ),
        func=run,
        tool_schema=Params,
        priority=6,
        observation_formatter=_fmt,
        category="memory",
        keywords=["forget", "delete memory", "unremember", "erase"],
        presentation={"activity": "Removing from memory"},
    )


__all__ = ["register"]
