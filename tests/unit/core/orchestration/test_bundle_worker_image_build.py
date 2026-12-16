"""
Motet - Hosted Bundle Worker Image Build Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    Unit tests for the hosted bundle worker image: the deployer entry point
    ``build_and_pin_worker_image`` (with a fake docker backend), the
    ``config/exec.yaml`` ``worker_requirements_path`` lint, and the pure parts
    of ``motet_sdk/bundle_build/build_bundle_env.py`` (requirement line
    rules, resolution filtering, the audit gate).

Dependencies:
    - pytest: test runner
    - motet.core.bundles.bundle_image_build / bundle_lint: code under test

Usage:
    pytest tests/unit/core/orchestration/test_bundle_worker_image_build.py -q

Notes:
    - No docker daemon: the backend is faked; the build script's subprocess
      and OSV calls are monkeypatched.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet.core.bundles import bundle_image_build as build
from motet.core.bundles import bundle_lint
from motet_sdk import bundle_build as sdk_build

REPO_ROOT = Path(__file__).resolve().parents[4]
ENV_SCRIPT = REPO_ROOT / "motet-sdk" / "src" / "motet_sdk" / "bundle_build" / "build_bundle_env.py"
DIGEST = "localhost:5050/motet-bundle-worker-python3.14@sha256:" + "a" * 64
PYTHON_BASE = "localhost:5050/bundle-base:py3.14-v1"


def _sdk() -> Dict[str, str]:
    """What a build summary says of the SDK the image holds: this release's wheel."""
    wheel = sdk_build.sdk_wheel()
    return {"name": "motet-sdk", "version": wheel.version, "sha256": wheel.sha256, "asked": ""}


class _FakeBackend:
    def __init__(self, summary: Dict[str, Any]) -> None:
        self.summary = summary
        self.builds: List[Dict[str, Any]] = []
        self.pushed: List[str] = []

    def build_dockerfile(self, *, context_dir: Path, dockerfile: Path, image_ref: str, build_args: Dict[str, str],
                         target: str | None = None) -> str:
        self.builds.append({
            "target": target,
            "files": sorted(p.relative_to(context_dir).as_posix() for p in context_dir.rglob("*") if p.is_file()),
            "requirements": (context_dir / "requirements.in").read_text(),
            "dockerfile": dockerfile, "image_ref": image_ref, "build_args": dict(build_args),
        })
        return "ok"

    def base_identity(self, base_image: str) -> str:
        return "i" * 64

    def ensure_local(self, image_ref: str) -> bool:
        return True

    def read_image_file(self, image_ref: str, path: str) -> bytes:
        assert path == build.BUILD_SUMMARY_PATH
        return json.dumps(self.summary).encode()

    def push_and_pin(self, image_ref: str) -> str:
        self.pushed.append(image_ref)
        return DIGEST


@pytest.fixture
def hosting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(build.ENV_HOSTING_ENABLED, "true")
    monkeypatch.setenv(build.ENV_ENABLED, "true")
    monkeypatch.setenv(build.ENV_REGISTRY, "localhost:5050")
    monkeypatch.setenv(build.ENV_BUNDLE_BASE_IMAGE, "localhost:5050/bundle-base:v1")
    monkeypatch.delenv(sdk_build.runtime_base_env("python3.14"), raising=False)


FILES = {"config/exec.yaml": b"worker_requirements_path: worker/requirements.txt\n",
         "worker/requirements.txt": b"tabulate==0.9.0\n"}
META = {"worker_requirements_path": "worker/requirements.txt"}
REQS_SHA = hashlib.sha256(FILES["worker/requirements.txt"]).hexdigest()


def test_a_bundle_without_worker_requirements_is_not_hosted(hosting: None) -> None:
    assert build.build_and_pin_worker_image(bundle_id="sales", bundle_version="1.0.0", bundle_files=FILES,
                                            exec_meta={"requirements_path": "r.txt"}, backend=_FakeBackend({})) is None


