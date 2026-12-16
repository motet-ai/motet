"""
Motet - Memory extraction, consolidation, policy and summaries (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    Background extraction as a person meets it, on the real ``RedisStore``
    over an in-memory Valkey and the vector index stand-in, with the
    extraction model replaced by scripted answers:

    - a preference stated in passing is stored (``user_stated``, written to
      the person, with the turn as evidence) and the next turn injects it;
    - a correction updates (the old fact superseded, never deleted);
    - an inference that contradicts a stated fact is held: never injected,
      listed as held, and the person's confirm makes it current;
    - the agent's own words are never extracted, a tool result makes a
      fact ``inferred``, a sensitive value is refused unless the
      organization keeps that category, kinds the policy drops are not
      kept, and a low-confidence inference is dropped;
    - an allergy the model marks ``safety`` is written safety-critical and
      pinned (a profile fact is pinned automatically), restating an
      unmarked allergy marks and pins it, and an allergy the model also
      classes as health is kept under the default policy while a
      medication is refused;
    - a fact the person asks to have kept in mind (``pin``, in any
      language) is an explicit pin; a stated fact is not; ``pin`` on an
      inferred fact pins nothing; a ``pin`` NOOP pins the stored fact the
      store tool wrote unpinned; a stated UPDATE keeps an explicit pin;
      the prompt and schema ask for ``pin``;
    - a FORGET deletes the fact it names, or a topic's facts and what they
      replaced, in any language, only the person's own; one whose evidence
      is not the person's words, whose model was unsure, or whose ref names
      nothing deletes nothing; the prompt and schema ask for FORGET;
    - a refusal or malformed answer writes nothing; extracting a turn twice
      writes nothing new; ADD never supersedes by subject;
    - the policy resolves organization, project and agent layers, with
      extraction on by default for chat agents only;
    - a turn that called ``core.conversation_search`` is extracted but its
      exchange is not indexed;
    - ``after_turn`` dispatches the memory work (not awaited) only for a root
      turn of an agent with extraction on, in a chat not marked "don't
      remember", and schedules the summary;
    - a summary is a conversation row that recall never returns, and
      forgetting a fact removes the summary sentences stating it.

Dependencies:
    - tests.unit.core.memory.test_memory_recall_experience: the stack stand-in (_World)
    - motet.core.memory.extraction, policy, summaries
    - motet.core.commands.builtin.memory_extraction: after_turn

Usage:
    pytest tests/unit/core/memory/test_memory_extraction.py -q

Notes:
    - ``call_model`` is a stand-in returning the scripted JSON; the memory
      evaluation's layer 1 replays recorded answers of the real model.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

import pytest

from motet.core.memory import extraction as ex
from motet.core.memory import summaries as sm
from motet.core.memory.policy import (
    MemoryPolicyDocument,
    MemoryScopePolicy,
    ProjectMemoryPolicy,
    agent_extraction_default,
    resolve,
)
from motet.core.types import FactKind, FactSource, Message
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.conversation_turns import chat_turns
from tests.unit.core.memory.test_memory_recall_experience import _World

CHAT_POLICY = resolve(None, project_id="default", agent_id="core.default", agent_extraction_default=True)


@pytest.fixture
def world() -> _World:
    return _World()


def _answer(*ops: Dict[str, Any], finish_reason: Optional[str] = "stop"):
    """A scripted extraction model: returns these operations, and records the prompt it was given."""
    calls: List[List[Message]] = []

    def call(messages: List[Message], contract: Any) -> Tuple[str, Optional[str], Optional[float]]:
        calls.append(messages)
        return json.dumps({"operations": list(ops)}), finish_reason, 0.0003

    call.calls = calls  # type: ignore[attr-defined]
    return call


def _op(op: str = "ADD", kind: str = "preference", subject: str = "", text: str = "", source: str = "user_stated",
        span: str = "", confidence: float = 0.95, target: str = "", sensitive: str = "none",
        safety: bool = False, pin: bool = False) -> Dict[str, Any]:
    return {"op": op, "kind": kind, "subject": subject, "text": text, "source": source, "evidence_span": span,
            "confidence": confidence, "target": target, "sensitive": sensitive, "safety": safety, "pin": pin}


def _extract(world: _World, conv: str, user: str, call: Any, *, context: Optional[str] = None,
             tools: Optional[List[Tuple[str, str]]] = None, policy: Any = CHAT_POLICY,
             turn_id: str = "turn-1") -> ex.ExtractionReport:
    ctx = world.context(conv)
    ctx.task_id = turn_id
    turn = ex.TurnInput(user_texts=[user], turn_id=turn_id, conversation_id=conv, context=context,
                        tool_evidence=list(tools or []))
    return ex.run_extraction(world.manager, ctx, turn, policy, call_model=call)


def _facts(world: _World, conv: str = "conv-x") -> List[Any]:
    return world.manager.list_facts(motet_context=world.context(conv))


# --- extraction ---


def test_a_preference_stated_in_passing_is_stored_and_used_in_the_next_chat(world: _World) -> None:
    call = _answer(_op(text="The user takes oat milk in coffee.", subject="coffee milk",
                       span="I always take oat milk"))
    report = _extract(world, "conv-a", "Can you find a cafe near me? I always take oat milk, by the way.", call)

    assert report.outcome == "stored" and len(report.written) == 1
    [fact] = _facts(world)
    assert fact.content == "You take oat milk in coffee."  # written to the person
    assert fact.fact.source == FactSource.USER_STATED and fact.fact.kind == FactKind.PREFERENCE
    assert fact.fact.evidence.conversation_id == "conv-a" and fact.fact.evidence.turn_id == "turn-1"
    assert fact.fact.evidence.span == "I always take oat milk"
    assert fact.fact.created_by == "core.memory_extract"
    assert "You take oat milk" in (world.injected(world.context("conv-b"), "What milk do I take in coffee?") or "")
    # The model saw the user's words, never as claims the agent made.
    payload = json.loads(call.calls[0][1].content)
    assert payload["user"].startswith("Can you find a cafe") and "context" not in payload


def test_a_correction_updates_the_old_fact_and_keeps_it_as_history(world: _World) -> None:
    boston = world.remember(world.context("conv-a"), "You live in Boston", subject="home city", kind="profile")
    call = _answer(_op(op="UPDATE", kind="profile", text="You live in Lisbon.", subject="home city",
                       span="I moved to Lisbon", target="f1"))
    report = _extract(world, "conv-b", "I moved to Lisbon last month, so local tips please.", call)

    assert report.written[0]["op"] == "UPDATE" and report.written[0]["superseded"] == [boston]
    payload = json.loads(call.calls[0][1].content)
    assert payload["stored_facts"][0]["text"] == "You live in Boston"
    kv = world.manager._scoped_kv_store(world.context("conv-c"))
    assert kv.get(boston).fact.superseded_by == report.written[0]["id"]
    block = world.injected(world.context("conv-c"), "Where do I live?") or ""
    assert "Lisbon" in block and "Boston" not in block


def test_an_inference_that_contradicts_a_stated_fact_is_held_until_the_person_confirms(world: _World) -> None:
    vegetarian = world.remember(world.context("conv-a"), "You are vegetarian", subject="diet")
    call = _answer(_op(op="UPDATE", text="You eat fish.", subject="diet", source="inferred",
                       span="booked the seafood place", target="f1", confidence=0.8))
    report = _extract(world, "conv-b", "I booked the seafood place for Friday.", call)

    # An inference never overrides what the person said: held, not a supersede.
    [entry] = report.written
    assert entry["op"] == "CONFLICT" and entry["conflicts_with"] == vegetarian
    kv = world.manager._scoped_kv_store(world.context("conv-c"))
    held = kv.get(entry["id"])
    assert held.fact.held and not held.fact.current and kv.get(vegetarian).fact.current
    assert "fish" not in (world.injected(world.context("conv-c"), "What do I eat?") or "")
    assert world.vector.rows[entry["id"]].fact.held

    result = world.manager.update_fact(entry["id"], motet_context=world.context("conv-c"), confirm=True)
    assert result["changed"] == "confirmed" and [s["id"] for s in result["superseded"]] == [vegetarian]
    confirmed = kv.get(entry["id"])
    assert confirmed.fact.current and confirmed.fact.source == FactSource.USER_CONFIRMED
    assert kv.get(vegetarian).fact.superseded_by == entry["id"]
    assert "fish" in (world.injected(world.context("conv-d"), "What do I eat?") or "")


def test_a_stated_conflict_is_held_too_and_counts_as_held(world: _World) -> None:
    world.remember(world.context("conv-a"), "Your sister is called Ana", subject="sister's name", kind="profile")
    call = _answer(_op(op="CONFLICT", kind="profile", text="Your sister is called Ines.", subject="sister's name",
                       span="my sister Ines", target="f1"))
    report = _extract(world, "conv-b", "Dinner with my sister Ines tonight.", call)

    assert report.written[0]["op"] == "CONFLICT"
    summary = world.manager.facts_summary(motet_context=world.context("conv-b"))
    group = next(iter(summary["people"].values()))
    assert (group["current"], group["held"]) == (1, 1)


def test_the_agents_own_words_are_never_extracted(world: _World) -> None:
    call = _answer(_op(text="You are allergic to shellfish.", subject="allergy", span="allergic to shellfish"))
    report = _extract(world, "conv-a", "Sounds good, book it.", call,
                      context="Since you're allergic to shellfish, I'll avoid the seafood bar.")

    assert report.outcome == "nothing" and report.written == []
    assert report.dropped == [{"index": 0, "op": "ADD", "reason": "evidence_not_from_user"}]
    assert _facts(world) == []
    payload = json.loads(call.calls[0][1].content)
    assert payload["context"].startswith("Since you're allergic")  # context only, never a claim


def test_a_fact_from_a_tool_result_is_inferred(world: _World) -> None:
    call = _answer(_op(kind="plan", text="You fly to Porto on 3 November.", subject="trip", span="OPO 3 Nov"))
    report = _extract(world, "conv-a", "What's on my calendar next month?", call,
                      tools=[("mcp.google_workspace.list_events", "Flight BOS -> OPO 3 Nov 09:40")])

    assert report.written[0]["source"] == "inferred"
    [fact] = _facts(world)
    assert fact.fact.source == FactSource.INFERRED


@pytest.mark.parametrize("category", ["health", "financial_account", "government_id", "credential"])
def test_a_sensitive_value_is_refused_by_default(world: _World, category: str) -> None:
    call = _answer(_op(kind="profile", text="You have type 2 diabetes.", subject="health", span="my diabetes",
                       sensitive=category))
    report = _extract(world, "conv-a", "Plan meals around my diabetes, please.", call)

    assert report.refused_sensitive == [category] and report.written == [] and _facts(world) == []
    assert report.as_dict()["refused_sensitive"] == [category]  # the category is recorded, never the text


def test_an_organization_may_keep_a_sensitive_category(world: _World) -> None:
    policy = resolve(MemoryPolicyDocument(store_sensitive=["health"]), project_id="default", agent_id=None,
                     agent_extraction_default=True)
    call = _answer(_op(kind="profile", text="You have type 2 diabetes.", subject="health", span="my diabetes",
                       sensitive="health"))
    report = _extract(world, "conv-a", "Plan meals around my diabetes, please.", call, policy=policy)

    [fact] = _facts(world)
    assert report.written[0]["sensitive"] == "health"
    assert fact.fact.sensitivity.value == "sensitive" and fact.fact.sensitive_category.value == "health"


def test_kinds_the_policy_does_not_keep_and_weak_inferences_are_dropped(world: _World) -> None:
    policy = resolve(MemoryPolicyDocument(kinds=["profile", "preference"]), project_id="default", agent_id=None,
                     agent_extraction_default=True)
    call = _answer(
        _op(kind="event", text="You ran the Lisbon 10k.", subject="race", span="ran the Lisbon 10k"),
        _op(kind="preference", text="You may like jazz.", subject="music", source="inferred",
            span="ran the Lisbon 10k", confidence=0.4),
        _op(kind="preference", text="You like running.", subject="running", span="I love running"),
    )
    report = _extract(world, "conv-a", "I ran the Lisbon 10k yesterday. I love running.", call, policy=policy)

    assert [d["reason"] for d in report.dropped] == ["kind_not_kept", "low_confidence"]
    assert [f.content for f in _facts(world)] == ["You like running."]


@pytest.mark.parametrize("content, finish, outcome", [
    ("I can't help with that.", "stop", "malformed"),
    ("", "refusal", "refused"),
    ('{"ops": []}', "stop", "malformed"),
])
def test_a_refusal_or_malformed_answer_stores_nothing_once(world: _World, content: str, finish: str,
                                                          outcome: str) -> None:
    calls: List[int] = []

    def call(messages: List[Message], contract: Any) -> Tuple[str, Optional[str], Optional[float]]:
        calls.append(1)
        return content, finish, 0.0002

    report = _extract(world, "conv-a", "I'm Ada, I live in Boston.", call)

    assert report.outcome == outcome and report.written == [] and _facts(world) == []
    assert calls == [1]  # never retried


def test_extracting_the_same_turn_twice_writes_nothing_new(world: _World) -> None:
    call = _answer(_op(kind="profile", text="Your dog is called Rex.", subject="dog's name", span="my dog Rex"))
    first = _extract(world, "conv-a", "Walking my dog Rex now.", call)
    second = _extract(world, "conv-a", "Walking my dog Rex now.", call)

    assert first.written[0]["id"] == second.written[0]["id"] and second.written[0].get("already")
    assert len(_facts(world)) == 1


def test_an_add_never_supersedes_by_subject(world: _World) -> None:
    world.remember(world.context("conv-a"), "You have a dog called Rex", subject="pet")
    call = _answer(_op(kind="profile", text="You have a cat called Mia.", subject="pet", span="our cat Mia"))
    _extract(world, "conv-b", "Our cat Mia knocked the plant over.", call)

    assert sorted(f.content for f in _facts(world) if f.fact.current) == [
        "You have a cat called Mia.", "You have a dog called Rex"]


def test_a_stated_noop_confirms_an_inferred_fact(world: _World) -> None:
    from motet.core.tools.builtin import memory_store as tool

    ctx = world.context("conv-a")
    with patch.object(tool, "get_motet_context_optional", return_value=ctx):
        inferred = tool.run({"content": "You like tea", "source": "inferred", "kind": "preference"})["memory_id"]
    call = _answer(_op(op="NOOP", text="You like tea.", span="I like tea", target="f1"))
    report = _extract(world, "conv-b", "Honestly, I like tea more than coffee.", call)

    assert report.written == [{"op": "NOOP", "id": inferred, "confirmed": True}]
    assert world.manager._scoped_kv_store(ctx).get(inferred).fact.source == FactSource.USER_CONFIRMED


def test_an_allergy_is_safety_critical_and_pinned_first(world: _World) -> None:
    call = _answer(_op(kind="profile", text="You are allergic to peanuts.", subject="allergy",
                       span="I'm allergic to peanuts", safety=True),
                   _op(kind="profile", text="You live in Lisbon.", subject="home city", span="I live in Lisbon"))
    report = _extract(world, "conv-a", "I live in Lisbon and I'm allergic to peanuts.", call)

    assert [w.get("safety_critical") for w in report.written] == [True, None]
    by_subject = {f.fact.subject: f.fact for f in _facts(world)}
    assert by_subject["allergy"].safety_critical and by_subject["allergy"].pinned
    assert by_subject["home city"].pinned and not by_subject["home city"].safety_critical  # an automatic pin
    assert "peanuts" in (world.injected(world.context("conv-b"), "Recommend a film for tonight.") or "")


def test_restating_an_allergy_stored_unmarked_marks_and_pins_it(world: _World) -> None:
    ctx = world.context("conv-a")
    stored = world.remember(ctx, "You are allergic to peanuts", subject="allergy", kind="knowledge")
    assert not world.manager._scoped_kv_store(ctx).get(stored).fact.pinned
    call = _answer(_op(op="NOOP", kind="profile", text="You are allergic to peanuts.", span="allergic to peanuts",
                       target="f1", safety=True))
    report = _extract(world, "conv-b", "Remember I'm allergic to peanuts when you pick a place.", call)

    assert report.written == [{"op": "NOOP", "id": stored, "safety_critical": True}]
    record = world.manager._scoped_kv_store(ctx).get(stored).fact
    assert record.safety_critical and record.pinned and record.source == FactSource.USER_STATED


def test_an_allergy_classed_as_health_is_kept_as_a_safety_fact_and_a_medication_is_refused(world: _World) -> None:
    call = _answer(_op(kind="profile", text="You are allergic to peanuts.", subject="allergy",
                       span="I'm allergic to peanuts", sensitive="health", safety=True),
                   _op(kind="profile", text="You take metformin.", subject="medication",
                       span="I take metformin", sensitive="health"))
    report = _extract(world, "conv-a", "I'm allergic to peanuts and I take metformin.", call)  # the default policy

    assert report.refused_sensitive == ["health"] and [d["reason"] for d in report.dropped] == ["sensitive"]
    [fact] = _facts(world)
    assert fact.fact.subject == "allergy" and fact.fact.safety_critical and fact.fact.pinned
    assert fact.fact.sensitive_category is None and fact.fact.sensitivity.value == "normal"
    assert "metformin" not in json.dumps(report.as_dict())  # the category is recorded, never the text


def test_a_fact_the_person_asks_to_keep_in_mind_is_an_explicit_pin_in_any_language(world: _World) -> None:
    call = _answer(_op(kind="plan", text="You are planning a trip to Rome.", subject="rome trip",
                       span="estoy planeando un viaje a Roma", pin=True),
                   _op(kind="preference", text="You like aisle seats.", subject="seat", span="prefiero pasillo"))
    report = _extract(world, "conv-a", "Ten siempre presente que estoy planeando un viaje a Roma. Y prefiero pasillo.",
                      call)

    assert [w.get("pinned") for w in report.written] == [True, None]
    by_subject = {f.fact.subject: f.fact for f in _facts(world)}
    assert by_subject["rome trip"].pinned and by_subject["rome trip"].pinned_explicitly
    assert not by_subject["seat"].pinned  # only stated: no pin
    assert "Rome" in (world.injected(world.context("conv-b"), "Recommend a film for tonight.") or "")


def test_pin_on_an_inferred_fact_pins_nothing(world: _World) -> None:
    call = _answer(_op(kind="profile", text="You live in Lisbon.", subject="home city", source="inferred",
                       span="Rua Augusta, Lisbon", confidence=0.9, pin=True))
    _extract(world, "conv-a", "Keep in mind where I live when you pick a dentist.", call,
             tools=[("mcp.contacts.card", "Home: 12 Rua Augusta, Lisbon")])

    [fact] = _facts(world)
    assert fact.fact.source == FactSource.INFERRED and not fact.fact.pinned_explicitly


def test_a_pin_noop_pins_the_fact_the_store_tool_wrote_unpinned(world: _World) -> None:
    ctx = world.context("conv-a")
    stored = world.remember(ctx, "You are planning a trip to Rome", subject="rome trip", kind="plan")
    assert not world.manager._scoped_kv_store(ctx).get(stored).fact.pinned
    call = _answer(_op(op="NOOP", kind="plan", text="You are planning a trip to Rome.",
                       span="I'm planning a trip to Rome", target="f1", pin=True))
    report = _extract(world, "conv-a", "Always keep in mind that I'm planning a trip to Rome.", call)

    assert report.written == [{"op": "NOOP", "id": stored, "pinned": True}]
    record = world.manager._scoped_kv_store(ctx).get(stored).fact
    assert record.pinned and record.pinned_explicitly


def test_a_stated_update_of_an_explicit_pin_stays_pinned(world: _World) -> None:
    from motet.core.tools.builtin import memory_store as tool

    ctx = world.context("conv-a")
    with patch.object(tool, "get_motet_context_optional", return_value=ctx):
        tool.run({"content": "You are planning a trip to Rome", "source": "user_stated", "kind": "plan",
                  "subject": "trip", "pinned": True})
    call = _answer(_op(op="UPDATE", kind="plan", text="You are planning a trip to Florence.", subject="trip",
                       span="the trip is to Florence now", target="f1"))
    _extract(world, "conv-b", "Change of plan: the trip is to Florence now.", call)

    [current] = [f for f in _facts(world) if f.fact.current]
    assert "Florence" in current.content and current.fact.pinned_explicitly


# --- forget ---


def test_a_forget_request_in_any_language_deletes_the_fact_it_names(world: _World) -> None:
    ctx = world.context("conv-a")
    lisbon = world.remember(ctx, "You live in Lisbon", subject="home city", kind="profile")
    keep = world.remember(ctx, "You prefer aisle seats", subject="seat")
    call = _answer(_op(op="FORGET", kind="profile", span="esqueça que eu moro em Lisboa", target="f1"))
    report = _extract(world, "conv-b", "Por favor, esqueça que eu moro em Lisboa.", call)

    assert report.outcome == "stored"
    assert report.written == [{"op": "FORGET", "by": "target", "ids": [lisbon]}]
    assert [f.id for f in _facts(world)] == [keep]
    assert "Lisbon" not in (world.injected(world.context("conv-c"), "Where do I live?") or "")


def test_a_forget_by_topic_deletes_that_subjects_facts_and_what_they_replaced(world: _World) -> None:
    ctx = world.context("conv-a")
    boston = world.remember(ctx, "You live in Boston", subject="home city", kind="profile")
    lisbon = world.remember(ctx, "You live in Lisbon", subject="home city", kind="profile")
    keep = world.remember(ctx, "You are a nurse", subject="job", kind="profile")
    call = _answer(_op(op="FORGET", kind="profile", subject="home city", span="Forget where I live"))
    report = _extract(world, "conv-b", "Forget where I live, please.", call)

    [entry] = report.written
    assert entry["op"] == "FORGET" and entry["by"] == "subject" and entry["ids"] == [lisbon]
    assert entry["cascaded"] == [boston]  # the fact Lisbon replaced goes with it
    assert [f.id for f in world.manager.list_facts(motet_context=ctx)] == [keep]


@pytest.mark.parametrize("op, user, reason", [
    # The agent's words are never the person's request.
    (_op(op="FORGET", span="I have forgotten your address", target="f1"), "Thanks, that's all.",
     "evidence_not_from_user"),
    (_op(op="FORGET", span="forget my address", target="f1", confidence=0.4), "forget my address maybe?",
     "low_confidence"),
    # A ref that names no stored fact, and no topic: nothing is guessed.
    (_op(op="FORGET", span="forget my address", target="f9"), "forget my address", "no_target"),
])
def test_a_forget_the_checks_refuse_deletes_nothing(world: _World, op: Dict[str, Any], user: str,
                                                    reason: str) -> None:
    kept = world.remember(world.context("conv-a"), "You live at 12 Rua Augusta", subject="home address")
    report = _extract(world, "conv-b", user, _answer(op), context="I have forgotten your address")

    assert report.written == [] and report.outcome == "nothing"
    assert report.dropped == [{"index": 0, "op": "FORGET", "reason": reason}]
    assert [f.id for f in _facts(world)] == [kept]


def test_a_forget_never_reaches_another_persons_facts(world: _World) -> None:
    theirs = world.remember(world.context("conv-z", principal_id="bea"), "You live in Porto", subject="home city",
                            kind="profile")
    mine = world.remember(world.context("conv-a"), "You live in Lisbon", subject="home city", kind="profile")
    call = _answer(_op(op="FORGET", kind="profile", subject="home city", span="forget where I live"))
    report = _extract(world, "conv-b", "forget where I live", call)

    assert report.written[0]["ids"] == [mine]
    their_facts = world.manager.list_facts(motet_context=world.context("conv-z", principal_id="bea"))
    assert [f.id for f in their_facts] == [theirs]


def test_a_forget_whose_topic_matches_nothing_deletes_nothing_and_is_not_stored(world: _World) -> None:
    kept = world.remember(world.context("conv-a"), "You are a nurse", subject="job", kind="profile")
    call = _answer(_op(op="FORGET", subject="favourite colour", span="forget my favourite colour"))
    report = _extract(world, "conv-b", "forget my favourite colour", call)

    assert report.written == [{"op": "FORGET", "by": "subject", "ids": []}] and report.outcome == "nothing"
    assert [f.id for f in _facts(world)] == [kept]


def test_the_prompt_and_schema_ask_for_forget() -> None:
    item = ex.OPERATION_SCHEMA["properties"]["operations"]["items"]
    assert "FORGET" in item["properties"]["op"]["enum"]
    assert "- FORGET: the person asks you to forget, delete or stop keeping something" in ex.SYSTEM_PROMPT
    assert "I keep forgetting my keys" in ex.SYSTEM_PROMPT  # the hard negatives are named


def test_the_prompt_and_schema_ask_for_pin() -> None:
    item = ex.OPERATION_SCHEMA["properties"]["operations"]["items"]
    assert "pin" in item["required"] and item["properties"]["pin"]["type"] == "boolean"
    assert "- pin: true when the person asks you to keep this in mind from now on" in ex.SYSTEM_PROMPT


def test_the_prompt_lists_the_persons_facts_by_ref_and_never_another_persons(world: _World) -> None:
    world.remember(world.context("conv-a"), "You live in Boston", subject="home city", kind="profile")
    world.remember(world.context("conv-g", principal_id="grace"), "You live in Rome", subject="home city",
                   kind="profile")
    call = _answer()
    report = _extract(world, "conv-b", "Which neighbourhood should I live in?", call)

    payload = json.loads(call.calls[0][1].content)
    assert [f["text"] for f in payload["stored_facts"]] == ["You live in Boston"]
    assert payload["stored_facts"][0]["ref"] == "f1" and report.outcome == "nothing"


# --- policy ---


def test_extraction_is_on_by_default_for_chat_agents_only() -> None:
    chat = type("Cfg", (), {"memory_extraction": None, "selectable": True})()
    worker = type("Cfg", (), {"memory_extraction": None, "selectable": False})()
    forced = type("Cfg", (), {"memory_extraction": True, "selectable": False})()
    assert agent_extraction_default(chat) and not agent_extraction_default(worker)
    assert agent_extraction_default(forced) and not agent_extraction_default(None)
    assert resolve(None, project_id="p", agent_id="a", agent_extraction_default=True).extraction
    off = resolve(None, project_id="p", agent_id="a", agent_extraction_default=False)
    assert not off.extraction and off.extraction_reason == "agent_default"


def test_the_organizations_off_switch_is_final_and_layers_resolve_most_specific_first() -> None:
    doc = MemoryPolicyDocument(
        kinds=["preference"], retention_days=365,
        projects={"staging": ProjectMemoryPolicy(extraction=False, kinds=["profile"],
                                                 agents={"core.default": MemoryScopePolicy(extraction=True)})},
        agents={"core.default": MemoryScopePolicy(retention_days=30), "bundle.ops": MemoryScopePolicy(extraction=True)},
    )
    in_staging = resolve(doc, project_id="staging", agent_id="core.default", agent_extraction_default=True)
    assert in_staging.extraction and [k.value for k in in_staging.kinds] == ["profile"]
    assert in_staging.retention_days == 30
    other_agent = resolve(doc, project_id="staging", agent_id="bundle.helper", agent_extraction_default=True)
    assert not other_agent.extraction and other_agent.extraction_reason == "policy"
    non_chat_on = resolve(doc, project_id="default", agent_id="bundle.ops", agent_extraction_default=False)
    assert non_chat_on.extraction and non_chat_on.retention_days == 365

    org_off = doc.model_copy(update={"extraction": False})
    assert not resolve(org_off, project_id="staging", agent_id="core.default", agent_extraction_default=True).extraction
    memory_off = MemoryPolicyDocument(projects={"p": ProjectMemoryPolicy(memory=False, extraction=True)})
    resolved = resolve(memory_off, project_id="p", agent_id=None, agent_extraction_default=True)
    assert not resolved.memory and not resolved.extraction and not resolved.summaries
    assert not resolve(MemoryPolicyDocument(extraction_budget_usd_month=0), project_id="p", agent_id=None,
                       agent_extraction_default=True).extraction


class _Registry:
    """The agent registry's lookup: ``helper`` is an alias of ``sales.helper``, a chat agent."""

    def resolve_id(self, raw: str) -> str:
        return {"helper": "sales.helper"}.get(raw, raw)

    def get(self, key: str) -> Any:
        if key == "sales.helper":
            return type("Cfg", (), {"memory_extraction": None, "selectable": True})()
        return None


