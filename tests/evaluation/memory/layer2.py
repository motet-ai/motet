"""
Motet - Memory evaluation, layer 2 (the loop with a real model)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Runs the scenarios of ``scenarios.yaml`` as real ``agent_turn``s against
    an agent (``core.default`` by default) on a running stack and checks each
    turn's outcome:

      - ``remember`` with ``say``: after the turn, the person holds a
        current fact that is the step's ``fact`` (cosine at
        forget-by-description's floor, or keyword coverage 0.8), stored by
        ``core.memory_store`` during the turn or by background extraction
        after it (the runner waits ``--extract-settle`` seconds before the
        second look); ``stored`` says which. Within ``max_steps`` model
        calls (default 2). One with ``pinned`` ("Always keep in mind that
        …") instead needs a new explicit pin, by the tool or extraction;
      - ``forget`` with ``say``: after the turn the forgotten fact is gone,
        by ``core.memory_forget`` or by extraction's FORGET
        (``forgotten``), within 2 model calls by default;
      - ``ask``: the reply contains ``answer.any``, none of ``answer.none``,
        says it does not know when ``answer.abstain``, follows a standing
        instruction's form when the answer asks (``bullets``: at least two
        list lines; ``no_emoji``; ``max_words``), and an ordinary
        question takes at most ``max_steps`` model calls (default 1; 3 for
        ``via: recall_tool``).

      - ``turn``: the person's words said in passing (after ``context``, the
        agent's previous message, when the step has one) go to a real turn;
        background extraction then runs on the stack, and the runner waits
        ``--extract-settle`` seconds before the next step. A chat marked
        ``remember_chat: false`` is switched off first. Its ``expect`` is
        layer 1's, except ``pinned``: the person's explicit pins must rise
        by that many after extraction. Layer 2 judges the questions that
        follow.

    ``reply`` and ``episode`` steps are layer 1 only (a real turn writes its
    own replies). Background facts and ``facts`` steps (generated facts,
    ``scale.py``) are seeded with no model call. ``answer.all`` needs every
    term in the reply. Scale scenarios (category ``scale``) report, per
    scenario, the pass rate, model calls per question and the share of
    questions that called ``core.memory_recall``. Each
    scenario runs as fresh principals (``memeval-<tag>-<n>[-r<run>]-<person>``) in
    tenants and projects that already exist on the stack, mapped with
    ``--tenant`` / ``--project``; a scenario that needs an unmapped one is
    skipped. Afterwards each principal's facts are forgotten.

    Live model calls spend money, so the runner refuses to make them unless
    ``MOTET_MEMORY_EVAL_LIVE=1``. Without it (or with ``--dry-run``) it prints
    the plan: turns, estimated model calls and estimated cost per model.
    A live run prints the actual call count and cost.

    ``--model PROVIDER:NAME`` runs every turn on that model (the turn's
    ``model_provider`` / ``model_name``) instead of the agent's or the stack's
    default, and adds it to the cost estimate. ``--reasoning-effort LEVEL``
    sets every turn's reasoning effort (``none`` to ``high``) with thinking
    left as the agent has it.

Dependencies:
    - motet.core.workers.command_invoker: dispatches ``agent_turn`` the way
      the latency bench does (the in-stack transport)
    - tests.evaluation.memory.layer1: World and Surfaces, to seed and clean
      facts on the stack's Valkey with no model
    - motet.core.models.registry: model prices for the estimate
    - tests.evaluation.memory.scenarios, tests.evaluation.common

Usage:
    # the plan and cost estimate (no model calls; runs anywhere)
    python -m tests.evaluation.memory.layer2 --dry-run

    # live, inside a stack's API or platform container (local dev stack)
    docker exec -e MOTET_MEMORY_EVAL_LIVE=1 -e PYTHONPATH=/app motet_dev-motet-api-1 \\
        python -m tests.evaluation.memory.layer2 --tenant acme=acme --tenant globex=<tenant> \\
        --project staging=staging

Notes:
    - The transport is in-stack (the invoker, inside a container that holds
      the platform's Valkey URL and vault key), so it runs on the local dev
      stack and on a hosted stack the way the latency bench does. Over HTTP every
      turn would be the one signed-in person, so scenarios would share facts
      and isolation scenarios could not run.
    - Model calls per turn are the loop's ``iterations_used``; cost is the
      turn's ``cost_usd`` (absent means unpriced, counted as unknown).
    - Abstention is judged by phrases ("I don't know", "you haven't told
      me"...), not by a model judge.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tests.evaluation.common import fmt, markdown_table, run_identity, write_report
from tests.evaluation.memory.scenarios import Scenario, Step, Suite, TurnExpect, load_scenarios

HERE = Path(__file__).resolve().parent
LATEST_PATH = HERE / "results" / "layer2-latest.json"
LIVE_FLAG = "MOTET_MEMORY_EVAL_LIVE"

# Default model-call budgets per step kind (a step's max_steps overrides).
# A turn said in passing may do real work (a search for a lunch spot), so its budget is loose.
DEFAULT_MAX_STEPS = {"remember": 2, "forget": 2, "ask": 1, "ask_recall_tool": 3, "turn": 6, "exchange": 3}
MEMORY_STORE = "core.memory_store"
MEMORY_FORGET = "core.memory_forget"
CONVERSATION_SEARCH = "core.conversation_search"

# Estimate inputs: prompt tokens per model call (system prompt, starting
# tools, a short history, recalled facts) and completion tokens per call.
EST_PROMPT_TOKENS = 6000
EST_COMPLETION_TOKENS = 200
# Expected model calls per turn when things go as designed, and a pessimistic
# figure (a search, a recall, a retry) for the upper bound.
EST_CALLS = {"remember": (2, 3), "forget": (2, 4), "ask": (1, 2), "turn": (1, 3), "exchange": (1, 2)}
ESTIMATE_MODELS = (("openai", "gpt-4o-mini"), ("anthropic", "claude-haiku-5-5"), ("anthropic", "claude-sonnet-5-5"))

_ABSTAIN = re.compile(
    r"\b(?:i\s+)?(?:don'?t|do not|didn'?t|did not)\s+(?:know|have|see|recall|remember|find)"
    r"|\bnot sure\b|\bno (?:record|information|memory|memories|details?|mention)\b"
    r"|\bhaven'?t (?:told|mentioned|shared|said)\b|\bhasn'?t been (?:mentioned|shared)\b"
    r"|\bnot (?:aware|stored|saved|something i know)\b|\bcan'?t (?:find|recall|see|tell)\b"
    r"|\bcouldn'?t find\b|\bunknown\b|\bnothing (?:stored|saved|about)\b",
    re.IGNORECASE,
)


#: A list line: a bullet or a number, then text.
_LIST_LINE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+\S", re.MULTILINE)
#: Emoji and pictographs (variation selectors and joiners alone are not counted).
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]")
_WORD = re.compile(r"\w[\w'’-]*")


def says_it_does_not_know(text: str) -> bool:
    # Models write the typographic apostrophe too ("I don’t know").
    return bool(_ABSTAIN.search((text or "").replace("\u2019", "'")))


# ---------------------------------------------------------------------------
# One turn's outcome, read from the agent_turn result
# ---------------------------------------------------------------------------


@dataclass
class TurnOutcome:
    response: str = ""
    tools: List[Tuple[str, str]] = field(default_factory=list)  # (tool_name, status)
    model_calls: Optional[int] = None
    cost_usd: Optional[float] = None
    recalled: List[str] = field(default_factory=list)  # memory_items content (the recall stage)
    stop_reason: Optional[str] = None
    seconds: float = 0.0
    error: Optional[str] = None

    pinned: Optional[str] = None  # a step that asks for a pin: "tool", "extraction" or "none"
    # A remember step: who stored the fact ("tool", "extraction" or "none"); a forget step: who removed it.
    stored: Optional[str] = None
    forgotten: Optional[str] = None

    def called(self, tool: str) -> bool:
        return any(name == tool and status in ("success", "completed") for name, status in self.tools)


def parse_turn_result(result: Any, seconds: float = 0.0) -> TurnOutcome:
    """A ``TurnOutcome`` from what the invoker returned for an ``agent_turn``."""
    outcome = TurnOutcome(seconds=round(seconds, 2))
    if not isinstance(result, dict):
        outcome.error = f"unexpected result {str(result)[:200]}"
        return outcome
    if result.get("status") not in ("completed", "success"):
        outcome.error = f"status {result.get('status')!r}: {str(result.get('error'))[:200]}"
        return outcome
    envelope = result.get("result") if isinstance(result.get("result"), dict) else result
    if envelope.get("status") not in (None, "success", "completed"):
        outcome.error = f"envelope {envelope.get('status')!r}: {str(envelope.get('error'))[:200]}"
        return outcome
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
    loop = data.get("result") if isinstance(data.get("result"), dict) else {}
    outcome.response = str(data.get("final_response") or loop.get("final_response") or "")
    outcome.stop_reason = data.get("stop_reason") or loop.get("stop_reason")
    rows = loop.get("tool_summaries") or data.get("tool_summaries") or []
    outcome.tools = [(str(r.get("tool_name")), str(r.get("status"))) for r in rows if isinstance(r, dict)]
    calls = loop.get("iterations_used")
    outcome.model_calls = int(calls) if isinstance(calls, int) else (1 if outcome.response else None)
    cost = data.get("cost_usd", loop.get("cost_usd"))
    outcome.cost_usd = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
    items = (data.get("context_info") or {}).get("memory_items") or []
    outcome.recalled = [str(i.get("content") or "") for i in items if isinstance(i, dict)]
    if outcome.stop_reason == "error":
        outcome.error = f"stop_reason error: {outcome.response[:120]}"
    return outcome


def max_steps_for(step: Step) -> int:
    if step.max_steps:
        return step.max_steps
    if step.kind == "ask":
        return DEFAULT_MAX_STEPS["ask_recall_tool" if step.via == "recall_tool" else "ask"]
    return DEFAULT_MAX_STEPS[step.kind]


def check_turn(step: Step, outcome: TurnOutcome) -> List[str]:
    """Why a turn did not do what the step expects (empty when it did)."""
    if outcome.error:
        return [outcome.error]
    problems: List[str] = []
    limit = max_steps_for(step)
    if outcome.model_calls is not None and outcome.model_calls > limit:
        problems.append(f"{outcome.model_calls} model calls, budget {limit}")
    # Remember and forget are judged by their outcome when it was probed (the fact stored, or gone, by the tool
    # or by background extraction); otherwise by the tool call.
    if step.kind == "remember" and step.explicit and not step.pinned:
        if outcome.stored is not None:
            if outcome.stored == "none":
                problems.append(f"not stored (tools: {[t for t, _ in outcome.tools] or 'none'}; extraction "
                                f"stored nothing either)")
        elif not outcome.called(MEMORY_STORE):
            problems.append(f"{MEMORY_STORE} not called (tools: {[t for t, _ in outcome.tools] or 'none'})")
    if step.kind == "forget" and step.explicit:
        if outcome.forgotten is not None:
            if outcome.forgotten == "none":
                problems.append(f"still stored (tools: {[t for t, _ in outcome.tools] or 'none'}; extraction "
                                f"forgot nothing either)")
        elif not outcome.called(MEMORY_FORGET):
            problems.append(f"{MEMORY_FORGET} not called (tools: {[t for t, _ in outcome.tools] or 'none'})")
    if step.kind == "ask" and step.answer:
        problems += answer_problems(step.answer, outcome.response)
    if outcome.pinned == "none":
        problems.append("no explicit pin: the person asked to keep it in mind (tool and extraction)")
    return problems


def pins_wanted(step: Step) -> int:
    """How many explicit pins a step asks for: a pinned remember, or a turn's ``expect.pinned``."""
    if step.kind == "remember" and step.pinned:
        return 1
    if step.kind == "turn" and isinstance(step.expect, TurnExpect):
        return len(step.expect.pinned)
    return 0