def test_a_bundle_with_code_and_no_worker_requirements_gets_the_sdk_alone(hosting: None) -> None:
    """Hosted because it has code (its catalog's ``hosted``): built like any other, on no requirements."""
    empty_sha = hashlib.sha256(b"").hexdigest()
    backend = _FakeBackend({"packages": ["motet-sdk==0.5.0"], "findings": [], "sbom_sha256": "c" * 64,
                            "requirements_sha256": empty_sha, "sdk": _sdk(), "python": "3.14.10"})
    out = build.build_and_pin_worker_image(bundle_id="sales", bundle_version="1.0.0",
                                           bundle_files={"commands/lookup.py": b"# a command\n"},
                                           exec_meta={"worker_requirements_sha256": empty_sha}, backend=backend,
                                           hosted=True)
    assert out is not None and out["worker_image_ref"] == DIGEST
    assert "bundle_base" not in out["worker_build"] and out["worker_build"]["sdk"] == _sdk()
    assert out["worker_content_key"] == out["worker_build"]["content_key"]
    (b,) = backend.builds
    assert b["requirements"] == "" and backend.pushed == [b["image_ref"]]
    # A scaffold's comment-only file asks for the same packages: the same key, so the same image.
    commented = b"# The bundle's own Python packages\n"
    again = build.build_and_pin_worker_image(
        bundle_id="other", bundle_version="2.0.0",
        bundle_files={"commands/x.py": b"", "worker/requirements.txt": commented},
        exec_meta={"worker_requirements_path": "worker/requirements.txt",
                   "worker_requirements_sha256": hashlib.sha256(commented).hexdigest()}, backend=backend)
    assert again["worker_content_key"] == out["worker_content_key"]
    assert backend.builds[-1]["image_ref"] == b["image_ref"]


