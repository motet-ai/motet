"""
Motet - Skills Import Command Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    Unit tests for ``core.import_skills_bundle``: a preview from a git
    repository (a local one, with real git) and from a zip archive, with the
    lint findings and the source digest; a publish that hands the bundle to
    the upload publish only when the source still matches the preview; the
    refusals (two sources, no ref, a tenant naming a file:// URL, a bad
    network); and the deploy API's form checks.

Dependencies:
    - pytest: Test framework
    - motet.core.bundles.skills_import: the command
    - motet.interfaces.api.v1.deploy: ``_skills_import_data``
    - git on PATH for the git cases (skipped without it)

Usage:
    pytest tests/unit/core/orchestration/test_import_skills_bundle.py

Notes:
    - The upload publish is stubbed: the test checks the zip it is given.
"""

from __future__ import annotations

import asyncio
import base64
import io
import os
import shutil
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.bundles import skills_import as mod
from motet.core.bundles.deploy_models import BundleDeployError, ImportSkillsData

PDF = b"---\nname: pdf\ndescription: Fill PDF forms.\n---\nRun `uv run scripts/fill.py`.\n"
FILL = b'# /// script\n# dependencies = ["pypdf>=5"]\n# ///\nimport pypdf\n'
_PLATFORM = SimpleNamespace(tenant_id="platform")
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


class _Motet:
    """The platform caller's context: records the upload publish it is asked for."""

    def __init__(self) -> None:
        self.principal_id = "operator"
        self.published: List[Any] = []

    def do(self, command: Any, data: Any) -> Dict[str, Any]:
        self.published.append(data)
        return {"bundle_id": "pdf", "bundle_version": "v", "deploy_status": "deployed"}


@pytest.fixture
def ctx(monkeypatch: pytest.MonkeyPatch) -> _Motet:
    fake = _Motet()
    monkeypatch.setattr(mod, "get_motet_context", lambda: fake)
    return fake


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "skills-repo"
    for rel, data in {"skills/pdf/SKILL.md": PDF, "skills/pdf/scripts/fill.py": FILL}.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_bytes(data)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "HOME": str(tmp_path)}
    for args in (["init", "--initial-branch=main"], ["add", "."], ["commit", "-m", "skills"]):
        subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)
    return repo


def _archive() -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("skills-main/pdf/SKILL.md", PDF)
        z.writestr("skills-main/pdf/scripts/fill.py", FILL)
    return base64.b64encode(buf.getvalue()).decode()


