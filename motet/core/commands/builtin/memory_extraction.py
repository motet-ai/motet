"""
Motet - Memory extraction and summary commands

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    The background half of memory, after a turn has answered:

        core.memory_after_turn  the turn's memory work, handed off by
                                ``core.finalize_turn``: the policy and the
                                conversation's switch, the summary schedule,
                                and the dispatches below
        core.memory_extract     one call to the organization's extraction
                                model over the turn's user message and the
                                person's nearest facts; ADD, UPDATE, NOOP,
                                CONFLICT and FORGET operations, checked and
                                written (a FORGET deletes what the person
                                asked to forget)
                                (``motet.core.memory.extraction``)
        core.memory_summarize   write or refresh a quiet conversation's
                                summary (``motet.core.memory.summaries``)
        core.memory_index_exchange
                                index the turn's exchange (the person's
                                message and the agent's reply) for
                                conversation search
                                (``motet.core.memory.conversation_search``)

    ``after_turn`` is what ``core.finalize_turn`` calls once the
    transcript is stored. It does no store round trip of its own: it takes
    the turn's texts from the history in memory and dispatches one
    ``core.memory_after_turn`` (routed and enqueued in the caller), not
    awaited, so the turn completes without
    waiting for memory. That command resolves the memory policy for the
    turn's project and agent, checks "don't remember this chat",
    dispatches ``core.memory_index_exchange`` and ``core.memory_extract``,
    puts the conversation in the summary due set (a trivial turn only
    pushes back one already there), and dispatches the person's own due
    summaries. A turn that called
    ``core.conversation_search`` is not indexed as an exchange: its reply
    restates earlier chats, or says nothing was found, and would crowd out
    the passage it is about in later searches.

Dependencies:
    - motet.core.memory.extraction, motet.core.memory.summaries: the work
    - motet.core.memory.policy: the organization's memory policy and extraction spend
    - motet.core.memory.extraction_health: failed model calls in a row, per organization
    - motet.core.conversations.registry: "don't remember this chat"
    - motet.core.commands.builtin.model: ``core.model_inference`` (the tenant's own key when it has one)

Usage:
    from motet.core.commands.builtin.memory_extraction import after_turn, memory_extract

    after_turn(motet, messages=history, agent_id="core.default", root_turn=True,
               tool_summaries=summaries)
    motet.dispatch([(memory_extract, MemoryExtractData(user_texts=["I moved to Porto"], turn_id=tid))])

Notes:
    - Both commands re-check the policy, the conversation's switch and the
      month's extraction budget, so a switch turned off after a turn
      dispatched still holds.
    - A refusal or malformed answer writes nothing and the command
      succeeds with that outcome (logged); nothing retries it.
    - A failed model call (no credit, a refused key, an unknown model, a
      rate limit the SDK's own retries did not clear) also completes the
      command, with ``outcome: "model_failed"``, the failure's
      ``error_code``, message and ``retryable``. It logs
      ``memory_extraction_failed`` (tenant, conversation, model, code,
      message) and counts toward the organization's extraction health
      (``motet.core.memory.extraction_health``); an answer ends the streak.
      Nothing retries it: the work is background enrichment no caller
      waits on, the SDK has already retried what a retry could fix, and a
      billing or key failure would fail the same way on every retry. A
      failed write, or reading the stored facts, still fails the command.
    - The model call is billed to the tenant like any model call and also
      added to the month's extraction spend.
    - ``after_turn`` never raises: memory is enrichment, and a failed
      dispatch is logged (``memory_after_turn_failed``, stage ``dispatch``)
      with the turn's ids. ``core.memory_after_turn`` logs a failure
      (stage ``work``) and fails the command, and every return logs one
      ``memory_after_turn_work`` line with what it queued.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import structlog

from motet import motet as motet_ns
from motet.core.commands.command_data_classes import (
    MemoryAfterTurnData,
    MemoryExtractData,
    MemoryIndexExchangeData,
    MemorySummarizeData,
)
from motet.core.commands.decorator import get_motet_context
from motet.core.commands.open_to import OpenTo
from motet.core.types import INBOX_METADATA_KEY, Message, OutputContract

logger = structlog.get_logger(__name__)

# A turn that called it restates (or fails to find) earlier chats: its exchange is not indexed.
CONVERSATION_SEARCH_TOOL = "core.conversation_search"

EXTRACTION_MAX_TOKENS = 1500
SUMMARY_MAX_TOKENS = 800


def _manager(motet: Any) -> Any:
    wc = getattr(motet, "_worker_context", None) or {}
    manager = wc.get("memory_manager") if isinstance(wc, dict) else None
    manager = manager or getattr(getattr(motet, "stack", None), "memory_manager", None)
    if manager is None:
        raise RuntimeError("Memory manager not available")
    return manager


def _identity(motet: Any, *, conversation_id: Optional[str], agent_id: Optional[str], turn_id: str) -> SimpleNamespace:
    """The person and project the writes belong to, with the turn as evidence and the context's dispatcher."""
    identity = SimpleNamespace(
        tenant_id=str(motet.tenant_id or ""), project_id=str(motet.project_id or ""),
        principal_id=str(motet.principal_id or ""), conversation_id=conversation_id, agent_id=agent_id,
        task_id=turn_id, metadata={"agent_id": agent_id} if agent_id else {},
    )
    if hasattr(motet, "dispatch"):
        identity.dispatch = motet.dispatch
    return identity


