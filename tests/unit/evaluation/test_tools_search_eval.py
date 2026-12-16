"""
Motet - Tests: the tool search evaluation harness

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The suite loads and every expected tool exists in the catalog; the
    catalog is the shipped builtins plus the evaluation's MCP tools in the
    publisher's descriptor shape; scoring reads the first expected tool's
    rank on each path; the gate names errors and recall that fell past the
    tolerance; the baseline covers exactly the suite's queries. The skills
    are the publish's ``skill`` descriptors (the vendor fixtures,
    skills-demo and the distractors); a query names tools, skills or both by
    its category; skill scoring reads the skill group and counts a tool that
    left the top 5 once skills were indexed; the skill catalog run builds its
    subsets, reads the model's pick and finds the largest size at which the
    catalog is as accurate as search. The per-person case's added tools are
    outside the catalog and one person's each; its scoring reads the tool's
    rank and who else was returned it, and the gate fails on a leak and on
    catalog recall lost to a side pool.

Dependencies:
    - tests.evaluation.tools_search: catalog, layer1, skills, skill_catalog

Usage:
    pytest tests/unit/evaluation/test_tools_search_eval.py -q

Notes:
    - Nothing here talks to Valkey or the embedding server; the run itself
      is the Docker test stack's job.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.evaluation.tools_search import layer1, skill_catalog
from tests.evaluation.tools_search.skills import FICTION_SKILLS, skill_descriptors, skill_records
from tests.evaluation.tools_search.catalog import EVAL_SOURCE_ID, MCP_TOOLS, descriptors, mcp_descriptors

pytestmark = pytest.mark.unit


def test_the_suite_loads_and_every_expected_tool_is_in_the_catalog() -> None:
    suite = layer1.load_suite()
    names = {d["name"] for d in descriptors()}
    assert len(suite.queries) >= 40
    assert {q.category for q in suite.queries} == set(layer1.CATEGORIES)
    for query in suite.queries:
        assert set(query.expect) <= names, query.id


def test_the_catalog_is_builtins_plus_the_evaluation_mcp_tools_in_descriptor_shape() -> None:
    catalog = descriptors()
    names = [d["name"] for d in catalog]
    assert len(names) == len(set(names)), "duplicate tool names"
    assert "core.tools_search" in names and "core.web_search" in names
    mcp = mcp_descriptors()
    assert len(mcp) == len(MCP_TOOLS) and all(d["name"].startswith("mcp.") and d["kind"] == "tool" for d in mcp)
    assert all(d["description"] and d["schema"].get("type") == "object" and d["scope_keys"] for d in mcp)
    assert EVAL_SOURCE_ID == "tools-search-eval"


def test_a_query_naming_a_tool_outside_the_catalog_is_refused(tmp_path: Path) -> None:
    bad = tmp_path / "queries.yaml"
    bad.write_text('queries:\n  - id: q\n    category: intent\n    query: "x"\n    expect: [mcp.nowhere.tool]\n')
    with pytest.raises(ValueError, match="not in the catalog"):
        layer1.load_suite(bad)


def test_scoring_reads_the_first_expected_tool_on_each_path() -> None:
    query = layer1.Query(id="q", category="intent", query="email it", expect=["mcp.a.send", "mcp.b.send"])
    hit = layer1.score_query(query, ranked_hybrid=["mcp.x", "mcp.b.send", "mcp.a.send"],
                             ranked_vector=["mcp.x", "mcp.y", "mcp.z", "mcp.w", "mcp.v"], latency_ms=3.0, error=None)
    assert hit.passed and hit.rank_hybrid == 2 and hit.rank_vector is None
    miss = layer1.score_query(query, ranked_hybrid=["mcp.x"], ranked_vector=[], latency_ms=None, error=None)
    assert not miss.passed and "none of" in miss.failures[0]
    errored = layer1.score_query(query, ranked_hybrid=[], ranked_vector=[], latency_ms=None, error="boom")
    assert not errored.passed and errored.failures == ["search failed: boom"]
    metrics = layer1.summarize([hit, miss])
    assert metrics["recall_at_5"] == 0.5 and metrics["mrr"] == 0.25 and metrics["vector_only_recall_at_5"] == 0.0
    assert layer1.by_category([hit, miss])["intent"]["queries"] == 2


def test_the_gate_names_errors_and_recall_that_fell_past_the_tolerance() -> None:
    report = {"metrics": {"errors": 1, "recall_at_5": 0.80, "vector_only_recall_at_5": 0.70},
              "categories": {"name": {"recall_at_5": 0.5, "vector_only_recall_at_5": 0.5}},
              "cases": {"q1": {"error": "boom"}}}
    baseline = {"metrics": {"recall_at_5": 0.90, "vector_only_recall_at_5": 0.72},
                "categories": {"name": {"recall_at_5": 1.0, "vector_only_recall_at_5": 0.5}}}
    problems = layer1.gate_problems(report, baseline)
    assert problems[0] == "queries that errored: q1"
    assert any(p.startswith("recall_at_5 fell from 0.90 to 0.80") for p in problems)
    assert any(p.startswith("name recall_at_5 fell") for p in problems)
    assert not any("vector_only" in p for p in problems), "a fall inside the tolerance passes"


def test_the_baseline_covers_exactly_the_queries() -> None:
    baseline = json.loads(layer1.BASELINE_PATH.read_text(encoding="utf-8"))
    assert set(baseline["cases"]) == {q.id for q in layer1.load_suite().queries}, (
        "queries.yaml and baseline_layer1.json disagree: re-run layer 1 with --write-baseline")


def test_the_skills_are_publish_descriptors_of_the_fixtures_the_demo_and_the_distractors() -> None:
    skills = skill_descriptors()
    titles = [d["title"] for d in skills]
    assert len(titles) == len(set(titles)) == 17 + 1 + len(FICTION_SKILLS)
    assert {"pdf", "docx", "xlsx", "pptx", "basic-script-skill"} <= set(titles)
    assert all(d["kind"] == "skill" and d["description"] and d["name"].endswith("." + d["title"]) for d in skills)
    assert [r.name for r in skill_records()] == titles


@pytest.mark.parametrize("category,expect,expect_skill", [
    ("skill", ["core.web_search"], ["pdf"]), ("skill", [], []), ("mixed", [], ["pdf"]), ("intent", [], ["pdf"]),
])
def test_a_query_names_tools_skills_or_both_by_its_category(category: str, expect: list, expect_skill: list) -> None:
    with pytest.raises(ValueError):
        layer1.Query(id="q", category=category, query="x", expect=expect, expect_skill=expect_skill)


def test_skill_scoring_reads_the_skill_group_and_counts_a_displaced_tool() -> None:
    query = layer1.Query(id="q", category="mixed", query="x", expect=["mcp.a.read"], expect_skill=["pdf"])
    observation = [{"type": "tool", "name": "mcp.z"}, {"type": "skill", "name": "docx"},
                   {"type": "skill", "name": "pdf"}] + [{"type": "tool", "name": f"mcp.t{i}"} for i in range(5)]
    result = layer1.score_query(query, ranked_hybrid=["mcp.a.read"], ranked_vector=[], latency_ms=1.0, error=None,
                                with_skills_hybrid=observation, with_skills_vector=observation[:2])
    assert result.skill_rank_hybrid == 2 and result.skill_rank_vector is None
    assert result.displaced and not result.passed and "left the top 5" in result.failures[0]
    metrics = layer1.summarize([result])
    assert metrics["skill_recall"] == 1.0 and metrics["vector_only_skill_recall"] == 0.0 and metrics["displaced"] == 1


def test_the_catalog_run_subsets_hold_the_answer_and_are_listed_by_name() -> None:
    names = [r.name for r in skill_records()]
    subset = skill_catalog.catalog_subset(names, ["pdf", "docx"], 10)
    assert len(subset) == 10 and "pdf" in subset and subset == sorted(subset)
    assert subset == skill_catalog.catalog_subset(names, ["pdf", "docx"], 10)
    assert len(skill_catalog.catalog_subset(names, [], len(names))) == len(names)
    asked = skill_catalog.questions(layer1.load_suite().queries)
    assert sum(1 for q in asked if not q.expect_skill) >= 10 and sum(1 for q in asked if q.expect_skill) >= 25


def test_the_catalog_run_reads_the_pick_and_finds_the_cut_off() -> None:
    assert skill_catalog.parse_pick('{"skill": "pdf"}') == ("pdf", True)
    assert skill_catalog.parse_pick('{"skill": "vendor.pdf"}') == ("pdf", True)
    assert skill_catalog.parse_pick(json.dumps({"skill": json.dumps({"skill": "vendor.pdf"})})) == ("pdf", True)
    assert skill_catalog.parse_pick('{"skill": null}') == (None, True)
    assert skill_catalog.parse_pick("pdf") == (None, False)
    negative = layer1.Query(id="n", category="intent", query="x", expect=["core.web_search"])
    assert skill_catalog.score(negative, "pdf", True, ["pdf", "docx"])["false_activation"]
    named_tool = skill_catalog.score(negative, "web_search", True, ["pdf", "docx"])
    assert named_tool["correct"] and named_tool["named_other"] and not named_tool["false_activation"]

    def row(catalog: float, search: float) -> dict:
        return {"catalog": {"accuracy": catalog}, "search": {"accuracy": search}}

    assert skill_catalog.cut_off({10: row(0.9, 0.8), 20: row(0.85, 0.85), 40: row(0.8, 0.85), 80: row(0.9, 0.8)}) == 20
    assert skill_catalog.cut_off({10: row(0.7, 0.8)}) is None


def test_the_skill_floor_sweep_trades_recall_for_noise() -> None:
    skill_query = layer1.Query(id="s", category="skill", query="x", expect_skill=["pdf"])
    tool_query = layer1.Query(id="t", category="intent", query="y", expect=["core.web_search"])
    tool = [{"type": "tool", "name": "core.web_search", "similarity_score": 0.10}]
    hits = {"s": (tool, [{"type": "skill", "name": "pdf", "similarity_score": 0.06}]),
            "t": (tool, [{"type": "skill", "name": "docx", "similarity_score": 0.07}])}
    sweep = layer1.skill_floor_sweep([skill_query, tool_query], hits)
    assert sweep["0.50"] == {"skill_recall": 1.0, "skills_shown_without_a_skill_answer": 1.0}
    assert sweep["0.75"] == {"skill_recall": 0.0, "skills_shown_without_a_skill_answer": 0.0}


def test_the_per_person_case_names_tools_outside_the_catalog_each_one_persons() -> None:
    from tests.evaluation.tools_search import person_tools

    catalog = {d["name"] for d in descriptors()}
    owned = {person: set(person_tools.added_names(person)) for person in person_tools.PEOPLE}
    assert len(owned) == 2 and all(len(names) >= 3 for names in owned.values())
    assert not set().union(*owned.values()) & catalog
    assert not set.intersection(*owned.values())
    for query in person_tools.PERSON_QUERIES:
        assert query.expect in owned[query.person], query.id
    assert len({q.id for q in person_tools.PERSON_QUERIES}) == len(person_tools.PERSON_QUERIES)
    assert len(person_tools.EvalKeys().get_tenant_key("t")) == 32


def test_per_person_scoring_reads_the_rank_and_who_else_was_returned_the_tool() -> None:
    from tests.evaluation.tools_search import person_tools

    asked = person_tools.PersonQuery("q", "eval-ana", "share a snippet", "mcp.github.create_gist")
    found = person_tools.score_person_query(
        asked, ranked_hybrid=["mcp.x", "mcp.github.create_gist"], ranked_vector=["mcp.x"],
        ranked_keyword=["mcp.a", "mcp.b", "mcp.c", "mcp.d", "mcp.e", "mcp.f", "mcp.github.create_gist"],
        seen_by_others={"eval-ben": ["mcp.x", "mcp.y"]})
    assert found["passed"] and found["rank_hybrid"] == 2 and found["rank_vector"] is None
    assert found["rank_keyword"] == 7 and found["leaked_to"] == []
    leaked = person_tools.score_person_query(
        asked, ranked_hybrid=["mcp.github.create_gist"], ranked_vector=[], ranked_keyword=[],
        seen_by_others={"eval-ben": ["mcp.y", "mcp.github.create_gist"]})
    assert not leaked["passed"] and leaked["leaked_to"] == ["eval-ben"]
    metrics = person_tools.summarize_person_case(
        {"found": found, "leaked": leaked}, catalog_ranks={"a": 1, "b": 3, "c": None},
        catalog_ranks_with_pool={"eval-ana": {"a": 1, "b": None, "c": None}, "eval-ben": {"a": 2, "b": 3, "c": None}})
    assert metrics["person_recall_at_5"] == 1.0 and metrics["person_recall_at_1"] == 0.5
    assert metrics["person_vector_only_recall_at_5"] == 0.0 and metrics["person_leaks"] == 1
    assert metrics["recall_at_5_with_person_tools"] == 0.5
    assert metrics["displaced_by_person_tools"] == ["b (as eval-ana)"]


def test_the_gate_fails_on_a_leak_and_on_catalog_recall_lost_to_a_side_pool() -> None:
    clean = {"metrics": {"recall_at_5": 0.96},
             "person_tools": {"metrics": {"person_leaks": 0, "recall_at_5_with_person_tools": 0.94,
                                          "person_recall_at_5": 0.9},
                              "cases": {"q": {"leaked_to": []}}}}
    assert layer1.gate_problems(clean, None) == []
    assert layer1.gate_problems(clean, {"metrics": {}, "person_tools": {"metrics": {"person_recall_at_5": 0.95}}}) == []
    bad = {"metrics": {"recall_at_5": 0.96},
           "person_tools": {"metrics": {"person_leaks": 1, "recall_at_5_with_person_tools": 0.80,
                                        "person_recall_at_5": 0.5},
                            "cases": {"q": {"leaked_to": ["eval-ben"]}, "e": {"leaked_to": [], "error": "boom"}}}}
    problems = layer1.gate_problems(bad, {"metrics": {}, "person_tools": {"metrics": {"person_recall_at_5": 0.9}}})
    assert "person queries that errored: e" in problems
    assert any(p.startswith("a person's added tool was returned to another person: q to eval-ben") for p in problems)
    assert any(p.startswith("recall_at_5 fell from 0.96 to 0.80 with a person's tools") for p in problems)
    assert any(p.startswith("person_recall_at_5 fell from 0.90 to 0.50") for p in problems)
