"""
Motet - Asking another agent

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    ``core.ask_agent``: an agent gives a finished sub-agent of its
    conversation more work, or asks the agent of another of the person's
    conversations. Either keeps its conversation, so it has what was done and
    said there, and its reply is the answer. The call waits for it, or with
    ``wait: false`` the answer arrives in the calling loop's inbox. An ask of
    another conversation is a turn of its own there.

Dependencies:
    - .spawn_agents: a sub-agent's command, its waiting and its fan-in
    - motet.core.orchestration.turn.asks: the asked turn of another
      conversation, its answer and which asks the person confirms
    - motet.core.conversations.registry: the conversation's record

Usage:
    motet.tools.execute("core.ask_agent", conversation_id="iso-7f3a", message="Now check 2025.")

Notes:
    - A sub-agent is asked from the conversation that started it with no
      confirmation; its tools are the ones its spawn gave it, less any the
      asking turn may not hand on now.
    - Another conversation is asked at once when the person mentioned it in
      this turn, and otherwise once they confirm the call. It answers under
      its own agent, tools and approvals.
    - A running sub-agent is told things with ``core.message_agent``.
    - A turn makes at most ``MAX_ASKS_PER_TURN`` asks.
    - The request is stored in the asked conversation as another agent's
      message, never as the person's words.
"""

from __future__ import annotations

from typing import Any, Dict, Tuple

import structlog
from pydantic import BaseModel, ConfigDict, Field

from motet.core.commands.context import get_motet_context_optional
from motet.core.tools.protocol import err, ok
from motet.core.tools.registry import ToolRegistry

from .spawn_agents import SpawnTask, _format_observation, child_call, child_catalog, run_children

logger = structlog.get_logger(__name__)

TOOL_NAME = "core.ask_agent"
MAX_MESSAGE_CHARS = 20_000
MAX_ASKS_PER_TURN = 8

NOT_FOUND = ("No conversation of the person's in this project has that id: give a sub-agent's conversation_id, a "
             "mentioned one, or one core.conversation_search found.")
CONFIRM = ("The person has not confirmed this ask, so nothing was sent. An ask of a conversation they did not "
           "mention needs their confirmation.")
NOBODY = "Nobody can be asked to confirm here, so only a conversation the person mentions can be asked."
FORGOTTEN = "That conversation is set not to be remembered, so it cannot be asked."
TOO_MANY_ASKS = f"A turn asks at most {MAX_ASKS_PER_TURN} times."


