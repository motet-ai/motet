"""
Motet - Tutorial Sample Runs

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-09

Description:
    Runs the first-command (15) and first-bundle (15a) tutorials as a reader
    would, with no stack: scaffold a bundle with ``motet bundle init``,
    copy the tutorial's code and manifest permissions into it, then run the
    tutorial's local commands (``bundle lint``, ``bundle run --in-process``)
    and its unit test.

    The static checks in test_onboarding_doc_samples.py read samples without
    running them. A sample can parse, import and lint cleanly and still fail
    when run: a test that hands the command a context without the helper it
    uses, or a command that reaches an area the manifest does not declare.
    Only running it shows that.

Dependencies:
    - motet_sdk.cli: the ``motet`` click group, invoked in-process
    - pytest: tmp_path for the scaffolded bundle; subprocess for the tutorial's
      own ``python -m pytest`` run

Usage:
    pytest tests/unit/docs/test_tutorial_samples_run.py -q

Notes:
    - Samples are found by a line they contain, not by position, so adding a
      sample to a tutorial does not break this test; removing the one it
      runs does, with a message naming it.
    - ``bundle test`` and ``bundle check`` need Docker and are not run here.
      Publishing and calling the command on a stack is the opt-in live runner
      in tests/docs_live/.
    - The tutorial's pytest runs in a subprocess with this tree's SDK on
      ``PYTHONPATH``, so it imports the bundle exactly as ``python -m pytest``
      in the bundle directory does.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
from typing import List

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
DOCS_DIR = REPO_ROOT / "docs" / "developer_onboarding"
FENCE_RE = re.compile(r"^```(\w+)?[^\n]*\n(.*?)^```", re.S | re.M)


def _fences(doc: str, language: str) -> List[str]:
    text = (DOCS_DIR / doc).read_text(encoding="utf-8")
    return [body for lang, body in FENCE_RE.findall(text) if (lang or "") == language]


def _sample(doc: str, language: str, marker: str) -> str:
    """The one fenced sample in ``doc`` that contains ``marker``."""
    found = [body for body in _fences(doc, language) if marker in body]
    assert found, f"{doc}: no {language} sample contains {marker!r}; the tutorial changed"
    return found[-1]


def _commands(doc: str, prefix: str) -> List[List[str]]:
    """Shell commands in the doc's bash blocks that start with ``prefix``, split as a shell would."""
    out = []
    for body in _fences(doc, "bash"):
        for line in re.sub(r"\\\n\s*", " ", body).splitlines():
            line = line.strip()
            if line.startswith(prefix):
                out.append(shlex.split(line))
    return out


def _cli(args: List[str], cwd: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run ``motet <args>`` in-process from ``cwd``; fail with its output on a non-zero exit."""
    from click.testing import CliRunner
    from motet_sdk.cli import main_group

    monkeypatch.chdir(cwd)
    result = CliRunner().invoke(main_group, args, catch_exceptions=False)
    assert result.exit_code == 0, f"motet {' '.join(args)} exited {result.exit_code}:\n{result.output}"
    return result.output


def _scaffold(name: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    _cli(["bundle", "init", name], tmp_path, monkeypatch)
    bundle = tmp_path / name
    assert (bundle / "manifest.yaml").is_file()
    return bundle


def _declare_permissions(bundle: pathlib.Path, yaml_block: str) -> None:
    """Replace the scaffold's empty ``permissions: {}`` with the tutorial's block."""
    manifest = bundle / "manifest.yaml"
    text = manifest.read_text(encoding="utf-8")
    assert "permissions: {}" in text, "the scaffold no longer writes `permissions: {}`"
    manifest.write_text(text.replace("permissions: {}", yaml_block.strip()), encoding="utf-8")


def _run_bundle_pytest(bundle: pathlib.Path, args: List[str]) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT / "motet-sdk" / "src"), env.get("PYTHONPATH", "")]
    ).rstrip(os.pathsep)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=", *args],
        cwd=bundle,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"the tutorial's test fails as written:\n{result.stdout}\n{result.stderr}"


def test_first_command_tutorial_runs_as_written(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """15: the complete command, its permissions, its local commands and its test."""
    doc = "building-your-first-command.md"
    bundle = _scaffold("text-tools", tmp_path, monkeypatch)

    (bundle / "commands" / "text_analysis.py").write_text(
        _sample(doc, "python", '"""\nText Analysis Command'), encoding="utf-8"
    )
    (bundle / "tests" / "test_text_analysis.py").write_text(
        _sample(doc, "python", "def test_counts_words"), encoding="utf-8"
    )
    _declare_permissions(bundle, _sample(doc, "yaml", "permissions:"))

    local = [c for c in _commands(doc, "motet bundle") if c[2] in {"lint", "run"}]
    assert any(c[2] == "run" for c in local), f"{doc}: no `motet bundle run` command to follow"
    for command in local:
        _cli(command[1:], bundle, monkeypatch)

    pytest_runs = [c[3:] for c in _commands(doc, "python -m pytest")] + [c[1:] for c in _commands(doc, "pytest ")]
    assert pytest_runs, f"{doc}: no pytest command to follow"
    for args in pytest_runs:
        _run_bundle_pytest(bundle, args)


def test_first_bundle_tutorial_samples_run(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """15a: the echo command and both tool samples lint and answer a call in-process.

    The tutorial holds the echo command and the hello tool; the tool with richer
    metadata is on the page the tutorial links to for ``@motet.tool``'s options.
    """
    doc = "your-first-bundle.md"
    bundle = _scaffold("my-bundle", tmp_path, monkeypatch)

    (bundle / "commands" / "echo.py").write_text(_sample(doc, "python", "def echo("), encoding="utf-8")
    (bundle / "tools" / "hello_tool.py").write_text(_sample(doc, "python", "def hello_tool("), encoding="utf-8")
    (bundle / "tools" / "math_add.py").write_text(
        _sample("write-a-tool.md", "python", "def math_add("), encoding="utf-8"
    )

    for command in _commands(doc, "motet bundle"):
        if command[2] in {"lint", "run"}:
            _cli(command[1:], bundle, monkeypatch)

    calls = {
        "echo": ({"message": "hi"}, {"echo": "hi"}),
        "hello_tool": ({}, {"message": "Hello, World!"}),
        "math_add": ({"a": 2, "b": 3}, {"result": 5}),
    }
    for name, (data, expected) in calls.items():
        output = _cli(
            ["bundle", "run", name, ".", "--in-process", "--json", "--data", json.dumps(data)],
            bundle,
            monkeypatch,
        )
        report = json.loads(output[output.index("{"):])
        result = report.get("result", report)
        assert expected.items() <= (result.get("data", result) if isinstance(result, dict) else {}).items(), (
            f"{doc}: `{name}` answered {result!r}, expected {expected!r}"
        )
