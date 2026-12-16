"""
Motet - Bundle Git Auth Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
Unit tests for how the bundle git fetch carries a private repo token: the
environment handed to worker_run_subprocess holds an ``http.<origin>.extraHeader``
GIT_CONFIG entry with the Basic credential, the token is in neither argv nor
the URL, only https URLs take a token, and git stderr in the clone error and
the resolve log has the token redacted.

Dependencies:
- pytest: Test framework
- motet.core.bundles.bundle_git: _fetch_bundle_files, _resolve_ref_and_tree_sha, _git_env
- git (optional): one test asks a real git which header the environment configures

Usage:
pytest tests/unit/core/orchestration/test_bundle_git_auth.py

Notes:
- worker_run_subprocess is replaced with a recorder; no network access.
- The real-git test runs git from tmp_path with a scrubbed GIT_* environment,
  HOME and XDG_CONFIG_HOME in tmp_path, and GIT_CONFIG_NOSYSTEM, so only
  _git_env's entries reach it. The working directory matters: in the Docker
  runner /app can be a worktree whose .git file points at a host path, and
  git config then exits 128 before reading any config.
- The recorder writes the bundle tree into the clone target so a fetch completes.
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from motet.core.bundles import bundle_git
from motet.core.bundles import deploy_models

_TOKEN = "ghp_SECRETtokenVALUE123"
_BASIC = base64.b64encode(f"x-access-token:{_TOKEN}".encode()).decode()
_HEADER = f"Authorization: Basic {_BASIC}"
_REPO = "https://github.com/acme/private-bundles.git"


class _GitRecorder:
    """Stands in for worker_run_subprocess: records each call and answers like git."""

    def __init__(self, fail_stderr: Optional[bytes] = None) -> None:
        self.calls: List[Dict[str, Any]] = []
        self._fail_stderr = fail_stderr

    def __call__(self, args: List[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append({"args": list(args), "env": dict(kwargs.get("env") or {})})
        if self._fail_stderr is not None:
            raise subprocess.CalledProcessError(128, args, output=b"", stderr=self._fail_stderr)
        if args[:2] == ["git", "clone"]:
            bundle = Path(args[-1]) / "sales"
            bundle.mkdir(parents=True)
            (bundle / "manifest.yaml").write_text("name: sales\n")
            return subprocess.CompletedProcess(args, 0, b"", b"")
        assert args[:2] == ["git", "rev-parse"], args
        return subprocess.CompletedProcess(args, 0, "c0ffee\nabc123\n", "")


def _header_entries(env: Dict[str, str]) -> Dict[str, str]:
    """The GIT_CONFIG key/value pairs an environment configures."""
    count = int(env.get("GIT_CONFIG_COUNT") or 0)
    return {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(count)}


def _assert_token_only_in_header(call: Dict[str, Any]) -> None:
    assert not any(_TOKEN in arg or _BASIC in arg for arg in call["args"])
    assert _header_entries(call["env"]) == {"http.https://github.com/.extraHeader": _HEADER}
    assert call["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert "GIT_ASKPASS" not in call["env"]


@pytest.fixture(autouse=True)
def _clean_git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "GIT_ASKPASS"):
        monkeypatch.delenv(name, raising=False)


def test_fetch_sends_the_token_as_a_header_scoped_to_the_repo_host(monkeypatch: pytest.MonkeyPatch) -> None:
    git = _GitRecorder()
    monkeypatch.setattr(bundle_git, "worker_run_subprocess", git)

    files = bundle_git._fetch_bundle_files(_REPO, "main", "sales", credentials=_TOKEN)

    assert files == {"manifest.yaml": b"name: sales\n"}
    assert len(git.calls) == 1
    assert _REPO in git.calls[0]["args"]
    _assert_token_only_in_header(git.calls[0])


def test_resolve_sends_the_header_on_every_git_call(monkeypatch: pytest.MonkeyPatch) -> None:
    git = _GitRecorder()
    monkeypatch.setattr(bundle_git, "worker_run_subprocess", git)

    assert bundle_git._resolve_ref_and_tree_sha(_REPO, "main", "sales", credentials=_TOKEN) == ("c0ffee", "abc123")

    assert [call["args"][1] for call in git.calls] == ["clone", "rev-parse"]
    assert git.calls[1]["args"][2:] == ["HEAD", "HEAD:sales"]
    for call in git.calls:
        _assert_token_only_in_header(call)


def test_without_a_token_git_gets_no_header_and_never_prompts(monkeypatch: pytest.MonkeyPatch) -> None:
    git = _GitRecorder()
    monkeypatch.setattr(bundle_git, "worker_run_subprocess", git)

    bundle_git._fetch_bundle_files(_REPO, "main", "sales")

    assert _header_entries(git.calls[0]["env"]) == {}
    assert git.calls[0]["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_the_header_is_appended_after_config_the_worker_environment_already_has(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.directory")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "*")

    env = bundle_git._git_env(_TOKEN, "https://GitHub.com:8443/acme/x.git")

    assert _header_entries(env) == {
        "safe.directory": "*",
        "http.https://github.com:8443/.extraHeader": _HEADER,
    }


def test_userinfo_in_the_url_is_not_part_of_the_header_scope() -> None:
    env = bundle_git._git_env(_TOKEN, "https://bot@github.com/acme/x.git")

    assert _header_entries(env) == {"http.https://github.com/.extraHeader": _HEADER}


@pytest.mark.parametrize(
    "repo_url",
    [
        "git@github.com:acme/private-bundles.git",
        "ssh://git@github.com/acme/private-bundles.git",
        "http://github.com/acme/private-bundles.git",
    ],
)
def test_a_token_is_refused_for_a_url_that_is_not_https(monkeypatch: pytest.MonkeyPatch, repo_url: str) -> None:
    """A token never goes to an ssh or clear-text URL; the resolve does not swallow the refusal."""
    git = _GitRecorder()
    monkeypatch.setattr(bundle_git, "worker_run_subprocess", git)

    with pytest.raises(deploy_models.BundleDeployError, match="https"):
        bundle_git._resolve_ref_and_tree_sha(repo_url, "main", "sales", credentials=_TOKEN)
    with pytest.raises(deploy_models.BundleDeployError, match="https"):
        bundle_git._fetch_bundle_files(repo_url, "main", "sales", credentials=_TOKEN)
    assert git.calls == []


def test_an_ssh_url_without_a_token_still_fetches(monkeypatch: pytest.MonkeyPatch) -> None:
    git = _GitRecorder()
    monkeypatch.setattr(bundle_git, "worker_run_subprocess", git)

    bundle_git._fetch_bundle_files("git@github.com:acme/public-bundles.git", "main", "sales")

    assert len(git.calls) == 1
    assert _header_entries(git.calls[0]["env"]) == {}


def test_the_clone_error_redacts_the_token_and_its_basic_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    stderr = f"fatal: header {_HEADER} rejected; token {_TOKEN}\n".encode()
    monkeypatch.setattr(bundle_git, "worker_run_subprocess", _GitRecorder(fail_stderr=stderr))

    with pytest.raises(RuntimeError, match="git clone failed") as excinfo:
        bundle_git._fetch_bundle_files(_REPO, "main", "sales", credentials=_TOKEN)

    message = str(excinfo.value)
    assert _TOKEN not in message
    assert _BASIC not in message
    assert "[redacted]" in message


def test_redaction_runs_before_the_error_is_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    """A token that straddles the 500-character cut leaves no prefix of itself behind."""
    stderr = ("x" * 495 + _TOKEN).encode()
    monkeypatch.setattr(bundle_git, "worker_run_subprocess", _GitRecorder(fail_stderr=stderr))

    with pytest.raises(RuntimeError) as excinfo:
        bundle_git._fetch_bundle_files(_REPO, "main", "sales", credentials=_TOKEN)

    assert _TOKEN[:5] not in str(excinfo.value)


def test_the_resolve_failure_log_redacts_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: List[Dict[str, Any]] = []

    class _Logger:
        def warning(self, event: str, **fields: Any) -> None:
            warnings.append({"event": event, **fields})

    stderr = f"remote: bad credentials {_TOKEN} ({_BASIC})".encode()
    monkeypatch.setattr(bundle_git, "worker_run_subprocess", _GitRecorder(fail_stderr=stderr))
    monkeypatch.setattr(bundle_git, "logger", _Logger())

    assert bundle_git._resolve_ref_and_tree_sha(_REPO, "main", "sales", credentials=_TOKEN) == ("", "")

    [warning] = warnings
    assert warning["event"] == "git_resolve_failed"
    assert isinstance(warning["stderr"], str)
    assert _TOKEN not in warning["stderr"]
    assert _BASIC not in warning["stderr"]
    assert "[redacted]" in warning["stderr"]


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_real_git_reads_the_header_for_the_repo_host_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """git 2.31+ applies the GIT_CONFIG entry to the repo URL and to no other host.

    git sees only what _git_env returns: no inherited GIT_* variables, no
    global, XDG or system config, and a working directory outside any repo.
    """
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    env = bundle_git._git_env(_TOKEN, _REPO)

    def _header_for(url: str) -> str:
        result = subprocess.run(
            ["git", "config", "--get-urlmatch", "http.extraheader", url],
            capture_output=True, text=True, env=env, cwd=tmp_path, check=False,
        )
        # Exit 1 means "no match"; anything else is git failing, not an answer.
        assert result.returncode in (0, 1), result.stderr
        return result.stdout.strip()

    assert _header_for(_REPO) == _HEADER
    assert _header_for("https://evil.example/acme/private-bundles.git") == ""
