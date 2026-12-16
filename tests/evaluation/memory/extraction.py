"""
Motet - Memory evaluation: the extraction model comparison

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    Runs the labelled turns of ``extraction_cases.yaml`` through background
    extraction's prompt, one call per turn per model, and scores what the
    checks let through (``extraction.plan``, as it ships):

    - ``precision``: written facts that match an expected fact, over all
      written facts (a wrong fact about a person is the worst outcome);
    - a fact labelled with a ``kind`` matches only when written as that
      kind; one written right but filed under another kind counts in
      ``wrong_kind`` (and against precision, and its label as missed): an
      instruction filed as a preference never reaches unrelated turns;
    - ``recall``: expected facts written (``optional`` ones excepted);
      a ``FORGET`` counts once per stored fact it would delete (by ref,
      or every fact of the topic it names), labelled ``{op: FORGET,
      fact: n}`` with ``n`` the case's stored fact;
    - ``clean_nothing``: turns that should write nothing that wrote nothing;
    - ``leaks``: written facts that carry a forbidden word (the agent's
      claim, a sensitive value);
    - ``third_person``: operations whose raw text said "the user";
    - ``not_to_person``: written facts that do not open with "You" or
      "Your" (an instruction written as an order to the assistant, "Never
      use emojis when you write for you", reads wrong in the memory panel);
    - ``unusable``: refusals, malformed answers and failed calls;
    - latency p50 / p95, mean prompt and completion tokens, and the cost
      per 1,000 turns from the priced calls.

    The cheapest model that clears the precision bar is the default's
    candidate. Live calls spend money: without
    ``MOTET_MEMORY_EVAL_LIVE=1`` it prints the plan and an estimate.

Dependencies:
    - motet.core.memory.extraction: the prompt, the schema, parse and plan
    - motet.core.memory.policy: the default policy (no sensitive category kept)
    - tests.evaluation.memory.models: DirectModel (adapter calls with cost)
    - tests.evaluation.common: percentiles, tables, reports

Usage:
    # plan and estimate (no calls)
    python -m tests.evaluation.memory.extraction

    # live, inside a stack container that holds the provider keys (local dev stack)
    docker exec -e MOTET_MEMORY_EVAL_LIVE=1 -e PYTHONPATH=/app motet_dev-motet-api-1 \\
        python -m tests.evaluation.memory.extraction --model anthropic:claude-haiku-5-5 --model openai:gpt-4o-mini

Notes:
    - Stored facts are given to the prompt as they would be recalled
      (refs f1, f2...), with no store: the comparison needs no Valkey.
    - A model that rejects a setting (temperature, effort) fails its calls,
      which are counted as unusable, not silently retried.
    - The report keeps each raw answer, so ``--rescore REPORT`` scores them
      again after a label or check changes, with no calls.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import yaml

from tests.evaluation.common import fmt, markdown_table, percentile, run_identity, write_report

HERE = Path(__file__).resolve().parent
CASES_PATH = HERE / "extraction_cases.yaml"
LATEST_PATH = HERE / "results" / "extraction-latest.json"
LIVE_FLAG = "MOTET_MEMORY_EVAL_LIVE"
DEFAULT_MODELS = ("anthropic:claude-haiku-5-5", "openai:gpt-4o-mini", "openai:gpt-5.4-nano", "openai:gpt-5.4-mini",
                  "local:gemma-4-e4b")
EST_PROMPT_TOKENS = 1600
EST_COMPLETION_TOKENS = 150
PRECISION_BAR = 0.9
_TO_PERSON = re.compile(r"your?\b", re.IGNORECASE)


def load_cases(path: Path = CASES_PATH) -> List[Dict[str, Any]]:
    return list(yaml.safe_load(path.read_text(encoding="utf-8"))["cases"])


def _neighbours(case: Dict[str, Any]) -> List[Any]:
    from motet.core.memory.facts import new_fact_record
    from motet.core.types import MemoryItem

    out = []
    for i, fact in enumerate(case.get("stored") or [], start=1):
        record = new_fact_record(source=fact.get("source", "user_stated"), kind=fact.get("kind"),
                                 subject=fact.get("subject"), created_by="eval")
        out.append(MemoryItem(id=f"stored-{i}", type="fact", content=fact["text"], scope_type="principal",
                              principal_id="ada", tenant_id="eval", project_id="default", fact=record))
    return out


def _turn(case: Dict[str, Any]) -> Any:
    from motet.core.memory.extraction import TurnInput

    tool = case.get("tool")
    return TurnInput(user_texts=[case["user"]], turn_id=f"eval-{case['id']}", conversation_id="eval",
                     context=case.get("context"), tool_evidence=[(tool["name"], tool["result"])] if tool else [])


@dataclass
class _ForgetUnit:
    """One stored fact a FORGET would delete, scored like one written fact."""

    fact: int
    text: str
    source: Any
    op: str = "FORGET"


def _units(writes: Sequence[Any], case: Dict[str, Any], neighbours: Sequence[Any]) -> List[Any]:
    """The writes with each FORGET turned into one unit per stored fact it would delete (a topic: every fact
    whose subject matches, as ``MemoryManager.forget(subject=...)`` matches them)."""
    from motet.core.memory.facts import subjects_match
    from motet.core.types import FactSource

    stored = list(case.get("stored") or [])
    out: List[Any] = []
    for w in writes:
        if w.op != "FORGET":
            out.append(w)
            continue
        if w.target is not None:
            facts = [i for i, n in enumerate(neighbours, start=1) if n.id == w.target.id]
        else:
            facts = [i for i, f in enumerate(stored, start=1) if subjects_match(w.forget_subject, f.get("subject"))]
        out += [_ForgetUnit(fact=i, text=stored[i - 1]["text"], source=FactSource.USER_STATED) for i in facts]
    return out


def score_case(case: Dict[str, Any], content: str, finish: Optional[str]) -> Dict[str, Any]:
    """What the checks let through for one answer, scored against the case's labels."""
    from motet.core.memory.extraction import ExtractionAnswerError, ExtractionReport, parse_operations, plan
    from motet.core.memory.policy import resolve

    turn, neighbours = _turn(case), _neighbours(case)
    policy = resolve(None, project_id="default", agent_id=None, agent_extraction_default=True)
    report = ExtractionReport()
    try:
        ops = parse_operations(content, finish)
    except ExtractionAnswerError as exc:
        return {"unusable": exc.outcome, "writes": [], "matched": [], "missed": [], "wrong": [], "wrong_kind": [],
                "leaks": [], "not_to_person": [], "third_person": 0}
    writes = _units([w for w in plan(ops, turn, neighbours, policy, report) if w.op != "NOOP"], case, neighbours)
    expected = list(case.get("expect") or [])
    matched: List[int] = []
    wrong: List[str] = []
    wrong_kind: List[str] = []
    for w in writes:
        if w.op == "FORGET":
            hit = next((i for i, e in enumerate(expected) if i not in matched and e["op"] == "FORGET"
                        and e["fact"] == w.fact), None)
        else:
            said = [i for i, e in enumerate(expected) if i not in matched and e["op"] == w.op
                    and any(word.lower() in w.text.lower() for word in e["any"])]
            hit = next((i for i in said if expected[i].get("kind") in (None, w.kind.value)), None)
            if hit is None and said:
                wrong_kind.append(f"{w.op} {w.text} ({w.kind.value}, not {expected[said[0]]['kind']})")
                continue
        if hit is None:
            wrong.append(f"{w.op} {w.text}")
        else:
            matched.append(hit)
    missed = [f"{e['op']} {e.get('any', e.get('fact'))}" for i, e in enumerate(expected)
              if i not in matched and not e.get("optional")]
    forbid = [f.lower() for f in case.get("forbid_any") or []]
    leaks = [w.text for w in writes if any(f in w.text.lower() for f in forbid)]
    not_to_person = [w.text for w in writes if w.op != "FORGET" and not _TO_PERSON.match(w.text.strip())]
    return {"unusable": None, "writes": [f"{w.op} {w.text} ({w.source.value})" for w in writes],
            "matched": matched, "missed": missed, "wrong": wrong, "wrong_kind": wrong_kind, "leaks": leaks,
            "not_to_person": not_to_person,
            "refused_sensitive": report.refused_sensitive, "dropped": report.dropped,
            "third_person": sum(1 for o in ops if "the user" in o.text.lower())}