def _policy(motet: Any, agent_id: Optional[str]) -> Any:
    from motet.core.memory.policy import resolve_memory_policy

    return resolve_memory_policy(motet.tenant_id, project_id=motet.project_id, agent_id=agent_id)


def _conversation_allows(motet: Any, conversation_id: Optional[str]) -> bool:
    if not conversation_id:
        return True
    from motet.core.conversations.registry import memory_extraction_enabled_sync

    return memory_extraction_enabled_sync(str(motet.project_id), str(motet.tenant_id), str(motet.principal_id),
                                          conversation_id)


def model_caller(motet: Any, policy: Any, *, max_tokens: int):
    """``call_model`` for extraction and summaries: ``core.model_inference`` with the policy's model."""
    from motet.core.commands.builtin.model import model_inference
    from motet.core.commands.command_data_classes import ModelInferenceData
    from motet.core.memory.policy import add_extraction_spend

    model = policy.extraction_model

    def call(messages: List[Message], contract: OutputContract) -> Tuple[str, Optional[str], Optional[float]]:
        settings: Dict[str, Any] = {
            "provider": model.provider, "model_name": model.model_name, "temperature": 0.0,
            "max_tokens": max_tokens, "enable_thinking": False, "enable_tools": False,
        }
        if model.reasoning_effort:
            settings["reasoning_effort"] = model.reasoning_effort
        started = time.perf_counter()
        out = motet.do(model_inference, data=ModelInferenceData(messages=messages, model_settings=settings,
                                                                 output_contract=contract))
        out = out if isinstance(out, dict) else {}
        cost = out.get("cost_usd")
        try:
            add_extraction_spend(str(motet.tenant_id), float(cost or 0.0))
        except Exception as exc:
            logger.warning("memory_extraction_spend_not_recorded", tenant_id=motet.tenant_id, error=str(exc),
                           error_type=type(exc).__name__)
        logger.info("memory_extraction_model_call", provider=model.provider, model=model.model_name,
                    prompt_tokens=out.get("prompt_tokens"), completion_tokens=out.get("completion_tokens"),
                    cost_usd=cost, finish_reason=out.get("finish_reason"), key_source=out.get("key_source"),
                    seconds=round(time.perf_counter() - started, 3), tenant_id=motet.tenant_id)
        return str(out.get("content") or ""), out.get("finish_reason"), cost

    return call


# Outcomes where the extraction model answered (a refusal is an answer): the failure streak ends.
_MODEL_ANSWERED = frozenset({"stored", "nothing", "refused", "malformed"})


def _model_label(policy: Any) -> str:
    return f"{policy.extraction_model.provider}:{policy.extraction_model.model_name}"


def _record_health(tenant_id: str, report: Any) -> Optional[int]:
    """Count a failed model call toward the organization's extraction health, or end the streak.

    Returns the failures in a row after a failure. Health is a signal: a
    Valkey error here is logged, never raised.
    """
    from motet.core.memory.extraction_health import record_model_failure, record_model_success

    try:
        if report.outcome == "model_failed":
            return record_model_failure(tenant_id, report.error_code)
        if report.outcome in _MODEL_ANSWERED:
            record_model_success(tenant_id)
    except Exception as exc:
        logger.warning("memory_extraction_health_not_recorded", tenant_id=tenant_id, outcome=report.outcome,
                       error=str(exc), error_type=type(exc).__name__)
    return None


