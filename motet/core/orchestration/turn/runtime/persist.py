"""
Motet - Turn Runtime Persist

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Checkpoint-write half of Turn Runtime. The agentic loop returns
    intents; this module writes TurnCheckpoint Redis records, owns the loop-head
    cancel check, and resolves facade resume handles without exposing checkpoint
    models to openai_compat. Hosted_tools mixed-turn handbacks go through
    ``materialize_intent`` like agent mode.

Dependencies:
    - motet.core.checkpoints: TurnCheckpoint store and ownership classifier
    - loop_results.build_loop_result: terminal loop dict shape
    - LoopStateSnapshot: codec between AgenticLoopData and checkpoint fields
    - task_control.is_cancelled: loop-head cancel

Usage:
    from motet.core.orchestration.turn.runtime import (
        materialize_intent, resolve_resume, raise_if_turn_cancelled,
    )
    from motet.core.reasoning.react.loop_intents import is_turn_intent

    if is_turn_intent(result):
        result = materialize_intent(motet, loop_data, result)

Notes:
    - store_turn_checkpoint may only be called from this module (allowlist test).
    - Import via the runtime package, not this file.
    - Nested sub-agents (``AgenticLoopData.parent_agent_id`` set) skip the
      budget Continue checkpoint. They are not user turns, and writing one
      blocked the child command after the loop had already stopped.
    - A rail-stop finalize write-up is carried as ``finalized`` on the
      budget-stop intent so spawn_agents can treat findings as an answer
      while ``stop_reason`` stays the rail (parent Continue still applies).
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Sequence
from uuid import uuid4

import structlog

from motet.core.orchestration.turn.runtime.result import ResumeHandle
from motet.core.oversight.oversight_agent import oversight_agent_id
from motet.core.orchestration.turn.asks import asked_by
from motet.core.orchestration.turn.turn_inbox import turn_inbox
from motet.core.skills.turn_skills import skill_checkpoint_fields
from motet.core.reasoning.react.loop_intents import (
    INTENT_APPROVAL,
    INTENT_BACKGROUND_WAIT,
    INTENT_SPAWN_WAIT,
    INTENT_BUDGET_STOP,
    INTENT_HANDBACK,
    INTENT_NESTED_WORKFLOW,
    TURN_INTENT_KEY,
)

logger = structlog.get_logger(__name__)


def _as_scope_id(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _cancel_scopes_for_turn(motet: Any) -> list:
    raw = getattr(motet, "cancel_scopes", None)
    scopes: Optional[Sequence[str]]
    if isinstance(raw, (list, tuple)):
        scopes = raw
    else:
        scopes = None
    from motet.core.distributed.task_control import append_cancel_scope

    return append_cancel_scope(scopes, _as_scope_id(getattr(motet, "task_id", None)))


def _command_type(motet: Any) -> str:
    explicit = _as_scope_id(getattr(motet, "command_type", None))
    if explicit:
        return explicit
    cmd = getattr(motet, "_command", None)
    getter = getattr(cmd, "get_command_type", None) if cmd is not None else None
    if callable(getter):
        ct = getter()
        if isinstance(ct, str) and ct.strip():
            return ct.strip()
    return "core.agent_loop"


def raise_if_turn_cancelled(motet: Any) -> None:
    """Stop before the next iteration if any inherited cancel scope is sticky."""
    from motet.core.commands.response_models import CommandExecutionError
    from motet.core.distributed.task_control import TASK_CANCELLED_CODE, is_cancelled

    scopes = _cancel_scopes_for_turn(motet)
    if not scopes or not is_cancelled(scopes, tenant_id=getattr(motet, "tenant_id", None)):
        return

    task_id = _as_scope_id(getattr(motet, "task_id", None))
    command_type = _command_type(motet)
    command_id = _as_scope_id(getattr(motet, "command_id", None))
    logger.info(
        "agentic_loop_cancelled_before_iteration",
        task_id=task_id or None,
        command_id=command_id or None,
    )
    raise CommandExecutionError(
        error_type="TaskCancelled",
        message="Task cancelled",
        details={"code": TASK_CANCELLED_CODE, "task_id": task_id},
        recoverable=False,
        command_type=command_type,
        command_id=command_id,
    )


def _metadata_agent_id(motet: Any) -> Optional[str]:
    command = getattr(motet, "_command", None)
    metadata = getattr(getattr(command, "distributed_context", None), "metadata", None) or {}
    agent_id = metadata.get("agent_id") if isinstance(metadata, dict) else None
    return str(agent_id) if agent_id else None


def _owning_agent_id(motet: Any, data: Any) -> Optional[str]:
    if not bool(getattr(data, "inject_meta_tools", True)):
        return None
    carried = (getattr(data, "agent_id", None) or "").strip() or None
    return carried or _metadata_agent_id(motet)


def _root_conversation_id(motet: Any) -> str:
    """The conversation a sub-agent's work belongs to (its lineage's root); its own when it has none."""
    from motet.core.conversations.lineage import root_conversation_id_of

    own = str(getattr(motet, "conversation_id", "") or "")
    try:
        return root_conversation_id_of(own, tenant_id=getattr(motet, "tenant_id", None)) or own
    except Exception as exc:
        logger.warning("approval_root_conversation_unreadable", conversation_id=own, error=str(exc),
                       error_type=type(exc).__name__)
        return own


def _is_nested_subagent(data: Any) -> bool:
    """True when this loop was started by another agent (``parent_agent_id``).

    Nested runs are not user turns. A Continue checkpoint on the parent's
    conversation would steal the conversation-kind index, and the Redis
    write sat on the child command after the loop had already stopped —
    join then waited on a result that never arrived.
    """
    parent = getattr(data, "parent_agent_id", None)
    return bool(str(parent).strip()) if parent is not None else False


def _handback_tool_names(data: Any) -> set:
    from motet.core.types import tool_schema_name

    names = set(getattr(data, "handback_tool_names", None) or [])
    for schema in getattr(data, "handback_tools", None) or []:
        name = tool_schema_name(schema)
        if name:
            names.add(name)
    return names


def materialize_intent(motet: Any, data: Any, intent: Dict[str, Any]) -> Dict[str, Any]:
    """Write the checkpoint for a loop intent and return the terminal loop dict."""
    kind = str(intent.get(TURN_INTENT_KEY) or "")
    if kind == INTENT_HANDBACK:
        return _materialize_handback(motet, data, intent)
    if kind == INTENT_APPROVAL:
        return _materialize_approval(motet, data, intent)
    if kind == INTENT_SPAWN_WAIT:
        return _materialize_spawn_wait(motet, data, intent)
    if kind == INTENT_BACKGROUND_WAIT:
        return _materialize_background_wait(motet, data, intent)
    if kind == INTENT_NESTED_WORKFLOW:
        return _materialize_nested_workflow(motet, data, intent)
    if kind == INTENT_BUDGET_STOP:
        return _materialize_budget_stop(motet, data, intent)
    raise ValueError(f"unknown turn intent kind: {kind!r}")


def _materialize_handback(motet: Any, data: Any, intent: Dict[str, Any]) -> Dict[str, Any]:
    from motet.core.checkpoints import (
        CheckpointKind,
        TurnCheckpoint,
        TurnOwnership,
        call_tool_names,
        classify_turn_ownership,
        split_calls_by_ownership,
        store_turn_checkpoint,
    )
    from motet.core.reasoning.react.loop_results import build_loop_result
    from motet.core.reasoning.react.loop_state_snapshot import LoopStateSnapshot

    unique_tool_calls: List[Dict[str, Any]] = list(intent.get("unique_tool_calls") or [])
    content = str(intent.get("content") or "")
    iterations_used = int(intent.get("iterations_used") or 0)
    accumulated_usage = dict(intent.get("accumulated_usage") or {})
    accumulated_media = list(intent.get("accumulated_media") or [])

    handback_names = _handback_tool_names(data)
    motet_owned, externally_owned = split_calls_by_ownership(
        unique_tool_calls, external_names=handback_names
    )
    if (
        classify_turn_ownership(
            call_tool_names(unique_tool_calls),
            external_names=handback_names,
        )
        is not TurnOwnership.HANDBACK_ALL
    ):
        raise ValueError("handback intent without HANDBACK_ALL ownership")

    handed_back = [
        {
            "tool_call_id": tc.get("tool_call_id"),
            "tool_name": tc.get("tool_name"),
            "parameters": tc.get("parameters") or {},
        }
        for tc in unique_tool_calls
    ]
    this_turn_names = [str(tc.get("tool_name") or "") for tc in unique_tool_calls]
    owning_agent_id = _owning_agent_id(motet, data)
    loop_fields = LoopStateSnapshot.from_loop_data(
        data,
        executed_signatures=list(data.executed_signatures or []),
        used_tool_names=list(set(data.used_tool_names) | set(this_turn_names)),
        usage_accumulator=dict(accumulated_usage),
        media_accumulator=list(accumulated_media),
        agent_id=owning_agent_id,
    ).to_checkpoint_loop_fields()

    checkpoint = TurnCheckpoint(
        checkpoint_kind=CheckpointKind.HANDBACK,
        project_id=getattr(motet, "project_id", None) or "default",
        tenant_id=getattr(motet, "tenant_id", None),
        principal_id=getattr(motet, "principal_id", None),
        task_id=getattr(motet, "task_id", None),
        conversation_id=getattr(motet, "conversation_id", None),
        **skill_checkpoint_fields(getattr(motet, "metadata", None)),
        background_work=turn_inbox(motet).open_work(),
        handed_back_tool_calls=handed_back,
        conversation_history=[
            m.model_dump(mode="json") for m in data.conversation_history
        ],
        **loop_fields,
    )
    store_turn_checkpoint(checkpoint)

    logger.info(
        "agentic_loop_suspended",
        checkpoint_id=checkpoint.checkpoint_id,
        checkpoint_kind=CheckpointKind.HANDBACK.value,
        handed_back=[c["tool_name"] for c in handed_back],
        externally_owned=[str(tc.get("tool_name") or "") for tc in externally_owned],
        motet_owned=[str(tc.get("tool_name") or "") for tc in motet_owned],
        remaining_iterations=checkpoint.remaining_iterations,
    )
    motet.stream_event(
        "agentic_loop_suspended",
        checkpoint_id=checkpoint.checkpoint_id,
        tool_count=len(handed_back),
        stream_key=data.stream_key,
    )

    result = build_loop_result(
        content or "", [], iterations_used, "suspended", accumulated_usage,
        media=accumulated_media,
    )
    result["suspended"] = True
    result["checkpoint_id"] = checkpoint.checkpoint_id
    result["handed_back_tool_calls"] = handed_back
    return result


def _materialize_approval(motet: Any, data: Any, intent: Dict[str, Any]) -> Dict[str, Any]:
    """Checkpoint a turn whose call needs approval, append its request, and end the loop suspended.

    Every call of the step is checkpointed, as in a handback; the gated ones
    wait for the decision and the rest run when the turn resumes. The
    person is told the action went to approval (the reply text and the
    ``suspended`` frame's ``approval``).
    """
    from motet.core.checkpoints import CheckpointKind, TurnCheckpoint, store_turn_checkpoint
    from motet.core.oversight.approvals import Deciders, approval_frame, notice_for, request_approval
    from motet.core.reasoning.react.loop_results import build_loop_result
    from motet.core.reasoning.react.loop_state_snapshot import LoopStateSnapshot

    unique_tool_calls: List[Dict[str, Any]] = list(intent.get("unique_tool_calls") or [])
    gated_ids = [str(i) for i in intent.get("gated_ids") or [] if i]
    iterations_used = int(intent.get("iterations_used") or 0)
    accumulated_usage = dict(intent.get("accumulated_usage") or {})
    accumulated_media = list(intent.get("accumulated_media") or [])
    if not gated_ids:
        raise ValueError("approval intent without a call waiting for approval")

    handed_back = [
        {"tool_call_id": tc.get("tool_call_id"), "tool_name": tc.get("tool_name"),
         "parameters": tc.get("parameters") or {}}
        for tc in unique_tool_calls
    ]
    owning_agent_id = _owning_agent_id(motet, data)
    loop_fields = LoopStateSnapshot.from_loop_data(
        data,
        executed_signatures=list(data.executed_signatures or []),
        used_tool_names=list(set(data.used_tool_names) | {str(tc.get("tool_name") or "") for tc in unique_tool_calls}),
        usage_accumulator=dict(accumulated_usage),
        media_accumulator=list(accumulated_media),
        agent_id=owning_agent_id,
    ).to_checkpoint_loop_fields()
    checkpoint = TurnCheckpoint(
        checkpoint_kind=CheckpointKind.APPROVAL,
        project_id=getattr(motet, "project_id", None) or "default",
        tenant_id=getattr(motet, "tenant_id", None),
        principal_id=getattr(motet, "principal_id", None),
        task_id=getattr(motet, "task_id", None),
        conversation_id=getattr(motet, "conversation_id", None),
        **skill_checkpoint_fields(getattr(motet, "metadata", None)),
        background_work=turn_inbox(motet).open_work(),
        handed_back_tool_calls=handed_back,
        approval_tool_call_ids=gated_ids,
        conversation_history=[m.model_dump(mode="json") for m in data.conversation_history],
        **loop_fields,
    )
    store_turn_checkpoint(checkpoint)
    from motet.core.oversight.approvals import Waits

    sub_agent = _is_nested_subagent(data)
    approval = request_approval(
        motet, checkpoint_id=checkpoint.checkpoint_id, calls=unique_tool_calls, gated_ids=set(gated_ids),
        # The request names the agent whose rules sent the call to approval (the turn's; a sub-agent's is its
        # parent turn's), and the person sees a sub-agent's in the parent's conversation.
        agent_id=oversight_agent_id(motet),
        waits=Waits.SUBAGENT if sub_agent else Waits.TURN,
        # An asked turn's request shows in the conversation the person asked from, too.
        root_conversation_id=(_root_conversation_id(motet) if sub_agent
                              else str((asked_by(motet) or {}).get("root_conversation_id") or "")),
        deciders=Deciders(intent.get("deciders") or Deciders.APPROVERS.value),
        notes=dict(intent.get("notes") or {}),
    )
    logger.info("agentic_loop_waiting_for_approval", checkpoint_id=checkpoint.checkpoint_id,
                approval_id=approval.approval_id, tools=list(approval.tool_names))
    motet.stream_event("agentic_loop_suspended", checkpoint_id=checkpoint.checkpoint_id,
                       tool_count=len(handed_back), stream_key=data.stream_key)

    notice = notice_for(Deciders(approval.deciders), device_command=bool(intent.get("notes")))
    result = build_loop_result(notice, [], iterations_used, "suspended", accumulated_usage, media=accumulated_media)
    result["suspended"] = True
    result["checkpoint_id"] = checkpoint.checkpoint_id
    result["handed_back_tool_calls"] = handed_back
    result["approval"] = approval_frame(approval, intent.get("notes") or {})
    return result


def _materialize_spawn_wait(motet: Any, data: Any, intent: Dict[str, Any]) -> Dict[str, Any]:
    """Checkpoint a turn whose sub-agents wait for approval and link them to it; end the loop suspended.

    The step's other calls already ran (their results are in the history);
    the ``core.spawn_agents`` call has no result until its waiting sub-agents
    finish and the resume rebuilds the fan-in. When they all finished while
    the parent was getting here, the resume starts at once.
    """
    from motet.core.checkpoints import CheckpointKind, TurnCheckpoint, store_turn_checkpoint
    from motet.core.orchestration.turn.subagent_wait import link_children, resume_parent
    from motet.core.reasoning.react.loop_state_snapshot import LoopStateSnapshot

    wait: Dict[str, Any] = dict(intent.get("wait") or {})
    iterations_used = int(intent.get("iterations_used") or 0)
    accumulated_usage = dict(intent.get("accumulated_usage") or {})
    accumulated_media = list(intent.get("accumulated_media") or [])
    waiting = [dict(w) for w in wait.get("waiting") or []]
    if not wait.get("wait_id") or not waiting:
        raise ValueError("spawn wait intent without a wait or a waiting sub-agent")

    owning_agent_id = _owning_agent_id(motet, data)
    loop_fields = LoopStateSnapshot.from_loop_data(
        data,
        executed_signatures=list(data.executed_signatures or []),
        used_tool_names=list(set(data.used_tool_names) | {str(wait.get("spawn_tool_name") or "core.spawn_agents")}),
        usage_accumulator=dict(accumulated_usage),
        media_accumulator=list(accumulated_media),
        agent_id=owning_agent_id,
    ).to_checkpoint_loop_fields()
    checkpoint = TurnCheckpoint(
        checkpoint_kind=CheckpointKind.APPROVAL,
        project_id=getattr(motet, "project_id", None) or "default",
        tenant_id=getattr(motet, "tenant_id", None),
        principal_id=getattr(motet, "principal_id", None),
        task_id=getattr(motet, "task_id", None),
        conversation_id=getattr(motet, "conversation_id", None),
        **skill_checkpoint_fields(getattr(motet, "metadata", None)),
        background_work=turn_inbox(motet).open_work(),
        handed_back_tool_calls=[],
        approval_tool_call_ids=[],
        spawn_wait_id=str(wait["wait_id"]),
        spawn_tool_call_id=str(wait.get("spawn_tool_call_id") or ""),
        conversation_history=[m.model_dump(mode="json") for m in data.conversation_history],
        **loop_fields,
    )
    store_turn_checkpoint(checkpoint)
    child_cids = [str(w.get("child_conversation_id") or "") for w in waiting]
    all_done = link_children(motet, wait_id=str(wait["wait_id"]), parent_checkpoint_id=checkpoint.checkpoint_id,
                             child_cids=child_cids)
    if all_done:
        resume_parent(_resume_link(motet, checkpoint, wait_id=str(wait["wait_id"])))
    logger.info("agentic_loop_waiting_for_subagents", checkpoint_id=checkpoint.checkpoint_id,
                wait_id=wait["wait_id"], waiting=len(waiting), already_done=all_done)
    return _waiting_result(motet, data, checkpoint, waiting, iterations_used, accumulated_usage, accumulated_media)


def _materialize_background_wait(motet: Any, data: Any, intent: Dict[str, Any]) -> Dict[str, Any]:
    """Checkpoint a turn with nothing left to do but wait for its background work, all of which needs approval.

    The first result to arrive resumes it; when one came while the loop was getting here, the resume starts at once.
    """
    from motet.core.checkpoints import CheckpointKind, TurnCheckpoint, store_turn_checkpoint
    from motet.core.orchestration.turn.subagent_wait import resume_parent
    from motet.core.reasoning.react.loop_state_snapshot import LoopStateSnapshot

    waiting = [{"kind": about.get("kind"), **dict(about.get("approval") or {})}
               for about in dict(intent.get("waiting") or {}).values()]
    checkpoint = TurnCheckpoint(
        checkpoint_kind=CheckpointKind.APPROVAL,
        project_id=getattr(motet, "project_id", None) or "default",
        tenant_id=getattr(motet, "tenant_id", None),
        principal_id=getattr(motet, "principal_id", None),
        task_id=getattr(motet, "task_id", None),
        conversation_id=getattr(motet, "conversation_id", None),
        **skill_checkpoint_fields(getattr(motet, "metadata", None)),
        background_work=turn_inbox(motet).work_id,
        handed_back_tool_calls=[],
        approval_tool_call_ids=[],
        conversation_history=[m.model_dump(mode="json") for m in data.conversation_history],
        **LoopStateSnapshot.from_loop_data(data, agent_id=_owning_agent_id(motet, data)).to_checkpoint_loop_fields(),
    )
    store_turn_checkpoint(checkpoint)
    link = _resume_link(motet, checkpoint, **({"subagent": "1"} if _is_nested_subagent(data) else {}))
    ready = turn_inbox(motet).park(link)
    if ready:
        resume_parent(link)
    logger.info("agentic_loop_waiting_for_background_subagents", checkpoint_id=checkpoint.checkpoint_id,
                waiting=len(waiting), already_done=ready)
    return _waiting_result(motet, data, checkpoint, waiting, int(intent.get("iterations_used") or 0),
                           dict(data.usage_accumulator or {}), list(data.media_accumulator or []))


def _resume_link(motet: Any, checkpoint: Any, **extra: str) -> Dict[str, Any]:
    """What ``resume_parent`` needs to resume this turn."""
    return {"parent_checkpoint_id": checkpoint.checkpoint_id,
            "conversation_id": str(getattr(motet, "conversation_id", "") or ""),
            "tenant_id": str(getattr(motet, "tenant_id", "") or ""),
            "project_id": str(getattr(motet, "project_id", "") or "default"),
            "principal_id": str(getattr(motet, "principal_id", "") or ""), **extra}


def _waiting_result(motet: Any, data: Any, checkpoint: Any, waiting: List[Dict[str, Any]], iterations_used: int,
                    accumulated_usage: Dict[str, Any], accumulated_media: List[Any]) -> Dict[str, Any]:
    """The loop's end for a turn that waits for approvals of its sub-agents' actions, or of a workflow's step it
    runs in the background: what the person is told, and by whom."""
    from motet.core.orchestration.turn.background_work import KIND_ASK, KIND_CALL
    from motet.core.reasoning.react.loop_results import build_loop_result

    tools = sorted({t for w in waiting for t in w.get("tool_names") or []})
    you_decide = any(w.get("you_decide") for w in waiting)
    subagents = sum(1 for w in waiting if w.get("kind") not in (KIND_CALL, KIND_ASK))
    asked = any(w.get("kind") == KIND_ASK for w in waiting)
    who = ("You decide it in the sub-agent's conversation" if subagents else
           "You decide it in that conversation" if asked else "You decide it in your approvals") \
        if you_decide else "Approvers in your organization will see its details"
    what = "A sub-agent's action" if subagents else "An action in a conversation that was asked" if asked else \
        "A step of a workflow running in the background"
    notice = f"{what} needs approval ({', '.join(tools) or 'a tool'}). {who}; I'll continue once it is decided."
    motet.stream_event("agentic_loop_suspended", checkpoint_id=checkpoint.checkpoint_id, tool_count=0,
                       stream_key=data.stream_key)
    result = build_loop_result(notice, [], iterations_used, "suspended", accumulated_usage, media=accumulated_media)
    result["suspended"] = True
    result["checkpoint_id"] = checkpoint.checkpoint_id
    result["handed_back_tool_calls"] = []
    first = waiting[0]
    result["approval"] = {"approval_id": str(first.get("approval_id") or ""), "tool_names": tools,
                          "approval_ids": [str(w.get("approval_id") or "") for w in waiting], "notice": notice,
                          "subagents": subagents, "you_decide": you_decide}
    return result


def _materialize_nested_workflow(motet: Any, data: Any, intent: Dict[str, Any]) -> Dict[str, Any]:
    from motet.core.checkpoints import CheckpointKind, TurnCheckpoint, store_turn_checkpoint
    from motet.core.reasoning.react.loop_results import build_loop_result
    from motet.core.reasoning.react.loop_state_snapshot import LoopStateSnapshot
    from motet.core.models.adapters.tool_call_codec import inbound_tool_call_request
    from motet.core.types import Message
    from motet.core.workflow.checkpoint import WorkflowSuspendNotConsumable

    nested: Dict[str, Any] = dict(intent.get("nested") or {})
    content = str(intent.get("content") or "")
    iterations_used = int(intent.get("iterations_used") or 0)
    accumulated_usage = dict(intent.get("accumulated_usage") or {})
    accumulated_media = list(intent.get("accumulated_media") or [])

    suspend_reason = str(nested.get("suspend_reason") or "").strip()
    pending = list(nested.get("pending_tool_calls") or [])
    waits_for_approval = suspend_reason == "confirmation" and isinstance(nested.get("approval"), dict)
    if suspend_reason and suspend_reason != "handback_tools" and not waits_for_approval:
        raise WorkflowSuspendNotConsumable(
            f"Nested workflow suspended for '{suspend_reason}' which has no "
            f"agent-path consumer; resume via resume_workflow / "
            f"POST /api/v1/workflows/runs/{{id}}/resume "
            f"(workflow_run_id={nested.get('workflow_run_id')})"
        )
    if not pending:
        raise WorkflowSuspendNotConsumable(
            "Nested workflow suspended without handback tool_calls; "
            f"suspend_reason={suspend_reason or 'unknown'}; "
            f"resume via resume_workflow "
            f"(workflow_run_id={nested.get('workflow_run_id')})"
        )

    owning_agent_id = _owning_agent_id(motet, data)
    loop_fields = LoopStateSnapshot.from_loop_data(
        data,
        executed_signatures=list(data.executed_signatures or []),
        used_tool_names=list(data.used_tool_names or []),
        usage_accumulator=dict(accumulated_usage),
        media_accumulator=list(accumulated_media),
        agent_id=owning_agent_id,
    ).to_checkpoint_loop_fields()

    nested_resume_history = [
        m.model_dump(mode="json") for m in data.conversation_history
    ]
    synthetic_history = list(nested_resume_history)
    synthetic_history.append(
        Message(
            role="assistant",
            content=content or "",
            tool_calls_canonical=[
                inbound_tool_call_request(
                    call_id=str(c.get("tool_call_id") or ""),
                    tool_name=str(c.get("tool_name") or ""),
                    arguments_json=json.dumps(c.get("parameters") or {}),
                )
                for c in pending
                if c.get("tool_call_id")
            ],
        ).model_dump(mode="json")
    )

    handback_names = list(_handback_tool_names(data))
    for c in pending:
        name = str(c.get("tool_name") or "").strip()
        if name and name not in handback_names:
            handback_names.append(name)
    # The paused workflow's calls join the externally-owned names below; the loop's own copies
    # in loop_fields would be passed twice.
    loop_fields.pop("handback_tool_names", None)
    loop_fields.pop("handback_tools", None)

    checkpoint = TurnCheckpoint(
        checkpoint_kind=CheckpointKind.HANDBACK,
        project_id=getattr(motet, "project_id", None) or "default",
        tenant_id=getattr(motet, "tenant_id", None),
        principal_id=getattr(motet, "principal_id", None),
        task_id=getattr(motet, "task_id", None),
        conversation_id=getattr(motet, "conversation_id", None),
        **skill_checkpoint_fields(getattr(motet, "metadata", None)),
        background_work=turn_inbox(motet).open_work(),
        handed_back_tool_calls=pending,
        conversation_history=synthetic_history,
        nested_resume_history=nested_resume_history,
        workflow_run_id=nested.get("workflow_run_id"),
        suspend_reason=nested.get("suspend_reason"),
        nested_workflow_tool_call_id=nested.get("nested_workflow_tool_call_id"),
        nested_workflow_tool_name=nested.get("nested_workflow_tool_name"),
        handback_tool_names=handback_names or None,
        handback_tools=list(data.handback_tools or []) or None,
        **loop_fields,
    )
    store_turn_checkpoint(checkpoint)

    logger.info(
        "agentic_loop_nested_workflow_suspended",
        checkpoint_id=checkpoint.checkpoint_id,
        checkpoint_kind=CheckpointKind.HANDBACK.value,
        workflow_run_id=checkpoint.workflow_run_id,
        suspend_reason=checkpoint.suspend_reason,
        handed_back=[c.get("tool_name") for c in pending],
    )
    pending_interactions = list(nested.get("pending_interactions") or [])
    motet.stream_event(
        "agentic_loop_suspended",
        checkpoint_id=checkpoint.checkpoint_id,
        workflow_run_id=checkpoint.workflow_run_id,
        tool_count=len(pending),
        suspend_reason=checkpoint.suspend_reason,
        pending_interactions=pending_interactions,
        stream_key=data.stream_key,
    )

    result = build_loop_result(
        content or "", [], iterations_used, "suspended", accumulated_usage,
        media=accumulated_media,
    )
    result["suspended"] = True
    result["checkpoint_id"] = checkpoint.checkpoint_id
    result["handed_back_tool_calls"] = pending
    result["workflow_run_id"] = checkpoint.workflow_run_id
    result["suspend_reason"] = checkpoint.suspend_reason
    result["pending_interactions"] = pending_interactions
    if waits_for_approval:
        # The person is told the workflow's step went to approval; nobody runs the paused steps but Motet.
        from motet.core.oversight.approvals import NOTICE

        result["approval"] = dict(nested["approval"])
        result["final_response"] = str(result["approval"].get("notice") or NOTICE)
    return result


def _materialize_budget_stop(motet: Any, data: Any, intent: Dict[str, Any]) -> Dict[str, Any]:
    from motet.core.reasoning.react.loop_results import build_loop_result

    message = str(intent.get("message") or "")
    stop_reason = str(intent.get("stop_reason") or "max_iterations")
    iterations_used = int(intent.get("iterations_used") or 0)
    accumulated_usage = dict(intent.get("accumulated_usage") or {})
    accumulated_media = list(intent.get("accumulated_media") or [])
    if _is_nested_subagent(data):
        logger.info(
            "budget_stop_skip_continue_checkpoint",
            agent_id=getattr(data, "agent_id", None),
            parent_agent_id=getattr(data, "parent_agent_id", None),
            stop_reason=stop_reason,
            reason="nested_subagent",
        )
        return build_loop_result(
            message,
            [],
            iterations_used,
            stop_reason,
            accumulated_usage,
            media=accumulated_media,
            finalized=bool(intent.get("finalized")),
        )
    checkpoint_id = persist_budget_continue_checkpoint(
        motet,
        data,
        stop_reason=stop_reason,
        accumulated_usage=accumulated_usage,
        accumulated_media=accumulated_media,
    )
    result = build_loop_result(
        message,
        [],
        iterations_used,
        stop_reason,
        accumulated_usage,
        media=accumulated_media,
        finalized=bool(intent.get("finalized")),
    )
    if checkpoint_id:
        result["budget_continue_checkpoint_id"] = checkpoint_id
    return result


def persist_budget_continue_checkpoint(
    motet: Any,
    data: Any,
    *,
    stop_reason: str,
    accumulated_usage: Dict[str, Any],
    accumulated_media: List[Dict[str, Any]],
) -> Optional[str]:
    """Soft-persist loop state for issue #188 Continue. Store failures degrade."""
    from motet.core.checkpoints import CheckpointKind, TurnCheckpoint, store_turn_checkpoint
    from motet.core.reasoning.react.loop_state_snapshot import LoopStateSnapshot

    try:
        owning_agent_id = _owning_agent_id(motet, data)
        loop_fields = LoopStateSnapshot.from_loop_data(
            data,
            executed_signatures=list(data.executed_signatures or []),
            used_tool_names=list(data.used_tool_names or []),
            usage_accumulator=dict(accumulated_usage),
            media_accumulator=list(accumulated_media),
            agent_id=owning_agent_id,
        ).to_checkpoint_loop_fields()

        checkpoint = TurnCheckpoint(
            checkpoint_id=f"budget-{uuid4().hex}",
            checkpoint_kind=CheckpointKind.BUDGET_CONTINUE,
            budget_stop_reason=str(stop_reason),
            project_id=getattr(motet, "project_id", None) or "default",
            tenant_id=getattr(motet, "tenant_id", None),
            principal_id=getattr(motet, "principal_id", None),
            task_id=getattr(motet, "task_id", None),
            conversation_id=getattr(motet, "conversation_id", None),
            handed_back_tool_calls=[],
            conversation_history=[
                m.model_dump(mode="json") for m in data.conversation_history
            ],
            **loop_fields,
        )
        store_turn_checkpoint(checkpoint)
        logger.info(
            "budget_continue_checkpoint_stored",
            checkpoint_id=checkpoint.checkpoint_id,
            stop_reason=stop_reason,
            conversation_id=checkpoint.conversation_id,
            used_tool_names=list(checkpoint.used_tool_names or [])[:20],
        )
        return checkpoint.checkpoint_id
    except Exception as e:
        logger.warning(
            "budget_continue_checkpoint_store_failed",
            stop_reason=stop_reason,
            conversation_id=getattr(motet, "conversation_id", None),
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        return None


def resolve_resume(
    *,
    tenant_id: Optional[str],
    project_id: Optional[str],
    tool_call_ids: List[str],
) -> Optional[ResumeHandle]:
    """Load a resume handle for trailing tool_call_ids. No checkpoint object."""
    from motet.core.checkpoints import resolve_resume_checkpoint

    checkpoint = resolve_resume_checkpoint(
        tenant_id=tenant_id,
        project_id=project_id,
        tool_call_ids=tool_call_ids,
    )
    if checkpoint is None:
        return None
    return ResumeHandle(
        checkpoint_id=checkpoint.checkpoint_id,
        conversation_id=checkpoint.conversation_id,
    )


__all__ = [
    "materialize_intent",
    "persist_budget_continue_checkpoint",
    "raise_if_turn_cancelled",
    "resolve_resume",
]
