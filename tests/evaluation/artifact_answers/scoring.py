"""
Motet - Artifact answers evaluation scoring

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-23

Description:
    Scores one real turn of the artifact answers evaluation and aggregates
    a run. Per turn: whether the reply says the expected answer (accepted
    spellings, required terms, forbidden near-miss numbers), whether it
    cites the planted fact's page, whether the planted passage reached the
    model (an attached file's text that holds the fact, whole or in its
    outline's opening, or a file tool call), whether the turn's structured
    citations mark the fact's file and page as cited (``cites_source``), and
    what the turn cost (model calls, tool calls, tokens, dollars, seconds). A wrong
    answer whose passage never reached the model is a retrieval failure; one
    whose passage did is a model failure. Per run: pass rates by scenario
    kind and model, cost and latency percentiles, and the file tokens spent
    on turns that needed no file.

Dependencies:
    - tests.evaluation.common: percentiles
    - tests.evaluation.artifact_answers.scenarios / corpus: what each turn expects

Usage:
    from tests.evaluation.artifact_answers.scoring import TurnRecord, score_turn, summarize

    record = TurnRecord(response="The cap is USD 2,400,000 (p. 81).", ...)
    scored = score_turn(..., record=record, inline_facts={...})
    report = summarize([scored, ...])

Notes:
    - Matching is case-insensitive on whitespace-collapsed text; ``a|b`` in
      ``all`` accepts either spelling.
    - ``inline_facts`` (the runner's) are the facts an attachment shows
      the model: the whole text of a file within the per-document budget,
      or the opening of a longer file's outline.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set

from tests.evaluation.artifact_answers.corpus import Fact
from tests.evaluation.artifact_answers.scenarios import Expect
from tests.evaluation.common import percentile

FILE_TOOLS = ("core.search_artifacts", "core.artifact_read", "core.artifact_view")


@dataclass
class TurnRecord:
    """What a finished turn returned, reduced to what scoring reads."""

    response: str = ""
    tools: List[str] = field(default_factory=list)
    model_calls: Optional[int] = None
    cost_usd: Optional[float] = None
    input_tokens: Optional[int] = None
    cached_input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    seconds: float = 0.0
    citations: List[Dict[str, Any]] = field(default_factory=list)  # the turn's citations: file, page, cited
    conversation_files: List[str] = field(default_factory=list)  # filenames attached in this conversation so far
    error: Optional[str] = None


@dataclass
class ScoredTurn:
    scenario: str
    kind: str
    model: str
    repeat: int
    turn: int
    say: str
    answered: Optional[bool]
    problems: List[str]
    cites_page: Optional[bool]
    cites_source: Optional[bool]  # a citation the reply cites is the fact's file and page (None without a page)
    grounded: Optional[str]  # "inline", "tool", or None when the passage never reached the model
    failure: Optional[str]  # "retrieval", "model", "error" or None
    files_needed: bool
    record: TurnRecord


def _norm(text: str) -> str:
    return " ".join((text or "").lower().replace("’", "'").split())


def answer_problems(expect: Expect, response: str) -> List[str]:
    """Why a reply does not say what ``expect`` asks (empty when it does)."""
    reply = _norm(response)
    problems: List[str] = []
    if expect.any and not any(_norm(option) in reply for option in expect.any):
        problems.append(f"says none of {expect.any}")
    missing = [term for term in expect.all if not any(_norm(o) in reply for o in term.split("|"))]
    if missing:
        problems.append(f"does not say {missing}")
    said = [term for term in expect.none if _norm(term) in reply]
    if said:
        problems.append(f"says near-miss {said}")
    return problems


def cites_page(response: str, page: Optional[int]) -> Optional[bool]:
    """Whether the reply names the fact's page (``page 81``, ``p. 81``, ``pp. 80-81``)."""
    if page is None:
        return None
    pattern = rf"\b(?:page|pages|pg\.?|p\.|pp\.)\s*(?:\d+\s*[-–]\s*)?{page}\b"
    return bool(re.search(pattern, response or "", flags=re.IGNORECASE))


def cites_source(fact: Optional[Fact], record: TurnRecord) -> Optional[bool]:
    """Whether a citation the reply cites is the planted fact's file and page."""
    if fact is None or fact.page is None:
        return None
    return any(c.get("cited") and c.get("file") == fact.filename and c.get("page") == fact.page
               for c in record.citations)


