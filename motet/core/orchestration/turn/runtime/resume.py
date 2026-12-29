"""
Motet - Turn Runtime Resume

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    Resume half of Turn Runtime. Lives in ``turn/runtime/resume.py``
    next to persist.py so checkpoint writes and re-entry stay one owner.
    ``resume_agent_turn`` is the public worker command; this module is the
    private in-process primitive it calls.

    Loads the checkpoint, re-authorizes the principal, validates observations
    against the recorded handback, rebinds ``conversation_id``, executes
Motet-owned mixed-turn calls (issue #159 / #160), and re-enters the loop
    via ``run_agentic_loop`` with restored ``LoopStateSnapshot`` state.

    Nested workflow suspends (issue #149): when the checkpoint carries
    ``workflow_run_id``, observations are forwarded to ``resume_workflow`` first;
    on workflow completion the nested ``workflow_*`` tool observation is appended
    and the loop re-enters. Re-suspension is a Turn Runtime intent (materialized
    here so Redis is written).

    Mixed turns (issue #159, execute-at-resume): suspend hands the whole turn
    back (the wire assistant message declares every call, so caller-supplied
    transcripts stay provider-valid), but the client covers only the
    externally-owned ids; observations for Motet-owned ids are discarded with
    a warning (frameworks that answer every call keep working), and Motet
    executes those calls here — after the client's observations land and
    before the loop's next model call.

    Finalize completeness (issue #160): Motet-owned role=tool results appended
    at resume are also shipped on the result as ``motet_owned_tool_observations`` so
    orchestration finalize can rebuild a complete transcript (build_resume_history
    skips Motet-owned ids because the client has no observations for them).

    History authority: callers that own the wire transcript (the OpenAI facade,
    §5c.1) may supply conversation_history; otherwise the checkpointed
    history is used. Either way the history must end with the assistant
    tool_calls message that was handed back.

    State derived from the transcript follows the transcript's owner. Duplicate-
    detection signatures assert "this call ran and its result is above", which is
    only true of the transcript they came from — a client that summarizes drops
    old tool results, so a carried-over signature outlives its observation and
    makes the loop refuse to re-fetch data the model can no longer see (it
    answers "adjust parameters before calling again", which is what drives
    read-window thrashing). When the caller supplies history, signatures are
    re-derived from it once this resume's observations are appended; only Motet's
    own restored history keeps the checkpointed set. Budget counters (iterations,
    model calls, usage) are Motet's own facts and are always restored from the
    checkpoint.

Dependencies:
    - get_motet_context: Caller-supplied MotetContext (in-process,)
    - motet.core.checkpoints: Checkpoint load + tool_call_id index lookup
    - LoopStateSnapshot, run_agentic_loop: Loop re-entry with restored state
    - runtime.materialize_intent: nested re-suspend checkpoint write
    - Message: Canonical message type for observation appends

Usage:
    from motet.core.orchestration.turn.runtime import resume_turn, ResumeTurnData
    from motet.core.orchestration.turn.runtime.result import TurnResultKind

    result = resume_turn(ResumeTurnData(
        checkpoint_id="suspend-abc123",     # or tool_call_id="call_1" (resume handle)
        observations=[{"tool_call_id": "call_1", "content": "72°F and sunny"}],
        orchestrated=True,
    ))
    if result.kind is TurnResultKind.SUSPENDED:
        ...

Notes:
    - Checkpoint reads are non-consuming: retrying a failed resume is safe
      until the checkpoint TTL expires (idempotency,).
    - Observations must cover ALL handed-back tool_call_ids — strict providers
      (Anthropic) reject an assistant tool_calls message without a result for
      every call; partial resumes would wedge the transcript.
    - A turn that waited on a workflow gets the workflow's media (its
      steps' images and files) in its reply when it resumes.
    - A resume is a new root command. A turn a schedule fired carries the
      fire's cancel scope again from its checkpoint (``fired_by``,
      ``task_control.carry_schedule_fire``), so what the resumed turn
      dispatches is still that schedule's work.
    - Returns ``TurnResult``. Resume-only keys (``resumed_from_checkpoint``,
      ``agent_id``, rebound ``conversation_id``, ``usage_this_request``,
      ``motet_owned_tool_observations``) live on ``.payload``. History is not
      echoed: resume_agent_turn rebuilds it from the checkpoint through
      ``build_resume_history``.
    - Conversation identity: before re-entering the loop, motet.conversation_id
      is rebound to checkpoint.conversation_id so prompt_cache_key
      and cost attribution stay on the suspend conversation when the HTTP
      resume request minted a fresh id.
    - Nested re-suspend lazy-imports persist.materialize_intent so this
      module does not import the runtime package at module scope (cycle).
"""

from __future__ import annotations

from motet.core.constants import AGENT_MAX_ITERATIONS
import json
from typing import AbstractSet, Any, Dict, List, Optional

import structlog
from pydantic import Field