class Params(BaseModel):
    """What to ask which conversation."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(
        ...,
        description=("A sub-agent's conversation id, as core.spawn_agents returned it, or the id of another of the "
                     "person's conversations: one they mentioned, or one core.conversation_search found."),
    )
    message: str = Field(
        ..., min_length=1, max_length=MAX_MESSAGE_CHARS,
        description=("The question or further work. The agent asked remembers its own conversation and sees nothing "
                     "of this one beyond what you write."),
    )
    wait: bool = Field(
        default=True,
        description=("True (the default) returns its answer. False returns at once and the answer comes to you by "
                     "itself in a later message: use it only when you have other work to do meanwhile."),
    )


def _remembered(motet: Any, conversation_id: str) -> bool:
    from motet.core.conversations.registry import memory_extraction_enabled_sync

    return memory_extraction_enabled_sync(str(motet.project_id or ""), str(motet.tenant_id or ""),
                                          str(motet.principal_id or ""), conversation_id)


def _checked(motet: Any, params: Params, *, noun: str) -> Tuple[Any, str]:
    """The loop the answer goes to (None to wait for it), or why the conversation cannot be asked now."""
    from motet.core.conversations.inbox import WORK_RUNNING, WORK_WAITING
    from motet.core.orchestration.turn.background_work import count_for_turn, needs_a_loop, running_loop

    loop = running_loop(motet)
    if not params.wait and loop is None:
        return None, needs_a_loop("Sub-agents can work")
    item = loop.box.work(loop.work_id).get(params.conversation_id) if loop is not None else None
    if item is not None and item.state == WORK_RUNNING:
        return None, f"{noun} is still working" + (
            ": tell it things with core.message_agent." if noun == "That sub-agent" else " on your last ask.")
    if item is not None and item.state == WORK_WAITING:
        return None, f"{noun} waits for an approval: ask it once that is decided."
    if not _remembered(motet, params.conversation_id):
        return None, FORGOTTEN
    if not count_for_turn(motet, loop, "asks", MAX_ASKS_PER_TURN):
        return None, TOO_MANY_ASKS
    return (None if params.wait else loop), ""


def _ask_sub_agent(motet: Any, params: Params, row: Dict[str, Any]) -> Dict[str, Any]:
    """Run the request as the next turn of a sub-agent this conversation started."""
    from motet.core.orchestration.turn.background_work import LOOP_METADATA_KEY

    metadata = dict(motet.metadata or {})
    parent_filter_metadata = metadata.get("tool_filter_metadata")
    if not isinstance(parent_filter_metadata, dict):
        return err("A sub-agent can only be asked by a discovery-mode agent, because its tools are limited by the "
                   "asking turn's tool filter.")
    loop, refusal = _checked(motet, params, noun="That sub-agent")
    if refusal:
        return err(refusal)

    # The tools its spawn gave it, limited again by what this turn may hand on: never more than a new one gets.
    contract = row["spawn_contract"]
    given = [str(name) for name in contract.get("tools") or []]
    catalog = child_catalog(motet, parent_filter_metadata, given, discover=bool(contract.get("discover")))
    if given and not contract.get("discover") and not catalog.allowed:
        return err("None of the tools that sub-agent was given may be used now: start a new one with "
                   "core.spawn_agents.")

    parent_agent_id = str(metadata.get("agent_id") or "agent")
    child_id = str(contract["agent_id"])
    call = child_call(
        motet,
        metadata={key: value for key, value in metadata.items() if key != LOOP_METADATA_KEY},
        parent_agent_id=parent_agent_id,
        child_id=child_id,
        child_cid=params.conversation_id,
        lineage=(row.get("parent_conversation_id"), row.get("root_conversation_id")),
        instruction=params.message,
        discover=catalog.discover,
        tool_filter_metadata=catalog.filter_metadata,
        tool_schemas=catalog.schemas,
        holds_conversation=True,
        loop=loop,
        asked=True,
    )
    logger.info("subagent_asked", conversation_id=motet.conversation_id,
                child_conversation_id=params.conversation_id, waits=loop is None)
    return run_children(
        motet, loop=loop, tasks=[SpawnTask(instruction=params.message, tools=catalog.allowed)], calls=[call],
        child_cids=[params.conversation_id], child_ids=[child_id], brief_written={params.conversation_id},
        pointers=[], parent_agent_id=parent_agent_id, undeclared=0,
    )


def _confirmed(motet: Any, params: Params) -> str:
    """Why an ask may not be sent yet; '' when it may.

    The loop holds the call before it runs (``asks.CALL_POLICY``); this is
    the same rule where it runs, so a call by another road is refused.
    """
    from motet.core.orchestration.turn import asks
    from motet.core.audit.events import note_approval
    from motet.core.distributed.task_control import fire_of
    from motet.core.oversight.approvals import approval_for_task
    from motet.core.oversight.call_gate import CallContext
    from motet.core.oversight.oversight_agent import oversight_agent_id
    from motet.core.oversight.tool_policy import tenant_rules

    ctx = CallContext(tenant_id=motet.tenant_id, principal_id=motet.principal_id,
                      conversation_id=motet.conversation_id, project_id=motet.project_id,
                      agent_id=oversight_agent_id(motet), mentioned=tuple(asks.mentions_of(motet)))
    arguments = params.model_dump()
    hold = asks.CALL_POLICY.hold(arguments, ctx, tenant_rules(motet.tenant_id))
    if not (hold.person or hold.approvers):
        return ""
    if hold.person and (fire_of(motet) or (motet.metadata or {}).get("approvals_unavailable")):
        return NOBODY
    approval_id = approval_for_task(motet.tenant_id, motet.task_id, TOOL_NAME, arguments)
    if approval_id is None:
        return CONFIRM
    note_approval(approval_id)
    return ""


def _ask_conversation(motet: Any, params: Params, row: Dict[str, Any]) -> Dict[str, Any]:
    """Run the request as a turn of another of the person's conversations, under its agent."""
    from motet.core.orchestration.turn import asks
    refusal = asks.path_refusal(motet, params.conversation_id)
    if refusal:
        return err(refusal)
    loop, refusal = _checked(motet, params, noun="That conversation")
    if refusal:
        return err(refusal)
    # One id per call, the same when a suspended call is run again.
    ask_id = f"ask-{motet.command_id}"
    title = str(row.get("title") or "")
    logger.info("conversation_asked", conversation_id=motet.conversation_id,
                target_conversation_id=params.conversation_id, ask_id=ask_id, waits=loop is None)
    if loop is not None:
        return _ask_in_background(motet, params, row, loop, ask_id, title)
    return _ask_and_wait(motet, params, row, ask_id, title)


