"""
Motet - Bundle Git Local Repo Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
Real-git tests for a ``file://`` bundle repo: ``_resolve_ref_and_tree_sha``
returns the ref's commit and the bundle path's tree SHA (the root tree for
``.``), refs packed into ``packed-refs`` resolve, and ``_fetch_bundle_files``
returns the committed files at the ref, not uncommitted working-tree files.

Dependencies:
- pytest: Test framework
- git: the tests build a repo in tmp_path and the code under test clones it
- motet.core.bundles.bundle_git: _resolve_ref_and_tree_sha, _fetch_bundle_files

Usage:
pytest tests/unit/core/orchestration/test_bundle_git_local_repo.py

Notes:
- git runs from tmp_path with a scrubbed GIT_* environment, HOME and
  XDG_CONFIG_HOME in tmp_path, GIT_CONFIG_NOSYSTEM and GIT_CEILING_DIRECTORIES,
  so neither the developer's config nor a worktree checkout around the test
  run reaches it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict

import pytest

from motet.core.bundles import bundle_git

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


@pytest.fixture
def git_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Dict[str, str]:
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.invalid")
    return dict(os.environ)


def _git(repo: Path, env: Dict[str, str], *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, git_env: Dict[str, str]) -> Path:
    repo = tmp_path / "bundles"
    (repo / "sales").mkdir(parents=True)
    (repo / "sales" / "manifest.yaml").write_text("name: sales\n")
    (repo / "README.md").write_text("bundles\n")
    _git(repo, git_env, "init", "--initial-branch=main")
    _git(repo, git_env, "add", ".")
    _git(repo, git_env, "commit", "-m", "sales bundle")
    return repo


def test_resolve_returns_the_commit_and_the_bundle_paths_tree(repo: Path, git_env: Dict[str, str]) -> None:
    commit = _git(repo, git_env, "rev-parse", "HEAD")
    tree = _git(repo, git_env, "rev-parse", "HEAD:sales")

    assert bundle_git._resolve_ref_and_tree_sha(f"file://{repo}", "main", "sales") == (commit, tree)


def test_resolve_of_the_repo_root_returns_the_root_tree(repo: Path, git_env: Dict[str, str]) -> None:
    commit = _git(repo, git_env, "rev-parse", "HEAD")
    root_tree = _git(repo, git_env, "rev-parse", "HEAD^{tree}")

    assert bundle_git._resolve_ref_and_tree_sha(f"file://{repo}", "main", ".") == (commit, root_tree)


def test_resolve_reads_a_ref_held_only_in_packed_refs(repo: Path, git_env: Dict[str, str]) -> None:
    _git(repo, git_env, "pack-refs", "--all")
    assert not (repo / ".git" / "refs" / "heads" / "main").exists()

    commit, _tree = bundle_git._resolve_ref_and_tree_sha(f"file://{repo}", "main", "sales")

    assert commit == _git(repo, git_env, "rev-parse", "HEAD")


def test_resolve_of_a_missing_path_returns_nothing(repo: Path) -> None:
    assert bundle_git._resolve_ref_and_tree_sha(f"file://{repo}", "main", "absent") == ("", "")


def test_fetch_returns_the_committed_files_at_the_ref(repo: Path) -> None:
    (repo / "sales" / "manifest.yaml").write_text("name: uncommitted\n")
    (repo / "sales" / "scratch.py").write_text("print('wip')\n")

    files = bundle_git._fetch_bundle_files(f"file://{repo}", "main", "sales")

    assert files == {"manifest.yaml": b"name: sales\n"}


def test_fetch_of_a_missing_path_raises(repo: Path) -> None:
    with pytest.raises(RuntimeError, match="does not exist in repo"):
        bundle_git._fetch_bundle_files(f"file://{repo}", "main", "absent")


def test_git_trusts_the_local_repo_path(git_env: Dict[str, str]) -> None:
    env = bundle_git._git_env(None, "file:////srv/bundles")

    assert env["GIT_CONFIG_COUNT"] == "1"
    assert (env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]) == ("safe.directory", "/srv/bundles")