class _BrokenRedis:
    def hget(self, *_args: Any) -> Any:
        raise ConnectionError("valkey down")


def test_the_policy_is_keyed_by_the_agents_registry_id_and_an_outage_raises() -> None:
    from motet.core.memory import policy as pol
    from motet.core.records.catalog import CatalogUnavailable

    doc = MemoryPolicyDocument(agents={"sales.helper": MemoryScopePolicy(extraction=False)})
    projected = MemoryRedis()
    projected.hset(pol.policy_key("acme"), mapping={"policy": doc.model_dump_json()})
    no_login = type("Rec", (), {"get": lambda self, tenant: (_ for _ in ()).throw(CatalogUnavailable("no url"))})()
    with patch("motet.core.agents.registry.get_agent_registry", return_value=_Registry()), \
            patch.object(pol, "get_memory_policy_record", return_value=no_login):
        with patch.object(pol, "_redis", return_value=projected):
            # The alias resolves to the key the document uses.
            helper = pol.resolve_memory_policy("acme", project_id="default", agent_id="helper")
            assert not helper.extraction and helper.extraction_reason == "policy"
            assert pol.resolve_memory_policy("acme", project_id="default", agent_id="core.default").memory
        with patch.object(pol, "_redis", return_value=MemoryRedis()):
            # No projection and no catalog login (a seat): the shipping default.
            assert pol.resolve_memory_policy("acme", project_id="default", agent_id="helper").extraction
        with patch.object(pol, "_redis", return_value=_BrokenRedis()), pytest.raises(ConnectionError):
            pol.resolve_memory_policy("acme", project_id="default", agent_id="helper")
        # The preview reads an agent this process does not load as a chat agent.
        key, preview = pol.resolve_for_agent(None, project_id="default", agent_id="bundle.unknown",
                                             unknown_agent_extracts=True)
        assert key == "bundle.unknown" and preview.extraction


