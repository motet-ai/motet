"""
Motet - Earlier Turns Summary Context Provider

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    The context pipeline's stage after the token budget. When the history
    leaves out a conversation's earlier turns (``context_info["earlier_turns"]``
    from ``note_earlier_turns``), it puts the conversation's summary of
    those turns just before the earlier-turns line, so the model reads what
    was decided, still open, in play and asked for in the turns it no
    longer sees.

    The summary is refreshed before the turn goes on, in the turn: when the
    stored summary does not reach the newest left-out turn, the turns after
    it are read (``get_conversation_turns_between``), and one call to the
    organization's extraction model per chunk of them
    (``motet.core.conversations.earlier_summary``) folds them into it, at
    most ``CALLS_A_TURN`` calls a turn; the result is stored and used. The
    history's start moves in blocks of 20 turns, so a long conversation
    waits for one call about every 20 turns and reads the stored summary
    in between.

Dependencies:
    - motet.core.conversations.earlier_summary: the row, prompt, answer and message
    - motet.core.conversations.transcript_replay: the left-out turns, rendered as the history renders them
    - motet.core.memory.policy: the organization's extraction model and its month's budget
    - motet.core.commands.builtin.memory_extraction: ``model_caller`` (``core.model_inference``, spend recorded)

Usage:
    state = EarlierTurnsSummaryProvider().apply(state, data=data, motet=motet, logger=logger)
    summary, info = summarize_earlier_turns(motet, "c1", earlier=39)   # info["outcome"]: current, refreshed, ...

Notes:
    - Outcomes (``context_info["earlier_summary"]["outcome"]``): ``current``
      (the stored summary reaches the newest left-out turn), ``refreshed``,
      ``partial`` (``CALLS_A_TURN`` calls did not reach it; the next turn
      goes on), ``budget`` (the month's extraction budget is spent),
      ``retry_later`` (a refresh failed less than ``REFRESH_RETRY_SECONDS``
      ago), ``model_failed`` and ``malformed`` (the stored summary, if any,
      is used, and the failure's time is stored), ``error`` (anything else
      raised: logged, and the turn goes on with the line only).
    - The summary sits outside the history size: it is added after the
      budget, held to its sections' limits, and counted in ``token_count``
      but not ``history_tokens``.
    - The summary is the conversation's working context, not memory: the
      organization's memory switches and a conversation's "don't remember
      this chat" do not turn it off. The call is billed to the organization
      and counted in the month's extraction spend.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, Optional, Tuple

import structlog

from .token_budget import EARLIER_TURNS_SOURCE, approx_tokens
from .types import ContextPipelineState

logger = structlog.get_logger(__name__)

#: Summary calls one turn makes at most (a refresh of 20 turns is one).
CALLS_A_TURN = 2
#: After a failed refresh, turns use the stored summary without calling for this long.
REFRESH_RETRY_SECONDS = 600


def _policy(motet: Any) -> Any:
    from motet.core.memory.manager import MemoryManager
    from motet.core.memory.policy import resolve_memory_policy

    return resolve_memory_policy(motet.tenant_id, project_id=motet.project_id,
                                 agent_id=MemoryManager._extract_agent_id(motet))


def summarize_earlier_turns(motet: Any, conversation_id: str, earlier: int, *,
                            call_model: Optional[Callable[..., Tuple[str, Optional[str], Optional[float]]]] = None,
                            now: Optional[float] = None) -> Tuple[Optional[Any], Dict[str, Any]]:
    """The summary of turns 1 to ``earlier`` (refreshed and stored first when the stored one stops short), and a report.

    ``call_model`` replaces the extraction model (tests, evaluation). The
    report holds ``outcome``, ``covers_through`` and ``model_calls``.
    """
    from motet.core.conversations.earlier_summary import (
        SUMMARY_MAX_TOKENS, SUMMARY_SCHEMA, EarlierSummary, parse_sections, summary_request, turn_chunks,
    )
    from motet.core.conversations.transcript_replay import get_conversation_turns_between
    from motet.core.types import OutputContract

    now = time.time() if now is None else now
    memory = motet.memory
    stored = memory.earlier_turns_summary(conversation_id, motet_context=motet)
    covered = stored.covers_through if stored is not None else 0

    def report(outcome: str, summary: Optional[Any], calls: int = 0) -> Tuple[Optional[Any], Dict[str, Any]]:
        through = summary.covers_through if summary is not None else 0
        return summary, {"outcome": outcome, "covers_through": through, "model_calls": calls}

    if covered >= earlier:
        return report("current", stored)
    failed_at = stored.refresh_failed_at if stored is not None else None
    if failed_at is not None and now - failed_at < REFRESH_RETRY_SECONDS:
        return report("retry_later", stored)
    from motet.core.memory.policy import budget_left

    policy = _policy(motet)
    if not budget_left(str(motet.tenant_id), policy):
        logger.warning("earlier_turns_summary_budget_spent", conversation_id=conversation_id,
                       tenant_id=motet.tenant_id, limit=policy.extraction_budget_usd_month)
        return report("budget", stored)
    if call_model is None:
        from motet.core.commands.builtin.memory_extraction import model_caller

        call_model = model_caller(motet, policy, max_tokens=SUMMARY_MAX_TOKENS)
    turns = get_conversation_turns_between(motet, conversation_id, covered + 1, earlier)
    chunks = turn_chunks([msg for _at, msg in turns])
    summary = stored
    calls = 0
    for first, last, text in chunks[:CALLS_A_TURN]:
        if not text:
            summary = EarlierSummary(covers_through=last, sections=summary.sections if summary else {})
            continue
        calls += 1
        try:
            content, finish_reason, _cost = call_model(
                summary_request(summary, (first, last, text)),
                OutputContract(format="json", json_schema=SUMMARY_SCHEMA, strict=True))
            sections = parse_sections(content, finish_reason)
        except Exception as exc:
            outcome = "malformed" if isinstance(exc, ValueError) else "model_failed"
            logger.warning("earlier_turns_summary_refresh_failed", outcome=outcome, error=str(exc),
                           error_type=type(exc).__name__, conversation_id=conversation_id,
                           tenant_id=motet.tenant_id, first=first, last=last)
            failed = EarlierSummary(covers_through=summary.covers_through if summary else 0,
                                    sections=summary.sections if summary else {}, refresh_failed_at=now)
            memory.store_earlier_turns_summary(conversation_id, failed, motet_context=motet)
            return report(outcome, summary if summary is not None and summary.has_text() else None, calls)
        summary = EarlierSummary(covers_through=last, sections=sections)
    finished = len(chunks) <= CALLS_A_TURN
    if finished:
        # Turns with no row (a sequence reserved, never written) are covered too.
        summary = EarlierSummary(covers_through=earlier, sections=summary.sections if summary else {})
    assert summary is not None
    memory.store_earlier_turns_summary(conversation_id, summary, motet_context=motet)
    return report("refreshed" if finished else "partial", summary, calls)


class EarlierTurnsSummaryProvider:
    """Put the summary of the turns left out before the earlier-turns line."""

    name = "earlier_turns_summary"

    def apply(self, state: ContextPipelineState, *, data: Any, motet: Any, logger: Any) -> ContextPipelineState:
        from motet.core.conversations.earlier_summary import summary_message

        earlier = int(state.context_info.get("earlier_turns") or 0)
        conversation_id = getattr(motet, "conversation_id", None)
        if earlier <= 0 or not conversation_id:
            return state
        t0 = time.perf_counter()
        try:
            summary, info = summarize_earlier_turns(motet, str(conversation_id), earlier)
        except Exception as exc:
            logger.warning("earlier_turns_summary_failed", conversation_id=conversation_id,
                           tenant_id=getattr(motet, "tenant_id", None), earlier_turns=earlier, error=str(exc),
                           error_type=type(exc).__name__, exc_info=True)
            summary, info = None, {"outcome": "error", "covers_through": 0, "model_calls": 0}
        if summary is not None and summary.has_text():
            at = next((i for i, msg in enumerate(state.messages)
                       if (getattr(msg, "metadata", None) or {}).get("source") == EARLIER_TURNS_SOURCE), None)
            if at is not None:
                state.messages.insert(at, summary_message(summary))
                info["inserted"] = True
        seconds = round(time.perf_counter() - t0, 3)
        state.context_info["earlier_summary"] = info
        state.context_info["token_count"] = approx_tokens(state.messages)
        state.timings["earlier_summary_s"] = seconds
        logger.info("earlier_turns_summary", conversation_id=conversation_id,
                    tenant_id=getattr(motet, "tenant_id", None), earlier_turns=earlier, seconds=seconds, **info)
        return state


__all__ = ["CALLS_A_TURN", "EarlierTurnsSummaryProvider", "REFRESH_RETRY_SECONDS", "summarize_earlier_turns"]
