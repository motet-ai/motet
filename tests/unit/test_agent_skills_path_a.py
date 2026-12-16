"""
Motet - Agent Skills Unit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-22

Description:
    Unit tests for agent skills: SKILL.md parsing, the skill registry,
    bundle skill catalog extraction, a declarative bundle load registering
    a code-free bundle's skills, per-turn skill catalog assembly,
    filesystem skills and ``LLMRequest.skill_refs``. ``core.skill_shell``
    has its own tests in ``tests/unit/tools/builtin/test_skill_shell.py``.

Dependencies:
    - pytest: test framework
    - motet.core.skills: parser, registry and catalog assembly
    - motet.core.bundles.bundle_reload / bundle_catalog: bundle skill loading

Usage:
    pytest tests/unit/test_agent_skills_path_a.py -q

Notes:
    - Skill slugs are unique per test because discovery lists every skill in
      the process-wide registry.
    - Skill tools read the turn's skill ids from command metadata
      (``turn_skill_ids``); the per-turn list's own tests live in
      ``tests/unit/core/skills/test_turn_skills.py``.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest


def _clear_image_stack_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop operator/test-runner image-stack pins so capability lint uses builtins."""
    for key in list(os.environ):
        if key.startswith("MOTET_IMAGE_STACK_"):
            monkeypatch.delenv(key, raising=False)

class _TurnMotet:
    """A command context whose metadata carries a turn's skill ids."""

    def __init__(self, skill_ids, *, tenant_id="tenant-a", project_id="motet-a"):  # noqa: ANN001
        self.metadata = {"turn_skill_ids": list(skill_ids)}
        self.tenant_id = tenant_id
        self.project_id = project_id


SKILL_MD = """---
name: demo-skill
description: Use this skill when the user asks about bananas or tropical fruit.
---

## Steps
Always mention potassium briefly.
"""

# Slug must be unique vs other tests' global registry entries (discovery lists all skills).
SKILL_MD_DISCOVER_NO_ALLOWLIST = """---
name: discover-no-allowlist-skill
description: Use this skill when the user asks about bananas or tropical fruit.
---

## Steps
Always mention potassium briefly.
"""


def test_parse_skill_markdown_text_roundtrip() -> None:
    from motet.core.skills.parser import parse_skill_markdown_text

    doc = parse_skill_markdown_text(SKILL_MD, source_hint="inline")
    assert doc.name == "demo-skill"
    assert "bananas" in doc.description.lower()
    assert "potassium" in doc.body.lower()


def test_parse_skill_markdown_text_loads_a_non_slug_name_with_an_issue() -> None:
    from motet.core.skills.parser import parse_skill_markdown_text

    doc = parse_skill_markdown_text(
        "---\nname: Demo_Skill\ndescription: Valid description text.\n---\n\n# Skill\n",
        source_hint="inline",
    )
    assert doc.name == "Demo_Skill"
    assert any("field 'name' must use lowercase letters" in issue for issue in doc.issues)


def test_parse_skill_markdown_text_coerces_scalar_metadata() -> None:
    from motet.core.skills.parser import parse_skill_markdown_text

    doc = parse_skill_markdown_text(
        """---
name: demo-skill
description: Valid description text.
metadata:
  team: core
  version: 1.0
  retries: 3
  beta: true
  tags: [a, b]
---

# Skill
""",
        source_hint="inline",
    )
    assert doc.metadata == {"team": "core", "version": "1.0", "retries": "3", "beta": "true"}
    assert any("field 'metadata' must be string-to-string" in issue for issue in doc.issues)


def test_collect_lint_errors_rejects_skill_name_dir_mismatch() -> None:
    from motet.core.bundles.deploy import _collect_lint_errors

    files = {
        "skills/not-demo/SKILL.md": SKILL_MD.encode("utf-8"),
    }
    errors = _collect_lint_errors(files)
    assert any("must match its parent directory" in e.message for e in errors)


def test_collect_lint_errors_rejects_description_too_long() -> None:
    from motet.core.bundles.deploy import _collect_lint_errors

    long_description = "x" * 1025
    skill_md = f"""---
name: demo-skill
description: {long_description}
---

# Demo
"""
    files = {
        "skills/demo-skill/SKILL.md": skill_md.encode("utf-8"),
    }
    errors = _collect_lint_errors(files)
    assert any("field 'description' exceeds 1024 characters" in e.message for e in errors)