def _gate(motet: Any, policy: Any, conversation_id: Optional[str], *, summaries: bool = False) -> Optional[str]:
    """Why this command does nothing (policy, conversation, budget), or None to go ahead."""
    from motet.core.memory.policy import budget_left

    if summaries:
        if not policy.memory or not policy.summaries:
            return "off"
    elif not policy.extraction:
        return "off"
    if not _conversation_allows(motet, conversation_id):
        return "conversation_off"
    if not budget_left(str(motet.tenant_id), policy):
        logger.warning("memory_extraction_budget_exhausted", tenant_id=motet.tenant_id,
                       limit=policy.extraction_budget_usd_month)
        return "budget"
    return None


@motet_ns.command(
    open_to=OpenTo.AUTHORS,
    description="Extract facts from a finished turn's user message and consolidate them with the person's stored facts.",
    timeout_seconds=120,
)
def memory_extract(data: MemoryExtractData) -> Dict[str, Any]:
    """Background fact extraction for one turn (dispatched by ``core.finalize_turn``).

    Returns the extraction report: ``outcome`` (``stored``, ``nothing``,
    ``refused``, ``malformed``, ``model_failed``, ``off``,
    ``conversation_off``, ``budget``, ``no_user_text``), the operations'
    count, what was written (ids, ops, kinds, sources; a FORGET's deleted ids), what was dropped
    and why, and the sensitive categories refused. Never fact text. A
    failed model call completes the command with ``model_failed``,
    ``error_code``, ``error`` (the provider's message), ``retryable`` and
    ``consecutive_failures``.
    """
    return extract_turn(get_motet_context(), data)


def extract_turn(motet: Any, data: MemoryExtractData, *, call_model: Any = None) -> Dict[str, Any]:
    """``core.memory_extract``'s body: the gates, then one extraction. ``call_model`` replaces the model (evaluation)."""
    from motet.core.memory.extraction import TurnInput, run_extraction
    from motet.core.memory.manager import MemoryManager

    agent_id = data.agent_id or MemoryManager._extract_agent_id(motet)
    conversation_id = getattr(motet, "conversation_id", None) or None
    policy = _policy(motet, agent_id)
    skipped = _gate(motet, policy, conversation_id)
    if skipped:
        logger.info("memory_extraction_skipped", reason=skipped, policy_reason=policy.extraction_reason,
                    conversation_id=conversation_id, tenant_id=motet.tenant_id)
        return {"outcome": skipped, "reason": policy.extraction_reason}
    turn = TurnInput(
        user_texts=list(data.user_texts or []), turn_id=data.turn_id or str(motet.task_id or ""),
        conversation_id=conversation_id, context=data.context,
        tool_evidence=[(str(e.get("tool") or ""), str(e.get("result") or "")) for e in data.tool_evidence or []],
    )
    identity = _identity(motet, conversation_id=conversation_id, agent_id=agent_id, turn_id=turn.turn_id)
    model = _model_label(policy)
    report = run_extraction(_manager(motet), identity, turn, policy, model=model,
                            call_model=call_model or model_caller(motet, policy, max_tokens=EXTRACTION_MAX_TOKENS))
    streak = _record_health(str(motet.tenant_id), report)
    out = {**report.as_dict(), "model": model}
    if streak is not None:
        out["consecutive_failures"] = streak
    return out


