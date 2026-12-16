"""
Motet - Tests: memory's per-model similarity floors

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    The stack's model has a complete, ordered set of floors; a model with no
    set cannot be the stack's model; ``floors()`` follows the configured
    model; ``admit`` reads the model's recall floor unless a caller gives
    one. The unit suite otherwise runs on its own set (``UNIT_FLOORS`` in
    the suite's conftest), which these tests step around where they test
    the real lookup.

Dependencies:
    - motet.core.memory.floors, motet.core.memory.fusion

Usage:
    pytest tests/unit/core/memory/test_floors.py -q

Notes:
    - A new model's set is added from the memory evaluation, never guessed.
"""

from __future__ import annotations

import pytest

from motet.core.memory import floors as floors_module
from motet.core.memory.floors import FLOORS_BY_MODEL, Floors, floors, floors_for
from motet.core.memory.fusion import Signals, admit

pytestmark = pytest.mark.unit

GEMMA = "google/embeddinggemma-2"


def test_the_stacks_model_has_a_complete_ordered_set() -> None:
    gemma = floors_for(GEMMA)
    assert isinstance(gemma, Floors) and set(FLOORS_BY_MODEL) == {GEMMA}
    # The lower weak-match cosine sits under the recall floor; the forget floor and its margin are consistent.
    assert gemma.weak_match_min_similarity < gemma.recall_min_similarity <= gemma.forget_min_similarity
    assert 0 < gemma.forget_match_margin < 0.2 and 0 < gemma.weak_match_below < 1
    assert gemma.search_min_score < gemma.search_min_similarity and gemma.anchor_min_similarity > 0.5


def test_an_unknown_model_cannot_be_the_stacks_model() -> None:
    with pytest.raises(ValueError, match="no memory similarity floors"):
        floors_for("acme/some-model")


def test_floors_follow_the_configured_model(monkeypatch) -> None:
    monkeypatch.setattr(floors_module, "_for_configured", floors_for)  # the real lookup, not the suite's set
    monkeypatch.setenv("MOTET_EMBEDDING_MODEL", GEMMA)
    assert floors() is floors_for(GEMMA)
    monkeypatch.setenv("MOTET_EMBEDDING_MODEL", "acme/some-model")
    with pytest.raises(ValueError, match="no memory similarity floors"):
        floors()


def test_admit_reads_the_models_floor_unless_one_is_given(monkeypatch) -> None:
    monkeypatch.setattr(floors_module, "_for_configured", floors_for)
    monkeypatch.setenv("MOTET_EMBEDDING_MODEL", GEMMA)
    none = Signals(keyword=0.0, entity=0.0)
    assert not admit(similarity=0.70, signals=none)          # under Gemma's 0.77
    assert admit(similarity=0.70, signals=none, min_similarity=0.6)
    assert admit(similarity=0.80, signals=none)
