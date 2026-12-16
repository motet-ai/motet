"""
Motet - Memory evaluation: embedding comparison tool tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Unit tests for ``tests/evaluation/memory/embeddings.py``: the
    retrieval set built from ``scenarios.yaml`` (second-person facts, no
    superseded or forbidden fact among the candidates, the indirect
    targets present), and the metrics (AUC, threshold recall and
    precision, best F1, recall@k) on a toy scorer.

Dependencies:
    - pytest
    - tests.evaluation.memory.embeddings

Usage:
    pytest tests/unit/evaluation/test_memory_embedding_eval.py -q
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.evaluation.memory import embeddings as ev

pytestmark = pytest.mark.unit


def test_the_set_holds_second_person_facts_and_the_indirect_targets(tmp_path: Path) -> None:
    data = ev.build(tmp_path / "set.json")
    by_scenario = {a["scenario"]: a for a in data["asks"]}
    for target in ev.TARGETS:
        assert target in by_scenario, target
    cooking = by_scenario["recall_indirect_cooking"]
    assert cooking["candidates"]["diet"] == "You are vegetarian and never eat meat"
    job = by_scenario["supersede_job"]
    assert "nurse" not in job["candidates"] and job["required"] == ["teacher"]
    assert data["searches"] and all(s["required"] for s in data["searches"])


def test_metrics_on_a_toy_scorer() -> None:
    assert ev.auc([0.9, 0.8], [0.1, 0.85]) == 0.75
    assert ev.at_threshold([0.9, 0.2], [0.5, 0.1], 0.4) == (0.5, 0.5)
    assert ev.best_f1([0.9, 0.8], [0.1])["f1"] == 1.0
    data = {"asks": [{"scenario": "s", "question": "q", "candidates": {"a": "x", "b": "y"}, "required": ["a"],
                      "abstain": False}], "searches": []}
    result = ev.score_set(data, lambda q, c: {"a": 0.9, "b": 0.2}, name="toy")
    assert (result["recall_at_1"], result["auc"]) == (1.0, 1.0)
