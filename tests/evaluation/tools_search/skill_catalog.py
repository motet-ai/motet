"""
Motet - Tool search evaluation: the skill catalog cut-off (model calls)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    How many skills a discovery-mode agent should list in its prompt before
    it finds them through ``core.tools_search`` instead
    (``Config.skill_catalog_max_listed``). For each catalog size, each
    question is put to a model two ways, and the model answers which skill
    it would activate (or none):

    - **catalog**: the prompt holds the real skill catalog
      (``build_skill_catalog_for_turn``) of that many skills: the
      question's own skill plus others drawn from a seeded shuffle of
      ``skills.py``, listed by name as a turn lists them;
    - **search**: the prompt holds the one-line note that replaces the
      catalog past the cut-off, and the observation ``core.tools_search``
      returns for the question (layer 1's index, the skill group held to the
      same skills), with tool and skill names and descriptions.

    Questions are the suite's ``skill`` and ``mixed`` queries (the right
    answer is their skill) and a fixed sample of tool-only queries (the
    right answer is no skill; a skill there is a false activation). The
    report gives each arm's accuracy, false activations and prompt tokens
    per size and model, and the largest size at which the catalog is still
    at least as accurate as search.

Dependencies:
    - tests.evaluation.tools_search.layer1: World (the published index, for --collect), load_suite
    - tests.evaluation.tools_search.skills: the skills and their records
    - tests.evaluation.memory.models: DirectModel (adapter calls with cost)
    - motet.core.skills.assembly: build_skill_catalog_for_turn (the catalog and the note)

Usage:
    # 1. The search arm's observations, on the Docker test stack with the embedding server (no model calls)
    docker-compose -f tests/docker-compose.test.yml run --rm --no-deps -e MOTET_VAULT_DATABASE_URL= \\
        test-runner python -m tests.evaluation.tools_search.skill_catalog --collect
    # 2. The model calls, where the provider SDKs and keys are (they spend money)
    MOTET_TOOL_EVAL_LIVE=1 python -m tests.evaluation.tools_search.skill_catalog
    ... python -m tests.evaluation.tools_search.skill_catalog --model anthropic:claude-haiku-5-5 --size 20 --size 80
    ... python -m tests.evaluation.tools_search.skill_catalog --arm search --model openai:gpt-4o-mini --skill-floor 0.8

Notes:
    - Without ``MOTET_TOOL_EVAL_LIVE=1`` it prints the planned calls and
      makes none.
    - The search arm assumes the model searched with the question's text;
      it measures choosing from what search returns, not writing the query.
      Search also costs a tool round trip the catalog does not; the report
      gives both arms' prompt tokens, not latency.
    - The collect stores each question's ranked tool and skill hits, not the
      assembled answer, so one collect serves any ``--skill-floor``;
      ``--arm search`` runs the search arm alone.
    - The two steps meet in ``results/skill-catalog-observations.json``:
      the test runner image has no provider SDKs, and the embedding server
      is not reachable from the host. A collect covers every size in
      ``SIZES``.
    - The report is ``results/skill-catalog-latest.json`` (not committed);
      the chosen number and the run behind it are in this folder's README.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tests.evaluation.common import fmt, markdown_table, run_identity, write_report
from tests.evaluation.memory.layer1 import EmbeddingUnavailable, check_embedding_server, embedding_endpoint
from tests.evaluation.tools_search.catalog import descriptors
from tests.evaluation.tools_search.layer1 import Query, World, assemble, load_suite
from tests.evaluation.tools_search.skills import skill_descriptors, skill_records

HERE = Path(__file__).resolve().parent
LATEST_PATH = HERE / "results" / "skill-catalog-latest.json"
OBSERVATIONS_PATH = HERE / "results" / "skill-catalog-observations.json"
LIVE_FLAG = "MOTET_TOOL_EVAL_LIVE"
SIZES = (10, 20, 40, 80, 129)
DEFAULT_MODELS = ("anthropic:claude-haiku-5-5", "openai:gpt-4o-mini")
SEED = 20261026
# Every this-many tool-only query is a negative (no skill is the right answer).
NEGATIVE_STRIDE = 4
ARMS = ("catalog", "search")

INSTRUCTION = (
    "You are Motet's agent. Before doing anything else, decide whether to load an Agent Skill for the user's "
    "request with core.activate_skill. Reply with JSON only: {\"skill\": \"<name>\"} naming the one skill you "
    "would activate, or {\"skill\": null} when no available skill fits (a tool or a plain answer would do)."
)
CONTRACT_SCHEMA = {"type": "object", "properties": {"skill": {"type": ["string", "null"]}}, "required": ["skill"],
                   "additionalProperties": False}


def questions(suite_queries: Sequence[Query]) -> List[Query]:
    """The skill and mixed queries, then every ``NEGATIVE_STRIDE``-th tool-only query."""
    with_skill = [q for q in suite_queries if q.expect_skill]
    tool_only = [q for q in suite_queries if not q.expect_skill]
    return with_skill + tool_only[::NEGATIVE_STRIDE]


def catalog_subset(names: Sequence[str], wanted: Sequence[str], size: int) -> List[str]:
    """``size`` skill names holding ``wanted``'s first and others from a seeded shuffle, sorted as a turn lists them."""
    others = [n for n in names if n not in wanted]
    random.Random(SEED).shuffle(others)
    picked = list(wanted[:1]) + others[: max(0, size - min(1, len(wanted)))]
    return sorted(picked[:size])


