"""
Motet - The platform's interpreters per bundle runtime (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-15

Description:
    The platform owns one interpreter per bundle runtime: a Node build per
    major at ``/opt/node/<major>`` and a Python root per minor at
    ``/opt/python/<minor>``, each with its own base image. These tests hold
    the pieces to each other: the SDK's path and base-image helpers, the
    ``node26`` runtime through the image build, describe, serve and the
    installed-bundles check, the worker Dockerfile's stages, the deployer's
    per-runtime bases (tags, lockhashes, services, the prebuilt copy), the
    snapshot image catalog, the local stack's services and the Firecracker
    bundle role's members.

Dependencies:
    - pytest
    - motet_sdk.bundle_runtimes / motet_sdk.bundle_build: the helpers
    - motet.core.bundles.bundle_image_build / base_check: the runtime's use of them
    - hosting.deployer.images / maintenance: the deployer's bases
    - scripts/publish_snapshot_images.py: the release catalog
    - hosting/firecracker's bake roles (read from its source tree)

Usage:
    pytest tests/unit/bundles/test_bundle_runtime_roots.py -q

Notes:
    - Reads the Dockerfile, the compose files and the deployer's template;
      runs no Docker. The images themselves are checked by building them:
      ``docker build -f docker/images/worker/Dockerfile --target bundle-base-py314 .``
      fails when the root does not import its modules from an empty
      environment or loads a library from outside itself.
    - ``python3.14`` and ``node26`` are the runtimes a bundle can name;
      another one is a list entry, an interpreter and its own base.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from motet.core.bundles import bundle_image_build as build
from motet_sdk import bundle_build as sdk_build
from motet_sdk import bundle_runtimes as runtimes

REPO = Path(__file__).resolve().parents[3]
DOCKERFILE = (REPO / "docker" / "images" / "worker" / "Dockerfile").read_text()
DIGEST = "localhost:5050/tables@sha256:" + "d" * 64


# --- the SDK's helpers ---


def test_node26_and_python314_are_the_only_runtimes() -> None:
    assert runtimes.BUNDLE_RUNTIMES == ("python3.14", "node26")
    assert runtimes.declared_runtime({"runtime": "node26"}) == "node26"
    assert runtimes.DEFAULT_RUNTIME == "python3.14"
    assert runtimes.declared_runtime({"runtime": "python3.14"}) == "python3.14"
    for retired in ("python3.11", "node24"):
        with pytest.raises(ValueError, match=f"'{retired}' is not a runtime this release runs"):
            runtimes.declared_runtime({"runtime": retired})


def test_each_runtime_has_its_interpreter_path() -> None:
    assert runtimes.node_major("node26") == "26"
    assert runtimes.node_binary_path("node26") == "/opt/node/26/bin/node"
    # Every lookup is keyed by the name: another major is a list entry and a build.
    assert runtimes.node_binary_path("node28") == "/opt/node/28/bin/node"
    assert runtimes.python_minor("python3.14") == "3.14" and runtimes.python_minor("node26") == ""
    assert runtimes.python_root("python3.14") == "/opt/python/3.14"
    assert runtimes.python_binary_path("python3.14") == "/opt/python/3.14/bin/python3"
    # Every lookup is keyed by the name: another minor is a list entry and a root.
    assert runtimes.python_root("python3.15") == "/opt/python/3.15"
    for other in ("node26", "", None):
        assert runtimes.python_root(other) == "" and runtimes.python_binary_path(other) == ""
    assert runtimes.node_binary_path("python3.14") == ""


def test_each_runtime_has_its_base_image_beside_bundle_base(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (sdk_build.runtime_base_env("node26"), sdk_build.runtime_base_env("python3.14")):
        monkeypatch.delenv(name, raising=False)
    assert (runtimes.base_repository("node26"), runtimes.base_tag("node26")) == ("bundle-base-node", "26")
    assert (runtimes.base_repository("node28"), runtimes.base_tag("node28")) == ("bundle-base-node", "28")
    assert (runtimes.base_repository("python3.14"), runtimes.base_tag("python3.14")) == ("bundle-base", "py3.14")

    base = "ghcr.io/motet-ai/bundle-base:v1.2.0"
    assert sdk_build.runtime_base_for(base, "node26") == "ghcr.io/motet-ai/bundle-base-node:26-v1.2.0"
    assert sdk_build.runtime_base_for(base, "python3.14") == "ghcr.io/motet-ai/bundle-base:py3.14-v1.2.0"
    # No tag means latest; a digest or another repository names no neighbour.
    assert sdk_build.runtime_base_for("localhost:5050/bundle-base", "node26") == "localhost:5050/bundle-base-node:26-latest"
    assert sdk_build.runtime_base_for("r/bundle-base@sha256:" + "b" * 64, "node26") == ""
    assert sdk_build.runtime_base_for("r/worker-base:v1", "python3.14") == ""
    assert sdk_build.base_image_for("node26", "r/bundle-base:v1") == "r/bundle-base-node:26-v1"
    assert sdk_build.base_image_for("python3.14", "r/bundle-base:v1") == "r/bundle-base:py3.14-v1"

    # A runtime's own variable names its base outright.
    assert sdk_build.runtime_base_env("node26") == "MOTET_BUNDLE_BASE_IMAGE_NODE26"
    assert sdk_build.runtime_base_env("python3.14") == "MOTET_BUNDLE_BASE_IMAGE_PYTHON3_14"
    monkeypatch.setenv("MOTET_BUNDLE_BASE_IMAGE_NODE26", "x/node26-base:7")
    assert sdk_build.base_image_for("node26", "r/bundle-base:v1") == "x/node26-base:7"
    monkeypatch.setenv("MOTET_BUNDLE_BASE_IMAGE_PYTHON3_14", "x/python-base:7")
    assert sdk_build.base_image_for("python3.14", "r/bundle-base:v1") == "x/python-base:7"


# --- node26 through the runtime ---


def test_the_platform_finds_each_node_runtimes_base(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_BUNDLE_BASE_IMAGE_NODE26", raising=False)
    monkeypatch.setenv(build.ENV_BUNDLE_BASE_IMAGE, "localhost:5050/bundle-base:v1")
    assert build.runtime_base_image("node26") == "localhost:5050/bundle-base-node:26-v1"
    # A bundle-base named by digest has no neighbour: the runtime's variable must name its base.
    monkeypatch.setenv(build.ENV_BUNDLE_BASE_IMAGE, "localhost:5050/bundle-base@sha256:" + "b" * 64)
    assert build.runtime_base_image("node26") == ""
    monkeypatch.setenv("MOTET_BUNDLE_BASE_IMAGE_NODE26", "localhost:5050/bundle-base-node@sha256:" + "c" * 64)
    assert build.runtime_base_image("node26").endswith("c" * 64)
    monkeypatch.delenv(build.ENV_BUNDLE_BASE_IMAGE)
    assert build.runtime_base_image("node26").endswith("c" * 64)


def test_a_node26_bundle_builds_on_node26s_base(monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib
    import json

    for name, value in ((build.ENV_HOSTING_ENABLED, "true"), (build.ENV_ENABLED, "true"),
                        (build.ENV_REGISTRY, "localhost:5050"),
                        (build.ENV_BUNDLE_BASE_IMAGE, "localhost:5050/bundle-base:v1")):
        monkeypatch.setenv(name, value)
    for name in ("MOTET_BUNDLE_BASE_IMAGE_NODE26",):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("motet.core.bundles.reaudit.osv_audit", lambda packages, ecosystem="PyPI": [])
    files = {
        "config/exec.yaml": b"runtime: node26\nworker_lockfile_path: package-lock.json\n",
        "package.json": b'{"name": "tables", "dependencies": {"zod": "4.6.7"}}',
        "package-lock.json": b'{"lockfileVersion": 3, "packages": {}}',
        "commands/format.ts": b"export {}",
    }
    deps = sdk_build.node_dependencies_bytes(files["package.json"], files["package-lock.json"])
    summary = {"runtime": "node", "registry": "npm", "node": "26.13.0",
               "sdk": {"name": "@motet/sdk", "version": "0.5.0-dev.0"}, "packages": ["zod==4.6.7"], "findings": [],
               "sbom_sha256": "c" * 64, "dependencies_sha256": hashlib.sha256(deps).hexdigest()}
    seen: Dict[str, Any] = {"identity": [], "builds": []}

    class _Backend:
        def build_dockerfile(self, *, context_dir: Path, dockerfile: Path, image_ref: str,
                             build_args: Dict[str, str], target: Optional[str] = None) -> str:
            seen["builds"].append(dict(build_args))
            return "ok"

        def base_identity(self, base_image: str) -> str:
            seen["identity"].append(base_image)
            return "i" * 64

        def ensure_local(self, image_ref: str) -> bool:
            return True

        def read_image_file(self, image_ref: str, path: str) -> bytes:
            return json.dumps(summary).encode()

        def push_and_pin(self, image_ref: str) -> str:
            return DIGEST

    out = build.build_and_pin_worker_image(bundle_id="tables", bundle_version="1.0.0", bundle_files=files,
                                           exec_meta={"runtime": "node26", "worker_lockfile_path": "package-lock.json"},
                                           backend=_Backend(), hosted=True)
    node26_base = "localhost:5050/bundle-base-node:26-v1"
    assert out is not None and out["worker_image_ref"] == DIGEST and out["worker_build"]["runtime"] == "node26"
    # The content key reads node26's base, and the build is on it with the runtime named.
    assert seen["identity"] == [node26_base]
    assert seen["builds"] == [{"BUNDLE_BASE_IMAGE": node26_base, "BUNDLE_ID": "tables", "BUNDLE_RUNTIME": "node26"}]


def test_describe_and_serve_run_a_node26_bundle_on_node_26() -> None:
    from motet.core.bundles.process.launcher import container_host_argv, runtime_env
    from motet_sdk.bundle_build.describe import describe_argv

    assert describe_argv("node26", "/bundle/t", "t")[0] == "/opt/node/26/bin/node"
    serve = container_host_argv("node26", socket_path="/run/s.sock", bundle_dir="/bundle/t", bundle_id="t", slots=4)
    assert serve[0] == "/opt/node/26/bin/node" and "--disable-proto=throw" in serve
    assert runtime_env("node26") == {"NODE_USE_ENV_PROXY": "1"}


def test_the_node_recipe_refuses_a_base_of_another_major() -> None:
    recipe = sdk_build.NODE_DOCKERFILE.read_text()
    assert '= "${BUNDLE_RUNTIME}"' in recipe and "process.versions.node.split" in recipe


def test_the_base_check_describes_each_node_major_on_its_own_base(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import base_check
    from motet.core.bundles.bundle_artifact import _package_artifact

    monkeypatch.delenv("MOTET_BUNDLE_BASE_IMAGE_NODE26", raising=False)
    seen: List[Any] = []

    def _describe(image: str, name: str, files: Dict[str, bytes], packages_from: Optional[str] = None) -> Dict[str, Any]:
        seen.append(image)
        return {"commands": [{}], "tools": [], "sdk": {"version": "0.5.0-dev.0"}}

    def _package(runtime: str) -> Dict[str, Any]:
        return {"publisher": "acme", "name": "tables", "bundle_version": "v1", "manifest_version": "0.1.0",
                "owners": ["acme"], "read_from": "acme", "record_missing": False, "image_ref": DIGEST,
                "runtime": runtime}

    def _fetch(*_a: Any) -> bytes:
        return _package_artifact({"commands/a.js": b""})

    for runtime, expected in (("node26", "r/bundle-base-node:26-v2"), ("python3.14", "r/bundle-base:py3.14-v2")):
        out = base_check._check_one(None, "r/bundle-base:v2", _package(runtime), _describe, _fetch)
        assert out["ok"] and out["base_image"] == expected
    assert seen == ["r/bundle-base-node:26-v2", "r/bundle-base:py3.14-v2"]


# --- the images ---


def _global_args() -> Dict[str, str]:
    found: Dict[str, str] = {}
    for line in DOCKERFILE.splitlines():
        if line.startswith("FROM "):
            break
        match = re.match(r"ARG\s+([A-Za-z_][A-Za-z0-9_]*)=(\S+)\s*$", line)
        if match:
            found[match.group(1)] = match.group(2)
    return found


def test_the_interpreters_come_from_images_pinned_by_digest() -> None:
    args = _global_args()
    assert not any(name.startswith("NODE") and name != "NODE26_IMAGE" for name in args), args
    for name, image in (("NODE26_IMAGE", "node:26."),
                        ("BUNDLE_PYTHON314_IMAGE", "python:3.14."), ("BUNDLE_OS_IMAGE", "ubuntu:24.04")):
        assert args[name].startswith(image) and re.search(r"@sha256:[0-9a-f]{64}$", args[name]), name
    # The runtime's own Python is its own argument: moving it does not move the bundles' root.
    assert args["PYTHON_IMAGE"] == "python:3.14-slim"
    assert "FROM ${NODE26_IMAGE} AS node-26" in DOCKERFILE
    assert "FROM ${BUNDLE_PYTHON314_IMAGE} AS python-314-root" in DOCKERFILE
    assert "RUN sh /tmp/build_python_root.sh /opt/python/3.14" in DOCKERFILE


def test_worker_base_carries_every_root_for_the_bundle_guest() -> None:
    stage = DOCKERFILE.split("FROM ${WORKER_BASE_DEPS_IMAGE} AS worker-base\n", 1)[1].split("\nFROM ", 1)[0]
    assert "COPY --from=node-26 /usr/local/bin/node /opt/node/26/bin/node" in stage
    assert "COPY --from=python-314-root /opt/python/3.14 /opt/python/3.14" in stage
    assert "libatomic.so.1" in stage  # Node 26 loads it; the Python base image has none
    for runs in ("/opt/node/26/bin/node --version", "env -i /opt/python/3.14/bin/python3 -c"):
        assert runs in stage
    assert "--from=node-" not in stage.replace("--from=node-26 ", "")  # one Node major


def test_each_runtime_has_its_own_base_stage() -> None:
    node26 = DOCKERFILE.split("FROM ${BUNDLE_OS_IMAGE} AS bundle-base-node-26\n", 1)[1].split("\n# ", 1)[0]
    assert "COPY --from=node-26 /usr/local/bin/node /opt/node/26/bin/node" in node26
    assert "COPY --from=sdk-typescript-26 /opt/motet/sdk-typescript /opt/motet/sdk-typescript" in node26
    assert "libatomic1" in node26  # Node 26 loads it
    # The init's Python is the platform's 3.14 root with the Python SDK beside it; no other Python.
    assert "COPY --from=python-314-root /opt/python/3.14 /opt/python/3.14" in node26
    assert "COPY --from=sdk-python-314 /opt/motet/sdk-python /opt/motet/sdk-python" in node26
    assert "ENV PATH=/opt/node/26/bin:/opt/python/3.14/bin:${PATH}" in node26
    assert "WORKER_BASE_DEPS_IMAGE" not in node26 and "PYTHON_IMAGE}" not in node26
    sdk_python = DOCKERFILE.split("FROM ${BUNDLE_PYTHON314_IMAGE} AS sdk-python-314\n", 1)[1].split("\n# ", 1)[0]
    assert "--require-hashes" in sdk_python and "docker/locked/base.txt" in sdk_python and " check " in sdk_python
    assert runtimes.NODE_BASE_PYTHON_PACKAGES == "/opt/motet/sdk-python"
    assert runtimes.python_root(runtimes.NODE_BASE_PYTHON_RUNTIME) == "/opt/python/3.14"

    python = DOCKERFILE.split("FROM ${BUNDLE_OS_IMAGE} AS bundle-base-py314\n", 1)[1].split("\n# ", 1)[0]
    assert "COPY --from=python-314-root /opt/python/3.14 /opt/python/3.14" in python
    assert "ENV PATH=/opt/python/3.14/bin:${PATH}" in python
    # Interpreter-only: no base packages, no SDK, no Motet code.
    assert "pip install" not in python and "motet" not in python.replace("/opt/motet", "")
    assert "site-packages" in python  # the stage fails when the root's site-packages holds anything


def test_the_python_root_script_makes_a_root_that_stands_alone() -> None:
    script = (REPO / "docker" / "images" / "worker" / "build_python_root.sh").read_text()
    for step in ("patchelf --set-rpath '$ORIGIN/../..'", "--invalidation-mode unchecked-hash",
                 "site-packages/pip", "share/licenses", "env -i", "libraries resolved outside"):
        assert step in script, step


# --- the deployer, the release catalog and the local stack ---


def test_the_deployers_runtime_bases_match_the_sdks_names() -> None:
    from hosting.deployer import images
    from hosting.deployer.maintenance import PULL_ONLY_SERVICES

    # A worker deploy builds (or reuses) each base; the jobs are only named here, never run.
    worker_jobs = {job.name for job in images.worker_image_jobs(None, log_prefix="t")}  # type: ignore[arg-type]

    by_runtime = {spec.runtime: spec for spec in images.RUNTIME_BASES}
    assert set(by_runtime) == {"node26", "python3.14"}
    template = (REPO / "hosting" / "deployer" / "templates" / "docker-compose.yml.tmpl").read_text()
    compose = (REPO / "docker-compose.distributed.yml").read_text()
    for runtime, spec in by_runtime.items():
        assert (spec.repo, spec.tag_prefix) == (runtimes.base_repository(runtime), runtimes.base_tag(runtime))
        assert spec.repo in images.IMAGE_REPOS and f"{spec.repo}:{spec.tag_prefix}" in worker_jobs
        assert f"AS {spec.target}\n" in DOCKERFILE
        assert all((REPO / path).exists() for path in spec.inputs)
        assert spec.service in PULL_ONLY_SERVICES
        # The deployed stack pulls it, and the local stack builds it, at the ref the platform derives.
        deployed = sdk_build.runtime_base_for("__ECR_BASE__/__APP_PREFIX__/bundle-base:${MOTET_IMAGE_TAG:-latest}", runtime)
        assert f"  {spec.service}:\n    image: {deployed}\n" in template
        version = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
        local = sdk_build.runtime_base_for(
            f"${{MOTET_IMAGE_REGISTRY:-ghcr.io/motet-ai}}/bundle-base:${{MOTET_IMAGE_TAG:-v{version}}}", runtime)
        assert re.search(rf"  {spec.service}:\n    logging: [^\n]+\n    image: {re.escape(local)}\n"
                         rf"(    [^\n]+\n)+?      target: {spec.target}\n", compose), spec.service
    assert images.runtime_base_tag("26", "v1.2.0") == "26-v1.2.0" and images.runtime_base_tag("26", "") == "26-latest"


class _Cfg:
    repo_root = REPO
    image_tag = "v9"
    ecr_base = "reg"
    app_prefix = "qa"


def test_a_runtime_base_is_built_under_its_prefix_and_aliased(monkeypatch: pytest.MonkeyPatch) -> None:
    from hosting.deployer import images

    built: List[Dict[str, Any]] = []
    aliased: List[Any] = []
    monkeypatch.setattr(images, "ensure_ecr_repo", lambda *_a, **_k: None)
    monkeypatch.setattr(images, "ecr_image_tag_exists", lambda *_a, **_k: False)
    monkeypatch.setattr(images, "build_push_image", lambda _cfg, repo, *_a, **kw: built.append({"repo": repo, **kw}))
    monkeypatch.setattr(images, "push_image_aliases",
                        lambda _cfg, repo, source, *tags: aliased.append((repo, source.rsplit(":", 1)[-1], tags)))
    monkeypatch.setattr(images, "log", lambda *_a, **_k: None)
    cfg: Any = _Cfg()

    refs = images.build_push_runtime_bases(cfg)
    node, python = built
    node_lock = images.runtime_base_lock(cfg, images.RUNTIME_BASES[0])
    python_lock = images.runtime_base_lock(cfg, images.RUNTIME_BASES[1])
    assert (node["repo"], node["target"], node["tag"]) == ("bundle-base-node", "bundle-base-node-26", f"26-{node_lock}")
    assert (python["repo"], python["target"], python["tag"]) == ("bundle-base", "bundle-base-py314",
                                                                 f"py3.14-{python_lock}")
    # Both build on pinned images alone, not on worker-base-deps.
    assert node["build_args"] == [] and python["build_args"] == []
    assert aliased == [("bundle-base-node", f"26-{node_lock}", ("26-latest", "26-v9")),
                       ("bundle-base", f"py3.14-{python_lock}", ("py3.14-latest", "py3.14-v9"))]
    assert [ref.rsplit(":", 1)[-1] for ref in refs] == [f"26-{node_lock}", f"py3.14-{python_lock}"]
    assert node_lock != python_lock


def test_a_prebuilt_release_is_refused_without_its_runtime_bases(monkeypatch: pytest.MonkeyPatch) -> None:
    from hosting.deployer import images

    monkeypatch.setattr(images, "log", lambda *_a, **_k: None)
    # The base repositories hold only runtime bases: no unprefixed tag is looked for or copied.
    have = {("bundle-base-node", "26-v9"), ("bundle-base", "py3.14-latest")}
    monkeypatch.setattr(images, "prebuilt_tag_exists", lambda _registry, repo, tag: (repo, tag) in have)
    sources = images.resolve_prebuilt_sources("reg/motet", ["bundle-base", "bundle-base-node"], "v9")
    assert sources == {"bundle-base-node:26": "26-v9", "bundle-base:py3.14": "py3.14-latest"}
    have.discard(("bundle-base", "py3.14-latest"))
    with pytest.raises(RuntimeError, match="bundle-base:py3.14-v9"):
        images.resolve_prebuilt_sources("reg/motet", ["bundle-base", "bundle-base-node"], "v9")


def test_the_release_publishes_each_runtime_base_under_its_prefix() -> None:
    spec = importlib.util.spec_from_file_location("publish_snapshot_images_roots",
                                                  REPO / "scripts" / "publish_snapshot_images.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        catalog = module.IMAGE_CATALOG
        assert catalog["bundle-base-node-26"].ref("ghcr.io/motet-ai", "v1.2.0") == "ghcr.io/motet-ai/bundle-base-node:26-v1.2.0"
        assert catalog["bundle-base-py314"].ref("ghcr.io/motet-ai", "v1.2.0") == "ghcr.io/motet-ai/bundle-base:py3.14-v1.2.0"
        assert "bundle-base-node" not in catalog  # every base is under its runtime's prefix
        commands = module.plan_commands([catalog["bundle-base-py314"]], registry="ghcr.io/motet-ai", tag="v1.2.0",
                                        alias_latest=True, push=True, platform=None)
        assert commands[0][:4] == ["docker", "build", "--target", "bundle-base-py314"]
        assert ["docker", "push", "ghcr.io/motet-ai/bundle-base:py3.14-latest"] in commands
        for runtime in ("node26", "python3.14"):
            name = {"node26": "bundle-base-node-26", "python3.14": "bundle-base-py314"}[runtime]
            assert catalog[name].ref("r", "v1") == sdk_build.runtime_base_for("r/bundle-base:v1", runtime)
    finally:
        sys.modules.pop(spec.name, None)


# --- the Firecracker bundle role ---


def test_the_bundle_guest_takes_every_root_from_worker_base() -> None:
    host_src = REPO / "hosting" / "firecracker" / "src"
    if str(host_src) not in sys.path:
        sys.path.insert(0, str(host_src))
    from motet_firecracker.bake import roles

    assert roles.BUNDLE.image == "worker-base"
    for member, guest in (("opt/node", "/opt/node"), ("opt/python", "/opt/python")):
        assert member in roles.BUNDLE.image_members and (member, guest) in roles.BUNDLE.relocations
        assert member in roles.BUNDLE.required_members
    assert roles.GUEST_BUNDLE_PYTHON_ROOT == runtimes.PYTHON_ROOT and roles.GUEST_NODE_ROOT == runtimes.NODE_ROOT
    assert "libatomic1" in roles.BUNDLE.apt_packages and "libatomic1" not in roles.WORKER.apt_packages
    # The device broker runs the bundle role's disk.
    assert roles.DEVICE_BROKER.image_members == roles.BUNDLE.image_members
    assert roles.DEVICE_BROKER.apt_packages == roles.BUNDLE.apt_packages