from motet.core.commands.base_command_data import BaseCommandData
from motet.core.commands.decorator import get_motet_context
from motet.core.distributed.task_control import carry_schedule_fire
from motet.core.oversight.oversight_agent import carry_oversight_agent
from motet.core.tools.tool_transcripts import carry_earlier_task_ids
from motet.core.distributed.tenant_keys import task_response_stream_for
from motet.core.tools.observation_media import latest_media
from motet.core.types import Message
from motet.core.reasoning.react.loop_driver import run_agentic_loop, stamp_agentic_loop_iteration
from motet.core.reasoning.react.loop_execution import derive_executed_signatures
from motet.core.reasoning.react.loop_state_snapshot import LoopStateSnapshot
from motet.core.checkpoints import (
    TurnCheckpoint,
    find_checkpoint_id_by_tool_call,
    load_turn_checkpoint,
)
from motet.core.orchestration.turn.runtime.result import TurnResult, coerce_turn_result
from motet.core.skills.turn_skills import stamp_skill_checkpoint_fields

logger = structlog.get_logger(__name__)


def _workflow_media(wf_result: Any) -> List[Dict[str, Any]]:
    """The media a finished workflow's result hands to the reply (its steps' images and files)."""
    media = wf_result.get("media") if isinstance(wf_result, dict) else None
    return [part for part in media if isinstance(part, dict)] if isinstance(media, list) else []


class ResumeTurnData(BaseCommandData):
    """Input for resume_turn: resume handle plus tool observations."""

    checkpoint_id: Optional[str] = Field(
        default=None,
        description="Checkpoint id returned in the suspended result. Either this or tool_call_id is required.",
    )
    tool_call_id: Optional[str] = Field(
        default=None,
        description=(
            "Any handed-back tool_call_id (the resume handle, ). Resolved to the "
            "checkpoint via the index; used when the caller only kept the wire-level ids."
        ),
    )
    observations: List[Dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "Tool results from the external owner, one per handed-back call: "
            "{tool_call_id, content} (content coerced to string; dicts are JSON-encoded). "
            "Must cover every handed-back tool_call_id; unknown ids are rejected."
        ),
    )
    approval_id: Optional[str] = Field(
        default=None,
        description=(
            "Set when an approver's decision resumes a turn that waited for approval: the approved calls run "
            "(core.tool_execution checks the decision) and the rejected ones carry their refusal in observations."
        ),
    )
    parameter_overrides: Dict[str, Dict[str, Any]] = Field(
        default_factory=dict,
        description="Arguments an approver edited, by tool_call_id: the call runs with these instead.",
    )
    orchestrated: bool = Field(
        default=False,
        description=(
            "Set by resume_agent_turn to signal that orchestration owns finalize "
            "and completion for this resume. Direct callers leave it False and "
            "are warned when the checkpoint belongs to an agent_turn."
        ),
    )
    # conversation_history (inherited from BaseCommandData): optional external
    # override for callers that own the wire transcript (ADR-0125 §5c.1). When
    # omitted, the checkpointed history is restored.


def _observation_content(obs: Dict[str, Any]) -> str:
    """Coerce an observation's content/result to the string appended as role=tool."""
    content = obs.get("content", obs.get("result"))
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    try:
        return json.dumps(content)
    except (TypeError, ValueError):
        return str(content)


def _bind_resume_conversation(motet: Any, checkpoint: TurnCheckpoint) -> Optional[str]:
    """
    Rebind the resume request to the checkpoint's conversation_id.

    Facade clients often omit ``previous_response_id`` / ``X-Motet-Conversation-Id``
    on the tool-result POST, so Motet mints a fresh ``openai-{uuid}``. Using that
    id for ``prompt_cache_key`` (ADR-0124) and cost attribution breaks OpenAI
    cache affinity with the suspend call that seeded the prefix. The checkpoint
    records the conversation that owned the suspended turn — bind back to it
    before re-entering ``agentic_loop`` so child model calls inherit it via
    ``motet.do`` context propagation.
    """
    from motet.core.checkpoints.redis_store import bind_resume_conversation

    return bind_resume_conversation(
        motet,
        checkpoint.conversation_id,
        log_context={"checkpoint_id": checkpoint.checkpoint_id},
    )


def _motet_owned_handback_ids(checkpoint: TurnCheckpoint, observed_ids: AbstractSet[str] = frozenset()) -> set:
    """
    Handed-back tool_call_ids Motet executes itself at resume (issue #159).

    Ownership is re-derived from the checkpoint's externally-owned names
    (``handback_tool_names`` plus ``handback_tools`` schema names): a
    handed-back call whose tool is not externally owned is Motet's to execute.
    Empty for pure-client turns, so those resume exactly as before.

    An approval checkpoint's calls are all Motet's but those the decision
    answered (``observed_ids``: the rejected ones, with their refusal).
    """
    from motet.core.checkpoints import CheckpointKind, split_calls_by_ownership

    if checkpoint.checkpoint_kind == CheckpointKind.APPROVAL:
        return {str(c.get("tool_call_id") or "") for c in checkpoint.handed_back_tool_calls
                if c.get("tool_call_id") and str(c.get("tool_call_id")) not in observed_ids}

    external_names = {
        str(n).strip()
        for n in (checkpoint.handback_tool_names or [])
        if str(n).strip()
    }
    for schema in checkpoint.handback_tools or []:
        name = str((schema or {}).get("name") or "").strip()
        if name:
            external_names.add(name)
    if not external_names:
        return set()
    motet_owned, _ = split_calls_by_ownership(
        checkpoint.handed_back_tool_calls, external_names=external_names
    )
    return {
        str(c.get("tool_call_id") or "") for c in motet_owned if c.get("tool_call_id")
    }


