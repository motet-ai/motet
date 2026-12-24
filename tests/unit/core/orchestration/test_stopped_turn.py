"""
Motet - Tests: a turn the person stopped keeps its exchange

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Holds what Stop leaves in the conversation:

      - the reply is rebuilt from the turn's response stream, each model
        call's whole text (``stream_complete``) or its tokens so far, a
        sub-agent's frames left out;
      - the save runs only when the turn's task was cancelled, and a failed
        save is logged, never raised over the turn's own cancel;
      - ``agent_turn`` runs the save when its body ends in an exception
        while stopped, then raises it again;
      - the exchange is stored inline with ``stopped`` on the reply and the
        tool calls that finished, and replays to clients with ``stopped``;
      - only a root agent turn's resume runs after a stop.

Dependencies:
    - motet.core.orchestration.turn.stopped_turn: the save
    - motet.core.conversations.transcript_storage / transcript_replay: storage and replay

Usage:
    pytest tests/unit/core/orchestration/test_stopped_turn.py -q
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple
from unittest.mock import MagicMock, patch

import pytest

from motet.core.orchestration.turn import stopped_turn
from motet.core.orchestration.turn.stopped_turn import StopSave, resumes_after_stop, streamed_reply


class _Stream:
    """A response stream whose frames carry their body as plain JSON in ``_envelope``."""

    def __init__(self) -> None:
        self.entries: List[Tuple[str, Dict[str, str]]] = []

    def add(self, event: str, command_id: str, body: Dict[str, Any], **fields: str) -> None:
        entry = {"event": event, "command_id": command_id, "task_id": "task-1", "tenant_id": "acme",
                 "project_id": "default", "_envelope": json.dumps(body), **fields}
        self.entries.append((f"{len(self.entries)}-0", entry))

    def xrange(self, key: str, min: str = "-", max: str = "+", count: int = 0) -> List[Tuple[str, Dict[str, str]]]:
        return list(self.entries)


@pytest.fixture
def stream(monkeypatch: pytest.MonkeyPatch) -> _Stream:
    monkeypatch.setattr("motet.core.security.envelope_decode_helpers.decode_command_stream_envelope",
                        lambda envelope_json, **_: json.loads(envelope_json))
    return _Stream()


def _motet(stream: _Stream) -> SimpleNamespace:
    return SimpleNamespace(stream_key="acme:task:task-1:response", redis=stream, task_id="task-1",
                           tenant_id="acme", cancel_scopes=["task-1"], conversation_id="conv-1")


def test_the_reply_is_each_model_calls_text_in_order(stream: _Stream) -> None:
    stream.add("token", "call-1", {"data": "Lighthouses "})
    stream.add("token", "call-1", {"data": "guide"})
    stream.add("stream_complete", "call-1", {"final": "Lighthouses guide ships."})
    stream.add("token", "sub-call", {"data": "a sub-agent's words"}, parent_agent_id="core.default")
    stream.add("tool_start", "turn", {"tool": "web_search"})
    stream.add("token", "call-2", {"data": "The first "})
    stream.add("token", "call-2", {"data": "lighthouse"})
    assert streamed_reply(_motet(stream), wait_seconds=0) == "Lighthouses guide ships.\n\nThe first lighthouse"


def test_a_call_cut_short_waits_briefly_for_its_last_frame(stream: _Stream) -> None:
    stream.add("token", "call-1", {"data": "Half a"})
    reads = {"n": 0}
    original = stream.xrange

    def _xrange(*args: Any, **kwargs: Any) -> List[Tuple[str, Dict[str, str]]]:
        reads["n"] += 1
        if reads["n"] == 2:
            stream.add("stream_complete", "call-1", {"final": "Half a sentence"})
        return original(*args, **kwargs)

    stream.xrange = _xrange  # type: ignore[method-assign]
    assert streamed_reply(_motet(stream), wait_seconds=1.0) == "Half a sentence"


def test_nothing_streamed_is_an_empty_reply(stream: _Stream) -> None:
    assert streamed_reply(_motet(stream), wait_seconds=0) == ""


def test_the_save_runs_only_when_the_task_was_stopped(stream: _Stream) -> None:
    stream.add("stream_complete", "call-1", {"final": "partial"})
    save = MagicMock()
    stop = StopSave()
    assert stop.save_if_stopped(_motet(stream)) is False  # not armed: the turn could not store yet
    stop.arm(save)
    with patch.object(stopped_turn, "turn_was_stopped", return_value=False):
        assert stop.save_if_stopped(_motet(stream)) is False
    save.assert_not_called()
    with patch.object(stopped_turn, "turn_was_stopped", return_value=True), \
            patch.object(stopped_turn, "LAST_FRAME_WAIT_SECONDS", 0):
        assert stop.save_if_stopped(_motet(stream)) is True
    save.assert_called_once_with("partial")


def test_the_save_ends_a_resumed_bodys_replay_first(stream: _Stream) -> None:
    """Stopped before its last recorded call, a resumed body is still replaying; the save must be live."""
    from motet.core.commands.continuation import ContinuationJournal

    journal = ContinuationJournal("turn-1", [{"helper": "do"}, {"helper": "do"}, {"helper": "do"}])
    journal.next_index()
    assert journal.replaying is True
    motet = _motet(stream)
    motet._continuation_state = lambda: journal
    seen = {}
    stop = StopSave()
    stop.arm(lambda reply: seen.setdefault("replaying", journal.replaying))
    with patch.object(stopped_turn, "turn_was_stopped", return_value=True), \
            patch.object(stopped_turn, "LAST_FRAME_WAIT_SECONDS", 0):
        assert stop.save_if_stopped(motet) is True
    assert seen == {"replaying": False}


def test_a_disarmed_save_does_nothing(stream: _Stream) -> None:
    save = MagicMock()
    stop = StopSave()
    stop.arm(save)
    stop.disarm()  # finalize stored the turn
    with patch.object(stopped_turn, "turn_was_stopped", return_value=True):
        assert stop.save_if_stopped(_motet(stream)) is False
    save.assert_not_called()


def test_rows_are_written_inline_in_a_resumed_body() -> None:
    """A resumed body journals a row write as a command; the stop save writes it inline (the turn never resumes)."""
    from motet.core.commands.context.helpers import MotetMemoryHelper, rows_written_inline

    motet = MagicMock()
    motet._continuation_state.return_value = object()  # a resumable body's journal
    motet._command = None
    helper = MotetMemoryHelper(motet)
    with patch.object(MotetMemoryHelper, "_manager", return_value=MagicMock()), \
            patch("motet.core.commands.builtin.memory.store_in_scope", return_value={"memory_id": "m1"}) as inline:
        motet.do.return_value = {"memory_id": "j1"}
        assert helper.store_row("row", "conversation_transcript")["memory_id"] == "j1"
        inline.assert_not_called()
        with rows_written_inline():
            assert helper.store_row("row", "conversation_transcript")["memory_id"] == "m1"
    inline.assert_called_once()


def test_a_failed_save_is_logged_not_raised(stream: _Stream) -> None:
    stop = StopSave()
    stop.arm(MagicMock(side_effect=RuntimeError("store down")))
    with patch.object(stopped_turn, "turn_was_stopped", return_value=True), \
            patch.object(stopped_turn.logger, "error") as logged:
        assert stop.save_if_stopped(_motet(stream)) is False
    assert logged.call_args.args[0] == "stopped_turn_not_saved"


def test_turn_was_stopped_reads_the_tasks_scope() -> None:
    motet = SimpleNamespace(cancel_scopes=[], task_id="task-9", tenant_id="acme")
    with patch("motet.core.distributed.task_control.is_cancelled", return_value=True) as probe:
        assert stopped_turn.turn_was_stopped(motet) is True
    assert "task-9" in probe.call_args.args[0]


def test_agent_turn_saves_then_raises_when_its_body_ends_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    turn_module = importlib.import_module("motet.core.orchestration.turn.agent_turn")

    cancelled = RuntimeError("TaskCancelled")
    seen: Dict[str, Any] = {}

    def _body(data: Any, stop: StopSave) -> Dict[str, Any]:
        stop.arm(lambda reply: seen.setdefault("reply", reply))
        raise cancelled

    monkeypatch.setattr(turn_module, "_agent_turn", _body)
    monkeypatch.setattr(turn_module, "get_motet_context", lambda: SimpleNamespace(task_id="t"))
    monkeypatch.setattr(StopSave, "save_if_stopped",
                        lambda self, motet: (self._save("cut off"), True)[1])
    with pytest.raises(RuntimeError) as raised:
        turn_module.agent_turn.__wrapped__(data=SimpleNamespace())
    assert raised.value is cancelled
    assert seen == {"reply": "cut off"}


@pytest.mark.parametrize("stopped,parent", [(True, None), (False, None), (True, "cmd-parent")])
def test_a_stopped_root_turns_stream_says_it_is_over(stream: _Stream, stopped: bool, parent: Any) -> None:
    frames: List[Tuple[str, Dict[str, Any]]] = []
    motet = _motet(stream)
    motet.stream_event = lambda event, **fields: frames.append((event, fields))
    motet.distributed_context = SimpleNamespace(parent_command_id=parent)
    with patch.object(stopped_turn, "turn_was_stopped", return_value=stopped):
        stopped_turn.end_stopped_stream(motet, next_task_id="task-2")
    end = ("end", {"content": "", "stop_reason": "cancelled", "next_task_id": "task-2"})
    assert frames == ([end] if stopped and not parent else [])


def test_only_a_root_agent_turn_resumes_after_a_stop() -> None:
    assert resumes_after_stop("core.agent_turn") is True
    assert resumes_after_stop("core.agent_turn", parent_command_id="parent") is False
    assert resumes_after_stop("core.model_stream") is False


def test_the_stopped_exchange_is_stored_marked_with_its_finished_tool_calls() -> None:
    motet = SimpleNamespace(conversation_id="conv-1")
    with patch("motet.core.conversations.ownership.authorize_motet_conversation_access") as owner, \
            patch("motet.core.conversations.transcript_storage.store_turn_transcript",
                  return_value={"canonical_transcript_stored": True}) as store:
        stopped_turn.store_stopped_exchange(
            motet, history=[{"role": "user", "content": "Write an essay"}], reply="Lighthouses",
            agent_id="core.default", root_turn=True, root_agent_id="core.default", transcript_sequence=7,
            pending_action_carry=None, assistant_metadata={"active_skill_ids": ["s"]},
        )
    owner.assert_called_once()
    kwargs = store.call_args.kwargs
    assert store.call_args.args[2] == "Lighthouses"
    assert kwargs["assistant_metadata"] == {"active_skill_ids": ["s"], "stopped": True}
    assert kwargs["transcript_sequence"] == 7
    assert kwargs["summaries_from_invocations"] is True


def test_a_store_that_failed_is_raised_to_the_save() -> None:
    with patch("motet.core.conversations.ownership.authorize_motet_conversation_access"), \
            patch("motet.core.conversations.transcript_storage.store_turn_transcript",
                  return_value={"canonical_transcript_error": "no memory"}):
        with pytest.raises(RuntimeError, match="no memory"):
            stopped_turn.store_stopped_exchange(
                SimpleNamespace(), history=[], reply="x", agent_id="a", root_turn=True, root_agent_id="a",
                transcript_sequence=1, pending_action_carry=None, assistant_metadata={},
            )


def test_tool_summaries_are_the_calls_that_finished_in_the_order_they_ran() -> None:
    from motet.core.conversations.transcript_storage import invocation_summaries
    from motet.core.tools.tool_transcripts import ToolInvocation, ToolInvocationStatus

    def _inv(name: str, status: ToolInvocationStatus, second: int, preview: str = "") -> ToolInvocation:
        return ToolInvocation(tool_name=name, tool_call_id=f"id-{name}", status=status,
                              started_at=datetime(2026, 12, 15, 10, 0, second, tzinfo=timezone.utc),
                              preview_observation=preview or None)

    rows = invocation_summaries([  # as recalled, not as they ran
        _inv("fetch_page", ToolInvocationStatus.ERROR, 5),
        _inv("write_file", ToolInvocationStatus.STARTED, 9),
        _inv("web_search", ToolInvocationStatus.SUCCESS, 1, "3 results"),
    ])
    assert rows == [
        {"tool_name": "web_search", "status": "success", "preview": "3 results"},
        {"tool_name": "fetch_page", "status": "error"},
    ]


def test_a_stopped_reply_replays_with_stopped() -> None:
    from motet.core.conversations.transcript_replay import message_to_history_item
    from motet.core.types import Message

    stopped = message_to_history_item(Message(role="assistant", content="Lighthouses", metadata={"stopped": True}),
                                      "2026-12-15T00:00:00Z")
    finished = message_to_history_item(Message(role="assistant", content="Done"), "2026-12-15T00:00:00Z")
    assert stopped is not None and stopped["stopped"] is True
    assert finished is not None and "stopped" not in finished
