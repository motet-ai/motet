"""
Motet - motet bundle init --type skills --from Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    Unit tests for importing Agent Skills folders with the CLI: from a git
    repository (a local ``file://`` one, pinned to its commit, with
    ``#PATH``), from a zip archive (and a path in it) and from a local folder; the files
    written, ``config/source.yaml``, the ``--network`` choice, ``--json``,
    and the refusals (not a skills bundle, not an empty directory, a bad
    network, a source with no skill).

Dependencies:
    - pytest, click.testing: the runner
    - motet_sdk.cli.bundle: ``bundle init``
    - git on PATH for the git cases (skipped without it)

Usage:
    pytest tests/unit/cli/test_bundle_init_skills_import.py

Notes:
    - Nothing is fetched from the network: the git source is a local repo.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Dict

import pytest
import yaml
from click.testing import CliRunner

from motet_sdk.cli.bundle import bundle_group

PDF = b"---\nname: pdf\ndescription: Fill PDF forms.\n---\nRun `python3 scripts/fill.py`.\n"
DOCX = b"---\nname: docx\ndescription: Word documents.\nlicense: Proprietary\n---\nEdit documents.\n"
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _tree(root: Path, files: Dict[str, bytes]) -> Path:
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    return root


def _git_repo(tmp_path: Path) -> Path:
    repo = _tree(tmp_path / "skills-repo", {"skills/pdf/SKILL.md": PDF, "skills/docx/SKILL.md": DOCX})
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "HOME": str(tmp_path)}
    for args in (["init", "--initial-branch=main"], ["add", "."], ["commit", "-m", "skills"]):
        subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)
    return repo


def _invoke(*args: str) -> object:
    return CliRunner().invoke(bundle_group, ["init", *args], catch_exceptions=False)


@needs_git
def test_a_folder_of_a_git_repository_imports_pinned_to_its_commit(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    out = tmp_path / "pdf-tools"
    result = _invoke(str(out), "--type", "skills", "--from", f"file://{repo}#skills/pdf")
    assert result.exit_code == 0, result.output
    assert (out / "skills/pdf/SKILL.md").read_bytes() == PDF
    assert not (out / "skills/docx").exists()
    source = yaml.safe_load((out / "config/source.yaml").read_text())
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    assert source == {"kind": "git", "url": f"file://{repo}", "ref": "", "commit": commit, "path": "skills/pdf"}
    manifest = yaml.safe_load((out / "manifest.yaml").read_text())
    assert manifest["name"] == "pdf" and manifest["type"] == "skills" and manifest["version"] == "1.0.0"
    assert "motet bundle check" in result.output


@needs_git
def test_every_skill_of_a_repository_with_json(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    out = tmp_path / "office"
    result = _invoke(str(out), "--type", "skills", "--from", f"file://{repo}", "--ref", "main", "--name", "office",
                     "--network", "hosts:api.example.com", "--json")
    assert result.exit_code == 0, result.output
    preview = json.loads(result.output)
    assert [s["name"] for s in preview["skills"]] == ["docx", "pdf"]
    assert next(s for s in preview["skills"] if s["name"] == "docx")["license"] == "Proprietary"
    assert preview["source"]["ref"] == "main"
    assert yaml.safe_load((out / "config/exec.yaml").read_text())["network"] == {"hosts": ["api.example.com"]}


def test_a_zip_archive_imports(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("skills-main/pdf/SKILL.md", PDF)
    archive = tmp_path / "skills.zip"
    archive.write_bytes(buf.getvalue())
    out = tmp_path / "from-zip"
    result = _invoke(str(out), "--type", "skills", "--from", str(archive))
    assert result.exit_code == 0, result.output
    assert (out / "skills/pdf/SKILL.md").read_bytes() == PDF
    source = yaml.safe_load((out / "config/source.yaml").read_text())
    assert source["kind"] == "zip" and source["filename"] == "skills.zip" and len(source["archive_sha256"]) == 64


def test_a_path_in_a_zip_archive_imports_as_the_platform_records_it(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("skills-main/skills/pdf/SKILL.md", PDF)
        z.writestr("skills-main/skills/docx/SKILL.md", DOCX)
    archive = tmp_path / "skills.zip"
    archive.write_bytes(buf.getvalue())
    out = tmp_path / "from-zip-path"
    result = _invoke(str(out), "--type", "skills", "--from", f"{archive}#skills/pdf")
    assert result.exit_code == 0, result.output
    assert (out / "skills/pdf/SKILL.md").read_bytes() == PDF and not (out / "skills/docx").exists()
    source = yaml.safe_load((out / "config/source.yaml").read_text())
    assert (source["kind"], source["filename"], source["path"]) == ("zip", "skills.zip", "skills/pdf")
    assert yaml.safe_load((out / "manifest.yaml").read_text())["name"] == "pdf"
    escaped = CliRunner().invoke(bundle_group, ["init", str(tmp_path / "escaped"), "--type", "skills", "--from",
                                                f"{archive}#../../etc"])
    assert escaped.exit_code != 0 and "leaves the source" in escaped.output


def test_a_local_folder_imports(tmp_path: Path) -> None:
    folder = _tree(tmp_path / "my-skills", {"pdf/SKILL.md": PDF})
    out = tmp_path / "local"
    result = _invoke(str(out), "--type", "skills", "--from", str(folder), "--namespace", "acme")
    assert result.exit_code == 0, result.output
    assert yaml.safe_load((out / "manifest.yaml").read_text())["namespace"] == "acme"
    assert yaml.safe_load((out / "config/exec.yaml").read_text()) == {"base_image_stack": "code", "network": "none"}


@pytest.mark.parametrize("args, message", [
    (["--type", "tools", "--from", "x"], "pass --type skills"),
    (["--type", "skills", "--from", "{folder}", "--network", "everywhere"], "--network must be"),
    (["--type", "skills", "--from", "{empty}"], "no skill to import"),
])
def test_what_the_import_refuses(tmp_path: Path, args: list, message: str) -> None:
    folder = _tree(tmp_path / "src", {"pdf/SKILL.md": PDF})
    empty = tmp_path / "empty-src"
    empty.mkdir()
    filled = [a.replace("{folder}", str(folder)).replace("{empty}", str(empty)) for a in args]
    result = CliRunner().invoke(bundle_group, ["init", str(tmp_path / "out"), *filled])
    assert result.exit_code != 0 and message in result.output, result.output
