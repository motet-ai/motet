"""
Motet - Agentic Loop Driver

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    In-process driver for the agentic ReAct loop. ``agentic_loop`` is
    one iteration of glue (model call, tools, observation) and is **not** a
    queued worker command. ``run_agentic_loop`` calls that body on the current worker
    until a terminal result. Model inference, tool execution, and workflows
    remain distributed via ``motet.do``.

    Iterations are strictly serial, so dispatching each round as its own command
    did not overlap work; it copied conversation history through the result
    backend and parked an extra greenlet. Task-flow grouping is stream events
    plus ``agentic_loop_iteration`` stamped on child command metadata
    (model/tools/workflows), not a command node per round.

    Cancel: honor still gates every child ``motet.do``. Loop-head
    ``is_cancelled`` lives in Turn Runtime. This driver also
    materializes loop intents (handback / nested workflow / budget stop) so
    checkpoint writes stay in ``orchestration/turn/runtime``.

    A turn that holds its conversation's inbox reads it at the head of each
    iteration, after the latest tool results, and once more when the loop
    ends: messages that arrived before the end are answered by another
    iteration, inside the loop's own limits, instead of ending the turn.

    Suspend is a normal terminal result (``suspended: True``).
    Callers that run a whole turn use ``runtime.start`` (this driver is the
    loop body behind that call).

Dependencies:
    - AgenticLoopData: in-process continuation payload
    - agentic_loop: one iteration (same MotetContext as the parent agent)
    - turn.runtime: loop-head cancel + intent materialize
    - turn.turn_inbox: the messages people send while the loop runs
    - structlog: driver / error logs

Usage:
    from motet.core.reasoning.react.loop_driver import run_agentic_loop

    return run_agentic_loop(motet, loop_data)

Notes:
    - Not a MotetContext primitive. Only the agentic loop uses this driver.
    - Continuation is an in-memory ``AgenticLoopData`` (no extra worker hop).
    - ``stamp_agentic_loop_iteration`` writes the 1-based round onto
      ``motet.metadata`` so child ``motet.do`` inherits it for cmd:meta.
    - Rebinds MotetContext at the start of each iteration, then restores the
      prior MotetContext (or clears it) when the driver returns.
    - ``agentic_loop`` must not import this module at module scope (cycle).
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, NamedTuple, Optional, Sequence

import structlog

from motet.core.commands.distributed_types import (
    AGENTIC_LOOP_ITERATION_META_KEY,
    parse_agentic_loop_iteration,
)
from motet.core.conversations.transcript_replay import TEXT_BEFORE_TOOLS_KEY, stamp_text_before_tools
from motet.core.types import INBOX_METADATA_KEY, Message

from .agentic_loop_data import AgenticLoopData

logger = structlog.get_logger(__name__)

AGENTIC_LOOP_CONTINUE_KEY = "__agentic_loop_continue__"


def stamp_agentic_loop_iteration(motet: Any, iteration: int) -> None:
    """Copy the current loop round onto ``motet.metadata`` so child ``motet.do`` inherits it."""
    n = parse_agentic_loop_iteration(iteration)
    if n is None:
        return
    meta = getattr(motet, "metadata", None)
    if meta is None:
        return
    try:
        meta[AGENTIC_LOOP_ITERATION_META_KEY] = n
    except Exception:
        logger.warning(
            "agentic_loop_iteration_stamp_failed",
            iteration=n,
            exc_info=True,
        )


def agentic_loop_continue(next_data: AgenticLoopData) -> Dict[str, Any]:
    """Ask the driver to run another in-process iteration with ``next_data``."""
    return {AGENTIC_LOOP_CONTINUE_KEY: next_data}


def is_agentic_loop_continue(result: Any) -> bool:
    return isinstance(result, dict) and AGENTIC_LOOP_CONTINUE_KEY in result


def _next_loop_data(result: Dict[str, Any]) -> AgenticLoopData:
    payload = result.get(AGENTIC_LOOP_CONTINUE_KEY)
    if isinstance(payload, AgenticLoopData):
        return payload
    if isinstance(payload, dict):
        return AgenticLoopData.model_validate(payload)
    raise ValueError(
        "agentic_loop continuation payload must be AgenticLoopData or a dict "
        f"(got {type(payload).__name__})"
    )


def _attach_loop_cache(result: Dict[str, Any], data: AgenticLoopData) -> Dict[str, Any]:
    """Surface the loop's snapshot cache on the terminal payload.

    ``core.spawn_agents`` reads these so the parent can inherit child
    ``http_get`` / ``http_get_browser`` / ``web_search`` freshness. Rail
    stops return empty ``tool_results``, so the cache cannot be rebuilt
    from the last batch alone.
    """
    payload = dict(result)
    payload["observation_cache"] = dict(getattr(data, "observation_cache", None) or {})
    payload["executed_signatures"] = list(getattr(data, "executed_signatures", None) or [])
    return payload


def _calls_have_results(history: Any) -> bool:
    """False while the last model reply's tool calls wait for their results: a user message may not come between."""
    last = history[-1] if history else None
    return not (getattr(last, "role", None) == "assistant" and getattr(last, "tool_calls_canonical", None))


