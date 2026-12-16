"""
Motet - Memory Store Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    Agent-facing memory write tool. Writes a fact about the user at once
    ("remember this"), through ``motet.memory.store`` with the agent's
    identity: principal scope, indexed into long-term memory, recalled in
    any of their conversations in this project, with the conversation and
    turn it came from as evidence. The model says where it came from
    (``source``: ``user_stated`` when the user said it or asked to remember
    it, ``inferred`` when the agent concluded it), what kind it is, and
    what it is about (``subject``): a current fact with the same subject is
    superseded, never deleted. A fact is given to the model in every chat
    (pinned) only when the user asked for that (``pinned``) or it is
    safety-critical (``safety_critical``: an allergy, or a dietary
    restriction kept for a health or religious reason).

Dependencies:
    - pydantic: Tool parameter schema
    - MotetContext: identity, the memory policy and ``motet.memory.store``

Usage:
    from motet.core.tools.builtin.memory_store import run

    result = run({
        "content": "You live in Lisbon",
        "source": "user_stated",
        "kind": "profile",
        "subject": "home city",
    })
    result["superseded"]   # [{"id": ..., "text": "You live in Boston"}]

Notes:
    - Requires MotetContext (agent / tool_execution path). HTTP writes use
      the memories API, not this tool.
    - Every stored fact queues long-term vector indexing.
    - Only ``user_stated`` facts are injected as true; ``inferred`` ones are
      injected marked unconfirmed.
    - A fact is written to the person ("You live in Lisbon"): the memory
      manager turns third-person text around (``as_person_reads``), because
      the person reads it in their memory panel.
    - The organization's memory policy applies: with memory off for the
      project or agent, or a kind it does not keep, nothing is stored and
      the tool says why.
    - Writing a fact that is already current changes nothing and says so
      (``duplicate_of``).
    - Automatic chat recall already injects relevant facts; use this only
      when the user asked to remember something or stated a lasting fact.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, ValidationError

from ..registry import ToolRegistry
from motet.core.commands.context import get_motet_context_optional


class Params(BaseModel):
    """Parameters for remembering a fact about the user."""

    content: str = Field(
        ...,
        description=(
            "The fact as one self-contained sentence written to the user, in the second person "
            "(e.g. 'You live in Lisbon'); it is shown to them as their memory"
        ),
    )
    source: Literal["user_stated", "inferred"] = Field(
        ...,
        description=(
            "'user_stated' when the user said it or asked you to remember it; "
            "'inferred' when you concluded it yourself. Inferred facts are later shown as unconfirmed."
        ),
    )
    kind: Literal["preference", "profile", "instruction", "plan", "event", "knowledge"] = Field(
        default="knowledge",
        description=(
            "instruction (how you answer or act for them, however they phrase it: length and format, tone, "
            "language and spelling, units, citing sources, how to address them, things never to do; given to "
            "you in every chat), preference (a taste about the world: likes, diet, seats), profile (who they "
            "are: name, home, job, family), plan (something upcoming), event (something that happened, with "
            "its date), knowledge (anything else)"
        ),
    )
    subject: Optional[str] = Field(
        default=None,
        description=(
            "What the fact is about, as a short phrase (e.g. 'home city', 'job', 'usual coffee order'). "
            "A new fact with the same subject replaces the old one, so reuse the subject when a fact "
            "changes. Leave it out when the fact adds to others (a second pet, another trip)."
        ),
    )
    entities: List[str] = Field(
        default_factory=list,
        description="Names the fact mentions (people, places, products), if any",
    )
    safety_critical: bool = Field(
        default=False,
        description=(
            "true for an allergy or intolerance, or a dietary restriction kept for a health or religious reason "
            "(of the user or someone they look after): it is then given to you in every chat. false for a diet "
            "by choice and everything else"
        ),
    )
    pinned: bool = Field(
        default=False,
        description=(
            "true only when the user asked you to always keep this in mind (pin it); it is then given to you in "
            "every chat"
        ),
    )


def _policy_refusal(motet: Any, kind: str) -> Optional[str]:
    """Why the organization's memory policy refuses this fact here, or None."""
    resolver = getattr(getattr(motet, "memory", None), "memory_policy", None)
    if resolver is None:
        return None
    policy = resolver(motet)
    if not policy.memory:
        return "Memory is turned off for this project or agent; nothing was stored"
    if not policy.keeps_kind(kind):
        return f"This organization does not keep {kind} facts; nothing was stored"
    return None


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Remember a fact about the user with its source, kind and subject."""
    try:
        parsed = Params.model_validate(params or {})
    except ValidationError as exc:
        return {"error": str(exc)}

    motet = get_motet_context_optional()
    if motet is None or getattr(motet, "memory", None) is None:
        return {"error": "Motet context is required to store memory"}

    content = parsed.content.strip()
    if not content:
        return {"error": "content is required and cannot be empty"}
    refusal = _policy_refusal(motet, parsed.kind)
    if refusal:
        return {"error": refusal}

    try:
        result = motet.memory.store(
            content,
            kind=parsed.kind,
            subject=parsed.subject,
            source=parsed.source,
            entities=list(parsed.entities or []),
            **({"safety_critical": True} if parsed.safety_critical else {}),
            **({"pinned": True} if parsed.pinned else {}),
        )
    except Exception as exc:
        return {"error": str(exc)}

    superseded = [ref.model_dump() for ref in result.superseded]
    if result.duplicate_of:
        message = f"Already remembered (memory {result.duplicate_of}); nothing new was stored"
    elif result.status == "held":
        message = f"Memory stored with ID {result.id}, held for the user to confirm before it is used"
    else:
        message = f"Memory stored with ID {result.id} and queued for long-term recall"
        if superseded:
            message += "; it replaces: " + "; ".join(ref["text"] for ref in superseded)
    return {
        "status": "success",
        "memory_id": result.id,
        "fact_status": result.status,
        "source": parsed.source,
        "kind": parsed.kind,
        "subject": parsed.subject,
        "safety_critical": parsed.safety_critical,
        "pinned": parsed.pinned,
        "conversation_id": getattr(motet, "conversation_id", None),
        "superseded": superseded,
        "duplicate_of": result.duplicate_of,
        "message": message,
    }


def _fmt(res: Dict[str, Any]) -> str:
    if "error" in res:
        return f"memory_store(error={res['error']})"
    return f"memory_store({res.get('message', '')})"


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.memory_store",
        description=(
            "Save a new fact about the user so it is kept across their conversations in "
            "this project and given back automatically when relevant. Use when the user "
            "asks you to remember, note or keep something ('remember that I'm vegetarian', "
            "'don't forget my sister is Maya') or states a lasting fact or preference; say "
            "whether the user stated it or you inferred it. When a fact changes (they "
            "moved, changed job), store the new one with the same subject and it replaces "
            "the old one. Do not use to look up what is already known (that is "
            "core.memory_recall) or for routine conversation. Returns the new memory_id "
            "and the facts it replaced."
        ),
        func=run,
        tool_schema=Params,
        priority=6,
        observation_formatter=_fmt,
        category="memory",
        keywords=["remember", "memory", "store", "save", "preference"],
        presentation={"activity": "Saving to memory"},
    )


__all__ = ["register"]
