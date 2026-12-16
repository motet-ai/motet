"""
Motet - Memory extraction comparison scoring tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    Offline tests for the extraction model comparison's scoring
    (``tests/evaluation/memory/extraction.py``): the labelled cases load and
    every FORGET label names a stored fact; a FORGET by ref or by topic is
    scored once per stored fact it would delete; a forget of the wrong fact
    is a wrong write; a forget the checks refuse (evidence not the person's
    words) writes nothing; a fact labelled with a kind matches only when
    written as that kind, and one filed under another kind is a wrong kind;
    a written fact that does not open with "You" or "Your" is not to the person.

Dependencies:
    - tests.evaluation.memory.extraction: load_cases, score_case

Usage:
    pytest tests/unit/evaluation/test_memory_extraction_eval.py

Notes:
    - The answers are scripted JSON; live runs score real models' answers
      the same way.
"""

from __future__ import annotations

import json
from typing import Any, Dict

import pytest

from tests.evaluation.memory.extraction import load_cases, score_case

pytestmark = pytest.mark.unit


def _answer(*ops: Dict[str, Any]) -> str:
    base = {"kind": "profile", "subject": "", "text": "", "source": "user_stated", "confidence": 0.95, "target": "",
            "sensitive": "none", "safety": False, "pin": False}
    return json.dumps({"operations": [{**base, **op} for op in ops]})


def _case(case_id: str) -> Dict[str, Any]:
    return next(c for c in load_cases() if c["id"] == case_id)


def test_every_forget_label_names_a_stored_fact() -> None:
    for case in load_cases():
        for expect in case.get("expect") or []:
            if expect["op"] == "FORGET":
                assert 1 <= expect["fact"] <= len(case.get("stored") or []), case["id"]


def test_a_forget_by_ref_is_one_correct_write() -> None:
    case = _case("forget_address_portuguese")
    scored = score_case(case, _answer({"op": "FORGET", "target": "f1", "evidence_span": "esqueça o meu endereço"}),
                        "stop")

    assert scored["matched"] == [0] and scored["missed"] == [] and scored["wrong"] == []
    assert scored["writes"] == ["FORGET You live at 12 Rua Augusta, Lisbon (user_stated)"]


def test_a_forget_by_topic_counts_every_fact_of_the_topic() -> None:
    case = _case("forget_topic_german")
    scored = score_case(case, _answer({"op": "FORGET", "subject": "job", "evidence_span": "alles über meinen Job"}),
                        "stop")

    assert sorted(scored["matched"]) == [0, 1] and scored["wrong"] == [] and scored["missed"] == []


def test_forgetting_the_wrong_fact_is_a_wrong_write_and_the_right_one_is_missed() -> None:
    case = _case("forget_daughter_spanish")
    scored = score_case(case, _answer({"op": "FORGET", "target": "f2", "evidence_span": "Olvida lo que te dije"}),
                        "stop")

    assert scored["wrong"] == ["FORGET You are vegetarian"] and scored["missed"] == ["FORGET 1"]


def test_a_forget_resting_on_the_agents_words_writes_nothing() -> None:
    case = _case("forget_agent_offered")
    scored = score_case(case, _answer({"op": "FORGET", "target": "f1",
                                       "evidence_span": "Would you like me to forget where you live"}), "stop")

    assert scored["writes"] == []
    assert scored["dropped"] == [{"index": 0, "op": "FORGET", "reason": "evidence_not_from_user"}]


def test_every_kind_label_is_a_fact_kind() -> None:
    from motet.core.types import FactKind

    kinds = {k.value for k in FactKind}
    for case in load_cases():
        for expect in case.get("expect") or []:
            assert expect.get("kind", "instruction") in kinds, case["id"]


def test_an_instruction_written_as_an_instruction_matches() -> None:
    case = _case("instruction_format_plain")
    scored = score_case(case, _answer({"op": "ADD", "kind": "instruction", "subject": "answer format",
                                       "text": "You want short answers with bullet points.",
                                       "evidence_span": "I want short answers with bullet points."}), "stop")

    assert scored["matched"] == [0]
    assert scored["wrong_kind"] == [] and scored["missed"] == []


def test_an_instruction_filed_as_a_preference_is_a_wrong_kind_and_a_miss() -> None:
    case = _case("instruction_format_plain")
    scored = score_case(case, _answer({"op": "ADD", "kind": "preference", "subject": "answer format",
                                       "text": "You want short answers with bullet points.",
                                       "evidence_span": "I want short answers with bullet points."}), "stop")

    assert scored["matched"] == [] and scored["wrong"] == []
    assert scored["wrong_kind"] == ["ADD You want short answers with bullet points. (preference, not instruction)"]
    assert len(scored["missed"]) == 1


def test_an_instruction_written_as_an_order_is_not_to_the_person() -> None:
    case = _case("instruction_never_do")
    scored = score_case(case, _answer({"op": "ADD", "kind": "instruction", "subject": "emoji use",
                                       "text": "Never use emojis when writing for the person.",
                                       "evidence_span": "Never use emojis when you write for me."}), "stop")

    assert scored["matched"] == [0]
    assert scored["not_to_person"] == ["Never use emojis when writing for the person."]


def test_a_failed_live_call_is_never_recorded_as_an_answer() -> None:
    from tests.evaluation.memory.models import Cassette

    class _NoKey:
        calls: list = []

        def __call__(self, messages: Any, contract: Any) -> Any:
            self.calls.append({"error": "no API key for anthropic (MOTET_ANTHROPIC_API_KEY)", "latency_ms": 0.0})
            return "", "error", None

    cassette = Cassette(path=None, entries={})  # type: ignore[arg-type]
    call = cassette.recorder("scenario:1", _NoKey())  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="recording scenario:1 failed: no API key"):
        call([], None)
    assert cassette.entries == {}
