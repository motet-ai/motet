"""
Motet - Sub-agents that work in the background

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    ``core.spawn_agents`` with ``wait: false`` starts its sub-agents and
    returns at once. Each is an item of the loop's work record
    (``.background_work``), named by its conversation.

    The model reads a result as a notice that says it is data and not the
    person's words, with the same text a waiting spawn's observation has.
    The loop takes in the rest of it: the sub-agent's card, the pages it
    fetched, and what it cost.

    A sub-agent that waits for an approval says so in the record. It
    reports when the decision has resumed it and it is done
    (``report_resumed``).

Dependencies:
    - .background_work: the loop, its work record and how a result reaches it
    - .subagent_wait: whether a sub-agent's result is a wait for an approval
    - motet.core.tools.builtin.spawn_agents: a sub-agent's row and its observation

Usage:
    loop = running_loop(motet)                               # in a tool: the loop that called it
    refusal = start_in_background(motet, loop, commands)     # core.spawn_agents
    report(motet, data.reports_to, task=data.input, raw=result)   # in core.agent_loop

Notes:
    - A loop may have ``MAX_AT_ONCE`` sub-agents at work
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Tuple

import structlog

from motet.core.conversations.inbox import WORK_RUNNING, WORK_WAITING, ConversationInbox, Owner
from motet.core.orchestration.turn.background_work import (
    KIND_SUBAGENT, TURN_IS_ENDING, Loop, notice, owner_in, owner_of, post_result, start_work, waits_for_approval,
    works_again,
)

logger = structlog.get_logger(__name__)

#: How many sub-agents of one loop may work in the background at once.
MAX_AT_ONCE = 8
#: How long a sub-agent's command may run without a wait.
RUN_SECONDS = 300

TOO_MANY = (f"At most {MAX_AT_ONCE} sub-agents may work in the background at once. Wait for some to finish: their "
            "results come to you by themselves.")


def started_so_far(loop: Loop) -> Tuple[int, int]:
    """How many sub-agents the loop has started in the background, and how many of them have not finished."""
    items = [item for item in loop.box.work(loop.work_id).values() if item.about.get("kind") == KIND_SUBAGENT]
    return len(items), sum(1 for item in items if item.state in (WORK_RUNNING, WORK_WAITING))


def reports_to(loop: Loop, agent_id: str) -> Dict[str, str]:
    """What a sub-agent is given to report with (``AgentData.reports_to``)."""
    return {"conversation_id": loop.box.conversation_id, "work_id": loop.work_id, "agent_id": agent_id}


def start_in_background(motet: Any, loop: Loop, commands: Mapping[str, Any]) -> str:
    """Record and start sub-agents (their commands by conversation id); why not, or '' when they were started."""
    about = {cid: {"agent_id": str(command.data.agent_id)} for cid, command in commands.items()}
    outcome, _ = start_work(
        motet, loop, commands, about, kind=KIND_SUBAGENT, limit=MAX_AT_ONCE, seconds=RUN_SECONDS,
        failed=lambda cid, why: _post_failure(loop.box, loop.work_id, cid, owner_of(motet), why))
    if outcome == "full":
        return TOO_MANY
    if outcome == "unread":
        return "That sub-agent's last result has not reached you yet. Read it before asking again."
    return "" if outcome == "ok" else TURN_IS_ENDING


# -- the sub-agent's side --------------------------------------------------------------------------------------------


def report(motet: Any, to: Mapping[str, str], *, task: str, raw: Any) -> None:
    """What a sub-agent's run came to, for the loop that started it: its result, or that it waits for an approval."""
    from motet.core.orchestration.turn.subagent_wait import waiting_child

    box = ConversationInbox(str(getattr(motet, "tenant_id", None) or ""), to["conversation_id"])
    child_cid = str(getattr(motet, "conversation_id", None) or "")
    owner, agent_id = owner_of(motet), str(to.get("agent_id") or "")
    approval = waiting_child(raw)
    if approval is not None:
        waits_for_approval(motet, to, child_cid, waits_on=child_cid, approval=approval)
        return
    post_result(box, to["work_id"], child_cid, owner, kind=KIND_SUBAGENT, **_result(motet, child_cid, agent_id, task, raw))


def report_failure(motet: Any, to: Mapping[str, str], *, task: str, error: BaseException) -> None:
    """A sub-agent's run raised: the loop that started it reads that it failed."""
    logger.warning("background_subagent_failed", conversation_id=getattr(motet, "conversation_id", None),
                   error=str(error), error_type=type(error).__name__)
    report(motet, to, task=task, raw={"_error": True, "message": str(error) or type(error).__name__})


