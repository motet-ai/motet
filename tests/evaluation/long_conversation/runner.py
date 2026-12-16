"""
Motet - Long-conversation evaluation: runner

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Runs one long conversation of real ``agent_turn``s per model on a running
    stack and reports, turn by turn, whether the agent still has its own
    instructions, whether it still follows an instruction and recalls a fact
    the person gave early on, what the history budget cut, and the prompt
    tokens and cost of each turn. It is the before-and-after measure for
    changes to what the model sees of a conversation.

    Without ``MOTET_LONGCONV_EVAL_LIVE=1`` it prints the script and a cost
    estimate and makes no model calls.

Dependencies:
    - tests.evaluation.long_conversation.script: the turns
    - tests.evaluation.long_conversation.scoring: per-turn scores and the summary
    - motet.core.workers.command_invoker: dispatching turns as a person (live runs only)
    - motet.core.conversations: binding the chat and switching off its long-term memory (live runs only)

Usage:
    # plan and estimate only
    python -m tests.evaluation.long_conversation.runner --dry-run

    # live, inside a stack container (spends money)
    MOTET_LONGCONV_EVAL_LIVE=1 python -m tests.evaluation.long_conversation.runner --turns 80

Notes:
    - Each model gets its own person and chat; the chat has long-term memory
      off, so a recalled fact comes from the history or conversation search.
    - Turns run on the stack's workers, so the code measured is the code the
      workers run.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tests.evaluation.common import markdown_table, run_identity, write_report
from tests.evaluation.long_conversation.script import Spec, Turn, build_script, load_spec
from tests.evaluation.long_conversation.scoring import ScoredTurn, TurnRecord, parse_turn, score_turn, summarize, turn_dict

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
LIVE_FLAG = "MOTET_LONGCONV_EVAL_LIVE"
DEFAULT_MODELS = ("anthropic:claude-haiku-5-5", "anthropic:claude-sonnet-5-5")
DEFAULT_TURNS = 80
# Estimate inputs: the system prompt and tool schemas, tokens a filler turn adds to the history (a 20-word
# question and a 200-word answer, plus labels) and the default history size in tokens.
EST_FIXED_PROMPT_TOKENS = 3500
EST_TOKENS_PER_FILLER_TURN = 340
EST_HISTORY_TOKENS = 100_000
EST_COMPLETION_TOKENS = 300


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


def estimate(turns: Sequence[Turn], models: Sequence[Tuple[str, str]]) -> Dict[str, Any]:
    """Prompt tokens and cost per model for one conversation under today's budget (one model call a turn)."""
    history = 0.0
    prompt_tokens = 0.0
    for turn in turns:
        prompt_tokens += EST_FIXED_PROMPT_TOKENS + min(history, EST_HISTORY_TOKENS)
        history += EST_TOKENS_PER_FILLER_TURN if turn.kind == "filler" else 50
    cost: Dict[str, Optional[float]] = {}
    for provider, model in models:
        price = _price(provider, model)
        cost[f"{provider}:{model}"] = None if price is None else round(
            prompt_tokens / 1000 * price[0] + len(turns) * EST_COMPLETION_TOKENS / 1000 * price[1], 2)
    return {"turns": len(turns), "prompt_tokens": int(prompt_tokens), "history_tokens_at_end": int(history),
            "cost_usd": cost}


def _unwrap(result: Any) -> Dict[str, Any]:
    """The command's data from an invoker result, or raise with its error."""
    if not isinstance(result, dict):
        raise RuntimeError(f"unexpected result {str(result)[:200]}")
    if result.get("status") not in ("completed", "success"):
        raise RuntimeError(f"status {result.get('status')!r}: {str(result.get('error'))[:300]}")
    envelope = result.get("result") if isinstance(result.get("result"), dict) else result
    if envelope.get("status") not in (None, "success", "completed"):
        raise RuntimeError(f"envelope {envelope.get('status')!r}: {str(envelope.get('error'))[:300]}")
    data = envelope.get("data")
    return data if isinstance(data, dict) else {}


class World:
    """One tenant and project on a running stack, driving turns as a person."""

    def __init__(self, *, tenant_id: str, project_id: str, timeout_seconds: int = 600) -> None:
        from motet.core.workers.command_invoker import new_global_invoker

        self.tenant_id = tenant_id
        self.project_id = project_id
        self.timeout_seconds = timeout_seconds
        self.invoker = new_global_invoker
        self.invoker.initialize()

    def forget_chat(self, principal_id: str, conversation_id: str, agent_id: str) -> None:
        """Bind the chat to the person and switch off its long-term memory before its first turn."""
        from motet.core.conversations.ownership import authorize_conversation_access_sync
        from motet.core.conversations.registry import set_memory_extraction_sync

        authorize_conversation_access_sync(project_id=self.project_id, tenant_id=self.tenant_id,
                                           principal_id=principal_id, conversation_id=conversation_id,
                                           bind_if_unclaimed=True)
        set_memory_extraction_sync(self.project_id, self.tenant_id, principal_id, conversation_id, False,
                                   create=True, agent_id=agent_id, surface_id="long-conversation-eval")

    def turn(self, principal_id: str, conversation_id: str, agent_id: str, text: str, provider: str,
             model: str) -> TurnRecord:
        from motet.core.commands.command_data_classes import AgentTurnData
        from motet.core.orchestration.turn.agent_turn import agent_turn
        cmd = agent_turn(
            task_id=f"lceval-{uuid.uuid4().hex[:12]}",
            data=AgentTurnData(agent_id=agent_id, messages=[{"role": "user", "content": text}],
                               overrides={"model_provider": provider, "model_name": model}),
            conversation_id=conversation_id, timeout_seconds=self.timeout_seconds,
            tenant_id=self.tenant_id, project_id=self.project_id, principal_id=principal_id,
        )
        t0 = time.perf_counter()
        try:
            data = _unwrap(self.invoker.execute_command(cmd))
        except Exception as exc:  # noqa: BLE001 - a failed turn is a failed case, reported
            return TurnRecord(error=f"{type(exc).__name__}: {exc}"[:400], seconds=round(time.perf_counter() - t0, 2))
        return parse_turn(data, seconds=time.perf_counter() - t0)


