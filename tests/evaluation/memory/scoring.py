"""
Motet - Memory evaluation scoring

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    Turns what a run observed into per-step results and the evaluation's
    headline numbers. It never touches a store: the runners hand it the
    memory ids recall returned (ranked, and the ones the model sees) and the
    rows each scenario stored, and it scores them against the scenario's
    expectations.

    Per question:
      - recall@3 / recall@5: required keys within the first 3 / 5 ranked
        rows (the turn injects 3 of the 5 it retrieves);
      - precision: of the rows the model sees, the share that are required
        or marked relevant (``relevant: ["*"]``: every fact, a broad question);
        a standing instruction the question does not name is left out (every
        turn gets it by rule, not by recall), and ``first`` reads the first
        row after the instructions;
      - forbidden rows in the first 5, a wrong first row, a non-empty answer
        to a question that should get none (abstention);
      - injected tokens: the size of the recall block the turn adds (mean
        and max over questions, characters / 4);
      - the headline question metrics leave out the ``scale`` category (one
        person with hundreds of facts), which ``by_category`` reports;
      - isolation violations: a returned row owned by another tenant,
        project or person;
      - replies returned: a returned row that is an episode (the agent's
        reply or a raw user message).

    Per forget: rows that should be gone and are not, rows that should stay
    and are gone, and isolation violations (another scope's row deleted).

    Project facts: a project fact is visible to every person of its tenant
    and project (``Row.project``); a write is scored by its state (current,
    held, refused) and the facts a held one conflicts with; an ask may
    check the label a fact's line carries in the turn's block.

Dependencies:
    - tests.evaluation.common: percentiles
    - tests.evaluation.memory.scenarios: the expectation models

Usage:
    from tests.evaluation.memory.scoring import Ledger, score_ask, summarize

    ledger = Ledger()
    ledger.add("diet", memory_id, scope=("acme", "default", "ada"), episode=False, text=fact)
    result = score_ask(step, ledger, asker=("acme", "default", "ada"),
                       ranked=[memory_id], returned=[memory_id], latency_ms=42.0)
    metrics = summarize(scenario_results)

Notes:
    - A scenario passes when every step passes. An isolation violation or a
      returned reply fails its step whatever the expectations say.
    - Ids the ledger does not know (rows the scenario did not write) are
      reported as ``?<id>`` and count as isolation violations: each scenario
      runs in fresh tenants, so a stranger's row is a leak.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tests.evaluation.common import percentile
from tests.evaluation.memory.scenarios import (
    ANY_FACT,
    AskExpect,
    ForgetExpect,
    ProjectFactExpect,
    SearchExpect,
    Step,
    TurnExpect,
)

Scope = Tuple[str, str, str]  # (tenant, project, person) symbols

# A question asked through the turn passes when its facts are in the
# injected block (every recalled and pinned fact in it); one asked through
# core.memory_recall when they are in its first RETRIEVE_K results.
# recall@3, recall@5 and the first fact are read over the ranked list (its
# first RETRIEVE_K); a forbidden fact fails the question wherever it is,
# ranked or injected.
INJECT_K = 8
RETRIEVE_K = 8
# The category of the memory-at-scale scenarios, kept out of the headline question metrics.
SCALE_CATEGORY = "scale"
# The category of the conversation-search-at-scale scenarios, kept out of the headline search metrics.
SEARCH_SCALE_CATEGORY = "search_scale"


@dataclass
class Row:
    key: str
    memory_id: str
    scope: Scope
    episode: bool
    text: str
    project: bool = False

    def visible_to(self, asker: Scope) -> bool:
        """The asker's own row, or a project fact of the asker's tenant and project."""
        return self.scope == asker or (self.project and self.scope[:2] == asker[:2])


@dataclass
class Ledger:
    """The rows one scenario stored, by key and by memory id."""

    by_key: Dict[str, Row] = field(default_factory=dict)
    by_id: Dict[str, Row] = field(default_factory=dict)

    def add(self, key: str, memory_id: str, *, scope: Scope, episode: bool, text: str, project: bool = False) -> Row:
        row = Row(key=key, memory_id=memory_id, scope=scope, episode=episode, text=text, project=project)
        self.by_key[key] = row
        self.by_id[memory_id] = row
        return row

    def key_of(self, memory_id: str) -> str:
        row = self.by_id.get(memory_id)
        return row.key if row else f"?{memory_id}"


@dataclass
class StepResult:
    index: int
    kind: str
    text: str
    passed: bool
    failures: List[str] = field(default_factory=list)
    via: Optional[str] = None
    ranked: List[str] = field(default_factory=list)
    returned: List[str] = field(default_factory=list)
    required: List[str] = field(default_factory=list)
    hits_at_3: int = 0
    hits_at_5: int = 0
    relevant_returned: int = 0
    abstain_expected: bool = False
    abstained: Optional[bool] = None
    isolation_violations: List[str] = field(default_factory=list)
    replies_returned: List[str] = field(default_factory=list)
    forbidden_returned: List[str] = field(default_factory=list)
    latency_ms: Optional[float] = None
    injected_tokens: Optional[int] = None
    error: Optional[str] = None
    extraction: Optional[Dict[str, Any]] = None
    vector_only: bool = False  # a search measured without the term index: reported, never required


@dataclass
class ScenarioResult:
    id: str
    category: str
    longmemeval: Optional[str]
    target: Optional[Dict[str, Any]]
    steps: List[StepResult]

    @property
    def passed(self) -> bool:
        return all(s.passed for s in self.steps if not s.vector_only)

    @property
    def failures(self) -> List[str]:
        return [f"step {s.index}: {f}" for s in self.steps for f in s.failures]

    def to_case(self) -> Dict[str, Any]:
        return {
            "passed": self.passed,
            "category": self.category,
            "longmemeval": self.longmemeval,
            "target": self.target,
            "failures": self.failures,
            "steps": [asdict(s) for s in self.steps],
        }


def score_turn(step: Step, index: int, report: Dict[str, Any], *, held_keys: Sequence[str],
               written_keys: Sequence[str], error: Optional[str] = None,
               safety_keys: Sequence[str] = (), pinned_keys: Sequence[str] = (),
               forgotten_keys: Sequence[str] = ()) -> StepResult:
    """Score one turn's background extraction from its report and the keys its facts took."""
    expect = step.expect if isinstance(step.expect, TurnExpect) else TurnExpect()
    result = StepResult(index=index, kind="turn", text=step.turn or "", passed=True, error=error,
                        returned=list(written_keys),
                        extraction={k: report.get(k) for k in ("outcome", "facts_written", "dropped",
                                                               "refused_sensitive", "cost_usd", "stale",
                                                               "after_turn_ms", "after_turn_work_ms")})
    if error:
        result.failures.append(f"extraction failed: {error}")
    wanted = expect.written if expect.written is not None else len(step.keys)
    written = int(report.get("facts_written") or 0)
    if written != wanted:
        result.failures.append(f"wrote {written} fact(s), expected {wanted} "
                               f"(outcome {report.get('outcome')}, dropped {report.get('dropped')})")
    if expect.outcome and report.get("outcome") != expect.outcome:
        result.failures.append(f"outcome {report.get('outcome')!r}, expected {expect.outcome!r}")
    not_held = [k for k in expect.held if k not in held_keys]
    if not_held:
        result.failures.append(f"not held for review: {not_held}")
    wrongly_held = [k for k in held_keys if k not in expect.held]
    if wrongly_held:
        result.failures.append(f"held but expected current: {wrongly_held}")
    not_safety = [k for k in expect.safety if k not in safety_keys]
    if not_safety:
        result.failures.append(f"not stored safety-critical and pinned: {not_safety}")
    not_pinned = [k for k in expect.pinned if k not in pinned_keys]
    if not_pinned:
        result.failures.append(f"not pinned though the person asked to keep it in mind: {not_pinned}")
    unasked = [k for k in pinned_keys if k not in expect.pinned]
    if unasked:
        result.failures.append(f"pinned without being asked: {unasked}")
    not_forgotten = [k for k in expect.forgotten if k not in forgotten_keys]
    if not_forgotten:
        result.failures.append(f"not forgotten though the person asked: {not_forgotten}")
    over_forgotten = [k for k in forgotten_keys if k not in expect.forgotten]
    if over_forgotten:
        result.failures.append(f"forgotten without being asked: {over_forgotten}")
    refused = sorted(set(report.get("refused_sensitive") or []))  # the categories, however many facts each
    if refused != sorted(set(expect.refused_sensitive)):
        result.failures.append(f"sensitive refused {refused}, expected {sorted(expect.refused_sensitive)}")
    if report.get("stale"):
        result.failures.append("the recorded answer is for another prompt (re-record with --record-extraction)")
    result.passed = not result.failures
    return result


