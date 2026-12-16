"""
Motet - Memory evaluation at scale: the turn's facts block at several sizes

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    Measures what the turn's facts block would hold for one person with
    200 facts (``scale.profile``) under several selection settings, without
    changing the runtime's (``--size`` for another count): the questions of the ``scale_*`` scenarios in
    ``scenarios.yaml`` are asked of ``MemoryManager.recall_for_turn`` at a
    limit of 8 (today's ``FACTS_PER_TURN``), 12 and 16, and of adaptive rules
    applied here to a wider recall (``ADAPTIVE``). Per question and setting
    it reports the needed facts injected (recall), the injected facts that
    were neither needed nor marked relevant (precision), and the block's
    tokens; per needed fact that was missed, whether recall found it at all
    (its rank in a 50-fact recall), so a miss is told apart as ranking or
    retrieval.

    It also times the turn's memory stage (``MemoryRecallProvider``, what
    ``core.prepare_context`` runs) at 200, 500 and 1,000 facts, and
    ``recall_for_turn`` at the wider limits.

    ``--replay PROVIDER:MODEL`` sends each setting's block with the
    question to that model (one call per question and setting; spends
    money) and checks the reply against the scenario's ``answer``: whether
    a bigger block changes the answer, without a full agent turn. A full
    turn's pass rate and tool calls come from layer 2.

Dependencies:
    - tests.evaluation.memory.layer1: World (the test stack's Valkey and embedding server), Surfaces
    - tests.evaluation.memory.scale: the generated person and store_generated
    - tests.evaluation.memory.layer2: answer_problems (the reply checks)
    - tests.evaluation.memory.models: DirectModel (--replay)
    - motet.core.memory.facts: select_turn_facts, render_fact_block, estimate_tokens

Usage:
    # Docker test stack, embedding server up (as layer 1)
    docker-compose -f tests/docker-compose.test.yml run --rm --no-deps -e MOTET_VAULT_DATABASE_URL= \\
        -e MOTET_EVAL_COMMIT=$(git rev-parse --short HEAD) test-runner \\
        python -m tests.evaluation.memory.scale_eval

    # with the answer replay on the stack's default model (about 90 calls, a few cents)
    ... -e MOTET_OPENAI_API_KEY test-runner python -m tests.evaluation.memory.scale_eval --replay openai:gpt-4o-mini

Notes:
    - The report (``results/scale-latest.json``) names facts by key, never
      by text; replies of ``--replay`` are kept in it for reading and never
      committed (``results/`` is ignored).
    - Timing runs in the Docker runner, not on a seat: compare sizes with
      each other, not with the seat budget. The vector store's in-process
      embedding cache is cleared before each timed call, so each call
      embeds its question, as a turn with a new question does.
    - Adaptive rules are measured here only; the runtime's selection is
      ``recall_for_turn`` as shipped.
"""

from __future__ import annotations

import argparse
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tests.evaluation.common import fmt, markdown_table, percentile, run_identity, write_report
from tests.evaluation.memory.scenarios import ANY_FACT, AskExpect, Step, load_scenarios

HERE = Path(__file__).resolve().parent
LATEST_PATH = HERE / "results" / "scale-latest.json"
SCALE_SCENARIOS = ("scale_direct", "scale_broad", "scale_combined", "scale_indirect")
FIXED_LIMITS = (8, 12, 16)
SIZES = (200, 500, 1000)
POOL_LIMIT = 50
REPLAY_SYSTEM = ("You are a helpful personal assistant. Use what you know about the user when it helps, "
                 "and answer in a few sentences.")


@dataclass(frozen=True)
class Adaptive:
    """A selection rule measured here: recall wide, keep facts near the best, more for a broad question.

    Recall with ``hybrid_retrieve(limit=pool)``; keep the first ``floor``
    recalled facts and every other one whose fused score is at least
    ``best - margin``, at most ``cap`` within ``tokens`` (pinned facts keep
    their own budget). A question whose best fused score is below
    ``broad_below`` is broad: recall admits facts down to cosine
    ``broad_min_similarity``, the person's current trusted facts of
    ``broad_fill_kinds`` (newest first) follow the recalled ones, and up to
    ``broad_cap`` facts are kept within ``broad_tokens``.
    """

    name: str
    pool: int = 24
    margin: float = 0.15
    floor: int = 8
    cap: int = 16
    tokens: int = 600
    broad_below: float = 0.0
    broad_cap: int = 16
    broad_tokens: int = 600
    broad_min_similarity: Optional[float] = None
    broad_fill_kinds: Tuple[str, ...] = ()


