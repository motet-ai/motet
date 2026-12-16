"""
Motet - Anthropic tool-call progress tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    While a Claude model writes a tool call, the Anthropic Messages adapter's
    stream sends its progress like the other adapters: a
    ``ToolCallDeltaEvent`` with the tool's canonical name when the
    ``tool_use`` block starts, then one per ``input_json_delta`` fragment,
    with or without thinking. Server tools (``server_tool_use``) run at
    Anthropic and send none. Text deltas still stream, and the completed
    call still arrives as ``ToolCallCompleteEvent`` from the final message.
    A call records its latency (stream and complete), and a failed one its
    error, in the model metrics the other adapters record.

Dependencies:
    - pytest
    - motet.core.models.adapters.providers.anthropic_messages: implementation under test

Usage:
    pytest tests/unit/core/providers/test_anthropic_tool_call_deltas.py -q

Notes:
    - No network calls: a stub ``anthropic`` module is put in ``sys.modules``;
      its stream yields raw Messages API events as dicts.
"""

from __future__ import annotations

import sys
import types
from typing import Any, Dict, List

import pytest

pytestmark = pytest.mark.unit

EVENTS: List[Dict[str, Any]] = [
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Writing it now."}},
    {"type": "content_block_stop", "index": 0},
    {"type": "content_block_start", "index": 1,
     "content_block": {"type": "server_tool_use", "id": "srv_1", "name": "web_search", "input": {}}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"q"'}},
    {"type": "content_block_stop", "index": 1},
    {"type": "content_block_start", "index": 2,
     "content_block": {"type": "tool_use", "id": "toolu_1", "name": "core__code_file_write", "input": {}}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": ""}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"path": "a.py",'}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": ' "text": "x"}'}},
    {"type": "content_block_stop", "index": 2},
]

FINAL: Dict[str, Any] = {
    "content": [
        {"type": "text", "text": "Writing it now."},
        {"type": "tool_use", "id": "toolu_1", "name": "core__code_file_write", "input": {"path": "a.py", "text": "x"}},
    ],
    "stop_reason": "tool_use",
    "usage": {"input_tokens": 1, "output_tokens": 1},
}


class _FakeStream:
    def __enter__(self) -> "_FakeStream":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None

    def __iter__(self):
        return iter(EVENTS)

    def get_final_message(self) -> Dict[str, Any]:
        return FINAL


class _FakeMessages:
    def create(self, **_params: Any) -> Dict[str, Any]:
        return FINAL

    def stream(self, **_params: Any) -> _FakeStream:
        return _FakeStream()


class _FakeAnthropic:
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.messages = _FakeMessages()


@pytest.fixture(autouse=True)
def _fake_anthropic(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.models.adapters.async_sdk import reset_sdk_client_cache

    reset_sdk_client_cache()
    mod = types.ModuleType("anthropic")
    mod.Anthropic = _FakeAnthropic  # type: ignore[attr-defined]
    mod.AsyncAnthropic = _FakeAnthropic  # type: ignore[attr-defined]
    mod.transform_schema = lambda schema: schema  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "anthropic", mod)
    yield
    reset_sdk_client_cache()


def _events(enable_thinking: bool) -> List[Any]:
    from motet.core.models.adapters.providers.anthropic_messages import AnthropicMessagesAdapter
    from motet.core.types import CanonicalToolSchema, LLMRequest, Message

    adapter = AnthropicMessagesAdapter(
        provider="anthropic", adapter_name="messages", credentials={"anthropic_api_key": "test-key"}
    )
    request = LLMRequest(
        messages=[Message(role="user", content="write a.py")],
        model_settings={"model_name": "claude-haiku-5-5", "max_tokens": 1024, "enable_thinking": enable_thinking},
        tools=[CanonicalToolSchema(name="core.code_file_write", description="Write a file",
                                   json_schema={"type": "object", "properties": {}})],
    )
    return list(adapter.stream(request))


@pytest.mark.parametrize("enable_thinking", [False, True])
def test_a_tool_call_streams_its_name_then_its_argument_fragments(enable_thinking: bool) -> None:
    from motet.core.types import TextDeltaEvent, ToolCallCompleteEvent, ToolCallDeltaEvent

    events = _events(enable_thinking)
    deltas = [e for e in events if isinstance(e, ToolCallDeltaEvent)]
    assert [(d.call_id, d.tool_name, d.arguments_delta) for d in deltas] == [
        ("toolu_1", "core.code_file_write", None),
        ("toolu_1", None, '{"path": "a.py",'),
        ("toolu_1", None, ' "text": "x"}'),
    ]
    assert [e.text for e in events if isinstance(e, TextDeltaEvent)] == ["Writing it now."]
    complete = [e for e in events if isinstance(e, ToolCallCompleteEvent)]
    assert [(c.call_id, c.tool_name) for c in complete] == [("toolu_1", "core.code_file_write")]
    # Progress comes before the completed call.
    assert events.index(deltas[-1]) < events.index(complete[0])


def test_a_call_records_its_model_latency_and_a_failed_one_its_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.models.adapters.providers import anthropic_messages
    from motet.core.types import LLMRequest, Message, StopEvent, StopReason

    latencies: List[Any] = []
    errors: List[Any] = []
    monkeypatch.setattr(anthropic_messages, "observe_model_latency", lambda *a: latencies.append(a))
    monkeypatch.setattr(anthropic_messages, "increment_model_errors", lambda *a: errors.append(a))

    _events(False)
    assert [(p, m) for p, m, _ in latencies] == [("anthropic", "claude-haiku-5-5")] and latencies[0][2] >= 0

    adapter = anthropic_messages.AnthropicMessagesAdapter(
        provider="anthropic", adapter_name="messages", credentials={"anthropic_api_key": "test-key"}
    )
    request = LLMRequest(messages=[Message(role="user", content="hi")],
                         model_settings={"model_name": "claude-haiku-5-5", "max_tokens": 64})
    adapter.complete(request)
    assert len(latencies) == 2 and not errors

    def broken(**_params: Any) -> Any:
        raise ConnectionError("reset")

    monkeypatch.setattr(_FakeMessages, "stream", lambda self, **params: broken(**params))
    events = list(adapter.stream(request))
    assert isinstance(events[-1], StopEvent) and events[-1].reason == StopReason.ERROR
    assert errors == [("anthropic", "claude-haiku-5-5", "ConnectionError")] and len(latencies) == 2