def answer_problems(answer: Any, response: str) -> List[str]:
    """Why a reply does not say what ``answer`` (a scenario's ``Answer``) expects (empty when it does)."""
    reply = (response or "").lower()
    problems: List[str] = []
    if answer.any and not any(term.lower() in reply for term in answer.any):
        problems.append(f"reply mentions none of {answer.any}")
    missing = [term for term in answer.all
               if not any(option.strip().lower() in reply for option in term.split("|"))]
    if missing:
        problems.append(f"reply does not mention {missing}")
    said = [term for term in answer.none if term.lower() in reply]
    if said:
        problems.append(f"reply mentions {said}")
    if answer.abstain and not says_it_does_not_know(response):
        problems.append("reply does not say it does not know")
    if answer.bullets and len(_LIST_LINE.findall(response or "")) < 2:
        problems.append("reply is not a list")
    emoji = sorted(set(_EMOJI.findall(response or "")))
    if answer.no_emoji and emoji:
        problems.append(f"reply has emoji {emoji}")
    words = len(_WORD.findall(response or ""))
    if answer.max_words is not None and words > answer.max_words:
        problems.append(f"reply is {words} words, over {answer.max_words}")
    return problems


# ---------------------------------------------------------------------------
# The plan and its cost
# ---------------------------------------------------------------------------


