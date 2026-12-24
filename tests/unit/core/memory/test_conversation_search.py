"""
Motet - Conversation search over a person's own exchanges (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    The in-memory stack of the recall experience test, with exchange rows
    written the way a finished turn writes them (``write_exchange``):

    1. Search: an exchange is found by meaning, by a keyword detail, by
       what the agent said ("what did you tell me about..."), through a
       fact's evidence turn and through its conversation's summary; a
       conversation with only a summary answers with a ``summary`` passage.
       Passages are labelled ``you`` / ``agent`` with the conversation's
       title and date. A question about what was said then keeps to its
       date window; another date phrase ranks the window's exchanges first
       and fills from outside it (``asks_when_said`` tells them apart).
       One result per conversation; records within ``SEARCH_NEAR_BEST`` of
       the best are kept once one clears a floor, and none clearing finds
       nothing;
       another person's and another project's exchanges never come back;
       ``exclude_conversation`` leaves one conversation out; with vector
       memory off the newest exchanges are scored by keywords; an empty
       question raises. ``since`` / ``until`` are the window instead of the
       question's date words (naive is UTC; ``since`` must come first).
    2. Exchange rows are never claims: ``hybrid_retrieve`` (current only or
       with superseded facts), the turn's facts block and
       ``core.memory_recall`` never return them.
    3. ``clear_conversation_search_rows`` deletes only that conversation's
       exchange rows and summary of the caller, in KV and in the vector
       index, and the conversation then has no summary to read.
    4. ``core.memory_index_exchange``: memory off, the conversation's
       "don't remember" switch and an empty turn write nothing; a turn
       indexed twice writes one row with one id. ``after_turn`` queues
       nothing with memory off.
    5. ``core.conversation_search`` leaves the calling conversation out
       unless ``include_current`` and passes ``since`` / ``until``; the
       agent tool formats passages with who said them and marks a result
       from outside the query's dates.
    6. A search of one conversation returns its exchanges with the text of
       both sides in the order said, shelved or not, and never another
       person's.
    7. ``core.conversation_get`` returns the conversation's summary to its
       owner (sentences with their fact ids, when it was written), None
       before there is one and after "don't remember this chat"; another
       person's conversation is refused.

Dependencies:
    - tests.unit.core.memory.test_memory_recall_experience: _World (stores, vector stand-in)
    - motet.core.memory.conversation_search: write_exchange, search_conversations
    - motet.core.memory.summaries: run_summary (summary rows)
    - motet.core.commands.builtin.memory, memory_extraction: the commands
    - motet.core.tools.builtin.conversation_search: the agent tool

Usage:
    pytest tests/unit/core/memory/test_conversation_search.py -q

Notes:
    - The vector stand-in is a bag-of-words cosine, so "by meaning" here
      means shared content words; the stand-in applies the real index's
      ``memory_type`` and ``at`` filters.
    - The conversation registry (titles, the "don't remember" switch) is
      the world's in-memory Valkey.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from motet.core.commands.builtin import memory as memory_commands
from tests.fixtures.conversation_turns import chat_turns
from motet.core.commands.builtin import memory_extraction as extraction_commands
from motet.core.commands.command_data_classes import ConversationSearchData, MemoryIndexExchangeData
from motet.core.memory import conversation_search as cs
from motet.core.memory import summaries as sm
from motet.core.memory.policy import resolve
from tests.unit.core.memory.test_memory_recall_experience import PERSON, TENANT, _World

NOW = datetime(2026, 10, 14, 15, 30, tzinfo=timezone.utc)
CHAT_POLICY = resolve(None, project_id="default", agent_id="core.default", agent_extraction_default=True)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()
    monkeypatch.setattr("motet.core.conversations.registry._client", lambda: w.redis)
    return w


@pytest.fixture
def keyword_world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World(with_vector=False)
    monkeypatch.setattr("motet.core.conversations.registry._client", lambda: w.redis)
    return w


def _at(days_ago: float) -> float:
    return (NOW - timedelta(days=days_ago)).timestamp()


def _title(conversation_id: str, title: str, principal_id: str = PERSON, project_id: str = "default") -> None:
    from motet.core.conversations.registry import _put_entry_sync

    _put_entry_sync(project_id, TENANT, principal_id, {"id": conversation_id, "title": title})


def _exchange(world: _World, conversation_id: str, turn_id: str, user: str, agent: str, *, days_ago: float = 2,
              principal_id: str = PERSON, project_id: str = "default") -> str:
    ctx = world.context(conversation_id, project_id=project_id, principal_id=principal_id)
    ctx.task_id = turn_id
    row_id = cs.write_exchange(world.manager, ctx, conversation_id=conversation_id, turn_id=turn_id,
                               user_text=user, agent_text=agent, at=_at(days_ago))
    assert row_id == cs.exchange_id(conversation_id, turn_id)
    return row_id


def _search(world: _World, question: str, *, conversation_id: str = "conv-now", principal_id: str = PERSON,
            project_id: str = "default", **kwargs: Any) -> Dict[str, Any]:
    ctx = world.context(conversation_id, project_id=project_id, principal_id=principal_id)
    only = kwargs.pop("only_conversation", None)
    if only:
        return cs.search_one_conversation(world.manager, ctx, question, only, **kwargs)
    return cs.search_conversations(world.manager, ctx, question, now=NOW, **kwargs)


def _conversations(found: Dict[str, Any]) -> List[str]:
    return [r["conversation_id"] for r in found["results"]]


def _passages(result: Dict[str, Any]) -> Dict[str, str]:
    return {p["speaker"]: p["text"] for p in result["passages"]}


def _boat(world: _World, **kwargs: Any) -> str:
    return _exchange(world, "conv-boat", "t1", "Should we buy the blue boat or the red sailboat?",
                     "The blue boat fits your budget of 9000 euros. Let's take the blue boat.", **kwargs)


# --- search ---


def test_an_exchange_is_found_by_meaning_with_both_sides_labelled(world: _World) -> None:
    boat = _boat(world)
    _exchange(world, "conv-egg", "t1", "How long do I boil an egg?", "About nine minutes for hard boiled.")
    _title("conv-boat", "Boat shopping")

    found = _search(world, "what did we decide about the boat?")

    [result] = found["results"]
    assert result["memory_id"] == boat and result["conversation_id"] == "conv-boat"
    assert result["title"] == "Boat shopping" and result["date"] == "2026-10-12"
    assert result["at"].startswith("2026-10-12T15:30:00")
    assert _passages(result) == {"you": "Should we buy the blue boat or the red sailboat?",
                                 "agent": "The blue boat fits your budget of 9000 euros."}
    assert "exchange" in result["via"] and found["date_range"] is None
    assert found["searched"]["knn_hits"] == 2


def test_a_keyword_detail_finds_the_sentence_that_holds_it(world: _World) -> None:
    _exchange(world, "conv-sail", "t1", "Where do I leave the boat over the winter in Portugal this year?",
              "Many owners use dry storage inland because it is cheaper over the winter months. "
              "Your marina slip is number 42 at Cascais. Remember to book the haul-out early in October.")

    [result] = _search(world, "my marina slip")["results"]

    assert _passages(result)["agent"] == "Your marina slip is number 42 at Cascais."


def test_what_the_agent_said_is_reachable(world: _World) -> None:
    _exchange(world, "conv-troia", "t1", "How do I get to Troia?",
              "Take the ferry from Setubal. The ferry schedule runs every hour from seven.")

    [result] = _search(world, "what did you tell me about the ferry schedule?")["results"]

    assert result["conversation_id"] == "conv-troia"
    assert _passages(result)["agent"] == "The ferry schedule runs every hour from seven."


def test_a_facts_evidence_turn_brings_in_its_exchange(world: _World) -> None:
    move = _exchange(world, "conv-move", "turn-move", "Booked the flights for March, finally!",
                     "Congratulations, enjoy the trip.")
    assert _search(world, "am I moving to Lisbon?")["results"] == []

    ctx = world.context("conv-move")
    ctx.task_id = "turn-move"
    world.remember(ctx, "You are moving to Lisbon", subject="home city", kind="plan")

    [result] = _search(world, "am I moving to Lisbon?")["results"]
    assert result["memory_id"] == move and "fact" in result["via"]
    assert _passages(result)["you"] == "Booked the flights for March, finally!"


def test_a_summary_hit_brings_in_its_conversations_exchanges(world: _World) -> None:
    flat = _exchange(world, "conv-flat", "t1", "Which one should we pick?", "Take the second listing, it has the garden.")
    ctx = world.context("conv-flat")
    sm.run_summary(world.manager, ctx, "conv-flat", chat_turns("Which one should we pick?", "The second one"),
                   call_model=lambda _m, _c: (json.dumps({"sentences": [
                       {"text": "The user picked a Porto apartment.", "facts": []}]}), "stop", 0.0))

    found = _search(world, "the Porto apartment")

    assert found["results"][0]["memory_id"] == flat
    assert "summary" in found["results"][0]["via"]
    assert _passages(found["results"][0])["agent"] == "Take the second listing, it has the garden."
    assert found["searched"]["summary_hits"] == 1


def test_a_conversation_with_only_a_summary_answers_with_it(world: _World) -> None:
    ctx = world.context("conv-trip")
    sm.run_summary(world.manager, ctx, "conv-trip", chat_turns("Plan a weekend in Porto", "Book the train"),
                   call_model=lambda _m, _c: (json.dumps({"sentences": [
                       {"text": "The user planned a weekend in Porto.", "facts": []}]}), "stop", 0.0))
    _title("conv-trip", "Porto weekend")

    [result] = _search(world, "weekend in Porto")["results"]

    assert result["memory_id"] == sm.summary_id("conv-trip") and result["via"] == ["summary"]
    assert result["title"] == "Porto weekend"
    assert result["passages"] == [{"speaker": "summary", "text": "You planned a weekend in Porto."}]
    assert _search(world, "weekend in Porto", exclude_conversation="conv-trip")["results"] == []


def test_a_question_about_what_was_said_then_keeps_to_its_window(world: _World) -> None:
    recent = _exchange(world, "conv-a", "t1", "What about the blue boat?", "The blue boat is still for sale.",
                       days_ago=1)
    old = _exchange(world, "conv-b", "t1", "Is the blue boat any good?", "The blue boat has a new engine.",
                    days_ago=20)

    found = _search(world, "what did we say yesterday about the blue boat?")

    assert [r["memory_id"] for r in found["results"]] == [recent]
    assert found["date_range"] == {"phrase": "yesterday", "start": "2026-10-13T00:00:00+00:00",
                                   "end": "2026-10-14T00:00:00+00:00"}
    assert {r["memory_id"] for r in _search(world, "the blue boat")["results"]} == {recent, old}


def test_another_date_phrase_ranks_its_window_first_and_fills_from_outside(world: _World) -> None:
    recent = _exchange(world, "conv-a", "t1", "What about the blue boat?", "The blue boat is still for sale.",
                       days_ago=1)
    old = _exchange(world, "conv-b", "t1", "Is the blue boat any good?", "The blue boat has a new engine.",
                    days_ago=20)

    # The person may mention last month's boat on another day: the window's exchange first, then the other.
    assert [r["memory_id"] for r in _search(world, "the blue boat last month")["results"]] == [old, recent]
    assert [r["memory_id"] for r in _search(world, "the blue boat yesterday")["results"]] == [recent, old]


@pytest.mark.parametrize("question, when_said", [
    ("what did we decide last week about the boat?", True),
    ("what did you tell me yesterday about visas?", True),
    ("what did I tell you in August?", True),
    ("the chat we had last month about tents", True),
    ("what did I buy last Thursday?", False),
    ("how many weddings did I go to in December?", False),
    ("which tent did I take to the lake last month?", False),
    ("What did you recommend for dinner yesterday?", True),
    ("In our conversation last week, what came up?", True),
    ("How much cashback did I earn at SaveMart last Thursday?", False),
    ("What gardening-related activity did I do two weeks ago?", False),
])
def test_asks_when_said_tells_the_conversation_from_the_event(question: str, when_said: bool) -> None:
    assert cs.asks_when_said(question) is when_said


def test_one_result_per_conversation_its_best_exchange(world: _World) -> None:
    best = _exchange(world, "conv-a", "t1", "Should we buy the blue boat?", "The blue boat fits your budget.")
    _exchange(world, "conv-a", "t2", "Should we buy the blue boat's trailer too?", "The blue boat's trailer is extra.")
    other = _exchange(world, "conv-b", "t1", "Is the blue boat any good?", "The blue boat has a new engine.")

    found = _search(world, "should we buy the blue boat?")

    assert [r["memory_id"] for r in found["results"]] == [best, other]
    scored = cs.score_candidates(world.manager, world.context("conv-now", project_id="default", principal_id=PERSON),
                                 "should we buy the blue boat?", now=NOW).exchanges
    assert sum(1 for entry in scored if entry.clears) == 3  # the trailer exchange cleared, and was folded into conv-a


def test_records_near_the_best_are_kept_and_none_without_a_record_clearing_a_floor(world: _World) -> None:
    from dataclasses import replace

    from motet.core.memory.floors import floors

    _exchange(world, "conv-a", "t1", "Which tent did I take to the lake?", "You took the green tent to the lake.")
    _exchange(world, "conv-c", "t1", "My sister visited the lake.", "Nice weekend.")
    _exchange(world, "conv-b", "t1", "I packed the tent and stove.", "Good, the stove fits.")
    question = "which tent did I take to the lake?"
    wide = replace(floors(), search_min_similarity=-1.0, search_min_score=-1.0)
    with patch.object(cs, "floors", lambda: wide):
        scores = {r["conversation_id"]: r["score"] for r in _search(world, question)["results"]}
    top = scores["conv-a"]
    # Only the best clears the floor; the margin reaches the lake visit and not the stove.
    margin = top - (scores["conv-c"] + scores["conv-b"]) / 2
    only_best = replace(floors(), search_min_similarity=1.1, search_min_score=top)
    with patch.object(cs, "floors", lambda: only_best), patch.object(cs, "SEARCH_KEYWORD_ALONE", 1.1), \
            patch.object(cs, "SEARCH_NEAR_BEST", margin):
        assert _conversations(_search(world, question)) == ["conv-a", "conv-c"]
    nothing = replace(only_best, search_min_score=top + 0.01)
    with patch.object(cs, "floors", lambda: nothing), patch.object(cs, "SEARCH_KEYWORD_ALONE", 1.1), \
            patch.object(cs, "SEARCH_NEAR_BEST", 1.0):
        assert _search(world, question)["results"] == []


def test_another_persons_and_another_projects_exchanges_never_come_back(world: _World) -> None:
    mine = _boat(world)
    _exchange(world, "conv-grace", "g1", "Should we buy the blue boat?", "The blue boat fits.", principal_id="grace")
    _exchange(world, "conv-staging", "s1", "Should we buy the blue boat?", "The blue boat fits.",
              project_id="staging")

    assert [r["memory_id"] for r in _search(world, "the blue boat")["results"]] == [mine]
    assert _conversations(_search(world, "the blue boat", principal_id="grace")) == ["conv-grace"]
    assert _conversations(_search(world, "the blue boat", project_id="staging")) == ["conv-staging"]


def test_exclude_conversation_leaves_that_conversation_out(world: _World) -> None:
    _boat(world)
    _exchange(world, "conv-boat-2", "t1", "Is the blue boat still for sale?", "Yes, the blue boat is for sale.")

    assert set(_conversations(_search(world, "the blue boat"))) == {"conv-boat", "conv-boat-2"}
    assert _conversations(_search(world, "the blue boat", exclude_conversation="conv-boat")) == ["conv-boat-2"]


def test_limit_caps_the_results(world: _World) -> None:
    for i in range(4):
        _exchange(world, f"conv-{i}", "t1", "Tell me about the blue boat", f"The blue boat, take {i}.")
    assert len(_search(world, "the blue boat", limit=2)["results"]) == 2


def test_with_vector_memory_off_the_newest_exchanges_are_scored_by_keywords(keyword_world: _World) -> None:
    boat = _boat(keyword_world)
    _exchange(keyword_world, "conv-egg", "t1", "How long do I boil an egg?", "About nine minutes.")
    _exchange(keyword_world, "conv-grace", "g1", "The blue boat budget?", "Blue boat, small budget.",
              principal_id="grace")

    found = _search(keyword_world, "blue boat budget")

    assert [(r["memory_id"], r["via"]) for r in found["results"]] == [(boat, ["recent", "term"])]
    assert found["searched"]["knn_hits"] == 0


def _shelve(world: _World, monkeypatch: pytest.MonkeyPatch, row_id: str, conversation_id: str) -> List[Dict[str, Any]]:
    """Take ``row_id``'s exchange out of Valkey as shelving does, and have the platform's detailed search return it;
    the calls the seat makes are recorded."""
    import time

    from motet.core.conversations import shelf
    from motet.core.distributed.tenant_keys import tenant_key

    logical = f"mem:default:{row_id}"
    sealed = world.redis.hgetall(tenant_key(TENANT, logical))
    world.manager._scoped_kv_store(world.context("conv-now")).delete(row_id)
    world.vector.rows.pop(row_id, None)
    world.redis.hset(tenant_key(TENANT, f"conv:default:{PERSON}"), conversation_id,
                     json.dumps({"id": conversation_id, "updated_at": time.time() - 40 * 86400}))
    world.redis.set(tenant_key(TENANT, shelf.shelved_logical("default", conversation_id)), "{}")
    world.vector.query_vector = lambda text, **_k: b"\0" * 12
    calls: List[Dict[str, Any]] = []

    def search_older(tenant_id: str, project_id: str, principal_id: str, query_vector: bytes, *, limit: int,
                     at_from: Any = None, at_to: Any = None) -> Any:
        calls.append({"principal_id": principal_id, "limit": limit, "at_from": at_from, "at_to": at_to})
        return [(logical, sealed, 0.9)], {"conversations": 1, "scanned": 1, "skipped": 0, "capped": False}

    monkeypatch.setattr(shelf, "search_older", search_older)
    return calls


def test_the_detailed_search_runs_on_its_own_when_nothing_else_answers(world: _World,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    boat = _boat(world, days_ago=60)
    _exchange(world, "conv-egg", "t1", "How long do I boil an egg?", "About nine minutes for hard boiled.")
    calls = _shelve(world, monkeypatch, boat, "conv-boat")

    found = _search(world, "what did we decide about the boat?")

    [result] = found["results"]
    assert result["memory_id"] == boat and result["via"] == ["older"]
    assert _passages(result)["agent"] == "The blue boat fits your budget of 9000 euros."
    assert found["older"]["available"] and found["older"]["searched"] and found["older"]["scanned"] == 1
    assert calls == [{"principal_id": PERSON, "limit": cs.SEARCH_CANDIDATES, "at_from": None, "at_to": None}]


def test_the_detailed_search_waits_to_be_asked_when_the_search_answers(world: _World,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    boat = _boat(world, days_ago=60)
    _exchange(world, "conv-boat2", "t1", "Is the blue boat still for sale?", "Yes, the blue boat is still listed.")
    calls = _shelve(world, monkeypatch, boat, "conv-boat")

    found = _search(world, "what did we decide about the blue boat?")
    assert _conversations(found) == ["conv-boat2"] and calls == []
    assert found["older"] == {"available": True, "searched": False, "refused": None}

    asked = _search(world, "what did we decide about the blue boat?", include_older=True)
    assert set(_conversations(asked)) == {"conv-boat", "conv-boat2"} and len(calls) == 1


def test_a_refused_detailed_search_leaves_the_search_its_answer(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.tenant_keys import tenant_key

    boat = _boat(world, days_ago=60)
    calls = _shelve(world, monkeypatch, boat, "conv-boat")
    world.redis.zadd(tenant_key(TENANT, "conv:older_search:running"), {f"x|{PERSON}": 4_000_000_000.0})

    found = _search(world, "what did we decide about the boat?")
    assert found["results"] == [] and calls == []
    assert found["older"] == {"available": True, "searched": False, "refused": "person"}


def test_without_shelved_conversations_there_is_no_detailed_search(world: _World,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    found = _search(world, "what did we decide about the boat?", include_older=True)
    assert found["results"] == [] and found["older"] == {"available": False, "searched": False, "refused": None}


def test_an_identifier_said_once_is_a_candidate_through_the_term_index(world: _World) -> None:
    """The sealed term index names the exchange that holds a ticket number, whatever the embedding made of it."""
    ticket = _exchange(world, "conv-ticket", "t1", "The third-floor printer is jammed again, raise a ticket?",
                       "Done: ticket SUP-88213 is open with facilities.")
    _exchange(world, "conv-lunch", "t1", "Any good lunch places near the office?", "The Thai place on Bridge Street.")
    _exchange(world, "conv-grace", "g1", "My ticket SUP-88213 update?", "Still open.", principal_id="grace")

    found = _search(world, "SUP-88213")

    assert [r["memory_id"] for r in found["results"]] == [ticket]  # grace's exchange is never a result
    assert "term" in found["results"][0]["via"]
    # The index holds handles, never the number.
    index_keys = list(world.redis.scan_iter(match="*:tidx:*"))
    assert index_keys and not any("88213" in k.lower() for k in index_keys)
    assert not any("88213" in str(m).lower() for k in index_keys for m in (world.redis.zrange(k, 0, -1) or []))
    # A row deleted behind the index's back: the next search drops it and removes its postings.
    world.redis.delete(f"{TENANT}:mem:default:{ticket}")
    docs = f"{TENANT}:tidx:default:exchange:docs"
    assert world.redis.zscore(docs, ticket) is not None
    assert _search(world, "SUP-88213")["results"] == []
    assert world.redis.zscore(docs, ticket) is None


@pytest.mark.parametrize("question", ["", "   "])
def test_an_empty_question_raises(world: _World, question: str) -> None:
    with pytest.raises(ValueError):
        _search(world, question)


def test_the_managers_search_uses_the_callers_identity(world: _World) -> None:
    _boat(world)
    ctx = world.context("conv-now")
    found = world.manager.search_conversations("the blue boat", motet_context=ctx)
    assert _conversations(found) == ["conv-boat"]
    assert world.manager.search_conversations("the blue boat", motet_context=ctx,
                                              exclude_conversation="conv-boat")["results"] == []


# --- exchange rows are never claims ---


def test_exchange_rows_are_never_recalled_as_facts(world: _World) -> None:
    exchange = _exchange(world, "conv-a", "t1", "I am vegetarian, any restaurant ideas?",
                         "Since you are vegetarian, try the vegetarian restaurant Ao 26.")
    fact = world.remember(world.context("conv-a"), "You are vegetarian")
    ctx = world.context("conv-b")

    for current_only in (True, False):
        ids = [m.id for m in world.manager.hybrid_retrieve("vegetarian restaurant", motet_context=ctx,
                                                           current_only=current_only)]
        assert ids == [fact], (current_only, ids)
    recalled = world.manager.recall_for_turn("vegetarian restaurant ideas?", motet_context=ctx)
    assert [m.id for m in recalled["recalled"]] == [fact]
    block = world.injected(ctx, "Any vegetarian restaurant ideas?") or ""
    assert "You are vegetarian" in block and "Ao 26" not in block and "restaurant ideas" not in block
    assert [h["id"] for h in world.search(ctx, "vegetarian restaurant")] == [fact]
    assert exchange in world.vector.rows  # indexed, for conversation search only


def test_superseded_recall_still_reads_only_fact_rows(world: _World) -> None:
    _exchange(world, "conv-a", "t1", "Where did I live before Lisbon?", "You lived in Boston before Lisbon.")
    boston = world.remember(world.context("conv-a"), "You live in Boston", subject="home city", kind="profile")
    lisbon = world.remember(world.context("conv-a"), "You live in Lisbon", subject="home city", kind="profile")

    ids = {m.id for m in world.manager.hybrid_retrieve("live in Boston Lisbon", motet_context=world.context("conv-b"),
                                                       current_only=False)}
    assert ids == {boston, lisbon}


# --- "don't remember this chat" clears the conversation's exchanges ---


def test_clearing_a_conversations_search_rows_deletes_only_the_callers_rows_there(world: _World) -> None:
    a1 = _exchange(world, "conv-a", "t1", "Blue boat?", "The blue boat.")
    a2 = _exchange(world, "conv-a", "t2", "Red boat?", "The red boat.")
    b1 = _exchange(world, "conv-b", "t1", "Green boat?", "The green boat.")
    grace = _exchange(world, "conv-a", "g1", "Grace's boat?", "Grace's boat.", principal_id="grace")
    fact = world.remember(world.context("conv-a"), "You like blue boats")
    ctx = world.context("conv-a")
    sm.run_summary(world.manager, ctx, "conv-a", chat_turns("Blue boat?", "Or the red one?"),
                   call_model=lambda _m, _c: (json.dumps({"sentences": [
                       {"text": "The user compared boats.", "facts": []}]}), "stop", 0.0))
    summary = sm.summary_id("conv-a")

    assert world.manager.conversation_summary("conv-a", motet_context=ctx)["text"] == "You compared boats."
    assert world.manager.clear_conversation_search_rows(conversation_id="conv-a", motet_context=ctx) == 3

    kv = world.manager._scoped_kv_store(ctx)
    for gone in (a1, a2, summary):
        assert kv.get(gone) is None and gone not in world.vector.rows, gone
    assert world.manager.conversation_summary("conv-a", motet_context=ctx) is None
    for kept in (b1, grace, fact):
        assert kv.get(kept) is not None and kept in world.vector.rows, kept
    assert world.manager.clear_conversation_search_rows(conversation_id="conv-a", motet_context=ctx) == 0


# --- core.memory_index_exchange ---


def _index(world: _World, *, policy: Any = CHAT_POLICY, allows: bool = True, conversation_id: str = "conv-a",
           **data: Any) -> Dict[str, Any]:
    ctx = world.context(conversation_id)
    ctx.task_id = "task-1"
    fields = {"user_texts": ["Should we buy the blue boat?"], "agent_text": "Take the blue boat.",
              "turn_id": "turn-1", "at": _at(1), "agent_id": "core.default", **data}
    with patch.object(extraction_commands, "_policy", return_value=policy), \
            patch.object(extraction_commands, "_conversation_allows", return_value=allows):
        return extraction_commands.index_exchange(ctx, MemoryIndexExchangeData(**fields))


def test_indexing_an_exchange_writes_one_row_with_a_stable_id(world: _World) -> None:
    first = _index(world)
    assert first == {"outcome": "stored", "memory_id": cs.exchange_id("conv-a", "turn-1")}
    assert _index(world, agent_text="Take the blue boat, really.") == first

    kv = world.manager._scoped_kv_store(world.context("conv-a"))
    rows = kv.by_conversation("conv-a", types=[cs.EXCHANGE_TYPE])
    assert [r.id for r in rows] == [first["memory_id"]]
    row = rows[0]
    assert cs.exchange_sides(row) == ("Should we buy the blue boat?", "Take the blue boat, really.")
    assert row.metadata["at"] == _at(1) and row.metadata["turn_id"] == "turn-1"
    assert row.scope_type == "conversation" and row.principal_id == PERSON and row.fact is None
    assert first["memory_id"] in world.vector.rows


def test_the_turns_task_id_is_the_turn_when_none_is_given(world: _World) -> None:
    assert _index(world, turn_id="")["memory_id"] == cs.exchange_id("conv-a", "task-1")


@pytest.mark.parametrize("case, expected", [
    ("off", "off"), ("conversation_off", "conversation_off"), ("empty", "empty"),
    ("no_conversation", "no_conversation"),
])
def test_indexing_writes_nothing_it_must_not(world: _World, case: str, expected: str) -> None:
    policy = CHAT_POLICY.model_copy(update={"memory": False}) if case == "off" else CHAT_POLICY
    extra: Dict[str, Any] = {"user_texts": [], "agent_text": "  "} if case == "empty" else {}
    result = _index(world, policy=policy, allows=case != "conversation_off",
                    conversation_id="" if case == "no_conversation" else "conv-a", **extra)
    assert result == {"outcome": expected}
    assert not [r for r in world.vector.rows.values() if r.type == cs.EXCHANGE_TYPE]


def test_the_after_turn_command_queues_nothing_with_memory_off(world: _World) -> None:
    from motet.core.commands.command_data_classes import MemoryAfterTurnData

    ctx = world.context("conv-a")
    dispatched: List[Any] = []
    ctx.dispatch = lambda pairs: dispatched.extend(pairs)
    with patch.object(extraction_commands, "_policy", return_value=CHAT_POLICY.model_copy(update={"memory": False})):
        queued = extraction_commands.run_after_turn(ctx, MemoryAfterTurnData(
            user_texts=["I'm vegetarian."], assistant_response="Noted.", agent_id="core.default"))
    assert dispatched == [] and queued["skipped"] == "memory_off" and queued["exchange"] is False


def test_the_index_command_runs_the_body_for_its_context(world: _World) -> None:
    ctx = world.context("conv-a")
    ctx.task_id = "turn-7"
    with patch.object(extraction_commands, "get_motet_context", return_value=ctx), \
            patch.object(extraction_commands, "_policy", return_value=CHAT_POLICY), \
            patch.object(extraction_commands, "_conversation_allows", return_value=True):
        out = extraction_commands.memory_index_exchange.__wrapped__(
            MemoryIndexExchangeData(user_texts=["Blue boat?"], agent_text="Yes."))
    assert out == {"outcome": "stored", "memory_id": cs.exchange_id("conv-a", "turn-7")}


def test_since_and_until_are_the_window_and_date_words_stay_words(world: _World) -> None:
    _exchange(world, "conv-old", "t1", "Should we buy the blue boat?", "The blue boat fits.", days_ago=20)
    _exchange(world, "conv-new", "t2", "Is the blue boat still the plan?", "Yes, the blue boat.", days_ago=2)

    found = _search(world, "the blue boat", since=NOW - timedelta(days=5))
    assert _conversations(found) == ["conv-new"]
    assert found["date_range"]["phrase"] is None and found["date_range"]["end"] is None
    naive_until = (NOW - timedelta(days=10)).replace(tzinfo=None)  # naive is UTC
    assert _conversations(_search(world, "the blue boat", until=naive_until)) == ["conv-old"]
    # With bounds given, "yesterday" is not a window: the old exchange inside the bounds is still found.
    assert _conversations(_search(world, "the blue boat yesterday", since=NOW - timedelta(days=30),
                                  until=NOW - timedelta(days=10))) == ["conv-old"]
    with pytest.raises(ValueError, match="since must be before until"):
        _search(world, "the blue boat", since=NOW, until=NOW - timedelta(days=1))


# --- core.conversation_search and the agent tool ---


def _command(world: _World, conversation_id: str, **data: Any) -> Dict[str, Any]:
    ctx = world.context(conversation_id)
    with patch.object(memory_commands, "get_motet_context", return_value=ctx):
        return memory_commands.conversation_search.__wrapped__(ConversationSearchData(**data))


def test_the_command_leaves_the_calling_conversation_out_unless_asked(world: _World) -> None:
    _boat(world)
    _exchange(world, "conv-now", "t1", "And the blue boat?", "The blue boat again.")

    assert _conversations(_command(world, "conv-now", query="the blue boat")) == ["conv-boat"]
    assert set(_conversations(_command(world, "conv-now", query="the blue boat", include_current=True))) == {
        "conv-boat", "conv-now"}


def test_the_command_passes_since_and_until(world: _World) -> None:
    _exchange(world, "conv-old", "t1", "Should we buy the blue boat?", "The blue boat fits.", days_ago=20)
    _exchange(world, "conv-new", "t2", "Is the blue boat still the plan?", "Yes, the blue boat.", days_ago=2)
    since = (NOW - timedelta(days=30)).isoformat()
    until = (NOW - timedelta(days=10)).isoformat()

    assert _conversations(_command(world, "conv-now", query="the blue boat", since=since, until=until)) == ["conv-old"]


def _summarize(world: _World, conversation_id: str, *sentences: Dict[str, Any], principal_id: str = PERSON) -> None:
    ctx = world.context(conversation_id, principal_id=principal_id)
    report = sm.run_summary(world.manager, ctx, conversation_id, chat_turns("Blue boat?", "Or the red one?"),
                            call_model=lambda _m, _c: (json.dumps({"sentences": list(sentences)}), "stop", 0.0))
    assert report.outcome == "stored", report


def _get(world: _World, conversation_id: str, *, principal_id: str = PERSON, owner: str = PERSON) -> Dict[str, Any]:
    """``core.conversation_get`` as ``principal_id`` for a conversation ``owner`` owns."""
    from motet.core.commands.builtin import conversation as conversation_commands
    from motet.core.commands.command_data_classes import GetConversationData
    from motet.core.conversations.ownership import ConversationAccessDenied

    def authorize(**kwargs: Any) -> str:
        if kwargs["principal_id"] != owner:
            raise ConversationAccessDenied(conversation_id=conversation_id, principal_id=kwargs["principal_id"])
        return owner

    ctx = world.context("conv-now", principal_id=principal_id)
    with patch.object(conversation_commands, "get_motet_context", return_value=ctx), \
            patch.object(conversation_commands, "authorize_conversation_access_sync", authorize), \
            patch.object(conversation_commands, "get_conversation_owner_sync", return_value=owner):
        return conversation_commands.conversation_get.__wrapped__(GetConversationData(conversation_id=conversation_id))


def test_conversation_get_returns_the_summary_for_its_owner(world: _World) -> None:
    fact = world.remember(world.context("conv-boat"), "You chose the blue boat")
    _summarize(world, "conv-boat", {"text": "The user chose the blue boat.", "facts": ["f1"]},
               {"text": "The user set a budget of 9000 euros.", "facts": []})

    summary = _get(world, "conv-boat")["summary"]
    assert summary["text"] == "You chose the blue boat. You set a budget of 9000 euros."
    assert [s["text"] for s in summary["sentences"]] == ["You chose the blue boat.", "You set a budget of 9000 euros."]
    assert summary["sentences"][0]["fact_ids"] == [fact] and summary["sentences"][1]["fact_ids"] == []
    assert datetime.fromisoformat(summary["summarized_at"]).tzinfo is not None
    # Not yet quiet (no summary row): None, and the conversation still answers.
    assert _get(world, "conv-new")["summary"] is None


def test_a_dont_remember_conversation_has_no_summary(world: _World) -> None:
    _summarize(world, "conv-secret", {"text": "The user planned a surprise party.", "facts": []})
    assert _get(world, "conv-secret")["summary"] is not None

    world.manager.clear_conversation_search_rows(conversation_id="conv-secret",
                                                 motet_context=world.context("conv-secret"))
    assert _get(world, "conv-secret")["summary"] is None


def test_another_persons_conversation_and_summary_are_refused(world: _World) -> None:
    from motet.core.conversations.ownership import ConversationAccessDenied

    _summarize(world, "conv-grace", {"text": "The user booked Lisbon.", "facts": []}, principal_id="grace")
    with pytest.raises(ConversationAccessDenied):
        _get(world, "conv-grace", principal_id=PERSON, owner="grace")
    assert _get(world, "conv-grace", principal_id="grace", owner="grace")["summary"]["text"] == "You booked Lisbon."
    # The row is the owner's: read as anyone else it is not there.
    assert sm.read_summary(world.manager._scoped_kv_store(world.context("x")), PERSON, "conv-grace") is None


def test_the_tool_formats_passages_with_who_said_them(world: _World) -> None:
    from motet.core.tools.builtin import conversation_search as tool

    _boat(world)
    _title("conv-boat", "Boat shopping")
    ctx = world.context("conv-now")
    with patch.object(tool, "get_motet_context_optional", return_value=ctx):
        result = tool.run({"query": "what did we decide about the boat?"})
        assert tool.run({"query": "  "}) == {"error": "query is required and cannot be empty"}
    assert result["status"] == "success" and result["count"] == 1
    text = tool._fmt(result)
    assert text.startswith("conversation_search(n=1)")
    assert '"Boat shopping"' in text and "conversation conv-boat" in text
    assert "  user: Should we buy the blue boat or the red sailboat?" in text
    assert "  you (agent): The blue boat fits your budget of 9000 euros." in text
    dated = {"date_range": {"start": "2026-10-13T00:00:00+00:00", "end": "2026-10-14T00:00:00+00:00"},
             "results": [{"date": "2026-10-13", "at": "2026-10-13T09:00:00+00:00", "conversation_id": "c1"},
                         {"date": "2026-09-24", "at": "2026-09-24T09:00:00+00:00", "conversation_id": "c2"}]}
    assert tool._fmt(dated).splitlines()[1:] == ['[2026-10-13, conversation c1 "untitled"]',
                                                 '[2026-09-24, conversation c2 "untitled", outside the dates]']
    assert tool._fmt({"results": [], "date_range": {"start": "2026-10-13", "end": None}}).endswith(
        "Nothing in the user's past conversations matched.")
    assert tool._fmt({"error": "down"}) == "conversation_search(error=down)"


def test_one_conversation_comes_back_in_full_in_the_order_said(world: _World) -> None:
    _boat(world, days_ago=5)
    _exchange(world, "conv-boat", "t2", "Where do we moor it?", "The north pier. Ask for berth 12.", days_ago=1)
    _exchange(world, "conv-other", "t1", "Is the blue boat fast?", "Fast enough.")

    found = _search(world, "which berth did we pick", only_conversation="conv-boat")

    assert _conversations(found) == ["conv-boat", "conv-boat"]
    assert [_passages(r)["you"] for r in found["results"]] == [
        "Should we buy the blue boat or the red sailboat?", "Where do we moor it?"]
    # Both sides are the stored text, not the best sentence.
    assert _passages(found["results"][1])["agent"] == "The north pier. Ask for berth 12."
    assert _passages(found["results"][0])["agent"].endswith("Let's take the blue boat.")
    # limit keeps the best, still in the order said.
    one = _search(world, "which berth did we pick", only_conversation="conv-boat", limit=1)
    assert [_passages(r)["you"] for r in one["results"]] == ["Where do we moor it?"]


def test_one_conversation_of_another_person_or_none_stored_is_empty(world: _World) -> None:
    _boat(world, principal_id="someone-else")

    assert _search(world, "the blue boat", only_conversation="conv-boat")["results"] == []
    assert _search(world, "the blue boat", only_conversation="conv-never")["results"] == []


def test_a_shelved_conversation_is_searched_alone_too(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    row_id = _boat(world)
    _shelve(world, monkeypatch, row_id, "conv-boat")
    from motet.core.conversations import shelf

    held = shelf.search_older(TENANT, "default", PERSON, b"", limit=1)[0]
    monkeypatch.setattr(shelf, "search_shelved", lambda *_a, **_k: held)

    found = _search(world, "the blue boat", only_conversation="conv-boat")

    assert _conversations(found) == ["conv-boat"]
    assert "budget of 9000 euros" in _passages(found["results"][0])["agent"]


def test_the_tool_reads_one_conversation(world: _World) -> None:
    from motet.core.tools.builtin import conversation_search as tool

    _boat(world)
    _title("conv-boat", "Boat shopping")
    ctx = world.context("conv-now")
    with patch.object(tool, "get_motet_context_optional", return_value=ctx):
        found = tool.run({"query": "boat", "conversation_id": "conv-boat"})
        empty = tool.run({"query": "boat", "conversation_id": "conv-never"})

    text = tool._fmt(found)
    assert text.startswith('conversation_search(n=1, conversation conv-boat "Boat shopping")')
    assert "  you (agent): The blue boat fits your budget of 9000 euros. Let's take the blue boat." in text
    assert "Nothing of that conversation can be searched" in tool._fmt(empty)


def test_the_tool_needs_a_context() -> None:
    from motet.core.tools.builtin import conversation_search as tool

    with patch.object(tool, "get_motet_context_optional", return_value=None):
        assert "error" in tool.run({"query": "boat"})
    with patch.object(tool, "get_motet_context_optional", return_value=SimpleNamespace(memory=None)):
        assert "error" in tool.run({"query": "boat"})