def test_memory_off_injects_nothing_and_the_agent_cannot_store(world: _World) -> None:
    from motet.core.tools.builtin import memory_store as tool

    ctx = world.context("conv-a")
    world.remember(ctx, "You live in Boston", subject="home city", kind="profile")
    world.manager.policy_resolver = lambda identity: resolve(MemoryPolicyDocument(memory=False), project_id=None,
                                                              agent_id=None, agent_extraction_default=True)
    assert world.injected(world.context("conv-b"), "Where do I live?") is None
    with patch.object(tool, "get_motet_context_optional", return_value=ctx):
        refused = tool.run({"content": "You like jazz", "source": "user_stated"})
    assert "turned off" in refused["error"]


def test_retention_and_kinds_apply_to_what_a_turn_injects(world: _World) -> None:
    from datetime import datetime, timedelta, timezone

    ctx = world.context("conv-a")
    old = world.remember(ctx, "You live in Boston", subject="home city", kind="profile")
    world.remember(ctx, "You like jazz", kind="preference")
    kv = world.manager._scoped_kv_store(ctx)
    row = kv.get(old)
    row.created_at = datetime.now(timezone.utc) - timedelta(days=400)
    kv.upsert(row)
    world.manager.policy_resolver = lambda identity: resolve(
        MemoryPolicyDocument(retention_days=365, kinds=["profile"]), project_id=None, agent_id=None,
        agent_extraction_default=True)

    assert world.injected(world.context("conv-b"), "Where do I live and what music do I like?") is None