@needs_git
def test_a_git_preview_answers_the_import_lint_and_digest(ctx: _Motet, tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    data = ImportSkillsData(git_url=f"file://{repo}", ref="main", path="skills/pdf", publisher="platform")
    out = mod.import_skills_bundle.__wrapped__(data, _PLATFORM)
    assert out["bundle_id"] == "pdf" and out["passed"]
    assert [s["name"] for s in out["preview"]["skills"]] == ["pdf"]
    assert out["preview"]["source"]["kind"] == "git" and len(out["preview"]["source"]["commit"]) == 40
    tree = subprocess.run(["git", "rev-parse", "HEAD:skills/pdf"], cwd=repo, capture_output=True, text=True).stdout.strip()
    assert out["source_digest"] == tree
    assert ctx.published == []


@needs_git
def test_a_publish_hands_the_same_bundle_to_the_upload_publish(ctx: _Motet, tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = dict(git_url=f"file://{repo}", ref="main", path="skills/pdf", publisher="acme")
    digest = mod.import_skills_bundle.__wrapped__(ImportSkillsData(**base), _PLATFORM)["source_digest"]
    out = mod.import_skills_bundle.__wrapped__(ImportSkillsData(**base, preview=False, source_digest=digest), _PLATFORM)
    assert out["deploy_status"] == "deployed"
    (upload,) = ctx.published
    assert upload.publisher == "acme"
    names = zipfile.ZipFile(io.BytesIO(base64.b64decode(upload.zip_b64))).namelist()
    assert sorted(names) == ["config/exec.yaml", "config/source.yaml", "manifest.yaml",
                             "skills/pdf/SKILL.md", "skills/pdf/scripts/fill.py"]


@needs_git
def test_a_source_that_changed_since_the_preview_is_refused(ctx: _Motet, tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    data = ImportSkillsData(git_url=f"file://{repo}", ref="main", path="skills/pdf", preview=False,
                            source_digest="0" * 40)
    with pytest.raises(BundleDeployError, match="changed since the preview"):
        mod.import_skills_bundle.__wrapped__(data, _PLATFORM)
    assert ctx.published == []


def test_an_archive_previews_with_its_hash(ctx: _Motet) -> None:
    out = mod.import_skills_bundle.__wrapped__(ImportSkillsData(zip_b64=_archive(), archive_name="skills.zip"), _PLATFORM)
    assert [s["name"] for s in out["preview"]["skills"]] == ["pdf"]
    assert out["preview"]["source"] == {"kind": "zip", "filename": "skills.zip", "archive_sha256": out["source_digest"],
                                        "path": ""}


@pytest.mark.parametrize("kwargs, message", [
    ({"git_url": "https://github.com/a/b", "zip_b64": "eA=="}, "name one source"),
    ({}, "name one source"),
    ({"git_url": "https://github.com/a/b"}, "name the branch or tag"),
    ({"git_url": "file:///app", "ref": "main", "caller_tenant": "acme"}, "repository URL is refused"),
    ({"zip_b64": "eA==", "network": "everything"}, "network must be"),
])
def test_what_the_command_refuses(ctx: _Motet, kwargs: Dict[str, Any], message: str) -> None:
    with pytest.raises(BundleDeployError, match=message):
        mod.import_skills_bundle.__wrapped__(ImportSkillsData(**kwargs), _PLATFORM)


# --- the deploy API ---

def _form(**overrides: Any) -> Dict[str, Any]:
    base = dict(git_url="", ref="", path="", repo_creds_path=None, archive=None, name="", namespace="", version="",
                network="", description="", targeting=None, publisher=None, available_to=None, preview=True,
                source_digest="")
    base.update(overrides)
    return base


def test_the_api_wants_one_source(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    from motet.interfaces.api.v1 import deploy as api

    monkeypatch.setattr(api, "_deploy_scope", lambda _p, _t: "acme")
    with pytest.raises(HTTPException) as raised:
        asyncio.run(api._skills_import_data(object(), **_form()))
    assert raised.value.status_code == 400


def test_the_api_holds_a_tenants_git_import_to_the_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    from motet.core.bundles import bundle_git
    from motet.interfaces.api.v1 import deploy as api

    monkeypatch.setattr(api, "_deploy_scope", lambda _p, _t: "acme")
    with pytest.raises(HTTPException) as raised:
        asyncio.run(api._skills_import_data(object(), **_form(git_url="file:///app", ref="main")))
    assert raised.value.status_code == 422
    monkeypatch.setattr(bundle_git.socket, "getaddrinfo", lambda h, p, **_k: [(2, 1, 6, "", ("140.82.112.3", p))])
    data = asyncio.run(api._skills_import_data(object(), **_form(git_url="https://github.com/a/b", ref="main")))
    assert data.caller_tenant == "acme" and data.publisher == "acme" and data.network == "none"
    assert data.targeting is not None and data.targeting.tenant_ids == ["acme"]


def test_a_skill_the_lint_refuses_is_skipped_and_the_rest_import(ctx: _Motet) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("s/pdf/SKILL.md", PDF)
        z.writestr("s/bad/SKILL.md", b"---\nname: bad\ndescription: x\nmetadata: [1, 2]\n---\nbody\n")
    data = ImportSkillsData(zip_b64=base64.b64encode(buf.getvalue()).decode(), archive_name="s.zip")
    out = mod.import_skills_bundle.__wrapped__(data, _PLATFORM)
    assert out["passed"] and [s["name"] for s in out["preview"]["skills"]] == ["pdf"]
    assert any(s["folder"] == "bad" and "lint refuses" in s["reason"] for s in out["preview"]["skipped"])