STANDING_KINDS = ("profile", "preference", "instruction", "plan")
ADAPTIVE = (
    Adaptive("margin"),
    Adaptive("margin_relaxed_floor", broad_below=0.35, broad_min_similarity=0.20, broad_cap=12),
    Adaptive("margin_standing_fill", broad_below=0.35, broad_fill_kinds=STANDING_KINDS, broad_cap=16),
    Adaptive("margin_standing_fill_24", broad_below=0.35, broad_fill_kinds=STANDING_KINDS, broad_cap=24,
             broad_tokens=900),
)


def questions() -> List[Tuple[str, int, Step]]:
    """(scenario id, step index, step) for every ask of the scale scenarios."""
    suite = load_scenarios()
    out = []
    for scenario in suite.scenarios:
        if scenario.id in SCALE_SCENARIOS:
            out += [(scenario.id, i, step) for i, step in enumerate(scenario.steps, start=1) if step.kind == "ask"]
    return out


def _score(step: Step, recalled_keys: Sequence[str], pinned_keys: Sequence[str]) -> Dict[str, Any]:
    """Needed facts injected, and precision over the whole block and over the recalled facts (pinned left out)."""
    expect = step.expect if isinstance(step.expect, AskExpect) else AskExpect()
    injected_keys = [*recalled_keys, *pinned_keys]
    needed = list(expect.recall)
    allowed = set(needed) | set(expect.relevant)

    def on_topic(keys: Sequence[str]) -> List[str]:
        return [k for k in keys if ANY_FACT in allowed or k in allowed]

    hits = [k for k in needed if k in injected_keys]
    return {
        "needed": len(needed), "needed_injected": len(hits), "missed": [k for k in needed if k not in hits],
        "all_needed": len(hits) == len(needed), "injected": len(injected_keys),
        "irrelevant": len(injected_keys) - len(on_topic(injected_keys)),
        "precision": round(len(on_topic(injected_keys)) / len(injected_keys), 3) if injected_keys else None,
        "recalled": len(recalled_keys),
        "recalled_irrelevant": len(recalled_keys) - len(on_topic(recalled_keys)),
        "recalled_precision": (round(len(on_topic(recalled_keys)) / len(recalled_keys), 3)
                               if recalled_keys else None),
    }


