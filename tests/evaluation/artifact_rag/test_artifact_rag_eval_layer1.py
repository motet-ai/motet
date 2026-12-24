"""
Motet - Artifact RAG evaluation, layer 1 (integration gate)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Runs layer 1 of the artifact RAG evaluation (the corpus and its
    distractors indexed by the real chunker and embedding model, every
    question asked through the retriever) on the Docker test stack and fails
    when a chunk from outside the asker's scope is returned, a question
    errors, recall at 5 falls past the tolerance below the baseline recorded
    for the embedding server's platform, or that platform has no baseline.
    The run's report is written to ``results/layer1-latest.json`` and its
    table printed.

Dependencies:
    - tests.evaluation.artifact_rag.layer1: run_layer1, render, gate_problems, baseline_path
    - tests.evaluation.common: load_report, write_report

Usage:
    docker-compose -f tests/docker-compose.test.yml --profile workers up -d embedding-server
    docker-compose -f tests/docker-compose.test.yml run --rm --no-deps test-runner \\
        pytest tests/evaluation/artifact_rag/test_artifact_rag_eval_layer1.py -q -s

Notes:
    - Without a reachable embedding server the test skips with the command
      that starts it; ``MOTET_MEMORY_EVAL_REQUIRED=1`` (the same switch as
      the memory evaluation, set by CI's evaluation job) turns that skip into
      a failure.
    - Latency is reported, not gated: the Docker runner is not a seat.
"""

from __future__ import annotations

import os

import pytest

from tests.evaluation.artifact_rag import layer1
from tests.evaluation.common import load_report, write_report
from tests.evaluation.memory.layer1 import EmbeddingUnavailable

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]


@pytest.mark.timeout(600)
def test_artifact_rag_eval_layer1_has_no_leaks_and_no_regressions() -> None:
    try:
        report = layer1.run_layer1()
    except EmbeddingUnavailable as exc:
        if os.environ.get("MOTET_MEMORY_EVAL_REQUIRED") == "1":
            pytest.fail(str(exc))
        pytest.skip(str(exc))
    baseline = load_report(layer1.baseline_path(report))
    write_report(layer1.LATEST_PATH, report)
    print("\n" + layer1.render(report, baseline))
    assert baseline is not None, layer1.no_baseline_problem(report)
    assert layer1.gate_problems(report, baseline) == []