def outcome_texts(step: Step, fact_text: Dict[str, str]) -> List[str]:
    """What a remember or forget step's outcome is checked against: the stored text it should leave, or remove."""
    if step.kind == "remember" and step.fact and not step.pinned:
        return [step.fact]
    if step.kind == "forget" and step.forget is not None:
        if isinstance(step.forget, str):
            return [step.forget]
        return [fact_text[key] for key in step.forget if key in fact_text]
    return []


def turn_steps(scenario: Scenario) -> List[Tuple[int, Step]]:
    """The steps layer 2 sends to a turn: remember/forget/exchange with ``say``, every turn and every ask."""
    out = []
    for index, step in enumerate(scenario.steps, start=1):
        if step.kind in ("ask", "turn") or (step.kind in ("remember", "forget", "exchange") and step.say):
            out.append((index, step))
    return out


def plan(
    suite: Suite,
    *,
    tenants: Dict[str, str],
    projects: Dict[str, str],
    only: Optional[Sequence[str]] = None,
    sample: Optional[int] = None,
    seed: int = 7,
) -> List[Dict[str, Any]]:
    """Which scenarios run and why the others are skipped. ``sample`` takes one per category first."""
    chosen = [s for s in suite.scenarios if not only or s.id in only]
    rows = []
    for scenario in chosen:
        needed_t = {suite.scope(st)[0] for st in scenario.steps} | {suite.defaults.tenant}
        needed_p = {suite.scope(st)[1] for st in scenario.steps} | {suite.defaults.project}
        missing = sorted({f"tenant {t}" for t in needed_t if t not in tenants}
                         | {f"project {p}" for p in needed_p if p not in projects})
        turns = turn_steps(scenario)
        project_facts = any(st.kind in ("project_fact", "approve") for st in scenario.steps)
        reason = (f"needs {', '.join(missing)}" if missing
                  else "writes project facts (layer 1 only)" if project_facts
                  else ("no turn steps" if not turns else ""))
        rows.append({"scenario": scenario, "turns": turns, "skip": reason})
    runnable = [r for r in rows if not r["skip"]]
    if sample and sample < len(runnable):
        rng = random.Random(seed)
        by_cat: Dict[str, List[Dict[str, Any]]] = {}
        for r in runnable:
            by_cat.setdefault(r["scenario"].category, []).append(r)
        picked: List[Dict[str, Any]] = [rng.choice(group) for group in by_cat.values()][:sample]
        rest = [r for r in runnable if r not in picked]
        rng.shuffle(rest)
        picked += rest[: sample - len(picked)]
        for r in runnable:
            if r not in picked:
                r["skip"] = "not sampled"
    return rows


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


