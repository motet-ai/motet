"""
Motet - Fact recall fusion tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-13

Description:
    Unit tests for ``motet.core.memory.fusion`` and its use in
    ``MemoryManager.hybrid_retrieve``: keyword coverage counts question
    words in the denominator (a one-word match is weak), entity overlap
    reads the fact's entities and text, and ``admit`` takes a fact at
    cosine >= 0.30, keyword coverage >= 0.5, or with a question entity. In
    ``hybrid_retrieve`` (an in-memory store and a vector store returning
    fixed similarities) a weak hit that names the question's entity is
    recalled with its signals, a weak hit sharing no word or name is not
    (the indirect cooking question), and kept facts rank by the fused
    score. The turn's weak-match floor (``recall_for_turn``): a question
    whose best fact clears 0.30 but scores under 0.35 fused admits facts
    down to cosine 0.20, at most 12; a strong match keeps the usual floor
    and limit; a question no fact clears gets nothing.

Dependencies:
    - pytest
    - motet.core.memory.fusion, motet.core.memory.manager, motet.core.memory.inmemory

Usage:
    pytest tests/unit/core/memory/test_fusion.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.memory.facts import new_fact_record
from motet.core.memory.fusion import QuerySignals, Signals, admit, fused, question_entities
from motet.core.memory.inmemory import InMemoryStore
from motet.core.memory.manager import MemoryManager
from motet.core.types import MemoryItem

pytestmark = pytest.mark.unit


def test_keyword_coverage_counts_question_words_and_reads_subject_and_entities() -> None:
    work = QuerySignals.of("What do I do for work?").against(text="Your work laptop is a ThinkPad")
    assert work.keyword < 0.5
    diet = QuerySignals.of("what is my diet").against(text="You are vegetarian", subject="diet")
    assert diet.keyword > 0.0


def test_entities_are_names_and_numbers_not_question_words() -> None:
    assert question_entities("What did Maya say about the Lisbon 10k?") == {"maya", "lisbon", "10k"}
    assert question_entities("Where do I live?") == set()
    signals = QuerySignals.of("Is Maya coming?").against(text="Your sister is called Maya", entities=["maya"])
    assert signals.entity == 1.0


@pytest.mark.parametrize("similarity,signals,expected", [
    (0.31, Signals(), True),
    (0.10, Signals(keyword=0.5), True),
    (None, Signals(entity=0.5), True),
    (0.29, Signals(), False),
    (0.22, Signals(keyword=0.4), False),
])
def test_admit(similarity: Any, signals: Signals, expected: bool) -> None:
    assert admit(similarity=similarity, signals=signals) is expected


def test_fused_ranks_similarity_first_and_signals_after() -> None:
    assert fused(similarity=0.6, signals=Signals()) > fused(similarity=0.22, signals=Signals(entity=1.0))
    assert fused(similarity=0.3, signals=Signals(keyword=1.0)) > fused(similarity=0.3, signals=Signals())


class _FixedVector:
    """Returns the ids it was given, with fixed cosine similarities."""

    def __init__(self, scores: Dict[str, float]) -> None:
        self.scores = scores

    def query(self, text: str, top_k: int = 3, **_: Any) -> List[MemoryItem]:
        return [MemoryItem(id=mid, type="fact", content="", metadata={"search_score": sim, "vector_distance": 1 - sim},
                           tenant_id="acme", project_id="default", principal_id="ada", scope_type="principal")
                for mid, sim in self.scores.items()]


def _world(scores: Dict[str, float], facts: Dict[str, str]) -> tuple:
    stack = SimpleNamespace(config=None, memory=InMemoryStore(), vector=_FixedVector(scores), vector_error=None)
    manager = MemoryManager(stack)
    ctx = SimpleNamespace(tenant_id="acme", project_id="default", principal_id="ada", conversation_id="c",
                          agent_id=None, metadata={})
    for mid, text in facts.items():
        stack.memory.upsert(MemoryItem(id=mid, type="fact", content=text, tenant_id="acme", project_id="default",
                                       principal_id="ada", scope_type="principal",
                                       fact=new_fact_record(source="user_stated", created_by="test")))
    return manager, ctx


def test_a_weak_hit_needs_a_shared_name_and_an_indirect_one_is_left_out() -> None:
    manager, ctx = _world({"sister": 0.24, "diet": 0.22}, {"sister": "Your sister is called Maya",
                                                           "diet": "You are vegetarian and never eat meat"})
    found = manager.hybrid_retrieve("Is Maya coming to dinner?", motet_context=ctx)
    assert [f.id for f in found] == ["sister"]
    assert found[0].metadata["recall_signals"] == {"keyword": found[0].metadata["recall_signals"]["keyword"],
                                                   "entity": 1.0, "similarity": None}  # under the floor: in by its name
    assert manager.hybrid_retrieve("What should I cook for dinner tonight?", motet_context=ctx) == []


def test_a_one_word_match_is_weak_and_strong_hits_rank_first() -> None:
    manager, ctx = _world({"laptop": 0.24, "job": 0.55}, {"laptop": "Your work laptop is a ThinkPad X1 Carbon",
                                                          "job": "You teach chemistry at a high school"})
    found = manager.hybrid_retrieve("What do I do for work?", motet_context=ctx)
    assert [f.id for f in found] == ["job"]


# --- the turn's weak-match floor ---


def _turn_world(scores: Dict[str, float], facts: Dict[str, str]) -> tuple:
    from motet.core.memory.policy import resolve

    manager, ctx = _world(scores, facts)
    policy = resolve(None, project_id="default", agent_id=None, agent_extraction_default=True)
    manager.policy_resolver = lambda *_a, **_k: policy
    return manager, ctx


def test_a_strong_match_keeps_the_usual_floor() -> None:
    manager, ctx = _turn_world({"city": 0.8, "cousin": 0.25}, {"city": "You live in Lisbon",
                                                               "cousin": "Your cousin collects stamps"})
    out = manager.recall_for_turn("Which city is my home?", motet_context=ctx)
    assert [f.id for f in out["recalled"]] == ["city"] and out["weak_match"] is False


def test_a_weak_match_admits_facts_down_to_cosine_020() -> None:
    manager, ctx = _turn_world({"standup": 0.31, "gym": 0.24, "noise": 0.15},
                               {"standup": "Your team standup is at 9:30 on weekdays",
                                "gym": "You go to the gym on Tuesday evenings",
                                "noise": "Your cousin collects stamps"})
    out = manager.recall_for_turn("Plan my week around what you know about me.", motet_context=ctx)
    assert [f.id for f in out["recalled"]] == ["standup", "gym"] and out["weak_match"] is True


def test_a_question_no_fact_clears_gets_nothing() -> None:
    manager, ctx = _turn_world({"club": 0.27}, {"club": "You support Arsenal football club"})
    out = manager.recall_for_turn("What's my favourite band?", motet_context=ctx)
    assert out["recalled"] == [] and out["block"] == "" and out["weak_match"] is False


def test_a_weak_match_injects_at_most_twelve() -> None:
    scores = {"anchor": 0.31, **{f"f{i}": 0.22 for i in range(15)}}
    facts = {"anchor": "Your team standup is at 9:30", **{f"f{i}": f"Your friend number {i} lives abroad"
                                                         for i in range(15)}}
    manager, ctx = _turn_world(scores, facts)
    out = manager.recall_for_turn("Plan my week around what you know about me.", motet_context=ctx)
    assert out["weak_match"] is True and len(out["recalled"]) == 12 and out["recalled"][0].id == "anchor"
