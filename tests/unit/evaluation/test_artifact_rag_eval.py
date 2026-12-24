"""
Motet - Artifact RAG evaluation harness (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Checks the parts of the artifact RAG evaluation that need no stack: the
    corpus file and its validation (every expected phrase is in its
    document, expected documents are in scope, forbidden documents are not),
    the distractor generator (deterministic, free of the corpus's
    identifiers, long enough to chunk), scoring (hit ranks, recall@K, MRR,
    isolation, errors), the expected-chunk resolution against real chunks,
    the gate and the committed baselines (one per embedding platform that
    ships), each of which must cover exactly the question ids.

Dependencies:
    - tests.evaluation.artifact_rag: corpus, scoring, layer1 (gate and expected keys)
    - motet.core.artifacts.preparation.strategies.text: the real chunker

Usage:
    pytest tests/unit/evaluation/test_artifact_rag_eval.py -q

Notes:
    - Layer 1 itself runs in Docker
      (``tests/evaluation/artifact_rag/test_artifact_rag_eval_layer1.py``).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.evaluation.artifact_rag import layer1
from tests.evaluation.artifact_rag.corpus import (
    CORPUS_DIR,
    QUERIES_PATH,
    Query,
    distractor_documents,
    distractor_text,
    load_suite,
)
from tests.evaluation.artifact_rag.scoring import TOP_K, by_category, first_hit, score_query, summarize

pytestmark = pytest.mark.unit

IDENTIFIER_RE = re.compile(r"\b(?:INC-\d+|E-\d{4}|FLEET-\d+|HR-\d+|CC-\d|PRN-\d+|TT-\d+|ERN \d+|Kestrel|Tilbury|Ostrava)\b")


def test_the_suite_loads_and_every_phrase_is_in_its_document() -> None:
    suite = load_suite()
    assert len(suite.documents) >= 13 and len(suite.queries) >= 30
    for query in suite.queries:
        for expect in query.expect:
            assert expect.phrase in suite.document(expect.doc).text
            assert suite.document(expect.doc).scope == "project"
        for doc_id in query.forbidden:
            assert suite.document(doc_id).scope != "project" or query.scope == "principal"
    categories = {q.category for q in suite.queries}
    assert categories == {"semantic", "keyword", "mixed", "exact_term", "multilingual", "isolation"}
    for file in CORPUS_DIR.glob("*.md"):
        assert any(d.file == file.name for d in suite.documents), f"{file.name} is not named in queries.yaml"


def test_the_suite_refuses_a_phrase_that_is_not_in_the_document(tmp_path: Path) -> None:
    text = QUERIES_PATH.read_text(encoding="utf-8")
    broken = tmp_path / "queries.yaml"
    broken.write_text(text.replace("cannot take annual leave during the first 90 days", "no such phrase anywhere"))
    with pytest.raises(ValueError, match="is not in leave-policy.md"):
        load_suite(broken)


def test_the_suite_refuses_an_isolation_query_with_an_expectation(tmp_path: Path) -> None:
    text = QUERIES_PATH.read_text(encoding="utf-8")
    broken = tmp_path / "queries.yaml"
    broken.write_text(text.replace("    forbidden: [board]\n", "    forbidden: [board]\n    expect: [{doc: leave, phrase: \"form HR-17\"}]\n"))
    with pytest.raises(ValueError, match="isolation query names forbidden documents and no expect"):
        load_suite(broken)


def test_distractors_are_deterministic_long_and_free_of_the_corpus_identifiers() -> None:
    first = distractor_documents(5, seed=3)
    again = distractor_documents(5, seed=3)
    assert [d.text for d in first] == [d.text for d in again]
    assert [d.text for d in distractor_documents(5, seed=4)] != [d.text for d in first]
    assert [d.id for d in first] == [f"distractor_{n:03d}" for n in range(1, 6)]
    for doc in first:
        assert doc.scope == "project" and len(doc.text) > layer1.SETTINGS["chunk_size"]
        assert not IDENTIFIER_RE.search(doc.text)
    assert distractor_documents(0) == []
    assert distractor_text(0, __import__("random").Random(1)).startswith("# Notes on the community garden (1)")


def _result(**overrides):
    base = dict(
        query_id="q", category="keyword", ask="x", scope="project",
        expected=[("doc", 1)], forbidden_docs=[], in_scope_docs={"doc", "other"},
        ranked_hybrid=[("other", 0), ("doc", 1)], ranked_vector=[("doc", 1)],
        latency_ms=12.0,
    )
    base.update(overrides)
    return score_query(**base)


def test_scoring_reads_the_first_hit_on_each_path() -> None:
    result = _result()
    assert result.hit_rank_hybrid == 2 and result.hit_rank_vector == 1 and result.passed
    assert first_hit([("a", 0), ("b", 0)], {("b", 0)}) == 2 and first_hit([], {("b", 0)}) is None
    miss = _result(ranked_hybrid=[("other", 0)] * TOP_K + [("doc", 1)])
    assert miss.hit_rank_hybrid == TOP_K + 1 and not miss.passed and "no expected chunk in the top 5" in miss.failures()[0]


def test_scoring_fails_a_forbidden_or_out_of_scope_chunk_on_either_path() -> None:
    forbidden = _result(forbidden_docs=["secret"], ranked_vector=[("secret", 0), ("doc", 1)])
    assert forbidden.forbidden_returned == [("secret", 0)] and not forbidden.passed
    stray = _result(ranked_hybrid=[("stranger", 2), ("doc", 1)])
    assert stray.out_of_scope_returned == [("stranger", 2)] and not stray.passed
    isolation = _result(category="isolation", expected=[], forbidden_docs=["secret"], ranked_hybrid=[("doc", 0)], ranked_vector=[])
    assert isolation.passed
    errored = _result(error="ValueError: boom")
    assert not errored.passed and errored.failures() == ["error: ValueError: boom"]


def test_summary_and_categories_count_hybrid_and_vector_only_separately() -> None:
    results = [
        _result(query_id="a"),
        _result(query_id="b", category="semantic", ranked_hybrid=[("doc", 1)], ranked_vector=[("other", 0)] * 6),
        _result(query_id="c", category="isolation", expected=[], forbidden_docs=["s"], ranked_hybrid=[], ranked_vector=[]),
        _result(query_id="d", error="x", ranked_hybrid=[], ranked_vector=[]),
    ]
    metrics = summarize(results)
    assert metrics["queries"] == 4 and metrics["passed"] == 3 and metrics["errors"] == 1
    assert metrics["recall_at_1"] == 0.5 and metrics["recall_at_5"] == 1.0 and metrics["mrr"] == 0.75
    assert metrics["vector_only_recall_at_5"] == 0.5 and metrics["vector_only_mrr"] == 0.5
    assert metrics["isolation_violations"] == 0 and metrics["retrieve_p50_ms"] == 12.0
    cats = by_category(results)
    assert set(cats) == {"keyword", "semantic", "isolation"}
    assert cats["semantic"]["recall_at_5"] == 1.0 and cats["semantic"]["vector_only_recall_at_5"] == 0.0
    case = results[0].to_case()
    assert case["passed"] and case["ranked_hybrid"] == ["other#0", "doc#1"] and case["expected"] == ["doc#1"]


def test_expected_chunks_are_resolved_against_what_the_real_chunker_produced() -> None:
    from motet.core.artifacts.preparation.strategies.text import chunk_text_to_prepared_chunks

    suite = load_suite()
    doc = suite.document("incident")
    chunks = chunk_text_to_prepared_chunks(
        doc.text, source_artifact_id=doc.id, derived_artifact_id=None, tenant_id="t", principal_id="p",
        project_id="default", conversation_id="", chunk_size=layer1.SETTINGS["chunk_size"],
        chunk_overlap=layer1.SETTINGS["chunk_overlap"],
    )
    assert len(chunks) >= 1
    query = next(q for q in suite.queries if q.id == "kw_error_code")
    keys = layer1.expected_keys(query, {"incident": chunks})
    assert keys and all(k[0] == "incident" for k in keys)
    with pytest.raises(ValueError, match="in no chunk"):
        layer1.expected_keys(Query(id="x", category="keyword", ask="x", expect=[
            SimpleNamespace(doc="incident", phrase="this phrase is in no chunk at all")]), {"incident": chunks})


def test_the_gate_names_leaks_errors_and_recall_that_fell_past_the_tolerance() -> None:
    report = {"metrics": {"isolation_violations": 1, "errors": 1, "recall_at_5": 0.70, "vector_only_recall_at_5": 0.50},
              "categories": {"keyword": {"recall_at_5": 0.5, "vector_only_recall_at_5": 0.4}},
              "cases": {"a": {"passed": False, "error": "x"}, "b": {"passed": False}}}
    baseline = {"metrics": {"recall_at_5": 0.74, "vector_only_recall_at_5": 0.60},
                "categories": {"keyword": {"recall_at_5": 0.69, "vector_only_recall_at_5": 0.38}},
                "cases": {"a": {"passed": True}, "b": {"passed": True}}}
    problems = layer1.gate_problems(report, baseline)
    assert problems[0].startswith("1 chunk(s) returned from outside")
    assert problems[1] == "questions that errored: a"
    assert problems[2] == "vector_only_recall_at_5 fell to 0.50 from the baseline's 0.60"
    assert problems[3] == "keyword recall_at_5 fell to 0.50 from the baseline's 0.69"
    assert len(problems) == 4  # overall recall_at_5 0.70 vs 0.74 is within the tolerance; no per-question regressions
    clean = {"metrics": {"isolation_violations": 0, "errors": 0, "recall_at_5": 0.74, "vector_only_recall_at_5": 0.6},
             "categories": {}, "cases": {}}
    assert layer1.gate_problems(clean, baseline) == [] and layer1.gate_problems(clean, None) == []


# What ships: x86 hosts run the int8 text backbone on torch's x86 engine, ARM (Apple silicon stacks) on qnnpack.
SHIPPED_PLATFORMS = {"x86_64-int8-x86", "aarch64-int8-qnnpack"}


def test_each_shipped_embedding_platform_has_a_baseline_that_covers_exactly_the_questions() -> None:
    baselines = {path.name[len(layer1.BASELINE_PREFIX):-len(".json")]: json.loads(path.read_text(encoding="utf-8"))
                 for path in layer1.baseline_paths()}
    # No float32 baseline: no stack embeds text in float32, so a run that matches one measures nothing that ships.
    assert set(baselines) == SHIPPED_PLATFORMS
    for platform, baseline in baselines.items():
        assert baseline["settings"]["embedding_platform"] == platform
        assert layer1.baseline_path(baseline).name == f"baseline_layer1.{platform}.json"
        assert set(baseline["cases"]) == {q.id for q in load_suite().queries}, (
            f"the {platform} baseline does not match queries.yaml; run layer 1 with --write-baseline on that platform"
        )
        assert baseline["metrics"]["isolation_violations"] == 0 and baseline["metrics"]["errors"] == 0
        assert baseline["settings"]["distractors"] == layer1.DEFAULT_DISTRACTORS


def test_a_run_is_compared_with_its_own_platforms_baseline_and_one_without_is_told_so() -> None:
    assert layer1.embedding_platform({"machine": "x86_64", "text_backbone": "int8-x86"}) == "x86_64-int8-x86"
    report = {"settings": {"embedding_platform": "aarch64-float32"}}
    assert layer1.baseline_path(report).name == "baseline_layer1.aarch64-float32.json"
    assert not layer1.baseline_path(report).exists()
    problem = layer1.no_baseline_problem(report)
    assert "aarch64-float32" in problem and "x86_64-int8-x86" in problem and "aarch64-int8-qnnpack" in problem



def test_a_server_that_does_not_report_its_platform_is_told_so_and_has_no_baseline() -> None:
    platform = layer1.embedding_platform({"ready": True, "model": "google/embeddinggemma-2"})
    assert platform == layer1.UNREPORTED_PLATFORM
    report = {"settings": {"embedding_platform": platform}}
    assert not layer1.baseline_path(report).exists()
    assert "does not report its platform" in layer1.no_baseline_problem(report)
