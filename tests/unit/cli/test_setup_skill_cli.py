"""
Motet - Setup Skill CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Unit tests for ``motet setup skill``, which copies the ``motet`` agent
    skill packaged in motet-sdk (``motet_sdk/agent_skill/motet/``) into
    ``~/.claude/skills/motet/`` or ``<DIR>/.claude/skills/motet/``. Covers the
    default and ``--project`` targets, that every packaged file arrives
    byte-for-byte, the refusal to replace an existing folder without
    ``--force``, the swap with ``--force``, and the ``--json`` result and
    failure documents.

Dependencies:
    - pytest: fixtures (tmp_path, monkeypatch)
    - click.testing: CliRunner against the root group, so the output contract applies
    - importlib.resources: the packaged skill the installed copy is compared with

Usage:
    pytest tests/unit/cli/test_setup_skill_cli.py -q

Notes:
    - ``HOME`` is pointed at ``tmp_path`` so the default target never touches
      the real ``~/.claude``.
"""

from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path
from typing import Dict

import pytest
from click.testing import CliRunner

from motet_sdk.cli import main_group

pytestmark = pytest.mark.unit

PACKAGED = Path(str(files("motet_sdk").joinpath("agent_skill", "motet")))


def _packaged_files() -> Dict[str, bytes]:
    return {p.relative_to(PACKAGED).as_posix(): p.read_bytes()
            for p in PACKAGED.rglob("*") if p.is_file() and p.suffix == ".md"}


def _installed_files(root: Path) -> Dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    return home_dir


def test_installs_into_home_by_default(home: Path) -> None:
    """With no --project the skill lands in ~/.claude/skills/motet with every packaged file."""
    result = CliRunner().invoke(main_group, ["setup", "skill"])

    assert result.exit_code == 0, result.output
    target = home / ".claude" / "skills" / "motet"
    assert _installed_files(target) == _packaged_files()
    assert "SKILL.md" in _installed_files(target)
    assert any(name.startswith("references/") for name in _installed_files(target))
    assert f"Installed the motet agent skill at {target}" in result.output


def test_project_installs_under_the_project(home: Path, tmp_path: Path) -> None:
    """--project DIR installs into DIR/.claude/skills/motet and leaves home alone."""
    project = tmp_path / "repo"
    project.mkdir()

    result = CliRunner().invoke(main_group, ["setup", "skill", "--project", str(project), "--json"])

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    target = project / ".claude" / "skills" / "motet"
    assert doc == {"path": str(target), "files": sorted(doc["files"]), "replaced": False}
    assert set(doc["files"]) == set(_packaged_files())
    assert _installed_files(target) == _packaged_files()
    assert not (home / ".claude").exists()


def test_project_must_exist(home: Path, tmp_path: Path) -> None:
    """A --project folder that does not exist is a usage error."""
    result = CliRunner().invoke(main_group, ["setup", "skill", "--project", str(tmp_path / "nope"), "--json"])

    assert result.exit_code == 2
    assert json.loads(result.output)["error"]["kind"] == "usage"


def test_refuses_to_replace_without_force(home: Path) -> None:
    """An existing folder is left as it is and the failure is kind input with a --force hint."""
    target = home / ".claude" / "skills" / "motet"
    target.mkdir(parents=True)
    (target / "mine.md").write_text("keep me")

    result = CliRunner().invoke(main_group, ["setup", "skill", "--json"])

    assert result.exit_code == 1
    error = json.loads(result.output)["error"]
    assert error["kind"] == "input"
    assert error["details"] == {"path": str(target)}
    assert "--force" in error["hint"]
    assert _installed_files(target) == {"mine.md": b"keep me"}


def test_refusal_in_text_mode_exits_non_zero(home: Path) -> None:
    """Without --json the refusal prints Error: on stderr and exits 1."""
    (home / ".claude" / "skills" / "motet").mkdir(parents=True)

    result = CliRunner().invoke(main_group, ["setup", "skill"])

    assert result.exit_code == 1
    assert "already exists" in result.output
    assert "--force" in result.output


def test_force_replaces_the_folder(home: Path) -> None:
    """--force swaps in a clean copy: stale files go, no staging folder is left behind."""
    skills = home / ".claude" / "skills"
    target = skills / "motet"
    target.mkdir(parents=True)
    (target / "stale.md").write_text("old")
    (target / "SKILL.md").write_text("old skill")

    result = CliRunner().invoke(main_group, ["setup", "skill", "--force", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["replaced"] is True
    assert _installed_files(target) == _packaged_files()
    assert [p.name for p in skills.iterdir()] == ["motet"]


def test_force_replaces_a_symlink_without_following_it(home: Path, tmp_path: Path) -> None:
    """With --force a symlinked skill folder is replaced by a real folder; its target is untouched."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "SKILL.md").write_text("linked")
    skills = home / ".claude" / "skills"
    skills.mkdir(parents=True)
    (skills / "motet").symlink_to(elsewhere, target_is_directory=True)

    result = CliRunner().invoke(main_group, ["setup", "skill", "--force"])

    assert result.exit_code == 0, result.output
    assert not (skills / "motet").is_symlink()
    assert _installed_files(skills / "motet") == _packaged_files()
    assert (elsewhere / "SKILL.md").read_text() == "linked"


def test_a_file_in_the_way_is_not_replaced(home: Path) -> None:
    """A plain file at the target is refused even with --force."""
    skills = home / ".claude" / "skills"
    skills.mkdir(parents=True)
    (skills / "motet").write_text("not a folder")

    result = CliRunner().invoke(main_group, ["setup", "skill", "--force", "--json"])

    assert result.exit_code == 1
    assert json.loads(result.output)["error"]["kind"] == "input"
    assert (skills / "motet").read_text() == "not a folder"
