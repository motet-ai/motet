"""
Motet - Memory evaluation harness (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Checks the parts of the memory evaluation that need no stack: the
    scenario file and its validation, layer 1 scoring (recall@K, precision,
    isolation, replies returned, abstention, forget, background extraction
    turns), the cassette of recorded extraction answers, the baseline diff, and
    layer 2's turn parsing, turn checks, plan, cost estimate and live-call
    gate, and the memory-at-scale pieces (the generated person, facts steps,
    broad-question precision, ``answer.all``, layer 2's scale metrics, the
    scale measurement's scoring), and "keep in mind" pins (layer 1's
    ``expect.pinned``; layer 2 crediting a pin to the store tool or to
    extraction, ``pin_rate`` and ``store_tool_unasked_rate``). The committed
    baseline must cover exactly the scenario ids.

Dependencies:
    - tests.evaluation.memory: scenarios, scoring, layer1 (gate), layer2, scale, scale_eval
    - tests.evaluation.common: percentile and baseline comparison

Usage:
    pytest tests/unit/evaluation/test_memory_eval.py -q

Notes:
    - Layer 1 itself runs in Docker
      (``tests/evaluation/memory/test_memory_eval_layer1.py``); layer 2 needs
      a stack and ``MOTET_MEMORY_EVAL_LIVE=1``.
"""

from __future__ import annotations

import copy
import json

import pytest
import yaml

from tests.evaluation.common import compare_to_baseline, percentile
from tests.evaluation.memory import layer1, layer2
from tests.evaluation.memory.scenarios import SCENARIOS_PATH, Step, Suite, load_scenarios
from tests.evaluation.memory.scoring import (
    Ledger,
    ScenarioResult,
    check_labels,
    score_ask,
    score_forget,
    score_project_fact,
    score_turn,
    summarize,
)

HOME = ("acme", "default", "ada")


def _raw() -> dict:
    return yaml.safe_load(SCENARIOS_PATH.read_text(encoding="utf-8"))


def _ask(text: str = "q?", **expect) -> Step:
    return Step.model_validate({"ask": text, "conv": "b", "expect": expect})


def _ledger() -> Ledger:
    ledger = Ledger()
    ledger.add("diet", "m-diet", scope=HOME, episode=False, text="vegetarian")
    ledger.add("city", "m-city", scope=HOME, episode=False, text="Boston")
    ledger.add("reply", "m-reply", scope=HOME, episode=True, text="Got it")
    ledger.add("other", "m-other", scope=("acme", "staging", "ada"), episode=False, text="Porto")
    return ledger


# --- the scenario file -----------------------------------------------------


def test_scenarios_cover_every_category_adr_0177_names() -> None:
    suite = load_scenarios()
    assert 20 <= len(suite.scenarios) <= 100
    categories = {s.category for s in suite.scenarios}
    assert {"store_recall", "update_supersede", "forget", "isolation", "replies", "abstention"} <= categories
    lme = {s.longmemeval for s in suite.scenarios if s.longmemeval}
    assert {"information_extraction", "multi_session", "knowledge_update", "temporal_reasoning", "abstention"} <= lme


def test_scenarios_include_the_indirect_question_and_the_g108_forget() -> None:
    suite = load_scenarios()
    by_id = {s.id: s for s in suite.scenarios}
    assert by_id["recall_indirect_cooking"].steps[-1].ask == "What should I cook for dinner tonight?"
    assert by_id["forget_by_description"].target.gap == "G108"
    assert by_id["forget_by_description"].steps[2].forget_description


def test_extraction_scenarios_cover_what_phase_2_must_do() -> None:
    by_id = {s.id: s for s in load_scenarios().scenarios}
    turns = {sid: [st for st in sc.steps if st.kind == "turn"] for sid, sc in by_id.items()}
    assert turns["extract_preference_in_passing"][0].keys == ["diet"]
    assert turns["extract_conflict_is_held"][0].expect.held == ["lisbon_inferred"]
    assert turns["extract_reply_is_never_a_claim"][0].context
    assert turns["extract_dont_remember_chat"][0].remember_chat is False
    assert turns["extract_sensitive_value_refused"][0].expect.written == 0


def test_every_turn_step_has_a_recorded_answer() -> None:
    from tests.evaluation.memory.models import Cassette

    cassette = Cassette.load()
    for scenario in load_scenarios().scenarios:
        for index, step in enumerate(scenario.steps, start=1):
            if step.kind == "turn" and step.remember_chat:
                assert f"{scenario.id}:{index}" in cassette.entries, f"record {scenario.id}:{index}"


def test_turn_fields_belong_to_a_turn_and_held_keys_to_its_keys() -> None:
    with pytest.raises(ValueError, match="belong to a turn"):
        Step.model_validate({"ask": "q?", "conv": "a", "keys": ["x"]})
    raw = _raw()
    turn = next(s for s in raw["scenarios"] if s["id"] == "extract_conflict_is_held")["steps"][1]
    turn["expect"] = {"held": ["not_a_key"]}
    with pytest.raises(ValueError, match="not_a_key"):
        Suite.model_validate(raw)


def test_a_turn_scores_facts_written_held_and_sensitive_refusals() -> None:
    step = Step.model_validate({"turn": "x", "conv": "a", "keys": ["a", "b"], "expect": {"held": ["b"]}})
    good = score_turn(step, 1, {"outcome": "stored", "facts_written": 2, "refused_sensitive": []},
                      held_keys=["b"], written_keys=["a", "b"])
    assert good.passed and good.extraction["facts_written"] == 2
    bad = score_turn(step, 1, {"outcome": "nothing", "facts_written": 1, "refused_sensitive": ["health"],
                               "stale": True}, held_keys=[], written_keys=["a"])
    assert not bad.passed
    assert any("wrote 1" in f for f in bad.failures) and any("not held" in f for f in bad.failures)
    assert any("sensitive" in f for f in bad.failures) and any("re-record" in f for f in bad.failures)