def report_resumed(motet: Any, to: Mapping[str, str]) -> bool:
    """An approver's decision has resumed a sub-agent: it works again, as this command.

    False when the turn that started it has ended (it was stopped): nothing reads the result, so it does not go on.
    """
    from motet.core.orchestration.turn.turn_inbox import RESUME_WAIT_SECONDS

    # It may first wait for a newer turn in its conversation, which can take as long as an approval.
    return works_again(motet, to, str(motet.conversation_id), seconds=int(RESUME_WAIT_SECONDS))


def _chat_title(motet: Any, child_cid: str) -> str:
    """What the sub-agent's chat is called in the person's list, or "" when it cannot be read."""
    from motet.core.conversations.registry import get_conversation_sync

    row = get_conversation_sync(str(motet.project_id or ""), str(motet.tenant_id or ""),
                                str(motet.principal_id or ""), child_cid)
    return str((row or {}).get("title") or "")


def _result(motet: Any, child_cid: str, agent_id: str, task: str, raw: Any) -> Dict[str, Any]:
    """A sub-agent's result as its entry's content: the notice the model reads, and what the loop takes in."""
    from motet.core.conversations.children import child_pointer
    from motet.core.reasoning.react.loop_observations import clip_observation
    from motet.core.tools.builtin.spawn_agents import (
        collect_snapshot_state, fan_in_row, format_observation, store_full_fan_in,
    )

    row = fan_in_row(task, raw, child_cid)
    text = format_observation([row])
    if len(clip_observation(text)) < len(text):
        text = clip_observation(text, artifact_id=store_full_fan_in(motet, [row]))
    cache, signatures = collect_snapshot_state([raw])
    meta: Dict[str, Any] = {"snapshot_cache": cache, "snapshot_signatures": signatures}
    if row["status"] == "success":
        meta["spawn_children"] = [child_pointer(
            child_cid=child_cid, agent_id=agent_id, title=_chat_title(motet, child_cid) or task,
            preview=str(row.get("response") or ""),
            cost_usd=row.get("cost_usd"), thinking_text=str(row.get("thinking_text") or "") or None,
            thinking_ms=row.get("thinking_ms"), model_calls=row.get("model_calls"),
            tool_summaries=row.get("tool_summaries") or None)]
    cost = raw.get("cost_usd") if isinstance(raw, dict) else None
    return {"text": _notice(child_cid, str(row["status"]), text), "meta": meta, "status": row["status"],
            "cost_usd": row.get("cost_usd") if row.get("cost_usd") is not None else cost}


def _notice(child_cid: str, status: str, text: str) -> str:
    return notice("a sub-agent you started has ended. What it reports", "subagent_result",
                  f'conversation_id="{child_cid}"', status, text)


# -- the loop's side -------------------------------------------------------------------------------------------------


def _post_failure(box: ConversationInbox, work_id: str, child_cid: str, owner: Owner, why: str) -> bool:
    return post_result(box, work_id, child_cid, owner, kind=KIND_SUBAGENT, status="error",
                       text=_notice(child_cid, "error", f"The sub-agent failed: {why}."))


def fail(box: ConversationInbox, work_id: str, child_cid: str, about: Mapping[str, Any], why: str) -> bool:
    """Fail a sub-agent whose worker was lost, and free its conversation; False when it has a result."""
    child = ConversationInbox(box.tenant_id, child_cid)
    marker = child.marker()
    if not _post_failure(box, work_id, child_cid, owner_in(box.tenant_id, about), why):
        return False
    if marker is not None and marker.loop_id == str(about.get("command_id") or ""):
        child.takeover(marker.loop_id)
    return True


def take_in(motet: Any, data: Any, results: List[Dict[str, Any]]) -> None:
    """What the loop keeps of the results it read: the sub-agents' cards and the pages they fetched."""
    from motet.core.reasoning.react.loop_execution import inherit_spawn_meta
    from motet.core.reasoning.reasoning_events import emit_reasoning_event

    for result in results:
        inherit_spawn_meta(data, {"meta": result["meta"]})
    answered = sum(1 for result in results if result["status"] == "success")
    cards = [card for result in results for card in result["meta"].get("spawn_children") or []]
    emit_reasoning_event(
        motet, strategy="agentic_loop", step=data.current_iteration, thought="Sub-agents finished",
        action="spawn_agents_complete", observation=f"{answered}/{len(results)} answered", stream_key=data.stream_key,
        spawn_children=cards or None,
    )


__all__ = [
    "MAX_AT_ONCE", "TOO_MANY", "fail", "report", "report_failure", "report_resumed", "reports_to",
    "start_in_background", "started_so_far", "take_in",
]