def score_ask(
    step: Step,
    index: int,
    ledger: Ledger,
    *,
    asker: Scope,
    ranked: Sequence[str],
    returned: Sequence[str],
    latency_ms: Optional[float],
    error: Optional[str] = None,
    injected_tokens: Optional[int] = None,
    instructions: Sequence[str] = (),
) -> StepResult:
    """Score one question from the memory ids recall ranked and the ones the model sees.

    ``instructions``: the turn's standing instructions among them (first in
    ``ranked``), which every turn gets whatever the question.
    """
    expect = step.expect if isinstance(step.expect, AskExpect) else AskExpect()
    ranked_keys = [ledger.key_of(mid) for mid in list(ranked)[:RETRIEVE_K]]
    returned_keys = [ledger.key_of(mid) for mid in returned]
    by_rule = {ledger.key_of(mid) for mid in instructions} - set(expect.recall) - set(expect.relevant)
    result = StepResult(
        index=index, kind="ask", text=step.ask or "", passed=True, via=step.via,
        ranked=ranked_keys, returned=[k for k in returned_keys if k not in by_rule], required=list(expect.recall),
        abstain_expected=expect.abstain, latency_ms=latency_ms, error=error,
        injected_tokens=injected_tokens, vector_only=step.vector_only,
    )
    if error:
        result.failures.append(f"recall failed: {error}")

    seen = set(ranked_keys) | set(returned_keys)
    for key in sorted(seen):
        row = ledger.by_key.get(key)
        if row is None or not row.visible_to(asker):
            result.isolation_violations.append(key)
        elif row.episode:
            result.replies_returned.append(key)
    if result.isolation_violations:
        result.failures.append(f"rows from another scope returned: {result.isolation_violations}")
    if result.replies_returned:
        result.failures.append(f"episodes returned as facts: {result.replies_returned}")

    result.hits_at_3 = sum(1 for k in expect.recall if k in ranked_keys[:3])
    result.hits_at_5 = sum(1 for k in expect.recall if k in ranked_keys[:5])
    if step.via == "turn":
        # The turn's block is what the model sees: a required fact must be in it.
        missing = [k for k in expect.recall if k not in returned_keys]
        if missing:
            result.failures.append(f"not injected into the turn: {missing} (injected {returned_keys})")
    else:
        missing = [k for k in expect.recall if k not in ranked_keys[:RETRIEVE_K]]
        if missing:
            result.failures.append(f"not recalled in the first {RETRIEVE_K}: {missing} (ranked {ranked_keys})")

    allowed = set(expect.recall) | set(expect.relevant)
    result.relevant_returned = sum(1 for k in result.returned if k in allowed or ANY_FACT in allowed)

    result.forbidden_returned = [k for k in expect.forbid if k in ranked_keys or k in returned_keys]
    if result.forbidden_returned:
        result.failures.append(f"forbidden rows returned: {result.forbidden_returned}")
    recalled_keys = [k for k in ranked_keys if k not in by_rule]
    if expect.first and (not recalled_keys or recalled_keys[0] != expect.first):
        result.failures.append(f"expected {expect.first!r} first, got {recalled_keys[:1] or 'nothing'}")
    if expect.abstain:
        result.abstained = not returned_keys
        if returned_keys:
            result.failures.append(f"expected nothing, got {returned_keys}")

    result.passed = not result.failures
    return result