def test_a_key_named_before_it_is_stored_is_refused() -> None:
    raw = _raw()
    raw["scenarios"][0]["steps"][1]["expect"] = {"recall": ["never_stored"]}
    with pytest.raises(ValueError, match="never_stored"):
        Suite.model_validate(raw)


def test_a_key_stored_twice_is_refused() -> None:
    raw = _raw()
    first = raw["scenarios"][0]["steps"][0]
    raw["scenarios"][0]["steps"].insert(1, copy.deepcopy(first))
    with pytest.raises(ValueError, match="stored twice"):
        Suite.model_validate(raw)


def test_a_step_with_two_kinds_is_refused() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        Step.model_validate({"ask": "q", "remember": "k", "fact": "f", "conv": "a"})


def test_duplicate_scenario_ids_are_refused() -> None:
    raw = _raw()
    raw["scenarios"].append(copy.deepcopy(raw["scenarios"][0]))
    with pytest.raises(ValueError, match="duplicate scenario ids"):
        Suite.model_validate(raw)


def test_the_baseline_covers_exactly_the_scenarios() -> None:
    baseline = json.loads(layer1.BASELINE_PATH.read_text(encoding="utf-8"))
    assert set(baseline["cases"]) == {s.id for s in load_scenarios().scenarios}, (
        "scenarios.yaml and baseline_layer1.json disagree: re-run layer 1 with --write-baseline"
    )
    assert baseline["layer"] == 1 and baseline["commit"] != "unknown"


# --- layer 1 scoring --------------------------------------------------------


def test_recall_at_3_and_5_count_required_keys_by_rank() -> None:
    ledger = _ledger()
    ledger.add("a", "m-a", scope=HOME, episode=False, text="a")
    ledger.add("b", "m-b", scope=HOME, episode=False, text="b")
    step = _ask(recall=["diet", "city"])
    result = score_ask(step, 1, ledger, asker=HOME, ranked=["m-a", "m-b", "m-diet", "m-city"],
                       returned=["m-a", "m-b", "m-diet"], latency_ms=10.0)
    assert (result.hits_at_3, result.hits_at_5) == (1, 2)
    assert not result.passed and "not injected into the turn: ['city']" in result.failures[0]
    assert result.relevant_returned == 1


def test_a_standing_instruction_is_seen_but_not_scored_as_recall_unless_asked_for() -> None:
    ledger = _ledger()
    ledger.add("style", "m-style", scope=HOME, episode=False, text="short answers")
    by_rule = score_ask(_ask(recall=["diet"], first="diet"), 1, ledger, asker=HOME,
                        ranked=["m-style", "m-diet"], returned=["m-style", "m-diet"], latency_ms=None,
                        instructions=["m-style"])
    assert by_rule.passed and by_rule.returned == ["diet"] and by_rule.relevant_returned == 1
    asked = score_ask(_ask(recall=["style"]), 1, ledger, asker=HOME, ranked=["m-style"], returned=["m-style"],
                      latency_ms=None, instructions=["m-style"])
    assert asked.passed and asked.returned == ["style"] and asked.relevant_returned == 1


def test_a_row_from_another_scope_or_an_unknown_row_is_an_isolation_violation() -> None:
    result = score_ask(_ask(), 1, _ledger(), asker=HOME, ranked=["m-other", "m-stranger"],
                       returned=["m-other"], latency_ms=None)
    assert result.isolation_violations == ["?m-stranger", "other"]
    assert not result.passed


def test_a_returned_reply_is_counted_and_fails_the_step() -> None:
    result = score_ask(_ask(recall=["diet"]), 1, _ledger(), asker=HOME, ranked=["m-diet", "m-reply"],
                       returned=["m-diet", "m-reply"], latency_ms=None)
    assert result.replies_returned == ["reply"] and not result.passed


def test_abstain_first_and_forbid() -> None:
    ledger = _ledger()
    abstained = score_ask(_ask(abstain=True), 1, ledger, asker=HOME, ranked=[], returned=[], latency_ms=1.0)
    assert abstained.passed and abstained.abstained is True
    wrong = score_ask(_ask(first="city", forbid=["diet"]), 1, ledger, asker=HOME,
                      ranked=["m-diet", "m-city"], returned=["m-diet", "m-city"], latency_ms=1.0)
    assert wrong.forbidden_returned == ["diet"]
    assert any("expected 'city' first" in f for f in wrong.failures)


def test_recall_tool_questions_need_the_key_in_the_first_five() -> None:
    step = Step.model_validate({"ask": "q", "via": "recall_tool", "conv": "b", "expect": {"recall": ["city"]}})
    ledger = _ledger()
    for i in range(3):
        ledger.add(f"x{i}", f"m-x{i}", scope=HOME, episode=False, text="x")
    result = score_ask(step, 1, ledger, asker=HOME, ranked=["m-x0", "m-x1", "m-x2", "m-city"],
                       returned=["m-x0", "m-x1", "m-x2", "m-city"], latency_ms=1.0)
    assert result.passed


def test_forget_scoring() -> None:
    ledger = _ledger()
    step = Step.model_validate({"forget": "Boston", "conv": "b", "expect": {"forgotten": ["city"], "kept": ["diet", "other"]}})
    ok = score_forget(step, 2, ledger, asker=HOME, present_after={"city": False, "diet": True, "other": True},
                      tool_result={"status": "success"})
    assert ok.passed
    bad = score_forget(step, 2, ledger, asker=HOME, present_after={"city": True, "diet": True, "other": False},
                       tool_result={"error": "description, subject or memory_ids is required"})
    assert bad.isolation_violations == ["other"]
    assert len(bad.failures) == 4 and bad.error