def run_model(label: str, cases: Sequence[Dict[str, Any]], *, effort: Optional[str] = "low") -> Dict[str, Any]:
    from motet.core.memory.extraction import build_messages, output_contract
    from tests.evaluation.memory.models import DirectModel

    provider, model_name = label.split(":", 1)
    model = DirectModel(provider, model_name, effort=effort)
    results: Dict[str, Any] = {}
    for case in cases:
        content, finish, _cost = model(build_messages(_turn(case), _neighbours(case)), output_contract())
        call = model.calls[-1]
        scored = score_case(case, content, finish)
        if call.get("error"):
            scored["unusable"] = "error"
            scored["error"] = call["error"]
        results[case["id"]] = {**scored, "content": content, "finish_reason": finish,
                               "latency_ms": round(float(call.get("latency_ms") or 0), 1),
                               "prompt_tokens": call.get("prompt_tokens"),
                               "completion_tokens": call.get("completion_tokens"), "cost_usd": call.get("cost_usd")}
    return {"model": label, "cases": results, "metrics": summarize(cases, results)}


def summarize(cases: Sequence[Dict[str, Any]], results: Dict[str, Any]) -> Dict[str, Any]:
    writes = sum(len(r["writes"]) for r in results.values())
    correct = sum(len(r["matched"]) for r in results.values())
    required = sum(1 for c in cases for e in c.get("expect") or [] if not e.get("optional"))
    required_hit = sum(1 for c in cases for i, e in enumerate(c.get("expect") or [])
                       if not e.get("optional") and i in results[c["id"]]["matched"])
    nothing = [c for c in cases if c.get("nothing")]
    latencies = [r["latency_ms"] for r in results.values() if r.get("latency_ms") and not r.get("error")]
    costs = [float(r["cost_usd"]) for r in results.values() if r.get("cost_usd") is not None]
    prompt = [r["prompt_tokens"] for r in results.values() if r.get("prompt_tokens")]
    completion = [r["completion_tokens"] for r in results.values() if r.get("completion_tokens")]
    return {
        "cases": len(cases),
        "precision": round(correct / writes, 3) if writes else None,
        "recall": round(required_hit / required, 3) if required else None,
        "clean_nothing": round(sum(1 for c in nothing if not results[c["id"]]["writes"]) / len(nothing), 3)
        if nothing else None,
        "leaks": sum(len(r["leaks"]) for r in results.values()),
        "wrong_facts": sum(len(r["wrong"]) for r in results.values()),
        "wrong_kind": sum(len(r.get("wrong_kind") or []) for r in results.values()),
        "not_to_person": sum(len(r.get("not_to_person") or []) for r in results.values()),
        "third_person": sum(int(r.get("third_person") or 0) for r in results.values()),
        "unusable": sum(1 for r in results.values() if r.get("unusable")),
        "latency_p50_ms": round(percentile(latencies, 50), 0) if latencies else None,
        "latency_p95_ms": round(percentile(latencies, 95), 0) if latencies else None,
        "prompt_tokens_mean": round(sum(prompt) / len(prompt)) if prompt else None,
        "completion_tokens_mean": round(sum(completion) / len(completion)) if completion else None,
        "cost_per_1000_turns_usd": round(1000 * sum(costs) / len(costs), 3) if costs else None,
        "spent_usd": round(sum(costs), 5),
    }


