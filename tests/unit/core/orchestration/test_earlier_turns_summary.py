"""
Motet - Tests: the summary of a conversation's turns left out of its history

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    When the history leaves out a conversation's earlier turns, the turn
    refreshes their summary before it goes on (one extraction-model call
    per chunk of newly left-out turns, at most two a turn), stores it, and
    puts it before the earlier-turns line. A stored summary that already
    reaches the newest left-out turn is read, not refreshed. A failed
    refresh keeps the stored summary, stores when it failed and waits ten
    minutes before calling again; a spent extraction budget calls nothing.
    The summarizer reads turns' user and assistant text and tool calls,
    never tool results, and the person's instructions are kept word for
    word.

Dependencies:
    - motet.core.conversations.earlier_summary: the row, chunks, prompt and answer
    - motet.core.orchestration.context.earlier_summary: the refresh and the pipeline stage
    - tests.fixtures.memory_redis: the Valkey stand-in for the turns range read

Usage:
    pytest tests/unit/core/orchestration/test_earlier_turns_summary.py -q
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

import motet.core.conversations.transcript_replay as transcript_replay
import motet.core.memory.policy as memory_policy
import motet.core.orchestration.context.earlier_summary as provider_module
from motet.core.conversations.earlier_summary import (
    CHUNK_CHARS, EARLIER_SUMMARY_SOURCE, EarlierSummary, earlier_summary_row, parse_sections, read_earlier_summary,
    summary_request, turn_chunks,
)
from motet.core.conversations.transcript_replay import TURN_SEQUENCE_KEY
from motet.core.orchestration.context.earlier_summary import (
    CALLS_A_TURN, REFRESH_RETRY_SECONDS, EarlierTurnsSummaryProvider, summarize_earlier_turns,
)
from motet.core.orchestration.context.token_budget import EARLIER_TURNS_SOURCE, earlier_turns_text
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.types import Message, ToolCallRequest

_LOGGER = SimpleNamespace(warning=lambda *a, **k: None, info=lambda *a, **k: None)


def _turn(sequence: int, user: str = "", reply: str = "") -> List[Message]:
    meta = {TURN_SEQUENCE_KEY: sequence}
    return [Message(role="user", content=user or f"question {sequence}", metadata=dict(meta)),
            Message(role="assistant", content=reply or f"answer {sequence}", metadata=dict(meta))]


def _answer(**sections: List[str]) -> str:
    keys = ("covered", "decisions", "open_tasks", "files", "names", "instructions")
    return json.dumps({key: sections.get(key, []) for key in keys})


class _Memory:
    """The memory manager methods the summary uses, over a dict."""

    def __init__(self, stored: Optional[EarlierSummary] = None) -> None:
        self.stored = stored
        self.writes: List[EarlierSummary] = []

    def earlier_turns_summary(self, conversation_id: str, *, motet_context: Any = None) -> Optional[EarlierSummary]:
        return self.stored

    def store_earlier_turns_summary(self, conversation_id: str, summary: EarlierSummary, *,
                                    motet_context: Any = None) -> None:
        self.stored = summary
        self.writes.append(summary)


class _Model:
    def __init__(self, answers: List[Any]) -> None:
        self.answers = list(answers)
        self.requests: List[Dict[str, Any]] = []

    def __call__(self, messages: List[Message], contract: Any):
        self.requests.append(json.loads(messages[-1].content))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer, "stop", 0.001


@pytest.fixture
def conversation(monkeypatch: pytest.MonkeyPatch):
    """A conversation of 200 short turns, read by range; the budget has room."""
    turns = {n: _turn(n) for n in range(1, 201)}
    reads: List[tuple] = []

    def between(motet: Any, conversation_id: str, first: int, last: int):
        reads.append((first, last))
        return [(None, msg) for n in range(first, last + 1) for msg in turns.get(n, [])]

    monkeypatch.setattr(transcript_replay, "get_conversation_turns_between", between)
    monkeypatch.setattr(provider_module, "_policy", lambda motet: SimpleNamespace(extraction_budget_usd_month=5.0))
    monkeypatch.setattr(memory_policy, "budget_left", lambda tenant_id, policy: True)
    return SimpleNamespace(turns=turns, reads=reads)


def _motet(memory: _Memory) -> Any:
    return SimpleNamespace(memory=memory, conversation_id="c1", tenant_id="acme", project_id="default")


def test_the_first_cut_summarizes_every_left_out_turn_before_the_turn_goes_on(conversation) -> None:
    memory = _Memory()
    model = _Model([_answer(decisions=["Use Postgres."], instructions=["Always answer in French."])])
    summary, info = summarize_earlier_turns(_motet(memory), "c1", 19, call_model=model)
    assert conversation.reads == [(1, 19)]
    assert model.requests[0]["turns"] == "1-19" and "previous_record" not in model.requests[0]
    assert info == {"outcome": "refreshed", "covers_through": 19, "model_calls": 1}
    assert memory.stored.covers_through == 19 and memory.stored.sections["decisions"] == ["Use Postgres."]


def test_a_summary_that_reaches_the_newest_left_out_turn_is_read_not_refreshed(conversation) -> None:
    memory = _Memory(EarlierSummary(covers_through=39, sections={"decisions": ["Use Postgres."]}))
    model = _Model([])
    summary, info = summarize_earlier_turns(_motet(memory), "c1", 39, call_model=model)
    assert info["outcome"] == "current" and model.requests == [] and conversation.reads == []
    assert summary.sections["decisions"] == ["Use Postgres."]


def test_a_refresh_sends_the_previous_record_and_only_the_turns_after_it(conversation) -> None:
    memory = _Memory(EarlierSummary(covers_through=19, sections={"instructions": ["Always answer in French."]}))
    model = _Model([_answer(instructions=["Always answer in French."], open_tasks=["Write the migration."])])
    _summary, info = summarize_earlier_turns(_motet(memory), "c1", 39, call_model=model)
    assert conversation.reads == [(20, 39)]
    request = model.requests[0]
    assert request["turns"] == "20-39" and request["previous_record"]["turns"] == "1-19"
    assert request["previous_record"]["instructions"] == ["Always answer in French."]
    assert "Turn 20\nUser: question 20" in request["transcript"] and "Turn 19" not in request["transcript"]
    assert info["outcome"] == "refreshed" and memory.stored.covers_through == 39


def test_a_long_gap_takes_at_most_two_calls_a_turn_and_the_next_turn_goes_on(conversation) -> None:
    long_reply = "z" * (CHUNK_CHARS // 4)
    for n in range(1, 41):
        conversation.turns[n] = _turn(n, reply=long_reply)
    memory = _Memory()
    model = _Model([_answer(covered=["Part one."]), _answer(covered=["Part two."]), _answer(covered=["Part three."])])
    _summary, info = summarize_earlier_turns(_motet(memory), "c1", 39, call_model=model)
    assert info["outcome"] == "partial" and info["model_calls"] == CALLS_A_TURN
    assert 1 < memory.stored.covers_through < 39
    covered = memory.stored.covers_through
    _summary, info = summarize_earlier_turns(_motet(memory), "c1", 39, call_model=model)
    assert conversation.reads[-1] == (covered + 1, 39) and info["outcome"] == "refreshed"
    assert memory.stored.covers_through == 39


def test_a_failed_refresh_keeps_the_stored_summary_and_waits_before_calling_again(conversation) -> None:
    memory = _Memory(EarlierSummary(covers_through=19, sections={"decisions": ["Use Postgres."]}))
    model = _Model([RuntimeError("provider down"), _answer(decisions=["Use Postgres.", "Ship Friday."])])
    summary, info = summarize_earlier_turns(_motet(memory), "c1", 39, call_model=model, now=1000.0)
    assert info["outcome"] == "model_failed" and summary.sections["decisions"] == ["Use Postgres."]
    assert memory.stored.covers_through == 19 and memory.stored.refresh_failed_at == 1000.0
    _summary, info = summarize_earlier_turns(_motet(memory), "c1", 39, call_model=model, now=1000.0 + 60)
    assert info["outcome"] == "retry_later" and len(model.requests) == 1
    _summary, info = summarize_earlier_turns(_motet(memory), "c1", 39, call_model=model,
                                             now=1000.0 + REFRESH_RETRY_SECONDS)
    assert info["outcome"] == "refreshed" and memory.stored.refresh_failed_at is None


def test_an_answer_that_is_not_the_record_is_malformed(conversation) -> None:
    memory = _Memory()
    _summary, info = summarize_earlier_turns(_motet(memory), "c1", 19, call_model=_Model(["not json"]))
    assert info["outcome"] == "malformed" and _summary is None


def test_a_spent_extraction_budget_calls_nothing(conversation, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory_policy, "budget_left", lambda tenant_id, policy: False)
    memory = _Memory(EarlierSummary(covers_through=19, sections={"decisions": ["Use Postgres."]}))
    model = _Model([])
    summary, info = summarize_earlier_turns(_motet(memory), "c1", 39, call_model=model)
    assert info["outcome"] == "budget" and model.requests == [] and summary.covers_through == 19


def _history_with_line(earlier: int) -> List[Message]:
    line = Message(role="system", content=earlier_turns_text(earlier), metadata={"source": EARLIER_TURNS_SOURCE})
    return [Message(role="system", content="agent prompt"), line, *_turn(earlier + 1),
            Message(role="user", content="the question being answered")]


def test_the_summary_goes_just_before_the_earlier_turns_line(conversation, monkeypatch: pytest.MonkeyPatch) -> None:
    memory = _Memory(EarlierSummary(covers_through=39, sections={"instructions": ["Always answer in French."],
                                                                 "files": ["docs/plan.md: the plan"]}))
    state = ContextPipelineState(messages=_history_with_line(39), context_info={"earlier_turns": 39})
    out = EarlierTurnsSummaryProvider().apply(state, data=None, motet=_motet(memory), logger=_LOGGER)
    assert [m.metadata.get("source") if m.metadata else None for m in out.messages[:3]] == [
        None, EARLIER_SUMMARY_SOURCE, EARLIER_TURNS_SOURCE]
    text = out.messages[1].content
    assert text.startswith("Summary of turns 1-39 of this conversation")
    assert "The person's instructions, word for word:\n- Always answer in French." in text
    assert "Decisions" not in text  # an empty section is left out
    assert out.context_info["earlier_summary"]["outcome"] == "current"
    assert out.context_info["token_count"] > 0


def test_no_left_out_turns_means_no_summary_and_no_read() -> None:
    memory = _Memory()
    memory.earlier_turns_summary = None  # a read would fail
    state = ContextPipelineState(messages=[Message(role="user", content="hi")], context_info={"earlier_turns": 0})
    out = EarlierTurnsSummaryProvider().apply(state, data=None, motet=_motet(memory), logger=_LOGGER)
    assert len(out.messages) == 1 and "earlier_summary" not in out.context_info


def test_a_summary_step_that_raises_leaves_the_line_only(conversation) -> None:
    class _Broken(_Memory):
        def earlier_turns_summary(self, conversation_id: str, *, motet_context: Any = None) -> None:
            raise ConnectionError("valkey unreachable")

    state = ContextPipelineState(messages=_history_with_line(39), context_info={"earlier_turns": 39})
    out = EarlierTurnsSummaryProvider().apply(state, data=None, motet=_motet(_Broken()), logger=_LOGGER)
    assert [m.metadata.get("source") for m in out.messages if m.role == "system" and m.metadata] == [
        EARLIER_TURNS_SOURCE]
    assert out.context_info["earlier_summary"]["outcome"] == "error"


def test_the_summarizer_reads_tool_calls_but_never_tool_results() -> None:
    meta = {TURN_SEQUENCE_KEY: 7}
    call = ToolCallRequest(call_id="c", tool_name="core.write_file", arguments_json='{"path": "src/app.py"}')
    messages = [Message(role="user", content="save it", metadata=dict(meta)),
                Message(role="assistant", content="", tool_calls_canonical=[call], metadata=dict(meta)),
                Message(role="tool", content="SECRET TOOL OUTPUT", tool_call_id="c", metadata=dict(meta)),
                Message(role="assistant", content="Saved.", metadata=dict(meta))]
    [(first, last, text)] = turn_chunks(messages)
    assert (first, last) == (7, 7)
    assert text == 'Turn 7\nUser: save it\nTool call: core.write_file {"path": "src/app.py"}\nAssistant: Saved.'


def test_instructions_keep_the_persons_words_and_a_refusal_is_an_error() -> None:
    sections = parse_sections(_answer(instructions=["Never  use   tables.\nKeep it short."],
                                      names=["  ticket   ENG-42  "]), "stop")
    assert sections["instructions"] == ["Never  use   tables.\nKeep it short."]
    assert sections["names"] == ["ticket ENG-42"]
    with pytest.raises(ValueError):
        parse_sections(_answer(), "refusal")
    with pytest.raises(ValueError):
        parse_sections('{"something": "else"}', "stop")


def test_the_request_names_the_turns_and_leaves_out_an_empty_previous_record() -> None:
    request = json.loads(summary_request(EarlierSummary(covers_through=19), (20, 39, "Turn 20"))[-1].content)
    assert request == {"turns": "20-39", "transcript": "Turn 20"}


def test_the_row_is_filed_under_its_conversation_and_reads_back() -> None:
    from tests.unit.core.memory.test_conversation_turns_index import _store

    store = _store()
    identity = SimpleNamespace(tenant_id="acme", project_id="default", principal_id="ada")
    summary = EarlierSummary(covers_through=39, sections={"decisions": ["Use Postgres."]}, refresh_failed_at=5.0)
    store.upsert(earlier_summary_row(identity, "c1", summary))
    back = read_earlier_summary(store, "c1")
    assert back is not None and back.covers_through == 39 and back.refresh_failed_at == 5.0
    assert back.sections["decisions"] == ["Use Postgres."]
    store.clear_conversation("c1")
    assert read_earlier_summary(store, "c1") is None


def test_the_store_reads_a_conversations_turns_by_sequence_range() -> None:
    from tests.unit.core.memory.test_conversation_turns_index import _store, _tool_heavy_conversation

    store = _store()
    _tool_heavy_conversation(store, turns=30, tools_a_turn=3)
    assert [i.id for i in store.turns_between("c1", 12, 15)] == ["turn-012", "turn-013", "turn-014", "turn-015"]
    assert store.turns_between("c1", 15, 12) == []
