"""
Motet - Stopped Turn

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Keeps the exchange of a turn the person stopped. Stop cancels the
    turn's task, and every command the turn sends after that is refused,
    ``core.finalize_turn`` among them, so a stopped turn would store
    nothing. ``agent_turn`` arms a ``StopSave`` once it knows the
    conversation's history and the transcript's sequence; when the turn
    ends in any exception while its task is cancelled, the save stores the
    person's message and the reply as far as it had streamed, inline on
    this worker (``store_turn_transcript``, no command), with
    ``metadata["stopped"]`` on the assistant message and the tool calls
    that finished before the stop. No memory work runs for it: no facts,
    no summary, no conversation search index.

    The reply is what the person saw: each model call's text from the
    turn's response stream, in order, a blank line between calls
    (``streamed_reply``). A call's ``stream_complete`` frame carries its
    whole text, the part written before a stop included; a call that has
    not written it yet is read from its ``token`` frames. A sub-agent's
    frames (they carry ``parent_agent_id``) are left out.

Dependencies:
    - motet.core.distributed.task_control: whether the turn's task is cancelled
    - motet.core.security.envelope_decode_helpers: the stream's encrypted frames
    - motet.core.conversations.transcript_storage: the exchange's transcript row
    - motet.core.commands.context.helpers: ``rows_written_inline`` (no journaled write in a resumed body)
    - motet.core.workers.concurrency_primitives: the short wait for a call's last frame

Usage:
    from motet.core.orchestration.turn.stopped_turn import StopSave

    stop = StopSave()
    try:
        return _agent_turn(data, stop)        # arms stop with the turn's save
    except Exception:
        stop.save_if_stopped(motet)           # stores the exchange when the task was cancelled
        raise

Notes:
    - The save writes once per turn: a second save of the same exchange
      finds its row (the sequence is the turn's own) and writes nothing,
      and a turn whose finalize already stored its transcript disarms it.
    - A turn's resume after a stop is not dropped: ``claim_resume`` and
      the worker's cancel gate let a root ``core.agent_turn`` resume
      slice run, so its body reaches the save (``RESUMES_AFTER_STOP``).
      The stop ends that body before its last recorded call, so the save
      first ends the journal's replay (``end_replay``): otherwise the
      transcript writer would take the row for one a prior slice wrote.
    - The stream keeps its newest 10,000 frames; a reply longer than
      that keeps its newest part.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

import structlog

logger = structlog.get_logger(__name__)

STOPPED_METADATA_KEY = "stopped"
#: Commands whose resume slice still runs after their task was cancelled, so they can store what they have.
RESUMES_AFTER_STOP = frozenset({"core.agent_turn"})
#: How long the save waits for the cut-off model call's last frame (it closes within half a second of the stop).
LAST_FRAME_WAIT_SECONDS = 1.0
_STREAM_READ_COUNT = 10000


def turn_was_stopped(motet: Any) -> bool:
    """True when the turn's task (or a scope it runs under) was cancelled."""
    from motet.core.distributed.task_control import append_cancel_scope, is_cancelled

    scopes = append_cancel_scope(list(getattr(motet, "cancel_scopes", None) or []),
                                 str(getattr(motet, "task_id", None) or ""))
    if not scopes:
        return False
    return bool(is_cancelled(scopes, tenant_id=getattr(motet, "tenant_id", None)))


def resumes_after_stop(command_type: Any, *, parent_command_id: Any = None) -> bool:
    """True for a root command whose resume runs after a stop to store what it has."""
    return str(command_type or "") in RESUMES_AFTER_STOP and not str(parent_command_id or "").strip()


@dataclass
class _Call:
    tokens: List[str] = field(default_factory=list)
    complete: Optional[str] = None

    def text(self) -> str:
        return self.complete if self.complete is not None else "".join(self.tokens)


def _read_calls(motet: Any) -> Dict[str, _Call]:
    from motet.core.security.envelope_decode_helpers import decode_command_stream_envelope
    from motet.core.utils.redis_decode import stream_field_text

    stream_key = str(getattr(motet, "stream_key", None) or "")
    redis = getattr(motet, "redis", None)
    calls: Dict[str, _Call] = {}
    if not stream_key or redis is None:
        return calls
    for _entry_id, fields in redis.xrange(stream_key, min="-", max="+", count=_STREAM_READ_COUNT) or []:
        event = stream_field_text(fields, "event")
        if event not in ("token", "stream_complete") or stream_field_text(fields, "parent_agent_id"):
            continue
        command_id = stream_field_text(fields, "command_id")
        envelope = stream_field_text(fields, "_envelope")
        if not command_id or not envelope:
            continue
        payload = decode_command_stream_envelope(
            envelope_json=envelope, stream_key=stream_key, event=event,
            task_id=stream_field_text(fields, "task_id") or str(getattr(motet, "task_id", "") or ""),
            command_id=command_id, tenant_id=stream_field_text(fields, "tenant_id"),
            project_id=stream_field_text(fields, "project_id") or "default",
        )
        call = calls.setdefault(command_id, _Call())
        if event == "token":
            text = payload.get("data")
            if isinstance(text, str):
                call.tokens.append(text)
        else:
            final = payload.get("final")
            call.complete = final if isinstance(final, str) else "".join(call.tokens)
    return calls


