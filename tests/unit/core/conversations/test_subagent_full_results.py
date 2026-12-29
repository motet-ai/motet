"""
Motet - Tests: a sub-agent's later turns hold its tool results in full

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    A finished sub-agent run stores its own messages, a later turn reads them
    as they were, and when they no longer fit the history size the oldest
    large results are replaced by notes naming their saved copies before any
    turn is dropped.

Dependencies:
    - pytest: monkeypatch for the artifact saves and the lineage index

Usage:
    pytest tests/unit/core/conversations/test_subagent_full_results.py -q

Notes:
    - The store and the Valkey counter are in-memory fakes.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.conversations import lineage, transcript_storage
from motet.core.conversations.transcript_replay import (
    TURN_SEQUENCE_KEY,
    get_conversation_history_from_transcripts,
    message_to_history_item,
)
from motet.core.orchestration.context.prompt_fit import CLEARED_KEY, fit_prompt, left_out_arguments
from motet.core.orchestration.context.token_budget import MIN_HISTORY_TOKENS, TokenBudgetProvider, approx_tokens
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.orchestration.turn import subagent_turn
from motet.core.orchestration.turn.turn_inbox import TurnInbox, inbox_message
from motet.core.reasoning.react import loop_discovery, loop_prompt_fit
from motet.core.tools.tool_transcripts import EARLIER_TASK_IDS_KEY
from motet.core.types import RUN_STEP_KEY, TOOL_ARTIFACT_KEY, Message, ToolCallRequest

_LOGGER = SimpleNamespace(warning=lambda *a, **k: None, info=lambda *a, **k: None)
PAGE = "page words " * 500
SECRET = "secret-value " * 80


class _Store:
    def __init__(self) -> None:
        self.rows: List[Any] = []
        self.counters: Dict[str, str] = {}

    def store_row(self, **kwargs: Any) -> Dict[str, Any]:
        self.rows.append(SimpleNamespace(id=f"row-{len(self.rows)}", created_at=float(len(self.rows)),
                                         type=kwargs.get("type"), metadata=dict(kwargs.get("metadata") or {})))
        return {"id": self.rows[-1].id}

    def recall_conversation(self, *, conversation_id: str, types: List[str], limit: int) -> List[Any]:
        return [r for r in self.rows
                if r.type in types and r.metadata.get("conversation_id") == conversation_id][-limit:]

    def incr(self, key: str) -> int:
        self.counters[key] = str(int(self.counters.get(key, "0")) + 1)
        return int(self.counters[key])

    def expire(self, key: str, ttl: int) -> bool:
        return True

    def get(self, key: str) -> Any:
        return self.counters.get(key)

    def set(self, key: str, value: Any, ex: Any = None, nx: bool = False) -> bool:
        if nx and key in self.counters:
            return False
        self.counters[key] = str(value)
        return True

    def delete(self, key: str) -> int:
        return 1 if self.counters.pop(key, None) is not None else 0


@pytest.fixture
def saved(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """The names of the tools whose outputs were saved; each save answers an id."""
    names: List[str] = []

    def saver(motet: Any, *, saved_when: str = "cleared") -> Any:
        def save(messages: List[Any]) -> List[str]:
            names.extend(m.name for m in messages)
            return [f"art-{m.tool_call_id}" for m in messages]
        return save

    monkeypatch.setattr(loop_prompt_fit, "output_saver", saver)
    monkeypatch.setattr(lineage, "is_child_conversation_id", lambda *a, **k: True)
    return names


def _call(call_id: str, name: str) -> ToolCallRequest:
    return ToolCallRequest(call_id=call_id, tool_name=name, arguments_json="{}")


def _run(prefix: str = "") -> List[Message]:
    """What a sub-agent's loop added in one run: three calls in one reply, then the answer."""
    return [
        Message(role="assistant", content="Reading.", reasoning_content="private thought",
                tool_calls_canonical=[_call(f"{prefix}c1", "core.web_fetch"), _call(f"{prefix}c2", "mcp.x.get_access_token"),
                                      _call(f"{prefix}c3", "core.current_time")]),
        Message(role="tool", tool_call_id=f"{prefix}c1", name="core.web_fetch", content=PAGE),
        Message(role="tool", tool_call_id=f"{prefix}c2", name="mcp.x.get_access_token", content=SECRET),
        Message(role="tool", tool_call_id=f"{prefix}c3", name="core.current_time", content="noon"),
        Message(role="assistant", content="The page says words."),
    ]