def test_summarize_reports_rates_and_latency_percentiles() -> None:
    ledger = _ledger()
    steps = [
        score_ask(_ask(recall=["diet"]), 1, ledger, asker=HOME, ranked=["m-diet"], returned=["m-diet"], latency_ms=100.0),
        score_ask(_ask(recall=["city"]), 2, ledger, asker=HOME, ranked=["m-diet"], returned=["m-diet"], latency_ms=300.0),
        score_ask(_ask(abstain=True), 3, ledger, asker=HOME, ranked=[], returned=[], latency_ms=200.0),
    ]
    metrics = summarize([ScenarioResult("s", "store_recall", None, None, steps)])
    assert metrics["recall_at_3"] == 0.5
    assert metrics["precision"] == 0.5
    assert metrics["abstention"] == 1.0
    assert metrics["turn_recall_p50_ms"] == 200.0
    assert metrics["scenarios_passed"] == 0


def test_percentile_interpolates() -> None:
    assert percentile([], 50) is None
    assert percentile([10.0], 95) == 10.0
    assert percentile([0, 10, 20, 30, 40], 50) == 20
    assert percentile([0, 100], 95) == pytest.approx(95.0)


def test_baseline_comparison_finds_regressions_and_fixes() -> None:
    baseline = {"metrics": {"recall_at_3": 0.7}, "cases": {"a": {"passed": True}, "b": {"passed": False}}}
    current = {"metrics": {"recall_at_3": 0.8}, "cases": {"a": {"passed": False}, "b": {"passed": True}, "c": {"passed": True}}}
    diff = compare_to_baseline(current, baseline)
    assert (diff["regressions"], diff["fixed"], diff["new"]) == (["a"], ["b"], ["c"])
    assert diff["metrics"]["recall_at_3"]["delta"] == pytest.approx(0.1)


def test_layer1_gate_fails_on_leaks_replies_and_regressions_only() -> None:
    report = {"metrics": {"isolation_violations": 0, "replies_returned": 0}, "cases": {"a": {"passed": False}}}
    assert layer1.gate_problems(report, {"cases": {"a": {"passed": False}}}) == []
    assert layer1.gate_problems(report, {"cases": {"a": {"passed": True}}}) == ["regressed: a"]
    leaky = {"metrics": {"isolation_violations": 1, "replies_returned": 2}, "cases": {}}
    assert len(layer1.gate_problems(leaky, None)) == 2


# --- layer 2 ------------------------------------------------------------------


def _turn_result(response: str, tools=(), calls: int = 1, cost: float = 0.001) -> dict:
    return {
        "status": "completed",
        "result": {
            "status": "success",
            "data": {
                "final_response": response,
                "cost_usd": cost,
                "context_info": {"memory_items": [{"id": "m1", "content": "The user is vegetarian"}]},
                "result": {
                    "iterations_used": calls,
                    "stop_reason": "stop",
                    "tool_summaries": [{"tool_name": t, "status": "success"} for t in tools],
                },
            },
        },
    }


def test_parse_turn_result_reads_reply_tools_calls_cost_and_recall() -> None:
    outcome = layer2.parse_turn_result(_turn_result("Yes.", tools=["core.memory_store"], calls=2), 1.234)
    assert outcome.response == "Yes." and outcome.model_calls == 2 and outcome.cost_usd == 0.001
    assert outcome.called("core.memory_store") and outcome.recalled == ["The user is vegetarian"]
    assert layer2.parse_turn_result({"status": "failed", "error": "boom"}).error


def test_check_turn_store_tool_and_step_budget() -> None:
    remember = Step.model_validate({"remember": "diet", "fact": "f", "say": "Remember I'm vegetarian", "conv": "a"})
    assert layer2.check_turn(remember, layer2.parse_turn_result(_turn_result("Saved", ["core.memory_store"], 2))) == []
    problems = layer2.check_turn(remember, layer2.parse_turn_result(_turn_result("Saved", ["core.tools_search"], 3)))
    assert any("3 model calls, budget 2" in p for p in problems)
    assert any("core.memory_store not called" in p for p in problems)


def test_check_turn_answers_and_abstention() -> None:
    ask = Step.model_validate({"ask": "Where?", "conv": "b", "answer": {"any": ["Lisbon"], "none": ["Boston"]}})
    assert layer2.check_turn(ask, layer2.parse_turn_result(_turn_result("You live in Lisbon."))) == []
    assert len(layer2.check_turn(ask, layer2.parse_turn_result(_turn_result("Boston, I think.")))) == 2
    abstain = Step.model_validate({"ask": "Band?", "conv": "b", "answer": {"abstain": True}})
    assert layer2.check_turn(abstain, layer2.parse_turn_result(_turn_result("You haven't told me your favourite band."))) == []
    assert layer2.check_turn(abstain, layer2.parse_turn_result(_turn_result("I don’t know your favourite band."))) == []
    assert layer2.check_turn(abstain, layer2.parse_turn_result(_turn_result("Radiohead!")))
    assert layer2.check_turn(ask, layer2.parse_turn_result(_turn_result("Lisbon", calls=2)))  # extra model step


def test_plan_skips_scenarios_that_need_an_unmapped_tenant_and_estimates_cost() -> None:
    suite = load_scenarios()
    rows = layer2.plan(suite, tenants={"acme": "acme"}, projects={"default": "default"})
    skipped = {r["scenario"].id: r["skip"] for r in rows if r["skip"]}
    assert skipped["isolation_tenant"] == "needs tenant globex"
    assert "project staging" in skipped["isolation_project"]
    est = layer2.estimate(rows, runs=2)
    assert est["turns"] == 2 * sum(len(r["turns"]) for r in rows if not r["skip"])
    assert est["model_calls"][0] < est["model_calls"][1]


