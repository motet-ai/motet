"""
Motet - Bundle Check Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    ``motet bundle check`` (``motet_sdk.bundle_build.check``) with a fake
    Docker CLI: a hosted bundle is built with the platform's recipe and
    command line, read back, described and keyed; a build failure carries
    the build step's reason; a bundle with code is hosted even without
    config/exec.yaml and builds on no requirements; a bundle without code
    is not hosted, fails the hosted step unless the platform publishes it,
    and has nothing to build or describe;
    lint runs in this interpreter as its own process when the runtime is
    here and in an image when it is absent; the files exclude local state. Also the content key's inputs, the base identity
    module, and that the platform's build and the check build one way.

Dependencies:
    - motet_sdk.bundle_build / motet_sdk.bundle_build.check / motet_sdk.bundle_build.identity
    - motet.core.bundles.bundle_image_build: the platform's side of the same build
    - click.testing: the CLI's exit code and JSON

Usage:
    pytest tests/unit/sdk/test_bundle_check.py -q
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet_sdk import bundle_build as sdk_build
from motet_sdk.bundle_build import check

pytestmark = pytest.mark.unit

REQS = b"tabulate==0.9.0\n"
FILES: Dict[str, bytes] = {
    "manifest.yaml": b"format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '1.2.0'\npermissions: {}\n",
    "config/exec.yaml": b"worker_requirements_path: worker/requirements.txt\n",
    "worker/requirements.txt": REQS,
    "commands/hello.py": b"# a command\n",
}
IDENTITY = {"identity": "i" * 64, "python": "3.11.15", "machine": "x86_64", "sdk": {"version": "0.5.0.dev0"}}
DESCRIBED = {
    "bundle_id": "sales", "sdk": {"name": "motet-sdk-python", "version": "0.5.0.dev0"},
    "protocol": {"name": "motet.bundle", "version": 1, "interface": 1},
    "commands": [{"kind": "command", "name": "sales.hello", "schema": {"properties": {"who": {"type": "string"}}}}],
    "tools": [], "hooks": {}, "modules": ["bundle.sales.commands.hello"],
}


class _Docker:
    """A fake docker CLI for the check: identity, build, summary read-back."""

    def __init__(self, *, build_rc: int = 0, build_out: str = "", summary: Dict[str, Any] | None = None) -> None:
        self.calls: List[List[str]] = []
        self.contexts: List[List[str]] = []
        self.identities: List[str] = []
        self.build_rc, self.build_out = build_rc, build_out
        self.summary = summary if summary is not None else {
            "requirements_sha256": hashlib.sha256(sdk_build.requirement_set(REQS)).hexdigest(),
            "packages": ["motet-sdk==0.5.0", "tabulate==0.9.0"], "findings": [], "sbom_sha256": "s" * 64}

    def __call__(self, args: List[str], *, timeout: float) -> Any:
        self.calls.append(list(args))
        if args[1] == "build":
            context = Path(args[-1])
            self.contexts.append(sorted(p.relative_to(context).as_posix() for p in context.rglob("*") if p.is_file()))
            return SimpleNamespace(returncode=self.build_rc, stdout="", stderr=self.build_out)
        raise AssertionError(f"unexpected docker call {args}")


@pytest.fixture()
def docker(monkeypatch: pytest.MonkeyPatch) -> _Docker:
    fake = _Docker()
    monkeypatch.setattr(sdk_build, "_docker", fake)
    # The base's identity is read by running the identity script inside it; here the base answers this one.
    monkeypatch.setattr(sdk_build, "read_base_identity", lambda image, **_k: fake.identities.append(image) or dict(IDENTITY))
    monkeypatch.setattr(sdk_build, "read_image_file", lambda image, path: json.dumps(fake.summary).encode())
    import motet_sdk.bundle_build.describe as describe_module

    monkeypatch.setattr(describe_module, "describe_in_image", lambda image, bundle_id, files: dict(DESCRIBED))
    return fake


def test_a_hosted_bundle_is_built_as_publish_builds_it_described_and_keyed(docker: _Docker, tmp_path: Path) -> None:
    report = check.run_check(tmp_path, dict(FILES), base_image="reg/bundle-base:v1")
    assert report["ok"], report
    assert [s["name"] for s in report["steps"]] == ["lint", "permissions", "handlers", "build", "describe"]
    wheel = sdk_build.sdk_wheel()
    key = sdk_build.content_key(requirements=sdk_build.requirement_set(REQS), base_identity=IDENTITY["identity"],
                                sdk_sha256=wheel.sha256)
    assert report["content_key"] == key
    # The runtime's interpreter-only base, beside the bundle-base ref.
    assert docker.identities == ["reg/bundle-base:py3.14-v1"]
    (build_argv,) = [c for c in docker.calls if c[1] == "build"]
    assert build_argv[:3] == ["docker", "build", "--provenance=false"]
    assert build_argv[build_argv.index("-f") + 1] == str(sdk_build.BUNDLE_DOCKERFILE)
    assert build_argv[build_argv.index("--target") + 1] == "bundle"
    assert "BUNDLE_BASE_IMAGE=reg/bundle-base:py3.14-v1" in build_argv and "BUNDLE_RUNTIME=python3.14" in build_argv
    assert not any(a.startswith("BUNDLE_ID=") for a in build_argv)
    assert build_argv[build_argv.index("-t") + 1] == f"motet-bundle-check/sales:{key[:12]}"
    assert docker.contexts == [["build_bundle_env.py", "bundle-build.txt", "python_bytecode.py", "requirements.in",
                               f"sdk/{wheel.filename}"]]
    assert [c["name"] for c in report["commands"]] == ["sales.hello"]
    build_step = report["steps"][3]
    assert build_step["packages"] == ["motet-sdk==0.5.0", "tabulate==0.9.0"] and build_step["machine"] == "x86_64"
    assert build_step["sdk"] == wheel.version and build_step["runtime"] == "python3.14"


def test_a_failed_build_reports_the_build_steps_reason(docker: _Docker, tmp_path: Path) -> None:
    docker.build_rc = 1
    docker.build_out = "#9 3.1 BUNDLE_BUILD_FAILED the bundle's requirements do not resolve\n#9 3.1 cause: pydantic\n"
    report = check.run_check(tmp_path, dict(FILES), base_image="reg/bundle-base:v1")
    assert not report["ok"]
    build_step = report["steps"][3]
    assert build_step["error"] == ("docker build failed with exit code 1: the bundle's requirements do not resolve\n"
                                   "cause: pydantic")
    assert "describe" not in [s["name"] for s in report["steps"]]


def test_an_image_built_from_other_requirements_fails(docker: _Docker, tmp_path: Path) -> None:
    docker.summary = {"requirements_sha256": "0" * 64}
    report = check.run_check(tmp_path, dict(FILES), base_image="reg/bundle-base:v1")
    assert not report["ok"] and "other requirements" in report["steps"][3]["error"]


def _write(root: Path, files: Dict[str, bytes]) -> Dict[str, bytes]:
    for rel, content in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(content)
    return files


WITHOUT_CODE = {
    "manifest.yaml": b"format_version: '1'\ntype: app\nnamespace: sales\nname: sales\nversion: '1.2.0'\npermissions: {}\n",
    "workflows/greet.yaml": b"workflow_id: greet\nname: Greet\ndescription: Say hello.\nsteps: []\n",
}
CODE_WITHOUT_EXEC = {
    "manifest.yaml": b"format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '1.2.0'\npermissions: {}\n",
    "tools/shout.py": (b"from typing import Any, Dict\nfrom motet_sdk import motet\n\n\n"
                       b"@motet.tool(description='Upper-case text')\n"
                       b"def shout(params: Dict[str, Any]) -> Dict[str, Any]:\n"
                       b"    \"\"\"Shout.\"\"\"\n    return {'text': str(params.get('text', '')).upper()}\n"),
}


def test_an_app_bundle_has_no_code_and_nothing_to_build(docker: _Docker, tmp_path: Path) -> None:
    report = check.run_check(tmp_path, _write(tmp_path, dict(WITHOUT_CODE)))
    assert report["ok"], report
    assert report["hosted"] is False
    assert [s["name"] for s in report["steps"]] == ["lint", "permissions", "handlers"]
    assert any("no worker image to build" in item for item in report["not_checked"])
    assert report["commands"] == [] and report["tools"] == []
    assert docker.calls == []


def test_a_bundle_with_code_is_hosted_and_builds_on_no_requirements_when_it_declares_none(
        docker: _Docker, tmp_path: Path) -> None:
    """No config/exec.yaml: having code makes it hosted, and its image holds the SDK alone."""
    docker.summary = {**docker.summary, "requirements_sha256": hashlib.sha256(b"").hexdigest(),
                      "packages": ["motet-sdk==0.5.0"]}
    report = check.run_check(tmp_path, dict(CODE_WITHOUT_EXEC), base_image="reg/bundle-base:v1")
    assert report["ok"] and report["hosted"] is True, report
    assert [s["name"] for s in report["steps"]] == ["lint", "permissions", "handlers", "build", "describe"]
    assert report["content_key"] == sdk_build.content_key(requirements=b"", base_identity=IDENTITY["identity"],
                                                          sdk_sha256=sdk_build.sdk_wheel().sha256)
    assert report["steps"][3]["packages"] == ["motet-sdk==0.5.0"]


def test_bad_permissions_and_lint_fail_the_check(docker: _Docker, tmp_path: Path) -> None:
    files = dict(FILES)
    files["manifest.yaml"] = b"format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '1'\npermissions:\n  memory: write\n"
    files["commands/broken.py"] = b"def broken(:\n"
    report = check.run_check(tmp_path, files, build=False)
    steps = {s["name"]: s for s in report["steps"]}
    assert not report["ok"]
    assert not steps["lint"]["ok"] and steps["lint"]["where"] == "this interpreter"
    assert any("memory" in p for p in steps["permissions"]["problems"])


def test_lint_runs_in_the_image_when_the_runtime_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[List[str]] = []

    def fake(args: List[str], *, timeout: float) -> Any:
        calls.append(list(args))
        mounted = args[args.index("-v") + 1].split(":")[0]
        assert sorted(p.relative_to(mounted).as_posix() for p in Path(mounted).rglob("*") if p.is_file()) == sorted(FILES)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"passed": True, "errors": []}), stderr="")

    monkeypatch.setattr(sdk_build, "_docker", fake)
    step = check.lint(dict(FILES), image="reg/worker-base:v1")
    assert step == {"name": "lint", "ok": True, "where": "image reg/worker-base:v1", "errors": []}
    (argv,) = calls
    assert argv[:5] == ["docker", "run", "--rm", "--network", "none"] and "reg/worker-base:v1" in argv


def test_the_default_images_follow_the_sdk_release(monkeypatch: pytest.MonkeyPatch) -> None:
    for env in (sdk_build.ENV_BASE_IMAGE, check.ENV_LINT_IMAGE, sdk_build.ENV_IMAGE_REGISTRY):
        monkeypatch.delenv(env, raising=False)
    tag = sdk_build.release_tag()
    assert sdk_build.default_base_image() == f"ghcr.io/motet-ai/bundle-base:{tag}"
    assert check.default_lint_image() == f"ghcr.io/motet-ai/worker-base:{tag}"
    monkeypatch.setenv(sdk_build.ENV_IMAGE_REGISTRY, "reg.local/")
    assert sdk_build.default_base_image() == f"reg.local/bundle-base:{tag}"
    monkeypatch.setenv(sdk_build.ENV_BASE_IMAGE, "mine/base:1")
    assert sdk_build.default_base_image() == "mine/base:1"


def test_bundle_files_leave_out_local_state_and_caches(tmp_path: Path) -> None:
    for rel in ("manifest.yaml", "commands/a.py", "commands/__pycache__/a.cpython-311.pyc", ".motet/state.json",
                ".git/HEAD", "cli/tool.py", "tests/.pytest_cache/x", "notes.pyc"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    (tmp_path / ".bundleignore").write_text("# host-only\ncli\n")
    assert sorted(check.bundle_files(tmp_path)) == [".bundleignore", "commands/a.py", "manifest.yaml"]


def test_the_content_key_moves_with_each_input_and_nothing_else() -> None:
    base = dict(bundle_id="sales", requirements=REQS, base_identity="i" * 64)
    key = sdk_build.content_key(**base)
    assert key == sdk_build.content_key(**base) and len(key) == 64
    for change in ({"bundle_id": "crm"}, {"requirements": b"tabulate==0.9.1\n"}, {"base_identity": "j" * 64},
                   {"tooling": "t" * 64}):
        assert sdk_build.content_key(**{**base, **change}) != key, change


def test_the_base_identity_names_the_interpreter_packages_and_sdk() -> None:
    from motet_sdk.bundle_build.identity import base_identity

    described = base_identity()
    assert described["python"].startswith("3.") and described["machine"]
    assert any(p.startswith("pydantic==") for p in described["packages"])
    assert len(described["sdk"]["files_sha256"]) == 64
    assert described == base_identity()


def test_the_platform_builds_with_the_checks_recipe_context_and_command_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from motet.core.bundles import bundle_image_build as platform_build

    assert platform_build.WORKER_DOCKERFILE == sdk_build.BUNDLE_DOCKERFILE
    assert platform_build.WORKER_TARGET == sdk_build.BUNDLE_TARGET
    calls: List[List[str]] = []
    monkeypatch.setattr(platform_build.subprocess, "run",
                        lambda argv, **_: calls.append(list(argv)) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    args = {"BUNDLE_BASE_IMAGE": "b", "BUNDLE_ID": "sales"}
    platform_build._DockerCliBackend(5, 5).build_dockerfile(
        context_dir=tmp_path, dockerfile=sdk_build.BUNDLE_DOCKERFILE, image_ref="r/x:1", build_args=args, target="bundle")
    assert calls == [sdk_build.build_argv(context_dir=tmp_path, image_ref="r/x:1", build_args=args)]


def test_the_cli_exits_nonzero_and_prints_json(docker: _Docker, tmp_path: Path) -> None:
    from click.testing import CliRunner

    from motet_sdk.cli.bundle import bundle_group

    for rel, content in FILES.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(content)
    ok = CliRunner().invoke(bundle_group, ["check", str(tmp_path), "--base", "reg/bundle-base:v1", "--json"])
    assert ok.exit_code == 0, ok.output
    assert json.loads(ok.output)["content_key"]
    docker.build_rc = 1
    failed = CliRunner().invoke(bundle_group, ["check", str(tmp_path), "--base", "reg/bundle-base:v1"])
    assert failed.exit_code == 1 and "❌ check failed" in failed.output


def test_the_cli_shows_why_a_describe_failed(docker: _Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A bundle whose code does not import: the check names the import error and the file and line it came from."""
    from click.testing import CliRunner

    import motet_sdk.bundle_build.describe as describe_module
    from motet_sdk.cli.bundle import bundle_group

    for rel, content in FILES.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(content)
    tail = ('Traceback (most recent call last):\n  File "/bundle/sales/commands/hello.py", line 3, in <module>\n'
            "    import structlog\nModuleNotFoundError: No module named 'structlog'\n")

    def _fail(image: str, bundle_id: str, files: Dict[str, bytes]) -> Dict[str, Any]:
        raise describe_module.DescribeError(
            f"describe failed in {image} (exit 3): ModuleNotFoundError: No module named 'structlog'",
            details={"stderr_tail": tail, "exit_code": 3})

    monkeypatch.setattr(describe_module, "describe_in_image", _fail)
    failed = CliRunner().invoke(bundle_group, ["check", str(tmp_path), "--base", "reg/bundle-base:v1"])
    assert failed.exit_code == 1
    assert "(exit 3): ModuleNotFoundError: No module named 'structlog'" in failed.output
    assert 'File "/bundle/sales/commands/hello.py", line 3, in <module>' in failed.output