def run_model(world: Any, spec: Spec, turns: Sequence[Turn], provider: str, model: str,
              run_tag: str) -> List[ScoredTurn]:
    """One person, one chat, the whole script."""
    label = f"{provider}:{model}"
    person = f"lceval-{run_tag}-{model.replace('.', '-')}"
    chat = f"lceval-{run_tag}-{uuid.uuid4().hex[:6]}"
    world.forget_chat(person, chat, spec.agent_id)
    rows: List[ScoredTurn] = []
    for turn in turns:
        record = world.turn(person, chat, spec.agent_id, turn.say, provider, model)
        scored = score_turn(model=label, turn=turn, probe=spec.probes.get(turn.probe or ""), record=record)
        rows.append(scored)
        verdict = {True: "pass", False: "FAIL", None: ""}[scored.passed]
        print(f"  {label} t{turn.number:>3} {turn.kind:<6} {turn.probe or '':<12} {verdict:<4} "
              f"{record.seconds:5.1f}s in={record.input_tokens} cut={record.history_dropped} "
              f"sys={record.system_messages_kept} history_tokens={record.context_tokens} tools={record.tools}"
              f"{' ERROR ' + record.error[:120] if record.error else ''}", flush=True)
    return rows


def print_summary(metrics: Dict[str, Any]) -> None:
    by_model = metrics["by_model"]
    phases: List[str] = []
    for v in by_model.values():
        for results in v["probes"].values():
            phases += [p for p in results if p not in phases]
    rows = []
    for model, v in by_model.items():
        for pid, results in v["probes"].items():
            rows.append([model, pid, *[{True: "pass", False: "FAIL", None: "-"}[results.get(p)] for p in phases]])
    print(markdown_table(["model", "probe", *phases], rows))
    print()
    print(markdown_table(
        ["model", "turns", "errors", "first cut", "turns cut", "turns w/o system msg", "prompt tok/turn (last)",
         "history tokens (last)", "cost $", "cost $ (last)", "p50 s"],
        [[m, v["turns"], v["errors"], v["first_turn_history_cut"], v["turns_history_cut"],
          v["turns_without_system_message"], v["prompt_tokens_per_turn_last"], v["context_tokens_last"],
          v["cost_usd"], v["cost_usd_last_turns"], v["seconds_p50"]] for m, v in by_model.items()]))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Long-conversation evaluation (real agent turns)")
    parser.add_argument("--models", nargs="+", default=list(DEFAULT_MODELS), help="provider:model ...")
    parser.add_argument("--turns", type=int, default=DEFAULT_TURNS)
    parser.add_argument("--tenant", default="acme")
    parser.add_argument("--project", default="default")
    parser.add_argument("--agent", default=None,
                        help="The agent the conversation runs with (default: the script's, core.default). "
                             "prompt-probe.keeper asks for the check words in its instructions.")
    parser.add_argument("--label", default="", help="A name for the run in the report (e.g. before, after)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args(argv)

    spec = load_spec(agent_id=args.agent)
    turns = build_script(spec, args.turns)
    models = _parse_models(args.models)
    est = estimate(turns, models)
    print(markdown_table(["turn", "kind", "probe", "phase"],
                         [[t.number, t.kind, t.probe or "", t.phase or ""] for t in turns if t.kind != "filler"]))
    print(f"\n{est['turns']} turns per model, {sum(1 for t in turns if t.kind == 'filler')} filler; "
          f"about {est['history_tokens_at_end']} tokens of history by the end; "
          f"about {est['prompt_tokens']} prompt tokens per model")
    for name, cost in est["cost_usd"].items():
        print(f"  {name}: " + (f"about ${cost}" if cost is not None else "no price in the registry"))
    if args.dry_run or os.environ.get(LIVE_FLAG) != "1":
        if not args.dry_run:
            print(f"\nNo model calls made: set {LIVE_FLAG}=1 to run these turns (they spend money).")
        return 0

    world = World(tenant_id=args.tenant, project_id=args.project)
    run_tag = uuid.uuid4().hex[:6]
    rows: List[ScoredTurn] = []
    for provider, model in models:
        print(f"model {provider}:{model}", flush=True)
        rows += run_model(world, spec, turns, provider, model, run_tag)

    metrics = summarize(rows)
    report = {**run_identity(), "label": args.label, "tenant": args.tenant, "project": args.project,
              "run_tag": run_tag, "agent_id": spec.agent_id, "models": [f"{p}:{m}" for p, m in models],
              "turns_per_model": len(turns), "metrics": metrics, "turns": [turn_dict(r) for r in rows]}
    path = args.report or RESULTS / f"latest{'-' + args.label if args.label else ''}.json"
    write_report(path, report)
    print()
    print_summary(metrics)
    print(f"\nreport: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