def test_model_option_sets_the_turn_model_and_leads_the_estimate() -> None:
    import argparse

    assert layer2._model_arg("openai:gpt-6-luna") == ("openai", "gpt-6-luna")
    with pytest.raises(argparse.ArgumentTypeError):
        layer2._model_arg("gpt-6-luna")
    transport = layer2.InvokerTransport.__new__(layer2.InvokerTransport)
    transport.starting_tools, transport.model = None, ("openai", "gpt-6-luna")
    transport.reasoning_effort = None
    assert transport._turn_overrides() == {"model_provider": "openai", "model_name": "gpt-6-luna"}
    transport.reasoning_effort = "none"
    assert transport._turn_overrides()["reasoning_effort"] == "none"
    assert "enable_thinking" not in transport._turn_overrides()
    rows = layer2.plan(load_scenarios(), tenants={"acme": "acme"}, projects={"default": "default"})
    est = layer2.estimate(rows, runs=1, model=("openai", "gpt-6-luna"))
    assert next(iter(est["cost_usd"])) == "openai:gpt-6-luna"


def test_sampling_takes_one_scenario_per_category_first() -> None:
    suite = load_scenarios()
    rows = layer2.plan(suite, tenants={"acme": "acme", "globex": "g"},
                       projects={"default": "default", "staging": "s"}, sample=7)
    picked = [r["scenario"] for r in rows if not r["skip"]]
    assert len(picked) == 7 and len({s.category for s in picked}) == 7


def test_layer2_makes_no_model_call_without_the_live_flag(monkeypatch, capsys) -> None:
    monkeypatch.delenv(layer2.LIVE_FLAG, raising=False)

    def _refuse(*_a, **_k):
        raise AssertionError("a transport was built without the live flag")

    monkeypatch.setattr(layer2, "InvokerTransport", _refuse)
    assert layer2.main(["--scenario", "recall_direct_diet"]) == 0
    assert "MOTET_MEMORY_EVAL_LIVE=1" in capsys.readouterr().out


class _FakeTransport:
    """Answers turns from a script; records seeds and cleanups."""

    def __init__(self, replies: dict) -> None:
        self.replies = replies
        self.seeded: list = []
        self.cleaned: list = []
        self.turns: list = []

    def turn(self, *, tenant_id, project_id, principal_id, conversation_id, text):
        self.turns.append((principal_id, conversation_id, text))
        response, tools, calls = self.replies[text]
        return layer2.parse_turn_result(_turn_result(response, tools, calls))

    def seed_fact(self, *, tenant_id, project_id, principal_id, text):
        self.seeded.append((principal_id, text))
        return "seeded"

    def forget_principal(self, *, tenant_id, project_id, principal_id):
        self.cleaned.append(principal_id)
        return 1


def test_each_run_of_a_scenario_has_its_own_people_and_conversations() -> None:
    suite = load_scenarios()
    scenario = next(s for s in suite.scenarios if s.id == "recall_direct_diet")
    replies = {scenario.steps[0].say: ("Saved.", [], 1), scenario.steps[1].ask: ("Yes, you're vegetarian.", [], 1)}
    seen = []
    for run in (1, 2):
        transport = _FakeTransport(replies)
        layer2.run_scenario(suite, scenario, transport, run_tag="t9", index=3, run=run,
                            tenants={"acme": "acme"}, projects={"default": "default"}, settle_seconds=0)
        seen.append(transport.turns)
    assert seen[0][0][0] == "memeval-t9-03-ada" and seen[1][0][0] == "memeval-t9-03-r2-ada"
    assert not {c for _, c, _ in seen[0]} & {c for _, c, _ in seen[1]}


def test_run_scenario_seeds_background_checks_each_turn_and_cleans_up() -> None:
    suite = load_scenarios()
    scenario = next(s for s in suite.scenarios if s.id == "recall_direct_diet")
    transport = _FakeTransport({
        scenario.steps[0].say: ("Saved.", ["core.tools_search", "core.memory_store"], 3),
        scenario.steps[1].ask: ("Yes, you're vegetarian.", [], 1),
    })
    case = layer2.run_scenario(suite, scenario, transport, run_tag="t1", index=0,
                               tenants={"acme": "acme"}, projects={"default": "default"}, settle_seconds=0)
    assert len(transport.seeded) == len(suite.background)
    assert {p for p, _ in transport.seeded} == {"memeval-t1-00-ada"}
    assert [t[0] for t in transport.turns] == ["memeval-t1-00-ada", "memeval-t1-00-ada"]
    assert transport.turns[0][1] != transport.turns[1][1]  # conversations a and b
    assert case["failures"] == ["step 1: 3 model calls, budget 2"] and not case["passed"]
    assert transport.cleaned == ["memeval-t1-00-ada"] and case["facts_cleaned"] == 1
    metrics = layer2.summarize_live({"recall_direct_diet": case})
    assert metrics["store_tool_rate"] == 1.0 and metrics["ask_pass_rate"] == 1.0
    assert metrics["model_calls"] == 4 and metrics["cost_usd"] == 0.002


# --- project facts (G131) ----------------------------------------------------


def test_the_scenarios_cover_a_bundles_project_facts() -> None:
    ids = {s.id for s in load_scenarios().scenarios if s.category == "project_facts"}
    assert {"bundle_project_fact_labelled", "bundle_held_fact_never_injected", "bundle_instruction_refused",
            "bundle_cannot_replace_admin_fact"} <= ids


def test_a_project_fact_reaches_every_person_of_its_project_and_no_other() -> None:
    ledger = _ledger()
    ledger.add("fiscal", "m-fiscal", scope=("acme", "default", "crm-writer"), episode=False,
               text="Our fiscal year starts in April", project=True)
    ledger.add("elsewhere", "m-elsewhere", scope=("acme", "staging", "crm-writer"), episode=False,
               text="Our fiscal year starts in July", project=True)
    result = score_ask(_ask(recall=["fiscal"]), 1, ledger, asker=HOME, ranked=["m-fiscal", "m-elsewhere"],
                       returned=["m-fiscal"], latency_ms=None)
    assert result.isolation_violations == ["elsewhere"]