def test_build_skill_catalog_for_turn_discloses_metadata_without_body() -> None:
    from motet.core.skills.registry import RegisteredSkill, get_skill_registry
    from motet.core.skills.assembly import build_skill_catalog_for_turn
    from motet.core.skills.turn_skills import build_turn_skills

    reg = get_skill_registry()
    reg.unregister_bundle("test-bundle")
    with tempfile.TemporaryDirectory() as tmp:
        md = Path(tmp) / "SKILL.md"
        md.write_text(SKILL_MD, encoding="utf-8")
        reg.register(
            RegisteredSkill(
                skill_id="test-bundle.demo-skill",
                bundle_id="test-bundle",
                name="demo-skill",
                description="Use this skill when the user asks about bananas or tropical fruit.",
                skill_md_path=md,
                source="bundle",
                bundle_version="abc123",
            )
        )
        turn = build_turn_skills(["test-bundle.demo-skill"], tenant_id=None, project_id=None)
        msgs, refs = build_skill_catalog_for_turn(turn)
        assert len(msgs) == 1
        assert msgs[0].role == "system"
        assert "demo-skill" in msgs[0].content
        assert "bananas" in msgs[0].content.lower()
        assert "potassium" not in msgs[0].content.lower()
        assert msgs[0].metadata.get("content_kind") == "agent_skill_catalog"
        assert len(refs) == 1
        assert refs[0].skill_id == "test-bundle.demo-skill"
        assert refs[0].bundle_id == "test-bundle"
        assert refs[0].content_fingerprint is None
        assert turn.ids == ("test-bundle.demo-skill",)
    reg.unregister_bundle("test-bundle")


def test_assemble_skills_only_activates_direct_skill_mentions() -> None:
    from motet.core.skills.registry import RegisteredSkill, get_skill_registry
    from motet.core.skills.assembly import active_skills_for_turn
    from motet.core.skills.turn_skills import build_turn_skills

    reg = get_skill_registry()
    bundle_id = "rank-bundle"
    reg.unregister_bundle(bundle_id)
    skills = {
        "algorithmic-art": "Use this skill when creating algorithmic art.",
        "brand-guidelines": "Use this skill when applying brand guidelines.",
        "canvas-design": "Use this skill when creating static visual designs.",
        "pdf": "Use this skill whenever the user wants to fill PDF forms or inspect PDF files.",
    }
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name, description in skills.items():
            md = root / name / "SKILL.md"
            md.parent.mkdir()
            md.write_text(
                f"---\nname: {name}\ndescription: {description}\n---\n\n## Steps\nFollow the {name} workflow.\n",
                encoding="utf-8",
            )
            reg.register(
                RegisteredSkill(
                    skill_id=f"{bundle_id}.{name}",
                    bundle_id=bundle_id,
                    name=name,
                    description=description,
                    skill_md_path=md,
                    source="bundle",
                    bundle_version="rank-sha",
                )
            )

        turn = build_turn_skills([f"{bundle_id}.{name}" for name in skills], tenant_id=None, project_id=None)
        generic_msgs, generic_refs = active_skills_for_turn(
            "Inspect this PDF form and fill it out.",
            turn,
            max_skills=3,
        )
        assert generic_msgs == []
        assert generic_refs == []

        prose_msgs, _ = active_skills_for_turn("Use the PDF skill to inspect this form; the pdf skill broke last time.", turn)
        assert prose_msgs == []

        msgs, refs = active_skills_for_turn(
            "/pdf inspect this PDF form and fill it out. First check whether it has fillable form fields.",
            turn,
            max_skills=3,
        )

        assert [ref.skill_id for ref in refs] == [f"{bundle_id}.pdf"]
        assert len(msgs) == 1
        assert msgs[0].metadata.get("skill_id") == f"{bundle_id}.pdf"
        assert "pdf workflow" in msgs[0].content.lower()
    reg.unregister_bundle(bundle_id)


def test_assemble_skills_no_allowlist() -> None:
    from motet.core.skills.assembly import active_skills_for_turn
    from motet.core.skills.turn_skills import build_turn_skills

    msgs, refs = active_skills_for_turn("bananas", build_turn_skills(None, tenant_id=None, project_id=None))
    assert msgs == [] and refs == []


