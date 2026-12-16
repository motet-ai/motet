"""
Motet - core.tools_search skill group unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    Skills are the third kind ``core.tools_search`` returns:
    - the semantic path ranks skills in their own group (``search_types=["skill"]``),
      placed after the first tool and the workflows, so a run of close tool
      matches cannot hide one; the group is capped and cut at half the best
      tool's score
    - only skills in the turn's list (``turn_skill_ids`` in the command
      metadata, rebuilt for the call's tenant and project) come back, the
      same list the catalog and ``core.activate_skill`` read
    - a skill result carries its ``skill_id`` and a note to load it with
      ``core.activate_skill``, and no schema
    - the lexical path matches the turn's list; with no list there is no
      skill search
    - tool policy marks tools only, and the unknown-tool-name matches
      ``core.tool_call`` shows do not search skills (``include_skills``)

Dependencies:
    - motet.core.tools.builtin.tools_search: the search under test
    - motet.core.skills.registry: the worker's skill records the turn list reads

Usage:
    pytest tests/unit/core/tools/test_tools_search_skills.py -q
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator, List
from unittest.mock import MagicMock, patch

import pytest

from motet.core.skills.registry import RegisteredSkill, get_skill_registry
from motet.core.skills.turn_skills import TURN_SKILL_IDS_KEY
from motet.core.tools.builtin import tools_search as tools_search_mod
from motet.core.tools.protocol import ok
from motet.core.tools.registry import ToolRegistry

pytestmark = pytest.mark.unit

PDF = RegisteredSkill(skill_id="docs.pdf", bundle_id="docs", name="pdf",
                      description="Read, merge and fill PDF forms.", skill_md_path=Path("/x/pdf/SKILL.md"))
XLSX = RegisteredSkill(skill_id="docs.xlsx", bundle_id="docs", name="xlsx",
                       description="Build spreadsheets with formulas and charts.", skill_md_path=Path("/x/xlsx/SKILL.md"))
OTHER_TENANT = RegisteredSkill(skill_id="beta.secret", bundle_id="beta", name="secret",
                               description="Fill PDF forms for beta.", skill_md_path=Path("/x/secret/SKILL.md"),
                               targeting={"tenant_ids": ["beta"]})


@pytest.fixture(autouse=True)
def _skills() -> Iterator[None]:
    registry = get_skill_registry()
    for rec in (PDF, XLSX, OTHER_TENANT):
        registry.register(rec)
    yield
    for rec in (PDF, XLSX, OTHER_TENANT):
        registry.unregister_skill(rec.skill_id)


def _registry() -> ToolRegistry:
    reg = ToolRegistry()
    for name, text in (("demo.pdf_text", "Extract the text of a PDF file"), ("demo.echo", "Echo a string")):
        reg.register(name=name, description=text, func=lambda p: ok({}), category="demo")
    return reg


def _motet(store: Any, skill_ids: List[str]) -> MagicMock:
    motet = MagicMock()
    motet.metadata = {TURN_SKILL_IDS_KEY: list(skill_ids)}
    motet.function_discovery_store = store
    motet.tenant_id = "acme"
    motet.project_id = "sales"
    motet.principal_id = "u1"
    return motet


def _store(by_type: Dict[str, List[Dict[str, Any]]]) -> MagicMock:
    store = MagicMock()
    store.is_initialized.return_value = True
    store.search_functions.side_effect = lambda **kw: list(by_type.get(kw["search_types"][0], []))
    return store


def _skill_hit(skill_id: str, score: float) -> Dict[str, Any]:
    return {"type": "skill", "name": skill_id, "skill_id": skill_id, "similarity_score": score}


def _search(motet: Any, query: str, **params: Any) -> List[Dict[str, Any]]:
    with patch.object(tools_search_mod, "get_motet_context_optional", return_value=motet):
        out = tools_search_mod.run(_registry(), {"query": query, **params})
    assert out["status"] == "success", out
    return out["result"]


def test_a_listed_skill_comes_back_in_its_own_group_after_the_first_tool() -> None:
    store = _store({
        "tool": [{"type": "tool", "name": "demo.pdf_text", "similarity_score": 0.08},
                 {"type": "tool", "name": "demo.echo", "similarity_score": 0.07}],
        "skill": [_skill_hit("docs.pdf", 0.06)],
    })
    result = _search(_motet(store, ["docs.pdf", "docs.xlsx"]), "fill in a PDF form", mode="semantic")

    assert [(r["type"], r["name"]) for r in result] == [("tool", "demo.pdf_text"), ("skill", "pdf"), ("tool", "demo.echo")]
    skill = result[1]
    assert skill["skill_id"] == "docs.pdf" and "schema" not in skill
    assert "core.activate_skill" in skill["note"] and skill["description"] == PDF.description
    assert [c.kwargs["search_types"] for c in store.search_functions.call_args_list] == [["tool"], ["workflow"], ["skill"]]


def test_a_skill_outside_the_turn_list_is_not_shown() -> None:
    store = _store({"skill": [_skill_hit("beta.secret", 0.09), _skill_hit("docs.xlsx", 0.05), _skill_hit("docs.pdf", 0.04)]})
    # beta.secret is installed for another tenant; docs.xlsx is installed but not in this turn's list.
    result = _search(_motet(store, ["docs.pdf", "beta.secret"]), "fill a PDF form", mode="semantic")

    assert [r["skill_id"] for r in result if r["type"] == "skill"] == ["docs.pdf"]


def test_with_no_turn_list_the_search_asks_for_no_skills() -> None:
    store = _store({"skill": [_skill_hit("docs.pdf", 0.09)]})
    result = _search(_motet(store, []), "fill a PDF form", mode="semantic")

    assert all(r["type"] != "skill" for r in result)
    assert ["skill"] not in [c.kwargs["search_types"] for c in store.search_functions.call_args_list]


def test_a_wall_of_close_tools_does_not_hide_a_skill_but_a_weak_skill_is_cut() -> None:
    tools = [{"type": "tool", "name": n, "similarity_score": 0.08} for n in ("demo.pdf_text", "demo.echo")]
    store = _store({"tool": tools, "skill": [_skill_hit("docs.pdf", 0.05), _skill_hit("docs.xlsx", 0.03)]})
    result = _search(_motet(store, ["docs.pdf", "docs.xlsx"]), "fill a PDF form", mode="semantic", limit=1)

    assert [r["name"] for r in result] == ["demo.pdf_text", "pdf"]


def test_the_skill_group_is_capped_at_three() -> None:
    tools = [{"name": f"t{i}", "type": "tool"} for i in range(3)]
    skills = [{"name": f"s{i}", "type": "skill"} for i in range(5)]
    workflows = [{"name": "workflow_w", "type": "workflow"}]
    assembled = tools_search_mod.assemble_typed_results(tools, workflows, skills, limit=10)
    assert [it["name"] for it in assembled] == ["t0", "workflow_w", "s0", "s1", "s2", "t1", "t2"]


def test_the_lexical_path_matches_the_turn_list() -> None:
    result = _search(_motet(None, ["docs.pdf", "docs.xlsx"]), "spreadsheet", mode="lexical")

    assert [(r["type"], r["skill_id"]) for r in result] == [("skill", "docs.xlsx")]


def test_tool_policy_marks_tools_and_leaves_skills_alone() -> None:
    from motet.core.oversight import tool_policy

    asked: List[List[str]] = []

    def _deny_all(rules: Any, names: List[str], **_kw: Any) -> List[str]:
        asked.append(list(names))
        return list(names)

    store = _store({"tool": [{"type": "tool", "name": "demo.echo", "similarity_score": 0.08}],
                    "skill": [_skill_hit("docs.pdf", 0.07)]})
    with patch.object(tool_policy, "tenant_rules", return_value=["deny *"]), \
            patch.object(tool_policy, "denied_tools", side_effect=_deny_all):
        result = _search(_motet(store, ["docs.pdf"]), "fill a PDF form", mode="semantic")

    assert result[0]["name"] == "demo.echo" and result[0]["blocked"] is True
    assert result[1]["type"] == "skill" and "blocked" not in result[1]
    assert asked == [["demo.echo"]]


def test_unknown_tool_name_matches_leave_skills_out() -> None:
    store = _store({"tool": [{"type": "tool", "name": "demo.pdf_text", "similarity_score": 0.08}],
                    "skill": [_skill_hit("docs.pdf", 0.07)]})
    with patch.object(tools_search_mod, "get_motet_context_optional", return_value=_motet(store, ["docs.pdf"])):
        matches = tools_search_mod.catalog_matches_for_name(_registry(), "pdf")

    assert [m["name"] for m in matches] == ["demo.pdf_text"]
    assert all(c.kwargs["search_types"] != ["skill"] for c in store.search_functions.call_args_list)