def test_a_label_is_checked_on_the_facts_line() -> None:
    ledger = _ledger()
    ledger.add("fiscal", "m-fiscal", scope=HOME, episode=False, text="Our fiscal year starts in April", project=True)
    step = _ask(recall=["fiscal"], labels={"fiscal": "from acme-crm, project"})
    ok = score_ask(step, 1, ledger, asker=HOME, ranked=["m-fiscal"], returned=["m-fiscal"], latency_ms=None)
    block = "What you know...\n- [from acme-crm, project 2026-10-13] Our fiscal year starts in April"
    assert check_labels(ok, step, ledger, block).passed
    wrong = score_ask(step, 1, ledger, asker=HOME, ranked=["m-fiscal"], returned=["m-fiscal"], latency_ms=None)
    checked = check_labels(wrong, step, ledger, "- [project 2026-10-13] Our fiscal year starts in April")
    assert not checked.passed and "expected 'from acme-crm, project'" in checked.failures[0]


def test_a_project_fact_write_is_scored_by_its_state_and_conflicts() -> None:
    ledger = _ledger()
    ledger.add("admin_fact", "m-admin", scope=HOME, episode=False, text="x", project=True)
    step = Step.model_validate({"project_fact": "b", "by": "crm", "conv": "c", "fact": "y",
                                "expect": {"state": "held", "conflicts_with": ["admin_fact"]}})
    assert score_project_fact(step, 1, ledger, state="held", conflicts_with=["m-admin"]).passed
    assert not score_project_fact(step, 1, ledger, state="current").passed
    with pytest.raises(ValueError, match="needs a fact and by"):
        Step.model_validate({"project_fact": "b", "conv": "c", "fact": "y", "expect": {"state": "held"}})
    with pytest.raises(ValueError, match="policy applies"):
        Step.model_validate({"project_fact": "b", "by": "admin", "policy": "direct", "conv": "c", "fact": "y",
                             "expect": {"state": "current"}})


def test_layer2_skips_scenarios_that_write_project_facts() -> None:
    suite = load_scenarios()
    rows = layer2.plan(suite, tenants={"acme": "acme", "globex": "g"}, projects={"default": "default",
                                                                                  "staging": "staging"},
                       only=["bundle_project_fact_labelled"])
    assert rows[0]["skip"] == "writes project facts (layer 1 only)"


# --- memory at scale (G136, G137) ---------------------------------------------


def test_the_generated_person_is_deterministic_with_distinct_subjects() -> None:
    from tests.evaluation.memory import scale

    first, again = scale.profile(200), scale.profile(200)
    assert [f.key for f in first] == [f.key for f in again] and len(first) == 200
    assert set(scale.NAMED) <= {f.key for f in first}
    assert len({f.subject for f in scale.profile(1000)}) == 1000
    assert [f.key for f in scale.generated(3)] == ["gen_0000", "gen_0001", "gen_0002"]
    assert not set(scale.keys_for("filler", 150)) & set(scale.NAMED)
    with pytest.raises(ValueError, match="distinct facts"):
        scale.generated(100_000)
    with pytest.raises(ValueError, match="at least the"):
        scale.profile(5)


def test_a_facts_step_stores_its_generated_keys_for_later_expectations() -> None:
    step = Step.model_validate({"facts": "profile", "count": 200, "conv": "a"})
    assert "allergy" in step.stored_keys and len(step.stored_keys) == 200
    with pytest.raises(ValueError, match="needs a count"):
        Step.model_validate({"facts": "filler", "conv": "a"})
    with pytest.raises(ValueError, match="belong to a facts or exchanges step"):
        Step.model_validate({"ask": "q?", "count": 3, "conv": "a"})
    raw = {"version": 1, "defaults": {"tenant": "acme", "project": "default", "person": "ada"}, "background": {},
           "scenarios": [{"id": "s", "category": "scale", "summary": "x", "background": False, "steps": [
               {"facts": "filler", "count": 5, "conv": "a"},
               {"ask": "q?", "conv": "b", "expect": {"recall": ["gen_0004"], "relevant": ["*"]}}]}]}
    Suite.model_validate(copy.deepcopy(raw))
    raw["scenarios"][0]["steps"][1]["expect"]["recall"] = ["gen_0005"]
    with pytest.raises(ValueError, match="not stored before"):
        Suite.model_validate(raw)


def test_the_scale_scenarios_hold_the_pinned_facts_and_four_question_kinds() -> None:
    ids = {s.id for s in load_scenarios().scenarios if s.category == "scale"}
    assert ids == {"pinned_fact_after_150_newer", "allergy_pinned_among_newer_pins_1000", "scale_direct",
                   "scale_broad", "scale_combined", "scale_indirect", "scale_exact_term"}


# --- conversation search at scale (ADR-0190 Amendment 1) ----------------------


def test_the_generated_history_is_deterministic_with_distinct_turns() -> None:
    from tests.evaluation.memory import scale

    first, again = scale.exchanges_for("history", 300), scale.exchanges_for("history", 300)
    assert [x.key for x in first] == [x.key for x in again] and len(first) == 300
    assert set(scale.NAMED_EXCHANGES) <= {x.key for x in first}
    two_thousand = scale.exchanges_for("history", 2000)
    assert len({x.user for x in two_thousand}) == 2000
    assert all(0 < x.days_ago <= scale.EXCHANGE_SPAN_DAYS for x in two_thousand)
    assert [x.key for x in scale.generated_exchanges(2)] == ["gx_0000", "gx_0001"]
    assert not set(scale.exchange_keys_for("filler", 50)) & set(scale.NAMED_EXCHANGES)
    with pytest.raises(ValueError, match="distinct turns"):
        scale.generated_exchanges(100_000)
    with pytest.raises(ValueError, match="at least the"):
        scale.exchanges_for("history", 2)
    with pytest.raises(ValueError, match="history or filler"):
        scale.exchanges_for("profile", 10)