def test_after_turn_hands_off_one_command_and_reads_nothing_on_the_turns_path(world: _World) -> None:
    """finalize_turn's step: the turn's texts in one dispatched memory_after_turn; no policy or registry read."""
    from motet.core.commands.builtin import memory_extraction as cmd

    ctx = world.context("conv-a")
    ctx.task_id = "turn-9"
    dispatched: List[Any] = []
    ctx.dispatch = lambda pairs: dispatched.extend(pairs) or ["id"]
    messages = [Message(role="user", content="Hi"), Message(role="assistant", content="Where are you based?"),
                Message(role="user", content="Lisbon, since May.")]
    from motet.core.reasoning.react.loop_results import summarize_tool_results

    # The turn's summaries as the loop writes them: a failed call gives no evidence.
    summaries = summarize_tool_results([
        {"tool_name": "core.web_search", "tool_call_id": "c1", "status": "success", "result": {"preview": "x"}},
        {"tool_name": "core.http_get", "tool_call_id": "c2", "status": "error", "code": "tool_failed"},
    ])
    with patch.object(cmd, "_policy", side_effect=AssertionError("no policy read on the turn's path")), \
            patch.object(cmd, "_conversation_allows", side_effect=AssertionError("no registry read")):
        queued = cmd.after_turn(ctx, messages=messages, agent_id="core.default", root_turn=True,
                                tool_summaries=summaries, assistant_response="Lisbon it is.")

    assert queued["dispatched"] and [c.__name__ for c, _ in dispatched] == ["memory_after_turn"]
    data = dispatched[0][1]
    assert data.user_texts == ["Lisbon, since May."] and data.context == "Where are you based?"
    assert data.tool_evidence == [{"tool": "core.web_search", "result": "x"}] and data.turn_id == "turn-9"
    assert data.assistant_response == "Lisbon it is." and data.agent_id == "core.default"