class ScaleRun:
    """One person's 200 facts on the test stack, asked every scale question under every setting."""

    def __init__(self, world: Any, run_tag: str) -> None:
        self.world = world
        self.run_tag = run_tag
        self.people = 0

    def person(self, size: int) -> Tuple[Any, Dict[str, str], float]:
        """A fresh tenant with one person holding ``size`` facts: (context, key -> id, seconds to seed)."""
        from tests.evaluation.memory.scale import profile, store_generated

        self.people += 1
        tenant = f"memeval-{self.run_tag}-scale{size}-{self.people}"
        self.world.add_tenant(tenant)
        self.cold()
        ctx = self.world.context(tenant_id=tenant, project_id="default", principal_id="ada",
                                 conversation_id=f"memeval-{self.run_tag}-seed")
        t0 = time.perf_counter()
        ids = store_generated(self.world.manager, ctx, profile(size))
        return ctx, ids, time.perf_counter() - t0

    def cold(self) -> None:
        """Forget the vector store's in-process embeddings, so a timed call embeds its question as a turn does."""
        cache = getattr(self.world.vector, "_embed_cache", None)
        if cache is not None:
            cache.clear()

    def ask_ctx(self, ctx: Any, conv: str) -> Any:
        return self.world.context(tenant_id=ctx.tenant_id, project_id=ctx.project_id, principal_id=ctx.principal_id,
                                  conversation_id=f"memeval-{self.run_tag}-{conv}")

    def fixed(self, ctx: Any, question: str, limit: int) -> Dict[str, Any]:
        out = self.world.manager.recall_for_turn(question, motet_context=ctx, limit=limit)
        return {"recalled": out["recalled"], "pinned": out["pinned"], "block": out["block"], "tokens": out["tokens"]}

    def adaptive(self, ctx: Any, question: str, rule: Adaptive) -> Dict[str, Any]:
        from motet.core.memory.facts import TRUSTED_FACT_SOURCES, estimate_tokens, render_fact_block, select_turn_facts

        manager = self.world.manager
        recalled = manager.hybrid_retrieve(question, limit=rule.pool, motet_context=ctx)
        best = max((float(i.metadata.get("hybrid_score") or 0.0) for i in recalled), default=0.0)
        broad = best < rule.broad_below
        cap, tokens = (rule.broad_cap, rule.broad_tokens) if broad else (rule.cap, rule.tokens)
        if broad and rule.broad_min_similarity is not None:
            recalled = manager.hybrid_retrieve(question, limit=rule.pool, motet_context=ctx,
                                               min_similarity=rule.broad_min_similarity)
        kept = [i for n, i in enumerate(recalled)
                if n < rule.floor or float(i.metadata.get("hybrid_score") or 0.0) >= best - rule.margin]
        kv = manager._scoped_kv_store(ctx)
        if broad and rule.broad_fill_kinds:
            have = {i.id for i in kept}
            kept += [r for r in kv.principal_facts(ctx.principal_id, limit=POOL_LIMIT * 20)
                     if r.id not in have and r.scope_type == "principal" and r.fact and r.fact.current
                     and r.fact.source in TRUSTED_FACT_SOURCES and r.fact.kind.value in rule.broad_fill_kinds]
        pinned = [r for r in kv.pinned_facts(ctx.principal_id) if r.fact and r.fact.current and r.fact.pinned
                  and r.fact.source in TRUSTED_FACT_SOURCES]
        chosen, pinned_chosen = select_turn_facts(kept[:cap], pinned, limit=cap, token_budget=tokens)
        block = render_fact_block(chosen, pinned_chosen)
        return {"recalled": chosen, "pinned": pinned_chosen, "block": block, "tokens": estimate_tokens(block),
                "broad": broad, "best_score": round(best, 3)}

    def pool_ranks(self, ctx: Any, question: str) -> Dict[str, Any]:
        """Each fact's rank and fused score in a 50-fact recall, by memory id."""
        pool = self.world.manager.hybrid_retrieve(question, limit=POOL_LIMIT, motet_context=ctx)
        return {item.id: (rank, round(float(item.metadata.get("hybrid_score") or 0.0), 3),
                          round(float(item.metadata.get("search_score") or -1.0), 3))
                for rank, item in enumerate(pool, start=1)}


def _settings() -> List[Tuple[str, Any]]:
    return [(f"k{limit}", limit) for limit in FIXED_LIMITS] + [(f"adaptive_{rule.name}", rule) for rule in ADAPTIVE]


def measure_selection(run: ScaleRun, replay: Optional[Any], size: int = 200) -> Dict[str, Any]:
    from tests.evaluation.memory.layer2 import answer_problems
    from tests.evaluation.memory.scale import describe, profile

    ctx, ids, seed_seconds = run.person(size)
    key_of = {memory_id: key for key, memory_id in ids.items()}
    cases: List[Dict[str, Any]] = []
    for scenario_id, index, step in questions():
        question = step.ask or ""
        ask = run.ask_ctx(ctx, f"{scenario_id}-{index}")
        ranks = run.pool_ranks(ask, question)
        expect = step.expect if isinstance(step.expect, AskExpect) else AskExpect()
        case: Dict[str, Any] = {
            "scenario": scenario_id, "step": index, "question": question,
            "needed_pool_rank": {k: (list(ranks[ids[k]]) if ids[k] in ranks else None) for k in expect.recall},
            "settings": {},
        }
        for name, setting in _settings():
            seen = run.fixed(ask, question, setting) if isinstance(setting, int) else run.adaptive(ask, question, setting)
            recalled = [key_of.get(i.id, f"?{i.id}") for i in seen["recalled"]]
            pinned = [key_of.get(i.id, f"?{i.id}") for i in seen["pinned"]]
            row = {**_score(step, recalled, pinned), "tokens": seen["tokens"], "pinned": len(pinned),
                   "injected_keys": [*recalled, *pinned]}
            for extra in ("broad", "best_score"):
                if extra in seen:
                    row[extra] = seen[extra]
            if replay is not None and step.answer is not None:
                from motet.core.types import Message

                messages = [Message(role="system", content=REPLAY_SYSTEM)]
                if seen["block"]:
                    messages.append(Message(role="system", content=seen["block"]))
                messages.append(Message(role="user", content=question))
                reply, _finish, cost = replay(messages, None)
                problems = answer_problems(step.answer, reply)
                row.update({"answer_passed": not problems, "answer_problems": problems, "reply": reply,
                            "replay_cost_usd": cost})
            case["settings"][name] = row
        cases.append(case)
    return {"facts": describe(profile(size)), "seed_seconds": round(seed_seconds, 1), "cases": cases,
            "summary": summarize_selection(cases)}