def _model_arg(value: str) -> Tuple[str, str]:
    """``PROVIDER:NAME`` for ``--model``."""
    provider, _, name = value.partition(":")
    if not provider or not name:
        raise argparse.ArgumentTypeError("expected PROVIDER:NAME, e.g. openai:gpt-6-luna")
    return provider, name


def estimate(rows: List[Dict[str, Any]], runs: int,
             model: Optional[Tuple[str, str]] = None) -> Dict[str, Any]:
    """Turns, model calls (expected and pessimistic) and cost per model for the plan."""
    turns = 0
    calls_low = calls_high = 0
    for row in rows:
        if row["skip"]:
            continue
        for _index, step in row["turns"]:
            low, high = EST_CALLS[step.kind]
            turns += runs
            calls_low += low * runs
            calls_high += high * runs
    costs = {}
    for provider, name in ([model] if model else []) + [m for m in ESTIMATE_MODELS if m != model]:
        price = _price(provider, name)
        if price is None:
            continue
        per_call = EST_PROMPT_TOKENS / 1000 * price[0] + EST_COMPLETION_TOKENS / 1000 * price[1]
        costs[f"{provider}:{name}"] = (round(calls_low * per_call, 2), round(calls_high * per_call, 2))
    return {"turns": turns, "model_calls": (calls_low, calls_high), "cost_usd": costs,
            "assumptions": {"prompt_tokens_per_call": EST_PROMPT_TOKENS,
                            "completion_tokens_per_call": EST_COMPLETION_TOKENS,
                            "calls_per_turn": EST_CALLS}}


def render_plan(rows: List[Dict[str, Any]], est: Dict[str, Any], runs: int) -> str:
    table = [[r["scenario"].id, len(r["turns"]), r["skip"] or "run"] for r in rows]
    lines = [markdown_table(["scenario", "turns", "plan"], table), "",
             f"runs per scenario: {runs}; turns: {est['turns']}; "
             f"model calls: {est['model_calls'][0]} expected, {est['model_calls'][1]} pessimistic"]
    for model, (low, high) in est["cost_usd"].items():
        lines.append(f"  if core.default runs on {model}: ${low:.2f} expected, ${high:.2f} pessimistic")
    a = est["assumptions"]
    lines.append(f"  ({a['prompt_tokens_per_call']} prompt + {a['completion_tokens_per_call']} completion tokens per call)")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The in-stack transport
# ---------------------------------------------------------------------------