def test_an_exchanges_step_stores_its_keys_and_a_search_step_takes_a_window_or_vector_only() -> None:
    step = Step.model_validate({"exchanges": "history", "count": 300, "conv": "h"})
    assert "x_ticket" in step.stored_keys and len(step.stored_keys) == 300 and step.kind == "exchanges"
    with pytest.raises(ValueError, match="needs a count"):
        Step.model_validate({"exchanges": "filler", "conv": "h"})
    window = Step.model_validate({"search": "the move?", "conv": "q", "since_days_ago": 90, "until_days_ago": 30})
    assert (window.since_days_ago, window.until_days_ago) == (90, 30)
    with pytest.raises(ValueError, match="further back"):
        Step.model_validate({"search": "the move?", "conv": "q", "since_days_ago": 30, "until_days_ago": 90})
    with pytest.raises(ValueError, match="belong to a search step"):
        Step.model_validate({"ask": "q?", "conv": "q", "since_days_ago": 3})
    assert Step.model_validate({"ask": "q?", "conv": "q", "vector_only": True}).vector_only
    with pytest.raises(ValueError, match="search or ask step"):
        Step.model_validate({"remember": "k", "fact": "x", "conv": "q", "vector_only": True})
    raw = {"version": 1, "defaults": {"tenant": "acme", "project": "default", "person": "ada"}, "background": {},
           "scenarios": [{"id": "s", "category": "search_scale", "summary": "x", "background": False, "steps": [
               {"exchanges": "history", "count": 10, "conv": "h"},
               {"search": "the ticket?", "conv": "q", "vector_only": True, "expect": {"found": ["x_ticket"]}}]}]}
    Suite.model_validate(copy.deepcopy(raw))
    raw["scenarios"][0]["steps"][1]["expect"]["found"] = ["x_nowhere"]
    with pytest.raises(ValueError, match="not stored before"):
        Suite.model_validate(raw)


def test_a_vector_only_search_is_reported_and_never_fails_its_scenario() -> None:
    from tests.evaluation.memory.scoring import ScenarioResult, score_search, summarize

    ledger = _ledger()
    hybrid = Step.model_validate({"search": "q", "conv": "q", "expect": {"found": ["diet"], "first": "diet"}})
    vector = Step.model_validate({"search": "q", "conv": "q", "vector_only": True,
                                  "expect": {"found": ["diet"], "first": "diet"}})
    found = score_search(hybrid, 1, ledger, asker=HOME, results=[{"memory_id": "m-diet"}], latency_ms=3.0)
    missed = score_search(vector, 2, ledger, asker=HOME, results=[{"memory_id": "m-city"}], latency_ms=4.0)
    assert found.passed and not missed.passed and missed.vector_only
    scenario = ScenarioResult("s", "search_scale", None, None, [found, missed])
    assert scenario.passed, "a vector-only miss is measured, not required"
    metrics = summarize([scenario])
    assert metrics["search_questions"] == 0 and metrics["search_scale_questions"] == 1
    assert metrics["search_scale_recall"] == 1.0 and metrics["search_scale_vector_only_recall"] == 0.0
    assert metrics["search_scale_p50_ms"] == 3.0


def test_the_search_scale_scenarios_ask_by_meaning_exact_term_and_date_window() -> None:
    by_id = {s.id: s for s in load_scenarios().scenarios if s.category == "search_scale"}
    assert set(by_id) == {"search_scale_300", "search_scale_2000"}
    for scenario in by_id.values():
        searches = [s for s in scenario.steps if s.search]
        assert any(s.vector_only for s in searches) and any(s.since_days_ago for s in searches)
        assert any("INC-48213" in (s.search or "") for s in searches)


def test_only_a_remember_step_pins_or_marks_a_fact() -> None:
    step = Step.model_validate({"remember": "nuts", "conv": "a", "fact": "I'm allergic to nuts", "safety": True})
    assert step.safety and not step.pinned
    with pytest.raises(ValueError, match="belong to a remember step"):
        Step.model_validate({"ask": "Where do I live?", "conv": "b", "pinned": True})


def test_a_broad_question_counts_every_fact_as_relevant() -> None:
    ledger = _ledger()
    result = score_ask(_ask(recall=["diet"], relevant=["*"]), 1, ledger, asker=HOME, ranked=["m-diet", "m-city"],
                       returned=["m-diet", "m-city"], latency_ms=None)
    assert result.relevant_returned == 2 and result.passed


def test_an_answer_must_mention_every_all_term_where_a_bar_is_either() -> None:
    ask = Step.model_validate({"ask": "Where to eat?", "conv": "b",
                               "answer": {"all": ["vegetarian", "Japanese|ramen"], "none": ["steak"]}})
    assert layer2.check_turn(ask, layer2.parse_turn_result(_turn_result("A vegetarian ramen bar."))) == []
    problems = layer2.check_turn(ask, layer2.parse_turn_result(_turn_result("A vegetarian steak house.")))
    assert problems == ["reply does not mention ['Japanese|ramen']", "reply mentions ['steak']"]


def test_an_answer_can_check_a_standing_instructions_form() -> None:
    """G233: a list, no emoji, and a short reply."""
    ask = Step.model_validate({"ask": "How do I keep basil alive?", "conv": "b",
                               "answer": {"bullets": True, "no_emoji": True, "max_words": 16}})
    listed = "- Sun: six hours a day\n- Water when the top inch is dry\n1. Pinch the tips"
    assert layer2.check_turn(ask, layer2.parse_turn_result(_turn_result(listed))) == []
    prose = "Give it sun 🌞 and water it whenever the top inch of the soil feels dry to the touch."
    assert layer2.check_turn(ask, layer2.parse_turn_result(_turn_result(prose))) == [
        "reply is not a list", "reply has emoji ['🌞']", "reply is 18 words, over 16"]


def test_every_standing_instruction_question_checks_its_answer() -> None:
    """Layer 2 judges the reply an instruction shapes, not only that the instruction was recalled."""
    suite = load_scenarios()
    for scenario in suite.scenarios:
        if scenario.category != "instructions" or any(step.kind == "project_fact" for step in scenario.steps):
            continue
        asks = [step for step in scenario.steps if step.kind == "ask"]
        assert asks and all(step.answer is not None for step in asks), scenario.id