def _ask_in_background(motet: Any, params: Params, row: Dict[str, Any], loop: Any, ask_id: str,
                       title: str) -> Dict[str, Any]:
    from motet.core.orchestration.turn import asks
    from motet.core.orchestration.turn.background_subagents import MAX_AT_ONCE, RUN_SECONDS, TOO_MANY
    from motet.core.orchestration.turn.background_work import (KIND_ASK, TURN_IS_ENDING, owner_of,
                                                               post_result, start_work)

    target = params.conversation_id
    command = asks.ask_command(motet, row=row, ask_id=ask_id, message=params.message,
                               reports_to={"conversation_id": loop.box.conversation_id, "work_id": loop.work_id})

    def failed(item: str, why: str) -> None:
        post_result(loop.box, loop.work_id, item, owner_of(motet), kind=KIND_ASK, status="error",
                    text=asks.answer_notice(title, item, asks.Answer("error", f"The ask did not finish: {why}.")))

    outcome, _ = start_work(motet, loop, {target: command}, {target: {"agent_id": asks.asked_agent_id(row)}},
                            kind=KIND_ASK, limit=MAX_AT_ONCE, seconds=RUN_SECONDS, failed=failed)
    if outcome != "ok":
        return err({"full": TOO_MANY, "unread": "That conversation's last answer has not reached you yet. Read it "
                    "before asking again."}.get(outcome, TURN_IS_ENDING))
    envelope = ok({"asked": {"conversation_id": target, "title": title}})
    envelope["text"] = ("Asked. Its answer comes to you by itself when it is ready: do not wait, poll or ask again. "
                        "Go on with something else, or, if there is nothing to do, say so in a sentence and end your "
                        "turn: you continue when the answer arrives.")
    return envelope


def _ask_and_wait(motet: Any, params: Params, row: Dict[str, Any], ask_id: str, title: str) -> Dict[str, Any]:
    from motet.core.orchestration.turn import asks
    from motet.core.commands.response_models import GatherExecutionError
    from motet.core.commands.suspend_policy import suspend_turn_waits

    target = params.conversation_id
    command = asks.ask_command(motet, row=row, ask_id=ask_id, message=params.message)
    try:
        results = motet.join([command], fail_fast=False, suspend=suspend_turn_waits(motet),
                             task_id=command.distributed_context.task_id)
    except GatherExecutionError as exc:
        logger.warning("conversation_ask_failed", target_conversation_id=target, ask_id=ask_id, error=exc.message)
        results = list(exc.partial_results)
    answer = asks.answer_of(results[0] if results else {"_error": True, "message": "The turn there did not finish."})
    if answer.status == "waiting":
        return _wait_for_their_approval(motet, target, ask_id, title, answer)
    data = {"conversation_id": target, "title": title, "answer": answer.text}
    envelope = ok(data) if answer.status == "success" else err(answer.text, meta={"conversation_id": target})
    envelope["text"] = asks.answer_notice(title, target, answer)
    return envelope