def _turn(records_by_name: Dict[str, Any], names: Sequence[str], *, listed: bool) -> Any:
    from motet.core.skills.turn_skills import TurnSkills

    return TurnSkills(skills=tuple(records_by_name[n] for n in names), catalog_listed=listed)


def catalog_prompt(records_by_name: Dict[str, Any], names: Sequence[str]) -> str:
    """The system prompt of the catalog arm: the instruction and the real catalog of ``names``."""
    from motet.core.skills.assembly import build_skill_catalog_for_turn

    [message], _ = build_skill_catalog_for_turn(_turn(records_by_name, names, listed=True))
    return f"{INSTRUCTION}\n\n{message.content}"


def search_prompt(records_by_name: Dict[str, Any], names: Sequence[str], observation: Sequence[Dict[str, Any]],
                  tool_text: Dict[str, str]) -> str:
    """The system prompt of the search arm: the instruction, the note, and what the search returned."""
    from motet.core.skills.assembly import build_skill_catalog_for_turn

    [note], _ = build_skill_catalog_for_turn(_turn(records_by_name, names, listed=False))
    from motet.core.tools.builtin.tools_search import skill_result

    shown = [skill_result(records_by_name[item["name"]]) if item["type"] == "skill"
             else {"name": item["name"], "type": "tool", "description": tool_text.get(item["name"], "")}
             for item in observation]
    return (f"{INSTRUCTION}\n\n{note.content}\n\nYou searched core.tools_search with the user's request; "
            f"it returned:\n{json.dumps(shown, ensure_ascii=False)}")


def parse_pick(content: str) -> Tuple[Optional[str], bool]:
    """The skill name the model picked (None for none) and whether the answer parsed.

    A skill id (``vendor.pdf``) counts as its name, as ``core.activate_skill`` resolves either. An answer
    wrapped twice (``{"skill": "{\\"skill\\": \\"pdf\\"}"}``, which Haiku gives now and then) is read through.
    """
    from motet.core.skills.turn_skills import skill_name_of

    try:
        value = json.loads(content or "").get("skill")
        if isinstance(value, str) and value.strip().startswith("{"):
            value = json.loads(value).get("skill")
    except (ValueError, AttributeError):
        return None, False
    picked = str(value).strip() if value is not None else ""
    return (skill_name_of(picked) if picked else None), True


def score(query: Query, picked: Optional[str], parsed: bool, listed: Sequence[str]) -> Dict[str, Any]:
    """One answer against the question. Only a ``listed`` skill name activates anything: a tool name in the
    ``skill`` field (a model naming the tool it would call) is ``core.activate_skill``'s refusal, so no skill."""
    expected = list(query.expect_skill)
    activated = picked if picked in set(listed) else None
    correct = parsed and ((activated in expected) if expected else activated is None)
    return {"picked": picked, "parsed": parsed, "correct": correct, "named_other": picked is not None and not activated,
            "false_activation": parsed and not expected and activated is not None}