def _validate_observations(
    checkpoint: TurnCheckpoint,
    observations: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """
    Validate observations against the recorded handback (ADR-0127 security).

    Every supplied tool_call_id must be in the recorded handback (forged
    observations rejected) and every handed-back call must have exactly one
    observation (strict providers reject partial tool results).

    Execute-at-resume (issue #159): Motet-owned handed-back ids are
    excluded from the client's coverage requirement — Motet executes those.
    A client observation for one is discarded with a warning, not rejected:
    stock agent frameworks answer every call in ``tool_calls`` (the classic
    fake-error dance), and Motet's own execution is authoritative regardless
    of what the client claims, so there is no injection risk in ignoring it.

    Returns observations keyed by tool_call_id.
    """
    from motet.core.checkpoints.redis_store import validate_handback_observations

    recorded_ids = {
        str(c.get("tool_call_id") or "")
        for c in checkpoint.handed_back_tool_calls
        if c.get("tool_call_id")
    }
    motet_owned_ids = _motet_owned_handback_ids(checkpoint, _observed_ids(observations))
    try:
        return validate_handback_observations(
            recorded_ids,
            observations,
            exclude_ids=motet_owned_ids,
            error_prefix="resume_turn",
        )
    except ValueError as e:
        # Preserve checkpoint id in forged-id messages for operators.
        msg = str(e)
        if "unknown tool_call_id" in msg:
            raise ValueError(
                f"{msg}; not part of the recorded handback for checkpoint "
                f"'{checkpoint.checkpoint_id}'"
            ) from e
        raise


def _observed_ids(observations: List[Dict[str, Any]]) -> set:
    return {str(o.get("tool_call_id") or "") for o in observations or [] if o.get("tool_call_id")}


def _execute_motet_owned_calls_at_resume(
    motet: Any,
    loop_data: Any,
    checkpoint: TurnCheckpoint,
    observed_ids: AbstractSet[str] = frozenset(),
    parameter_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, str]]:
    """
    Execute Motet-owned handed-back calls before loop re-entry (issue #159).

    Appends their ``role=tool`` observations to ``loop_data.conversation_history``
    after the client's observations. Any Motet-owned call left without an
    observation (execution error, auth_required, workflow prep failure) gets a
    synthetic error observation: strict providers reject an assistant
    tool_calls message with uncovered calls, and at this point — the client has
    already answered its subset — falling back to classic whole-turn handback
    is no longer possible.

    Returns the Motet-owned ``role=tool`` observations appended during this call
    (issue #160) so the orchestration finalize path can rebuild a complete
    transcript without re-scanning the full conversation history.
    """
    motet_owned_ids = _motet_owned_handback_ids(checkpoint, observed_ids)
    if not motet_owned_ids:
        return []
    stamp_agentic_loop_iteration(motet, loop_data.current_iteration)
    motet_calls = [
        c
        for c in checkpoint.handed_back_tool_calls
        if str(c.get("tool_call_id") or "") in motet_owned_ids
    ]
    if parameter_overrides:
        # An approver edited these calls' arguments: they run with the approved ones.
        from motet.core.oversight.approvals import with_target_parameters

        motet_calls = [with_target_parameters(c, parameter_overrides[str(c.get("tool_call_id") or "")])
                       if str(c.get("tool_call_id") or "") in parameter_overrides else c for c in motet_calls]

    from motet.core.reasoning.react.agentic_loop import record_step_results
    from motet.core.reasoning.react.loop_execution import execute_tools_and_append_results

    hist_before = len(loop_data.conversation_history)
    timings = {"embedding_ms": 0.0, "llm_ms": 0.0, "tool_execution_ms": 0.0}
    try:
        exec_result = execute_tools_and_append_results(
            motet_calls,
            [],
            loop_data,
            motet,
            1,
            0,
            dict(checkpoint.usage_accumulator or {}),
            timings,
        )
        record_step_results(loop_data, motet, exec_result.tool_results, motet_calls, loop_data.media_accumulator)
        if exec_result.auth_response is not None or exec_result.early_return is not None:
            # POC open question: auth flows have no clean surface mid-resume;
            # uncovered calls fall through to the error-observation backstop.
            logger.warning(
                "resume_turn_motet_execution_interrupted",
                checkpoint_id=checkpoint.checkpoint_id,
                reason="auth_or_early_return",
                motet_owned=[str(c.get("tool_name") or "") for c in motet_calls],
            )
    except Exception as e:
        logger.error(
            "resume_turn_motet_execution_failed",
            checkpoint_id=checkpoint.checkpoint_id,
            motet_owned=[str(c.get("tool_name") or "") for c in motet_calls],
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True,
        )

    observed_ids = {
        str(getattr(msg, "tool_call_id", "") or "")
        for msg in loop_data.conversation_history[hist_before:]
        if getattr(msg, "role", None) == "tool"
    }
    for call in motet_calls:
        call_id = str(call.get("tool_call_id") or "")
        if call_id in observed_ids:
            continue
        loop_data.conversation_history.append(
            Message(
                role="tool",
                tool_call_id=call_id,
                name=str(call.get("tool_name") or ""),
                content="Tool execution failed during resume; no result available.",
            )
        )
        logger.warning(
            "resume_turn_motet_observation_backstopped",
            checkpoint_id=checkpoint.checkpoint_id,
            tool_call_id=call_id,
            tool_name=str(call.get("tool_name") or ""),
        )

    logger.info(
        "resume_turn_motet_calls_executed",
        checkpoint_id=checkpoint.checkpoint_id,
        motet_executed=[str(c.get("tool_name") or "") for c in motet_calls],
    )

    # Only messages appended by this execute-at-resume pass (issue #160).
    motet_owned_tool_observations: List[Dict[str, str]] = []
    for msg in loop_data.conversation_history[hist_before:]:
        role = getattr(msg, "role", None)
        tc_id = str(getattr(msg, "tool_call_id", "") or "")
        if role == "tool" and tc_id in motet_owned_ids:
            motet_owned_tool_observations.append({
                "role": "tool",
                "tool_call_id": tc_id,
                "name": str(getattr(msg, "name", "") or ""),
                "content": str(getattr(msg, "content", "") or ""),
            })
    return motet_owned_tool_observations


