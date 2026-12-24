"""
Motet - A Message After Tool Results Reaches Every Provider (unit tests)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    A message a person sends while the agent works stands after the latest
    tool results. Each provider's formatter must keep the results right after
    the calls they answer and send the message after them, and the prompt's
    cached prefix must stay on the message that started the turn.

Dependencies:
    - pytest
    - motet.core.models.adapters.providers: the message formatters

Usage:
    pytest tests/unit/core/models/adapters/test_message_after_tool_results.py -q
"""

from __future__ import annotations

import json
from typing import Any, Callable, List

import pytest

from motet.core.models.adapters.prompt_caching import move_turn_notes_into_user_message, turn_message_index
from motet.core.models.adapters.providers import (
    anthropic_messages, deepseek_chat_completions, gemini_generate_content, moonshot_chat_completions,
    openai_chat_completions, openai_responses,
)
from motet.core.orchestration.context.token_budget import _turns
from motet.core.types import INBOX_METADATA_KEY, Message, ToolCallRequest

STEER = "use the blue one instead"


def turn() -> List[Message]:
    return [
        Message(role="system", content="You are an agent."),
        Message(role="user", content="buy a boat"),
        Message(role="assistant", content="", tool_calls_canonical=[
            ToolCallRequest(call_id="call_1", tool_name="search", arguments_json="{}"),
            ToolCallRequest(call_id="call_2", tool_name="price", arguments_json="{}")]),
        Message(role="tool", content="RESULT-1", tool_call_id="call_1", name="search"),
        Message(role="tool", content="RESULT-2", tool_call_id="call_2", name="price"),
        Message(role="user", content=STEER,
                metadata={INBOX_METADATA_KEY: {"sender": "person", "message_id": "m1", "at": 5.0}}),
    ]


def _gemini_contents(messages: List[Message]) -> List[Any]:
    pytest.importorskip("google.genai", reason="the Gemini SDK is installed in worker images, not the test image")
    contents = gemini_generate_content._format_gemini_contents(messages=messages, request_context=None)[1]
    return [c.model_dump(mode="json", exclude_none=True) for c in contents]


FORMATTERS: List[Any] = [
    pytest.param(lambda m: anthropic_messages._format_messages_for_anthropic(
        messages=m, request_context=None, enable_prompt_caching=True)[1], id="anthropic"),
    pytest.param(_gemini_contents, id="gemini"),
    pytest.param(lambda m: openai_chat_completions._format_messages_for_openai(
        m, model_name="gpt-5", request_context=None), id="openai-chat"),
    pytest.param(lambda m: openai_responses._format_messages_for_openai(
        messages=m, model_name="gpt-5", request_context=None), id="openai-responses"),
    pytest.param(lambda m: deepseek_chat_completions._format_messages_for_deepseek(
        m, model_name="deepseek-chat", request_context=None), id="deepseek"),
    pytest.param(lambda m: moonshot_chat_completions._format_messages_for_moonshot(
        m, model_name="kimi-k2", request_context=None), id="moonshot"),
]


@pytest.mark.parametrize("render", FORMATTERS)
def test_the_message_follows_the_results_it_came_after(render: Callable[[List[Message]], List[Any]]) -> None:
    sent = [json.dumps(item, default=str) for item in render(turn())]
    text = "\n".join(sent)
    places = [text.index(part) for part in ("buy a boat", "RESULT-1", "RESULT-2", STEER)]
    assert places == sorted(places)
    assert text.count(STEER) == 1
    # Nothing stands between the calls and their results.
    call_at = max(i for i, item in enumerate(sent) if '"price"' in item and "RESULT-2" not in item)
    result_at = min(i for i, item in enumerate(sent) if "RESULT-1" in item)
    assert result_at == call_at + 1


def test_the_cached_prefix_stays_on_the_message_that_started_the_turn() -> None:
    messages = turn()
    assert turn_message_index(messages) == 1
    note = Message(role="system", content="It is Monday.", metadata={"cache_volatile": True})
    moved = move_turn_notes_into_user_message([messages[0], note, *messages[1:]])
    assert moved[1].content == "It is Monday.\n\n<user_message>\nbuy a boat\n</user_message>"
    assert moved[-1].content == STEER


def test_a_joined_message_does_not_start_a_turn_of_its_own() -> None:
    old = [Message(role="user", content="hi"), Message(role="assistant", content="hello")]
    assert [len(t) for t in _turns([*old, *turn()[1:]])] == [2, 5]