def streamed_reply(motet: Any, *, wait_seconds: float = LAST_FRAME_WAIT_SECONDS) -> str:
    """The reply text the turn's own agent streamed, each model call's text in order."""
    from motet.core.workers.concurrency_primitives import worker_sleep

    deadline = time.monotonic() + max(0.0, wait_seconds)
    calls = _read_calls(motet)
    while calls and any(call.complete is None for call in calls.values()) and time.monotonic() < deadline:
        worker_sleep(0.1)
        calls = _read_calls(motet)
    return "\n\n".join(text for text in (call.text().strip() for call in calls.values()) if text)


def _end_replay(motet: Any) -> None:
    """A resumed body that stops before its last recorded call never resumes again: the save is live, not a replay."""
    state = getattr(motet, "_continuation_state", None)
    journal = state() if callable(state) else None
    if journal is not None and hasattr(journal, "end_replay"):
        journal.end_replay()


class StopSave:
    """The turn's save for a stop; armed by the turn once it can store, run by ``agent_turn``."""

    def __init__(self) -> None:
        self._save: Optional[Callable[[str], None]] = None

    def arm(self, save: Callable[[str], None]) -> None:
        self._save = save

    def disarm(self) -> None:
        """The turn stored its own transcript (finalize ran): a later stop has nothing to add."""
        self._save = None

    @property
    def armed(self) -> bool:
        return self._save is not None

    def save_if_stopped(self, motet: Any) -> bool:
        """Store the stopped exchange when the turn's task was cancelled; never raises."""
        if self._save is None:
            return False
        try:
            if not turn_was_stopped(motet):
                return False
            _end_replay(motet)
            reply = streamed_reply(motet)
            self._save(reply)
        except Exception as exc:
            logger.error("stopped_turn_not_saved", task_id=getattr(motet, "task_id", None),
                         conversation_id=getattr(motet, "conversation_id", None), error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
            return False
        logger.info("stopped_turn_saved", task_id=getattr(motet, "task_id", None),
                    conversation_id=getattr(motet, "conversation_id", None), reply_chars=len(reply))
        return True


def end_stopped_stream(motet: Any, *, next_task_id: Optional[str] = None) -> None:
    """Write a stopped root turn's ``end``: a client that follows the task's stream reads there that it is over."""
    if getattr(getattr(motet, "distributed_context", None), "parent_command_id", None):
        return
    try:
        if not turn_was_stopped(motet):
            return
        _end_replay(motet)
        motet.stream_event("end", content="", stop_reason="cancelled", next_task_id=next_task_id)
    except Exception as exc:
        logger.error("stopped_turn_end_not_written", task_id=getattr(motet, "task_id", None), error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)


def store_stopped_exchange(
    motet: Any,
    *,
    history: List[Any],
    reply: str,
    agent_id: str,
    root_turn: bool,
    root_agent_id: str,
    transcript_sequence: int,
    pending_action_carry: Any,
    assistant_metadata: Dict[str, Any],
    history_sent: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Store the person's message and the stopped reply, inline: no command, so the cancel cannot refuse it."""
    from motet.core.commands.context.helpers import rows_written_inline
    from motet.core.conversations.ownership import authorize_motet_conversation_access
    from motet.core.conversations.transcript_storage import store_turn_transcript

    authorize_motet_conversation_access(motet, bind_if_unclaimed=True)
    # Inline also in a resumed body: the turn never resumes again, and a journaled call would be refused.
    with rows_written_inline():
        result = store_turn_transcript(
            motet, history, reply,
            agent_id=agent_id, root_turn=root_turn, root_agent_id=root_agent_id,
            transcript_sequence=transcript_sequence, pending_action_carry=pending_action_carry,
            assistant_metadata={**assistant_metadata, STOPPED_METADATA_KEY: True},
            history_sent=history_sent, summaries_from_invocations=True,
        )
    if result.get("canonical_transcript_error"):
        raise RuntimeError(f"The stopped turn's transcript was not stored: {result['canonical_transcript_error']}")
    return result


__all__ = [
    "LAST_FRAME_WAIT_SECONDS",
    "RESUMES_AFTER_STOP",
    "STOPPED_METADATA_KEY",
    "StopSave",
    "end_stopped_stream",
    "resumes_after_stop",
    "store_stopped_exchange",
    "streamed_reply",
    "turn_was_stopped",
]
