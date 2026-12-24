"""
Motet - Deployer-side Bundle Exec Image Build Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Unit tests for the bundle exec image build in
    ``motet.core.bundles.bundle_image_build`` (``build_and_pin_exec_image``),
    the shared ``_DockerCliBackend`` steps, and the ``requirements_path`` lint.

    - Skip paths: builds disabled, no exec block, the bundle's own
      ``oci_image_ref``, no ``requirements_path``.
    - Failures raise ``BundleImageBuildError`` (a publish failure): no
      registry, unsafe or missing requirements, a failed build or audit, a
      summary that is not JSON, a requirements hash that differs.
    - The happy path builds the ``exec`` target of
      ``docker/images/bundle-exec-from-requirements/Dockerfile`` on the
      bundle's image stack over a context of only the requirements and the
      shared build inputs, pins by digest, and records ``exec_build``.
    - The real backend's push/digest and build-failure handling, with
      subprocess stubbed; its CLI calls wait off a command portal's loop.
    - Skill scripts' ``# /// script`` blocks: a bundle with blocks builds
      with or without ``requirements_path``, on ``code`` when it names no
      stack, to the ``exec-inline`` target over a context that adds
      ``inline.json`` (blocks only, no script code); the inline record's
      index hash and the catalog's ``inline_dependencies_sha256`` are
      checked, and ``exec_build.inline`` records each script.

Dependencies:
    - pytest: test runner
    - motet.core.bundles.bundle_image_build / bundle_lint: code under test

Usage:
    pytest tests/unit/core/orchestration/test_bundle_image_build.py -q

Notes:
    - No docker daemon: the backend is faked, or its ``_run`` is stubbed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from motet_sdk import bundle_build as sdk_build

from motet.core.bundles import bundle_image_build as build
from motet.core.bundles import bundle_lint
from motet.core.bundles.bundle_image_build import (
    BundleImageBuildError,
    _DockerCliBackend,
    build_and_pin_exec_image,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
REGISTRY = "registry.example.com/acme"
REQS = b"requests==2.31.0\n"
REQS_SHA = hashlib.sha256(REQS).hexdigest()
PINNED = f"{REGISTRY}/motet-bundle-exec-acme.demo@sha256:" + "a" * 64
META = {"requirements_path": "exec/requirements.txt"}
FILES = {"exec/requirements.txt": REQS}


# ---------------------------------------------------------------------------
# Fakes / helpers
# ---------------------------------------------------------------------------


@dataclass
class _CompletedStub:
    """Stand-in for ``subprocess.CompletedProcess``; the backend reads only these."""

    returncode: int
    stdout: str
    stderr: str


def _summary(**overrides: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "packages": ["requests==2.31.0", "urllib3==2.2.1"],
        "findings": [{"package": "urllib3", "version": "2.2.1", "id": "GHSA-x", "severity": ["MODERATE"]}],
        "blocking": [],
        "sbom_sha256": "c" * 64,
        "requirements_sha256": REQS_SHA,
    }
    out.update(overrides)
    return out


class _FakeBackend:
    """Records what the orchestrator asks the docker backend to do."""

    def __init__(self, summary: Dict[str, Any] | bytes | None = None, *, build_error: Exception | None = None) -> None:
        self.summary = _summary() if summary is None else summary
        self.build_error = build_error
        self.builds: List[Dict[str, Any]] = []
        self.read: List[tuple[str, str]] = []
        self.pushed: List[str] = []

    def build_dockerfile(self, *, context_dir: Path, dockerfile: Path, image_ref: str, build_args: Dict[str, str],
                         target: str | None = None) -> str:
        self.builds.append({
            "files": sorted(p.name for p in context_dir.iterdir()),
            "requirements": (context_dir / "requirements.in").read_bytes(),
            "dockerfile": dockerfile, "target": target, "image_ref": image_ref, "build_args": dict(build_args),
        })
        if self.build_error is not None:
            raise self.build_error
        return "ok"

    def read_image_file(self, image_ref: str, path: str) -> bytes:
        self.read.append((image_ref, path))
        return self.summary if isinstance(self.summary, bytes) else json.dumps(self.summary).encode()

    def push_and_pin(self, image_ref: str) -> str:
        self.pushed.append(image_ref)
        return PINNED


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A leaked deployer-build or image-stack variable must not change skip or stack behavior."""
    for key in (
        "MOTET_DEPLOYER_BUILD_ENABLED",
        "MOTET_DEPLOYER_BUILD_REGISTRY",
        "MOTET_DEPLOYER_BUILD_TAG_PREFIX",
        "MOTET_DEPLOYER_BUILD_TIMEOUT_SECONDS",
        "MOTET_DEPLOYER_PUSH_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(key, raising=False)
    for key in list(os.environ):
        if key.startswith("MOTET_IMAGE_STACK_"):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_DEPLOYER_BUILD_ENABLED", "true")
    monkeypatch.setenv("MOTET_DEPLOYER_BUILD_REGISTRY", REGISTRY)


def _build(backend: _FakeBackend, *, meta: Dict[str, Any] | None = None, files: Dict[str, bytes] | None = None,
           bundle_id: str = "acme.demo", version: str = "v1") -> Dict[str, Any] | None:
    return build_and_pin_exec_image(
        bundle_id=bundle_id,
        bundle_version=version,
        bundle_files=FILES if files is None else files,
        exec_meta=dict(META) if meta is None else meta,
        backend=backend,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# Skip paths (no build)
# ---------------------------------------------------------------------------


def test_disabled_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """``MOTET_DEPLOYER_BUILD_ENABLED=false`` is the opt-out: no build, no change."""
    monkeypatch.setenv("MOTET_DEPLOYER_BUILD_ENABLED", "false")
    backend = _FakeBackend()
    assert _build(backend) is None
    assert backend.builds == []


def test_no_exec_meta_returns_none(enabled: None) -> None:
    backend = _FakeBackend()
    for meta in (None, {}):
        assert build_and_pin_exec_image(bundle_id="acme.demo", bundle_version="v1", bundle_files={},
                                        exec_meta=meta, backend=backend) is None  # type: ignore[arg-type]
    assert backend.builds == []


def test_bundle_pin_always_wins(enabled: None) -> None:
    """A bundle's own ``oci_image_ref`` is never rebuilt or overwritten."""
    backend = _FakeBackend()
    meta = {"oci_image_ref": f"{REGISTRY}/demo@sha256:" + "a" * 64, **META}
    assert _build(backend, meta=meta) is None
    assert backend.builds == []


def test_no_requirements_path_returns_none(enabled: None) -> None:
    """Only a stack and nothing to install: the stack image is the exec image."""
    backend = _FakeBackend()
    assert _build(backend, meta={"base_image_stack": "python-minimal"}, files={}) is None
    assert backend.builds == []


# ---------------------------------------------------------------------------
# Failures are publish failures
# ---------------------------------------------------------------------------


def test_enabled_without_registry_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_DEPLOYER_BUILD_ENABLED", "true")
    backend = _FakeBackend()
    with pytest.raises(BundleImageBuildError, match="MOTET_DEPLOYER_BUILD_REGISTRY"):
        _build(backend)
    assert backend.builds == []


@pytest.mark.parametrize("bad", ["/etc/passwd", "../../etc/shadow", "exec/../../leak.txt"])
def test_unsafe_requirements_path_rejected(enabled: None, bad: str) -> None:
    with pytest.raises(BundleImageBuildError):
        _build(_FakeBackend(), meta={"requirements_path": bad}, files={bad: b"x"})


def test_missing_requirements_blob_raises(enabled: None) -> None:
    with pytest.raises(BundleImageBuildError, match="not present in bundle files"):
        _build(_FakeBackend(), files={})


def test_build_failure_propagates_and_nothing_is_pushed(enabled: None) -> None:
    """A failed build (a resolution conflict, a blocking audit finding) fails publish."""
    err = BundleImageBuildError("docker build failed with exit code 1: pip-audit: fixable HIGH/CRITICAL")
    backend = _FakeBackend(build_error=err)
    with pytest.raises(BundleImageBuildError, match="pip-audit"):
        _build(backend)
    assert backend.pushed == []


def test_summary_that_is_not_json_raises(enabled: None) -> None:
    backend = _FakeBackend(b"not json")
    with pytest.raises(BundleImageBuildError, match="summary.json"):
        _build(backend)
    assert backend.pushed == []


@pytest.mark.parametrize("label,meta,summary", [
    ("bundle", dict(META), _summary(requirements_sha256="d" * 64)),
    ("catalog", {**META, "requirements_sha256": "c" * 64}, _summary()),
])
def test_requirements_sha_mismatch_raises(enabled: None, label: str, meta: Dict[str, Any],
                                          summary: Dict[str, Any]) -> None:
    """The image must be built from the bytes the catalog row records; a mismatch is never pushed."""
    backend = _FakeBackend(summary)
    with pytest.raises(BundleImageBuildError, match=f"mismatch between {label}"):
        _build(backend, meta=meta)
    assert backend.pushed == []


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_happy_path_builds_audited_image_and_pins_by_digest(enabled: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_DEPLOYER_BUILD_TAG_PREFIX", "motet-bundle-exec")
    backend = _FakeBackend()
    meta_in = {**META, "requirements_sha256": REQS_SHA, "base_image_stack": "python-minimal"}

    result = _build(backend, meta=meta_in, version="abc1234")

    assert result is not None
    assert result["oci_image_ref"] == PINNED
    assert result["requirements_path"] == "exec/requirements.txt"
    assert result["requirements_sha256"] == REQS_SHA
    assert result["base_image_stack"] == "python-minimal"
    assert result["exec_build"] == {
        "base_image": "python:3.14-slim",
        "base_image_stack": "python-minimal",
        "packages": ["requests==2.31.0", "urllib3==2.2.1"],
        "findings": _summary()["findings"],
        "sbom_sha256": "c" * 64,
        "sbom_path": "/opt/bundle.meta/sbom.cdx.json",
    }
    assert "oci_image_ref" not in meta_in and "exec_build" not in meta_in

    (b,) = backend.builds
    # Only the requirements and the shared build inputs reach the context; the inline step and an inline.json
    # listing no scripts too, since the exec Dockerfile's resolve stage copies them for every bundle.
    assert b["files"] == ["build_bundle_env.py", "build_inline_env.py", "bundle-build.txt", "inline.json",
                          "python_bytecode.py", "requirements.in"]
    assert b["requirements"] == REQS
    assert b["dockerfile"] == REPO_ROOT / "docker/images/bundle-exec-from-requirements/Dockerfile"
    assert b["target"] == "exec"
    assert b["build_args"] == {
        "BASE_IMAGE": "python:3.14-slim",
        "BASE_IMAGE_STACK": "python-minimal",
        "REQUIREMENTS_SHA256": REQS_SHA,
    }
    tagged = f"{REGISTRY}/motet-bundle-exec-acme.demo:abc1234"
    assert b["image_ref"] == tagged
    # The summary is read from the built image before it is pushed.
    assert backend.read == [(tagged, "/opt/bundle.meta/summary.json")]
    assert backend.pushed == [tagged]


def test_image_ref_normalizes_unsafe_bundle_id(enabled: None) -> None:
    """Bundle ids and versions become an OCI-safe, lowercase name and tag."""
    backend = _FakeBackend()
    assert _build(backend, bundle_id="Org/Team::Thing!", version="v1.2.3+build/42") is not None
    name, _, tag = backend.builds[0]["image_ref"].rpartition(":")
    assert name.startswith(f"{REGISTRY}/")
    name_only = name[len(f"{REGISTRY}/"):]
    assert name_only == name_only.lower()
    for ch in ("/", ":", "!", "+", " "):
        assert ch not in name_only
    assert "+" not in tag and "/" not in tag
    assert 0 < len(tag) <= 128


# ---------------------------------------------------------------------------
# The image stack is the base
# ---------------------------------------------------------------------------


def test_known_pinned_stack_is_the_base_image(enabled: None, monkeypatch: pytest.MonkeyPatch) -> None:
    office = "registry.example.com/motet/office@sha256:" + "c" * 64
    monkeypatch.setenv("MOTET_IMAGE_STACK_PYTHON_OFFICE", office)
    backend = _FakeBackend()
    result = _build(backend, meta={**META, "base_image_stack": "python-office"})
    assert result is not None
    assert backend.builds[0]["build_args"]["BASE_IMAGE"] == office
    assert backend.builds[0]["build_args"]["BASE_IMAGE_STACK"] == "python-office"
    assert result["exec_build"]["base_image"] == office


def test_runtime_capabilities_pick_the_stack(enabled: None, monkeypatch: pytest.MonkeyPatch) -> None:
    ds = "registry.example.com/motet/ds@sha256:" + "d" * 64
    monkeypatch.setenv("MOTET_IMAGE_STACK_PYTHON_DS", ds)
    monkeypatch.setenv("MOTET_IMAGE_STACK_PYTHON_DS_CAPABILITIES", "python,pandas")
    backend = _FakeBackend()
    result = _build(backend, meta={**META, "runtime_capabilities": ["pandas"]})
    assert result is not None
    assert backend.builds[0]["build_args"]["BASE_IMAGE"] == ds
    assert result["exec_build"]["base_image_stack"] == "python-ds"


@pytest.mark.parametrize("meta,stack", [
    ({**META, "base_image_stack": "definitely-not-real"}, "definitely-not-real"),  # unknown
    ({**META, "base_image_stack": "python-office"}, "python-office"),  # builtin, unpinned
    ({**META, "runtime_capabilities": ["gpu"]}, ""),  # no stack satisfies
    (dict(META), ""),  # nothing declared
])
def test_unresolved_stack_builds_on_the_default_base(enabled: None, meta: Dict[str, Any], stack: str) -> None:
    """Validate warns about these; the build still produces an audited image."""
    backend = _FakeBackend()
    result = _build(backend, meta=meta)
    assert result is not None
    args = backend.builds[0]["build_args"]
    assert args["BASE_IMAGE"] == build.EXEC_DEFAULT_BASE_IMAGE == "python:3.14-slim"
    assert args["BASE_IMAGE_STACK"] == stack
    assert result["exec_build"]["base_image"] == "python:3.14-slim"


# ---------------------------------------------------------------------------
# Real _DockerCliBackend with subprocess stubbed
# ---------------------------------------------------------------------------


def _stub_run(backend: _DockerCliBackend, responses: Dict[str, _CompletedStub], calls: List[List[str]]):
    def fake_run(argv: List[str], *, timeout_s: int, env=None):  # type: ignore[no-untyped-def]
        calls.append(argv)
        for prefix, response in responses.items():
            if " ".join(argv).startswith(prefix):
                return response
        raise AssertionError(f"Unexpected subprocess call: {argv}")

    return patch.object(backend, "_run", side_effect=fake_run)


_NAME = f"{REGISTRY}/motet-mcp-github"
_LISTED, _STORED = "sha256:" + "a" * 64, "sha256:" + "b" * 64
_PARTIAL_PUSH = f"""The push refers to repository [{_NAME}]
95459497489f: Pushed
v1: digest: {_STORED} size: 1917

 Info -> Not all multiplatform-content is present and only the available single-platform image was pushed
         {_LISTED} -> {_STORED}
"""


def test_push_and_pin_records_the_digest_the_registry_stored() -> None:
    """Of a multi-platform image the engine holds in part, the push stores one platform's image, which the pin names."""
    backend = _DockerCliBackend(build_timeout_s=30, push_timeout_s=30)
    calls: List[List[str]] = []
    with _stub_run(backend, {"docker push": _CompletedStub(0, _PARTIAL_PUSH, ""),
                             "docker image inspect": _CompletedStub(1, "", "No such image"),
                             "docker pull": _CompletedStub(0, "", "")}, calls):
        assert backend.push_and_pin(f"{_NAME}:v1") == f"{_NAME}@{_STORED}"
    assert calls[0] == ["docker", "push", f"{_NAME}:v1"]
    assert calls[-1] == ["docker", "pull", f"{_NAME}@{_STORED}"]  # the engine did not know it by that name


def test_push_and_pin_pulls_nothing_the_engine_already_has() -> None:
    backend = _DockerCliBackend(build_timeout_s=30, push_timeout_s=30)
    calls: List[List[str]] = []
    with _stub_run(backend, {"docker push": _CompletedStub(0, f"v1: digest: {_STORED} size: 856\n", ""),
                             "docker image inspect": _CompletedStub(0, _STORED, "")}, calls):
        assert backend.push_and_pin(f"{_NAME}:v1") == f"{_NAME}@{_STORED}"
    assert not [argv for argv in calls if argv[1] == "pull"]


@pytest.mark.parametrize("pushed,pulled,message", [
    ("95459497489f: Pushed\n", 0, "named no digest"),
    (_PARTIAL_PUSH, 1, "cannot be pulled back"),
])
def test_push_and_pin_never_names_an_image_the_registry_may_not_have(pushed: str, pulled: int, message: str) -> None:
    backend = _DockerCliBackend(build_timeout_s=30, push_timeout_s=30)
    with _stub_run(backend, {"docker push": _CompletedStub(0, pushed, ""),
                             "docker image inspect": _CompletedStub(1, "", "No such image"),
                             "docker pull": _CompletedStub(pulled, "", "not found")}, []):
        with pytest.raises(BundleImageBuildError, match=message):
            backend.push_and_pin(f"{_NAME}:v1")


def test_build_dockerfile_runs_the_target_with_buildkit(tmp_path: Path) -> None:
    backend = _DockerCliBackend(build_timeout_s=30, push_timeout_s=30)
    calls: List[List[str]] = []
    with _stub_run(backend, {"docker build": _CompletedStub(0, "done", "")}, calls):
        backend.build_dockerfile(context_dir=tmp_path, dockerfile=Path("/r/Dockerfile"), image_ref="x/y:1",
                                 build_args={"BASE_IMAGE": "python:3.14-slim"}, target="exec")
    assert calls == [["docker", "build", "--provenance=false", "-f", "/r/Dockerfile", "-t", "x/y:1", "--target", "exec",
                      "--build-arg", "BASE_IMAGE=python:3.14-slim", str(tmp_path)]]


def test_build_dockerfile_failure_leads_with_the_build_step_reason(tmp_path: Path) -> None:
    """The resolve stage's BUNDLE_BUILD_FAILED line is the publish error's message."""
    backend = _DockerCliBackend(build_timeout_s=30, push_timeout_s=30)
    output = ("#9 [resolve 4/4] RUN python /work/build_bundle_env.py\n"
              "#9 41.2 BUNDLE_BUILD_FAILED pip-audit: fixable HIGH/CRITICAL vulnerabilities: "
              "urllib3==2.2.1 GHSA-x (fixed in 2.2.2)\n#9 ERROR: process did not complete successfully\n")
    with _stub_run(backend, {"docker build": _CompletedStub(1, "", output)}, []):
        with pytest.raises(BundleImageBuildError) as exc:
            backend.build_dockerfile(context_dir=tmp_path, dockerfile=Path("/r/Dockerfile"), image_ref="x/y:1",
                                     build_args={}, target="exec")
    assert str(exc.value).startswith("docker build failed with exit code 1: pip-audit: fixable HIGH/CRITICAL")
    assert "urllib3==2.2.1 GHSA-x" in str(exc.value)
    assert "ERROR" not in str(exc.value)
    assert exc.value.details["exit_code"] == 1


def test_docker_cli_runs_off_the_portal_loop() -> None:
    """On a command portal the CLI waits on a thread: the loop keeps running (a member re-claims its entries there)."""
    from motet.core.workers.sync_portal import run_sync_command_with_portal

    backend = _DockerCliBackend(build_timeout_s=30, push_timeout_s=30)
    ticks: List[float] = []

    async def scenario() -> int:
        async def tick() -> None:
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.05)

        ticker = asyncio.create_task(tick())
        await asyncio.sleep(0)
        try:
            proc = await run_sync_command_with_portal(backend._run, ["sleep", "0.6"], timeout_s=10)
        finally:
            ticker.cancel()
        return proc.returncode

    assert asyncio.run(scenario()) == 0
    assert len(ticks) >= 5  # about 12 at 50 ms; a loop held by the subprocess ticks once


def test_docker_cli_timeout_is_a_build_error() -> None:
    backend = _DockerCliBackend(build_timeout_s=30, push_timeout_s=30)
    with pytest.raises(BundleImageBuildError) as exc:
        backend._run(["sleep", "5"], timeout_s=1)
    assert "exceeded 1s timeout" in str(exc.value)


def test_build_step_reason_keeps_the_resolver_explanation() -> None:
    """uv explains a refused resolution on the lines after BUNDLE_BUILD_FAILED."""
    output = (
        "#9 [resolve 5/5] RUN python /work/build_bundle_env.py\n"
        "#9 1.048 BUNDLE_BUILD_FAILED the bundle's requirements do not resolve against the base image's packages:\n"
        "#9 1.048 error: No solution found when resolving dependencies\n"
        "#9 1.049   cause: Because docopt==0.6.2 has no usable wheels and you require docopt==0.6.2, "
        "we can conclude that your requirements are unsatisfiable.\n"
        "#9 1.049 \n"
        "#9 ERROR: process did not complete successfully: exit code: 1\n"
    )
    assert sdk_build.build_failure_reason(output) == (
        "the bundle's requirements do not resolve against the base image's packages:\n"
        "error: No solution found when resolving dependencies\n"
        "  cause: Because docopt==0.6.2 has no usable wheels and you require docopt==0.6.2, "
        "we can conclude that your requirements are unsatisfiable."
    )
    assert sdk_build.build_failure_reason("BUNDLE_BUILD_FAILED pip check failed\nmore") == "pip check failed"
    assert sdk_build.build_failure_reason("#5 ERROR: failed to pull base image") is None


# ---------------------------------------------------------------------------
# The Dockerfile and the lint
# ---------------------------------------------------------------------------


def test_exec_image_keeps_the_audited_prefix_and_not_the_tools() -> None:
    """The exec stage takes /opt/bundle and its record from resolve; the tools venv stays behind."""
    text = (REPO_ROOT / build.EXEC_DOCKERFILE).read_text()
    resolve, _, rest = text.partition("AS exec\n")
    exec_stage, _, inline_stage = rest.partition("AS exec-inline")
    assert ("COPY bundle-build.txt requirements.in build_bundle_env.py build_inline_env.py python_bytecode.py "
            "inline.json /work/") in resolve
    assert "--require-hashes" in resolve
    copies = [line.split()[1:] for line in exec_stage.splitlines() if line.startswith("COPY")]
    assert copies == [["--from=resolve", "/opt/bundle", "/opt/bundle"],
                      ["--from=resolve", "/opt/bundle.meta", "/opt/bundle.meta"]]
    assert "bundle-tools" not in exec_stage
    # The inline stage adds only the wheels; its check's scripts are bind mounts, not layers.
    inline_copies = [line.split()[1:] for line in inline_stage.splitlines() if line.startswith("COPY")]
    assert inline_copies == [["--from=resolve", "/opt/bundle.wheels", "/opt/bundle.wheels"],
                             ["--from=resolve", "/opt/bundle.python", "/opt/bundle.python"]]
    assert "UV_OFFLINE=1" in inline_stage and "UV_FIND_LINKS=/opt/bundle.wheels" in inline_stage
    assert "--mount=type=bind,source=build_inline_env.py" in inline_stage and "--check" in inline_stage


def _requirements_errors(key: str, req: bytes) -> List[str]:
    files = {"config/exec.yaml": f"{key}: exec/requirements.txt\n".encode(), "exec/requirements.txt": req}
    return [e.message for e in bundle_lint._lint_exec_bundle_paths(files) if e.severity == "error"]


@pytest.mark.parametrize("line", ["-e .", "--index-url https://evil", "--extra-index-url https://evil",
                                  "git+https://x/y.git", "pkg @ https://x/pkg.whl", "./local/pkg",
                                  "-r other.txt", "--hash=sha256:abc"])
def test_lint_rejects_non_plain_exec_requirements(line: str) -> None:
    errors = _requirements_errors("requirements_path", f"{line}\n".encode())
    assert errors and "requirements_path must list plain package requirements" in errors[0]


def test_lint_leaves_the_runtime_rule_to_worker_requirements() -> None:
    """An exec image has no Motet runtime to clash with; a worker image never holds it."""
    assert _requirements_errors("requirements_path", b"motet>=0.1\n") == []
    assert _requirements_errors("worker_requirements_path", b"motet>=0.1\n")


def test_shipped_exec_bundle_requirements_pass_the_lint() -> None:
    req = (REPO_ROOT / "tests/bundles/skills-vendor-demo/exec/requirements.txt").read_bytes()
    assert _requirements_errors("requirements_path", req) == []



# ---------------------------------------------------------------------------
# Skill scripts' inline (PEP 723) dependencies
# ---------------------------------------------------------------------------

BLOCK = '# /// script\n# requires-python = ">=3.11"\n# dependencies = ["pypdf>=5"]\n# ///\n'
INLINE_FILES = {"skills/pdf/SKILL.md": b"---\nname: pdf\ndescription: x\n---\n",
                "skills/pdf/scripts/fill.py": (BLOCK + "import pypdf\nSECRET_CODE = 1\n").encode()}


class _InlineBackend(_FakeBackend):
    """A backend whose image also holds the inline record, with the index hash the build saw."""

    def __init__(self, *, index_sha: str | None = None, **kw: Any) -> None:
        super().__init__(_summary(requirements_sha256=hashlib.sha256(b"").hexdigest(), packages=[], findings=[]), **kw)
        self.index_sha = index_sha
        self.inline_index = b""

    def build_dockerfile(self, *, context_dir: Path, **kw: Any) -> str:  # type: ignore[override]
        self.inline_index = (context_dir / "inline.json").read_bytes()
        return super().build_dockerfile(context_dir=context_dir, **kw)

    def read_image_file(self, image_ref: str, path: str) -> bytes:
        if path == build.INLINE_SUMMARY_PATH:
            self.read.append((image_ref, path))
            return json.dumps({
                "index_sha256": self.index_sha or hashlib.sha256(self.inline_index).hexdigest(),
                "scripts": [{"path": "skills/pdf/scripts/fill.py", "lockfile": False,
                             "installed": {"pypdf": "6.1.0"}, "findings": [], "sbom_sha256": "d" * 64}],
            }).encode()
        return super().read_image_file(image_ref, path)


def _inline_meta(files: Dict[str, bytes] = INLINE_FILES, **extra: Any) -> Dict[str, Any]:
    from motet_sdk.inline_script import inline_dependencies_sha256, inline_scripts

    return {"inline_scripts": [s.catalog_entry() for s in inline_scripts(files)],
            "inline_dependencies_sha256": inline_dependencies_sha256(inline_scripts(files), files), **extra}


def test_a_bundle_with_only_blocks_builds_the_inline_target_on_code(enabled: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_IMAGE_STACK_CODE", "ghcr.io/motet-ai/code-stack@sha256:" + "e" * 64)
    backend = _InlineBackend()
    result = _build(backend, meta=_inline_meta(), files=INLINE_FILES)
    assert result is not None and result["oci_image_ref"] == PINNED
    (b,) = backend.builds
    assert b["target"] == "exec-inline"
    assert b["files"] == ["build_bundle_env.py", "build_inline_env.py", "bundle-build.txt", "inline.json",
                          "python_bytecode.py", "requirements.in"]
    assert b["requirements"] == b""
    assert b["build_args"]["BASE_IMAGE_STACK"] == "code"
    assert b"SECRET_CODE" not in backend.inline_index and b"import pypdf" not in backend.inline_index
    assert result["base_image_stack"] == "code"
    assert result["exec_build"]["inline"] == [{"path": "skills/pdf/scripts/fill.py", "lockfile": False, "python": "",
                                               "packages": ["pypdf==6.1.0"], "findings": [], "sbom_sha256": "d" * 64}]


def test_blocks_beside_requirements_build_both(enabled: None) -> None:
    files = {**INLINE_FILES, **FILES}
    backend = _InlineBackend()
    backend.summary = _summary()
    result = _build(backend, meta={**META, "requirements_sha256": REQS_SHA, **_inline_meta(files),
                                   "base_image_stack": "python-office"}, files=files)
    assert result is not None and result["exec_build"]["packages"] == ["requests==2.31.0", "urllib3==2.2.1"]
    assert backend.builds[0]["requirements"] == REQS and backend.builds[0]["target"] == "exec-inline"
    assert "base_image_stack" in result and result["base_image_stack"] == "python-office"


def test_runtime_capabilities_also_ask_for_uv(enabled: None, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: List[Any] = []
    real = build._resolve_exec_base

    def _spy(bundle_id: str, meta: Dict[str, Any], *, inline: bool = False) -> Any:
        seen.append(inline)
        return real(bundle_id, meta, inline=inline)

    import motet.core.execution.image_stacks as stacks
    asked: List[List[str]] = []
    monkeypatch.setattr(stacks, "resolve_image_stack_for_capabilities",
                        lambda caps: asked.append(list(caps)) or stacks.ImageStackResolution(required_capabilities=tuple(caps)))
    monkeypatch.setattr(build, "_resolve_exec_base", _spy)
    _build(_InlineBackend(), meta=_inline_meta(runtime_capabilities=["libreoffice"]), files=INLINE_FILES)
    assert seen == [True] and asked == [["libreoffice", "uv"]]


def test_a_changed_block_is_refused_before_the_build(enabled: None) -> None:
    backend = _InlineBackend()
    stale = _inline_meta()
    changed = {**INLINE_FILES, "skills/pdf/scripts/fill.py": BLOCK.replace("pypdf>=5", "pypdf>=6").encode()}
    with pytest.raises(BundleImageBuildError, match="inline_dependencies_sha256 mismatch"):
        _build(backend, meta=stale, files=changed)
    assert backend.builds == []


def test_an_image_built_from_another_index_is_not_pushed(enabled: None) -> None:
    backend = _InlineBackend(index_sha="0" * 64)
    with pytest.raises(BundleImageBuildError, match="inline.json hash mismatch"):
        _build(backend, meta=_inline_meta(), files=INLINE_FILES)
    assert backend.pushed == []


def test_a_bundle_without_blocks_or_requirements_still_builds_nothing(enabled: None) -> None:
    files = {"skills/pdf/SKILL.md": b"---\nname: pdf\ndescription: x\n---\n", "skills/pdf/scripts/x.py": b"print(1)\n"}
    assert _build(_InlineBackend(), meta={"base_image_stack": "code"}, files=files) is None


def test_the_lint_refuses_a_named_stack_without_uv() -> None:
    files = {**INLINE_FILES, "config/exec.yaml": b"base_image_stack: python-minimal\n"}
    errors = [e.message for e in bundle_lint._lint_inline_scripts(files)]
    assert any("python-minimal stack has no uv; set base_image_stack: code" in m for m in errors)
    ok = {**INLINE_FILES, "config/exec.yaml": b"base_image_stack: python-office\n"}
    assert bundle_lint._lint_inline_scripts(ok) == []



def test_a_script_that_excludes_the_stacks_python_names_the_one_to_install(enabled: None) -> None:
    files = {**INLINE_FILES, "skills/pdf/scripts/new.py": b'# /// script\n# requires-python = ">=3.12,<3.13"\n# dependencies = []\n# ///\n'}
    backend = _InlineBackend()
    _build(backend, meta=_inline_meta(files), files=files)
    index = json.loads(backend.inline_index)
    assert {s["path"]: s["python"] for s in index["scripts"]} == {
        "skills/pdf/scripts/fill.py": "", "skills/pdf/scripts/new.py": "3.12"}
