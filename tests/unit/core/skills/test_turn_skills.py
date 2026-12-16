"""
Motet - unit tests for the per-turn skill list

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-28

Description:
    The turn's skill list (``motet.core.skills.turn_skills``) and the tools
    held to it: bundle skills filtered by the install's tenant and project,
    the agent's selection, refusals that name the cause from
    ``core.activate_skill`` and ``core.skill_shell``, the loop's
    schemas with ``name`` as an enum of the list (free text past the catalog
    cut-off) and a warning when the gate empties a list of only skill
    tools, and the prompt catalog's cut-off: an allowlist and a small
    discovered set are listed, a larger discovered set gets one line pointing
    at ``core.tools_search``.

Dependencies:
    - pytest
    - motet.core.skills.turn_skills, registry
    - motet.core.tools.builtin.activate_skill, skill_shell

Usage:
    pytest tests/unit/core/skills/test_turn_skills.py -q

Notes:
    - Each test registers skills under its own bundle ids and removes them,
      because the skill registry is process-wide.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
from structlog.testing import capture_logs

from motet.core.skills.registry import RegisteredSkill, get_skill_registry
from motet.core.skills.turn_skills import (
    SkillRefused,
    build_turn_skills,
    offered_skill_tools,
    turn_skills_from_metadata,
)
from motet.core.types import CanonicalToolSchema

_BUNDLES = ("ts-globex", "ts-shared", "ts-acme", "ts-sales")


def _skill(tmp_path: Path, bundle_id: str, name: str, targeting: Any = None) -> RegisteredSkill:
    md = tmp_path / bundle_id / "skills" / name / "SKILL.md"
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(f"---\nname: {name}\ndescription: The {name} skill.\n---\n\nBody of {name}.\n", encoding="utf-8")
    rec = RegisteredSkill(
        skill_id=f"{bundle_id}.{name}",
        bundle_id=bundle_id,
        name=name,
        description=f"The {name} skill.",
        skill_md_path=md,
        targeting=targeting,
    )
    get_skill_registry().register(rec)
    return rec


@pytest.fixture
def installed(tmp_path: Path) -> Iterator[Dict[str, RegisteredSkill]]:
    """globex's own skill, a shared install, acme's own, and one for acme's sales project only."""
    skills = {
        "globex": _skill(tmp_path, "ts-globex", "kumquat", {"tenant_ids": ["globex"], "project_ids": []}),
        "shared": _skill(tmp_path, "ts-shared", "pdf", {"tenant_ids": [], "project_ids": []}),
        "acme": _skill(tmp_path, "ts-acme", "docx", {"tenant_ids": ["acme"], "project_ids": []}),
        "sales": _skill(tmp_path, "ts-sales", "forecast", {"tenant_ids": ["acme"], "project_ids": ["sales"]}),
    }
    yield skills
    for bundle_id in _BUNDLES:
        get_skill_registry().unregister_bundle(bundle_id)


class _Motet:
    def __init__(self, skill_ids: List[str], tenant_id: str = "acme", project_id: str = "default") -> None:
        self.metadata: Dict[str, Any] = {"turn_skill_ids": list(skill_ids)}
        self.tenant_id = tenant_id
        self.project_id = project_id
        self.artifact_store = object()


def test_discovery_lists_only_skills_installed_for_the_scope(installed: Dict[str, RegisteredSkill]) -> None:
    acme = build_turn_skills(None, discovery_mode=True, tenant_id="acme", project_id="default")
    sales = build_turn_skills(None, discovery_mode=True, tenant_id="acme", project_id="sales")

    assert {"ts-shared.pdf", "ts-acme.docx"} <= set(acme.ids)
    assert "ts-globex.kumquat" not in acme.ids
    assert "ts-sales.forecast" not in acme.ids
    assert "ts-sales.forecast" in sales.ids


def test_allowlist_cannot_reach_another_tenants_skill(installed: Dict[str, RegisteredSkill]) -> None:
    turn = build_turn_skills(["ts-globex.kumquat", "ts-acme.docx"], tenant_id="acme", project_id="default")

    assert turn.ids == ("ts-acme.docx",)


def test_no_selection_lists_nothing(installed: Dict[str, RegisteredSkill]) -> None:
    assert build_turn_skills(None, tenant_id="acme", project_id="default").skills == ()


