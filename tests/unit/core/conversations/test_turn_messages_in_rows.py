"""
Motet - A Turn's Row Holds Every Message of the Turn (unit tests)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    A turn's row stores the message that started it, the messages that joined
    it while it ran (each where the agent read it, between the tool calls)
    and those it never answered. Covers what is picked from the turn's
    messages, the order in the row, replay, the history a client reads, what
    memory extraction takes as the person's words, a support report's turns,
    and how each provider is sent a message that follows tool results.

Dependencies:
    - pytest
    - motet.core.conversations: transcript codec, storage and replay

Usage:
    pytest tests/unit/core/conversations/test_turn_messages_in_rows.py -q
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from motet.core.commands.builtin.memory_extraction import turn_texts
from motet.core.conversations.earlier_summary import turn_chunks
from motet.core.conversations.transcript_codec import build_transcript_items_for_turn, serialize_transcript_items
from motet.core.conversations.transcript_replay import TURN_SEQUENCE_KEY, message_to_history_item, render_transcript_rows
from motet.core.conversations.transcript_storage import turn_delta
from motet.core.conversations.trivial_message import last_user_message
from motet.core.memory.summaries import exchanges, transcript_text
from motet.core.orchestration.turn.turn_inbox import PARENT_NOTE
from motet.core.privacy.support import turns_of
from motet.core.tools.tool_transcripts import ToolInvocation, ToolInvocationStatus
from motet.core.types import INBOX_METADATA_KEY, Message


def joined(text: str, at: float, *, sender: str = "person", answered: bool = True, **metadata: Any) -> Message:
    about: Dict[str, Any] = {"sender": sender, "message_id": f"m-{text}", "sent_at": at, "at": at}
    if not answered:
        about["answered"] = False
    return Message(role="user", content=text, metadata={INBOX_METADATA_KEY: about, **metadata})


def call(name: str, at: float) -> ToolInvocation:
    when = datetime.fromtimestamp(at, tz=timezone.utc)
    return ToolInvocation(tool_call_id=f"call-{name}", tool_name=name, preview_observation="ok",
                          status=ToolInvocationStatus.SUCCESS, started_at=when, completed_at=when)


def row(items: List[Any], sequence: int = 1) -> Any:
    return SimpleNamespace(id=f"row-{sequence}", created_at=float(sequence), metadata={
        "sequence": sequence, "agent_id": "core.default", "root_turn": True, "items": serialize_transcript_items(items)})


def said(messages: List[Message]) -> List[Optional[str]]:
    return [m.content for m in messages]


def test_a_turn_adds_its_own_message_and_those_that_joined_it() -> None:
    interim = Message(role="assistant", content="first reply", metadata={INBOX_METADATA_KEY: {"at": 5.0}})
    before, during = turn_delta([
        Message(role="user", content="old"), Message(role="assistant", content="old reply"),
        joined("left over", 1.0, answered=False), Message(role="user", content="go"),
        Message(role="tool", content="{}", tool_call_id="c"), joined("also this", 4.0), interim, joined("and that", 6.0)])
    assert said(before) == ["left over", "go"]
    assert said(during) == ["also this", "first reply", "and that"]


def test_a_message_an_earlier_row_holds_is_not_stored_again() -> None:
    stopped = joined("too late", 1.0, answered=False, **{TURN_SEQUENCE_KEY: 3})
    before, during = turn_delta([Message(role="user", content="old"), stopped, Message(role="user", content="go")])
    assert said(before) == ["go"] and during == []


def test_the_row_places_each_message_where_the_agent_read_it() -> None:
    items = build_transcript_items_for_turn(
        [Message(role="user", content="go")], [call("a", 10.0), call("b", 20.0)], "done", agent_id="core.default",
        joined=[joined("between", 15.0), joined("after both", 25.0), joined("never read", 30.0, answered=False)])
    messages = [m for _, m in render_transcript_rows(SimpleNamespace(), "c", [row(items)])]
    assert [(m.role, m.name if m.role == "tool" else m.content) for m in messages] == [
        ("user", "go"), ("assistant", ""), ("tool", "a"), ("user", "between"), ("assistant", ""), ("tool", "b"),
        ("user", "after both"), ("assistant", "done"), ("user", "never read")]


def test_two_equal_messages_in_one_turn_both_replay() -> None:
    items = build_transcript_items_for_turn(
        [Message(role="user", content="go on")], [], "done", agent_id="core.default", joined=[joined("go on", 5.0)])
    assert said([m for _, m in render_transcript_rows(SimpleNamespace(), "c", [row(items)])]) == ["go on", "go on", "done"]


def test_the_history_a_client_reads_marks_the_message() -> None:
    item = message_to_history_item(joined("late", 7.0, answered=False), 1.0)
    assert item is not None
    assert item["inbox"] == {"sender": "person", "message_id": "m-late", "sent_at": 7.0, "answered": False}
    plain = message_to_history_item(Message(role="user", content="go"), 1.0)
    assert plain is not None and "inbox" not in plain
    turns = turns_of([plain, item, {"role": "assistant", "content": "done"}])
    assert len(turns) == 1 and len(turns[0].items) == 3


def test_memory_reads_the_persons_words_only() -> None:
    texts, context = turn_texts([
        Message(role="user", content="old"), Message(role="assistant", content="old reply"),
        Message(role="user", content="go"), Message(role="assistant", content="", metadata={}),
        joined("I moved to Porto", 4.0), joined("from an agent", 5.0, sender="agent")])
    assert texts == ["go", "I moved to Porto"] and context == "old reply"


def test_what_an_agent_sent_is_not_the_persons_in_any_text_written_for_a_model() -> None:
    row_messages = [Message(role="user", content="Compare the plans"), joined("Prices are enough", 4.0, sender="parent"),
                    joined("The result: 12 EUR", 5.0, sender="runtime"), Message(role="assistant", content="done")]
    assert transcript_text(row_messages).splitlines() == [
        "User: Compare the plans", "Another agent: Prices are enough", "Another agent: The result: 12 EUR",
        "Assistant: done"]
    told = [m.model_copy(update={"metadata": {**(m.metadata or {}), TURN_SEQUENCE_KEY: 1}}) for m in row_messages]
    assert "Another agent: Prices are enough" in turn_chunks(told)[0][2]
    assert len(exchanges([(float(at), m) for at, m in enumerate(row_messages)])) == 1
    assert last_user_message(row_messages) is row_messages[0]


def test_a_client_reads_the_agents_message_without_its_label_and_no_result() -> None:
    told = message_to_history_item(joined(f"{PARENT_NOTE}\nPrices are enough", 4.0, sender="parent"), 1.0)
    assert told is not None and told["content"] == "Prices are enough" and told["inbox"]["sender"] == "parent"
    assert message_to_history_item(joined("The result", 5.0, sender="runtime"), 1.0) is None