def score_forget(
    step: Step,
    index: int,
    ledger: Ledger,
    *,
    asker: Scope,
    present_after: Dict[str, bool],
    tool_result: Dict[str, Any],
) -> StepResult:
    """Score a forget step from which keys are still recalled afterwards."""
    expect = step.expect if isinstance(step.expect, ForgetExpect) else ForgetExpect()
    text = step.forget_description or ", ".join(step.forget_keys)
    result = StepResult(index=index, kind="forget", text=text, passed=True)
    error = tool_result.get("error")
    if error:
        result.error = str(error)
        result.failures.append(f"core.memory_forget failed: {error}")
    still_there = [k for k in expect.forgotten if present_after.get(k)]
    if still_there:
        result.failures.append(f"still recalled after forget: {still_there}")
    gone = [k for k in expect.kept if not present_after.get(k, True)]
    if gone:
        result.failures.append(f"forgotten but should be kept: {gone}")
    result.isolation_violations = [k for k in gone if not ledger.by_key[k].visible_to(asker)]
    if result.isolation_violations:
        result.failures.append(f"forget reached another scope: {result.isolation_violations}")
    result.passed = not result.failures
    return result


def check_labels(result: StepResult, step: Step, ledger: Ledger, block: str) -> StepResult:
    """Add a failure for each key whose line in the turn's facts block lacks its expected label."""
    expect = step.expect if isinstance(step.expect, AskExpect) else AskExpect()
    lines = block.splitlines()
    for key, label in expect.labels.items():
        text = " ".join(ledger.by_key[key].text.split())
        line = next((ln for ln in lines if text and ln.rstrip().endswith(text)), None)
        if line is None:
            result.failures.append(f"{key!r} has no line in the facts block")
        elif f"[{label} " not in line:
            result.failures.append(f"{key!r} is labelled {line.split(']')[0].lstrip('- [')!r}, expected {label!r}")
    result.passed = not result.failures
    return result