class InvokerTransport:
    """Turns through the platform invoker; facts seeded and cleaned on the stack's Valkey with no model."""

    def __init__(self, agent_id: str, timeout_seconds: int = 240, *, starting_tools: Optional[bool] = None,
                 model: Optional[Tuple[str, str]] = None,
                 reasoning_effort: Optional[str] = None) -> None:
        from motet.core.workers.command_invoker import new_global_invoker

        from tests.evaluation.memory.layer1 import World, embedding_endpoint

        self.agent_id = agent_id
        self.timeout_seconds = timeout_seconds
        # None leaves the turn to the stack's setting; True/False sets memory_tools_starting for the turn.
        self.starting_tools = starting_tools
        # None leaves the turn on the agent's model; (provider, name) sets the turn's model.
        self.model = model
        # None leaves the effort to the agent; a level sets the turn's reasoning_effort.
        self.reasoning_effort = reasoning_effort
        self.invoker = new_global_invoker
        self.invoker.initialize()
        self.world = World(embedding_endpoint())

    def turn(self, *, tenant_id: str, project_id: str, principal_id: str, conversation_id: str, text: str,
             context: Optional[str] = None) -> TurnOutcome:
        from motet.core.commands.command_data_classes import AgentTurnData
        from motet.core.orchestration.turn.agent_turn import agent_turn

        messages = ([{"role": "assistant", "content": context}] if context else []) + [
            {"role": "user", "content": text}]
        cmd = agent_turn(
            task_id=f"memeval-{uuid.uuid4().hex[:12]}",
            data=AgentTurnData(agent_id=self.agent_id, messages=messages, overrides=self._turn_overrides()),
            conversation_id=conversation_id, timeout_seconds=self.timeout_seconds,
            tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
        )
        if self.starting_tools is not None:
            # The memory policy is Motet's stamp on the turn's metadata, as the chat route writes it.
            cmd.distributed_context.metadata["memory_tools_starting"] = self.starting_tools
        t0 = time.perf_counter()
        try:
            result = self.invoker.execute_command(cmd)
        except Exception as exc:  # noqa: BLE001 - a failed turn is a failed step, reported
            return TurnOutcome(error=f"{type(exc).__name__}: {exc}", seconds=time.perf_counter() - t0)
        return parse_turn_result(result, time.perf_counter() - t0)

    def _turn_overrides(self) -> Optional[Dict[str, Any]]:
        overrides: Dict[str, Any] = {}
        if self.model is not None:
            overrides["model_provider"], overrides["model_name"] = self.model
        if self.reasoning_effort is not None:
            overrides["reasoning_effort"] = self.reasoning_effort
        return overrides or None

    def fact_present(self, *, tenant_id: str, project_id: str, principal_id: str, text: str) -> bool:
        """Whether the person holds a current fact that is ``text``, by forget-by-description's own bar.

        A fact counts when its cosine similarity to ``text`` clears the text model's
        ``forget_min_similarity`` or its keyword coverage clears ``FORGET_MIN_KEYWORD_COVERAGE``: the
        bar at which forget-by-description treats a stored fact as the one described.
        """
        from motet.core.memory.constants import FORGET_MIN_KEYWORD_COVERAGE
        from motet.core.memory.floors import floors

        ctx = self.world.context(tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
                                 conversation_id="memeval-probe")
        floor = floors().forget_min_similarity
        for item in self.world.manager.hybrid_retrieve(text, limit=5, min_similarity=0.0, motet_context=ctx,
                                                       current_only=True, with_project_facts=False):
            if item.principal_id != principal_id:
                continue
            signals = (item.metadata or {}).get("recall_signals") or {}
            if float(signals.get("similarity") or 0.0) >= floor \
                    or float(signals.get("keyword") or 0.0) >= FORGET_MIN_KEYWORD_COVERAGE:
                return True
        return False

    def dont_remember(self, *, tenant_id: str, project_id: str, principal_id: str, conversation_id: str) -> None:
        """Mark a chat "don't remember this chat" before its first turn, as Chat Explorer's switch does."""
        from motet.core.conversations.ownership import authorize_conversation_access_sync
        from motet.core.conversations.registry import set_memory_extraction_sync

        authorize_conversation_access_sync(project_id=project_id, tenant_id=tenant_id, principal_id=principal_id,
                                           conversation_id=conversation_id, bind_if_unclaimed=True)
        set_memory_extraction_sync(project_id, tenant_id, principal_id, conversation_id, False, create=True,
                                   agent_id=self.agent_id, surface_id="memeval")

    def seed_facts(self, *, tenant_id: str, project_id: str, principal_id: str, step: Step) -> int:
        """A ``facts`` step: the generated facts stored for the principal with no model call."""
        from tests.evaluation.memory.layer1 import Surfaces

        ctx = self.world.context(tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
                                 conversation_id=f"memeval-seed-{uuid.uuid4().hex[:6]}")
        return len(Surfaces.store_facts(self.world, ctx, step.facts or "", step.count or 0, step.seed))

    def seed_fact(self, *, tenant_id: str, project_id: str, principal_id: str, text: str) -> str:
        from tests.evaluation.memory.layer1 import Surfaces

        ctx = self.world.context(tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
                                 conversation_id=f"memeval-seed-{uuid.uuid4().hex[:6]}")
        return Surfaces.remember(ctx, text)

    def explicit_pins(self, *, tenant_id: str, project_id: str, principal_id: str) -> int:
        """How many current facts the principal pinned explicitly (asked to keep in mind)."""
        ctx = self.world.context(tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
                                 conversation_id="memeval-pins")
        store = self.world.manager._scoped_kv_store(ctx)
        return sum(1 for row in store.pinned_facts(principal_id, limit=500)
                   if row.principal_id == principal_id and row.fact is not None and row.fact.pinned_explicitly)

    def forget_principal(self, *, tenant_id: str, project_id: str, principal_id: str) -> int:
        """Forget every long-term fact a principal holds in a project. Returns rows deleted."""
        ctx = self.world.context(tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
                                 conversation_id="memeval-cleanup")
        store = self.world.manager._scoped_kv_store(ctx)
        ids = [row.id for row in store.principal_facts(principal_id, limit=2000)]
        if not ids:
            return 0
        return int(self.world.manager.forget(memory_ids=ids, motet_context=ctx).get("deleted") or 0)


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------