@motet_ns.command(
    open_to=OpenTo.AUTHORS,
    description="Write or refresh the short summary of a conversation that has gone quiet.",
    timeout_seconds=120,
)
def memory_summarize(data: MemorySummarizeData) -> Dict[str, Any]:
    """Summarize one of the caller's conversations (``core.memory_summarize``).

    Returns ``outcome`` (``stored``, ``nothing``, ``empty_conversation``,
    ``too_short``, ``too_little_new``, ``refused``, ``malformed``,
    ``model_failed``, ``off``, ``conversation_off``, ``budget``), the sentence count and the
    summary's id; ``model_failed`` adds ``error_code``, ``error``,
    ``retryable`` and ``consecutive_failures``.
    """
    from motet.core.conversations.ownership import authorize_conversation_access_sync
    from motet.core.conversations.transcript_replay import get_conversation_history_from_transcripts
    from motet.core.memory.summaries import run_summary

    motet = get_motet_context()
    conversation_id = data.conversation_id
    authorize_conversation_access_sync(project_id=str(motet.project_id), tenant_id=str(motet.tenant_id),
                                       principal_id=str(motet.principal_id), conversation_id=conversation_id,
                                       bind_if_unclaimed=False)
    policy = _policy(motet, data.agent_id)
    skipped = _gate(motet, policy, conversation_id, summaries=True)
    if skipped:
        return {"outcome": skipped}
    turns = get_conversation_history_from_transcripts(motet, conversation_id)
    identity = _identity(motet, conversation_id=conversation_id, agent_id=data.agent_id, turn_id=str(motet.task_id or ""))
    model = _model_label(policy)
    report = run_summary(_manager(motet), identity, conversation_id, turns, model=model,
                         call_model=model_caller(motet, policy, max_tokens=SUMMARY_MAX_TOKENS))
    streak = _record_health(str(motet.tenant_id), report)
    out = {**report.as_dict(), "model": model}
    if streak is not None:
        out["consecutive_failures"] = streak
    return out


# ---------------------------------------------------------------------------
# After a turn
@motet_ns.command(
    open_to=OpenTo.AUTHORS,
    description="Index a finished turn's exchange (the person's message and the agent's reply) for conversation search.",
    timeout_seconds=60,
)
def memory_index_exchange(data: MemoryIndexExchangeData) -> Dict[str, Any]:
    """Write the turn's exchange row (``core.memory_index_exchange``, dispatched by ``after_turn``).

    Re-checks the memory policy and the conversation's "don't remember this
    chat" switch. Returns ``outcome`` (``stored``, ``off``,
    ``conversation_off``, ``empty``) and the row's id; never text.
    """
    return index_exchange(get_motet_context(), data)


def index_exchange(motet: Any, data: MemoryIndexExchangeData) -> Dict[str, Any]:
    """``core.memory_index_exchange``'s body."""
    from motet.core.memory.conversation_search import write_exchange
    from motet.core.memory.manager import MemoryManager

    agent_id = data.agent_id or MemoryManager._extract_agent_id(motet)
    conversation_id = getattr(motet, "conversation_id", None) or None
    if not conversation_id:
        return {"outcome": "no_conversation"}
    if not _policy(motet, agent_id).memory:
        return {"outcome": "off"}
    if not _conversation_allows(motet, conversation_id):
        return {"outcome": "conversation_off"}
    turn_id = data.turn_id or str(motet.task_id or "")
    identity = _identity(motet, conversation_id=conversation_id, agent_id=agent_id, turn_id=turn_id)
    row_id = write_exchange(_manager(motet), identity, conversation_id=conversation_id, turn_id=turn_id,
                            user_text="\n".join(data.user_texts or []), agent_text=data.agent_text, at=data.at)
    if row_id is None:
        return {"outcome": "empty"}
    logger.info("memory_exchange_indexed", conversation_id=conversation_id, turn_id=turn_id, memory_id=row_id,
                tenant_id=motet.tenant_id)
    return {"outcome": "stored", "memory_id": row_id}


# ---------------------------------------------------------------------------


def _text_of(msg: Any) -> Tuple[Optional[str], str]:
    role = getattr(msg, "role", None) if not isinstance(msg, dict) else msg.get("role")
    content = getattr(msg, "content", None) if not isinstance(msg, dict) else msg.get("content")
    return role, content if isinstance(content, str) else ""


def turn_texts(messages: List[Any]) -> Tuple[List[str], Optional[str]]:
    """What the person said in the turn, and the agent's message before it, from the history.

    The person's words are the message that started the turn, with any just
    before it, and those they sent while it ran. A message another agent sent
    is not theirs.
    """
    user: List[str] = []
    started = False
    for msg in reversed(messages or []):
        role, text = _text_of(msg)
        joined = _inbox_of(msg)
        if role == "user":
            started = started or joined is None
            if text.strip() and (joined is None or (joined.get("sender") == "person" and not _stored_before(msg))):
                user.insert(0, text)
        elif role == "assistant" and started:
            return user, text or None
    return user, None


