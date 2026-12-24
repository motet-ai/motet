"""
Motet - Message a Running Sub-agent

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    ``core.message_agent``: an agent tells one of the sub-agents it started
    in the background (``core.spawn_agents`` with ``wait: false``) something
    while it works. The message goes to the sub-agent's conversation inbox
    and the sub-agent reads it at its next step, labelled as from the agent
    that started it. It has no answer of its own: the sub-agent answers by
    finishing.

Dependencies:
    - motet.core.orchestration.turn.background_work: the calling loop and its work record
    - motet.core.conversations.inbox: the sub-agent's inbox

Usage:
    motet.tools.execute("core.message_agent", conversation_id="iso-7f3a", message="Skip the 2024 figures.")

Notes:
    - The work record decides who may be written to: a sub-agent of the
      calling loop, while it runs. Any other conversation is refused, and so
      is one that has finished or waits for an approval
    - The message is an agent's: it is no approval and never the person's words
"""

from __future__ import annotations

from typing import Any, Dict

import structlog
from pydantic import BaseModel, ConfigDict, Field

from motet.core.commands.context import get_motet_context_optional

from ..protocol import err, ok
from ..registry import ToolRegistry

logger = structlog.get_logger(__name__)

TOOL_NAME = "core.message_agent"
MAX_MESSAGE_CHARS = 20_000


class Params(BaseModel):
    """What to tell which sub-agent."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(..., description="The sub-agent's conversation id, as core.spawn_agents returned it.")
    message: str = Field(
        ..., min_length=1, max_length=MAX_MESSAGE_CHARS,
        description=("What it should know or do differently. It sees only its task and what you write here, not this "
                     "conversation."),
    )


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Put a message in a running sub-agent's inbox, or say why it cannot be."""
    from motet.core.conversations.inbox import (
        SENDER_PARENT, WORK_RUNNING, WORK_WAITING, ConversationInbox, new_entry,
    )
    from motet.core.orchestration.turn.background_work import KIND_SUBAGENT, owner_of, running_loop
    from motet.core.orchestration.turn.turn_inbox import wake_loop

    message, child_cid = str(params.get("message") or "").strip(), str(params.get("conversation_id") or "").strip()
    if not message:
        return err("message is empty")
    motet = get_motet_context_optional()
    loop = running_loop(motet) if motet is not None else None
    item = loop.box.work(loop.work_id).get(child_cid) if loop is not None else None
    if motet is None or loop is None or item is None or item.about.get("kind") != KIND_SUBAGENT:
        return err("That is not a sub-agent you started with wait false in this turn. You can write only to those, "
                   "by the conversation id you were given.")
    if item.state == WORK_WAITING:
        return err("That sub-agent waits for an approval and reads nothing until it is decided.")
    if item.state != WORK_RUNNING:
        return err("That sub-agent has finished: its result is in your messages, or comes next.")
    agent_id = str((getattr(motet, "metadata", None) or {}).get("agent_id") or "")
    box = ConversationInbox(loop.box.tenant_id, child_cid)
    entry = new_entry(owner_of(motet), child_cid, {"text": message}, sender=SENDER_PARENT, agent_id=agent_id)
    wrote = box.write(entry, loop_id=str(item.about.get("command_id") or ""), task_id="", mode="running")
    logger.info("subagent_messaged", conversation_id=loop.box.conversation_id, child_conversation_id=child_cid,
                message_id=entry.message_id, outcome=wrote.outcome)
    if wrote.outcome != "steered":
        return err("That sub-agent has not begun yet, or is just finishing, so it was not told. If its result does "
                   "not come next, send the message again.")
    if wrote.wake:
        wake_loop(box.tenant_id, wrote.wake)
    return ok({"conversation_id": child_cid, "delivered": True,
               "note": "It reads this at its next step. Its result still comes to you when it is done."})


def _fmt(res: Dict[str, Any]) -> str:
    if res.get("status") != "success":
        return f"message_agent(error={res.get('error')})"
    result = res.get("result") or {}
    return f"Delivered to {result.get('conversation_id')}. {result.get('note')}"


def register(registry: ToolRegistry) -> None:
    """Register the tool that writes to a running sub-agent."""
    registry.register(
        name=TOOL_NAME,
        func=run,
        description=(
            "Tell a sub-agent you started with core.spawn_agents (wait false) something while it works: a correction, "
            "a fact another one found, or to stop looking and write up what it has. It reads the message at its next "
            "step. Returns that it was delivered, not an answer: the sub-agent answers with its result. Do not use it "
            "for a sub-agent that has finished, for another conversation, or to ask how far one is."
        ),
        tool_schema=Params,
        observation_formatter=_fmt,
        category="orchestration",
        priority=2,
        data_types=["message"],
        keywords=["message sub-agent", "steer", "redirect", "tell agent", "correct", "sub-agent"],
        presentation={"activity": "Messaging a sub-agent"},
    )


__all__ = ["MAX_MESSAGE_CHARS", "TOOL_NAME", "Params", "register", "run"]