def _finish_spawn_wait(motet: Any, loop_data: Any, checkpoint: TurnCheckpoint) -> List[Dict[str, str]]:
    """Rebuild a waited-on ``core.spawn_agents`` fan-in from the kept results and append it as that call's result."""
    from motet.core.orchestration.turn.subagent_wait import child_results, load_wait
    from motet.core.tools.builtin.spawn_agents import SpawnTask, finish_fan_in

    state = load_wait(motet, str(checkpoint.spawn_wait_id))
    if state.get("ask"):
        return _finish_ask_wait(motet, loop_data, checkpoint, state)
    waiting = list(state.get("waiting") or [])
    found = child_results(motet, [str(w.get("child_conversation_id") or "") for w in waiting])
    results = list(state.get("results") or [])
    for row in waiting:
        index = int(row.get("index") or 0)
        cid = str(row.get("child_conversation_id") or "")
        while len(results) <= index:
            results.append(None)
        results[index] = found.get(cid, {"_error": True, "message": "the sub-agent's result was not kept"})
    envelope = finish_fan_in(
        motet, tasks=[SpawnTask(**t) for t in state.get("tasks") or []], results=results,
        child_cids=list(state.get("child_cids") or []), child_ids=list(state.get("child_ids") or []),
        brief_written=set(state.get("brief_written") or []),
        parent_agent_id=str(state.get("parent_agent_id") or "agent"), undeclared=int(state.get("undeclared") or 0),
        stream_key=getattr(loop_data, "stream_key", None),
    )
    text = str(envelope.get("text") or "")
    if not text:
        text = f"spawn_agents(error={envelope.get('error')})" if envelope.get("status") != "success" else "spawn_agents(ok)"
    pointers = (envelope.get("meta") or {}).get("spawn_children") or []
    if pointers:
        loop_data.spawn_children.extend(pointers)
    logger.info("resume_turn_subagents_finished", checkpoint_id=checkpoint.checkpoint_id,
                waited=len(waiting), found=len(found))
    return _answer_call(motet, loop_data, checkpoint, text, result=envelope)


def _finish_ask_wait(motet: Any, loop_data: Any, checkpoint: TurnCheckpoint,
                     state: Dict[str, Any]) -> List[Dict[str, str]]:
    """Append the answer of the conversation a turn waited on as its ``core.ask_agent`` call's result."""
    from motet.core.orchestration.turn import asks
    from motet.core.orchestration.turn.subagent_wait import child_results
    from motet.core.reasoning.react.loop_results import add_background_cost

    ask = dict(state["ask"])
    title, target = str(ask.get("title") or ""), str(ask.get("conversation_id") or "")
    found = child_results(motet, [str(ask["ask_id"])]).get(str(ask["ask_id"]))
    answer = asks.answer_of(found or {"_error": True, "message": "the answer was not kept"})
    # The turn's cost up to the approval came back with the call; the rest of it is added here.
    later = float(answer.cost_usd or 0.0) - float(ask.get("counted_usd") or 0.0)
    if later > 0:
        loop_data.usage_accumulator = add_background_cost(loop_data.usage_accumulator, later, by_subagents=0.0)
    logger.info("resume_turn_ask_finished", checkpoint_id=checkpoint.checkpoint_id, status=answer.status)
    return _answer_call(motet, loop_data, checkpoint, asks.answer_notice(title, target, answer),
                        result=asks.answer_envelope(title, target, answer))