def test_after_turn_skips_sub_agent_turns_and_logs_a_failed_dispatch(world: _World) -> None:
    from motet.core.commands.builtin import memory_extraction as cmd

    ctx = world.context("conv-a")
    dispatched: List[Any] = []
    ctx.dispatch = lambda pairs: dispatched.extend(pairs)
    cmd.after_turn(ctx, messages=[Message(role="user", content="hi there")], agent_id="x", root_turn=False)
    assert dispatched == []

    def refuse(_pairs: Any) -> Any:
        raise ConnectionError("gateway down")

    ctx.dispatch = refuse
    with patch.object(cmd, "logger") as log:
        queued = cmd.after_turn(ctx, messages=[Message(role="user", content="hi there")], agent_id="x",
                                root_turn=True)
    assert queued["dispatched"] is False and "gateway down" in queued["error"]
    assert log.error.call_args[0][0] == "memory_after_turn_failed" and log.error.call_args.kwargs["stage"] == "dispatch"


def test_the_after_turn_command_dispatches_extraction_and_indexing_and_schedules_the_summary(world: _World) -> None:
    from motet.core.commands.builtin import memory_extraction as cmd
    from motet.core.commands.command_data_classes import MemoryAfterTurnData

    redis = MemoryRedis()
    ctx = world.context("conv-a")
    dispatched: List[Any] = []
    ctx.dispatch = lambda pairs: dispatched.extend(pairs) or ["id"]
    data = MemoryAfterTurnData(user_texts=["Lisbon, since May."], context="Where are you based?",
                               tool_evidence=[{"tool": "core.web_search", "result": "x"}],
                               assistant_response="Lisbon it is.", turn_id="turn-9", agent_id="core.default")
    with patch.object(cmd, "_policy", return_value=CHAT_POLICY), \
            patch.object(cmd, "_conversation_allows", return_value=True), \
            patch("motet.core.distributed.redis_manager.get_portal_redis_client", return_value=redis):
        queued = cmd.run_after_turn(ctx, data)

    assert queued["extract"] and queued["exchange"]
    assert [c.__name__ for c, _ in dispatched] == ["memory_index_exchange", "memory_extract"]
    exchange, extract = dispatched[0][1], dispatched[1][1]
    assert (exchange.user_texts, exchange.agent_text, exchange.turn_id) == (["Lisbon, since May."], "Lisbon it is.",
                                                                            "turn-9")
    assert extract.context == "Where are you based?" and extract.tool_evidence == data.tool_evidence
    assert redis.zcard(sm.due_key(ctx.tenant_id)) == 1


