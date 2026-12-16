"""
Motet - LongMemEval-S retrieval evaluation (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    Checks the parts of the LongMemEval-S evaluation that need no stack or
    dataset: turning a session into transcript records, the date shift that
    asks each question now, the stratified sample, the session scores and
    their aggregation (abstention and failed questions left out), and the
    JSON-lines rows a resumed run reads.

Dependencies:
    - tests.evaluation.memory.longmemeval: the pure helpers

Usage:
    pytest tests/unit/evaluation/test_longmemeval.py -q

Notes:
    - The evaluation itself runs in Docker on the test stack
      (``python -m tests.evaluation.memory.longmemeval``).
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Optional

import pytest

from tests.evaluation.memory import longmemeval as lme


def _q(qid: str, qtype: str = "multi-session", answers=("s1",)) -> dict:
    return {
        "question_id": qid, "question_type": qtype, "question": "What did I buy?",
        "question_date": "2023/05/30 (Tue) 23:40", "answer": "a bike", "answer_session_ids": list(answers),
        "haystack_session_ids": ["s0", "s1"],
        "haystack_dates": ["2023/05/20 (Sat) 02:21", "2023/05/29 (Mon) 10:00"],
        "haystack_sessions": [
            [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
            [{"role": "user", "content": "I bought a bike"}, {"role": "assistant", "content": "nice"},
             {"role": "user", "content": "and a helmet"}, {"role": "assistant", "content": "good"}],
        ],
    }


# --- sessions as transcript records ------------------------------------------


def test_a_session_becomes_one_record_per_user_message_and_its_reply() -> None:
    turns = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
             {"role": "user", "content": "c"}, {"role": "assistant", "content": "d"}]
    out = lme.session_exchanges("s", turns, 100.0)
    assert [(e.user, e.agent, e.at, e.index) for e in out] == [("a", "b", 100.0, 0), ("c", "d", 101.0, 1)]


def test_consecutive_user_messages_join_and_a_trailing_one_has_no_reply() -> None:
    turns = [{"role": "assistant", "content": "opening"}, {"role": "user", "content": "a"},
             {"role": "user", "content": "b"}, {"role": "assistant", "content": "c"},
             {"role": "user", "content": "d"}]
    out = lme.session_exchanges("s", turns, 0.0)
    assert [(e.user, e.agent) for e in out] == [("a\nb", "c"), ("d", "")]


def test_history_is_shifted_so_the_question_is_asked_now() -> None:
    q = _q("q1")
    now = 2_000_000_000.0
    records = lme.history(q, now)
    assert len(records) == 3
    ask = lme.parse_date(q["question_date"])
    first = lme.parse_date(q["haystack_dates"][0])
    assert records[0].at == pytest.approx(now - (ask - first))
    assert all(r.at < now for r in records)
    assert [r.session_id for r in records] == ["s0", "s1", "s1"]


def test_dates_parse_as_utc() -> None:
    assert lme.parse_date("1970/01/02 (Fri) 00:00") == 86400.0


# --- sample -----------------------------------------------------------------


def _pool() -> list:
    kinds = ["multi-session"] * 133 + ["temporal-reasoning"] * 133 + ["knowledge-update"] * 78 \
        + ["single-session-user"] * 70 + ["single-session-assistant"] * 56 + ["single-session-preference"] * 30
    return [{"question_id": f"q{i}", "question_type": t} for i, t in enumerate(kinds)]


def test_the_sample_is_proportional_to_question_types() -> None:
    sample = lme.stratified_sample(_pool(), 50)
    counts = Counter(q["question_type"] for q in sample)
    assert len(sample) == 50
    assert counts == {"multi-session": 13, "temporal-reasoning": 13, "knowledge-update": 8,
                      "single-session-user": 7, "single-session-assistant": 6, "single-session-preference": 3}


def test_the_sample_is_the_same_for_a_seed_and_in_dataset_order() -> None:
    pool = _pool()
    a = [q["question_id"] for q in lme.stratified_sample(pool, 20, seed=7)]
    assert a == [q["question_id"] for q in lme.stratified_sample(pool, 20, seed=7)]
    assert a != [q["question_id"] for q in lme.stratified_sample(pool, 20, seed=8)]
    assert a == sorted(a, key=lambda qid: int(qid[1:]))


def test_a_sample_as_big_as_the_pool_is_the_pool() -> None:
    pool = _pool()[:10]
    assert lme.stratified_sample(pool, 50) == pool


def test_abstention_questions_are_named_by_their_id() -> None:
    assert lme.is_abstention({"question_id": "abc_abs"}) and not lme.is_abstention({"question_id": "abc"})


# --- scores -----------------------------------------------------------------


def test_scores_count_sessions_of_the_top_five_results() -> None:
    assert lme.score(["a", "b"], ["a", "x", "b", "y", "z"]) == {
        "recall_all_at_5": 1.0, "any_hit_at_5": 1.0, "fractional_recall_at_5": 1.0}
    assert lme.score(["a", "b"], ["a", "a", "x", "y", "z", "b"]) == {
        "recall_all_at_5": 0.0, "any_hit_at_5": 1.0, "fractional_recall_at_5": 0.5}
    assert lme.score(["a"], []) == {"recall_all_at_5": 0.0, "any_hit_at_5": 0.0, "fractional_recall_at_5": 0.0}


def test_a_question_without_answer_sessions_cannot_be_scored() -> None:
    with pytest.raises(ValueError):
        lme.score([], ["a"])


def _row(qid: str, qtype: str, hybrid: dict | None, *, abstention: bool = False, error: str | None = None) -> dict:
    search = {"scores": hybrid, "sessions": ["s1"], "latency_ms": 100.0} if hybrid is not None else None
    return {"question_id": qid, "question_type": qtype, "abstention": abstention, "error": error, "records": 240,
            "answer_sessions": ["s1"], "write_seconds": 300.0, "search_seconds": 1.0, "hybrid": search,
            "vector_only": {"scores": hybrid, "sessions": ["s1"], "latency_ms": 90.0} if hybrid is not None else None}


def test_aggregate_leaves_out_abstention_and_failed_questions() -> None:
    full = {"recall_all_at_5": 1.0, "any_hit_at_5": 1.0, "fractional_recall_at_5": 1.0}
    half = {"recall_all_at_5": 0.0, "any_hit_at_5": 1.0, "fractional_recall_at_5": 0.5}
    rows = [_row("a", "multi-session", full), _row("b", "multi-session", half),
            _row("c", "temporal-reasoning", None, abstention=True),
            _row("d", "temporal-reasoning", None, error="RuntimeError: boom")]
    agg = lme.aggregate(rows)
    assert (agg["questions"], agg["answerable"], agg["abstention"], agg["errors"]) == (4, 3, 1, 1)
    assert agg["overall"]["hybrid"] == {"recall_all_at_5": 0.5, "any_hit_at_5": 1.0,
                                        "fractional_recall_at_5": 0.75, "results_mean": 1.0, "precision": 1.0,
                                        "questions": 2}
    assert agg["searches"] == ["hybrid", "vector_only"]
    assert agg["by_type"]["temporal-reasoning"]["hybrid"]["recall_all_at_5"] is None
    assert agg["records_per_question_p50"] == 240


def test_a_resumed_run_reads_the_rows_written_so_far(tmp_path: Path) -> None:
    path = tmp_path / "run.jsonl"
    assert lme.read_rows(path) == []
    path.write_text(json.dumps({"question_id": "a"}) + "\n\n" + json.dumps({"question_id": "b"}) + "\n")
    assert [r["question_id"] for r in lme.read_rows(path)] == ["a", "b"]


def test_render_names_both_searches_and_every_type() -> None:
    full = {"recall_all_at_5": 1.0, "any_hit_at_5": 1.0, "fractional_recall_at_5": 1.0}
    report = {"date": "2026-11-01", "commit": "abc", "aggregate": lme.aggregate([_row("a", "knowledge-update", full)])}
    text = lme.render(report)
    assert "hybrid" in text and "vector_only" in text and "knowledge-update" in text


# --- ranking rules ----------------------------------------------------------

def _c(mid: str, session: str, fused: float, *, at: float = 100.0, inside: bool = True,
       clears: Optional[bool] = None) -> lme.Candidate:
    return lme.Candidate(memory_id=mid, session_id=session, at=at, fused=fused, inside=inside,
                         clears=fused >= 0.52 if clears is None else clears)


def _rank(pool, *, strict=False, **rule):
    return lme.rank(pool, strict=strict, **rule)


STRICT = lme.VARIANTS["strict"]


def test_the_strict_rule_keeps_records_over_the_floor_inside_the_window_best_first() -> None:
    pool = [_c("a", "s1", 0.6, inside=False), _c("b", "s2", 0.7), _c("c", "s3", 0.4), _c("d", "s4", 0.55)]
    assert _rank(pool, **STRICT) == ["s2", "s4"]
    assert _rank([_c("a", "s1", 0.4, clears=True)], **STRICT) == ["s1"]


def test_soft_dates_rank_the_window_first_and_fill_from_outside() -> None:
    pool = [_c("a", "s1", 0.9, inside=False), _c("b", "s2", 0.6)]
    assert _rank(pool, **lme.VARIANTS["soft_dates"]) == ["s2", "s1"]
    assert _rank([_c("a", "s1", 0.9, inside=False)], **lme.VARIANTS["soft_dates"]) == ["s1"]


def test_soft_dates_stay_a_filter_when_the_search_keeps_to_the_window() -> None:
    pool = [_c("a", "s1", 0.9, inside=False), _c("b", "s2", 0.6)]
    assert _rank(pool, strict=True, **lme.VARIANTS["soft_dates"]) == ["s2"]


def test_a_relative_floor_keeps_records_near_the_best_only_once_one_clears() -> None:
    pool = [_c("a", "s1", 0.56), _c("b", "s2", 0.50), _c("c", "s3", 0.44)]
    assert _rank(pool, **lme.VARIANTS["relative_0.10"]) == ["s1", "s2"]
    assert _rank(pool, **{**lme.VARIANTS["relative_0.10"], "relative": 0.05}) == ["s1"]
    assert _rank([_c("b", "s2", 0.50)], **lme.VARIANTS["relative_0.10"]) == []


def test_one_record_per_conversation_lets_other_conversations_in() -> None:
    pool = [_c(str(i), "s1", 0.9 - i / 100) for i in range(5)] + [_c("x", "s2", 0.6)]
    assert _rank(pool, **STRICT) == ["s1"] * 5
    assert _rank(pool, **lme.VARIANTS["per_conversation"]) == ["s1", "s2"]


def test_the_current_rule_is_the_searchs_own() -> None:
    from motet.core.memory import conversation_search as cs

    assert lme.VARIANTS["current"] == {"dates": "soft", "relative": cs.SEARCH_NEAR_BEST, "per_conversation": True}


def test_aggregate_reports_each_rule_with_what_it_returned() -> None:
    full = {"recall_all_at_5": 1.0, "any_hit_at_5": 1.0, "fractional_recall_at_5": 1.0}
    row = _row("a", "multi-session", full)
    row["current"] = {"sessions": ["s1"], "scores": full}
    row["per_conversation"] = {"sessions": ["s1", "s9", "s8"], "scores": full}
    row["current_matches_hybrid"] = True
    agg = lme.aggregate([row])
    assert agg["searches"] == ["hybrid", "vector_only", "current", "per_conversation"]
    assert agg["overall"]["per_conversation"]["results_mean"] == 3.0
    assert agg["overall"]["per_conversation"]["precision"] == round(1 / 3, 4)
    assert agg["current_reproduces_hybrid"] == 1
    assert "per_conversation" in lme.render({"date": "d", "commit": "c", "aggregate": agg})