def _answer_call(motet: Any, loop_data: Any, checkpoint: TurnCheckpoint, text: str, *,
                 result: Dict[str, Any]) -> List[Dict[str, str]]:
    """``text`` as the result of the call the turn waited on, with the display row its step did not write.

    ``result`` is the tool's envelope, which goes into the call's record for later turns.

    The row has no preview, as such a call's row has none when nothing was waited for; ``text`` is the model's.
    """
    from motet.core.commands.builtin.tool import record_awaited_result
    from motet.core.reasoning.react.loop_results import extend_tool_summaries
    from motet.core.tools.presentation import tool_activity_label

    call_id = str(checkpoint.spawn_tool_call_id or "")
    # The result answers the call the model made: core.spawn_agents, core.ask_agent or core.tool_call.
    call = next((call for message in loop_data.conversation_history
                 for call in message.tool_calls_canonical or [] if call.call_id == call_id), None)
    name = call.tool_name if call else "core.spawn_agents"
    loop_data.conversation_history.append(Message(role="tool", tool_call_id=call_id, name=name, content=text))
    extend_tool_summaries(
        loop_data.tool_summaries,
        [{"tool_name": name, "tool_call_id": call_id, "status": str(result.get("status") or "success")}],
        step=loop_data.current_iteration,
        tool_calls=[{"tool_call_id": call_id, "parameters": _arguments(call)}],
        label_for=lambda tool: tool_activity_label(getattr(motet, "tools", None), tool),
    )
    record_awaited_result(motet, tool_call_id=call_id, result=result)
    return [{"role": "tool", "tool_call_id": call_id, "name": name, "content": text}]


def _arguments(call: Any) -> Dict[str, Any]:
    """A model call's arguments as a dict; {} for no call or arguments that are not one."""
    try:
        loaded = json.loads(call.arguments_json or "{}") if call else {}
    except ValueError:
        logger.warning("resume_turn_call_arguments_unreadable", tool_call_id=call.call_id)
        return {}
    return loaded if isinstance(loaded, dict) else {}


