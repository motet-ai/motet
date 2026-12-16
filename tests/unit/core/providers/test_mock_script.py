"""
Motet - Scripted mock model tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    The ``mock`` provider's ``mock-script`` model: the script line it reads,
    how it finds its place in a turn from the request, the events of a
    tool-asking call and of the last call, its waits, and that the
    ``mock-small`` echo is unchanged beside it.

Dependencies:
    - pytest
    - motet.core.models.adapters.providers.mock / mock_script: the adapter and the script
    - motet.core.models.registry: the model's spec

Usage:
    pytest tests/unit/core/providers/test_mock_script.py -q

Notes:
    - The waits are checked by replacing the module's sleep; no test waits.
"""

from __future__ import annotations

import json
from typing import List

import pytest

from motet.core.models.adapters.providers import mock_script
from motet.core.models.adapters.providers.mock import MockAdapter
from motet.core.models.adapters.providers.mock_script import DEFAULT_ARGS, Script, calls_made, parse_script, script_from_line
from motet.core.models.registry import get_model_spec
from motet.core.types import (
    CanonicalToolSchema,
    LLMRequest,
    Message,
    StopEvent,
    StopReason,
    TextDeltaEvent,
    ToolCallCompleteEvent,
    ToolCallRequest,
    UsageEvent,
)

pytestmark = pytest.mark.unit

SCRIPT = "bench-script: calls=3 tools=2 delay=2 words=40"


def _request(messages: List[Message], model: str = "mock-script") -> LLMRequest:
    tools = [CanonicalToolSchema(name="core__current_time", json_schema={"type": "object"})]
    return LLMRequest(messages=messages, tools=tools, model_settings={"model_name": model})


def _round() -> List[Message]:
    return [Message(role="assistant", content=""), Message(role="tool", content="{}"), Message(role="tool", content="{}")]


@pytest.fixture
def waits(monkeypatch) -> List[float]:
    slept: List[float] = []
    monkeypatch.setattr(mock_script, "_sleep", slept.append)
    return slept


def test_a_script_line_sets_the_turns_shape_and_keeps_defaults_for_the_rest() -> None:
    assert script_from_line(SCRIPT) == Script(calls=3, tools=2, delay=2.0, words=40, args=DEFAULT_ARGS)
    assert script_from_line("bench-script: calls=x nonsense") == Script(args=DEFAULT_ARGS)
    other = script_from_line('bench-script: calls=2 tool=core.help args={"topic": "a b"}')
    assert (other.tool, other.args) == ("core.help", {"topic": "a b"})
    assert script_from_line("bench-script: tool=core.help").args == {}


def test_a_scripts_values_are_held_inside_their_limits() -> None:
    wide = script_from_line("bench-script: calls=100000 tools=99 delay=9999 words=0")
    assert (wide.calls, wide.tools, wide.delay, wide.words) == (200, 16, 600.0, 1)


def test_the_newest_scripted_user_message_is_the_turns_script() -> None:
    messages = [Message(role="user", content="bench-script: calls=9"), Message(role="assistant", content="done"),
                Message(role="user", content="please\n" + SCRIPT)]
    assert parse_script(messages).calls == 3
    assert calls_made(messages) == 0 and calls_made(messages + _round() + _round()) == 2
    assert parse_script([Message(role="user", content="hi")]) is None
    assert parse_script([Message(role="assistant", content=SCRIPT)]) is None


def test_every_call_but_the_last_waits_then_asks_for_its_tool_calls(waits) -> None:
    adapter = MockAdapter(provider="mock", adapter_name="mock")
    events = list(adapter.stream(_request([Message(role="user", content=SCRIPT)] + _round())))
    calls = [e for e in events if isinstance(e, ToolCallCompleteEvent)]
    assert waits == [2.0] and len(calls) == 2 and len({c.call_id for c in calls}) == 2
    assert all(c.tool_name == "core.current_time" for c in calls)
    # The second call of the turn: its two tool calls are the turn's third and fourth, and no two are the same.
    assert [json.loads(c.arguments_json) for c in calls] == [{"timezone": "UTC", "call": "3"}, {"timezone": "UTC", "call": "4"}]
    assert isinstance(events[-2], UsageEvent) and events[-2].usage.output_tokens == 60
    assert isinstance(events[-1], StopEvent) and events[-1].reason == StopReason.TOOL_CALLS


def test_a_call_that_says_words_streams_them_over_its_wait_before_its_tool_calls(waits) -> None:
    adapter = MockAdapter(provider="mock", adapter_name="mock")
    events = list(adapter.stream(_request([Message(role="user", content=SCRIPT + " say=30")])))
    kinds = [e.type for e in events]
    assert kinds == ["text_delta"] * 30 + ["tool_call_complete"] * 2 + ["usage", "stop"]
    assert sum(waits) == pytest.approx(2.0) and len(waits) > 2 and events[-2].usage.output_tokens == 90
    assert script_from_line(SCRIPT + " say=30").say == 30


def test_the_last_call_streams_its_words_over_the_same_wait(waits) -> None:
    adapter = MockAdapter(provider="mock", adapter_name="mock")
    events = list(adapter.stream(_request([Message(role="user", content=SCRIPT)] + _round() + _round())))
    assert len([e for e in events if isinstance(e, TextDeltaEvent)]) == 40
    assert not [e for e in events if isinstance(e, ToolCallCompleteEvent)]
    assert sum(waits) == pytest.approx(2.0) and events[-1].reason == StopReason.NATURAL_STOP


def test_a_one_call_script_is_a_plain_reply_and_a_request_without_a_script_says_so(waits) -> None:
    adapter = MockAdapter(provider="mock", adapter_name="mock")
    one = list(adapter.stream(_request([Message(role="user", content="bench-script: calls=1 words=5")])))
    assert [e.type for e in one] == ["text_delta"] * 5 + ["usage", "stop"] and waits == []
    none = list(adapter.stream(_request([Message(role="user", content="hi")])))
    assert none[0].text == mock_script.NO_SCRIPT_REPLY and none[-1].reason == StopReason.NATURAL_STOP


def test_a_call_without_streaming_gives_the_same_tool_calls_under_their_canonical_name(waits) -> None:
    adapter = MockAdapter(provider="mock", adapter_name="mock")
    asked = adapter.complete(_request([Message(role="user", content=SCRIPT)]))
    assert asked.stop_reason == StopReason.TOOL_CALLS
    assert [(i.tool_name, i.arguments) for i in asked.output_items if isinstance(i, ToolCallRequest)] == [
        ("core.current_time", {"timezone": "UTC", "call": "1"}), ("core.current_time", {"timezone": "UTC", "call": "2"})]
    last = adapter.complete(_request([Message(role="user", content=SCRIPT)] + _round() + _round()))
    assert last.stop_reason == StopReason.NATURAL_STOP and last.output_text.split()[-1] == "word40"


def test_the_scripted_model_is_registered_with_tools_and_the_echo_model_is_unchanged() -> None:
    adapter = MockAdapter(provider="mock", adapter_name="mock")
    assert get_model_spec("mock", "mock-script") is not None
    assert adapter.capabilities(model="mock-script").supports_tools
    assert not adapter.capabilities(model="mock-small").supports_tools
    echo = adapter.complete(_request([Message(role="user", content=SCRIPT)], model="mock-small"))
    assert echo.output_text == f"You said: {SCRIPT}"