def _motet(store: _Store, history: List[Message]) -> Any:
    inbox = TurnInbox()
    inbox.history = history
    return SimpleNamespace(task_id="task-1", command_id="cmd-1", conversation_id="child-1", tenant_id="",
                           metadata={}, distributed_context=SimpleNamespace(metadata={}), memory=store, redis=store,
                           _turn_inbox=inbox)


def _finish(store: _Store, history: List[Message], *, resumed_from: Any = None) -> None:
    motet = _motet(store, history)
    if resumed_from:
        motet.metadata[EARLIER_TASK_IDS_KEY], motet.task_id = [resumed_from], "task-2"
    result = subagent_turn.finish_subagent(motet, {"final_response": "The page says words."})
    assert result["reply_stored"] is True


def _history(store: _Store) -> List[Message]:
    return [m for _, m in get_conversation_history_from_transcripts(_motet(store, []), "child-1")]


def test_a_later_turn_reads_what_the_model_read(saved: List[str]) -> None:
    store = _Store()
    brief = [Message(role="system", content="You are a worker."), Message(role="user", content="Read the page.")]
    _finish(store, [*brief, *_run()])

    out = _history(store)
    assert [m.role for m in out] == ["assistant", "tool", "tool", "tool", "assistant"]
    step, page, secret, clock, answer = out
    assert step.content == "Reading." and step.reasoning_content is None
    assert [c.tool_name for c in step.tool_calls_canonical] == [
        "core.web_fetch", "mcp.x.get_access_token", "core.current_time"]
    assert page.content == PAGE and page.metadata[TOOL_ARTIFACT_KEY] == "art-c1"
    assert clock.content == "noon" and TOOL_ARTIFACT_KEY not in clock.metadata
    assert answer.content == "The page says words."
    # A tool whose output may not be stored keeps a preview alone, and no copy of it is saved.
    assert len(secret.content) < 500 and "was not saved" in secret.content
    assert saved == ["core.web_fetch"]


def test_the_chat_screen_shows_the_reply_and_not_the_steps(saved: List[str]) -> None:
    store = _Store()
    _finish(store, _run())
    shown = [item for item in (message_to_history_item(m, "") for m in _history(store)) if item]
    assert [(i["role"], i["content"]) for i in shown] == [("assistant", "The page says words.")]


def test_results_stay_with_their_calls_when_no_message_precedes_them(saved: List[str]) -> None:
    """A sub-agent whose brief could not be stored has a reply as its first row."""
    store = _Store()
    _finish(store, _run())
    out = _history(store)
    assert [m.role for m in out] == ["assistant", "tool", "tool", "tool", "assistant"]


def test_the_next_run_stores_only_its_own_messages(saved: List[str]) -> None:
    store = _Store()
    _finish(store, _run())
    first = _history(store)
    _finish(store, [*first, Message(role="user", content="And the time?"), *_run(prefix="d")])

    ids = [m.tool_call_id for m in _history(store) if m.role == "tool"]
    assert ids == ["c1", "c2", "c3", "dc1", "dc2", "dc3"]


def test_calls_a_stored_row_holds_are_not_stored_again(saved: List[str]) -> None:
    """A slice before a suspension stored its row; the resumed run's history holds those messages unstamped."""
    store = _Store()
    _finish(store, _run())
    _finish(store, [*_run(), *_run(prefix="d")], resumed_from="task-1")

    ids = [m.tool_call_id for m in _history(store) if m.role == "tool"]
    assert ids == ["c1", "c2", "c3", "dc1", "dc2", "dc3"]
    assert saved == ["core.web_fetch"] * 2  # each run's page once: the first is not saved again


def test_a_resumed_run_that_only_answers_stores_the_answer_alone(saved: List[str]) -> None:
    store = _Store()
    _finish(store, [*_step("c1", PAGE), Message(role="assistant", content="Please sign in.")])
    _finish(store, [*_step("c1", PAGE), Message(role="assistant", content="done")], resumed_from="task-1")
    assert _results(store) == [PAGE] and len(store.rows) == 2 and len(saved) == 1