def summarize(cases: Sequence[Dict[str, Any]], calls: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    positives = [c for c in cases if c["expected"]]
    negatives = [c for c in cases if not c["expected"]]
    tokens = [int(c["prompt_tokens"]) for c in calls if c.get("prompt_tokens")]
    costs = [float(c["cost_usd"]) for c in calls if c.get("cost_usd") is not None]

    def share(items: Sequence[Dict[str, Any]], key: str) -> Optional[float]:
        return round(sum(1 for c in items if c[key]) / len(items), 4) if items else None

    return {"questions": len(cases), "skill_accuracy": share(positives, "correct"),
            "no_skill_accuracy": share(negatives, "correct"), "false_activations": share(negatives, "false_activation"),
            "accuracy": share(cases, "correct"), "unparsed": sum(1 for c in cases if not c["parsed"]),
            "named_other": share(cases, "named_other"),
            "prompt_tokens_mean": round(sum(tokens) / len(tokens)) if tokens else None,
            "spent_usd": round(sum(costs), 4) if costs else None}


def cut_off(rows: Dict[int, Dict[str, Dict[str, Any]]]) -> Optional[int]:
    """The largest size up to which the catalog is at least as accurate as search (None when it never is, or when
    a run left an arm out)."""
    best: Optional[int] = None
    for size in sorted(rows):
        catalog = (rows[size].get("catalog") or {}).get("accuracy")
        search = (rows[size].get("search") or {}).get("accuracy")
        if catalog is None or search is None or catalog < search:
            break
        best = size
    return best


def collect_observations(world: World, asked: Sequence[Query], sizes: Sequence[int]) -> Dict[str, Any]:
    """The tool and skill hits ``core.tools_search`` assembles, for each question at each size, keyed
    ``size:query_id``; the model step assembles them at its skill floor."""
    names = [rec.name for rec in skill_records()]
    out: Dict[str, Any] = {}
    for size in sizes:
        for query in asked:
            tools, skills = world.ranked(query.query, hybrid=True,
                                         visible=catalog_subset(names, query.expect_skill, size))
            out[f"{size}:{query.id}"] = {"tools": tools, "skills": skills}
    return out


def run_model(label: str, observations: Dict[str, Any], asked: Sequence[Query], sizes: Sequence[int], *,
              arms: Sequence[str] = ARMS, skill_floor: Optional[float] = None) -> Dict[str, Any]:
    from motet.core.types import Message, OutputContract
    from tests.evaluation.memory.models import DirectModel

    provider, name = label.split(":", 1)
    model = DirectModel(provider, name, effort=None, max_tokens=200)
    contract = OutputContract(format="json", json_schema=CONTRACT_SCHEMA, strict=True)
    records = {rec.name: rec for rec in skill_records()}
    names = list(records)
    tool_text = {d["name"]: d["description"] for d in descriptors()}
    by_size: Dict[int, Dict[str, Dict[str, Any]]] = {}
    cases: Dict[str, Any] = {}
    for size in sizes:
        by_size[size] = {}
        for arm in arms:
            arm_cases: List[Dict[str, Any]] = []
            first_call = len(model.calls)
            for query in asked:
                subset = catalog_subset(names, query.expect_skill, size)
                if arm == "catalog":
                    system = catalog_prompt(records, subset)
                else:
                    hits = observations[f"{size}:{query.id}"]
                    observation = assemble(hits["tools"], hits["skills"], skill_floor=skill_floor)
                    system = search_prompt(records, subset, observation, tool_text)
                content, _finish, _cost = model([Message(role="system", content=system),
                                                 Message(role="user", content=query.query)], contract)
                case = {"id": query.id, "expected": list(query.expect_skill), "answer": content,
                        **score(query, *parse_pick(content), subset)}
                call = model.calls[-1]
                print(f"{label} {size} {arm} {query.id}: {case['picked']} ({'ok' if case['correct'] else 'wrong'}, "
                      f"{call.get('latency_ms', 0):.0f} ms{', ' + str(call['error'])[:120] if call.get('error') else ''})",
                      file=sys.stderr, flush=True)
                arm_cases.append(case)
                cases[f"{size}:{arm}:{query.id}"] = case
            by_size[size][arm] = summarize(arm_cases, model.calls[first_call:])
            print(f"{label} size {size} {arm}: {json.dumps(by_size[size][arm])}", file=sys.stderr)
    return {"model": label, "sizes": by_size, "cut_off": cut_off(by_size), "cases": cases}


def render(runs: Sequence[Dict[str, Any]]) -> str:
    out: List[str] = []
    for run in runs:
        rows = []
        for size, arms in sorted(run["sizes"].items()):
            for arm, m in arms.items():
                rows.append([size, arm, fmt(m["accuracy"]), fmt(m["skill_accuracy"]), fmt(m["false_activations"]),
                             m["unparsed"], fmt(m["prompt_tokens_mean"]), fmt(m["spent_usd"], 4)])
        out += [f"{run['model']}: catalog at least as accurate as search up to {run['cut_off']} skills", "",
                markdown_table(["size", "arm", "accuracy", "skill accuracy", "false activations", "unparsed",
                                "prompt tokens", "spent $"], rows), ""]
    return "\n".join(out)


def collect(path: Path, asked: Sequence[Query]) -> int:
    """Publish the index, write every question's search observation at every size, and drop the index."""
    try:
        endpoint = embedding_endpoint()
        check_embedding_server(endpoint)
    except EmbeddingUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 2
    world = World(endpoint, uuid.uuid4().hex[:8])
    try:
        world.publish(descriptors())
        world.publish_skills(skill_descriptors())
        observations = collect_observations(world, asked, SIZES)
    finally:
        world.cleanup()
    write_report(path, {**run_identity(), "embedding_model": world.model, "sizes": list(SIZES),
                        "observations": observations})
    print(f"{len(observations)} observations written: {path}")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Tool search evaluation: the skill catalog cut-off (model calls)")
    parser.add_argument("--model", action="append", help="provider:model (repeatable); default: the candidates")
    parser.add_argument("--size", action="append", type=int, help="catalog size (repeatable); default: SIZES")
    parser.add_argument("--arm", action="append", choices=ARMS, help="run this arm only (repeatable); default: both")
    parser.add_argument("--skill-floor", type=float, default=None,
                        help="the search arm's skill floor (default: the runtime's GROUP_SCORE_FLOOR_RATIO)")
    parser.add_argument("--report", type=Path, default=LATEST_PATH, help="where to write the JSON report")
    parser.add_argument("--collect", action="store_true",
                        help="publish the index and write the search observations (Docker test stack); no model calls")
    parser.add_argument("--observations", type=Path, default=OBSERVATIONS_PATH, help="the search observations file")
    args = parser.parse_args(argv)
    asked = questions(load_suite().queries)
    if args.collect:
        return collect(args.observations, asked)
    models = args.model or list(DEFAULT_MODELS)
    sizes = sorted(set(args.size or SIZES))
    arms = args.arm or list(ARMS)
    planned = len(models) * len(sizes) * len(arms) * len(asked)
    print(f"{len(asked)} questions x {len(sizes)} sizes x {len(arms)} arms x {len(models)} models = {planned} calls")
    if not args.observations.exists():
        print(f"no search observations at {args.observations}: run --collect on the Docker test stack first",
              file=sys.stderr)
        return 2
    if os.environ.get(LIVE_FLAG) != "1":
        print(f"No model calls made: set {LIVE_FLAG}=1 to run them (they spend money).")
        return 0
    observations = json.loads(args.observations.read_text(encoding="utf-8"))["observations"]
    runs: List[Dict[str, Any]] = []
    for label in models:
        try:
            runs.append(run_model(label, observations, asked, sizes, arms=arms, skill_floor=args.skill_floor))
        except Exception as exc:  # noqa: BLE001 - one model failing does not stop the others
            print(f"{label}: {type(exc).__name__}: {exc}", file=sys.stderr)
    write_report(args.report, {**run_identity(), "kind": "skill_catalog_cut_off", "sizes": sizes, "arms": arms,
                               "skill_floor": args.skill_floor,
                               "questions": [q.id for q in asked], "runs": runs})
    print(render(runs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
