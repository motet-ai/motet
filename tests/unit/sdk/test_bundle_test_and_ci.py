"""
Motet - Bundle Test Command and CI Output Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    ``motet bundle test`` with a fake Docker CLI: the bundle's tests run
    in its image plus the locked test runner, in a container shaped like a
    seat's bundle container (nobody, read-only, no network unless asked),
    pytest's arguments pass through and its exit code is the command's;
    JUnit XML becomes the JSON summary. The CI surfaces: ``bundle lint
    --json``, ``deploy dir-deploy --json`` (the published version) and
    ``deploy install --json`` exit non-zero on failure; the worked CI
    example in the SDK names only commands and options that exist.

Dependencies:
    - motet_sdk.bundle_build.testrun / cli.bundle / cli.deploy
    - click.testing: exit codes and output

Usage:
    pytest tests/unit/sdk/test_bundle_test_and_ci.py -q
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk import bundle_build as sdk_build
from motet_sdk.bundle_build import testrun

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
JUNIT = """<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest" errors="0" failures="1"
skipped="1" tests="3" time="0.42"><testcase classname="tests.test_probe" name="test_ok" time="0.1"/>
<testcase classname="tests.test_probe" name="test_bad" time="0.2"><failure message="assert 1 == 2">x</failure></testcase>
<testcase classname="tests.test_probe" name="test_skip" time="0"><skipped message="no"/></testcase></testsuite></testsuites>"""


def test_junit_becomes_a_summary() -> None:
    assert testrun.summarize_junit(JUNIT) == {
        "tests": 3, "failures": 1, "errors": 0, "skipped": 1, "seconds": 0.42,
        "failed": [{"test": "tests.test_probe::test_bad", "message": "assert 1 == 2"}]}


class _Docker:
    def __init__(self, exit_code: int = 0) -> None:
        self.calls: List[List[str]] = []
        self.builds: List[Any] = []
        self.exit_code = exit_code

    def __call__(self, args: List[str], *, timeout: float) -> Any:
        self.calls.append(list(args))
        if args[1:3] == ["image", "inspect"]:
            return SimpleNamespace(returncode=0, stdout="sha256:abc\n", stderr="")
        if args[1] == "build":
            context = Path(args[-1])
            self.context = sorted(p.name for p in context.iterdir())
            self.builds.append((args[args.index("-f") + 1], self.context))
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[1] == "run":
            out = args[args.index("-v", args.index("-v") + 1) + 1].split(":")[0]
            Path(out, "junit.xml").write_text(JUNIT)
            return SimpleNamespace(returncode=self.exit_code, stdout="1 failed, 1 passed", stderr="")
        raise AssertionError(args)


@pytest.fixture()
def bundle(tmp_path: Path) -> Path:
    (tmp_path / "manifest.yaml").write_text("format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '1'\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n")
    (tmp_path / "tests" / "requirements.txt").write_text("hypothesis==6.0.0\n")
    return tmp_path


def test_the_tests_run_in_the_image_shaped_like_a_seat(monkeypatch: pytest.MonkeyPatch, bundle: Path) -> None:
    fake = _Docker(exit_code=1)
    identities: List[str] = []
    monkeypatch.setattr(sdk_build, "_docker", fake)
    monkeypatch.setattr(sdk_build, "read_base_identity",
                        lambda image, **_k: identities.append(image) or {"identity": "i" * 64, "python": "3.14.10"})
    monkeypatch.setattr(sdk_build, "read_image_file", lambda image, path: json.dumps({
        "requirements_sha256": hashlib.sha256(b"").hexdigest(), "packages": ["motet-sdk==0.5.0"]}).encode())
    report = testrun.run_tests(bundle, pytest_args=["-k", "probe"], base_image="reg/bundle-base:v1")
    assert report["exit_code"] == 1 and not report["ok"]
    # A bundle with no commands or tools has no image of its own: its tests run on the SDK alone, a Python
    # bundle's image with no requirements, built on the default runtime's base beside the bundle-base ref.
    key = sdk_build.content_key(requirements=b"", base_identity="i" * 64, sdk_sha256=sdk_build.sdk_wheel().sha256)
    image = f"motet-bundle-check/sales:{key[:12]}"
    assert report["summary"]["failures"] == 1 and report["image"]["image"] == image
    assert "the SDK alone" in report["image"]["source"] and identities == ["reg/bundle-base:py3.14-v1"]
    assert [dockerfile for dockerfile, _ in fake.builds] == [str(sdk_build.BUNDLE_DOCKERFILE),
                                                             str(sdk_build.TEST_DOCKERFILE)]
    build = [c for c in fake.calls if c[1] == "build"][-1]
    assert build[:3] == ["docker", "build", "--provenance=false"]
    assert build[build.index("-f") + 1] == str(sdk_build.TEST_DOCKERFILE)
    assert f"BUNDLE_IMAGE={image}" in build
    assert fake.context == ["bundle-test.txt", "test-requirements.txt"]
    run = next(c for c in fake.calls if c[1] == "run")
    joined = " ".join(run)
    for flag in ("--user 65534:65534", "--cap-drop ALL", "--read-only", "--network none", "-w /bundle/sales",
                 "python3 -m pytest -p no:cacheprovider --junitxml=/out/junit.xml -k probe"):
        assert flag in joined, flag
    fake.calls.clear()
    testrun.run_tests(bundle, base_image="reg/bundle-base:v1", network=True)
    assert "--network" not in next(c for c in fake.calls if c[1] == "run")


def test_bundle_test_passes_pytest_args_and_its_exit_code(monkeypatch: pytest.MonkeyPatch, bundle: Path) -> None:
    from motet_sdk.cli.bundle import bundle_group

    seen: Dict[str, Any] = {}

    def fake_run(root: Path, **kwargs: Any) -> Dict[str, Any]:
        seen.update(kwargs)
        return {"ok": False, "exit_code": 5, "output": "no tests ran", "summary": None}

    monkeypatch.setattr(testrun, "run_tests", fake_run)
    out = CliRunner().invoke(bundle_group, ["test", "--base", "b:1", str(bundle), "-k", "probe", "-x"])
    assert out.exit_code == 5 and "no tests ran" in out.output
    assert seen["pytest_args"] == ["-k", "probe", "-x"] and seen["base_image"] == "b:1"
    out = CliRunner().invoke(bundle_group, ["test", "--json", str(bundle)])
    assert json.loads(out.output) == {"ok": False, "exit_code": 5, "summary": None}


def test_lint_json_exits_by_the_verdict(monkeypatch: pytest.MonkeyPatch, bundle: Path) -> None:
    from motet_sdk.bundle_build import check
    from motet_sdk.cli.bundle import bundle_group

    monkeypatch.setattr(check, "lint", lambda files, image=None: {"name": "lint", "ok": False, "where": "in-process",
                                                                   "errors": [{"file": "a.py", "line": 1}]})
    out = CliRunner().invoke(bundle_group, ["lint", str(bundle), "--json"])
    assert out.exit_code == 1 and json.loads(out.output)["errors"][0]["file"] == "a.py"


def test_publish_and_install_json_carry_the_version_and_fail_loudly(monkeypatch: pytest.MonkeyPatch, bundle: Path) -> None:
    from motet_sdk.cli import deploy

    answers = {"upload": {"deploy_job_id": "j1", "bundle_id": "sales", "bundle_version": "abc123", "status": "complete"},
               "install": {"bundle_id": "sales", "tenant_id": "staging", "bundle_version": "abc123", "status": "failed"}}

    def fake_request(method: str, url: str, **_: Any) -> Any:
        return SimpleNamespace(json=lambda: answers["upload" if url.endswith("/upload") else "install"])

    monkeypatch.setattr(deploy, "api_request", fake_request)
    monkeypatch.setattr(deploy, "get_api_headers", lambda: {})
    out = CliRunner().invoke(deploy.deploy_group, ["dir-deploy", str(bundle), "--json", "--available-to", "staging"])
    assert out.exit_code == 0 and json.loads(out.output)["bundle_version"] == "abc123"
    out = CliRunner().invoke(deploy.deploy_group, ["install", "sales", "--version", "abc123", "--tenant-id", "staging", "--json"])
    assert out.exit_code == 1 and json.loads(out.output)["status"] == "failed"


def test_the_ci_example_uses_only_commands_that_exist() -> None:
    from motet_sdk.cli.main import main_group

    workflow = (REPO_ROOT / "motet-sdk" / "examples" / "ci" / "bundle-pipeline.yml").read_text()
    lines = [ln.strip() for ln in workflow.splitlines() if "motet " in ln and not ln.strip().startswith("#")]
    assert lines
    for line in lines:
        words = line[line.index("motet ") + len("motet "):].replace("\\", " ").split()
        group = main_group.commands[words[0]]
        command = group.commands[words[1]]
        known = {opt for param in command.params for opt in getattr(param, "opts", [])}
        for word in words[2:]:
            option = word.split("=", 1)[0]
            if option.startswith("--"):
                assert option in known, (line, option)