def resume_turn(data: ResumeTurnData) -> TurnResult:
    """
    Resume a suspended agent turn from its checkpoint (ADR-0127).

    Loads the checkpoint (by checkpoint_id or handed-back tool_call_id),
    re-authorizes the caller, validates the observations against the recorded
    handback, appends role=tool messages, and re-enters the loop via
    ``run_agentic_loop`` with the restored state.
    """
    motet = get_motet_context()

    tenant_id = getattr(motet, "tenant_id", None)
    project_id = getattr(motet, "project_id", None) or "default"

    checkpoint_id = (data.checkpoint_id or "").strip()
    if not checkpoint_id and data.tool_call_id:
        checkpoint_id = find_checkpoint_id_by_tool_call(
            tenant_id=tenant_id,
            project_id=project_id,
            tool_call_id=str(data.tool_call_id).strip(),
        ) or ""
    if not checkpoint_id:
        raise ValueError(
            "resume_turn: no checkpoint found; supply checkpoint_id or a "
            "handed-back tool_call_id (checkpoints expire after their TTL)"
        )

    checkpoint = load_turn_checkpoint(
        tenant_id=tenant_id, project_id=project_id, checkpoint_id=checkpoint_id
    )
    if checkpoint is None:
        raise ValueError(
            f"resume_turn: checkpoint '{checkpoint_id}' not found or expired"
        )

    # Re-authorization (ADR-0127): the tenant/project scope is enforced by key
    # scoping; the principal must match the one that suspended the turn.
    from motet.core.checkpoints.redis_store import assert_checkpoint_principal

    assert_checkpoint_principal(
        checkpoint.principal_id,
        getattr(motet, "principal_id", None),
        resource_label="resume_turn",
        resource_id=checkpoint_id,
    )

    # ADR-0124 / ADR-0127: keep prompt_cache_key + cost under the suspend
    # conversation even when the HTTP resume request minted a fresh id.
    bound_conversation_id = _bind_resume_conversation(motet, checkpoint)

    if checkpoint.agent_id and not data.orchestrated:
        # Loop re-entry only. The transcript for an agent-owned turn is written
        # by resume_agent_turn, so a direct call completes the turn with no
        # record of it (core.resume_agent_turn is the entry point).
        logger.warning(
            "resume_turn_direct_call_skips_finalize",
            checkpoint_id=checkpoint_id,
            agent_id=checkpoint.agent_id,
            remedy="dispatch core.resume_agent_turn instead",
        )

    observations_by_id = _validate_observations(checkpoint, data.observations)
    # The turn hooks do not run again: the suspended turn's skill keys come from its checkpoint.
    stamp_skill_checkpoint_fields(motet.metadata, checkpoint)
    # A resume is a new root command. A turn a schedule fired stays that schedule's: the commands this
    # resume dispatches inherit the fire's scope, as the ones before the suspension did.
    resumed_context = getattr(getattr(motet, "_command", None), "distributed_context", None)
    carry_schedule_fire(resumed_context, checkpoint.fired_by)
    # The resumed calls are held to the same agent's oversight settings as the ones before the suspension.
    carry_oversight_agent(resumed_context, checkpoint.oversight_agent_id)
    # The row this turn ends with reads the tool records of its earlier slices, each a task of its own.
    carry_earlier_task_ids(resumed_context, checkpoint.turn_task_ids)
    caller_owns_history = bool(data.conversation_history)

    # What the turn had started in the background goes on: its loop reads those results from here.
    from motet.core.orchestration.turn.turn_inbox import turn_inbox

    turn_inbox(motet).adopt(checkpoint.background_work)

    # Nested workflow resume (issue #149): apply observations to the workflow
    # graph before re-entering the agentic loop.
    if checkpoint.workflow_run_id:
        return _resume_nested_workflow_turn(
            motet=motet,
            data=data,
            checkpoint=checkpoint,
            checkpoint_id=checkpoint_id,
            observations_by_id=observations_by_id,
            bound_conversation_id=bound_conversation_id,
        )

    history = build_resume_history(checkpoint, data.conversation_history, data.observations)

    logger.info(
        "resume_turn_resuming",
        checkpoint_id=checkpoint_id,
        conversation_id=checkpoint.conversation_id,
        observation_count=len(observations_by_id),
        remaining_iterations=checkpoint.remaining_iterations,
    )
    motet.stream_event(
        "turn_resumed",
        checkpoint_id=checkpoint_id,
        observation_count=len(observations_by_id),
        stream_key=task_response_stream_for(motet),
    )

    resume_max_model_calls = int(checkpoint.max_model_calls or 0) or max(
        int(checkpoint.max_iterations or AGENT_MAX_ITERATIONS) * 3, 30
    )
    resume_model_calls_used = max(int(checkpoint.model_calls_used or 0), 0)

    loop_data = LoopStateSnapshot.from_checkpoint(
        checkpoint,
        executed_signatures=list(checkpoint.executed_signatures),
        max_model_calls=resume_max_model_calls,
        model_calls_used=resume_model_calls_used,
        used_tool_names=list(checkpoint.used_tool_names),
        media_accumulator=list(checkpoint.media_accumulator),
    ).to_loop_data(
        conversation_history=history,
        stream_key=task_response_stream_for(motet),
    )

    # Execute-at-resume (issue #159): Motet's own handed-back calls run here,
    # after the client's observations landed and before signature derivation so
    # they count as executed below. No-op for pure-client turns. Returns the
    # Motet-owned role=tool observations for finalize (issue #160).
    motet_owned_tool_observations = _execute_motet_owned_calls_at_resume(
        motet, loop_data, checkpoint, _observed_ids(data.observations), data.parameter_overrides
    )
    if checkpoint.spawn_wait_id:
        # The sub-agents this turn waited on have finished: their fan-in is the spawn call's result.
        motet_owned_tool_observations = list(motet_owned_tool_observations) + _finish_spawn_wait(
            motet, loop_data, checkpoint)

    # Duplicate-detection signatures follow whichever history won. A signature is
    # a claim about the transcript ("this call ran and its result is above"), so
    # keeping Motet's copy beside a caller-owned transcript leaves two sources of
    # truth for one fact: the caller prunes old tool results when it summarizes,
    # and the surviving signature then makes the loop refuse to re-fetch data the
    # model can no longer see. Derived after all observations are appended (the
    # caller's and Motet's own), so the calls just executed count as executed.
    if caller_owns_history:
        executed_signatures = derive_executed_signatures(loop_data.conversation_history)
        dropped = len(set(checkpoint.executed_signatures) - set(executed_signatures))
        if dropped:
            logger.info(
                "resume_turn_signatures_rederived",
                checkpoint_id=checkpoint_id,
                conversation_id=checkpoint.conversation_id,
                checkpointed=len(checkpoint.executed_signatures),
                derived=len(executed_signatures),
                dropped=dropped,
                reason="supplied transcript no longer carries these observations",
            )
        loop_data.executed_signatures = executed_signatures

    result = run_agentic_loop(motet, loop_data)
    if isinstance(result, dict):
        result["resumed_from_checkpoint"] = checkpoint_id
        # The loop's `usage` is the whole logical turn: the accumulator is seeded
        # from the checkpoint, so on the Nth handback it is the sum of every model
        # call since the turn began. Motet needs that total (budgets, cost, the
        # next checkpoint), but a wire client reading `usage` as "what this API
        # call cost" is being lied to at N-times scale — Cursor took the inflated
        # totals as context fullness and summarized the transcript on every turn,
        # which is what drove the re-read loops. The delta against the checkpoint
        # baseline is what this request actually consumed.
        result["usage_this_request"] = _usage_since(
            checkpoint.usage_accumulator, result.get("usage")
        )
        if motet_owned_tool_observations:
            # Ship Motet-owned handback tool results for orchestration finalize
            # (issue #160). Full history is not echoed; resume_agent_turn rebuilds
            # via build_resume_history then appends these observations.
            result["motet_owned_tool_observations"] = motet_owned_tool_observations
        if bound_conversation_id:
            result["conversation_id"] = bound_conversation_id
        # Surface identity for orchestration-owned resume finalize
        # (resume_agent_turn / TurnOutcome gate — issue #147).
        if checkpoint.agent_id:
            result.setdefault("agent_id", checkpoint.agent_id)
    return coerce_turn_result(result)


def _resume_nested_workflow_confirmation(
    *,
    motet: Any,
    data: ResumeTurnData,
    checkpoint: TurnCheckpoint,
    checkpoint_id: str,
    observations_by_id: Dict[str, Dict[str, Any]],
) -> TurnResult:
    """An approver decided the workflow step this turn waited on: answer the run's confirmation, then go on as a
    nested handback resume does (the workflow's result is the workflow call's result)."""
    first = next(iter(observations_by_id.values()), {})
    decision = str(first.get("decision") or "approve").strip().lower()
    edited = first.get("edited_parameters") if isinstance(first.get("edited_parameters"), dict) else None
    logger.info("resume_turn_nested_workflow_confirmation", checkpoint_id=checkpoint_id,
                workflow_run_id=checkpoint.workflow_run_id, decision=decision)
    confirmed = {call_id: {**obs, "kind": "confirmation", "decision": decision, "edited_parameters": edited}
                 for call_id, obs in observations_by_id.items()}
    return _resume_nested_workflow_turn(motet=motet, data=data, checkpoint=checkpoint, checkpoint_id=checkpoint_id,
                                        observations_by_id=confirmed, bound_conversation_id=None, confirmation=True)