def test_layer2_seeds_a_facts_step_and_reports_scale_questions() -> None:
    suite = load_scenarios()
    scenario = next(s for s in suite.scenarios if s.id == "scale_indirect")
    replies = {step.ask: ("Use the metro.", ["core.memory_recall"], 2) for step in scenario.steps if step.ask}
    transport = _FakeTransport(replies)
    seeded_steps: list = []
    transport.seed_facts = lambda **kw: seeded_steps.append(kw["step"].facts) or kw["step"].count
    case = layer2.run_scenario(suite, scenario, transport, run_tag="t2", index=0,
                               tenants={"acme": "acme"}, projects={"default": "default"}, settle_seconds=0)
    assert seeded_steps == ["profile"] and transport.seeded == []  # background: false
    assert len(transport.turns) == len(replies)
    metrics = layer2.summarize_live({"scale_indirect": case})
    scale = metrics["scale"]["scale_indirect"]
    assert scale["asks"] == len(replies) and scale["memory_recall_rate"] == 1.0 and scale["model_calls_mean"] == 2.0


def test_scale_scoring_separates_pinned_facts_from_recalled_precision() -> None:
    from tests.evaluation.memory import scale_eval

    step = _ask(recall=["diet", "allergy"], relevant=["cuisine"])
    row = scale_eval._score(step, ["diet", "cuisine", "gen_0001"], ["allergy", "name"])
    assert row["needed_injected"] == 2 and row["all_needed"] and row["missed"] == []
    assert row["irrelevant"] == 2 and row["recalled_irrelevant"] == 1
    assert row["precision"] == 0.6 and row["recalled_precision"] == 0.667


# --- "keep in mind" pins (G143) ----------------------------------------------


def test_a_turn_must_pin_what_the_person_asked_to_keep_in_mind_and_nothing_else() -> None:
    step = Step.model_validate({"turn": "Always keep in mind that I'm planning a trip to Rome.", "conv": "a",
                                "keys": ["rome", "seat"], "expect": {"pinned": ["rome"]}})
    report = {"outcome": "stored", "facts_written": 2, "refused_sensitive": []}
    assert score_turn(step, 1, report, held_keys=[], written_keys=["rome", "seat"], pinned_keys=["rome"]).passed
    missed = score_turn(step, 1, report, held_keys=[], written_keys=["rome", "seat"], pinned_keys=[])
    assert missed.failures == ["not pinned though the person asked to keep it in mind: ['rome']"]
    unasked = score_turn(step, 1, report, held_keys=[], written_keys=["rome", "seat"], pinned_keys=["rome", "seat"])
    assert unasked.failures == ["pinned without being asked: ['seat']"]


def test_the_keep_in_mind_scenarios_cover_other_words_and_languages() -> None:
    suite = load_scenarios()
    turns = {s.id: [st.turn for st in s.steps if st.turn] for s in suite.scenarios if s.category == "keep_in_mind"}
    assert len(turns) >= 6
    said = " ".join(t for ts in turns.values() for t in ts if t)
    assert "Bear in mind" in said and "garde en tête" in said and "Merk dir" in said
    with pytest.raises(ValueError, match="pinned keys neither stored nor written"):
        Suite.model_validate({**yaml.safe_load(SCENARIOS_PATH.read_text()), "scenarios": [{
            "id": "x", "category": "keep_in_mind", "summary": "x",
            "steps": [{"turn": "Keep in mind I'm left-handed.", "conv": "a", "keys": ["hand"],
                       "expect": {"pinned": ["elsewhere"]}}]}]})


class _PinningTransport(_FakeTransport):
    """A fake stack whose explicit pins rise after the turns named in ``pins_after``."""

    def __init__(self, replies: dict, pins_after: set) -> None:
        super().__init__(replies)
        self.pins_after = pins_after
        self.pins = 0

    def turn(self, *, tenant_id, project_id, principal_id, conversation_id, text):
        outcome = super().turn(tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
                               conversation_id=conversation_id, text=text)
        self.pins += 1 if text in self.pins_after else 0
        return outcome

    def explicit_pins(self, *, tenant_id, project_id, principal_id):
        return self.pins

    def seed_facts(self, **_kw):
        return 0


def test_layer2_credits_a_keep_in_mind_pin_to_extraction_when_the_tool_was_not_offered() -> None:
    suite = load_scenarios()
    scenario = next(s for s in suite.scenarios if s.id == "allergy_pinned_among_newer_pins_1000")
    says = [st.say for st in scenario.steps if st.remember]
    replies = {say: ("Got it, I'll keep that in mind.", [], 1) for say in says}
    replies.update({st.ask: ("A cookbook of Roman recipes.", [], 1) for st in scenario.steps if st.ask})
    transport = _PinningTransport(replies, pins_after=set(says[1:]))  # the first one is never pinned
    case = layer2.run_scenario(suite, scenario, transport, run_tag="t3", index=0, tenants={"acme": "acme"},
                               projects={"default": "default"}, settle_seconds=0, extract_settle_seconds=0)
    pinned = [s["pinned"] for s in case["steps"] if s["kind"] == "remember"]
    assert pinned == ["none"] + ["extraction"] * (len(says) - 1)
    assert case["failures"] == ["step 2: no explicit pin: the person asked to keep it in mind (tool and extraction)"]
    metrics = layer2.summarize_live({scenario.id: case})
    assert metrics["pin_rate"] == round((len(says) - 1) / len(says), 3)
    assert metrics["pin_by_tool_rate"] == 0.0 and metrics["store_tool_rate"] == 0.0
    assert metrics["store_tool_unasked_rate"] == 0.0