def _read_inbox(motet: Any, inbox: Any, current: AgenticLoopData) -> None:
    """Append the messages people sent since the last read, after the latest tool results."""
    from motet.core.orchestration.turn.background_work import take_in_results

    if current.prefilled_tool_calls or not _calls_have_results(current.conversation_history):
        return
    messages = inbox.take()
    if messages:
        current.conversation_history.extend(messages)
        for message in messages:
            about = (message.metadata or {}).get(INBOX_METADATA_KEY) or {}
            for cid in about.get("mentions") or []:  # a mention sent mid-turn counts as one that started it
                current.mentions = {**(current.mentions or {}), cid: str(message.content or "")}
        current.stalled_iterations = 0  # new instructions: what came before is no sign of circling
    take_in_results(motet, current, inbox.pop_results())


class _LoopEnd(NamedTuple):
    """What follows when the loop ends: its turn ends with ``result``, or the loop goes on with ``next_step``."""

    result: Dict[str, Any]
    next_step: Optional[AgenticLoopData] = None


def _after_the_end(motet: Any, inbox: Any, current: AgenticLoopData, result: Dict[str, Any]) -> _LoopEnd:
    """Close the conversation's inbox behind a loop that ended with ``result``, unless something arrived in time.

    A loop that waits, failed or stopped at a limit does not go on: its messages start the next turn. One whose
    work in the background is not done waits here for its results. When all of that work needs an approval the
    turn suspends. When a call in the background needs a sign-in, the turn ends with its card once the loop has
    replied and nothing else is out.
    """
    from motet.core.orchestration.turn.background_tools import sign_in_end
    from motet.core.orchestration.turn.background_work import take_in_results

    replied, history = _replied(result), current.conversation_history
    last = history[-1] if history else None
    # A tool's output can be the reply (no model message holds it).
    reply = last if last is not None and last.role == "assistant" else Message(
        role="assistant", content=str(result.get("final_response") or ""))
    # A loop at its last step still has to read what it started: it waits for all of it and gets one step more.
    at_end = current.remaining_iterations <= 1 and bool(inbox.open_work())
    late = inbox.close(reopen=replied and (current.remaining_iterations > 1 or at_end), reply=reply,
                       last=current.remaining_iterations <= 2)
    if inbox.approvals:
        _end_history_with(history, reply)
        inbox.keep_reply(reply, at=time.time())
        _move_text_to(reply, current)
        return _LoopEnd(_suspend_for_approvals(motet, inbox, current, result))
    if late:
        _move_text_to(reply, current)  # the inbox kept the reply when it gave the loop more to read
        _end_history_with(history, reply)
        history.extend(late)
        results = inbox.pop_results()
        take_in_results(motet, current, results)
        if not _only_sign_ins_came(inbox, current, late, results):
            return _LoopEnd(result, next_step=_one_more_step(current))
        inbox.close(reopen=False)
        return _LoopEnd(sign_in_end(motet, current))
    if replied and current.sign_in is not None:
        if reply is last:
            inbox.keep_reply(reply, at=time.time())  # the person saw it: the card follows it
            _move_text_to(reply, current)
        return _LoopEnd(sign_in_end(motet, current))
    return _LoopEnd(result)


def _move_text_to(reply: Message, current: AgenticLoopData) -> None:
    """A reply the turn's row keeps takes the text written before it, so it reads back in its place."""
    if INBOX_METADATA_KEY in (reply.metadata or {}) and current.text_before_tools:
        reply.metadata = {**reply.metadata, TEXT_BEFORE_TOOLS_KEY: current.text_before_tools}
        current.text_before_tools = []


def _stamp_text(motet: Any, current: AgenticLoopData, result: Dict[str, Any]) -> None:
    """What the turn's last reply reads back with, on the command for the transcript to store."""
    texts = list(current.text_before_tools)
    if texts and texts[-1] == str(result.get("final_response") or "").strip():
        texts.pop()  # a loop that stopped at a limit can reply with that same text
    stamp_text_before_tools(motet.metadata, texts)


def _replied(result: Dict[str, Any]) -> bool:
    """The loop ended with a reply: it does not wait, and did not fail or stop at a limit."""
    from .agentic_loop import RAIL_FINALIZE_REASONS

    reason = str(result.get("stop_reason") or "")
    return not (result.get("suspended") or reason in RAIL_FINALIZE_REASONS
                or reason in ("error", "auth_required", "suspended", "cancelled"))