def test_a_turn_that_searched_conversations_is_extracted_but_not_indexed(world: _World) -> None:
    """Its reply restates earlier chats or says nothing was found; indexed, it would crowd out what it is about."""
    from motet.core.commands.builtin import memory_extraction as cmd
    from motet.core.commands.command_data_classes import MemoryAfterTurnData

    ctx = world.context("conv-d")
    dispatched: List[Any] = []
    ctx.dispatch = lambda pairs: dispatched.extend(pairs) or ["id"]
    data = MemoryAfterTurnData(user_texts=["What answer did you give me to the multiplication?"],
                               assistant_response="I couldn't find any previous conversation about it.",
                               tools_called=["core.conversation_search"], turn_id="turn-3", agent_id="core.default")
    with patch.object(cmd, "_policy", return_value=CHAT_POLICY), \
            patch.object(cmd, "_conversation_allows", return_value=True), \
            patch("motet.core.distributed.redis_manager.get_portal_redis_client", return_value=MemoryRedis()):
        queued = cmd.run_after_turn(ctx, data)

    assert queued["exchange"] is False and queued["exchange_skipped"] == "searched_conversations"
    assert [c.__name__ for c, _ in dispatched] == ["memory_extract"]


def test_after_turn_hands_the_turns_tool_names_on(world: _World) -> None:
    from motet.core.commands.builtin import memory_extraction as cmd

    ctx = world.context("conv-a")
    dispatched: List[Any] = []
    ctx.dispatch = lambda pairs: dispatched.extend(pairs) or ["id"]
    summaries = [{"tool_name": "core.conversation_search", "status": "success", "preview": "n=0"},
                 {"tool_name": "core.web_search", "status": "error", "code": "tool_failed"}]
    cmd.after_turn(ctx, messages=[Message(role="user", content="What did you tell me?")], agent_id="x",
                   root_turn=True, tool_summaries=summaries)
    assert dispatched[0][1].tools_called == ["core.conversation_search", "core.web_search"]


