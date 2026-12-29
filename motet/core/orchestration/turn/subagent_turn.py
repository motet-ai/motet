"""
Motet - Sub-agent Turn

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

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

    The reply's row holds the run's own messages: each reply that called tools
    and each result as the model read it (thinking left out; the output of a
    tool that may not be stored cut to a preview), with a reply the loop
    went on after in its place. A later turn of the child
    reads them whole, held to the history size of the run's model, and a
    result that no longer fits is replaced by a note that names its saved
    copy.

Dependencies:
    - .turn_inbox: the conversation's marker and inbox, as the loop holds them
    - motet.core.conversations.children: the child conversation's rows
    - motet.core.tools.builtin.spawn_agents: what counts as a child's answer
    - .background_subagents: reporting to a parent that does not wait
    - .agent_turn: the history size of a child that is asked again
    - motet.core.reasoning.react.loop_prompt_fit: saving copies of large results

Usage:
    result = run_subagent(motet, data)          # in core.agent_loop
    result = finish_subagent(motet, result)     # after an approval resumed the child
    free_lost_subagent(motet, child_cid)        # the fan-in, for a child that failed

Notes:
    - A child runs under its parent's task: the marker names that task, so
      Stop on the parent stops the child and frees its conversation
    - A child that waits for an approval frees its conversation and claims it
      again to go on
    - A large result with no saved copy is saved when the reply is stored, so
      nothing rewrites a stored turn later
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Sequence

import structlog

from motet.core.types import (
    INBOX_METADATA_KEY, RUN_STEP_KEY, TOOL_ARTIFACT_KEY, Message, inbox_key, is_inbox_message,
)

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
    from motet.core.orchestration.turn.agent_turn import history_tokens_for_run
    from motet.core.orchestration.turn.phases import prepare_context
    from motet.core.orchestration.turn.prepare import to_turn_messages
    from motet.core.orchestration.turn.turn_inbox import inbox_message

    request = inbox_message({"sender": SENDER_PARENT, "message_id": str(motet.command_id), "text": data.input},
                            at=time.time())
    system = list(data.conversation_history or [])
    prepared = motet.do(prepare_context, data=PrepareContextData(
        messages=[*system, request], include_memory_recall=False,
        # The stored turns hold tool results in full, so they are held to what this run's model takes.
        max_context_tokens=history_tokens_for_run(motet, data),
    ))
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
    from motet.core.conversations.transcript_storage import not_stored_yet
    from motet.core.orchestration.turn.turn_inbox import hold_reason, turn_inbox
    from motet.core.tools.builtin.spawn_agents import child_answer

    inbox = turn_inbox(motet)
    waits = bool(result.get("suspended"))
    answer = {} if waits else child_answer(result)
    joined = [m for m in inbox.with_taken([]) if is_inbox_message(m)]
    stored = False
    child_cid = str(getattr(motet, "conversation_id", None) or "")
    # A run that stopped without an answer (out of steps or budget) still leaves what it read.
    ran = None if waits else _ran(inbox.history, joined) or None
    if ran:
        ran = not_stored_yet(motet, child_cid, ran)
        _save_large(motet, ran)
    if answer or joined or ran:
        stored = store_child_reply(motet, child_cid=child_cid, answer=answer, joined=joined, ran=ran)
    if waits:
        inbox.settle(suspension_id=str(result.get("checkpoint_id") or ""))
    else:
        inbox.settle(held=hold_reason(result.get("stop_reason")))
    finished = {**result, "reply_stored": stored and bool(answer)}
    told = [*told_before, *told_by_person(inbox.taken)]
    if told:
        finished["person_messages"] = told
    return finished


def _ran(history: Sequence[Message], joined: Sequence[Message]) -> List[Message]:
    """What this run added to ``history``, as its model read it: each reply that called tools, their results, and
    what joined it (the messages people sent, and a reply the loop went on after), each in its place.

    A later turn of the sub-agent reads these as they are. Thinking is left out, as from any conversation's
    history, and the output of a tool that may not be stored is cut to the preview a tool record keeps.
    """
    from motet.core.conversations.transcript_replay import TURN_SEQUENCE_KEY

    start = max((i for i, m in enumerate(history) if TURN_SEQUENCE_KEY in (m.metadata or {})), default=-1) + 1
    own = history[start:]
    joined_keys = {inbox_key(m) for m in joined}
    ran: List[Message] = []
    for index, message in enumerate(own):
        if is_inbox_message(message):
            if inbox_key(message) in joined_keys:
                ran.append(message.model_copy(update={
                    "content_parts": None, "reasoning_content": None, "reasoning_blocks": None}))
            continue
        if message.role != "assistant":
            continue
        results = _results_of_step(own, index)
        # A provider's own tool calls go with its blocks, which are not kept; a call with no result would be refused.
        # The arguments are stored once, as the JSON a provider is sent.
        calls = [c.model_copy(update={"arguments": None}) for c in message.tool_calls_canonical or []
                 if c.kind != "provider" and c.call_id in results]
        if not calls:
            continue  # the reply, which the row stores with its figures, or a provider's step
        ran.append(message.model_copy(update={
            "tool_calls_canonical": calls, "reasoning_content": None, "reasoning_blocks": None, "content_parts": None,
            "metadata": {**(message.metadata or {}), RUN_STEP_KEY: True},
        }))
        ran.extend(_kept_result(results[call.call_id], call) for call in calls)
    return ran


def _results_of_step(messages: Sequence[Message], index: int) -> Dict[Optional[str], Message]:
    """The tool results of the reply at ``index`` by call id: those before the next reply that called tools.

    Not looked up over the whole run, because a provider may use a call id again in a later reply.
    """
    found: Dict[Optional[str], Message] = {}
    for message in messages[index + 1:]:
        if message.role == "assistant" and message.tool_calls_canonical:
            break
        if message.role == "tool":
            found[message.tool_call_id] = message
    return found


def _kept_result(result: Message, call: Any) -> Message:
    """One tool result as the turn stores it: whole, or a preview when its tool's output may not be stored."""
    from motet.core.commands.builtin.tool import tool_output_may_be_stored
    from motet.core.orchestration.context.prompt_fit import CLEARED_KEY, NO_STORE_KEY
    from motet.core.reasoning.react.loop_observations import dispatched_tool_name
    from motet.core.tools.result_formatting import HISTORY_RESULT_CHARS, cut_result_note

    metadata = {**(result.metadata or {}), RUN_STEP_KEY: True}
    update: Dict[str, Any] = {"content_parts": None, "metadata": metadata}
    content = result.content or ""
    if len(content) > HISTORY_RESULT_CHARS and not metadata.get(TOOL_ARTIFACT_KEY) and not metadata.get(CLEARED_KEY):
        try:
            arguments = json.loads(call.arguments_json or "{}")
        except ValueError:
            arguments = {}
        target = dispatched_tool_name(call.tool_name, tool_call={"arguments": arguments})
        if metadata.get(NO_STORE_KEY) or not tool_output_may_be_stored(target):
            update["content"] = f"{content[:HISTORY_RESULT_CHARS]}...\n[{cut_result_note(None)}]"
            metadata[CLEARED_KEY] = True
    return result.model_copy(update=update)


def _save_large(motet: Any, ran: List[Message]) -> None:
    """Save a copy of each large result that has none, so a later turn that shortens it can name the copy.

    Every result here may be stored: the others are cut already. ``ran`` is changed in place.
    """
    from motet.core.orchestration.context.prompt_fit import is_large_output, save_copies
    from motet.core.reasoning.react.loop_prompt_fit import output_saver

    save_copies([m for m in ran if is_large_output(m)], output_saver(motet, saved_when="turn_end"))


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