def summarize_selection(cases: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Per setting and per question kind: needed recall, all-needed share, precision, tokens, answer pass."""
    out: Dict[str, Dict[str, Any]] = {}
    for name, _setting in _settings():
        for kind in ("all", *SCALE_SCENARIOS):
            rows = [c["settings"][name] for c in cases if kind == "all" or c["scenario"] == kind]
            if not rows:
                continue
            answered = [r for r in rows if "answer_passed" in r]
            precisions = [r["precision"] for r in rows if r["precision"] is not None]
            recalled_precisions = [r["recalled_precision"] for r in rows if r["recalled_precision"] is not None]
            out.setdefault(name, {})[kind] = {
                "questions": len(rows),
                "needed_recall": round(sum(r["needed_injected"] for r in rows) / max(sum(r["needed"] for r in rows), 1), 3),
                "all_needed": round(sum(1 for r in rows if r["all_needed"]) / len(rows), 3),
                "precision": round(sum(precisions) / len(precisions), 3) if precisions else None,
                "irrelevant_mean": round(sum(r["irrelevant"] for r in rows) / len(rows), 2),
                "recalled_precision": (round(sum(recalled_precisions) / len(recalled_precisions), 3)
                                       if recalled_precisions else None),
                "recalled_irrelevant_mean": round(sum(r["recalled_irrelevant"] for r in rows) / len(rows), 2),
                "injected_mean": round(sum(r["injected"] for r in rows) / len(rows), 2),
                "tokens_mean": round(sum(r["tokens"] for r in rows) / len(rows), 1),
                "tokens_max": max(r["tokens"] for r in rows),
                "answer_pass": (round(sum(1 for r in answered if r["answer_passed"]) / len(answered), 3)
                                if answered else None),
                "replay_cost_usd": round(sum(r.get("replay_cost_usd") or 0.0 for r in answered), 4) if answered else None,
            }
    return out


def measure_latency(run: ScaleRun, repeats: int) -> Dict[str, Any]:
    """The turn's memory stage and recall_for_turn at wider limits, per number of facts."""
    import structlog

    from motet.core.orchestration.context.memory_context import MemoryRecallProvider
    from motet.core.orchestration.context.types import ContextPipelineState
    from types import SimpleNamespace

    from motet.core.types import Message

    asked = [step.ask or "" for _sid, _i, step in questions()]
    out: Dict[str, Any] = {}
    for size in SIZES:
        ctx, _ids, seed_seconds = run.person(size)
        ask = run.ask_ctx(ctx, f"latency-{size}")
        logger = structlog.get_logger("memory_eval")
        MemoryRecallProvider().apply(ContextPipelineState(messages=[Message(role="user", content="warm up")]),
                                     data=SimpleNamespace(include_memory_recall=True), motet=ask, logger=logger)
        stage: List[float] = []
        wide: Dict[int, List[float]] = {16: [], 24: []}
        for _ in range(repeats):
            for question in asked:
                state = ContextPipelineState(messages=[Message(role="user", content=question)])
                run.cold()
                t0 = time.perf_counter()
                MemoryRecallProvider().apply(state, data=SimpleNamespace(include_memory_recall=True), motet=ask,
                                             logger=logger)
                stage.append((time.perf_counter() - t0) * 1000.0)
                for limit in wide:
                    run.cold()
                    t0 = time.perf_counter()
                    run.world.manager.recall_for_turn(question, motet_context=ask, limit=limit)
                    wide[limit].append((time.perf_counter() - t0) * 1000.0)
        out[str(size)] = {
            "seed_seconds": round(seed_seconds, 1),
            "stage_p50_ms": round(percentile(stage, 50) or 0.0, 1),
            "stage_p95_ms": round(percentile(stage, 95) or 0.0, 1),
            **{f"recall_k{limit}_p50_ms": round(percentile(v, 50) or 0.0, 1) for limit, v in wide.items()},
            **{f"recall_k{limit}_p95_ms": round(percentile(v, 95) or 0.0, 1) for limit, v in wide.items()},
            "samples": len(stage),
        }
    return out


def render(report: Dict[str, Any]) -> str:
    lines = [f"Memory at scale — {report['date']} at {report['commit']}", ""]
    selection = report.get("selection")
    if selection:
        lines.append(f"One person, {selection['facts']['facts']} facts ({selection['facts']['by_kind']}); "
                     f"seeded in {selection['seed_seconds']} s")
        lines.append("")
        rows = []
        for name, kinds in selection["summary"].items():
            for kind, m in kinds.items():
                rows.append([name, kind.replace("scale_", ""), m["questions"], fmt(m["needed_recall"]),
                             fmt(m["all_needed"]), fmt(m["precision"]), fmt(m["recalled_precision"]),
                             fmt(m["irrelevant_mean"]), fmt(m["recalled_irrelevant_mean"]),
                             fmt(m["injected_mean"]), fmt(m["tokens_mean"], 0), m["tokens_max"],
                             fmt(m["answer_pass"])])
        lines.append(markdown_table(["setting", "questions", "n", "needed recall", "all needed", "precision",
                                     "recalled precision", "irrelevant", "recalled irrelevant", "injected",
                                     "tokens", "max", "answer pass"], rows))
        lines.append("")
        miss_rows = []
        for case in selection["cases"]:
            missed = case["settings"]["k8"]["missed"]
            if missed:
                miss_rows.append([case["scenario"].replace("scale_", ""), case["step"],
                                  ", ".join(f"{k}@{case['needed_pool_rank'][k][0] if case['needed_pool_rank'][k] else '-'}"
                                            for k in missed)])
        if miss_rows:
            lines.append("Needed facts missed at k8, with their rank in a 50-fact recall (- = not recalled at all):")
            lines.append(markdown_table(["questions", "step", "missed@rank"], miss_rows))
            lines.append("")
    latency = report.get("latency")
    if latency:
        rows = [[size, m["seed_seconds"], m["stage_p50_ms"], m["stage_p95_ms"], m["recall_k16_p50_ms"],
                 m["recall_k16_p95_ms"], m["recall_k24_p50_ms"], m["recall_k24_p95_ms"], m["samples"]]
                for size, m in latency.items()]
        lines.append(markdown_table(["facts", "seed s", "stage p50 ms", "stage p95 ms", "k16 p50", "k16 p95",
                                     "k24 p50", "k24 p95", "samples"], rows))
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    from tests.evaluation.memory.layer1 import EmbeddingUnavailable, World, _quiet_logs, check_embedding_server, \
        embedding_endpoint

    parser = argparse.ArgumentParser(description="Memory evaluation at scale (the turn's facts block)")
    parser.add_argument("--replay", metavar="PROVIDER:MODEL", default=None,
                        help="Send each setting's block and question to this model and check the reply (spends money)")
    parser.add_argument("--no-latency", action="store_true", help="Skip the 200/500/1,000-fact timing")
    parser.add_argument("--size", type=int, default=200, help="Facts the person holds for the selection measurement")
    parser.add_argument("--repeats", type=int, default=3, help="Timing passes over the questions per size")
    parser.add_argument("--keep", action="store_true", help="Keep the run's tenants")
    parser.add_argument("--report", type=Path, default=LATEST_PATH)
    args = parser.parse_args(argv)
    _quiet_logs()
    endpoint = embedding_endpoint()
    try:
        check_embedding_server(endpoint)
    except EmbeddingUnavailable as exc:
        print(f"scale evaluation cannot run: {exc}", file=sys.stderr)
        return 2
    replay = None
    if args.replay:
        from tests.evaluation.memory.models import DirectModel

        provider, model = args.replay.split(":", 1)
        replay = DirectModel(provider, model, effort=None, max_tokens=400)

    from tests.fixtures.record_families import memory_records

    world = World(endpoint)
    run = ScaleRun(world, uuid.uuid4().hex[:6])
    report: Dict[str, Any] = {**run_identity(), "kind": "memory_scale", "replay_model": args.replay}
    with memory_records():
        try:
            world.warm_up()
            report["selection"] = measure_selection(run, replay, args.size)
            if not args.no_latency:
                report["latency"] = measure_latency(run, args.repeats)
        finally:
            report["keys_cleaned"] = 0 if args.keep else world.cleanup()
    if replay is not None:
        report["replay_calls"] = len(replay.calls)
        report["replay_cost_usd"] = round(sum(c.get("cost_usd") or 0.0 for c in replay.calls), 4)
    write_report(args.report, report)
    print(render(report))
    if replay is not None:
        print(f"\nreplay: {report['replay_calls']} calls, ${report['replay_cost_usd']:.4f}")
    print(f"\nreport: {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