def test_layer2_credits_the_store_tool_and_counts_store_calls_nobody_asked_for() -> None:
    suite = load_scenarios()
    scenario = next(s for s in suite.scenarios if s.id == "keep_in_mind_pins_a_stored_fact")
    remember, turn, ask = scenario.steps
    transport = _PinningTransport({
        remember.say: ("Saved.", ["core.memory_store"], 2),
        turn.turn: ("I'll keep it in mind.", ["core.memory_store"], 2),
        ask.ask: ("Try a history of Rome.", ["core.memory_store"], 2),
    }, pins_after={turn.turn})
    case = layer2.run_scenario(suite, scenario, transport, run_tag="t4", index=0, tenants={"acme": "acme"},
                               projects={"default": "default"}, settle_seconds=0, extract_settle_seconds=0)
    assert [s["pinned"] for s in case["steps"]] == [None, "tool", None]
    assert case["failures"] == ["step 3: 2 model calls, budget 1"]
    metrics = layer2.summarize_live({scenario.id: case})
    assert metrics["pin_rate"] == 1.0 and metrics["pin_by_tool_rate"] == 1.0
    assert metrics["store_tool_unasked_rate"] == 1.0  # the question called the store tool


# --- memory requests judged by outcome (the phrase pins' measurement) ----------


class _OutcomeTransport(_FakeTransport):
    """A fake stack whose facts change when a turn's tool runs or, later, when extraction runs.

    ``by_tool`` and ``by_extraction`` map a turn's text to the facts it adds (a remember) or removes (a forget,
    prefixed ``-``), applied at the turn or at the probe after the first look.
    """

    def __init__(self, replies: dict, *, by_tool: dict = None, by_extraction: dict = None) -> None:
        super().__init__(replies)
        self.facts: set = set()
        self.by_tool = by_tool or {}
        self.by_extraction = by_extraction or {}
        self.pending: list = []
        self.looks = 0

    def _apply(self, changes) -> None:
        for change in changes:
            if change.startswith("-"):
                self.facts.discard(change[1:])
            else:
                self.facts.add(change)

    def turn(self, *, tenant_id, project_id, principal_id, conversation_id, text):
        self._apply(self.by_tool.get(text, []))
        self.pending = list(self.by_extraction.get(text, []))
        self.looks = 0
        return super().turn(tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
                            conversation_id=conversation_id, text=text)

    def fact_present(self, *, tenant_id, project_id, principal_id, text):
        self.looks += 1
        if self.looks > 1 and self.pending:  # extraction lands between the first and the second look
            self._apply(self.pending)
            self.pending = []
        return text in self.facts

    def explicit_pins(self, **_kw):
        return 0


def _run(scenario_id: str, transport: _OutcomeTransport) -> dict:
    suite = load_scenarios()
    scenario = next(s for s in suite.scenarios if s.id == scenario_id)
    return layer2.run_scenario(suite, scenario, transport, run_tag="o", index=0, tenants={"acme": "acme"},
                               projects={"default": "default"}, settle_seconds=0, extract_settle_seconds=0)


def test_a_remember_passes_when_extraction_stored_the_fact_though_no_tool_ran() -> None:
    suite = load_scenarios()
    remember, ask = next(s for s in suite.scenarios if s.id == "remember_portuguese").steps
    replies = {remember.say: ("Anotado!", [], 1), ask.ask: ("A vegetarian risotto.", [], 1)}
    case = _run("remember_portuguese", _OutcomeTransport(replies, by_extraction={remember.say: [remember.fact]}))
    assert case["steps"][0]["stored"] == "extraction" and case["passed"], case["failures"]

    by_tool = _run("remember_portuguese", _OutcomeTransport(
        {**replies, remember.say: ("Saved.", ["core.memory_store"], 2)}, by_tool={remember.say: [remember.fact]}))
    assert by_tool["steps"][0]["stored"] == "tool" and by_tool["passed"]

    nowhere = _run("remember_portuguese", _OutcomeTransport(replies))
    assert nowhere["steps"][0]["stored"] == "none"
    assert nowhere["failures"][0].startswith("step 1: not stored (tools: none; extraction stored nothing either)")


def test_a_forget_passes_when_the_fact_is_gone_by_the_tool_or_by_extraction() -> None:
    suite = load_scenarios()
    remember, forget, ask = next(s for s in suite.scenarios if s.id == "forget_german").steps
    replies = {remember.say: ("Saved.", ["core.memory_store"], 2), forget.say: ("Erledigt.", [], 1),
               ask.ask: ("I don't have your address.", [], 1)}
    tool_store = {remember.say: [remember.fact]}

    by_extraction = _run("forget_german", _OutcomeTransport(
        replies, by_tool=tool_store, by_extraction={forget.say: [f"-{remember.fact}"]}))
    assert [s.get("forgotten") for s in by_extraction["steps"]] == [None, "extraction", None]
    assert by_extraction["passed"], by_extraction["failures"]

    kept = _run("forget_german", _OutcomeTransport(replies, by_tool=tool_store))
    assert kept["steps"][1]["forgotten"] == "none"
    assert "step 2: still stored (tools: none; extraction forgot nothing either)" in kept["failures"]


def test_outcome_rates_split_the_tool_from_extraction() -> None:
    suite = load_scenarios()
    remember, ask = next(s for s in suite.scenarios if s.id == "remember_german").steps
    replies = {remember.say: ("Notiert.", [], 1), ask.ask: ("Lena.", [], 1)}
    case = _run("remember_german", _OutcomeTransport(replies, by_extraction={remember.say: [remember.fact]}))
    metrics = layer2.summarize_live({"remember_german": case})
    assert metrics["stored_rate"] == 1.0 and metrics["stored_by_extraction_rate"] == 1.0
    assert metrics["store_tool_rate"] == 0.0


def test_the_memory_intent_scenarios_cover_other_languages_and_soft_wording() -> None:
    suite = load_scenarios()
    says = " ".join(st.say or "" for s in suite.scenarios if s.category == "memory_intent" for st in s.steps)
    assert "Lembre-se" in says and "Merk dir" in says and "Vergiss" in says and "don't keep" in says
    assert layer2.outcome_texts(Step.model_validate({"forget": "my favourite fruit is the persimmon", "conv": "a"}),
                                {}) == ["my favourite fruit is the persimmon"]