def _end_history_with(history: List[Message], reply: Message) -> None:
    """The reply is the history's last message, once; one without text is not kept."""
    if history and history[-1] is reply:
        history.pop()
    if str(reply.content or "").strip():
        history.append(reply)


def _only_sign_ins_came(inbox: Any, current: AgenticLoopData, late: Sequence[Message],
                        results: Sequence[Dict[str, Any]]) -> bool:
    """All that came is that calls need a sign-in, and nothing else is out: there is nothing left to reply to."""
    return (current.sign_in is not None and inbox.work_left == 0 and len(late) == len(results)
            and all(r["meta"].get("sign_in") for r in results))


def _suspend_for_approvals(motet: Any, inbox: Any, current: AgenticLoopData, result: Dict[str, Any]) -> Dict[str, Any]:
    """The turn's end while all it started in the background waits for an approval."""
    from motet.core.orchestration.turn.runtime import materialize_intent

    from .loop_intents import INTENT_BACKGROUND_WAIT, turn_intent

    return materialize_intent(motet, current, turn_intent(
        INTENT_BACKGROUND_WAIT, waiting=inbox.approvals, iterations_used=result.get("iterations_used")))


def _one_more_step(current: AgenticLoopData) -> AgenticLoopData:
    """The loop's next step, after it had ended; there is always one."""
    from .loop_state_snapshot import LoopStateSnapshot

    return LoopStateSnapshot.from_loop_data(
        current, remaining_iterations=max(current.remaining_iterations - 1, 1), stalled_iterations=0,
    ).to_loop_data(conversation_history=current.conversation_history, stream_key=current.stream_key,
                   text_shown=current.text_shown)


def _loop_bound(data: AgenticLoopData) -> int:
    remaining = int(getattr(data, "remaining_iterations", 0) or 0)
    maximum = int(getattr(data, "max_iterations", 0) or 0)
    return max(remaining, maximum, 1) + 2


def run_agentic_loop(motet: Any, data: AgenticLoopData) -> Dict[str, Any]:
    """Run ``agentic_loop`` in-process until a terminal result (or continue bound).

    Each call is one iteration on this worker. Model/tool/workflow children are
    still ``motet.do``. Suspend, budget stop, stall, and errors are terminal.
    Handback / budget-continue checkpoint writes go through Turn Runtime.
    """
    from motet.core.commands.context import (
        _clear_motet_context,
        _set_motet_context,
        get_motet_context,
    )
    from motet.core.commands.response_models import CommandExecutionError
    from motet.core.orchestration.turn.runtime import (
        materialize_intent,
        raise_if_turn_cancelled,
    )
    from motet.core.orchestration.turn.turn_inbox import turn_inbox
    from motet.core.reasoning.react.loop_intents import is_turn_intent

    from .agentic_loop import agentic_loop

    try:
        previous_motet = get_motet_context()
    except RuntimeError:
        previous_motet = None
    _set_motet_context(motet)
    inbox = turn_inbox(motet)
    try:
        current = data
        bound = _loop_bound(current)
        for step in range(bound):
            # Rebind each round: in-process child commands used to clear
            # MotetContext in the decorator finally; even after restore, the
            # driver owns the loop-head context for this iteration.
            _set_motet_context(motet)
            raise_if_turn_cancelled(motet)
            _read_inbox(motet, inbox, current)
            stamp_agentic_loop_iteration(motet, current.current_iteration)
            try:
                result = agentic_loop(current)
            except CommandExecutionError:
                logger.error(
                    "agentic_loop_iteration_failed",
                    step=step,
                    remaining_iterations=getattr(current, "remaining_iterations", None),
                    exc_info=True,
                )
                raise
            except Exception as e:
                logger.error(
                    "agentic_loop_iteration_failed",
                    step=step,
                    remaining_iterations=getattr(current, "remaining_iterations", None),
                    error=str(e),
                    exc_info=True,
                )
                raise

            if is_turn_intent(result):
                result = materialize_intent(motet, current, result)

            if not is_agentic_loop_continue(result):
                if isinstance(result, dict):
                    end = _after_the_end(motet, inbox, current, result)
                    if end.next_step is not None:
                        current = end.next_step
                        continue
                    _stamp_text(motet, current, end.result)
                    inbox.history = current.conversation_history
                    return _attach_loop_cache(end.result, current)
                return {"result": result}

            try:
                current = _next_loop_data(result)
            except Exception as e:
                logger.error(
                    "agentic_loop_continue_invalid",
                    step=step,
                    error=str(e),
                    error_type=type(e).__name__,
                    exc_info=True,
                )
                raise

            logger.info(
                "agentic_loop_continue",
                step=step,
                remaining_iterations=getattr(current, "remaining_iterations", None),
            )

        raise RuntimeError(
            f"agentic_loop driver exceeded safety bound ({bound} iterations)"
        )
    finally:
        if previous_motet is None:
            _clear_motet_context()
        else:
            _set_motet_context(previous_motet)
