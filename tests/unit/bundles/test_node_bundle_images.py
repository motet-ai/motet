"""
Motet - A Node runtime's bundle: lint, image, strip, describe and seats

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    What a ``runtime: node26`` bundle goes through outside its bundle
    process: the runtime rules lint and ``bundle check`` apply
    (``motet_sdk.bundle_build.node_rules``), the catalog's dependency hash,
    the worker image build on bundle-base-node with the release's SDK frozen
    in and the npm audit (a fake Docker backend), the strip publish runs
    before it stores the package, the describe and serve commands by
    runtime (the image's, the Docker seat's, the Firecracker sandbox's),
    the base identity, the base check's choice of base, the Firecracker
    bundle role's Node, and the deployer's bundle-base-node image.

    ``test_a_node_bundle_builds_strips_and_describes_in_docker`` runs the
    real recipe, strip and describe against a local bundle-base-node
    (``MOTET_TEST_BUNDLE_BASE_NODE_IMAGE``); it skips without one.

Dependencies:
    - pytest: test runner
    - motet_sdk.bundle_build: the Node recipe, node_rules, strip, describe
    - motet.core.bundles: bundle_image_build, bundle_catalog, bundle_lint, deploy, base_check
    - motet.core.bundles.process.launcher and the Docker seat backend: the serve command

Usage:
    pytest tests/unit/bundles/test_node_bundle_images.py -q
    MOTET_TEST_BUNDLE_BASE_NODE_IMAGE=local/bundle-base-node:26-dev pytest tests/unit/bundles/test_node_bundle_images.py -q

Notes:
    - Build the base for the Docker test with
      ``docker build -f docker/images/worker/Dockerfile --target bundle-base-node-26 -t local/bundle-base-node:26-dev .``
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from motet.core.bundles import bundle_image_build as build
from motet_sdk import bundle_build as sdk_build
from motet_sdk.bundle_build import node_rules

REPO = Path(__file__).resolve().parents[3]
DEMO = REPO / "tests" / "bundles" / "hosted-demo-ts"
DIGEST = "localhost:5050/motet-bundle-worker-tables@sha256:" + "a" * 64
NODE_BASE = "localhost:5050/bundle-base-node:26-v1"


def _demo_files() -> Dict[str, bytes]:
    return {p.relative_to(DEMO).as_posix(): p.read_bytes() for p in DEMO.rglob("*")
            if p.is_file() and "node_modules" not in p.parts}


def _node_files(**overrides: Any) -> Dict[str, bytes]:
    package = {"name": "tables", "type": "module", "dependencies": {"@motet/sdk": "^0.5.0-dev.0", "zod": "4.6.7"}}
    lock = {"name": "tables", "lockfileVersion": 3, "packages": {
        "": {"dependencies": package["dependencies"]},
        "node_modules/zod": {"version": "4.6.7", "integrity": "sha512-x"},
    }}
    package.update(overrides.pop("package", {}))
    lock.update(overrides.pop("lock", {}))
    files = {
        "manifest.yaml": b"format_version: '1'\ntype: tools\nnamespace: tables\nname: tables\nversion: 0.1.0\n",
        "config/exec.yaml": b"runtime: node26\nworker_lockfile_path: package-lock.json\n",
        "package.json": json.dumps(package).encode(),
        "package-lock.json": json.dumps(lock).encode(),
        "commands/format.ts": b"export const x = 1;\n",
    }
    files.update(overrides.pop("files", {}))
    return {k: v for k, v in files.items() if v is not None}


def _messages(files: Dict[str, bytes]) -> List[str]:
    return [f["message"] for f in node_rules.runtime_errors(files)]


# --- what the bundle ships ---


def test_a_node_bundle_with_its_lockfile_and_package_passes_the_runtime_rules() -> None:
    assert _messages(_node_files()) == []
    assert _messages(_demo_files()) == []


@pytest.mark.parametrize("change, message", [
    ({"files": {"config/exec.yaml": b"runtime: node26\n"}}, "config/exec needs worker_lockfile_path"),
    ({"lock": {"lockfileVersion": 2}}, "lockfileVersion 2; the image installs lockfileVersion 3"),
    ({"package": {"type": "commonjs"}}, 'needs "type": "module"'),
    ({"package": {"dependencies": {"zod": "4.6.7"}}}, "dependencies need '@motet/sdk'"),
    ({"package": {"dependencies": {"@motet/sdk": "^0.5.0-dev.0"}}}, "dependencies need 'zod' (the SDK's peer)"),
    ({"lock": {"packages": {"": {}, "node_modules/esbuild": {"version": "0.25.0", "hasInstallScript": True}}}},
     "need an install script, which a bundle image never runs: esbuild"),
    ({"files": {"commands/old.py": b"x = 1\n"}}, "Python module(s) would never load"),
    ({"files": {"node_modules/zod/index.js": b""}}, "the bundle ships node_modules/"),
    ({"files": {"config/exec.yaml": b"runtime: node26\nworker_lockfile_path: package-lock.json\n"
                                    b"worker_requirements_path: r.txt\n", "r.txt": b""}},
     "worker_requirements_path is a Python runtime's"),
])
def test_the_runtime_rules_name_what_a_node_bundle_must_fix(change: Dict[str, Any], message: str) -> None:
    assert any(message in m for m in _messages(_node_files(**change))), _messages(_node_files(**change))


def test_a_python_runtime_bundle_may_not_ship_typescript_or_a_lockfile() -> None:
    files = {"config/exec.yaml": b"worker_lockfile_path: package-lock.json\n", "tools/t.ts": b""}
    found = _messages(files)
    assert any("worker_lockfile_path is a Node runtime's" in m for m in found)
    assert any("set runtime: node26" in m for m in found)
    assert _messages({"commands/c.py": b""}) == []


def test_the_platform_lint_runs_the_same_rules() -> None:
    from motet.core.bundles.bundle_lint import _collect_lint_errors, _lint_bundle

    files = _node_files(package={"type": "commonjs"})
    assert any('"type": "module"' in e.message for e in _lint_bundle(files)[1])
    assert any('"type": "module"' in e.message for e in _collect_lint_errors(files))
    assert _lint_bundle(_demo_files()) == (True, [])


def test_typescript_modules_make_a_tools_bundle_and_its_catalog_records_its_dependencies() -> None:
    from motet.core.bundles.bundle_catalog import NODE_DEPENDENCIES_SHA_KEY, _extract_bundle_catalog
    from motet_sdk.bundle_types import bundle_parts

    files = _demo_files()
    assert list(bundle_parts(files)) == ["tools"]
    assert {"commands/format_table.ts", "commands/upcall_bench.ts", "tools/table_tool.ts"} <= set(
        bundle_parts(files)["tools"])
    catalog = _extract_bundle_catalog("hosted-demo-ts", files)
    expected = hashlib.sha256(sdk_build.node_dependencies_bytes(files["package.json"], files["package-lock.json"]))
    assert catalog["exec"] == {"runtime": "node26", "worker_lockfile_path": "package-lock.json",
                               NODE_DEPENDENCIES_SHA_KEY: expected.hexdigest()}
    assert sdk_build.code_files({"commands/a.ts": b"", "commands/a.d.ts": b"", "commands/a.test.ts": b"",
                                 "tools/_h.ts": b"", "tools/b.mjs": b""}) == ["commands/a.ts", "tools/b.mjs"]


def test_bundle_base_node_is_found_beside_bundle_base(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(sdk_build.runtime_base_env("node26"), raising=False)
    runtime_base_for = sdk_build.runtime_base_for
    assert runtime_base_for("ghcr.io/motet-ai/bundle-base:v1.2.0", "node26") == "ghcr.io/motet-ai/bundle-base-node:26-v1.2.0"
    assert runtime_base_for("localhost:5050/bundle-base", "node26") == "localhost:5050/bundle-base-node:26-latest"
    assert runtime_base_for("r/bundle-base@sha256:" + "b" * 64, "node26") == ""
    assert runtime_base_for("r/worker-base:v1", "node26") == ""
    assert sdk_build.base_image_for("node26", "r/bundle-base:v1") == "r/bundle-base-node:26-v1"
    assert sdk_build.base_image_for("python3.14", "r/bundle-base:v1") == "r/bundle-base:py3.14-v1"
    monkeypatch.setenv(sdk_build.runtime_base_env("node26"), "x/node-base:7")
    assert sdk_build.default_runtime_base_image("node26", "r/bundle-base:v1") == "x/node-base:7"
    # No other variable names a Node base.
    assert not hasattr(sdk_build, "ENV_BASE_NODE_IMAGE")


# --- the worker image ---


class _FakeBackend:
    def __init__(self, summary: Dict[str, Any]) -> None:
        self.summary = summary
        self.builds: List[Dict[str, Any]] = []
        self.pushed: List[str] = []

    def build_dockerfile(self, *, context_dir: Path, dockerfile: Path, image_ref: str, build_args: Dict[str, str],
                         target: Optional[str] = None) -> str:
        self.builds.append({"files": sorted(p.name for p in context_dir.iterdir()), "dockerfile": dockerfile,
                            "image_ref": image_ref, "build_args": dict(build_args), "target": target})
        return "ok"

    def base_identity(self, base_image: str) -> str:
        return "i" * 64

    def ensure_local(self, image_ref: str) -> bool:
        return True

    def read_image_file(self, image_ref: str, path: str) -> bytes:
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
    monkeypatch.delenv(sdk_build.runtime_base_env("node26"), raising=False)


def _summary(files: Dict[str, bytes], **extra: Any) -> Dict[str, Any]:
    deps = sdk_build.node_dependencies_bytes(files["package.json"], files["package-lock.json"])
    return {"runtime": "node", "registry": "npm", "node": "24.22.2",
            "sdk": {"name": "@motet/sdk", "version": "0.5.0-dev.0", "asked": "^0.5.0-dev.0"},
            "packages": ["@motet/sdk==0.5.0-dev.0", "zod==4.6.7"], "findings": [], "sbom_sha256": "c" * 64,
            "dependencies_sha256": hashlib.sha256(deps).hexdigest(), **extra}


def _audits(monkeypatch: pytest.MonkeyPatch, findings: List[Dict[str, Any]]) -> List[Any]:
    asked: List[Any] = []

    def _osv(packages: List[str], *, ecosystem: str = "PyPI") -> List[Dict[str, Any]]:
        asked.append((list(packages), ecosystem))
        return findings

    monkeypatch.setattr("motet.core.bundles.reaudit.osv_audit", _osv)
    return asked


def test_a_node_bundle_builds_on_bundle_base_node_with_its_lockfile_and_is_audited_on_npm(
        hosting: None, monkeypatch: pytest.MonkeyPatch) -> None:
    files = _node_files()
    asked = _audits(monkeypatch, [])
    backend = _FakeBackend(_summary(files))
    index: Dict[str, Any] = {}

    class _Index:
        def get(self, key: str) -> Optional[Dict[str, Any]]:
            return index.get(key)

        def put(self, key: str, entry: Dict[str, Any]) -> None:
            index[key] = entry

    out = build.build_and_pin_worker_image(bundle_id="tables", bundle_version="1.0.0", bundle_files=files,
                                           exec_meta={"runtime": "node26", "worker_lockfile_path": "package-lock.json"},
                                           backend=backend, image_index=_Index(), hosted=True)
    assert out is not None and out["worker_image_ref"] == DIGEST
    (b,) = backend.builds
    # Only the bundle's package.json, its lockfile and the build step reach the context: no code.
    assert b["files"] == ["build_bundle_node_env.mjs", "package-lock.json", "package.json"]
    assert b["dockerfile"] == sdk_build.NODE_DOCKERFILE and b["target"] == "bundle"
    # bundle-base-node beside the configured bundle-base.
    assert b["build_args"] == {"BUNDLE_BASE_IMAGE": NODE_BASE, "BUNDLE_ID": "tables", "BUNDLE_RUNTIME": "node26"}
    assert asked == [(["zod==4.6.7"], "npm")]  # the frozen SDK is the release's, not an npm package
    record = out["worker_build"]
    assert record["registry"] == "npm" and record["runtime"] == "node26" and record["sdk"]["version"] == "0.5.0-dev.0"
    assert record["reused"] is False and out["worker_content_key"] in index
    # The same content key reuses the pin: no second build.
    again = build.build_and_pin_worker_image(bundle_id="tables", bundle_version="1.0.1", bundle_files=files,
                                             exec_meta={"runtime": "node26"}, backend=backend, image_index=_Index(),
                                             hosted=True)
    assert again["worker_build"]["reused"] is True and len(backend.builds) == 1


def test_a_node_build_with_a_fixable_high_finding_fails(hosting: None, monkeypatch: pytest.MonkeyPatch) -> None:
    files = _node_files()
    _audits(monkeypatch, [{"package": "zod", "version": "4.6.7", "id": "GHSA-x", "aliases": [],
                           "fix_versions": ["4.6.8"], "severity": ["HIGH"]}])
    backend = _FakeBackend(_summary(files))
    with pytest.raises(build.BundleImageBuildError, match="zod 4.6.7 GHSA-x \\(fixed in 4.6.8\\)"):
        build.build_and_pin_worker_image(bundle_id="tables", bundle_version="1.0.0", bundle_files=files,
                                         exec_meta={"runtime": "node26"}, backend=backend, hosted=True)
    assert backend.pushed == []


def test_a_node_build_refuses_dependencies_that_do_not_match(hosting: None, monkeypatch: pytest.MonkeyPatch) -> None:
    files = _node_files()
    _audits(monkeypatch, [])
    with pytest.raises(build.BundleImageBuildError, match="mismatch between catalog and bundle"):
        build.build_and_pin_worker_image(bundle_id="tables", bundle_version="1.0.0", bundle_files=files,
                                         exec_meta={"runtime": "node26", "worker_dependencies_sha256": "0" * 64},
                                         backend=_FakeBackend(_summary(files)), hosted=True)
    with pytest.raises(build.BundleImageBuildError, match="mismatch between bundle and built image"):
        build.build_and_pin_worker_image(bundle_id="tables", bundle_version="1.0.0", bundle_files=files,
                                         exec_meta={"runtime": "node26"},
                                         backend=_FakeBackend(_summary(files, dependencies_sha256="1" * 64)),
                                         hosted=True)
    missing = {k: v for k, v in files.items() if k != "package-lock.json"}
    with pytest.raises(build.BundleImageBuildError, match="needs worker_lockfile_path and its package.json"):
        build.build_and_pin_worker_image(bundle_id="tables", bundle_version="1.0.0", bundle_files=missing,
                                         exec_meta={"runtime": "node26"}, backend=_FakeBackend({}), hosted=True)


def test_a_node_build_needs_a_bundle_base_node(hosting: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(build.ENV_BUNDLE_BASE_IMAGE, "localhost:5050/bundle-base@sha256:" + "b" * 64)
    with pytest.raises(build.BundleImageBuildError, match="MOTET_BUNDLE_BASE_IMAGE_NODE26 is not set"):
        build.build_and_pin_worker_image(bundle_id="tables", bundle_version="1.0.0", bundle_files=_node_files(),
                                         exec_meta={"runtime": "node26"}, backend=_FakeBackend({}), hosted=True)


# --- the strip publish runs ---


def test_publish_strips_only_a_node_bundles_typescript(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import deploy
    from motet.core.bundles.bundle_artifact import _artifact_to_bundle_files, _package_artifact

    files = _node_files(files={"tests/x.test.ts": b"t", "lib/util.ts": b"u"})
    artifact = _package_artifact(files)
    ran: List[Any] = []

    def _strip(image: str, given: Dict[str, bytes]) -> Dict[str, bytes]:
        ran.append((image, sorted(given)))
        return {**{k: v for k, v in given.items() if not k.endswith(".ts") or k.startswith("tests/")},
                "commands/format.js": b"js", "lib/util.js": b"js"}

    monkeypatch.setattr("motet_sdk.bundle_build.strip.strip_in_image", _strip)
    monkeypatch.setattr(build, "runtime_base_image", lambda runtime: NODE_BASE)
    monkeypatch.setattr(build, "default_backend", lambda: _FakeBackend({}))
    python = {"type": "tools", "exec": {"runtime": "python3.14"}}
    assert deploy._strip_node_package("tables", python, artifact) == artifact and ran == []
    stored = _artifact_to_bundle_files(deploy._strip_node_package("tables", {"type": "tools",
                                                                              "exec": {"runtime": "node26"}}, artifact))
    assert ran and ran[0][0] == NODE_BASE
    assert "commands/format.js" in stored and "commands/format.ts" not in stored and "tests/x.test.ts" in stored
    # A package already stripped (an install, a rollback) runs no container.
    ran.clear()
    again = _package_artifact(stored)
    assert deploy._strip_node_package("tables", {"type": "tools", "exec": {"runtime": "node26"}}, again) == again
    assert ran == []


def test_the_strip_takes_sources_outside_tests_and_refuses_a_clash() -> None:
    from motet_sdk.bundle_build.strip import StripError, sources, strip_in_image

    files = {"commands/a.ts": b"", "lib/b.mts": b"", "types/c.d.ts": b"", "tests/t.test.ts": b"",
             "node_modules/x/i.ts": b"", ".cache/d.ts": b"", "tools/e.js": b""}
    assert sources(files) == ["commands/a.ts", "lib/b.mts"]
    with pytest.raises(StripError, match="ships both commands/a.ts and commands/a.js"):
        strip_in_image("unused", {"commands/a.ts": b"", "commands/a.js": b""})
    assert strip_in_image("unused", {"tools/e.js": b"x"}) == {"tools/e.js": b"x"}


# --- describe and serve by runtime ---


def test_describe_and_serve_run_a_node_bundles_own_host_on_the_platforms_node() -> None:
    from motet.core.bundles.process.launcher import container_host_argv, runtime_env
    from motet_sdk.bundle_build.describe import describe_argv
    from motet_sdk.bundle_runtimes import PYTHON_BOOTSTRAP

    node = describe_argv("node26", "/bundle/t", "t")
    assert node[0] == "/opt/node/26/bin/node" and "/opt/bundle/node_modules/@motet/sdk/dist/host.js" in node
    assert node[-2:] == ["--packages", "/opt/bundle"] and "describe" in node
    python = ["/opt/python/3.14/bin/python3", "-I", "-S", "-c", PYTHON_BOOTSTRAP, "/opt/bundle",
              "motet_sdk.process.host"]
    assert describe_argv("python3.14", "/bundle/t", "t") == [*python, "describe", "--bundle", "/bundle/t",
                                                             "--bundle-id", "t"]
    serve = container_host_argv("node26", socket_path="/run/s.sock", bundle_dir="/bundle/t", bundle_id="t", slots=4)
    assert serve[0] == "/opt/node/26/bin/node" and "--disable-proto=throw" in serve
    assert serve[serve.index("serve") - 1] == "/opt/bundle/node_modules/@motet/sdk/dist/host.js"
    assert serve[-2:] == ["--packages", "/opt/bundle"]
    assert container_host_argv("python3.14", socket_path="/s", bundle_dir="/b", bundle_id="t", slots=1)[:8] == [
        *python, "serve"]
    assert runtime_env("node26") == {"NODE_USE_ENV_PROXY": "1"} and runtime_env("python3.14") == {}


def test_the_sandbox_reads_the_host_from_the_real_packages_and_runs_it_where_they_are_bound(tmp_path: Path) -> None:
    from motet.core.bundles.process.launcher import SANDBOX_PACKAGES, BwrapLauncher, LaunchSpec

    sdk = tmp_path / "packages" / "node_modules" / "@motet" / "sdk"
    sdk.mkdir(parents=True)
    (sdk / "package.json").write_text(json.dumps({"exports": {"./host": {"default": "./dist/host.js"}}}))
    spec = LaunchSpec(bundle_id="t", bundle_dir=str(tmp_path), socket_path=str(tmp_path / "s.sock"), slots=1,
                      packages=str(tmp_path / "packages"), runtime="node26")
    argv = BwrapLauncher(bwrap="bwrap", userns=False).argv(spec)
    assert f"{SANDBOX_PACKAGES}/node_modules/@motet/sdk/dist/host.js" in argv


def test_the_docker_seat_reads_the_runtime_from_the_images_label(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.seats import backends_docker

    answers = {"node": "node26\n", "python": "<no value>\n"}

    def _cli(args: List[str], timeout: float = 0) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(args, 0, stdout=answers[args[-1]], stderr="")

    monkeypatch.setattr(backends_docker, "_run_docker_cli", _cli)
    assert backends_docker.DockerSeatBackend._image_runtime("node") == "node26"
    assert backends_docker.DockerSeatBackend._image_runtime("python") == "python3.14"


# --- the base check, the identity, the Firecracker role and the deployer ---


def test_the_base_check_describes_a_node_package_on_bundle_base_node_with_its_packages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.bundles import base_check
    from motet.core.bundles.bundle_artifact import _package_artifact

    seen: List[Any] = []

    def _describe(image: str, name: str, files: Dict[str, bytes], packages_from: Optional[str] = None) -> Dict[str, Any]:
        seen.append((image, packages_from))
        return {"commands": [{}], "tools": [], "sdk": {"version": "0.5.0-dev.0"}}

    package = {"publisher": "acme", "name": "tables", "bundle_version": "v1", "manifest_version": "0.1.0",
               "owners": ["acme"], "read_from": "acme", "record_missing": False, "image_ref": DIGEST,
               "runtime": "node26"}
    monkeypatch.delenv(sdk_build.runtime_base_env("node26"), raising=False)
    out = base_check._check_one(None, "r/bundle-base:v2", package, _describe,
                                lambda *a: _package_artifact({"commands/a.js": b""}))
    assert out["ok"] and seen == [("r/bundle-base-node:26-v2", DIGEST)] and out["base_image"] == "r/bundle-base-node:26-v2"
    # The runtime's own variable names its base outright.
    seen.clear()
    monkeypatch.setenv(sdk_build.runtime_base_env("node26"), "x/node-base:7")
    out = base_check._check_one(None, "r/bundle-base:v2", package, _describe,
                                lambda *a: _package_artifact({"commands/a.js": b""}))
    assert out["ok"] and seen == [("x/node-base:7", DIGEST)]
    # A bundle-base named by digest has no neighbour: with no variable naming node26's base, nothing to describe on.
    monkeypatch.delenv(sdk_build.runtime_base_env("node26"), raising=False)
    out = base_check._check_one(None, "r/bundle-base@sha256:" + "b" * 64, package, _describe,
                                lambda *a: _package_artifact({"commands/a.js": b""}))
    assert not out["ok"] and "no base image for it was named" in out["error"]


def test_bundle_base_identity_has_no_node_and_bundle_base_nodes_names_it(monkeypatch: pytest.MonkeyPatch,
                                                                        tmp_path: Path) -> None:
    from motet_sdk.bundle_build import identity

    monkeypatch.setattr(identity, "NODE_ROOT", tmp_path / "none")
    monkeypatch.setattr(identity, "TYPESCRIPT_SDK", tmp_path / "none-sdk")
    plain = identity.base_identity()
    assert "node" not in plain and "sdk_typescript" not in plain
    node = tmp_path / "node" / "26" / "bin" / "node"
    node.parent.mkdir(parents=True)
    node.write_text("#!/bin/sh\necho v26.13.0\n")
    node.chmod(0o755)
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    (sdk / "package.json").write_text(json.dumps({"version": "0.5.0-dev.0"}))
    monkeypatch.setattr(identity, "NODE_ROOT", tmp_path / "node")
    monkeypatch.setattr(identity, "TYPESCRIPT_SDK", sdk)
    with_node = identity.base_identity()
    assert with_node["node"] == {"26": "v26.13.0"} and with_node["sdk_typescript"]["version"] == "0.5.0-dev.0"
    assert with_node["identity"] != plain["identity"]


def test_a_node_bases_identity_names_the_python_sdk_its_init_runs(monkeypatch: pytest.MonkeyPatch,
                                                                  tmp_path: Path) -> None:
    from motet_sdk.bundle_build import identity

    sdk_python = tmp_path / "sdk-python"
    (sdk_python / "fake_motet_dep-1.0.dist-info").mkdir(parents=True)
    (sdk_python / "fake_motet_dep-1.0.dist-info" / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: fake-motet-dep\nVersion: 1.0\n")
    monkeypatch.setattr(identity, "PYTHON_SDK_PACKAGES", tmp_path / "none")
    monkeypatch.setattr("sys.path", list(sys.path))
    without = identity.base_identity()
    assert "fake-motet-dep==1.0" not in without["packages"]
    monkeypatch.setattr(identity, "PYTHON_SDK_PACKAGES", sdk_python)
    assert "fake-motet-dep==1.0" in identity.base_identity()["packages"]


def test_the_firecracker_bundle_role_bakes_the_platforms_node() -> None:
    host_src = REPO / "hosting" / "firecracker" / "src"
    if str(host_src) not in sys.path:
        sys.path.insert(0, str(host_src))
    from motet_firecracker.bake import roles

    assert "opt/node" in roles.BUNDLE.image_members and ("opt/node", "/opt/node") in roles.BUNDLE.relocations
    assert roles.DEVICE_BROKER.image_members == roles.BUNDLE.image_members


def test_the_deployer_publishes_and_pulls_bundle_base_node() -> None:
    from hosting.deployer.images import IMAGE_REPOS, NODE_BASE_SDK_INPUTS, PREFIXED_ONLY_REPOS, worker_image_jobs
    from hosting.deployer.maintenance import PULL_ONLY_SERVICES

    # A worker deploy builds (or reuses) it; the jobs are only named here, never run.
    worker_jobs = {job.name for job in worker_image_jobs(None, log_prefix="t")}  # type: ignore[arg-type]
    assert "bundle-base-node" in IMAGE_REPOS and "bundle-base-node:26" in worker_jobs
    # Only the runtimes' prefixed bases live in it: nothing is built or pulled at a bare tag.
    assert "bundle-base-node" in PREFIXED_ONLY_REPOS and "bundle-base-node" not in PULL_ONLY_SERVICES
    assert "bundle-base-node-26" in PULL_ONLY_SERVICES
    assert all((REPO / path).exists() for path in NODE_BASE_SDK_INPUTS)
    template = (REPO / "hosting" / "deployer" / "templates" / "docker-compose.yml.tmpl").read_text()
    assert "  bundle-base-node:\n" not in template
    assert "  bundle-base-node-26:\n    image: __ECR_BASE__/__APP_PREFIX__/bundle-base-node:26-${MOTET_IMAGE_TAG:-latest}" in template
    dockerfile = (REPO / "docker" / "images" / "worker" / "Dockerfile").read_text()
    assert "FROM ${BUNDLE_OS_IMAGE} AS bundle-base-node-26" in dockerfile
    assert "COPY --from=node-26 /usr/local/bin/node /opt/node/26/bin/node" in dockerfile


# --- the real recipe, strip and describe (Docker) ---


@pytest.mark.skipif(not os.environ.get("MOTET_TEST_BUNDLE_BASE_NODE_IMAGE"),
                    reason="needs a local bundle-base-node (MOTET_TEST_BUNDLE_BASE_NODE_IMAGE)")
def test_a_node_bundle_builds_strips_and_describes_in_docker(tmp_path: Path) -> None:
    from motet_sdk.bundle_build.describe import describe_in_image
    from motet_sdk.bundle_build.strip import strip_in_image

    base = os.environ["MOTET_TEST_BUNDLE_BASE_NODE_IMAGE"]
    runtime = "node26"
    files = _demo_files()
    sdk_build.write_node_context(tmp_path, *sdk_build.node_dependencies_of(files))
    image = f"local/hosted-demo-ts-test:{os.getpid()}"
    argv = sdk_build.build_argv(context_dir=tmp_path, image_ref=image, dockerfile=sdk_build.NODE_DOCKERFILE,
                                build_args={"BUNDLE_BASE_IMAGE": base, "BUNDLE_ID": "hosted-demo-ts",
                                            "BUNDLE_RUNTIME": runtime})
    built = subprocess.run(argv, capture_output=True, text=True, timeout=600)
    assert built.returncode == 0, built.stderr[-3000:]
    try:
        summary = json.loads(sdk_build.read_image_file(image, sdk_build.SUMMARY_PATH))
        assert summary["sdk"]["name"] == "@motet/sdk" and "zod==4.6.7" in summary["packages"]
        stripped = strip_in_image(base, files)
        assert "commands/format_table.js" in stripped and "commands/format_table.ts" not in stripped
        described = describe_in_image(image, "hosted-demo-ts", stripped)
        assert [c["name"] for c in described["commands"]] == ["hosted-demo-ts.format_table",
                                                              "hosted-demo-ts.upcall_bench"]
        assert described["sdk"]["name"] == "motet-sdk-typescript"
    finally:
        subprocess.run(["docker", "rmi", "-f", image], capture_output=True, timeout=60)