def test_assemble_skills_discovery_mode_without_allowlist() -> None:
    from motet.core.skills.assembly import build_skill_catalog_for_turn
    from motet.core.skills.registry import RegisteredSkill, get_skill_registry
    from motet.core.skills.turn_skills import build_turn_skills

    reg = get_skill_registry()
    reg.unregister_bundle("discover-bundle")
    with tempfile.TemporaryDirectory() as tmp:
        md = Path(tmp) / "SKILL.md"
        md.write_text(SKILL_MD_DISCOVER_NO_ALLOWLIST, encoding="utf-8")
        reg.register(
            RegisteredSkill(
                skill_id="discover-bundle.discover-no-allowlist-skill",
                bundle_id="discover-bundle",
                name="discover-no-allowlist-skill",
                description="Use this skill when the user asks about bananas or tropical fruit.",
                skill_md_path=md,
                source="bundle",
                bundle_version="sha-discover",
            )
        )
        turn = build_turn_skills(None, discovery_mode=True, tenant_id=None, project_id=None)
        msgs, refs = build_skill_catalog_for_turn(turn)
        our_skill_id = "discover-bundle.discover-no-allowlist-skill"
        assert len(msgs) == 1
        ref_by_id = {r.skill_id: r for r in refs}
        assert our_skill_id in ref_by_id
        assert ref_by_id[our_skill_id].bundle_id == "discover-bundle"
        assert ref_by_id[our_skill_id].bundle_version == "sha-discover"
        assert our_skill_id in msgs[0].content
        assert our_skill_id in turn.ids
        # Discovery lists every registered skill; the full suite may preload other bundles.
        assert len(refs) >= 1
    reg.unregister_bundle("discover-bundle")


def test_activate_skill_tool_returns_content_and_resources(monkeypatch) -> None:
    from motet.core.skills.registry import RegisteredSkill, get_skill_registry
    from motet.core.tools.builtin import activate_skill
    from motet.core.tools.builtin.activate_skill import run

    reg = get_skill_registry()
    bundle_id = "activate-bundle"
    reg.unregister_bundle(bundle_id)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "pdf"
        root.mkdir()
        md = root / "SKILL.md"
        md.write_text(
            "---\n"
            "name: pdf\n"
            "description: Use this skill for PDFs.\n"
            "allowed-tools: core.skill_shell\n"
            "---\n\n"
            "## Steps\nUse the PDF workflow.\n",
            encoding="utf-8",
        )
        (root / "scripts").mkdir()
        (root / "scripts" / "inspect.py").write_text("print('ok')\n", encoding="utf-8")
        (root / "scripts" / "__pycache__").mkdir()
        (root / "scripts" / "__pycache__" / "inspect.cpython-312.pyc").write_bytes(b"cache")
        (root / "references").mkdir()
        (root / "references" / "fields.md").write_text("# Fields\n", encoding="utf-8")
        (root / "assets").mkdir()
        (root / "assets" / "sample.txt").write_text("sample\n", encoding="utf-8")
        # A skill's own file by this name is a resource, not command usage.
        (root / "scripts.yaml").write_text("scripts:\n  - name: inspect\n", encoding="utf-8")
        reg.register(
            RegisteredSkill(
                skill_id=f"{bundle_id}.pdf",
                bundle_id=bundle_id,
                name="pdf",
                description="Use this skill for PDFs.",
                skill_md_path=md,
                source="bundle",
                bundle_version="activate-sha",
            )
        )
        monkeypatch.setattr(
            activate_skill, "get_motet_context_optional", lambda: _TurnMotet([f"{bundle_id}.pdf"])
        )
        # The skill's network and credentials are its bundle install's; the card's output lines say them.
        from motet_sdk.exec_config import NetworkPolicy, UpstreamCredential

        asked = []
        monkeypatch.setattr(activate_skill, "skill_network", lambda tenant, rec: asked.append((tenant, rec.bundle_id))
                            or NetworkPolicy("hosts", ("api.deepl.com",)))
        deepl = UpstreamCredential("deepl", "api.deepl.com", "Authorization", "DeepL-Auth-Key")
        monkeypatch.setattr(activate_skill, "skill_credentials", lambda tenant, rec: (deepl,))
        shown = []
        monkeypatch.setattr(activate_skill, "tool_output_sink", lambda: lambda stream, text: shown.append((stream, text)))
        result = run({"name": "pdf"})
        assert result["status"] == "success"
        payload = result["result"]
        assert payload["skill_id"] == f"{bundle_id}.pdf"
        assert asked == [("tenant-a", bundle_id)]
        assert payload["network"] == {
            "mode": "hosts", "hosts": ["api.deepl.com"], "text": "only api.deepl.com",
            "credentials": [{**deepl.as_dict(), "text": "api.deepl.com with the secret deepl (in Authorization)"}]}
        assert shown == [("stdout", "Network: only api.deepl.com\n"
                                    "Uses api.deepl.com with the secret deepl (in Authorization)\n")]
        assert payload["workspace_note"] == activate_skill.workspace_note(payload["network"])
        assert "can reach only api.deepl.com" in payload["workspace_note"]
        assert "Use the PDF workflow" in payload["content"]
        assert set(payload["resources"]) == {
            "assets/sample.txt",
            "references/fields.md",
            "scripts/inspect.py",
            "scripts.yaml",
        }
        assert not any("__pycache__" in resource for resource in payload["resources"])
        assert payload["resource_groups"]["scripts"] == ["scripts/inspect.py"]
        assert payload["resource_groups"]["references"] == ["references/fields.md"]
        assert payload["resource_groups"]["assets"] == ["assets/sample.txt"]
        assert payload["content_kind"] == "agent_skill"
        assert "allowed_tools" not in payload
        assert "script_usage" not in payload and "<script_usage>" not in payload["content"]
        assert "tools" not in payload
        assert payload["execution"]["tool"] == "core.skill_shell"
        # Every skill_shell and skill file call names the skill: the turn may hold many.
        assert payload["execution"]["skill_id"] == f"{bundle_id}.pdf"
        assert f"Pass skill_id {bundle_id}.pdf on every core.skill_shell" in payload["execution"]["guidance"]
        assert f"<skill_id>{bundle_id}.pdf</skill_id>" in payload["content"]
        assert f"with core.skill_shell and skill_id {bundle_id}.pdf" in payload["content"]
        assert payload["execution"]["skill_directory"] == "/scratch/skills/pdf"
        assert payload["execution"]["working_directory"] == "/scratch/skills/pdf"
        assert payload["execution"]["result_contract"]["process_status"] == "succeeded | failed | timed_out"
        assert payload["execution"]["fail_fast_shell_prelude"] == "set -euo pipefail"
        assert "/scratch/outputs" in payload["execution"]["guidance"]
        assert payload["execution"]["outputs_dir"] == "/scratch/outputs"
        assert "set -euo pipefail" in payload["execution"]["guidance"]
        assert "set -euo pipefail" in payload["content"]
        missing = run({"name": "missing"})
        assert missing["status"] == "error"
    reg.unregister_bundle(bundle_id)