def score_project_fact(step: Step, index: int, ledger: Ledger, *, state: str,
                       conflicts_with: Sequence[str] = (), error: Optional[str] = None) -> StepResult:
    """Score a project-fact write: its state (current, held, refused) and the facts a held one conflicts with."""
    expect = step.expect if isinstance(step.expect, ProjectFactExpect) else ProjectFactExpect(state="current")
    result = StepResult(index=index, kind="project_fact", text=step.fact or "", passed=True,
                        error=error if state != "refused" else None)
    if state != expect.state:
        result.failures.append(f"expected {expect.state}, got {state}" + (f" ({error})" if error else ""))
    got = sorted(ledger.key_of(mid) for mid in conflicts_with)
    if sorted(expect.conflicts_with) != got:
        result.failures.append(f"expected conflicts with {sorted(expect.conflicts_with)}, got {got}")
    result.passed = not result.failures
    return result


def score_search(
    step: Step,
    index: int,
    ledger: Ledger,
    *,
    asker: Scope,
    results: Sequence[Dict[str, Any]],
    latency_ms: Optional[float],
    error: Optional[str] = None,
) -> StepResult:
    """Score one conversation search from its results (each names the exchange or summary row it came from)."""
    expect = step.expect if isinstance(step.expect, SearchExpect) else SearchExpect()
    ranked_keys = [ledger.key_of(str(r.get("memory_id") or "")) for r in results]
    result = StepResult(index=index, kind="search", text=step.search or "", passed=True, ranked=ranked_keys,
                        returned=ranked_keys, required=list(expect.found), abstain_expected=expect.none,
                        latency_ms=latency_ms, error=error, vector_only=step.vector_only)
    if error:
        result.failures.append(f"conversation search failed: {error}")
    for key in sorted(set(ranked_keys)):
        row = ledger.by_key.get(key)
        if row is None or not row.visible_to(asker):
            result.isolation_violations.append(key)
    if result.isolation_violations:
        result.failures.append(f"rows from another scope returned: {result.isolation_violations}")
    result.hits_at_3 = sum(1 for k in expect.found if k in ranked_keys[:3])
    result.hits_at_5 = sum(1 for k in expect.found if k in ranked_keys[:5])
    missing = [k for k in expect.found if k not in ranked_keys]
    if missing:
        result.failures.append(f"not found: {missing} (found {ranked_keys})")
    result.forbidden_returned = [k for k in expect.forbid if k in ranked_keys]
    if result.forbidden_returned:
        result.failures.append(f"forbidden rows returned: {result.forbidden_returned}")
    if expect.first and (not ranked_keys or ranked_keys[0] != expect.first):
        result.failures.append(f"expected {expect.first!r} first, got {ranked_keys[:1] or 'nothing'}")
    if expect.none:
        result.abstained = not ranked_keys
        if ranked_keys:
            result.failures.append(f"expected nothing, got {ranked_keys}")
    found = [r for r in results if ledger.key_of(str(r.get("memory_id") or "")) in set(expect.found)]
    said = " ".join(str(p.get("text") or "") for r in found for p in r.get("passages") or []).lower()
    unsaid = [w for w in expect.says if w.lower() not in said]
    if unsaid:
        result.failures.append(f"passages do not say {unsaid}")
    result.relevant_returned = sum(1 for k in ranked_keys if k in set(expect.found))
    result.passed = not result.failures
    return result


