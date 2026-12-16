"""
Motet - Thinking Time Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    How long an agent thought, from the model call to the stored turn:
    ``model_stream`` times each call from the request to the end of its
    thinking (and puts that time on the frame that ends it), the agentic loop adds up the calls that thought, the loop result
    carries ``thinking_ms`` beside ``thinking_text``, and a spawn card keeps
    it with the child's thinking. The loop also keeps each model call's
    activity row (``model_calls``) for the stored turn.

Dependencies:
    - pytest: monkeypatch for the stream's clock
    - motet.core.commands.builtin.model: StreamEventResult, _handle_stream_event
    - motet.core.reasoning.react: agentic_loop, loop_results
    - motet.core.conversations.children: child_pointer

Usage:
    pytest tests/unit/core/test_thinking_time.py -q

Notes:
    - The timing is display only; nothing here touches usage or cost.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional

import pytest

from motet.core.commands.builtin import model as model_module
from motet.core.commands.builtin.model import StreamEventResult, _handle_stream_event
from motet.core.conversations.children import child_pointer
from motet.core.orchestration.turn.complete import extract_thinking_ms
from motet.core.reasoning.react.agentic_loop import _record_model_call
from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData
from motet.core.reasoning.react.loop_results import build_loop_result, empty_usage_accumulator
from motet.core.types import TextDeltaEvent, ThinkingEvent


def _stream(events: Any, clock: Iterator[float], monkeypatch: pytest.MonkeyPatch,
            frames: Optional[List[Dict[str, Any]]] = None) -> StreamEventResult:
    monkeypatch.setattr(model_module.time, "monotonic", lambda: next(clock))
    ctx = SimpleNamespace(
        stream_event=lambda event, **fields: frames.append(fields) if frames is not None and event == "thinking" else None,
        stream_token=lambda *a, **k: None,
    )
    state = StreamEventResult(call_started_at=8.0)
    for ev in events:
        state = _handle_stream_event(ev=ev, motet=ctx, usage_data={}, state=state, allow_citations=False,
                                     error_label="Test", stream_key="s")
    return state


def test_a_call_thinks_from_the_request_to_its_thinking_complete_event(monkeypatch: pytest.MonkeyPatch) -> None:
    frames: List[Dict[str, Any]] = []
    state = _stream(
        [
            ThinkingEvent(text="Find a tool", is_complete=False),
            ThinkingEvent(text=" first.", is_complete=False),
            ThinkingEvent(text="", is_complete=True),
            TextDeltaEvent(text="Done."),
            ThinkingEvent(text="", is_complete=True),
        ],
        iter([10.0, 11.0, 12.5, 13.0]),
        monkeypatch,
        frames,
    )
    assert state.thinking_ms == 4500
    # Only the frame that ends thinking carries the time; a later complete frame does not.
    assert [f.get("thinking_ms") for f in frames] == [None, None, 4500, None]


def test_without_a_complete_event_thinking_ends_at_the_first_text(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _stream(
        [ThinkingEvent(text="Plan.", is_complete=False), TextDeltaEvent(text="Answer")],
        iter([10.0, 11.0]),
        monkeypatch,
    )
    assert state.thinking_ms == 3000


def test_a_call_that_did_not_think_has_no_thinking_time() -> None:
    assert StreamEventResult(call_started_at=8.0).thinking_ms is None


def test_the_loop_adds_up_the_calls_that_thought() -> None:
    data = AgenticLoopData(user_query="hi")
    _record_model_call(data, {"reasoning_content": "Find a tool.", "thinking_ms": 1200})
    _record_model_call(data, {"reasoning_content": None, "thinking_ms": None})
    _record_model_call(data, {"reasoning_content": "Open both sites.", "thinking_ms": 800})
    assert data.thinking_parts == ["Find a tool.", "Open both sites."]
    assert data.thinking_ms == 2000


def test_the_loop_result_carries_thinking_time_only_with_thinking() -> None:
    usage = empty_usage_accumulator()
    with_thinking = build_loop_result("done", [], 1, "stop", usage, thinking_text="Plan.", thinking_ms=2000)
    assert with_thinking["thinking_ms"] == 2000
    assert extract_thinking_ms(with_thinking) == 2000
    without = build_loop_result("done", [], 1, "stop", usage, thinking_ms=2000)
    assert "thinking_ms" not in without
    assert extract_thinking_ms(without) is None
    unmeasured = build_loop_result("done", [], 1, "stop", usage, thinking_text="Plan.", thinking_ms=0)
    assert "thinking_ms" not in unmeasured


def test_a_spawn_card_keeps_thinking_time_with_the_childs_thinking() -> None:
    card = child_pointer(child_cid="iso-1", agent_id="core.default.spawn-1", title="Browse", preview="ok",
                         cost_usd=None, thinking_text="Look it up.", thinking_ms=1500)
    assert card["thinking_ms"] == 1500
    bare = child_pointer(child_cid="iso-2", agent_id="core.default.spawn-2", title="Browse", preview="ok",
                         cost_usd=None, thinking_ms=1500)
    assert "thinking_ms" not in bare


def test_the_loop_keeps_each_model_calls_row_for_the_turn() -> None:
    data = AgenticLoopData(user_query="hi")
    row = {"step": 1, "label": "Calling the model", "status": "done", "duration_ms": 1700, "model": "claude-haiku-5-5"}
    _record_model_call(data, {"reasoning_content": None, "model_call": row})
    _record_model_call(data, {"final_content": "prefilled, no model call"})
    assert data.model_calls == [row]
    result = build_loop_result("done", [], 1, "stop", empty_usage_accumulator(), model_calls=data.model_calls)
    assert result["model_calls"] == [row]
    assert "model_calls" not in build_loop_result("done", [], 1, "stop", empty_usage_accumulator())