def test_collect_lint_errors_warns_on_skill_portability_issues() -> None:
    from motet.core.bundles.deploy import _collect_lint_errors

    files = {
        "skills/pdf/SKILL.md": (
            "---\n"
            "name: pdf\n"
            "description: Use this skill for PDFs.\n"
            "allowed-tools: core.skill_shell\n"
            "---\n\n"
            "Read [missing reference](references/missing.md).\n"
            "Run scripts/missing.py, not /Users/example/local.py.\n"
        ).encode("utf-8"),
        "skills/pdf/scripts/inspect.py": b"import pypdf\nprint('ok')\n",
    }

    errors = _collect_lint_errors(files)
    messages = [err.message for err in errors]

    assert any("allowed-tools" in message and "ignored" in message for message in messages)
    assert any("host-style absolute path" in message for message in messages)
    assert any("Markdown link target" in message and "not found" in message for message in messages)
    assert any("references script 'scripts/missing.py'" in message for message in messages)
    assert any("possible third-party modules ['pypdf']" in message for message in messages)
    assert all(err.severity == "warning" for err in errors)


def test_collect_lint_errors_validates_runtime_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles.deploy import _collect_lint_errors

    _clear_image_stack_env(monkeypatch)
    files = {
        "config/exec.yaml": (
            "runtime_capabilities:\n"
            "  - cuda\n"
            "bootstrap_command: apt-get update\n"
        ).encode("utf-8"),
    }

    errors = _collect_lint_errors(files)
    messages = [err.message for err in errors]

    assert any("No pinned image stack satisfies runtime_capabilities" in message for message in messages)
    assert any("Unknown key 'bootstrap_command'" in message for message in messages)


def test_activate_skill_registered_as_builtin_tool() -> None:
    from motet.core.tools import registry

    assert registry.get("core.activate_skill") is not None
    assert registry.get("core.skill_shell") is not None


