"""
Motet - A reply written in several steps is streamed in paragraphs

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    An agent can write text, use a tool and write again, each part by its own
    model call on one stream. A client appends every ``token`` frame, so the
    later part must start with a blank line or the sentences run together.
    Covers the streamed tokens of one model call, and the loop telling the
    next call that the reply already shows text.

Dependencies:
    - motet.core.commands.builtin.model: ``_handle_stream_event``
    - motet.core.reasoning.react.agentic_loop: the loop's step and its write-up call

Usage:
    pytest tests/unit/core/test_reply_step_paragraphs.py
"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from motet.core.commands.builtin.model import StreamEventResult, _handle_stream_event
from motet.core.conversations.transcript_replay import message_to_history_item, text_before_tools_metadata
from motet.core.reasoning.react.agentic_loop import agentic_loop
from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData
from motet.core.reasoning.react.loop_driver import run_agentic_loop
from motet.core.reasoning.react.loop_state_snapshot import LoopStateSnapshot
from motet.core.types import INBOX_METADATA_KEY, Message, TextDeltaEvent

STREAM = "task:t1:response"
# The package exports the function under the module's name.
loop = sys.modules[agentic_loop.__module__]


def _stream(parts: List[str], *, new_paragraph: bool) -> tuple[str, StreamEventResult]:
    """What a client would show for one model call's text, and the call's state after it."""
    motet = MagicMock()
    state = StreamEventResult(new_paragraph=new_paragraph)
    for text in parts:
        state = _handle_stream_event(ev=TextDeltaEvent(text=text), motet=motet, usage_data={}, state=state,
                                     allow_citations=True, error_label="Anthropic", stream_key=STREAM)
    return "".join(call.args[0] for call in motet.stream_token.call_args_list), state


@pytest.mark.parametrize("parts", [["Here are ", "3 files."], ["\n\nHere are ", "3 files."],
                                   ["\n", " ", "Here are ", "3 files."]])
def test_text_after_earlier_text_starts_one_new_paragraph(parts: List[str]) -> None:
    shown, state = _stream(parts, new_paragraph=True)

    assert shown == "\n\nHere are 3 files."
    # The stored reply is the model's own text.
    assert state.final_content == "".join(parts)


def test_a_replys_first_text_is_streamed_as_written() -> None:
    shown, state = _stream(["Here are ", "3 files."], new_paragraph=False)
    assert shown == state.final_content == "Here are 3 files."


def test_a_call_that_writes_no_text_shows_nothing() -> None:
    assert _stream(["\n"], new_paragraph=True)[0] == ""


def _answer(text: str, *, tool: bool) -> Dict[str, Any]:
    calls = [{"call_id": "c1", "tool_name": "core.current_time", "arguments_json": "{}"}] if tool else []
    return {"final_content": text, "tool_calls_canonical": calls, "finish_reason": "tool_calls" if tool else "stop"}


def _asked(answers: List[Dict[str, Any]], metadata: Optional[Dict[str, Any]] = None) -> List[bool]:
    """Run the loop over the model's ``answers``; ``new_paragraph`` of each model call, in order."""
    asked: List[bool] = []

    def do(_command: Any, data: Any = None, **_kwargs: Any) -> Dict[str, Any]:
        asked.append(data.new_paragraph)
        return answers[len(asked) - 1]

    motet = MagicMock(tenant_id="t", principal_id="p", project_id="default", task_id="t1", command_id="cmd",
                      conversation_id="c", distributed_context=None,
                      metadata={} if metadata is None else metadata, do=do)
    data = AgenticLoopData(input="list files", conversation_history=[Message(role="user", content="list files")],
                           tools=[], max_iterations=5, remaining_iterations=5, stream_key=STREAM)

    ran = SimpleNamespace(auth_response=None, early_return=None, tool_results=[])
    with patch.object(loop, "execute_tools_and_append_results", return_value=ran), \
            patch.object(loop, "maybe_fast_path_return", return_value=None):
        run_agentic_loop(motet, data)
    return asked


def test_the_loop_starts_a_paragraph_only_after_text_was_shown() -> None:
    assert _asked([_answer("I'll look.", tool=True), _answer("", tool=True), _answer("Done.", tool=False)]) == [
        False, True, True]
    assert _asked([_answer("", tool=True), _answer("Done.", tool=False)]) == [False, False]


def test_the_saved_reply_reads_back_with_the_text_written_before_its_tool_calls() -> None:
    metadata: Dict[str, Any] = {}
    _asked([_answer("I'll look.", tool=True), _answer("", tool=True), _answer("Done.", tool=False)], metadata)

    reply = Message(role="assistant", content="Done.", metadata=text_before_tools_metadata(metadata))

    assert message_to_history_item(reply, "")["content"] == "I'll look.\n\nDone."
    # The model is sent the reply as it wrote it.
    assert reply.content == "Done."


def test_a_reply_with_no_text_before_its_tool_calls_carries_none() -> None:
    metadata: Dict[str, Any] = {}
    _asked([_answer("", tool=True), _answer("Done.", tool=False)], metadata)

    assert text_before_tools_metadata(metadata) == {}


def test_the_text_before_a_tool_call_survives_a_suspension() -> None:
    data = AgenticLoopData(input="go", conversation_history=[], tools=[], max_iterations=5, remaining_iterations=4,
                           stream_key=STREAM, text_before_tools=["I'll look."])

    resumed = LoopStateSnapshot.from_loop_data(data).to_loop_data(conversation_history=[], stream_key=STREAM)

    assert resumed.text_before_tools == ["I'll look."]


def test_a_reply_kept_mid_turn_takes_the_text_written_before_it() -> None:
    """A message that arrives as the loop replies splits the turn: each reply keeps its own earlier text."""
    kept: List[Message] = []

    def close(*, reply: Message, **_kwargs: Any) -> List[Message]:
        if kept:
            return []
        reply.metadata = {INBOX_METADATA_KEY: {"at": 1.0}}  # as the inbox marks a reply it keeps
        kept.append(reply)
        return [Message(role="user", content="and the date?", metadata={INBOX_METADATA_KEY: {"at": 2.0}})]

    inbox = MagicMock(approvals={}, work_left=0, close=close)
    inbox.take.return_value, inbox.open_work.return_value, inbox.pop_results.return_value = [], [], []
    metadata: Dict[str, Any] = {}

    with patch("motet.core.orchestration.turn.turn_inbox.turn_inbox", return_value=inbox):
        _asked([_answer("I'll look.", tool=True), _answer("Noon.", tool=False),
                _answer("Checking again.", tool=True), _answer("Tuesday.", tool=False)], metadata)

    assert message_to_history_item(kept[0], "")["content"] == "I'll look.\n\nNoon."
    assert text_before_tools_metadata(metadata) == {"text_before_tools": ["Checking again."]}
