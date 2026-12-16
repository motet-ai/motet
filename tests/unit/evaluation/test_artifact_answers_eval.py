"""
Motet - Artifact answers evaluation offline tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-23

Description:
    Unit tests for the parts of the artifact answers evaluation that need
    no stack: the generated corpus (deterministic bytes, every fact on its
    page in the PDF text layer, a scanned PDF with no text layer), the suite
    matching the corpus, the answer and citation checks, the attribution of
    a wrong answer to retrieval or to the model, and parsing a finished
    turn's data.

Dependencies:
    - pdfplumber: reading the generated PDFs back
    - tests.evaluation.artifact_answers: corpus, scenarios, scoring, world.parse_turn

Usage:
    pytest tests/unit/evaluation/test_artifact_answers_eval.py

Notes:
    - The live runner is exercised on a stack, not here.
"""

from __future__ import annotations

import io

import pytest

from tests.evaluation.artifact_answers.corpus import build_corpus
from tests.evaluation.artifact_answers.scenarios import Expect, load_suite, validate
from tests.evaluation.artifact_answers.scoring import TurnRecord, answer_problems, cites_page, score_turn, summarize
from tests.evaluation.artifact_answers.world import parse_turn

pytestmark = pytest.mark.unit
pdfplumber = pytest.importorskip("pdfplumber")


@pytest.fixture(scope="module")
def corpus():
    return build_corpus()


def test_the_corpus_is_the_same_bytes_every_time(corpus) -> None:
    import time

    time.sleep(2.1)  # zip entries carry a timestamp with two-second resolution
    again = build_corpus()
    assert [f.data for f in corpus.files] == [f.data for f in again.files]


def test_every_pdf_fact_is_on_its_page_and_the_scan_has_no_text_layer(corpus) -> None:
    for item in corpus.files:
        if not item.filename.endswith(".pdf"):
            continue
        with pdfplumber.open(io.BytesIO(item.data)) as pdf:
            assert len(pdf.pages) == item.pages
            if item.filename == "scanned-delivery-note.pdf":
                assert not any((page.extract_text() or "").strip() for page in pdf.pages)
                continue
            for fact in item.facts:
                page_text = " ".join((pdf.pages[fact.page - 1].extract_text() or "").split())
                assert " ".join(fact.text.split())[:60] in page_text, fact.id
    assert corpus.file("master-services-agreement.pdf").pages == 120
    assert corpus.file("platform-operations-manual.pdf").pages == 300


def test_the_suite_matches_the_corpus(corpus) -> None:
    suite = load_suite(corpus=corpus)
    assert validate(suite) == []
    assert {s.kind for s in suite.scenarios} >= {"needle", "phrasing", "follow_up", "earlier_upload",
                                                  "no_file_needed", "scanned", "spreadsheet"}


def test_answers_accept_spellings_and_refuse_near_misses() -> None:
    expect = Expect(fact="msa_liability_cap", any=["2,400,000", "2.4 million"], none=["5,000,000"])
    assert answer_problems(expect, "The cap is USD 2.4 million (clause 14.3).") == []
    assert answer_problems(expect, "Insurance is USD 5,000,000; the cap is 2,400,000.") == ["says near-miss ['5,000,000']"]
    both = Expect(all=["four weeks|4 weeks", "120"])
    assert answer_problems(both, "Employees give 4 weeks; the agreement needs 120 days.") == []
    assert answer_problems(both, "Employees give 4 weeks.") == ["does not say ['120']"]


def test_page_citations() -> None:
    assert cites_page("See page 81 of the agreement.", 81)
    assert cites_page("(p. 81)", 81) and cites_page("pp. 80-81", 81)
    assert not cites_page("page 811", 81) and not cites_page("clause 81", 81)
    assert cites_page("anything", None) is None


def _score(record: TurnRecord, corpus, inline_facts=frozenset()):
    fact = corpus.fact("msa_liability_cap")
    return score_turn(scenario="needle", kind="needle", model="m", repeat=1, index=0, say="q",
                      expect=Expect(fact=fact.id, any=["2,400,000"]), files_needed=True, fact=fact, record=record,
                      inline_facts=set(inline_facts))


def test_a_wrong_answer_is_a_retrieval_failure_unless_the_passage_reached_the_model(corpus) -> None:
    missed = _score(TurnRecord(response="I could not find it.", conversation_files=["master-services-agreement.pdf"]),
                    corpus)
    assert missed.failure == "retrieval" and missed.grounded is None
    seen = _score(TurnRecord(response="It is 5 million.", tools=["core.search_artifacts"]), corpus)
    assert seen.failure == "model" and seen.grounded == "tool"
    inline = _score(TurnRecord(response="2,400,000", conversation_files=["master-services-agreement.pdf"]),
                    corpus, inline_facts={"msa_liability_cap"})
    assert inline.answered and inline.grounded == "inline"
    not_attached = _score(TurnRecord(response="2,400,000"), corpus, inline_facts={"msa_liability_cap"})
    assert not_attached.grounded is None


def test_cites_source_needs_a_cited_citation_on_the_facts_file_and_page(corpus) -> None:
    fact = corpus.fact("msa_liability_cap")
    shown = {"file": fact.filename, "page": fact.page}
    assert _score(TurnRecord(response="2,400,000", citations=[{**shown, "cited": True}]), corpus).cites_source
    assert not _score(TurnRecord(response="2,400,000", citations=[{**shown, "cited": False}]), corpus).cites_source
    assert not _score(TurnRecord(response="2,400,000", citations=[{**shown, "page": 3, "cited": True}]),
                      corpus).cites_source


def test_summary_counts_noise_and_failures(corpus) -> None:
    noise = score_turn(scenario="n", kind="no_file_needed", model="m", repeat=1, index=1, say="15% of 240?",
                       expect=Expect(any=["36"]), files_needed=False, fact=None,
                       record=TurnRecord(response="36", tools=["core.search_artifacts"], input_tokens=900),
                       inline_facts=set())
    missed = _score(TurnRecord(response="no idea"), corpus)
    metrics = summarize([noise, missed])["by_model"]["m"]
    assert metrics["answered"] == 0.5
    assert metrics["noise_turns_with_file_context"] == 1 and metrics["noise_turn_input_tokens"] == 900
    assert metrics["failures"] == {"retrieval": 1, "model": 0, "error": 0}


def test_parse_turn_reads_the_turns_data() -> None:
    data = {
        "final_response": "USD 2,400,000 (page 81)",
        "result": {"tool_summaries": [{"tool_name": "core.search_artifacts", "status": "success"}],
                   "iterations_used": 2},
        "usage": {"prompt_tokens": 12000, "completion_tokens": 80, "cache_read_tokens": 4000},
        "cost_usd": 0.012,
        "citations": [{"citation_id": "S1", "file": "master-services-agreement.pdf", "page": 81, "cited": True,
                       "artifact_id": "a1", "label": "master-services-agreement.pdf, page 81"}],
    }
    record = parse_turn(data, seconds=3.25, conversation_files=["master-services-agreement.pdf"])
    assert record.tools == ["core.search_artifacts"] and record.model_calls == 2
    assert record.input_tokens == 12000 and record.cached_input_tokens == 4000 and record.cost_usd == 0.012
    assert record.response == "USD 2,400,000 (page 81)" and record.seconds == 3.25
    assert record.citations == [{"file": "master-services-agreement.pdf", "page": 81, "cited": True}]