@pytest.mark.parametrize(
    ("wanted", "cause"),
    [
        ("kumquat", "skill 'kumquat' is not installed for this tenant or project"),
        ("ts-sales.forecast", "skill 'ts-sales.forecast' is not installed for this tenant or project"),
        ("docx", "skill 'docx' is not in this agent's skill catalog"),
        ("no-such-skill", "no skill 'no-such-skill' is installed"),
    ],
)
def test_resolve_refuses_with_the_cause(installed: Dict[str, RegisteredSkill], wanted: str, cause: str) -> None:
    turn = build_turn_skills(["ts-shared.pdf"], tenant_id="acme", project_id="default")

    with pytest.raises(SkillRefused) as refused:
        turn.resolve(wanted)

    assert str(refused.value) == f"{cause}; this turn's skills: pdf"


def test_resolve_by_name_or_id(installed: Dict[str, RegisteredSkill]) -> None:
    turn = build_turn_skills(["ts-shared.pdf"], tenant_id="acme", project_id="default")

    assert turn.resolve("PDF").skill_id == "ts-shared.pdf"
    assert turn.resolve("ts-shared.pdf").skill_id == "ts-shared.pdf"


def test_metadata_list_is_rechecked_for_the_callers_scope(installed: Dict[str, RegisteredSkill]) -> None:
    """A stamped id for another tenant's skill does not survive the rebuild."""
    turn = turn_skills_from_metadata(
        {"turn_skill_ids": ["ts-globex.kumquat", "ts-shared.pdf"]}, tenant_id="acme", project_id="default"
    )

    assert turn.ids == ("ts-shared.pdf",)
    assert turn_skills_from_metadata({}, tenant_id="acme", project_id="default").skills == ()
    assert turn_skills_from_metadata({"turn_skill_ids": "ts-shared.pdf"}, tenant_id="acme", project_id="default").skills == ()


def test_activate_skill_refuses_outside_the_catalog(monkeypatch, installed: Dict[str, RegisteredSkill]) -> None:
    from motet.core.tools.builtin import activate_skill

    monkeypatch.setattr(activate_skill, "get_motet_context_optional", lambda: _Motet(["ts-shared.pdf"]))

    outside = activate_skill.run({"name": "docx"})
    other_tenant = activate_skill.run({"name": "kumquat"})
    listed = activate_skill.run({"name": "pdf"})

    assert outside["status"] == "error"
    assert "not in this agent's skill catalog" in outside["error"]
    assert other_tenant["status"] == "error"
    assert "not installed for this tenant or project" in other_tenant["error"]
    assert listed["status"] == "success"
    assert listed["result"]["skill_id"] == "ts-shared.pdf"


def test_activate_skill_refuses_without_a_turn_list(monkeypatch, installed: Dict[str, RegisteredSkill]) -> None:
    from motet.core.tools.builtin import activate_skill

    monkeypatch.setattr(activate_skill, "get_motet_context_optional", lambda: _Motet([], tenant_id="globex"))

    result = activate_skill.run({"name": "kumquat"})

    assert result["status"] == "error"
    assert "this turn has no skills" in result["error"]


def test_skill_shell_refuses_a_skill_outside_the_list(
    monkeypatch, installed: Dict[str, RegisteredSkill]
) -> None:
    from motet.core.tools.builtin import skill_shell

    monkeypatch.setattr(
        skill_shell, "get_motet_context_optional", lambda: _Motet(["ts-shared.pdf", "ts-acme.docx"])
    )

    other_tenant = skill_shell.run({"command": "true", "skill_id": "ts-globex.kumquat"})
    unnamed = skill_shell.run({"command": "true"})

    assert other_tenant["status"] == "error"
    assert "not installed for this tenant or project" in other_tenant["error"]
    assert unnamed["status"] == "error"
    assert "pass skill_id" in unnamed["error"]


def _schema(name: str) -> CanonicalToolSchema:
    return CanonicalToolSchema(
        name=name,
        json_schema={"type": "object", "properties": {"name": {"type": "string", "description": "d"}}},
    )


def test_offered_schemas_make_name_an_enum_of_the_list() -> None:
    schemas = [_schema("core.activate_skill"), _schema("core.web_search"), _schema("core.skill_shell")]

    offered = offered_skill_tools(schemas, {"turn_skill_ids": ["ts-shared.pdf", "project.docx"]})

    assert offered is not None
    activate = next(s for s in offered if s.name == "core.activate_skill")
    assert activate.json_schema["properties"]["name"] == {"type": "string", "description": "d", "enum": ["pdf", "docx"]}
    assert "enum" not in schemas[0].json_schema["properties"]["name"]  # the input is not changed
    assert [s.name for s in offered] == [s.name for s in schemas]


def test_offered_schemas_drop_skill_tools_without_a_list() -> None:
    schemas: List[Any] = [
        {"name": "core.activate_skill", "json_schema": {"properties": {}}},
        _schema("core.skill_shell"),
        _schema("core.web_search"),
    ]

    offered = offered_skill_tools(schemas, {"turn_skill_ids": []})

    assert [s["name"] if isinstance(s, dict) else s.name for s in offered or []] == ["core.web_search"]
    assert offered_skill_tools(None, {"turn_skill_ids": []}) is None