def test_a_hosted_build_on_a_stack_that_does_not_host_bundles_fails(hosting: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(build.ENV_HOSTING_ENABLED, "false")
    with pytest.raises(build.BundleImageBuildError, match="is hosted .* MOTET_BUNDLE_HOSTING_ENABLED is off"):
        build.build_and_pin_worker_image(bundle_id="sales", bundle_version="1.0.0", bundle_files={},
                                         exec_meta={}, backend=_FakeBackend({}), hosted=True)


def test_hosted_bundle_builds_on_its_runtimes_base_with_the_sdk_and_pins_by_digest(hosting: None) -> None:
    backend = _FakeBackend({"packages": ["motet-sdk==0.5.0", "tabulate==0.9.0"], "findings": [], "sbom_sha256": "c" * 64,
                            "requirements_sha256": REQS_SHA, "sdk": _sdk(), "python": "3.14.10"})
    out = build.build_and_pin_worker_image(bundle_id="sales", bundle_version="1.0.0", bundle_files=FILES,
                                           exec_meta={**META, "worker_requirements_sha256": REQS_SHA}, backend=backend)
    assert out is not None
    assert out["worker_image_ref"] == DIGEST
    assert out["worker_build"]["packages"] == ["motet-sdk==0.5.0", "tabulate==0.9.0"]
    assert out["worker_build"]["sbom_sha256"] == "c" * 64
    # The record names what the image holds, as a Node build's does.
    assert out["worker_build"]["runtime"] == "python3.14" and out["worker_build"]["python"] == "3.14.10"
    assert out["worker_build"]["sdk"] == _sdk() and out["worker_build"]["base_image"] == PYTHON_BASE
    (b,) = backend.builds
    # Only the requirements, this release's SDK wheel and the build's own inputs reach the context.
    wheel = sdk_build.sdk_wheel()
    assert b["files"] == ["build_bundle_env.py", "bundle-build.txt", "python_bytecode.py", "requirements.in",
                               f"sdk/{wheel.filename}"]
    assert b["requirements"] == "tabulate==0.9.0\n"
    # The SDK's bundle recipe, on the runtime's interpreter-only base beside the bundle-base ref.
    assert b["dockerfile"].as_posix().endswith("motet_sdk/bundle_build/bundle.Dockerfile")
    assert b["target"] == "bundle"
    assert b["build_args"] == {"BUNDLE_BASE_IMAGE": PYTHON_BASE, "BUNDLE_RUNTIME": "python3.14"}
    # The image belongs to its content, not to the bundle.
    key = sdk_build.content_key(requirements=b"tabulate==0.9.0\n", base_identity="i" * 64, sdk_sha256=wheel.sha256)
    assert out["worker_content_key"] == key
    assert b["image_ref"] == backend.pushed[0] == f"localhost:5050/motet-bundle-worker-python3.14:{key[:24]}"


def test_an_image_that_holds_another_sdk_is_not_pushed(hosting: None) -> None:
    other = {**_sdk(), "sha256": "0" * 64}
    backend = _FakeBackend({"packages": [], "findings": [], "sbom_sha256": "c" * 64, "requirements_sha256": REQS_SHA,
                            "sdk": other})
    with pytest.raises(build.BundleImageBuildError, match="SDK is not this release's"):
        build.build_and_pin_worker_image(bundle_id="sales", bundle_version="1.0.0", bundle_files=FILES,
                                         exec_meta=dict(META), backend=backend)


def test_a_base_ref_with_no_neighbour_needs_the_runtimes_own_variable(hosting: None,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(build.ENV_BUNDLE_BASE_IMAGE, "localhost:5050/bundle-base@sha256:" + "b" * 64)
    with pytest.raises(build.BundleImageBuildError, match="MOTET_BUNDLE_BASE_IMAGE_PYTHON3_14 is not set"):
        build.build_and_pin_worker_image(bundle_id="sales", bundle_version="1.0.0", bundle_files=FILES,
                                         exec_meta=dict(META), backend=_FakeBackend({}))
    monkeypatch.setenv("MOTET_BUNDLE_BASE_IMAGE_PYTHON3_14", "x/python-base@sha256:" + "c" * 64)
    backend = _FakeBackend({"packages": [], "findings": [], "sbom_sha256": "c" * 64, "requirements_sha256": REQS_SHA,
                            "sdk": _sdk()})
    out = build.build_and_pin_worker_image(bundle_id="sales", bundle_version="1.0.0", bundle_files=FILES,
                                           exec_meta=dict(META), backend=backend)
    assert out["worker_build"]["base_image"] == "x/python-base@sha256:" + "c" * 64


def test_docker_builds_carry_no_provenance_attestation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An attestation records build-time detail: with one, identical content would get a new pin per build."""
    calls: List[List[str]] = []

    def _run(argv: List[str], **_: Any) -> Any:
        calls.append(list(argv))
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(build.subprocess, "run", _run)
    backend = build._DockerCliBackend(build_timeout_s=5, push_timeout_s=5)
    backend.build_dockerfile(context_dir=tmp_path, dockerfile=tmp_path / "Dockerfile", image_ref="r/x:1",
                             build_args={"A": "b"}, target="bundle")
    (argv,) = calls
    assert argv[:3] == ["docker", "build", "--provenance=false"]
    assert argv[argv.index("--target") + 1] == "bundle"


def _stages(dockerfile: str) -> Dict[str, List[str]]:
    stages: Dict[str, List[str]] = {}
    current = ""
    for line in dockerfile.splitlines():
        if line.startswith("FROM "):
            current = line.split(" AS ")[-1].strip()
            stages[current] = [line]
        elif current and line.strip() and not line.lstrip().startswith("#"):
            stages[current].append(line)
    return stages


def test_bundle_image_carries_no_motet_code_and_names_no_bundle() -> None:
    """The bundle image is the runtime's base plus /opt/bundle: no Motet code, and nothing that names one bundle."""
    recipe = _stages(sdk_build.BUNDLE_DOCKERFILE.read_text())
    assert set(recipe) == {"bundle-resolve", "bundle"}
    for name, body in recipe.items():
        assert body[0] == f"FROM ${{BUNDLE_BASE_IMAGE}} AS {name}"
        text = "\n".join(body)
        assert "COPY motet " not in text and "motet.core" not in text, name
        assert "BUNDLE_ID" not in text and "python3.11" not in text, name
    assert [line for line in recipe["bundle-resolve"] if line.startswith("COPY ")] == [
        "COPY bundle-build.txt requirements.in build_bundle_env.py python_bytecode.py /work/", "COPY sdk /work/sdk"]
    # The SDK is the context's wheel, and the image's last step starts its host from /opt/bundle alone.
    assert "--sdk" in "\n".join(recipe["bundle-resolve"])
    assert "python3 -I -S" in "\n".join(recipe["bundle"])


def test_worker_image_built_from_other_requirements_is_not_pushed(hosting: None) -> None:
    backend = _FakeBackend({"packages": [], "findings": [], "sbom_sha256": "c" * 64, "requirements_sha256": "d" * 64})
    with pytest.raises(build.BundleImageBuildError, match="requirements_sha256 mismatch"):
        build.build_and_pin_worker_image(bundle_id="sales", bundle_version="1.0.0", bundle_files=FILES,
                                         exec_meta=dict(META), backend=backend)
    assert backend.pushed == []


@pytest.mark.parametrize("unset,match", [
    (build.ENV_HOSTING_ENABLED, "MOTET_BUNDLE_HOSTING_ENABLED"),
    (build.ENV_BUNDLE_BASE_IMAGE, "MOTET_BUNDLE_BASE_IMAGE"),
    (build.ENV_REGISTRY, "MOTET_DEPLOYER_BUILD_REGISTRY"),
])
def test_hosted_bundle_refuses_to_build_without_its_settings(hosting: None, monkeypatch: pytest.MonkeyPatch,
                                                             unset: str, match: str) -> None:
    monkeypatch.delenv(unset)
    with pytest.raises(build.BundleImageBuildError, match=match):
        build.build_and_pin_worker_image(bundle_id="sales", bundle_version="1.0.0", bundle_files=FILES,
                                         exec_meta=dict(META), backend=_FakeBackend({}))


def test_unsafe_or_missing_requirements_path_fails(hosting: None) -> None:
    for meta in ({"worker_requirements_path": "../etc/passwd"}, {"worker_requirements_path": "nope.txt"}):
        with pytest.raises(build.BundleImageBuildError):
            build.build_and_pin_worker_image(bundle_id="sales", bundle_version="1.0.0", bundle_files=FILES,
                                             exec_meta=meta, backend=_FakeBackend({}))


# --- lint -------------------------------------------------------------------

def _paths_errors(req: bytes) -> List[str]:
    files = {**FILES, "worker/requirements.txt": req}
    return [e.message for e in bundle_lint._lint_exec_bundle_paths(files) if e.severity == "error"]


def test_lint_accepts_plain_requirements() -> None:
    assert _paths_errors(b"# comment\ntabulate==0.9.0\nrequests[socks]>=2.31 ; python_version >= '3.11'\n") == []


@pytest.mark.parametrize("line", ["-e .", "--index-url https://evil", "git+https://x/y.git",
                                  "pkg @ https://x/pkg.whl", "./local/pkg", "motet>=0.1", "Motet", "motet-sdk==0.0.1",
                                  "motet-sdk[cli]"])
def test_lint_rejects_non_plain_requirements_the_runtime_and_another_sdk(line: str) -> None:
    assert _paths_errors(f"{line}\n".encode()), line


@pytest.mark.parametrize("line", ["motet-sdk", "Motet_SDK", "motet-sdk>=0.1"])
def test_lint_takes_an_sdk_range_this_release_satisfies(line: str) -> None:
    assert _paths_errors(f"{line}\n".encode()) == [], line


def test_lint_refuses_a_hosted_bundle_when_hosting_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(build.ENV_HOSTING_ENABLED, raising=False)
    errors = bundle_lint._lint_exec_config_file("config/exec.yaml", "worker_requirements_path: worker/requirements.txt\n")
    assert any("does not host bundles" in e.message and e.severity == "error" for e in errors)
    monkeypatch.setenv(build.ENV_HOSTING_ENABLED, "true")
    errors = bundle_lint._lint_exec_config_file("config/exec.yaml", "worker_requirements_path: worker/requirements.txt\n")
    assert not [e for e in errors if e.severity == "error"]


def test_catalog_records_the_worker_requirements_hash() -> None:
    meta = bundle_lint._enrich_exec_meta_requirements_sha(dict(META), FILES)
    assert len(meta["worker_requirements_sha256"]) == 64
    assert "requirements_sha256" not in meta


# --- build_bundle_env.py ----------------------------------------------------

@pytest.fixture(scope="module")
def env_script():
    spec = importlib.util.spec_from_file_location("build_bundle_env", ENV_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_script_rejects_what_the_lint_rejects(env_script) -> None:
    env_script.check_requirement_lines("tabulate==0.9.0\n# c\n\nrequests>=2 ; python_version>='3.11'\n")
    with pytest.raises(env_script.BuildFailed):
        env_script.check_requirement_lines("git+https://x/y.git\n")


def test_resolution_keeps_only_packages_the_base_lacks(env_script) -> None:
    resolved = ("pydantic==2.13.5 \\\n    --hash=sha256:aa\n"
                "tabulate==0.9.0 \\\n    --hash=sha256:bb \\\n    --hash=sha256:cc\n"
                "Typing_Extensions==4.16.0 \\\n    --hash=sha256:dd\n")
    kept = env_script.bundle_only(env_script.split_entries(resolved), {"pydantic": "2.13.5", "typing-extensions": "4.16.0"})
    assert kept == ["tabulate==0.9.0 \\\n    --hash=sha256:bb \\\n    --hash=sha256:cc"]


def test_audit_blocks_only_fixable_high_or_critical(env_script, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = {"dependencies": [
        {"name": "a", "version": "1", "vulns": [{"id": "V-HIGH-FIX", "fix_versions": ["2"], "aliases": []}]},
        {"name": "a", "version": "1", "vulns": [{"id": "V-HIGH-FIX", "fix_versions": ["2"], "aliases": []}]},
        {"name": "b", "version": "1", "vulns": [{"id": "V-HIGH-NOFIX", "fix_versions": [], "aliases": []}]},
        {"name": "c", "version": "1", "vulns": [{"id": "V-MOD-FIX", "fix_versions": ["2"], "aliases": []}]},
    ]}

    class _Proc:
        returncode = 1
        stdout = stderr = ""

    def fake_run(argv, env=None, ok=(0,)):
        (tmp_path / "audit.json").write_text(json.dumps(report))
        return _Proc()

    monkeypatch.setattr(env_script, "_run", fake_run)
    monkeypatch.setattr(env_script, "_osv_severities",
                        lambda vid, aliases: {"V-HIGH-FIX": ["HIGH"], "V-HIGH-NOFIX": ["CRITICAL"], "V-MOD-FIX": ["MODERATE"]}[vid])
    result = env_script.audit(tmp_path, tmp_path, tmp_path)
    assert [f["id"] for f in result["findings"]] == ["V-HIGH-FIX", "V-HIGH-NOFIX", "V-MOD-FIX"]
    assert [b["id"] for b in result["blocking"]] == ["V-HIGH-FIX"]
