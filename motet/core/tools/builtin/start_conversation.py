"""
Motet - core.start_conversation: offer the person a new chat on one topic

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    ``core.start_conversation(title, brief, mode)`` shows the person a card
    with the title and the whole brief. Their click creates the
    conversation (``motet.core.conversations.started``); the call itself
    creates nothing. ``discuss`` opens the new chat for them to talk in;
    ``do`` also sends the brief there as their message, after they have
    read and may have edited it.

    The answer carries the card's fields under ``conversation_offer``; the
    agent loop finds them in the call's result (``find_conversation_offer``),
    streams them as a ``conversation_offer`` frame and keeps them with the
    call's row in the stored turn, so a reload shows the card. The model
    reads ``text``.

Dependencies:
    - motet.core.conversations.started: the limits and the click
    - motet.core.orchestration.turn.background_work: the loop the call came from, the per-turn count

Usage:
    core.start_conversation(title="Boat insurance", mode="discuss",
                            brief="Goal: pick an insurer for the blue boat. Decided: ... Open: ...")

Notes:
    - Offered only where a person can click: an agent answering in a
      person's own chat. Not in a schedule's fire, a workflow, a handoff,
      for a service principal, or to a sub-agent.
    - A turn offers at most ``MAX_OFFERS_PER_TURN`` cards.
"""

from __future__ import annotations

import uuid
from typing import Any, Dict, List, Literal, Optional

import structlog
from pydantic import BaseModel, ConfigDict, Field

from motet.core.commands.context import get_motet_context_optional
from motet.core.conversations.started import DISCUSS, DO, MAX_BRIEF_CHARS, MAX_TITLE_CHARS
from motet.core.tools.protocol import err
from motet.core.tools.registry import ToolRegistry

logger = structlog.get_logger(__name__)

TOOL_NAME = "core.start_conversation"
#: The key of the card's fields in the call's answer, the frame the loop streams and the field of the stored row.
OFFER_KEY = "conversation_offer"
MAX_OFFERS_PER_TURN = 3

NOWHERE_TO_CLICK = ("A new chat can only be offered by an agent answering in a chat a person has open, not in a "
                    "workflow, a schedule or for an agent another one handed over to. Carry on here, or start a "
                    "sub-agent.")


class Params(BaseModel):
    """The new chat to offer."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=MAX_TITLE_CHARS,
                       description="The new chat's name in the user's list: a few words on its topic.")
    brief: str = Field(
        ..., min_length=1, max_length=MAX_BRIEF_CHARS,
        description=(
            "What the agent in the new chat needs for this topic, since it starts without this conversation: the "
            "goal, what is decided and why, what is still open, the facts and results needed and the ids of files "
            "that matter. "
            "Save anything it needs from the workspace as a file first. Leave out the user's standing preferences "
            "and saved memories: the new chat has them. The user reads the whole brief."
        ),
    )
    mode: Literal["discuss", "do"] = Field(
        default=DISCUSS,
        description=(
            "do: the user asked for work to be done or written in the new chat; they press Start and the brief is "
            "sent there as their request, so write it as the task to carry out. discuss: they want to talk a topic "
            "over there; nothing runs until they write."
        ),
    )


def find_conversation_offer(result: Any) -> Optional[Dict[str, Any]]:
    """The card's fields in a tool call's result, wherever its envelope put them, or None."""
    found: List[Any] = [result]
    for _ in range(2):
        found += [part.get(key) for part in list(found) if isinstance(part, dict) for key in ("result", "data")]
    for part in found:
        offer = part.get(OFFER_KEY) if isinstance(part, dict) else None
        if isinstance(offer, dict) and offer.get("offer_id"):
            return offer
    return None


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Show the card, or say why there is none."""
    from motet.core.distributed.task_control import fire_of
    from motet.core.orchestration.scheduling.stop_notices import SERVICE_OWNER_PREFIXES
    from motet.core.orchestration.turn.background_work import count_for_turn, running_loop

    try:
        parsed = Params.model_validate(params or {})
    except ValueError as exc:
        return err(f"validation error: {exc}")
    motet = get_motet_context_optional()
    if motet is None:
        return err("core.start_conversation needs a conversation.")
    loop = running_loop(motet)
    if loop is None or fire_of(motet) or str(motet.principal_id or "").startswith(SERVICE_OWNER_PREFIXES):
        return err(NOWHERE_TO_CLICK)
    if not count_for_turn(motet, loop, "offers", MAX_OFFERS_PER_TURN):
        return err(f"A turn offers at most {MAX_OFFERS_PER_TURN} new chats.")

    offer = {
        # The same on a replay of this call, so the card and what it creates stay one.
        "offer_id": uuid.uuid5(uuid.NAMESPACE_URL, f"motet:offer:{motet.command_id}").hex,
        "conversation_id": str(motet.conversation_id),
        "title": " ".join(parsed.title.split()),
        "brief": parsed.brief.strip(),
        "mode": parsed.mode,
    }
    text = (f"The user now sees a card for a new chat, “{offer['title']}”, with your brief. Nothing is created until "
            f"they press {'Start' if parsed.mode == DO else 'Open new chat'}; do not say it was. Do not offer it "
            "again.")
    if not _searchable(motet):
        text += (" The new chat cannot search this conversation, so the brief is all it will know: say so if "
                 "something it needs is not in it.")
    logger.info("conversation_offered", conversation_id=motet.conversation_id, mode=parsed.mode,
                brief_chars=len(offer["brief"]))
    return {"status": "success", OFFER_KEY: offer, "text": text}


def _searchable(motet: Any) -> bool:
    """Whether this conversation's exchanges are indexed for conversation search."""
    from motet.core.conversations.registry import memory_extraction_enabled_sync
    from motet.core.memory.policy import resolve_memory_policy

    tenant_id, project_id = str(motet.tenant_id or ""), str(motet.project_id or "")
    if not memory_extraction_enabled_sync(project_id, tenant_id, str(motet.principal_id or ""),
                                          str(motet.conversation_id)):
        return False
    agent_id = str((motet.metadata or {}).get("agent_id") or "") or None
    return bool(resolve_memory_policy(tenant_id, project_id=project_id, agent_id=agent_id).memory)


def _fmt(res: Dict[str, Any]) -> str:
    """What the model reads: the outcome, never the brief it just wrote."""
    return str(res.get("text") or res.get("error") or "")


def register(registry: ToolRegistry) -> None:
    """Register the tool that offers a new chat."""
    registry.register(
        name=TOOL_NAME,
        func=run,
        description=(
            "Open a new, separate chat about one topic of this conversation. Call it as soon as the user asks "
            "for one ('let's discuss that in a new chat', 'do that in a new chat'), or when a side topic deserves "
            "its own. Returns at once, having shown them your brief with a button, and pressing it is their yes: "
            "never ask in words whether to open a chat, and do not collect details first. Put what you know in "
            "the brief and say there what is still open; the new chat can ask. "
            "Do not use it to split up your own work (core.spawn_agents), to ask a sub-agent (core.ask_agent) "
            "or to read a past conversation (core.conversation_search)."
        ),
        tool_schema=Params,
        observation_formatter=_fmt,
        category="orchestration",
        priority=4,
        keywords=["new chat", "new conversation", "separate chat", "discuss separately", "move this topic",
                  "continue elsewhere"],
        presentation={"activity": "Offering a new chat"},
    )


__all__ = ["MAX_OFFERS_PER_TURN", "OFFER_KEY", "Params", "TOOL_NAME", "find_conversation_offer", "register", "run"]
