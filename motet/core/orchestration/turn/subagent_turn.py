"""
Motet - Sub-agent Turn

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    A ``core.spawn_agents`` child's run in its own conversation. The child
    holds the conversation as a root turn does, so a message the person
    sends there while it works joins its loop. When the loop ends the child
    stores its reply, with those messages, and frees the conversation: the
    person's next message starts a follow-up turn, whether or not the
    child's siblings are done. Its result carries what the person told it,
    for the parent to read beside the answer. A child that works in the
    background (``AgentData.reports_to``) then puts its result where its
    parent's loop reads it. A finished child that its parent asks for more
    (``AgentData.asked``) runs the same way, reading its stored turns first and
    storing the request there as its parent's message.

Dependencies:
    - .turn_inbox: the conversation's marker and inbox, as the loop holds them
    - motet.core.conversations.children: the child conversation's rows
    - motet.core.tools.builtin.spawn_agents: what counts as a child's answer
    - .background_subagents: reporting to a parent that does not wait

Usage:
    result = run_subagent(motet, data)          # in core.agent_loop
    result = finish_subagent(motet, result)     # after an approval resumed the child
    free_lost_subagent(motet, child_cid)        # the fan-in, for a child that failed

Notes:
    - A child runs under its parent's task: the marker names that task, so
      Stop on the parent stops the child and frees its conversation
    - A child that waits for an approval frees its conversation and claims it
      again to go on
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Sequence

import structlog

from motet.core.types import INBOX_METADATA_KEY, Message, is_inbox_message

logger = structlog.get_logger(__name__)


def told_by_person(messages: Sequence[Message]) -> List[str]:
    """What the person wrote to a loop while it ran, in the order it read them."""
    told: List[str] = []
    for message in messages:
        about = (message.metadata or {}).get(INBOX_METADATA_KEY) or {}
        if message.role != "user" or about.get("sender") != "person" or about.get("answered") is False:
            continue
        files = ", ".join(str(a.get("filename") or "a file") for a in message.attachments or [])
        told.append(f"{message.content or ''}{f' [attached: {files}]' if files else ''}".strip())
    return told


def run_subagent(motet: Any, data: Any) -> Dict[str, Any]:
    """Run a sub-agent's loop while it holds its conversation; its result, stored there."""
    from motet.core.agents.registry import CORE_SUBAGENT_ID
    from motet.core.conversations.children import parent_registry_scope
    from motet.core.orchestration.turn.turn_inbox import enter_conversation
    from motet.core.reasoning.react.agent import run_agent

    from motet.core.orchestration.turn.background_subagents import report, report_failure

    _, surface_id = parent_registry_scope(motet, "")
    to = data.reports_to
    listed_in = f"{to['conversation_id']}:{to['work_id']}" if to else ""
    inbox = enter_conversation(motet, agent_id=CORE_SUBAGENT_ID, surface_id=surface_id or "", listed_in=listed_in)
    try:
        if data.asked:
            # Read once the conversation is this loop's: a turn that ran there first is part of it.
            data = _with_stored_turns(motet, data)
        result = finish_subagent(motet, run_agent(motet, data))
    except Exception as exc:
        inbox.abandon(stored=False)
        if to:
            report_failure(motet, to, task=data.input, error=exc)
        raise
    if to:
        report(motet, to, task=data.input, raw=result)
    return result


def _with_stored_turns(motet: Any, data: Any) -> Any:
    """``data`` with its conversation's stored turns and the request after them, which is stored there now.

    The request is the parent's message, never the person's words, and is marked so for every later reader.
    """
    from motet.core.commands.command_data_classes import PrepareContextData
    from motet.core.conversations.children import store_child_reply
    from motet.core.conversations.inbox import SENDER_PARENT
    from motet.core.orchestration.turn.phases import prepare_context
    from motet.core.orchestration.turn.prepare import to_turn_messages
    from motet.core.orchestration.turn.turn_inbox import inbox_message

    request = inbox_message({"sender": SENDER_PARENT, "message_id": str(motet.command_id), "text": data.input},
                            at=time.time())
    system = list(data.conversation_history or [])
    prepared = motet.do(prepare_context, data=PrepareContextData(messages=[*system, request],
                                                                 include_memory_recall=False))
    # Stored after the read, so the history holds it once. The store is a journaled call: a re-entry of this run
    # makes it again and is answered from the journal, so it may not be skipped then.
    store_child_reply(motet, child_cid=str(getattr(motet, "conversation_id", None) or ""), answer={}, joined=[request])
    # The sub-agent's instructions first, as on its first run: the merge puts a request's system messages after the
    # stored turns.
    instructions = {(m.role, m.content) for m in system}
    history = [*system, *(m for m in to_turn_messages(prepared["prepared_messages"])
                          if (m.role, m.content) not in instructions)]
    # The history ends with the request, so the loop adds nothing for ``input``: it stays the task's own words.
    return data.model_copy(update={"conversation_history": history})


def finish_subagent(motet: Any, result: Dict[str, Any], *, told_before: Sequence[str] = ()) -> Dict[str, Any]:
    """Store what the sub-agent's loop came to, free its conversation, and return the result its parent reads.

    ``told_before`` is what the person told the sub-agent before it waited for an approval.
    """
    from motet.core.conversations.children import store_child_reply
    from motet.core.orchestration.turn.turn_inbox import hold_reason, turn_inbox
    from motet.core.tools.builtin.spawn_agents import child_answer

    inbox = turn_inbox(motet)
    waits = bool(result.get("suspended"))
    answer = {} if waits else child_answer(result)
    joined = [m for m in inbox.with_taken([]) if is_inbox_message(m)]
    stored = False
    if answer or joined:
        stored = store_child_reply(motet, child_cid=str(getattr(motet, "conversation_id", None) or ""), answer=answer,
                                   joined=joined)
    if waits:
        inbox.settle(suspension_id=str(result.get("checkpoint_id") or ""))
    else:
        inbox.settle(held=hold_reason(result.get("stop_reason")))
    finished = {**result, "reply_stored": stored and bool(answer)}
    told = [*told_before, *told_by_person(inbox.taken)]
    if told:
        finished["person_messages"] = told
    return finished


def free_lost_subagent(motet: Any, child_cid: str) -> None:
    """Free the conversation of a sub-agent that failed without doing it (its worker was lost).

    Its task is the parent's, which still runs, so nothing else shows that the sub-agent is gone. Messages it never
    answered are kept for the conversation's next turn, marked so.
    """
    from motet.core.conversations.inbox import ConversationInbox

    tenant_id = str(getattr(motet, "tenant_id", None) or "")
    if not tenant_id or not child_cid:
        return
    try:
        box = ConversationInbox(tenant_id, child_cid)
        marker = box.marker()
        if marker is not None and marker.task_id == str(getattr(motet, "task_id", None) or ""):
            box.takeover(marker.loop_id)
    except Exception as exc:
        # The parent's task ends soon, and the next message to the conversation then frees it.
        logger.warning("lost_subagent_not_freed", conversation_id=child_cid, error=str(exc),
                       error_type=type(exc).__name__, exc_info=True)


__all__ = ["finish_subagent", "free_lost_subagent", "run_subagent", "told_by_person"]
