"""
Motet - Key rotation evaluation harness (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Checks the part of the key rotation evaluation that needs no stack: how
    two answers to the same question are compared (the same ids in the same
    order with scores within the tolerance, the same ids in another order,
    a score past the tolerance, other ids) and that any difference fails
    the phase.

Dependencies:
    - tests.evaluation.key_rotation.run: compare, clean, SCORE_TOLERANCE

Usage:
    pytest tests/unit/evaluation/test_key_rotation_eval.py -q

Notes:
    - The evaluation itself runs on the Docker test stack
      (``python -m tests.evaluation.key_rotation.run``).
"""

from __future__ import annotations

import pytest

from tests.evaluation.key_rotation.run import SCORE_TOLERANCE, baseline, clean, compare

pytestmark = pytest.mark.unit


def test_answers_are_the_same_only_with_the_same_ids_in_order_and_close_scores() -> None:
    before = {
        "same": [("a", 0.9), ("b", 0.5)],
        "near": [("a", 0.9)],
        "order": [("a", 0.9), ("b", 0.5)],
        "scores": [("a", 0.9)],
        "differs": [("a", 0.9), ("b", 0.5)],
        "unscored": [("a#0", None), ("b#1", None)],
    }
    after = {
        "same": [("a", 0.9), ("b", 0.5)],
        "near": [("a", 0.9 + SCORE_TOLERANCE / 2)],
        "order": [("b", 0.5), ("a", 0.9)],
        "scores": [("a", 0.9 + SCORE_TOLERANCE * 10)],
        "differs": [("a", 0.9), ("c", 0.5)],
        "unscored": [("a#0", None), ("b#1", None)],
    }
    result = compare(before, after)
    assert result["questions"] == 6 and result["same"] == 3
    assert [r["q"] for r in result["order"]] == ["order"]
    assert [r["q"] for r in result["scores"]] == ["scores"]
    assert [r["q"] for r in result["differs"]] == ["differs"]
    assert result["max_score_delta"] == pytest.approx(SCORE_TOLERANCE * 10)
    assert not clean(result)


def test_a_surface_that_finds_nothing_before_a_rotation_is_not_a_baseline() -> None:
    found = baseline({"facts": {f"q{i}": [("a", 1.0)] for i in range(9)} | {"q9": [], "unseeded-x": []},
                      "files": {"q": []}, "shelved": {}})
    assert found["facts"] == {"questions": 10, "answered": 9, "ok": True}  # a question about nothing stored aside
    assert not found["files"]["ok"] and not found["shelved"]["ok"]
    assert clean(compare({"q": []}, {"q": []}))  # which is why the baseline is checked on its own


def test_a_question_with_no_answer_afterwards_differs() -> None:
    result = compare({"q": [("a", 1.0)]}, {})
    assert [r["q"] for r in result["differs"]] == ["q"] and not clean(result)
    assert clean(compare({"q": [("a", 1.0)]}, {"q": [("a", 1.0)]}))
