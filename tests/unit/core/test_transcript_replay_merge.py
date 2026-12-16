"""
Motet - Transcript Replay Merge Unit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-04

Description:
    Unit tests for merge_conversation_history: with stored turns the history
    is the stored history, then the request's system messages and its new
    turn (from after the last assistant message before its last user message). Covers a caller
    that sends only the new message, a client that sends the whole
    conversation back (the OpenAI-compatible facade, which never has the
    agent's tool steps), a repeated message keeping its earlier copy, a
    client's edit, a reply the client started (prefill), and a conversation
    with nothing stored.

Dependencies:
    - pytest: test framework
    - motet.core.conversations.transcript_replay: merge under test
    - motet.core.types.Message: canonical message model
    - motet.interfaces.api.openai_compat: facade translation for the whole-conversation shape

Usage:
    pytest tests/unit/core/test_transcript_replay_merge.py -q

Notes:
    - Nothing is matched by text: the request's earlier turns are dropped by position.
    - Pure function tests; no Redis, memory backend, or worker required.
"""

from __future__ import annotations

from typing import List

from motet.core.conversations.transcript_replay import merge_conversation_history
from motet.core.types import Message, ToolCallRequest


def _stored_with_tool_steps() -> List[Message]:
    call = ToolCallRequest(call_id="call_1", tool_name="core.web_search", arguments_json='{"q": "x"}')
    return [
        Message(role="user", content="hi"),
        Message(role="assistant", content="hello", agent_id="core.default"),
        Message(role="user", content="look it up"),
        Message(role="assistant", content="", tool_calls_canonical=[call], agent_id="core.default"),
        Message(role="tool", content="result", tool_call_id="call_1", name="core.web_search"),
        Message(role="assistant", content="found it", agent_id="core.default"),
    ]


def _shape(messages: List[Message]) -> List[tuple]:
    return [(m.role, m.content) for m in messages]


def test_a_caller_that_sends_the_new_message_gets_the_whole_history_first() -> None:
    stored = _stored_with_tool_steps()
    merged = merge_conversation_history([Message(role="user", content="thanks")], stored)
    assert _shape(merged) == _shape(stored) + [("user", "thanks")]


def test_a_repeated_message_keeps_its_earlier_copy() -> None:
    stored = [Message(role="user", content="status?"), Message(role="assistant", content="GREEN"),
              Message(role="user", content="tell me about tides"), Message(role="assistant", content="Tides ...")]
    merged = merge_conversation_history([Message(role="user", content="status?")], stored)
    assert _shape(merged) == _shape(stored) + [("user", "status?")]
    assert merged[: len(stored)] == stored  # the history's start does not move


def test_a_client_that_sends_the_whole_conversation_is_not_duplicated() -> None:
    stored = _stored_with_tool_steps()
    client = [Message(role="system", content="client prompt"),
              Message(role="user", content="hi"), Message(role="assistant", content="hello"),
              Message(role="user", content="look it up"), Message(role="assistant", content="found it"),
              Message(role="user", content="and now?")]
    merged = merge_conversation_history(client, stored)
    assert _shape(merged) == _shape(stored) + [("system", "client prompt"), ("user", "and now?")]
    assert [m.tool_call_id for m in merged if m.role == "tool"] == ["call_1"]  # the stored tool steps stay


def test_a_clients_edit_of_an_earlier_message_does_not_change_the_history() -> None:
    stored = _stored_with_tool_steps()
    client = [Message(role="user", content="hi (edited)"), Message(role="assistant", content="hello"),
              Message(role="user", content="next")]
    merged = merge_conversation_history(client, stored)
    assert _shape(merged) == _shape(stored) + [("user", "next")]


def test_system_messages_and_the_new_turn_keep_their_order() -> None:
    stored = [Message(role="user", content="q"), Message(role="assistant", content="a")]
    client = [Message(role="system", content="prompt"), Message(role="user", content="q"),
              Message(role="assistant", content="a"), Message(role="system", content="guard"),
              Message(role="user", content="part one"), Message(role="user", content="part two")]
    merged = merge_conversation_history(client, stored)
    assert _shape(merged) == [("user", "q"), ("assistant", "a"), ("system", "prompt"), ("system", "guard"),
                              ("user", "part one"), ("user", "part two")]


def test_a_reply_the_client_started_stays_after_its_question() -> None:
    stored = [Message(role="user", content="q"), Message(role="assistant", content="a")]
    client = [Message(role="user", content="q"), Message(role="assistant", content="a"),
              Message(role="user", content="name a colour"), Message(role="assistant", content="The colour is")]
    merged = merge_conversation_history(client, stored)
    assert _shape(merged) == [("user", "q"), ("assistant", "a"), ("user", "name a colour"),
                              ("assistant", "The colour is")]


def test_a_request_with_no_user_message_adds_only_what_follows_its_last_assistant() -> None:
    stored = [Message(role="user", content="q"), Message(role="assistant", content="a")]
    client = [Message(role="system", content="prompt"), Message(role="assistant", content="a")]
    assert _shape(merge_conversation_history(client, stored)) == [("user", "q"), ("assistant", "a"),
                                                                  ("system", "prompt")]


def test_with_nothing_stored_the_request_is_the_conversation() -> None:
    client = [Message(role="user", content="hi"), Message(role="assistant", content="hello"),
              Message(role="user", content="next")]
    assert merge_conversation_history(client, []) == client


def test_openai_facade_whole_conversation_is_not_duplicated() -> None:
    """End-to-end: facade translation then merge, for a client that resends the conversation."""
    from motet.interfaces.api.openai_compat.translation import messages_to_canonical
    from motet.interfaces.api.openai_compat.wire import ChatCompletionRequest

    request = ChatCompletionRequest(
        model="openai/gpt-4o-mini",
        messages=[
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello back"},
            {"role": "user", "content": "and now?"},
        ],
    )
    caller = messages_to_canonical(request)
    stored = [
        Message(role="user", content="hi"),
        Message(role="assistant", content="hello back", agent_id="core.default"),
    ]

    merged = merge_conversation_history(caller, stored)

    assert _shape(merged) == [("user", "hi"), ("assistant", "hello back"), ("user", "and now?")]
    assert merged[1].agent_id == "core.default"  # the stored copy, with its provenance