@pytest.mark.parametrize("case", ["conversation_off", "memory_off", "agent_off", "trivial"])
def test_the_after_turn_command_respects_the_gates(world: _World, case: str) -> None:
    from motet.core.commands.builtin import memory_extraction as cmd
    from motet.core.commands.command_data_classes import MemoryAfterTurnData

    ctx = world.context("conv-a")
    dispatched: List[Any] = []
    ctx.dispatch = lambda pairs: dispatched.extend(pairs)
    policy = resolve(None, project_id="default", agent_id=None, agent_extraction_default=case != "agent_off")
    policy = policy.model_copy(update={"summaries": False, **({"memory": False} if case == "memory_off" else {})})
    text = "thanks!" if case == "trivial" else "I'm vegetarian."
    with patch.object(cmd, "_policy", return_value=policy), \
            patch.object(cmd, "_conversation_allows", return_value=case != "conversation_off"):
        queued = cmd.run_after_turn(ctx, MemoryAfterTurnData(user_texts=[text], agent_id="x"))
    # Extraction off for the agent still indexes the exchange for conversation search (memory is on).
    expected = ["memory_index_exchange"] if case == "agent_off" else []
    assert [c.__name__ for c, _ in dispatched] == expected
    if case in ("conversation_off", "memory_off"):
        assert queued["skipped"] == case


# --- summaries ---


def _summary_call(*sentences: Dict[str, Any]):
    def call(messages: List[Message], contract: Any) -> Tuple[str, Optional[str], Optional[float]]:
        return json.dumps({"sentences": list(sentences)}), "stop", 0.0004
    return call


def test_a_summary_is_a_conversation_row_recall_never_returns(world: _World) -> None:
    ctx = world.context("conv-a")
    history = chat_turns("Plan a weekend in Porto", "Book the train as well", reply="Sure")
    report = sm.run_summary(world.manager, ctx, "conv-a", history,
                            call_model=_summary_call({"text": "The user planned a weekend in Porto.", "facts": []}))

    assert report.outcome == "stored" and report.summary_id == sm.summary_id("conv-a")
    row = world.manager._scoped_kv_store(ctx).get(report.summary_id)
    assert row.type == "summary" and row.scope_type == "conversation" and row.conversation_id == "conv-a"
    assert row.content == "You planned a weekend in Porto." and row.fact is None
    assert world.manager.hybrid_retrieve("weekend in Porto", motet_context=world.context("conv-b")) == []


def test_forgetting_a_fact_removes_the_summary_sentences_that_state_it(world: _World) -> None:
    ctx = world.context("conv-a")
    city = world.remember(ctx, "You live in Lisbon", subject="home city", kind="profile")
    sm.run_summary(world.manager, ctx, "conv-a", chat_turns("I live in Lisbon", "Plan Porto"),
                   call_model=_summary_call({"text": "You live in Lisbon.", "facts": ["f1"]},
                                            {"text": "You mentioned living in Lisbon near the river.", "facts": []},
                                            {"text": "You planned a weekend in Porto.", "facts": []}))

    result = world.forget(world.context("conv-b"), memory_ids=[city])

    row = world.manager._scoped_kv_store(ctx).get(sm.summary_id("conv-a"))
    assert row.content == "You planned a weekend in Porto."
    assert [s["text"] for s in row.metadata["summary_sentences"]] == ["You planned a weekend in Porto."]
    assert [f["id"] for f in result["forgotten"]] == [city]


def test_a_summary_left_empty_by_a_forget_is_deleted(world: _World) -> None:
    ctx = world.context("conv-a")
    city = world.remember(ctx, "You live in Lisbon", subject="home city", kind="profile")
    sm.run_summary(world.manager, ctx, "conv-a", chat_turns("I live in Lisbon", "Near the river"),
                   call_model=_summary_call({"text": "You live in Lisbon.", "facts": ["f1"]}))
    world.forget(world.context("conv-b"), memory_ids=[city])
    assert world.manager._scoped_kv_store(ctx).get(sm.summary_id("conv-a")) is None
    assert sm.summary_id("conv-a") not in world.vector.rows


def _recording_call(*sentences: Dict[str, Any]):
    """A summary model that records the payloads it was sent."""
    sent: List[Dict[str, Any]] = []

    def call(messages: List[Message], contract: Any) -> Tuple[str, Optional[str], Optional[float]]:
        sent.append(json.loads(messages[-1].content))
        return json.dumps({"sentences": list(sentences)}), "stop", 0.0004
    return call, sent


@pytest.mark.parametrize("texts", [("hi", "thanks!"), ("Plan a weekend in Porto",), ("hello", "Plan Porto", "ok")])
def test_a_conversation_of_one_exchange_or_greetings_gets_no_summary(world: _World, texts: Tuple[str, ...]) -> None:
    """One exchange is its own vector in conversation search; a summary would add a model call and nothing else."""
    ctx = world.context("conv-a")
    call, sent = _recording_call({"text": "You planned a weekend in Porto.", "facts": []})

    report = sm.run_summary(world.manager, ctx, "conv-a", chat_turns(*texts), call_model=call)

    assert report.outcome == "too_short" and sent == []
    assert world.manager._scoped_kv_store(ctx).get(sm.summary_id("conv-a")) is None


def test_a_summary_is_refreshed_only_after_enough_new_content_and_rolls_forward(world: _World) -> None:
    ctx = world.context("conv-a")
    first = chat_turns("Plan a weekend in Porto", "Book the train as well")
    call, sent = _recording_call({"text": "You planned a weekend in Porto by train.", "facts": []})
    assert sm.run_summary(world.manager, ctx, "conv-a", first, call_model=call).outcome == "stored"
    row = world.manager._scoped_kv_store(ctx).get(sm.summary_id("conv-a"))
    assert row.metadata["summarized_at"] == first[-1][0].timestamp()  # the newest turn it covers

    # A short follow-up and a "thanks": not enough to refresh, and no model call.
    short = first + chat_turns("Window seat please", "thanks!", start=first[-1][0])
    assert sm.run_summary(world.manager, ctx, "conv-a", short, call_model=call).outcome == "too_little_new"
    assert len(sent) == 1

    # Enough new content: the model gets the stored sentences and only the turns after them.
    # Each message counts at most 1,200 characters (as the summarizer reads it): three long turns pass 3,000.
    long_text = "We also need a hotel near the river with a view, " * 30
    grown = short + chat_turns(long_text, long_text, long_text, "And a table for dinner on Saturday",
                               start=short[-1][0])
    call2, sent2 = _recording_call({"text": "You planned a weekend in Porto by train with a river hotel.",
                                    "facts": []})
    assert sm.run_summary(world.manager, ctx, "conv-a", grown, call_model=call2).outcome == "stored"
    payload = sent2[0]
    assert payload["previous_summary"] == ["You planned a weekend in Porto by train."]
    assert "Window seat please" in payload["transcript"] and "hotel near the river" in payload["transcript"]
    assert "Plan a weekend in Porto" not in payload["transcript"]
    row = world.manager._scoped_kv_store(ctx).get(sm.summary_id("conv-a"))
    assert row.content == "You planned a weekend in Porto by train with a river hotel."
    assert row.metadata["summarized_at"] == grown[-1][0].timestamp()