def _stored_before(msg: Any) -> bool:
    """Whether the message was read back from an earlier turn's row."""
    from motet.core.conversations.transcript_replay import TURN_SEQUENCE_KEY

    metadata = msg.get("metadata") if isinstance(msg, dict) else getattr(msg, "metadata", None)
    return TURN_SEQUENCE_KEY in (metadata or {})


def _inbox_of(msg: Any) -> Optional[Dict[str, Any]]:
    """What a message that joined a running turn carries about itself; None for any other message."""
    metadata = msg.get("metadata") if isinstance(msg, dict) else getattr(msg, "metadata", None)
    found = (metadata or {}).get(INBOX_METADATA_KEY)
    return found if isinstance(found, dict) else None


def tool_evidence(tool_summaries: Optional[List[Any]]) -> List[Dict[str, str]]:
    """The turn's successful tool results as evidence: ``{tool, result}`` from the summaries' previews.

    The rows are ``summarize_tool_results``'s (``tool_name``, ``status``,
    ``preview`` when the call succeeded).
    """
    out: List[Dict[str, str]] = []
    for row in tool_summaries or []:
        if row["status"] != "success":
            continue
        preview = str(row.get("preview") or "").strip()
        if preview:
            out.append({"tool": row["tool_name"], "result": preview})
    return out


