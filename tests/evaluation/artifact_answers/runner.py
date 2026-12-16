"""
Motet - Artifact answers evaluation runner

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-23

Description:
    Runs the scenarios of ``scenarios.yaml`` as real ``agent_turn``s on a
    running stack, for each model and repeat (a "cell"), and scores every
    turn (``scoring.py``). A cell is one fresh person: their earlier uploads
    (the suite's ``library``) go into a separate chat first, then each
    scenario runs in its own new chat, uploading what its turns attach. Every
    chat has long-term memory switched off, so no answer carries from one
    scenario to the next. The report gives pass rates by model and scenario
    kind, whether each wrong answer was a retrieval failure (the planted
    passage never reached the model) or a model failure, citation of the
    fact's page, cost, latency, and the file tokens spent on turns that
    needed no file.

    Live model calls spend money, so the runner refuses to make them unless
    ``MOTET_ARTIFACT_EVAL_LIVE=1``; otherwise it prints the plan and an
    estimate. Derivation (PDF OCR) runs once per file and is cached under
    ``results/derived/``.

Dependencies:
    - tests.evaluation.artifact_answers.world: the in-stack operations
    - tests.evaluation.artifact_answers.scenarios / scoring / corpus
    - tests.evaluation.common: report identity, files, tables

Usage:
    # the plan and an estimate (no stack, no model calls)
    python -m tests.evaluation.artifact_answers.runner --dry-run

    # live, inside the dev stack's API container, from this checkout
    docker exec -e MOTET_ARTIFACT_EVAL_LIVE=1 -e PYTHONPATH=/app motet_dev-motet-api-1 \\
        python -m tests.evaluation.artifact_answers.runner --models anthropic:claude-sonnet-5-5 --repeats 1

Notes:
    - A fact counts as shown inline when its file is attached and its
      derived text fits ``INLINE_CHARS`` (the turn's per-document budget at
      its default), or the fact sits in the outline's opening
      (``OPENING_CHARS``) of a longer file.
    - The turns run on the stack's workers, so the code under test is the
      code the workers run, not this checkout's.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from tests.evaluation.artifact_answers.corpus import Corpus
from tests.evaluation.artifact_answers.scenarios import Scenario, Suite, library_files, load_suite, validate
from tests.evaluation.artifact_answers.scoring import (
    ScoredTurn, case_rows, score_turn, summarize, turn_dict,
)
from tests.evaluation.common import markdown_table, run_identity, write_report

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
LIVE_FLAG = "MOTET_ARTIFACT_EVAL_LIVE"
DEFAULT_MODELS = ("anthropic:claude-sonnet-5-5", "anthropic:claude-haiku-5-5", "openai:gpt-4o-mini")
# The attachment budget per document (16,000 tokens at 4 characters a token) and a long file's outline opening.
INLINE_CHARS = 64_000
OPENING_CHARS = 4_000
# Estimate inputs: an attached file's text is inlined up to 16,000 tokens and a search adds a few thousand;
# the rest is the system prompt, tools and history.
EST_BASE_PROMPT_TOKENS = 6000
EST_ATTACHMENT_TOKENS = 16000
EST_COMPLETION_TOKENS = 300
EST_CALLS_PER_TURN = (1, 3)


def _parse_models(values: Sequence[str]) -> List[Tuple[str, str]]:
    out = []
    for value in values:
        provider, _, model = value.partition(":")
        if not model:
            raise SystemExit(f"--models takes provider:model, got {value!r}")
        out.append((provider, model))
    return out


def _price(provider: str, model: str) -> Optional[Tuple[float, float]]:
    try:
        from motet.core.models.registry import get_model_spec
    except Exception:  # noqa: BLE001 - the estimate is advisory
        return None
    spec = get_model_spec(provider, model)
    pricing = getattr(spec, "pricing", None)
    if pricing is None or pricing.input_per_1k is None:
        return None
    return float(pricing.input_per_1k), float(pricing.output_per_1k or 0)


def estimate(scenarios: Sequence[Scenario], models: Sequence[Tuple[str, str]], repeats: int) -> Dict[str, Any]:
    """Turns and cost bounds per model for the plan."""
    turns = sum(len(s.turns) for s in scenarios)
    attach_turns = sum(1 for s in scenarios for t in s.turns if t.attach)
    rows = {}
    for provider, model in models:
        price = _price(provider, model)
        if price is None:
            rows[f"{provider}:{model}"] = None
            continue
        prompt = turns * EST_BASE_PROMPT_TOKENS + attach_turns * EST_ATTACHMENT_TOKENS
        low = EST_CALLS_PER_TURN[0] * (prompt / 1000 * price[0] + turns * EST_COMPLETION_TOKENS / 1000 * price[1])
        high = EST_CALLS_PER_TURN[1] * (prompt / 1000 * price[0] + turns * EST_COMPLETION_TOKENS / 1000 * price[1])
        rows[f"{provider}:{model}"] = (round(low * repeats, 2), round(high * repeats, 2))
    return {"turns_per_cell": turns, "cells": len(models) * repeats, "cost_usd": rows}


def run_cell(world: Any, suite: Suite, scenarios: Sequence[Scenario], derived: Dict[str, str],
             provider: str, model: str, repeat: int, run_tag: str,
             inline_facts: Set[str]) -> Tuple[List[ScoredTurn], List[Dict[str, Any]]]:
    """One person, the library uploaded first, then every scenario in its own chat."""
    corpus: Corpus = suite.corpus
    person = f"aeval-{run_tag}-{model.replace('.', '-')}-{repeat}"
    library_chat = f"aeval-{run_tag}-{repeat}-{uuid.uuid4().hex[:6]}-library"
    world.forget_chat(person, library_chat)
    uploads: List[Dict[str, Any]] = []
    for name in library_files(suite.library, corpus):
        upload = world.upload(person, library_chat, corpus.file(name), derived[name])
        uploads.append({"chat": "library", **upload.__dict__})
    rows: List[ScoredTurn] = []
    label = f"{provider}:{model}"
    for scenario in scenarios:
        chat = f"aeval-{run_tag}-{repeat}-{uuid.uuid4().hex[:6]}-{scenario.id}"
        world.forget_chat(person, chat)
        files_so_far: List[str] = []
        for index, turn in enumerate(scenario.turns):
            attached = []
            for name in turn.attach:
                upload = world.upload(person, chat, corpus.file(name), derived[name])
                uploads.append({"chat": scenario.id, **upload.__dict__})
                attached.append(upload)
                files_so_far.append(name)
            record = world.turn(person, chat, turn.say, attached, provider, model, files_so_far)
            fact = corpus.fact(turn.expect.fact) if turn.expect and turn.expect.fact else None
            scored = score_turn(scenario=scenario.id, kind=scenario.kind, model=label, repeat=repeat, index=index,
                                say=turn.say, expect=turn.expect, files_needed=turn.files_needed, fact=fact,
                                record=record, inline_facts=inline_facts)
            rows.append(scored)
            verdict = {True: "pass", False: "FAIL", None: "-"}[scored.answered]
            print(f"  {label} #{repeat} {scenario.id}[{index}]: {verdict} {record.seconds:.1f}s "
                  f"tools={record.tools} "
                  f"{'; '.join(scored.problems)[:160]}", flush=True)
    return rows, uploads


def _inline_facts(corpus: Corpus, derived: Dict[str, str]) -> Set[str]:
    """The facts an attachment of their file shows the model: a file within the budget, or the outline's opening."""
    shown: Set[str] = set()
    for fact in corpus.facts:
        raw = derived.get(fact.filename, "")
        position = " ".join(raw.split()).find(" ".join(fact.text.split())[:48])
        if position >= 0 and (len(raw) <= INLINE_CHARS or position < OPENING_CHARS):
            shown.add(fact.id)
    return shown


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Artifact answers evaluation (real agent turns)")
    parser.add_argument("--models", nargs="+", default=list(DEFAULT_MODELS), help="provider:model ...")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--scenario", action="append", help="Run only this scenario id (repeatable)")
    parser.add_argument("--tenant", default="acme")
    parser.add_argument("--project", default="default")
    parser.add_argument("--ocr-provider", default=None)
    parser.add_argument("--ocr-model", default=None)
    parser.add_argument("--keep", action="store_true", help="Leave the uploads in place (they expire in two days)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args(argv)

    suite = load_suite()
    problems = validate(suite)
    if problems:
        print("scenarios.yaml does not match the corpus:\n  " + "\n  ".join(problems))
        return 2
    scenarios = [s for s in suite.scenarios if not args.scenario or s.id in args.scenario]
    models = _parse_models(args.models)
    est = estimate(scenarios, models, args.repeats)
    print(markdown_table(["scenario", "kind", "turns", "attaches"],
                         [[s.id, s.kind, len(s.turns), ", ".join(n for t in s.turns for n in t.attach) or "-"]
                          for s in scenarios]))
    print(f"\ncells (model x repeat): {est['cells']}; turns per cell: {est['turns_per_cell']}")
    for name, bounds in est["cost_usd"].items():
        print(f"  {name}: " + (f"${bounds[0]}-${bounds[1]} estimated" if bounds else "no price in the registry"))
    if args.dry_run or os.environ.get(LIVE_FLAG) != "1":
        if not args.dry_run:
            print(f"\nNo model calls made: set {LIVE_FLAG}=1 to run these turns (they spend money).")
        return 0

    from tests.evaluation.artifact_answers.world import World

    world = World(tenant_id=args.tenant, project_id=args.project, cache_dir=RESULTS / "derived")
    needed = sorted(set(library_files(suite.library, suite.corpus))
                    | {n for s in scenarios for t in s.turns for n in t.attach})
    derived: Dict[str, str] = {}
    derive_seconds: Dict[str, float] = {}
    for name in needed:
        t0 = time.perf_counter()
        derived[name] = world.derive_once(suite.corpus.file(name), ocr_provider=args.ocr_provider,
                                          ocr_model=args.ocr_model)
        derive_seconds[name] = round(time.perf_counter() - t0, 1)
        print(f"derived {name}: {len(derived[name])} chars in {derive_seconds[name]}s", flush=True)
    inline_facts = _inline_facts(suite.corpus, derived)
    run_tag = uuid.uuid4().hex[:6]
    rows: List[ScoredTurn] = []
    uploads: List[Dict[str, Any]] = []
    try:
        for provider, model in models:
            for repeat in range(1, args.repeats + 1):
                print(f"cell {provider}:{model} #{repeat}", flush=True)
                cell_rows, cell_uploads = run_cell(world, suite, scenarios, derived, provider, model, repeat,
                                                   run_tag, inline_facts)
                rows += cell_rows
                uploads += cell_uploads
    finally:
        if not args.keep:
            print(f"cleanup: {world.cleanup()} artifacts deleted")

    metrics = summarize(rows)
    report = {**run_identity(), "tenant": args.tenant, "project": args.project,
              "run_tag": run_tag, "models": [f"{p}:{m}" for p, m in models], "repeats": args.repeats,
              "metrics": metrics, "cases": case_rows(rows), "turns": [turn_dict(r) for r in rows],
              "uploads": uploads, "derived": {n: {"chars": len(t), "seconds": derive_seconds[n],
                                                   "derivation_error": world.derivation_errors.get(n)}
                                               for n, t in derived.items()}}
    path = args.report or RESULTS / "latest.json"
    write_report(path, report)
    print()
    print(markdown_table(
        ["model", "answered", "cites page", "cites source", "retrieval fails", "model fails", "errors", "cost $", "p50 s",
         "file tool calls", "noise turns w/ file context"],
        [[m, v["answered"], v["cites_page"], v["cites_source"], v["failures"]["retrieval"], v["failures"]["model"],
          v["failures"]["error"], v["cost_usd"], v["seconds_p50"], v["file_tool_calls"],
          v["noise_turns_with_file_context"]] for m, v in metrics["by_model"].items()]))
    kinds = sorted({k for v in metrics["by_model"].values() for k in v["by_kind"]})
    print()
    print(markdown_table(["kind", *metrics["by_model"].keys()],
                         [[k, *[(v["by_kind"].get(k) or {}).get("answered") for v in metrics["by_model"].values()]]
                          for k in kinds]))
    for name, error in world.derivation_errors.items():
        print(f"\nderivation failed for {name} (text layer used): {error}")
    index_failures = [u for u in uploads if u.get("index_error")]
    if index_failures:
        print(f"\n{len(index_failures)} uploads failed to index, e.g. {index_failures[0]['filename']}: "
              f"{index_failures[0]['index_error']}")
    print(f"\nreport: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