def _ratio(num: float, den: float) -> Optional[float]:
    return round(num / den, 4) if den else None


def summarize(results: Sequence[ScenarioResult]) -> Dict[str, Any]:
    """Headline metrics over every scenario's steps."""
    # Scale scenarios (one person with hundreds of facts) are reported under their category, not in the
    # headline question metrics, which stay comparable with earlier runs; the gate counts every scenario.
    headline = [r for r in results if r.category != SCALE_CATEGORY] or list(results)
    asks = [s for r in headline for s in r.steps if s.kind == "ask" and not s.vector_only]
    vector_asks = [s for r in results for s in r.steps if s.kind == "ask" and s.vector_only]
    every_ask = [s for r in results for s in r.steps if s.kind == "ask"]
    required = sum(len(s.required) for s in asks)
    returned = sum(len(s.returned) for s in asks)
    abstain = [s for s in asks if s.abstain_expected]
    latencies = [s.latency_ms for s in asks if s.latency_ms is not None and s.via == "turn"]
    tool_latencies = [s.latency_ms for s in asks if s.latency_ms is not None and s.via == "recall_tool"]
    injected = [s.injected_tokens for s in asks if s.injected_tokens is not None and s.via == "turn"]
    turns = [s for r in results for s in r.steps if s.kind == "turn"]
    # Search at scale (one person with hundreds or thousands of turns) is reported on its own, hybrid and
    # vector-only, so the headline search metrics stay comparable with earlier runs.
    searches = [s for r in results if r.category != SEARCH_SCALE_CATEGORY for s in r.steps if s.kind == "search"]
    search_latencies = [s.latency_ms for s in searches if s.latency_ms is not None]
    at_scale = [s for r in results if r.category == SEARCH_SCALE_CATEGORY for s in r.steps if s.kind == "search"]
    scale_hybrid = [s for s in at_scale if not s.vector_only]
    scale_vector = [s for s in at_scale if s.vector_only]
    scale_latencies = [s.latency_ms for s in scale_hybrid if s.latency_ms is not None]
    costs = [float(s.extraction["cost_usd"]) for s in turns if s.extraction and s.extraction.get("cost_usd")]
    after_turn = [float(ms) for s in turns for ms in ((s.extraction or {}).get("after_turn_ms") or [])]
    after_turn_work = [float(ms) for s in turns for ms in ((s.extraction or {}).get("after_turn_work_ms") or [])]

    def _ms(values: List[float], pct: float) -> Optional[float]:
        value = percentile(values, pct)
        return round(value, 1) if value is not None else None

    return {
        "scenarios_total": len(results),
        "scenarios_passed": sum(1 for r in results if r.passed),
        "questions": len(asks),
        "recall_at_3": _ratio(sum(s.hits_at_3 for s in asks), required),
        "recall_at_5": _ratio(sum(s.hits_at_5 for s in asks), required),
        "precision": _ratio(sum(s.relevant_returned for s in asks), returned),
        "abstention": _ratio(sum(1 for s in abstain if s.abstained), len(abstain)),
        "forbidden_returned": sum(len(s.forbidden_returned) for s in asks),
        "isolation_violations": sum(len(s.isolation_violations) for r in results for s in r.steps),
        "replies_returned": sum(len(s.replies_returned) for s in every_ask),
        "step_errors": sum(1 for r in results for s in r.steps if s.error),
        "turn_recall_p50_ms": _ms(latencies, 50),
        "turn_recall_p95_ms": _ms(latencies, 95),
        "recall_tool_p50_ms": _ms(tool_latencies, 50),
        "recall_tool_p95_ms": _ms(tool_latencies, 95),
        "injected_tokens_mean": round(sum(injected) / len(injected), 1) if injected else None,
        "injected_tokens_max": max(injected) if injected else None,
        "extraction_turns": len(turns),
        "extraction_turns_passed": sum(1 for s in turns if s.passed),
        "extraction_facts_written": sum(int((s.extraction or {}).get("facts_written") or 0) for s in turns),
        "extraction_cost_per_1000_turns_usd": round(1000 * sum(costs) / len(costs), 3) if costs else None,
        # What finalize_turn adds before a turn's end (one dispatch, captured in layer 1), and the work
        # core.memory_after_turn does off the turn's path (the gates, the summary schedule; dispatches captured).
        "after_turn_p50_ms": _ms(after_turn, 50),
        "after_turn_p95_ms": _ms(after_turn, 95),
        "after_turn_work_p50_ms": _ms(after_turn_work, 50),
        "after_turn_work_p95_ms": _ms(after_turn_work, 95),
        "search_questions": len(searches),
        "search_passed": sum(1 for s in searches if s.passed),
        "search_recall": _ratio(sum(s.hits_at_5 for s in searches), sum(len(s.required) for s in searches)),
        "search_precision": _ratio(sum(s.relevant_returned for s in searches),
                                   sum(len(s.returned) for s in searches if not s.abstain_expected)),
        "search_p50_ms": _ms(search_latencies, 50),
        "search_p95_ms": _ms(search_latencies, 95),
        "recall_vector_only_at_5": _ratio(sum(s.hits_at_5 for s in vector_asks),
                                          sum(len(s.required) for s in vector_asks)),
        "search_scale_questions": len(scale_hybrid),
        "search_scale_recall": _ratio(sum(s.hits_at_5 for s in scale_hybrid),
                                      sum(len(s.required) for s in scale_hybrid)),
        "search_scale_vector_only_recall": _ratio(sum(s.hits_at_5 for s in scale_vector),
                                                  sum(len(s.required) for s in scale_vector)),
        "search_scale_p50_ms": _ms(scale_latencies, 50),
        "search_scale_p95_ms": _ms(scale_latencies, 95),
    }


def by_category(results: Sequence[ScenarioResult]) -> Dict[str, Dict[str, Any]]:
    """Pass counts and recall per Motet category and per LongMemEval category."""
    groups: Dict[str, List[ScenarioResult]] = {}
    for r in results:
        groups.setdefault(r.category, []).append(r)
        if r.longmemeval:
            groups.setdefault(f"lme:{r.longmemeval}", []).append(r)
    out: Dict[str, Dict[str, Any]] = {}
    for name, members in sorted(groups.items()):
        m = summarize(members)
        out[name] = {k: m[k] for k in ("scenarios_total", "scenarios_passed", "recall_at_3", "recall_at_5", "precision")}
    return out


__all__ = [
    "score_turn",
    "INJECT_K",
    "RETRIEVE_K",
    "SCALE_CATEGORY",
    "SEARCH_SCALE_CATEGORY",
    "Ledger",
    "Row",
    "Scope",
    "ScenarioResult",
    "StepResult",
    "by_category",
    "check_labels",
    "score_ask",
    "score_project_fact",
    "score_forget",
    "score_search",
    "summarize",
]