def test_a_run_is_stored_when_its_earlier_rows_cannot_be_read(
        saved: List[str], monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store()

    def unreadable(*_args: Any) -> Any:
        raise ConnectionError("no store")

    with monkeypatch.context() as patch:
        patch.setattr(transcript_storage, "_stored_calls", unreadable)
        _finish(store, _step("c1", "one"), resumed_from="task-1")
    assert _results(store) == ["one"]


def _step(call_id: str, result: str, arguments: str = "{}") -> List[Message]:
    return [Message(role="assistant", content="", tool_calls_canonical=[ToolCallRequest(
                call_id=call_id, tool_name="core.status", arguments_json=arguments, arguments=json.loads(arguments))]),
            Message(role="tool", tool_call_id=call_id, name="core.status", content=result)]


def _results(store: _Store) -> List[Any]:
    return [m.content for m in _history(store) if m.role == "tool"]


def test_a_call_id_used_again_in_a_run_keeps_each_calls_own_result(saved: List[str]) -> None:
    store = _Store()
    _finish(store, [*_step("call_0", "first", '{"n": 1}'), *_step("call_0", "second", '{"n": 2}'),
                    Message(role="assistant", content="done")])
    assert _results(store) == ["first", "second"]


@pytest.mark.parametrize("resumed", [False, True])
def test_the_same_call_made_again_in_a_later_run_is_kept(saved: List[str], resumed: bool) -> None:
    store = _Store()
    _finish(store, [*_step("call_0", "10%"), Message(role="assistant", content="10")])
    again = [*_history(store), Message(role="user", content="And now?"), *_step("call_1", "50%"),
             *_step("call_0", "90%"), Message(role="assistant", content="90")]
    _finish(store, again, resumed_from="task-1" if resumed else None)
    assert _results(store) == ["10%", "50%", "90%"]


def _went_on_after(reply: Message, history: List[Message], store: _Store) -> Any:
    """A run whose loop kept ``reply`` (the person had seen it) and went on."""
    motet = _motet(store, history)
    motet._turn_inbox.keep_reply(reply, at=1.0)
    return motet


def test_a_reply_the_run_went_on_after_is_stored_in_its_place(saved: List[str]) -> None:
    """A message came as the sub-agent replied: its loop kept the reply and took one more step."""
    store = _Store()
    transcript_storage.store_turn_transcript(  # the brief's row, as a spawn writes it before the sub-agent runs
        _motet(store, []), [Message(role="user", content="Read the page.")], "", conversation_id="child-1",
        agent_id="core.subagent", root_turn=True, include_tool_invocations=False)
    early = Message(role="assistant", content="First findings.", reasoning_content="private thought")
    late = inbox_message({"sender": "person", "message_id": "m1", "text": "Also check the footer."}, at=2.0)
    motet = _went_on_after(early, [*_step("c1", "one"), early, late, *_step("c2", "two"),
                                   Message(role="assistant", content="The page says words.")], store)
    motet._turn_inbox.taken.append(late)
    out = subagent_turn.finish_subagent(motet, {"final_response": "The page says words."})

    assert out["reply_stored"] is True and out["person_messages"] == ["Also check the footer."]
    history = _history(store)
    assert [(m.role, m.content) for m in history] == [
        ("user", "Read the page."), ("assistant", ""), ("tool", "one"), ("assistant", "First findings."),
        ("user", "Also check the footer."), ("assistant", ""), ("tool", "two"), ("assistant", "The page says words.")]
    assert history[3].reasoning_content is None
    shown = [item["content"] for item in (message_to_history_item(m, "") for m in history) if item]
    assert shown == ["Read the page.", "First findings.", "Also check the footer.", "The page says words."]


def test_a_run_that_ends_on_a_kept_reply_is_stored(saved: List[str]) -> None:
    """The sub-agent replied while a call of its own waits for a sign-in: the reply is kept and the run ends."""
    store = _Store()
    reply = Message(role="assistant", content="Here is what I have.")
    motet = _went_on_after(reply, [*_step("c1", "one"), reply], store)
    subagent_turn.finish_subagent(motet, {"final_response": "", "stop_reason": "max_iterations"})
    assert [(m.role, m.content) for m in _history(store)] == [
        ("assistant", ""), ("tool", "one"), ("assistant", "Here is what I have.")]


def test_a_resumed_run_passes_over_a_reply_its_earlier_slice_kept(saved: List[str]) -> None:
    """Work in the background waited for an approval: the slice before stored the reply, the resumed one its calls."""
    store = _Store()
    reply = Message(role="assistant", content="Waiting for the approval.")
    waiting = _went_on_after(reply, [*_step("c1", "one"), reply], store)
    subagent_turn.finish_subagent(waiting, {"suspended": True, "checkpoint_id": "cp"})
    _finish(store, [*_step("c1", "one"), reply, *_step("c2", "two"), Message(role="assistant", content="done")],
            resumed_from="task-1")
    assert [m.content for m in _history(store) if m.role == "assistant" and m.content] == [
        "Waiting for the approval.", "The page says words."]
    assert _results(store) == ["one", "two"]


def test_calls_stored_twice_are_read_once(saved: List[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """A resumed run whose earlier rows could not be read stores its repeated calls again; a provider refuses two
    calls with one id, so the history holds each once."""
    store = _Store()
    _finish(store, [*_step("c1", PAGE), Message(role="assistant", content="Please sign in.")])
    with monkeypatch.context() as patch:
        patch.setattr(transcript_storage, "_stored_calls", lambda *_a: [])
        _finish(store, [*_step("c1", PAGE), *_step("c2", "two"), Message(role="assistant", content="done")],
                resumed_from="task-1")
    stored = [call.call_id for row in store.rows for call in transcript_storage._stored_calls(
        SimpleNamespace(memory=SimpleNamespace(recall_conversation=lambda **_k: [row])), "child-1")]
    assert stored == ["c1", "c1", "c2"]
    history = _history(store)
    assert [c.call_id for m in history for c in m.tool_calls_canonical or []] == ["c1", "c2"]
    assert _results(store) == [PAGE, "two"]


def test_a_run_that_stops_without_an_answer_leaves_what_it_read(saved: List[str]) -> None:
    store = _Store()
    motet = _motet(store, _step("c1", PAGE))
    out = subagent_turn.finish_subagent(motet, {"final_response": "Maximum iterations", "stop_reason": "max_iterations"})
    assert out["reply_stored"] is False
    assert [m.role for m in _history(store)] == ["assistant", "tool"] and _results(store) == [PAGE]

    _finish(store, [*_history(store), Message(role="user", content="Go on."), *_step("c2", "more"),
                    Message(role="assistant", content="done")])
    assert _results(store) == [PAGE, "more"]


def test_a_resumed_run_that_adds_nothing_writes_no_empty_row(saved: List[str]) -> None:
    store = _Store()
    _finish(store, [*_step("c1", "one"), Message(role="assistant", content="Please sign in.")])
    motet = _motet(store, _step("c1", "one"))
    motet.metadata[EARLIER_TASK_IDS_KEY], motet.task_id = ["task-1"], "task-2"
    subagent_turn.finish_subagent(motet, {"final_response": "Maximum iterations", "stop_reason": "max_iterations"})
    assert len(store.rows) == 1


def test_a_suspended_run_leaves_its_calls_to_the_row_of_its_resume(saved: List[str]) -> None:
    store = _Store()
    subagent_turn.finish_subagent(_motet(store, _step("c1", "one")), {"suspended": True, "checkpoint_id": "cp"})
    assert store.rows == []


def test_long_arguments_are_shortened_with_the_results(saved: List[str]) -> None:
    store = _Store()
    written = json.dumps({"path": "report.md", "content": "w" * 200_000})
    _finish(store, [*_step("c1", "written", written), Message(role="assistant", content="done")])
    stored = _history(store)
    assert stored[0].tool_calls_canonical[0].arguments_json == written
    assert stored[0].tool_calls_canonical[0].arguments is None  # held once

    out = _apply([*stored, Message(role="user", content="next")], budget=10_000)
    (call,) = next(m for m in out.messages if m.tool_calls_canonical).tool_calls_canonical
    kept = json.loads(call.arguments_json)
    assert kept["path"] == "report.md" and "200,000" in kept["content"] and len(call.arguments_json) < 600
    assert out.context_info["turns_dropped"] == 0 and approx_tokens(out.messages) < 1_000
    assert stored[0].tool_calls_canonical[0].arguments_json == written  # the caller's messages are unchanged


@pytest.mark.parametrize("arguments", ["not json " * 400, json.dumps({"rows": list(range(3_000))})])
def test_arguments_with_no_long_text_to_cut_become_a_note(arguments: str) -> None:
    assert list(json.loads(left_out_arguments(arguments))) == ["left_out"]


def test_a_chats_long_arguments_are_left_as_they_are() -> None:
    stamp = {TURN_SEQUENCE_KEY: 1}
    chat = [Message(role="user", content="q", metadata=dict(stamp)), *_step("c", "ok", json.dumps({"t": "w" * 9_000}))]
    chat[1].metadata = dict(stamp)
    out = _apply([*chat, Message(role="user", content="next")], budget=MIN_HISTORY_TOKENS)
    assert out.context_info["results_shortened"] == 0


def _stored_turns(turns: int, chars: int = 8_000) -> List[Message]:
    """``turns`` stored turns of one large saved result each, and the request being answered."""
    out: List[Message] = []
    for n in range(turns):
        stamp = {TURN_SEQUENCE_KEY: n + 1}
        out += [
            Message(role="user", content=f"q{n}", metadata=dict(stamp)),
            Message(role="assistant", content="", tool_calls_canonical=[_call(f"c{n}", "core.web_fetch")],
                    metadata={**stamp, RUN_STEP_KEY: True}),
            Message(role="tool", tool_call_id=f"c{n}", name="core.web_fetch", content="p" * chars,
                    metadata={**stamp, RUN_STEP_KEY: True, TOOL_ARTIFACT_KEY: f"art-{n}"}),
            Message(role="assistant", content=f"a{n}", metadata=dict(stamp)),
        ]
    out.append(Message(role="user", content="the next question"))
    return out


def _apply(messages: List[Message], budget: int) -> ContextPipelineState:
    motet = SimpleNamespace(conversation_id="c1", stack=SimpleNamespace(config=SimpleNamespace(history_tokens=0)))
    return TokenBudgetProvider().apply(ContextPipelineState(messages=list(messages)),
                                       data=SimpleNamespace(max_context_tokens=budget), motet=motet, logger=_LOGGER)


def _shortened(state: ContextPipelineState) -> List[str]:
    return [m.tool_call_id for m in state.messages if m.role == "tool" and m.metadata.get(CLEARED_KEY)]


def test_over_the_size_the_oldest_results_are_shortened_and_no_turn_is_dropped() -> None:
    messages = _stored_turns(6)  # about 12,000 tokens
    out = _apply(messages, budget=10_000)

    assert out.context_info["turns_dropped"] == 0
    # About 2,100 tokens over, and at least 40% of the size (4,000) is freed at a time.
    assert _shortened(out) == ["c0", "c1", "c2"]
    assert out.context_info["results_shortened"] == 3
    stub = next(m for m in out.messages if m.role == "tool")
    assert "art-0" in stub.content and "core__artifact_read" in stub.content and "8,000" in stub.content
    assert approx_tokens(out.messages) <= 10_000
    assert all(len(m.content) == 8_000 for m in messages if m.role == "tool")  # the caller's messages are unchanged


def test_which_results_are_shortened_changes_in_blocks() -> None:
    seen = [tuple(_shortened(_apply(_stored_turns(turns), budget=10_000))) for turns in (5, 6, 7)]
    assert seen == [("c0", "c1", "c2"), ("c0", "c1", "c2"), ("c0", "c1", "c2", "c3", "c4")]


def test_turns_are_dropped_only_when_shortening_is_not_enough() -> None:
    enough = _apply(_stored_turns(6, chars=2_000), budget=MIN_HISTORY_TOKENS)
    assert enough.context_info["results_shortened"] > 0 and enough.context_info["turns_dropped"] == 0
    out = _apply(_stored_turns(80), budget=MIN_HISTORY_TOKENS)
    assert out.context_info["results_shortened"] == 80 and out.context_info["turns_dropped"] > 0
    assert out.messages[-1].content == "the next question"


def test_nothing_is_shortened_under_the_size() -> None:
    out = _apply(_stored_turns(3), budget=100_000)
    assert _shortened(out) == [] and out.context_info["results_shortened"] == 0


def test_a_turn_over_its_limit_clears_stored_results_too() -> None:
    history = [*_stored_turns(2), Message(role="assistant", content="", tool_calls_canonical=[_call("n", "core.x")]),
               Message(role="tool", tool_call_id="n", name="core.x", content="new " * 100)]
    result = fit_prompt(history, tool_tokens=0, ratio=1.0, limit=3_000)
    assert result.cleared == 2 and result.turns_cut == 0


def test_the_reader_is_offered_for_a_shortened_result_and_not_for_a_whole_one() -> None:
    def offered(metadata: Dict[str, Any]) -> bool:
        data = SimpleNamespace(tools=None, tool_filter_metadata={}, conversation_history=[
            Message(role="tool", tool_call_id="c", name="core.web_fetch", content="x", metadata=metadata)])
        loop_discovery.offer_saved_result_reader(data, SimpleNamespace())
        return "core.artifact_read" in str(data.tool_filter_metadata)

    whole = {RUN_STEP_KEY: True, TOOL_ARTIFACT_KEY: "art"}
    assert not offered(whole)
    assert offered({**whole, CLEARED_KEY: True})
    assert offered({TOOL_ARTIFACT_KEY: "art"})  # a preview in a chat's history