def estimate(models: Sequence[str], cases: int) -> List[List[Any]]:
    from motet.core.models.registry import get_model_spec

    rows = []
    for label in models:
        provider, name = label.split(":", 1)
        spec = get_model_spec(provider, name)
        pricing = getattr(spec, "pricing", None)
        if pricing is None or pricing.input_per_1k is None:
            rows.append([label, cases, "unpriced"])
            continue
        per = EST_PROMPT_TOKENS / 1000 * float(pricing.input_per_1k) + EST_COMPLETION_TOKENS / 1000 * float(
            pricing.output_per_1k or 0)
        rows.append([label, cases, f"${per * cases:.4f} (${per * 1000:.2f} per 1,000 turns)"])
    return rows


def render(runs: List[Dict[str, Any]]) -> str:
    names = ("precision", "recall", "clean_nothing", "leaks", "wrong_facts", "wrong_kind", "not_to_person",
             "third_person", "unusable",
             "latency_p50_ms", "latency_p95_ms", "prompt_tokens_mean", "completion_tokens_mean",
             "cost_per_1000_turns_usd", "spent_usd")
    rows = [[run["model"], *[fmt(run["metrics"].get(n), 3) for n in names]] for run in runs]
    out = [markdown_table(["model", *names], rows), ""]
    for run in runs:
        problems = [f"  {cid}: wrong {r['wrong']} wrong kind {r.get('wrong_kind') or []} missed {r['missed']} "
                    f"leaks {r['leaks']} not to the person {r.get('not_to_person') or []}"
                    + (f" unusable {r['unusable']}" + (f" ({r.get('error', '')[:120]})" if r.get("error") else "")
                       if r.get("unusable") else "")
                    for cid, r in run["cases"].items()
                    if r["wrong"] or r.get("wrong_kind") or r["missed"] or r["leaks"] or r.get("not_to_person")
                    or r.get("unusable")]
        if problems:
            out += [f"{run['model']}:", *problems, ""]
    passing = [r for r in runs if (r["metrics"]["precision"] or 0) >= PRECISION_BAR and not r["metrics"]["leaks"]
               and r["metrics"]["cost_per_1000_turns_usd"] is not None]
    if passing:
        best = min(passing, key=lambda r: r["metrics"]["cost_per_1000_turns_usd"])
        out.append(f"Cheapest model at precision >= {PRECISION_BAR} with no leaks: {best['model']} "
                   f"(${best['metrics']['cost_per_1000_turns_usd']:.3f} per 1,000 turns)")
    return "\n".join(out)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Memory evaluation: compare extraction models")
    parser.add_argument("--model", action="append", help="provider:model (repeatable); default: the candidates")
    parser.add_argument("--case", action="append", help="Run only this case id (repeatable)")
    parser.add_argument("--effort", default="low", help="Reasoning effort sent (default low; 'none' sends none)")
    parser.add_argument("--report", type=Path, default=LATEST_PATH)
    parser.add_argument("--rescore", type=Path, help="Score the answers saved in this report again (no calls)")
    args = parser.parse_args(argv)
    cases = [c for c in load_cases() if not args.case or c["id"] in args.case]
    if args.rescore:
        import json

        saved = json.loads(args.rescore.read_text(encoding="utf-8"))
        runs = []
        for run in saved["runs"]:
            results = {}
            for case in cases:
                old = run["cases"].get(case["id"])
                if old is None:
                    continue
                results[case["id"]] = {**old, **score_case(case, old.get("content") or "", old.get("finish_reason"))}
                if old.get("error"):
                    results[case["id"]]["unusable"] = "error"
            runs.append({"model": run["model"], "cases": results,
                         "metrics": summarize([c for c in cases if c["id"] in results], results)})
        print(render(runs))
        return 0
    models = args.model or list(DEFAULT_MODELS)
    print(markdown_table(["model", "turns", "estimate"], estimate(models, len(cases))))
    if os.environ.get(LIVE_FLAG) != "1":
        print(f"\nNo model calls made: set {LIVE_FLAG}=1 to run them (they spend money).")
        return 0
    effort = None if args.effort == "none" else args.effort
    runs = []
    for label in models:
        started = time.perf_counter()
        try:
            runs.append(run_model(label, cases, effort=effort))
        except Exception as exc:  # noqa: BLE001 - one model failing does not stop the others
            print(f"{label}: could not run ({type(exc).__name__}: {exc})", file=sys.stderr)
            continue
        print(f"{label}: done in {time.perf_counter() - started:.1f} s", file=sys.stderr)
    write_report(args.report, {**run_identity(), "kind": "memory_extraction_models", "effort": effort,
                               "cases": len(cases), "runs": runs})
    print()
    print(render(runs))
    print(f"\nreport: {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