def _resume_nested_workflow_turn(
    *,
    motet: Any,
    data: ResumeTurnData,
    checkpoint: TurnCheckpoint,
    checkpoint_id: str,
    observations_by_id: Dict[str, Dict[str, Any]],
    bound_conversation_id: Optional[str],
    confirmation: bool = False,
) -> TurnResult:
    """Forward client observations into resume_workflow, then continue the loop (or an approver's decision on the
    workflow's confirmation, ``confirmation``)."""
    from motet.core.commands.builtin.workflow import resume_workflow
    from motet.core.commands.command_data_classes import ResumeWorkflowData
    from motet.core.reasoning.react.loop_observations import format_workflow_steps

    kind = (checkpoint.suspend_reason or "handback_tools").strip() or "handback_tools"
    if kind == "confirmation" and not confirmation:
        return _resume_nested_workflow_confirmation(motet=motet, data=data, checkpoint=checkpoint,
                                                    checkpoint_id=checkpoint_id, observations_by_id=observations_by_id)
    if kind not in ("handback_tools", "confirmation"):
        raise ValueError(
            f"resume_turn: nested workflow suspend_reason '{kind}' is not "
            f"agent-path consumable; resume via resume_workflow / HTTP with the "
            f"correct tagged payload (workflow_run_id={checkpoint.workflow_run_id})"
        )
    observations = [
        {
            "tool_call_id": obs_id,
            "content": obs.get("content", obs.get("result", "")),
        }
        for obs_id, obs in observations_by_id.items()
    ]

    logger.info(
        "resume_turn_nested_workflow",
        checkpoint_id=checkpoint_id,
        workflow_run_id=checkpoint.workflow_run_id,
        kind=kind,
        observation_count=len(observations),
    )
    motet.stream_event(
        "turn_resumed",
        checkpoint_id=checkpoint_id,
        workflow_run_id=checkpoint.workflow_run_id,
        observation_count=len(observations),
        stream_key=task_response_stream_for(motet),
    )

    if confirmation:
        first = next(iter(observations_by_id.values()), {})
        resume_data = ResumeWorkflowData(workflow_run_id=str(checkpoint.workflow_run_id), kind="confirmation",
                                         decision=str(first.get("decision") or "approve"),
                                         edited_parameters=first.get("edited_parameters"))
    else:
        resume_data = ResumeWorkflowData(workflow_run_id=str(checkpoint.workflow_run_id), kind=kind,
                                         observations=observations)
    wf_result = motet.do(resume_workflow, data=resume_data)

    # Workflow paused again — create a new turn checkpoint (facade re-handback).
    if isinstance(wf_result, dict) and (
        wf_result.get("suspended") or wf_result.get("status") == "suspended"
    ):
        from motet.core.reasoning.react.agentic_loop import _suspend_for_nested_workflow
        from motet.core.orchestration.turn.runtime.persist import materialize_intent
        from motet.core.reasoning.react.loop_intents import is_turn_intent

        resume_max_model_calls = int(checkpoint.max_model_calls or 0) or max(
            int(checkpoint.max_iterations or AGENT_MAX_ITERATIONS) * 3, 30
        )
        loop_data = LoopStateSnapshot.from_checkpoint(
            checkpoint,
            executed_signatures=list(checkpoint.executed_signatures),
            max_model_calls=resume_max_model_calls,
            model_calls_used=max(int(checkpoint.model_calls_used or 0), 0),
            used_tool_names=list(checkpoint.used_tool_names),
            media_accumulator=list(checkpoint.media_accumulator),
        ).to_loop_data(
            conversation_history=[
                Message.model_validate(m) if isinstance(m, dict) else m
                for m in (checkpoint.nested_resume_history or checkpoint.conversation_history or [])
            ],
            stream_key=task_response_stream_for(motet),
        )
        nested_payload = {
            "nested_workflow_suspend": True,
            "workflow_run_id": wf_result.get("workflow_run_id") or checkpoint.workflow_run_id,
            "suspend_reason": wf_result.get("suspend_reason") or kind,
            "pending_tool_calls": list(wf_result.get("pending_tool_calls") or []),
            "pending_interactions": list(wf_result.get("pending_interactions") or []),
            "nested_workflow_tool_call_id": checkpoint.nested_workflow_tool_call_id,
            "nested_workflow_tool_name": checkpoint.nested_workflow_tool_name,
            "approval": wf_result.get("approval"),
        }
        result = _suspend_for_nested_workflow(
            motet,
            loop_data,
            nested_payload,
            "",
            max(int(checkpoint.max_iterations or AGENT_MAX_ITERATIONS) - int(checkpoint.remaining_iterations or 0), 1),
            dict(checkpoint.usage_accumulator or {}),
            list(checkpoint.media_accumulator or []),
        )
        if is_turn_intent(result):
            result = materialize_intent(motet, loop_data, result)
        if isinstance(result, dict):
            result["resumed_from_checkpoint"] = checkpoint_id
            if bound_conversation_id:
                result["conversation_id"] = bound_conversation_id
            if checkpoint.agent_id:
                result.setdefault("agent_id", checkpoint.agent_id)
        return coerce_turn_result(result)

    # Workflow completed: append workflow_* tool observation and re-enter loop.
    from motet.core.types import Message as CanonicalMessage

    history_dicts = list(checkpoint.nested_resume_history or [])
    history: List[Message] = []
    for item in history_dicts:
        if isinstance(item, Message):
            history.append(item)
        else:
            history.append(CanonicalMessage.model_validate(item))

    wf_content = format_workflow_steps(wf_result) if isinstance(wf_result, dict) else str(wf_result)
    if checkpoint.nested_workflow_tool_call_id:
        history.append(
            CanonicalMessage(
                role="tool",
                tool_call_id=checkpoint.nested_workflow_tool_call_id,
                name=checkpoint.nested_workflow_tool_name or "workflow",
                content=wf_content,
            )
        )

    resume_max_model_calls = int(checkpoint.max_model_calls or 0) or max(
        int(checkpoint.max_iterations or AGENT_MAX_ITERATIONS) * 3, 30
    )
    loop_data = LoopStateSnapshot.from_checkpoint(
        checkpoint,
        executed_signatures=list(checkpoint.executed_signatures),
        max_model_calls=resume_max_model_calls,
        model_calls_used=max(int(checkpoint.model_calls_used or 0), 0),
        used_tool_names=list(checkpoint.used_tool_names),
        # The workflow's media (a screenshot a step took) joins the reply like a tool's.
        media_accumulator=latest_media([*checkpoint.media_accumulator, *_workflow_media(wf_result)]),
    ).to_loop_data(
        conversation_history=history,
        stream_key=task_response_stream_for(motet),
    )

    result = run_agentic_loop(motet, loop_data)
    if isinstance(result, dict):
        result["resumed_from_checkpoint"] = checkpoint_id
        result["usage_this_request"] = _usage_since(
            checkpoint.usage_accumulator, result.get("usage")
        )
        if bound_conversation_id:
            result["conversation_id"] = bound_conversation_id
        if checkpoint.agent_id:
            result.setdefault("agent_id", checkpoint.agent_id)
    return coerce_turn_result(result)