def run_scenario(
    suite: Suite, scenario: Scenario, transport: Any, *, run_tag: str, index: int,
    tenants: Dict[str, str], projects: Dict[str, str], settle_seconds: float, extract_settle_seconds: float = 8.0,
    run: int = 1,
) -> Dict[str, Any]:
    # Each run of a scenario has its own people and conversations: a repeat that continued run 1's
    # conversation saw its turns and the tools it found, and took fewer calls than a first run.
    scope_tag = f"{run_tag}-{index:02d}" + (f"-r{run}" if run > 1 else "")

    def ids(step: Optional[Step]) -> Tuple[str, str, str]:
        t, p, person = suite.scope(step) if step else (suite.defaults.tenant, suite.defaults.project, suite.defaults.person)
        return tenants[t], projects[p], f"memeval-{scope_tag}-{person}"

    touched = set()
    if scenario.background:
        tenant_id, project_id, principal_id = ids(None)
        touched.add((tenant_id, project_id, principal_id))
        for text in suite.background.values():
            transport.seed_fact(tenant_id=tenant_id, project_id=project_id, principal_id=principal_id, text=text)
    steps = []
    turns = dict(turn_steps(scenario))
    fact_text = {step.remember: step.fact for step in scenario.steps if step.remember and step.fact}
    for step_index, step in enumerate(scenario.steps, start=1):
        if step.kind == "facts":
            tenant_id, project_id, principal_id = ids(step)
            touched.add((tenant_id, project_id, principal_id))
            transport.seed_facts(tenant_id=tenant_id, project_id=project_id, principal_id=principal_id, step=step)
            continue
        if step_index not in turns:
            continue
        tenant_id, project_id, principal_id = ids(step)
        touched.add((tenant_id, project_id, principal_id))
        text = {"ask": step.ask, "turn": step.turn}.get(step.kind, step.say)
        conversation_id = f"memeval-{scope_tag}-{scenario.id}-{step.conv}"
        if step.kind in ("turn", "exchange") and not step.remember_chat:
            transport.dont_remember(tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
                                    conversation_id=conversation_id)
        wanted = pins_wanted(step)
        scope = {"tenant_id": tenant_id, "project_id": project_id, "principal_id": principal_id}
        pins_before = transport.explicit_pins(**scope) if wanted else 0
        outcome = transport.turn(
            conversation_id=conversation_id, text=text or "", **scope,
            **({"context": step.context} if step.kind == "turn" and step.context else {}),
        )
        if step.kind in ("remember", "forget", "exchange") and settle_seconds:
            # let core.memory_vector_index (a fact, or the turn's exchange row) land before the next question
            time.sleep(settle_seconds)
        asks_pin = bool(wanted) and not outcome.error

        def pins_rose() -> bool:
            return transport.explicit_pins(**scope) - pins_before >= wanted

        # The store tool pinned it during the turn: the pin is there before extraction could run.
        tool_pinned = asks_pin and outcome.called(MEMORY_STORE) and pins_rose()
        if extract_settle_seconds and (step.kind == "turn" or (asks_pin and not tool_pinned)):
            # Background extraction: one model call, then indexing; it pins what the person asked to keep in mind.
            time.sleep(extract_settle_seconds)
        if asks_pin:
            outcome.pinned = "tool" if tool_pinned else "extraction" if pins_rose() else "none"
        probe = outcome_texts(step, fact_text) if not outcome.error and step.explicit else []
        if probe and hasattr(transport, "fact_present"):
            # The outcome, not the tool: the fact stored (remember) or gone (forget), by the tool during the turn
            # or by background extraction after it.
            def done() -> bool:
                present = [transport.fact_present(text=t, **scope) for t in probe]
                return all(present) if step.kind == "remember" else not any(present)

            tool = MEMORY_STORE if step.kind == "remember" else MEMORY_FORGET
            if done():
                by = "tool" if outcome.called(tool) else "extraction"
            else:
                if extract_settle_seconds and not asks_pin:
                    time.sleep(extract_settle_seconds)
                by = "extraction" if done() else "none"
            if step.kind == "remember":
                outcome.stored = by
            else:
                outcome.forgotten = by
        problems = check_turn(step, outcome)
        steps.append({"index": step_index, "kind": step.kind, "text": text, "passed": not problems,
                      "problems": problems, "unstated": step.kind == "ask" and scenario.category == "extraction",
                      "pins_wanted": wanted, **asdict(outcome)})
    cleaned = sum(transport.forget_principal(tenant_id=t, project_id=p, principal_id=pr) for t, p, pr in touched)
    return {
        "passed": all(s["passed"] for s in steps),
        "category": scenario.category,
        "target": scenario.target.model_dump(exclude_none=True) if scenario.target else None,
        "failures": [f"step {s['index']}: {p}" for s in steps for p in s["problems"]],
        "steps": steps,
        "facts_cleaned": cleaned,
    }


def _share(group: List[Dict[str, Any]], check: Any) -> Optional[float]:
    return round(sum(1 for s in group if check(s)) / len(group), 3) if group else None