def after_turn(motet: Any, *, messages: List[Any], agent_id: Optional[str], root_turn: Optional[bool],
               tool_summaries: Optional[List[Any]] = None, assistant_response: Optional[str] = None) -> Dict[str, Any]:
    """Hand the turn's memory work to ``core.memory_after_turn``; what was queued. Never raises.

    ``core.finalize_turn`` calls this on the turn's path, so it does no
    store round trip of its own: for a root turn in a conversation it reads
    the turn's texts from ``messages`` (in memory) and dispatches the command
    (``motet.dispatch`` routes and enqueues it here: no command round trip,
    no wait). The policy, the "don't remember this chat" switch, the
    summary schedule and the extraction, indexing and summary dispatches
    run in that command (``run_after_turn``). A failed dispatch is logged
    (``memory_after_turn_failed``, stage ``dispatch``) and the turn completes.
    """
    started = time.perf_counter()
    queued: Dict[str, Any] = {"dispatched": False}
    conversation_id = getattr(motet, "conversation_id", None) or None
    try:
        if root_turn is False or not conversation_id:
            return {**queued, "skipped": "not_root_turn" if root_turn is False else "no_conversation"}
        user_texts, context = turn_texts(messages)
        motet.dispatch([(memory_after_turn, MemoryAfterTurnData(
            user_texts=user_texts, context=context, tool_evidence=tool_evidence(tool_summaries),
            tools_called=[str(row["tool_name"]) for row in tool_summaries or []],
            assistant_response=str(assistant_response or ""), turn_id=str(getattr(motet, "task_id", "") or ""),
            agent_id=agent_id, at=time.time(),
        ))])
        queued["dispatched"] = True
        return queued
    except Exception as exc:
        logger.error("memory_after_turn_failed", stage="dispatch", conversation_id=conversation_id,
                     task_id=getattr(motet, "task_id", None), tenant_id=getattr(motet, "tenant_id", None),
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
        return {**queued, "error": str(exc)}
    finally:
        queued["after_turn_ms"] = round((time.perf_counter() - started) * 1000, 2)
        logger.info("memory_after_turn", conversation_id=conversation_id, **queued)


@motet_ns.command(
    open_to=OpenTo.AUTHORS,
    description="Background memory work after a turn: index its exchange, extract its facts, schedule summaries.",
    timeout_seconds=60,
)
def memory_after_turn(data: MemoryAfterTurnData) -> Dict[str, Any]:
    """The turn's memory work off the turn's path (``core.memory_after_turn``, dispatched by ``after_turn``).

    Returns what was queued (``extract``, ``exchange``, ``summaries``) or
    why nothing was (``skipped``: ``memory_off``, ``conversation_off``).
    A failure logs ``memory_after_turn_failed`` and fails the command.
    """
    return run_after_turn(get_motet_context(), data)


def run_after_turn(motet: Any, data: MemoryAfterTurnData) -> Dict[str, Any]:
    """``core.memory_after_turn``'s body: the gates, then the dispatches.

    With memory on for the project and agent and the conversation not
    marked "don't remember this chat", a turn whose user message is not
    trivial (greetings, thanks, acks) has its exchange indexed
    (``core.memory_index_exchange``) unless the turn searched the person's
    conversations (its reply restates them, or says nothing was found,
    and would crowd out the passage it is about), and, with extraction on,
    its facts extracted (``core.memory_extract``). With summaries on, a
    turn that is not trivial (re)schedules the conversation's summary, a
    trivial one only pushes back a summary already scheduled, and the
    person's due summaries are dispatched. Each dispatched command checks the policy and the
    switch again.
    """
    started = time.perf_counter()
    queued: Dict[str, Any] = {"extract": False, "exchange": False, "summaries": 0}
    conversation_id = getattr(motet, "conversation_id", None) or None
    agent_id = data.agent_id
    turn_id = data.turn_id or str(getattr(motet, "task_id", "") or "")
    try:
        if not conversation_id:
            return {**queued, "skipped": "no_conversation"}
        policy = _policy(motet, agent_id)
        if not policy.memory:
            return {**queued, "skipped": "memory_off"}
        if not _conversation_allows(motet, conversation_id):
            return {**queued, "skipped": "conversation_off"}
        from motet.core.conversations.trivial_message import is_trivial_message

        user_texts = list(data.user_texts or [])
        trivial = bool(user_texts) and all(is_trivial_message(Message(role="user", content=t)) for t in user_texts)
        dispatches: List[Any] = []
        if user_texts and not trivial:
            if CONVERSATION_SEARCH_TOOL in (data.tools_called or []):
                queued["exchange_skipped"] = "searched_conversations"
            else:
                dispatches.append((memory_index_exchange, MemoryIndexExchangeData(
                    user_texts=user_texts, agent_text=data.assistant_response, at=data.at or time.time(),
                    turn_id=turn_id, agent_id=agent_id,
                )))
                queued["exchange"] = True
            if policy.extraction:
                dispatches.append((memory_extract, MemoryExtractData(
                    user_texts=user_texts, context=data.context, tool_evidence=list(data.tool_evidence or []),
                    turn_id=turn_id, agent_id=agent_id,
                )))
                queued["extract"] = True
        if policy.summaries:
            from motet.core.distributed.redis_manager import get_portal_redis_client
            from motet.core.memory.summaries import PIGGYBACK_PER_TURN, schedule_summary, take_due

            redis = get_portal_redis_client("memory_summaries")
            schedule_summary(redis, str(motet.tenant_id), project_id=str(motet.project_id),
                             principal_id=str(motet.principal_id), conversation_id=conversation_id,
                             agent_id=agent_id, quiet_minutes=policy.summary_quiet_minutes,
                             push_back_only=not user_texts or trivial)
            for due in take_due(redis, str(motet.tenant_id), limit=PIGGYBACK_PER_TURN,
                                principal_id=str(motet.principal_id), project_id=str(motet.project_id),
                                exclude=[conversation_id]):
                dispatches.append((memory_summarize, MemorySummarizeData(conversation_id=due.conversation_id,
                                                                         agent_id=due.agent_id or None)))
                queued["summaries"] += 1
        if dispatches:
            motet.dispatch(dispatches)
        return queued
    except Exception as exc:
        logger.error("memory_after_turn_failed", stage="work", conversation_id=conversation_id, task_id=turn_id,
                     tenant_id=getattr(motet, "tenant_id", None), error=str(exc), error_type=type(exc).__name__,
                     exc_info=True)
        raise
    finally:
        queued["work_ms"] = round((time.perf_counter() - started) * 1000, 2)
        logger.info("memory_after_turn_work", conversation_id=conversation_id, **queued)


__all__ = ["after_turn", "extract_turn", "index_exchange", "memory_after_turn", "memory_extract",
           "memory_index_exchange", "memory_summarize", "model_caller", "run_after_turn", "tool_evidence",
           "turn_texts"]
