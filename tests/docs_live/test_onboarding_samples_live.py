"""
Motet - Onboarding Samples Against a Live Stack

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-09

Description:
    Opt-in runner for the onboarding samples only a running stack can check:
    the quick start's curl and Python samples, the streaming page's clients,
    every frame of a real chat stream against the stream reference's tables,
    and (with a deploy credential) the first-command tutorial's execute curl.

    Shell samples are run verbatim with ``bash``; the reader's token is the
    ``MOTET_JWT_TOKEN`` the quick start tells them to export. Python samples
    are written to a file and run with this interpreter.

Dependencies:
    - pytest: the ``docs_live`` marker and environment gating
    - requests: the streaming page's Python client imports it
    - tests/unit/docs: the stream reference parser and the tutorial helpers

Usage:
    MOTET_DOCS_LIVE=1 MOTET_JWT_TOKEN=<token for a tenant user> \\
        pytest tests/docs_live -m docs_live -q -o addopts=

    # Also publish the first-command tutorial's bundle, call it, and remove it
    MOTET_DOCS_LIVE=1 MOTET_JWT_TOKEN=... MOTET_DOCS_LIVE_DEPLOY_TOKEN=<sa_ with deploy rights> \\
        pytest tests/docs_live -m docs_live -q -o addopts=

Notes:
    - Skipped unless ``MOTET_DOCS_LIVE=1``; the default unit suite never needs a stack.
    - ``MOTET_API_URL`` overrides ``http://localhost:8000``. Samples name
      localhost:8000, so the shell samples run only against that address.
    - The deploy test publishes ``text-tools`` into the token's tenant and
      undeploys it at the end, also when the call fails.
    - A turn that answers ``tenant_waking`` is retried once after its wait.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import time
from typing import Dict, List, Tuple

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
DOCS_DIR = REPO_ROOT / "docs" / "developer_onboarding"
API_URL = os.environ.get("MOTET_API_URL", "http://localhost:8000").rstrip("/")

pytestmark = [
    pytest.mark.docs_live,
    pytest.mark.skipif(
        os.environ.get("MOTET_DOCS_LIVE") != "1" or not os.environ.get("MOTET_JWT_TOKEN"),
        reason="live doc samples run only with MOTET_DOCS_LIVE=1 and MOTET_JWT_TOKEN",
    ),
]


def _load(name: str):
    path = REPO_ROOT / "tests" / "unit" / "docs" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"docs_live_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


static = _load("test_onboarding_doc_samples")
tutorials = _load("test_tutorial_samples_run")


def _env() -> Dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT / "motet-sdk" / "src"), env.get("PYTHONPATH", "")]
    ).rstrip(os.pathsep)
    return env


def _bash(command: str, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=timeout, env=_env())


def _python(source: str, tmp_path: pathlib.Path, timeout: int = 180) -> subprocess.CompletedProcess:
    script = tmp_path / "sample.py"
    script.write_text(source, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=timeout, env=_env(), cwd=tmp_path
    )


def _shell_sample(doc: str, marker: str) -> str:
    return tutorials._sample(doc, "bash", marker)


def _sse_frames(raw: str) -> List[Tuple[str, dict]]:
    frames = []
    for chunk in raw.split("\n\n"):
        name = re.search(r"^event: (.*)$", chunk, re.M)
        data = re.search(r"^data: (.*)$", chunk, re.M)
        if name:
            frames.append((name.group(1), json.loads(data.group(1)) if data else {}))
    return frames


def _waking_wait(frames: List[Tuple[str, dict]]) -> int:
    for name, data in frames:
        if name == "error" and data.get("code") == "tenant_waking":
            return int(data.get("retry_after_seconds") or 10)
    return 0


def _stream_once(command: str) -> List[Tuple[str, dict]]:
    """Run a streaming curl sample; retry once when the tenant is waking."""
    result = _bash(command)
    assert result.returncode == 0, f"curl failed: {result.stderr}"
    frames = _sse_frames(result.stdout)
    wait = _waking_wait(frames)
    if wait:
        time.sleep(wait)
        result = _bash(command)
        frames = _sse_frames(result.stdout)
    assert frames, f"no SSE frames; the body was:\n{result.stdout[:2000]}"
    return frames


def _check_frames_against_reference(frames: List[Tuple[str, dict]]) -> None:
    documented, reserved = static._stream_reference()
    problems = []
    for name, data in frames:
        if name not in documented:
            problems.append(f"`{name}` is not in the stream reference" + (" (listed as reserved)" if name in reserved else ""))
            continue
        extra = set(data) - documented[name]
        if extra:
            problems.append(f"`{name}` carried undocumented fields {sorted(extra)}")
    assert not problems, "live frames disagree with the chat stream reference:\n  " + "\n  ".join(sorted(set(problems)))


def test_quick_start_health_matches_the_documented_body() -> None:
    result = _bash(_shell_sample("quick-start-guide.md", "curl http://localhost:8000/health"))
    body = json.loads(result.stdout)
    expected = json.loads(tutorials._sample("quick-start-guide.md", "json", '"components"'))
    assert body["status"] == expected["status"]
    assert set(body["components"]) == set(expected["components"])
    assert set(body["platform"]) <= set(expected["platform"]) | {"error"}


def test_quick_start_chat_curl_streams_a_reply() -> None:
    frames = _stream_once(_shell_sample("quick-start-guide.md", "/api/v1/chat"))
    names = [name for name, _ in frames]
    assert names[-1] == "end", f"stream ended with {names[-1]}: {frames[-1][1]}"
    assert frames[-1][1].get("content"), "end carried no content"
    _check_frames_against_reference(frames)


def test_quick_start_python_sample_prints_a_reply(tmp_path: pathlib.Path) -> None:
    result = _python(tutorials._sample("quick-start-guide.md", "python", "urllib.request"), tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip()


def test_streaming_python_client_runs(tmp_path: pathlib.Path) -> None:
    result = _python(tutorials._sample("streaming-responses.md", "python", "def stream_chat"), tmp_path)
    assert result.returncode == 0, result.stderr
    assert "Done (" in result.stdout or "Error [tenant_waking]" in result.stdout, result.stdout[-2000:]


def test_streaming_curl_frames_match_the_reference() -> None:
    frames = _stream_once(_shell_sample("streaming-responses.md", "Stream chat via SSE").split("\n# Tenant event bus")[0])
    assert frames[-1][0] in {"end", "suspended", "error"}
    _check_frames_against_reference(frames)


@pytest.mark.skipif(
    not os.environ.get("MOTET_DOCS_LIVE_DEPLOY_TOKEN"),
    reason="publishing the tutorial bundle needs MOTET_DOCS_LIVE_DEPLOY_TOKEN (a service account with deploy rights)",
)
def test_first_command_execute_curl_runs(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    doc = "building-your-first-command.md"
    bundle = tutorials._scaffold("text-tools", tmp_path, monkeypatch)
    (bundle / "commands" / "text_analysis.py").write_text(
        tutorials._sample(doc, "python", '"""\nText Analysis Command'), encoding="utf-8"
    )
    tutorials._declare_permissions(bundle, tutorials._sample(doc, "yaml", "permissions:"))

    tenant = json.loads(
        _bash(f'curl -s -H "Authorization: Bearer $MOTET_JWT_TOKEN" {API_URL}/api/v1/identity/me').stdout
    )["tenant_id"]
    user_token = os.environ["MOTET_JWT_TOKEN"]
    monkeypatch.setenv("MOTET_SERVICE_ACCOUNT_TOKEN", os.environ["MOTET_DOCS_LIVE_DEPLOY_TOKEN"])
    monkeypatch.delenv("MOTET_JWT_TOKEN")  # the CLI prefers it; deploy with the service account
    tutorials._cli(["deploy", "dir-deploy", "."], bundle, monkeypatch)
    try:
        command = _shell_sample(doc, "text-tools.text_analysis/execute")
        deadline = time.monotonic() + 300
        while True:
            result = subprocess.run(
                ["bash", "-c", command.replace("curl -X POST", "curl -s -w '\\n%{http_code}' -X POST", 1)],
                capture_output=True, text=True, timeout=120, env={**_env(), "MOTET_JWT_TOKEN": user_token},
            )
            body, _, status = result.stdout.rpartition("\n")
            if status == "200" or time.monotonic() > deadline:
                break
            time.sleep(10)  # the publish converges in the background
        assert status == "200", f"execute answered {status}: {body}"
        assert '"sentiment"' in body
    finally:
        tutorials._cli(["deploy", "undeploy", "text-tools", "--tenant-id", tenant, "--yes"], bundle, monkeypatch)