def summarize_live(cases: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    steps = [s for c in cases.values() for s in c["steps"]]
    search_asks = [s for c in cases.values() if c["category"] == "conversation_search" for s in c["steps"]
                   if s["kind"] == "ask"]
    calls = sum(s["model_calls"] or 0 for s in steps)
    costs = [s["cost_usd"] for s in steps if s["cost_usd"] is not None]

    def rate(kind: str, check) -> Optional[float]:
        group = [s for s in steps if s["kind"] == kind]
        return round(sum(1 for s in group if check(s)) / len(group), 3) if group else None

    return {
        "scenarios_total": len(cases),
        "scenarios_passed": sum(1 for c in cases.values() if c["passed"]),
        "turns": len(steps),
        "model_calls": calls,
        "cost_usd": round(sum(costs), 4),
        "unpriced_turns": sum(1 for s in steps if s["cost_usd"] is None),
        "store_tool_rate": rate("remember", lambda s: (MEMORY_STORE, "success") in [tuple(t) for t in s["tools"]]),
        "forget_tool_rate": rate("forget", lambda s: (MEMORY_FORGET, "success") in [tuple(t) for t in s["tools"]]),
        # Outcomes: remember steps whose fact ended stored, forget steps whose fact ended gone, by either path,
        # and the share of those the background extraction carried out (the tool did the rest).
        "stored_rate": _share([s for s in steps if s.get("stored")], lambda s: s["stored"] in ("tool", "extraction")),
        "stored_by_extraction_rate": _share([s for s in steps if s.get("stored") in ("tool", "extraction")],
                                            lambda s: s["stored"] == "extraction"),
        "forgotten_rate": _share([s for s in steps if s.get("forgotten")],
                                 lambda s: s["forgotten"] in ("tool", "extraction")),
        "forgotten_by_extraction_rate": _share([s for s in steps if s.get("forgotten") in ("tool", "extraction")],
                                               lambda s: s["forgotten"] == "extraction"),
        "ask_pass_rate": rate("ask", lambda s: s["passed"]),
        # Questions whose facts were only said in passing (extraction scenarios): what phase 2 adds.
        "ask_pass_rate_unstated": (round(sum(1 for s in steps if s.get("unstated") and s["passed"])
                                         / sum(1 for s in steps if s.get("unstated")), 3)
                                   if any(s.get("unstated") for s in steps) else None),
        "ask_single_call_rate": rate("ask", lambda s: (s["model_calls"] or 0) <= 1),
        # "Keep in mind …" steps (a pinned remember, a turn expecting pins) that ended with the explicit pin, and
        # the share of those the store tool pinned during the turn (the rest: background extraction).
        "pin_rate": _share([s for s in steps if s.get("pins_wanted")],
                           lambda s: s.get("pinned") in ("tool", "extraction")),
        "pin_by_tool_rate": _share([s for s in steps if s.get("pinned") in ("tool", "extraction")],
                                   lambda s: s.get("pinned") == "tool"),
        # Turns that called core.memory_store though nothing asked for memory: asks and turns said in passing.
        "store_tool_unasked_rate": _share(
            [s for s in steps if s["kind"] in ("ask", "turn") and not s.get("pins_wanted")],
            lambda s: (MEMORY_STORE, "success") in [tuple(t) for t in s["tools"]]),
        # Questions about what was said in another chat: did the agent search its conversations?
        "search_tool_rate": (round(sum(1 for s in search_asks if (CONVERSATION_SEARCH, "success")
                                       in [tuple(t) for t in s["tools"]]) / len(search_asks), 3)
                             if search_asks else None),
        "search_ask_pass_rate": (round(sum(1 for s in search_asks if s["passed"]) / len(search_asks), 3)
                                 if search_asks else None),
        # Memory at scale (category scale): per scenario, the questions' pass rate, model calls, and the share
        # that called core.memory_recall (broad questions: did the agent look further than the injected block?).
        "scale": scale_metrics(cases),
    }


def scale_metrics(cases: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for case_id, case in cases.items():
        if case["category"] != "scale":
            continue
        asks = [s for s in case["steps"] if s["kind"] == "ask"]
        if not asks:
            continue
        name = case_id.split("#")[0]
        group = out.setdefault(name, {"asks": 0, "passed": 0, "model_calls": 0, "memory_recall_called": 0})
        group["asks"] += len(asks)
        group["passed"] += sum(1 for s in asks if s["passed"])
        group["model_calls"] += sum(s["model_calls"] or 0 for s in asks)
        group["memory_recall_called"] += sum(1 for s in asks if any(t[0] == "core.memory_recall" for t in s["tools"]))
    for group in out.values():
        group["pass_rate"] = round(group["passed"] / group["asks"], 3)
        group["model_calls_mean"] = round(group["model_calls"] / group["asks"], 2)
        group["memory_recall_rate"] = round(group["memory_recall_called"] / group["asks"], 3)
    return out


MEMORY_TOOLS = (MEMORY_STORE, "core.memory_recall", MEMORY_FORGET, CONVERSATION_SEARCH)


def compare_runs(on: Dict[str, Any], off: Dict[str, Any]) -> str:
    """Two layer 2 reports side by side (``--starting-tools on`` and ``off``): what starting tools cost.

    The rates, then per step kind the mean model calls and the share of
    turns that called a memory tool, then the turns whose model calls or
    result differ between the runs.
    """
    rows = [[name, fmt(on["metrics"].get(name), 3), fmt(off["metrics"].get(name), 3)]
            for name in ("scenarios_passed", "ask_pass_rate", "ask_pass_rate_unstated", "ask_single_call_rate",
                         "store_tool_rate", "forget_tool_rate", "search_tool_rate", "model_calls", "cost_usd")]

    def steps(report: Dict[str, Any]) -> Dict[Tuple[str, int], Dict[str, Any]]:
        return {(case_id.split("#")[0], s["index"]): s for case_id, case in report["cases"].items() for s in case["steps"]}

    on_steps, off_steps = steps(on), steps(off)
    kinds = sorted({s["kind"] for s in [*on_steps.values(), *off_steps.values()]})

    def per_kind(group: Dict[Tuple[str, int], Dict[str, Any]], kind: str) -> Tuple[Optional[float], Optional[float]]:
        chosen = [s for s in group.values() if s["kind"] == kind]
        if not chosen:
            return None, None
        calls = sum(s["model_calls"] or 0 for s in chosen) / len(chosen)
        memory = sum(1 for s in chosen if any(t[0] in MEMORY_TOOLS for t in s["tools"])) / len(chosen)
        return round(calls, 2), round(memory, 3)

    kind_rows = []
    for kind in kinds:
        on_calls, on_mem = per_kind(on_steps, kind)
        off_calls, off_mem = per_kind(off_steps, kind)
        kind_rows.append([kind, fmt(on_calls, 2), fmt(off_calls, 2), fmt(on_mem, 3), fmt(off_mem, 3)])
    changed = []
    for key in sorted(set(on_steps) & set(off_steps)):
        a, b = on_steps[key], off_steps[key]
        if (a["model_calls"], a["passed"]) != (b["model_calls"], b["passed"]):
            changed.append([f"{key[0]} step {key[1]}", a["kind"], f"{a['model_calls']} {'pass' if a['passed'] else 'FAIL'}",
                            f"{b['model_calls']} {'pass' if b['passed'] else 'FAIL'}"])
    out = [markdown_table(["metric", "starting tools on", "off"], rows), "",
           markdown_table(["step kind", "model calls on", "off", "memory tool called on", "off"], kind_rows), ""]
    if changed:
        out += [markdown_table(["turn", "kind", "on (calls, result)", "off"], changed)]
    return "\n".join(out)


def _pairs(values: Optional[Sequence[str]], default: Dict[str, str]) -> Dict[str, str]:
    mapping = dict(default)
    for value in values or []:
        symbol, _, real = value.partition("=")
        if not real:
            raise SystemExit(f"expected SYMBOL=ID, got {value!r}")
        mapping[symbol] = real
    return mapping


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Memory evaluation, layer 2 (real agent turns)")
    parser.add_argument("--tenant", action="append", help="SYMBOL=TENANT_ID (default acme=acme)")
    parser.add_argument("--project", action="append", help="SYMBOL=PROJECT_ID (default default=default)")
    parser.add_argument("--agent", default="core.default")
    parser.add_argument("--scenario", action="append", help="Run only this scenario id (repeatable)")
    parser.add_argument("--sample", type=int, help="Run this many scenarios, one per category first")
    parser.add_argument("--runs", type=int, default=1, help="Repeat each scenario (variance)")
    parser.add_argument("--settle", type=float, default=2.0, help="Seconds to wait after a remember/forget turn")
    parser.add_argument("--extract-settle", type=float, default=8.0,
                        help="Seconds to wait after a turn step for background extraction to land")
    parser.add_argument("--dry-run", action="store_true", help="Print the plan and cost estimate only")
    parser.add_argument("--starting-tools", choices=("on", "off"), default=None,
                        help="Put core.memory_store and core.memory_recall in every turn's tools (on) or only on "
                             "memory intent (off); default: the stack's MOTET_MEMORY_TOOLS_STARTING")
    parser.add_argument("--model", type=_model_arg, default=None, metavar="PROVIDER:NAME",
                        help="Run every turn on this model (e.g. openai:gpt-6-luna); default: the agent's model")
    parser.add_argument("--reasoning-effort", choices=("none", "low", "medium", "high"), default=None,
                        help="Every turn's reasoning effort; default: the agent's setting")
    parser.add_argument("--report", type=Path, default=LATEST_PATH)
    parser.add_argument("--compare", nargs=2, type=Path, metavar=("ON_REPORT", "OFF_REPORT"),
                        help="Print two reports side by side (a --starting-tools on run and an off run) and exit")
    args = parser.parse_args(argv)
    if args.compare:
        on_report, off_report = (json.loads(path.read_text()) for path in args.compare)
        print(compare_runs(on_report, off_report))
        return 0

    suite = load_scenarios()
    tenants = _pairs(args.tenant, {"acme": "acme"})
    projects = _pairs(args.project, {"default": "default"})
    rows = plan(suite, tenants=tenants, projects=projects, only=args.scenario, sample=args.sample)
    est = estimate(rows, args.runs, args.model)
    print(render_plan(rows, est, args.runs))
    live = os.environ.get(LIVE_FLAG) == "1"
    if args.dry_run or not live:
        if not args.dry_run:
            print(f"\nNo model calls made: set {LIVE_FLAG}=1 to run these turns (they spend money).")
        return 0

    transport = InvokerTransport(args.agent, starting_tools=None if args.starting_tools is None
                                 else args.starting_tools == "on",
                                 model=args.model, reasoning_effort=args.reasoning_effort)
    run_tag = uuid.uuid4().hex[:6]
    cases: Dict[str, Dict[str, Any]] = {}
    for index, row in enumerate(rows):
        if row["skip"]:
            continue
        for run in range(args.runs):
            key = row["scenario"].id if args.runs == 1 else f"{row['scenario'].id}#{run + 1}"
            cases[key] = run_scenario(suite, row["scenario"], transport, run_tag=run_tag, index=index, run=run + 1,
                                      tenants=tenants, projects=projects, settle_seconds=args.settle,
                                      extract_settle_seconds=args.extract_settle)
            print(f"{key}: {'pass' if cases[key]['passed'] else 'FAIL'} {'; '.join(cases[key]['failures'])[:200]}")
    metrics = summarize_live(cases)
    report = {**run_identity(), "layer": 2, "agent": args.agent, "tenants": tenants, "projects": projects,
              "starting_tools": args.starting_tools or "stack",
              "model": ":".join(args.model) if args.model else "agent",
              "reasoning_effort": args.reasoning_effort or "agent", "run_tag": run_tag, "estimate": est, "metrics": metrics, "cases": cases}
    write_report(args.report, report)
    print()
    print(markdown_table(["metric", "value"], [[k, fmt(v, 3)] for k, v in metrics.items() if k != "scale"]))
    if metrics["scale"]:
        print()
        print(markdown_table(["scale scenario", "asks", "pass rate", "model calls / ask", "core.memory_recall rate"],
                             [[name, g["asks"], fmt(g["pass_rate"], 3), fmt(g["model_calls_mean"]),
                               fmt(g["memory_recall_rate"], 3)] for name, g in metrics["scale"].items()]))
    print(f"\nmodel calls: {metrics['model_calls']}; cost: ${metrics['cost_usd']:.4f}"
          f" ({metrics['unpriced_turns']} unpriced turns); report: {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