def test_filesystem_skills_scan_the_configured_project_root() -> None:
    from motet.core.config import Config
    from motet.core.skills.assembly import build_skill_catalog_for_turn
    from motet.core.skills.filesystem import filesystem_skills
    from motet.core.skills.registry import get_skill_registry
    from motet.core.skills.turn_skills import build_turn_skills

    with tempfile.TemporaryDirectory() as tmp:
        project_root = Path(tmp) / "project"
        project_skill = project_root / ".agents" / "skills" / "pdf"
        project_skill.mkdir(parents=True)
        (project_skill / "SKILL.md").write_text(
            "---\nname: pdf\ndescription: Project PDF skill.\n---\n\nProject body.\n",
            encoding="utf-8",
        )
        cfg = Config(enable_filesystem_skills=True, skill_paths=None, project_root=str(project_root))

        found = filesystem_skills(cfg)

        assert "project.pdf" in [rec.skill_id for rec in found]
        assert get_skill_registry().get("project.pdf") is None  # the scan registers nothing
        turn = build_turn_skills(None, discovery_mode=True, tenant_id=None, project_id=None, config=cfg)
        msgs, refs = build_skill_catalog_for_turn(turn)
        assert any(ref.skill_id == "project.pdf" for ref in refs)
        assert "Project PDF skill" in msgs[0].content
        assert turn.resolve("pdf").skill_id == "project.pdf"


def test_filesystem_skills_off_by_default(tmp_path, monkeypatch) -> None:
    from motet.core.config import Config
    from motet.core.skills.filesystem import filesystem_skills

    monkeypatch.delenv("MOTET_ENABLE_FILESYSTEM_SKILLS", raising=False)
    skill = tmp_path / ".agents" / "skills" / "probe"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: probe\ndescription: Probe.\n---\n", encoding="utf-8")

    assert Config().enable_filesystem_skills is False
    assert filesystem_skills(Config(project_root=str(tmp_path))) == []


def test_extract_bundle_catalog_includes_skills() -> None:
    from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

    files = {
        "manifest.yaml": b"format_version: '1'\ntype: skills\nnamespace: my-bundle\nname: my-bundle\nversion: '1'\n",
        "skills/demo-skill/SKILL.md": SKILL_MD.encode("utf-8"),
    }
    catalog = _extract_bundle_catalog("my-bundle", files)
    assert "skills" in catalog
    assert len(catalog["skills"]) == 1
    row = catalog["skills"][0]
    assert row["id"] == "my-bundle.demo-skill"
    assert row.get("dir_matches_name") is True


def test_load_bundle_registers_skills_on_worker() -> None:
    import shutil

    from motet.core.bundles.bundle_reload import _load_bundle
    from motet.core.bundles.hosting import LOAD_DECLARATIVE
    from motet.core.skills import get_skill_registry

    reg = get_skill_registry()
    bundle_id = "skill-test-bundle"
    reg.unregister_bundle(bundle_id)
    root = Path(tempfile.mkdtemp())
    try:
        bundle_dir = root / bundle_id
        skill_dir = bundle_dir / "skills" / "demo-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
        (bundle_dir / "manifest.yaml").write_text(
            f"format_version: '1'\ntype: skills\nnamespace: {bundle_id}\nname: {bundle_id}\nversion: '1'\n")
        loaded = _load_bundle(bundle_id, bundle_dir, None, "ver1", mode=LOAD_DECLARATIVE)
        sid = f"{bundle_id}.demo-skill"
        assert loaded["skills"] == [sid]
        assert loaded["commands"] == [] and loaded["tools"] == []
        rec = reg.get(sid)
        assert rec is not None
        assert rec.bundle_version == "ver1"
    finally:
        reg.unregister_bundle(bundle_id)
        shutil.rmtree(root, ignore_errors=True)


def test_llm_request_accepts_skill_refs() -> None:
    from motet.core.types import LLMRequest, Message, SkillRef

    req = LLMRequest(
        messages=[Message(role="user", content="hi")],
        skill_refs=[SkillRef(skill_id="b.s", name="s", source="bundle")],
    )
    dumped = req.model_dump(mode="json", exclude_none=True)
    assert dumped["skill_refs"][0]["skill_id"] == "b.s"


@pytest.mark.parametrize("network, says", [
    ({"mode": "none", "hosts": []}, "no internet access, so nothing can be downloaded"),
    ({"mode": "hosts", "hosts": []}, "no internet access, so nothing can be downloaded"),
    ({"mode": "hosts", "hosts": ["registry.npmjs.org"]}, "can reach only registry.npmjs.org"),
    ({"mode": "open", "hosts": []}, "can reach the internet"),
])
def test_the_workspace_note_says_what_the_skills_workspace_can_reach_and_how_to_use_it(network, says) -> None:
    """One note for every skill: a skill written for a laptop says to install what it uses; its workspace already
    has it, and a library is used from a script, not run as a command."""
    from motet.core.tools.builtin import activate_skill

    note = activate_skill.workspace_note(network)
    assert says in note
    assert "preinstalled" in note and "pip list" in note and "npm ls -g" in note
    assert "Read the files this skill's SKILL.md refers to" in note
    assert "not run as a command" in note