def grounding(fact: Optional[Fact], record: TurnRecord, inline_facts: Set[str]) -> Optional[str]:
    """How the planted passage reached the model, if it did.

    ``inline_facts`` are the fact ids an attachment of their file shows the
    model (its whole text, or its outline's opening).
    """
    if fact is None:
        return None
    if fact.filename in record.conversation_files and fact.id in inline_facts:
        return "inline"
    if any(tool in FILE_TOOLS for tool in record.tools):
        return "tool"
    return None


def score_turn(*, scenario: str, kind: str, model: str, repeat: int, index: int, say: str,
               expect: Optional[Expect], files_needed: bool, fact: Optional[Fact], record: TurnRecord,
               inline_facts: Set[str]) -> ScoredTurn:
    if record.error:
        return ScoredTurn(scenario, kind, model, repeat, index, say, False if expect else None, [record.error],
                          None, None, None, "error", files_needed, record)
    problems = answer_problems(expect, record.response) if expect else []
    answered = (not problems) if expect else None
    grounded = grounding(fact, record, inline_facts)
    failure = None
    if answered is False:
        failure = "model" if grounded else "retrieval"
    return ScoredTurn(scenario, kind, model, repeat, index, say, answered, problems,
                      cites_page(record.response, fact.page if fact else None), cites_source(fact, record),
                      grounded, failure, files_needed, record)


def _rate(rows: Sequence[ScoredTurn], attr: str) -> Optional[float]:
    values = [getattr(r, attr) for r in rows if getattr(r, attr) is not None]
    return round(sum(1 for v in values if v) / len(values), 3) if values else None


def _sum(rows: Sequence[ScoredTurn], attr: str) -> float:
    return round(sum(getattr(r.record, attr) or 0 for r in rows), 4)


def summarize(rows: Sequence[ScoredTurn]) -> Dict[str, Any]:
    """Pass rates by model and kind, failure attribution, cost and latency."""
    graded = [r for r in rows if r.answered is not None]
    by_model: Dict[str, Any] = {}
    for model in sorted({r.model for r in rows}):
        mine = [r for r in graded if r.model == model]
        all_mine = [r for r in rows if r.model == model]
        kinds = {}
        for kind in sorted({r.kind for r in mine}):
            of_kind = [r for r in mine if r.kind == kind]
            kinds[kind] = {"answered": _rate(of_kind, "answered"), "turns": len(of_kind)}
        noise_turns = [r for r in all_mine if not r.files_needed]
        by_model[model] = {
            "answered": _rate(mine, "answered"),
            "cites_page": _rate([r for r in mine if r.cites_page is not None], "cites_page"),
            "cites_source": _rate([r for r in mine if r.cites_source is not None], "cites_source"),
            "failures": {name: sum(1 for r in mine if r.failure == name) for name in ("retrieval", "model", "error")},
            "by_kind": kinds,
            "cost_usd": _sum(all_mine, "cost_usd"),
            "input_tokens": int(_sum(all_mine, "input_tokens")),
            "cached_input_tokens": int(_sum(all_mine, "cached_input_tokens")),
            "seconds_p50": percentile([r.record.seconds for r in all_mine], 50),
            "seconds_p90": percentile([r.record.seconds for r in all_mine], 90),
            "model_calls_mean": (round(sum(r.record.model_calls or 0 for r in all_mine) / len(all_mine), 2)
                                 if all_mine else None),
            "file_tool_calls": sum(sum(1 for t in r.record.tools if t in FILE_TOOLS) for r in all_mine),
            "noise_turns_with_file_context": sum(
                1 for r in noise_turns if any(t in FILE_TOOLS for t in r.record.tools)),
            "noise_turn_input_tokens": int(_sum(noise_turns, "input_tokens")),
        }
    return {"by_model": by_model, "turns": len(rows), "graded_turns": len(graded)}


def case_rows(rows: Sequence[ScoredTurn]) -> Dict[str, Dict[str, Any]]:
    """One case per scenario, model and turn: passed when every repeat answered."""
    cases: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if row.answered is None:
            continue
        key = f"{row.model}/{row.scenario}/{row.turn}"
        case = cases.setdefault(key, {"passed": True, "repeats": 0, "answered": 0, "problems": []})
        case["repeats"] += 1
        case["answered"] += 1 if row.answered else 0
        case["passed"] = case["passed"] and bool(row.answered)
        if row.problems:
            case["problems"].append({"repeat": row.repeat, "problems": row.problems, "failure": row.failure,
                                     "grounded": row.grounded})
    return cases


def turn_dict(row: ScoredTurn) -> Dict[str, Any]:
    out = asdict(row)
    out["record"]["response"] = row.record.response[:1200]
    return out