def build_resume_history(
    checkpoint: TurnCheckpoint,
    caller_history: Optional[List[Any]],
    observations: List[Dict[str, Any]],
) -> List[Message]:
    """
    Rebuild the message list a resumed turn re-enters the loop with.

    History authority (ADR-0127): a caller-supplied transcript wins; otherwise
    the checkpointed history is restored. Either way it ends with the assistant
    tool_calls message, so observations append directly after it in the recorded
    handback order.

    Shared with the orchestration-owned resume (``resume_agent_turn``) so the
    transcript it finalizes is byte-identical to the one the loop saw, without
    shipping the whole history back on the command response.

    Execute-at-resume (issue #159): Motet-owned handed-back ids have no
    client observation and are skipped here; their observations are appended
    by ``_execute_motet_owned_calls_at_resume`` before loop re-entry. The
    orchestration finalize path (``resume_agent_turn`` → ``_resume_history``)
    appends them separately via the ``motet_owned_tool_observations`` field shipped
    on the result (GitHub issue #160), so the finalized transcript is complete.
    """
    observations_by_id = _validate_observations(checkpoint, observations)
    motet_owned_ids = _motet_owned_handback_ids(checkpoint, _observed_ids(observations))
    if caller_history:
        history: List[Message] = [
            m if isinstance(m, Message) else Message.model_validate(m)
            for m in caller_history
        ]
    else:
        history = [
            Message.model_validate(m) for m in (checkpoint.conversation_history or [])
        ]
    if not history:
        raise ValueError(
            f"resume_turn: checkpoint '{checkpoint.checkpoint_id}' has no conversation "
            "history and none was supplied"
        )

    for call in checkpoint.handed_back_tool_calls:
        call_id = str(call.get("tool_call_id") or "")
        if call_id in motet_owned_ids:
            continue
        obs = observations_by_id[call_id]
        history.append(
            Message(
                role="tool",
                tool_call_id=call_id,
                name=str(call.get("tool_name") or ""),
                content=_observation_content(obs),
            )
        )
    return history


def _usage_since(
    baseline: Optional[Dict[str, Any]],
    total: Any,
) -> Optional[Dict[str, int]]:
    """Usage consumed by this invocation: the turn accumulator minus its value
    at resume entry.

    Clamped at zero per key: a checkpoint written by an older build can carry
    keys the current accumulator lacks, and a negative token count is worse
    than a slightly generous one.
    """
    if not isinstance(total, dict):
        return None
    base = baseline or {}
    return {
        key: max(int(value or 0) - int(base.get(key) or 0), 0)
        for key, value in total.items()
        if isinstance(value, (int, float))
    }


__all__ = ["ResumeTurnData", "build_resume_history", "resume_turn"]