def test_a_list_of_only_skill_tools_without_a_turn_list_warns() -> None:
    """A sub-agent caged to a skill tool, with no skill list, runs without tools: say so."""
    with capture_logs() as logs:
        offered = offered_skill_tools([_schema("core.skill_file_read")], {"agent_id": "core.default.spawn-1"})

    assert offered == []
    warned = [e for e in logs if e["event"] == "skill_tools_withheld_no_turn_skills"]
    assert len(warned) == 1
    assert warned[0]["log_level"] == "warning"
    assert warned[0]["withheld"] == ["core.skill_file_read"]
    assert warned[0]["agent_id"] == "core.default.spawn-1"


def test_dropping_skill_tools_from_a_wider_list_does_not_warn() -> None:
    with capture_logs() as logs:
        offered = offered_skill_tools([_schema("core.skill_shell"), _schema("core.web_search")], {})

    assert [s.name for s in offered or []] == ["core.web_search"]
    assert not [e for e in logs if e["event"] == "skill_tools_withheld_no_turn_skills"]


def test_offered_dict_schema_gets_the_enum() -> None:
    schema = {"name": "core.activate_skill", "json_schema": {"properties": {}}}

    offered = offered_skill_tools([schema], {"turn_skill_ids": ["b.pdf"]})

    assert offered == [
        {"name": "core.activate_skill", "json_schema": {"properties": {"name": {"type": "string", "enum": ["pdf"]}}}}
    ]


def test_offered_schema_name_is_free_text_past_the_catalog_cut_off() -> None:
    schema = _schema("core.activate_skill")
    ids = ["b.pdf", "b.docx"]

    listed = offered_skill_tools([schema], {"turn_skill_ids": ids, "turn_skill_catalog_listed": True})
    searched = offered_skill_tools([schema], {"turn_skill_ids": ids, "turn_skill_catalog_listed": False})

    assert listed is not None and listed[0].json_schema["properties"]["name"]["enum"] == ["pdf", "docx"]
    assert searched == [schema]


def test_the_catalog_lists_an_allowlist_and_a_small_discovered_set(installed: Dict[str, RegisteredSkill]) -> None:
    from motet.core.config import Config
    from motet.core.skills.assembly import build_skill_catalog_for_turn

    discovered = build_turn_skills(None, discovery_mode=True, tenant_id="acme", project_id="sales",
                                   config=Config(skill_catalog_max_listed=5))
    allowlisted = build_turn_skills(["ts-acme.docx", "ts-shared.pdf"], discovery_mode=True,
                                    tenant_id="acme", project_id="sales", config=Config(skill_catalog_max_listed=1))
    assert discovered.catalog_listed and allowlisted.catalog_listed

    [listed], refs = build_skill_catalog_for_turn(discovered)
    assert "<available_skills>" in listed.content and len(refs) == len(discovered.skills)

    [still_listed], _ = build_skill_catalog_for_turn(allowlisted)
    assert "<name>docx</name>" in still_listed.content and "<name>pdf</name>" in still_listed.content


def test_past_the_cut_off_a_discovered_set_gets_a_one_line_note(installed: Dict[str, RegisteredSkill]) -> None:
    from motet.core.config import Config
    from motet.core.skills.assembly import build_skill_catalog_for_turn

    discovered = build_turn_skills(None, discovery_mode=True, tenant_id="acme", project_id="sales",
                                   config=Config(skill_catalog_max_listed=1))
    assert not discovered.catalog_listed
    [note], refs = build_skill_catalog_for_turn(discovered)

    assert refs == [] and "\n" not in note.content
    assert "core.tools_search" in note.content and "core.activate_skill" in note.content
    assert "<skill>" not in note.content and note.metadata["content_kind"] == "agent_skill_catalog"


def test_the_checkpoint_keeps_whether_the_catalog_was_listed() -> None:
    from types import SimpleNamespace

    from motet.core.skills.turn_skills import skill_checkpoint_fields, stamp_skill_checkpoint_fields

    fields = skill_checkpoint_fields({"turn_skill_ids": ["b.pdf"], "turn_skill_catalog_listed": False})
    assert fields["turn_skill_catalog_listed"] is False
    metadata: Dict[str, Any] = {}
    stamp_skill_checkpoint_fields(metadata, SimpleNamespace(**fields))
    assert metadata["turn_skill_catalog_listed"] is False and metadata["turn_skill_ids"] == ["b.pdf"]