def _wait_for_their_approval(motet: Any, target: str, ask_id: str, title: str, answer: Any) -> Dict[str, Any]:
    """The asked turn waits for a decision: make the asking turn wait with it, or say so when it cannot."""
    from motet.core.distributed.task_control import fire_of
    from motet.core.orchestration.turn.background_work import KIND_ASK
    from motet.core.orchestration.turn.subagent_wait import store_wait

    if fire_of(motet) or (motet.metadata or {}).get("approvals_unavailable"):
        return err(f"That conversation's agent is waiting for the person's approval in '{title}'.")
    approval = answer.approval or {}
    waiting = [{"kind": KIND_ASK, "child_conversation_id": ask_id, "conversation_id": target,
                "approval_id": str(approval.get("approval_id") or ""),
                "tool_names": list(approval.get("tool_names") or []), "you_decide": bool(approval.get("you_decide"))}]
    wait_id = store_wait(motet, state={
        "ask": {"ask_id": ask_id, "conversation_id": target, "title": title,
                "counted_usd": float(answer.cost_usd or 0.0)},
        "waiting": waiting,
    })
    envelope = ok({"spawn_waiting": {"wait_id": wait_id, "waiting": waiting}})
    envelope["text"] = f"The agent asked in '{title}' is waiting for approval before it can answer."
    return envelope


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Ask the sub-agent or the conversation, or say why it cannot be."""
    from motet.core.orchestration.turn import asks
    try:
        parsed = Params(**{**(params or {}), "message": str((params or {}).get("message") or "").strip(),
                           "conversation_id": str((params or {}).get("conversation_id") or "").strip()})
    except ValueError as exc:
        return err(f"validation error: {exc}")
    motet = get_motet_context_optional()
    if motet is None or not motet.conversation_id:
        return err("core.ask_agent needs a conversation.")
    row = asks.conversation_row(motet, parsed.conversation_id)
    if row is None:
        return err(NOT_FOUND)
    refusal = _confirmed(motet, parsed)
    if refusal:
        return err(refusal)
    if asks.is_own_sub_agent(row, motet.conversation_id):
        return _ask_sub_agent(motet, parsed, row)
    return _ask_conversation(motet, parsed, row)


def register(registry: ToolRegistry) -> None:
    """Register the tool that asks another agent."""
    registry.register(
        name=TOOL_NAME,
        func=run,
        description=(
            "Ask another agent: a finished sub-agent that core.spawn_agents started in this conversation, to give it "
            "more work or a follow-up question, or the agent of another of the person's conversations, to ask it a "
            "question or to do something there. It keeps its own conversation and tools. Returns its reply, or with "
            "wait false returns at once and the reply comes later. Use it when the other agent has to work something "
            "out or act. To read what a past conversation said, use core.conversation_search instead: it is cheaper "
            "and asks nobody. For a conversation the person did not mention in this turn, Motet shows them "
            "what you wrote and waits for their yes before anything is sent: call the tool, and do not ask "
            "them yourself first. Do not use it for a sub-agent that is still working "
            "(core.message_agent)."
        ),
        tool_schema=Params,
        observation_formatter=_format_observation,
        category="orchestration",
        priority=3,
        data_types=["message"],
        keywords=["ask sub-agent", "ask conversation", "ask agent", "follow up", "more work", "sub-agent",
                  "another chat"],
        presentation={"activity": "Asking another agent"},
    )


__all__ = ["MAX_ASKS_PER_TURN", "MAX_MESSAGE_CHARS", "TOOL_NAME", "Params", "register", "run"]
