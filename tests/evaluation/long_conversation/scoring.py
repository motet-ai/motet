"""
Motet - Long-conversation evaluation: scoring

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Scores each turn of the long-conversation evaluation and sums a run:

      - a probe passes when its reply holds every expected string (case and
        spacing ignored) or, for an exact probe, is that one word once
        punctuation is stripped;
      - every turn keeps what the history budget did (``token_budget_dropped``,
        ``system_messages_kept`` and the word count from the turn's
        ``context_info``), its prompt, cached and completion tokens, cost,
        seconds and the tools it ran;
      - the summary per model gives each probe's result by phase (early,
        each checkpoint, end), the share of turns that cut history, and
        prompt tokens and cost for the whole conversation and its last 20
        turns.

Dependencies:
    - tests.evaluation.common: percentiles

Usage:
    from tests.evaluation.long_conversation.scoring import TurnRecord, score_turn, summarize

    scored = score_turn(model="anthropic:claude-haiku-5-5", turn=turn, probe=spec.probes.get(turn.probe),
                        record=record)
    metrics = summarize([scored, ...])

Notes:
    - A turn the stack failed is scored as failed with its error; it is not
      left out of the counts.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from tests.evaluation.common import percentile
from tests.evaluation.long_conversation.script import Probe, Turn

LAST_TURNS = 20


@dataclass
class TurnRecord:
    response: str = ""
    tools: List[str] = field(default_factory=list)
    model_calls: Optional[int] = None
    cost_usd: Optional[float] = None
    input_tokens: Optional[int] = None
    cached_input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    seconds: float = 0.0
    history_dropped: Optional[int] = None  # messages the budget cut (None: the stack does not report it)
    system_messages_kept: Optional[int] = None
    context_tokens: Optional[int] = None
    history_rows: Optional[int] = None
    error: Optional[str] = None


@dataclass
class ScoredTurn:
    model: str
    number: int
    kind: str
    probe: Optional[str]
    phase: Optional[str]
    say: str
    passed: Optional[bool]  # None for a turn that is not a probe
    record: TurnRecord


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def probe_passes(probe: Probe, response: str) -> bool:
    if probe.expect_exact is not None:
        word = re.sub(r"[^\w-]", "", response.strip())
        return word.lower() == probe.expect_exact.lower()
    reply = _norm(response)
    return all(_norm(expected) in reply for expected in probe.expect_all)


def score_turn(*, model: str, turn: Turn, probe: Optional[Probe], record: TurnRecord) -> ScoredTurn:
    passed: Optional[bool] = None
    if probe is not None:
        passed = False if record.error else probe_passes(probe.at(turn.round), record.response)
    return ScoredTurn(model=model, number=turn.number, kind=turn.kind, probe=turn.probe, phase=turn.phase,
                      say=turn.say, passed=passed, record=record)


def _sum(values: Sequence[Optional[float]]) -> Optional[float]:
    present = [v for v in values if isinstance(v, (int, float))]
    return round(sum(present), 4) if present else None


def _mean(values: Sequence[Optional[float]]) -> Optional[float]:
    present = [v for v in values if isinstance(v, (int, float))]
    return round(sum(present) / len(present), 1) if present else None


def summarize(rows: Sequence[ScoredTurn]) -> Dict[str, Any]:
    by_model: Dict[str, Any] = {}
    for model in sorted({r.model for r in rows}):
        mine = sorted((r for r in rows if r.model == model), key=lambda r: r.number)
        probes: Dict[str, Dict[str, Optional[bool]]] = {}
        for r in mine:
            if r.probe:
                probes.setdefault(r.probe, {})[r.phase or "?"] = r.passed
        reported = [r for r in mine if r.record.history_dropped is not None]
        last = mine[-LAST_TURNS:]
        by_model[model] = {
            "turns": len(mine),
            "errors": sum(1 for r in mine if r.record.error),
            "probes": probes,
            "probe_pass_rate_after_early": _rate([r.passed for r in mine if r.probe and r.phase != "early"]),
            "turns_history_cut": (sum(1 for r in reported if r.record.history_dropped) if reported else None),
            "first_turn_history_cut": next((r.number for r in reported if r.record.history_dropped), None),
            "turns_without_system_message": (
                sum(1 for r in mine if r.record.system_messages_kept == 0)
                if any(r.record.system_messages_kept is not None for r in mine) else None),
            "cost_usd": _sum([r.record.cost_usd for r in mine]),
            "cost_usd_last_turns": _sum([r.record.cost_usd for r in last]),
            "prompt_tokens": _sum([r.record.input_tokens for r in mine]),
            "cached_prompt_tokens": _sum([r.record.cached_input_tokens for r in mine]),
            "prompt_tokens_per_turn_last": _mean([r.record.input_tokens for r in last]),
            "context_tokens_last": _mean([r.record.context_tokens for r in last]),
            "seconds_p50": percentile([r.record.seconds for r in mine], 50),
            "tools_on_probes": {f"{r.probe}@{r.phase}": r.record.tools for r in mine if r.probe and r.record.tools},
        }
    return {"by_model": by_model, "last_turns": LAST_TURNS}


def _rate(values: Sequence[Optional[bool]]) -> Optional[float]:
    scored = [v for v in values if v is not None]
    return round(sum(1 for v in scored if v) / len(scored), 3) if scored else None


def turn_dict(row: ScoredTurn) -> Dict[str, Any]:
    out = asdict(row)
    out["record"]["response"] = row.record.response[:600]
    return out


def parse_turn(data: Dict[str, Any], *, seconds: float) -> TurnRecord:
    """A ``TurnRecord`` from a finished ``agent_turn``'s data."""
    loop = data.get("result") if isinstance(data.get("result"), dict) else {}
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    info = data.get("context_info") if isinstance(data.get("context_info"), dict) else {}
    calls = loop.get("iterations_used")
    cost = data.get("cost_usd")

    def _int(value: Any) -> Optional[int]:
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    record = TurnRecord(
        response=str(data.get("final_response") or loop.get("final_response") or ""),
        tools=[str(row.get("tool_name")) for row in (loop.get("tool_summaries") or []) if isinstance(row, dict)],
        model_calls=_int(calls),
        cost_usd=float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
        input_tokens=_int(usage.get("prompt_tokens")),
        cached_input_tokens=_int(usage.get("cache_read_tokens")),
        output_tokens=_int(usage.get("completion_tokens")),
        seconds=round(seconds, 2),
        history_dropped=_int(info.get("token_budget_dropped")),
        system_messages_kept=_int(info.get("system_messages_kept")),
        context_tokens=_int(info.get("token_count")),
        history_rows=_int(info.get("conversation_history_retrieved")),
    )
    if data.get("stop_reason") == "error":
        record.error = f"stop_reason error: {record.response[:200]}"
    return record