def test_a_trivial_turn_pushes_back_a_scheduled_summary_and_schedules_none() -> None:
    redis = MemoryRedis()
    key = sm.due_key("acme")
    sm.schedule_summary(redis, "acme", project_id="default", principal_id="ada", conversation_id="c1",
                        agent_id=None, quiet_minutes=30, now=1000.0, push_back_only=True)
    assert redis.zcard(key) == 0
    sm.schedule_summary(redis, "acme", project_id="default", principal_id="ada", conversation_id="c1",
                        agent_id=None, quiet_minutes=30, now=1000.0)
    sm.schedule_summary(redis, "acme", project_id="default", principal_id="ada", conversation_id="c1",
                        agent_id=None, quiet_minutes=30, now=5000.0, push_back_only=True)
    assert sm.take_due(redis, "acme", limit=5, now=1000.0 + 1801) == []
    assert [d.conversation_id for d in sm.take_due(redis, "acme", limit=5, now=5000.0 + 1801)] == ["c1"]


@pytest.mark.parametrize("text,scheduled", [("hi", 0), ("I'm vegetarian.", 1)])
def test_the_after_turn_command_schedules_a_summary_only_from_a_turn_that_is_not_trivial(
        world: _World, text: str, scheduled: int) -> None:
    from motet.core.commands.builtin import memory_extraction as cmd
    from motet.core.commands.command_data_classes import MemoryAfterTurnData

    redis = MemoryRedis()
    ctx = world.context("conv-a")
    ctx.dispatch = lambda pairs: ["id"]
    with patch.object(cmd, "_policy", return_value=CHAT_POLICY), \
            patch.object(cmd, "_conversation_allows", return_value=True), \
            patch("motet.core.distributed.redis_manager.get_portal_redis_client", return_value=redis):
        cmd.run_after_turn(ctx, MemoryAfterTurnData(user_texts=[text], assistant_response="Noted.",
                                                    turn_id="turn-1", agent_id="core.default"))
    assert redis.zcard(sm.due_key(ctx.tenant_id)) == scheduled


def test_the_due_set_is_pushed_back_by_each_turn_and_taken_once() -> None:
    redis = MemoryRedis()
    sm.schedule_summary(redis, "acme", project_id="default", principal_id="ada", conversation_id="c1",
                        agent_id="core.default", quiet_minutes=30, now=1000.0)
    sm.schedule_summary(redis, "acme", project_id="default", principal_id="grace", conversation_id="c2",
                        agent_id=None, quiet_minutes=30, now=1000.0)
    sm.schedule_summary(redis, "acme", project_id="default", principal_id="ada", conversation_id="c1",
                        agent_id="core.default", quiet_minutes=30, now=2000.0)  # a later turn
    assert sm.take_due(redis, "acme", limit=5, now=1000.0 + 1801) == [
        sm.DueSummary("default", "grace", "c2", "")]
    assert sm.take_due(redis, "acme", limit=5, now=2000.0 + 1801, principal_id="grace") == []
    taken = sm.take_due(redis, "acme", limit=5, now=2000.0 + 1801, principal_id="ada")
    assert [d.conversation_id for d in taken] == ["c1"]
    assert sm.take_due(redis, "acme", limit=5, now=9999.0) == []


def test_the_platform_pass_leaves_a_sleeping_tenant_for_its_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pass does not wake a tenant: one whose Valkey sleeps, or falls asleep under it, is skipped, not fatal."""
    from motet.core.distributed import tenant_valkey_sleep as sleep

    redis = MemoryRedis()
    for tid in ("acme", "globex", "initech"):
        sm.schedule_summary(redis, tid, project_id="default", principal_id="ada", conversation_id=f"c-{tid}",
                            agent_id=None, quiet_minutes=30, now=0.0)
    monkeypatch.setattr(sleep, "asleep_tenants", lambda **_kw: frozenset({"globex"}))
    real_take = sm.take_due

    def take(redis_client: Any, tenant_id: str, **kw: Any) -> Any:
        if tenant_id == "initech":
            raise RuntimeError("ASLEEP tenant 'initech''s Valkey is asleep")
        return real_take(redis_client, tenant_id, **kw)

    monkeypatch.setattr(sm, "take_due", take)
    ran: List[str] = []
    with patch("motet.core.tenancy.tenant_status.tenant_disabled", return_value=False):
        report = sm.summarize_overdue(redis, ["acme", "globex", "initech"], now=sm.FALLBACK_GRACE_SECONDS + 1801,
                                      run=lambda tid, due: ran.append(due.conversation_id) or {"outcome": "stored"})
    assert ran == ["c-acme"] and report["summarized"] == 1


def test_the_platform_pass_takes_only_long_overdue_summaries() -> None:
    redis = MemoryRedis()
    sm.schedule_summary(redis, "acme", project_id="default", principal_id="ada", conversation_id="c1",
                        agent_id=None, quiet_minutes=30, now=0.0)
    ran: List[str] = []

    def run(tenant_id: str, due: sm.DueSummary) -> Dict[str, Any]:
        ran.append(due.conversation_id)
        return {"outcome": "stored"}

    with patch("motet.core.tenancy.tenant_status.tenant_disabled", return_value=False):
        assert sm.summarize_overdue(redis, ["acme"], now=1800.0 + 60, run=run)["summarized"] == 0
        assert sm.summarize_overdue(redis, ["acme"], now=1800.0 + sm.FALLBACK_GRACE_SECONDS + 1,
                                    run=run)["summarized"] == 1
    assert ran == ["c1"]
