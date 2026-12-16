"""
Motet - Links Between a Bundle's Skills and Required Programs Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    Unit tests for how a published skill set runs as written: the SDK's
    reading of links between skills and required programs
    (``motet_sdk.skill_links``); the lint's warnings for broken links and
    ``generate-skills``, its refusal of a program the stack does not carry,
    and its warning (not error) for nested ``metadata``; the catalog's
    ``links`` and ``requires_bins``; the workspace placing linked siblings
    (``skill_files_with_links``) and activation naming them.

Dependencies:
    - pytest: Test framework
    - motet_sdk.skill_links: the reader
    - motet.core.bundles.bundle_lint / bundle_catalog: lint and catalog
    - motet.core.skills.assembly / motet.core.tools.builtin.shell_common: placement and activation
    - motet.core.execution.image_stacks: what a stack carries

Usage:
    pytest tests/unit/sdk/test_skill_links.py

Notes:
    - The fixture is shaped like the gws CLI's published set: API skills
      that read ``../gws-shared/SKILL.md`` and declare
      ``metadata.openclaw.requires.bins: [gws]``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict

import pytest

from motet.core.bundles.bundle_catalog import _extract_bundle_catalog
from motet.core.bundles.bundle_lint import _lint_bundle, _lint_skill_links
from motet.core.execution.image_stacks import resolve_image_stack
from motet_sdk import skill_links

MANIFEST = b'format_version: "1"\ntype: skills\nnamespace: gws\nname: gws\nversion: "1.0.0"\ndescription: gws\npermissions: {}\n'
SHARED = b"---\nname: gws-shared\ndescription: Auth and global flags for gws.\n---\nRun `gws auth status`.\n"
DRIVE = (b"---\nname: gws-drive\ndescription: Google Drive with the gws CLI.\nmetadata:\n  openclaw:\n"
         b"    requires:\n      bins: [gws]\n---\nRead `../gws-shared/SKILL.md` for auth, global flags, and security "
         b"rules. If missing, run `gws generate-skills` to create it.\nSee [recipes](../recipe-share/SKILL.md).\n")
RECIPE = b"---\nname: recipe-share\ndescription: Share a file.\n---\nUse [drive](../gws-drive/SKILL.md).\n"


def _bundle(**extra: bytes) -> Dict[str, bytes]:
    files = {"manifest.yaml": MANIFEST, "skills/gws-shared/SKILL.md": SHARED, "skills/gws-drive/SKILL.md": DRIVE,
             "skills/recipe-share/SKILL.md": RECIPE}
    files.update({k.replace("__", "/").replace("_md", ".md"): v for k, v in extra.items()})
    return files


# --- the SDK reader ---

def test_links_to_siblings_are_found_and_broken_ones_named() -> None:
    files = _bundle(**{"skills__gws-drive__notes_md": b"Also `../nowhere/SKILL.md` and [x](../../etc/passwd)."})
    links, broken = skill_links.skill_links(files, "skills/gws-drive")
    assert links == ["gws-shared", "recipe-share"]
    assert sorted(t for _f, t in broken) == ["../../etc/passwd", "../nowhere/SKILL.md"]


def test_a_link_back_into_the_skill_is_not_a_sibling() -> None:
    files = _bundle(**{"skills__gws-drive__ref__a_md": b"See `../SKILL.md`."})
    assert skill_links.skill_links(files, "skills/gws-drive")[0] == ["gws-shared", "recipe-share"]


def test_links_close_transitively_without_cycles_and_capped() -> None:
    direct = {"a": ["b"], "b": ["c", "a"], "c": ["d"], "d": []}
    assert skill_links.linked_closure(direct, "a") == ["b", "c", "d"]
    assert skill_links.linked_closure(direct, "a", limit=2) == ["b", "c"]


def test_required_programs_from_both_keys() -> None:
    nested = {"metadata": {"openclaw": {"requires": {"bins": ["gws", "jq"]}}, "requires-bins": "git, gws"}}
    assert skill_links.required_programs(nested) == ["gws", "jq", "git"]
    assert skill_links.required_programs({"metadata": {"requires-bins": "rm -rf /;"}}) == ["rm"]
    assert skill_links.required_programs({}) == []


def test_generate_skills_is_noticed() -> None:
    assert skill_links.generates_skills(_bundle(), "skills/gws-drive")
    assert not skill_links.generates_skills(_bundle(), "skills/gws-shared")


# --- the lint ---

def test_lint_warns_on_broken_links_and_generate_skills_and_refuses_a_missing_program() -> None:
    # The code stack carries gws; kubectl is a program it does not.
    drive = DRIVE.replace(b"bins: [gws]", b"bins: [gws, kubectl]")
    errors = _lint_skill_links(_bundle(**{"config__exec.yaml": b"base_image_stack: code\n",
                                          "skills__gws-drive__SKILL_md": drive,
                                          "skills__gws-drive__more_md": b"`../gone/SKILL.md`"}))
    by = {(e.severity, e.message.split(";")[0]) for e in errors}
    assert ("warning", "'../gone/SKILL.md' leaves the bundle or names no skill in it") in by
    assert any(s == "warning" and "generate-skills" in m for s, m in by)
    assert any(s == "error" and m == "the skill needs kubectl, which the code stack does not carry" for s, m in by)
    assert not any(s == "error" and "needs gws" in m for s, m in by)


def test_a_program_the_stack_carries_passes() -> None:
    drive = DRIVE.replace(b"bins: [gws]", b"bins: [git, pdftotext]")
    errors = _lint_skill_links(_bundle(**{"config__exec.yaml": b"base_image_stack: code\n",
                                          "skills__gws-drive__SKILL_md": drive}))
    assert [e for e in errors if e.severity == "error"] == []


def test_the_default_skill_stack_is_checked_when_none_is_named() -> None:
    drive = DRIVE.replace(b"bins: [gws]", b"bins: [git]")
    errors = _lint_skill_links(_bundle(**{"skills__gws-drive__SKILL_md": drive}))
    assert any(e.severity == "error" and "python-minimal stack" in e.message for e in errors)


def test_nested_metadata_is_a_warning_so_the_set_lints_with_only_the_program_error() -> None:
    drive = DRIVE.replace(b"bins: [gws]", b"bins: [kubectl]")
    passed, errors = _lint_bundle(_bundle(**{"config__exec.yaml": b"base_image_stack: code\n",
                                             "skills__gws-drive__SKILL_md": drive}))
    fatal = [e.message for e in errors if e.severity == "error"]
    assert fatal == ["the skill needs kubectl, which the code stack does not carry; name a stack that does "
                     "(base_image_stack or runtime_capabilities)"]
    assert any("must be string-to-string" in e.message for e in errors if e.severity == "warning")
    assert not any("not a safe skill-relative path" in e.message for e in errors)


def test_a_stack_carries_its_programs_but_resolution_still_counts_capabilities() -> None:
    code = resolve_image_stack("code")
    office = resolve_image_stack("python-office")
    assert code is not None and office is not None
    assert code.carries("git") and code.carries("pdftotext") and code.carries("uv") and code.carries("gws")
    assert not code.carries("kubectl")
    assert office.carries("uv") and "uv" not in office.capabilities


# --- the catalog ---

def test_the_catalog_records_links_and_programs() -> None:
    skills = {s["dir"]: s for s in _extract_bundle_catalog("gws", _bundle())["skills"]}
    assert skills["gws-drive"]["links"] == ["gws-shared", "recipe-share"]
    assert skills["gws-drive"]["requires_bins"] == ["gws"]
    assert "links" not in skills["gws-shared"] and "requires_bins" not in skills["gws-shared"]


# --- the workspace and the activation ---

def _write(root: Path, files: Dict[str, bytes]) -> Path:
    for rel, data in files.items():
        if rel.startswith("skills/"):
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    return root / "skills"


def test_the_workspace_places_linked_siblings_beside_the_skill(tmp_path: Path) -> None:
    from motet.core.tools.builtin.shell_common import skill_files_with_links

    skills = _write(tmp_path, _bundle(**{"skills__unrelated__SKILL_md": b"---\nname: unrelated\ndescription: x\n---\n"}))
    placed = sorted(f.path for f in skill_files_with_links(skills / "gws-drive", "gws-drive"))
    assert placed == ["/scratch/skills/gws-drive/SKILL.md", "/scratch/skills/gws-shared/SKILL.md",
                      "/scratch/skills/recipe-share/SKILL.md"]


def test_activation_names_linked_skills_without_loading_them(tmp_path: Path) -> None:
    from motet.core.skills.assembly import activate_skill_record
    from motet.core.skills.registry import RegisteredSkill

    skills = _write(tmp_path, _bundle())
    rec = RegisteredSkill(skill_id="gws.gws-drive", bundle_id="gws", name="gws-drive", description="Drive",
                          skill_md_path=skills / "gws-drive" / "SKILL.md", source="bundle", bundle_version="v1")
    message, _ref, payload = activate_skill_record(rec)
    assert "<linked_skills><skill>gws-shared</skill><skill>recipe-share</skill></linked_skills>" in message.content
    assert "Run `gws auth status`" not in message.content
    assert payload["execution"]["linked_skills"] == ["gws-shared", "recipe-share"]


@pytest.mark.parametrize("name", ["gws-shared"])
def test_a_skill_without_links_places_only_itself(tmp_path: Path, name: str) -> None:
    from motet.core.tools.builtin.shell_common import skill_files_with_links

    skills = _write(tmp_path, _bundle())
    assert [f.path for f in skill_files_with_links(skills / name, name)] == [f"/scratch/skills/{name}/SKILL.md"]
