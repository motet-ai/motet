"""
Motet - Exec Image Reuse and Re-audit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    A bundle's exec image (the one its skill scripts run in) goes through the
    publisher's image index as a worker image does:

    - ``exec_content_key`` is stable, and each of its inputs changes it.
    - A publish with the same requirements and blocks reuses the pin without
      building (``exec_build.reused``); a changed block, a new stack image or
      another publisher builds; a pin the engine cannot get back is rebuilt;
      a stack whose image id cannot be read builds unindexed.
    - The scheduled re-audit audits an exec entry over the union of its
      requirements' and scripts' packages, each finding naming what installs
      the package (``used_by``), tells the publisher with ``image: exec``,
      and the package listing shows the version's ``exec_image``.

Dependencies:
    - motet.core.bundles.bundle_image_build: build_and_pin_exec_image (fake Docker backend)
    - motet.core.bundles.bundle_registry / registry_views / reaudit
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/bundles/test_exec_image_reuse.py -q

Notes:
    - No docker daemon and no network: the backend and OSV are faked.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from motet.core.bundles import bundle_image_build as build
from motet.core.bundles import bundle_registry as registry
from motet.core.bundles import reaudit
from motet.core.bundles import registry_views as views
from motet.core.bundles.deploy import _PublisherImageIndex
from tests.fixtures.bundle_installs import MemoryPackageStore
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

CODE_REF = "registry.example.com/code-stack@sha256:" + "e" * 64
REQS = b"rich==13.0.0\n"
BLOCK = '# /// script\n# requires-python = ">=3.11"\n# dependencies = ["tabulate==0.9.0"]\n# ///\n'
FILES = {
    "skills/report/SKILL.md": b"---\nname: report\ndescription: A report.\n---\nRun it.\n",
    "skills/report/scripts/report.py": (BLOCK + "import tabulate\n").encode(),
}


class _Backend:
    """A fake Docker backend for exec builds: counts builds, each pinning a new digest."""

    def __init__(self, *, local: bool = True, stack_id: str = "sha256:stack-1") -> None:
        self.builds: List[str] = []
        self.local = local
        self.stack_id = stack_id
        self.requirements = b""
        self.index = b""

    def ensure_local(self, image_ref: str) -> bool:
        return self.local or image_ref == CODE_REF

    def image_id(self, image_ref: str) -> str:
        return self.stack_id

    def build_dockerfile(self, *, context_dir: Path, dockerfile: Path, image_ref: str, build_args: Dict[str, str],
                         target: Optional[str] = None) -> str:
        self.builds.append(image_ref)
        self.requirements = (context_dir / "requirements.in").read_bytes()
        index = context_dir / "inline.json"
        self.index = index.read_bytes() if index.is_file() else b""
        return "ok"

    def read_image_file(self, image_ref: str, path: str) -> bytes:
        if path == build.INLINE_SUMMARY_PATH:
            scripts = [{"path": s["path"], "lockfile": False, "installed": {"tabulate": "0.9.0"},
                        "findings": [], "sbom_sha256": "d" * 64} for s in json.loads(self.index)["scripts"]]
            return json.dumps({"index_sha256": hashlib.sha256(self.index).hexdigest(), "scripts": scripts}).encode()
        packages = ["rich==13.0.0"] if self.requirements else []
        return json.dumps({"packages": packages, "findings": [], "sbom_sha256": "s" * 64,
                           "requirements_sha256": hashlib.sha256(self.requirements).hexdigest()}).encode()

    def push_and_pin(self, image_ref: str) -> str:
        return f"localhost:5050/motet-bundle-exec-report@sha256:{len(self.builds):064d}"


@pytest.fixture()
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    for key in list(os.environ):
        if key.startswith("MOTET_IMAGE_STACK_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MOTET_IMAGE_STACK_CODE", CODE_REF)
    monkeypatch.setenv(build.ENV_ENABLED, "true")
    monkeypatch.setenv(build.ENV_REGISTRY, "localhost:5050")
    return MemoryRedis()


def _meta(files: Dict[str, bytes], **extra: Any) -> Dict[str, Any]:
    from motet_sdk.inline_script import inline_dependencies_sha256, inline_scripts

    scripts = inline_scripts(files)
    return {"inline_scripts": [s.catalog_entry() for s in scripts],
            "inline_dependencies_sha256": inline_dependencies_sha256(scripts, files), **extra}


def _publish(redis: MemoryRedis, backend: _Backend, version: str, *, publisher: str = "acme",
             files: Dict[str, bytes] = FILES, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    out = build.build_and_pin_exec_image(bundle_id="report", bundle_version=version, bundle_files=files,
                                         exec_meta=meta if meta is not None else _meta(files),
                                         backend=backend,  # type: ignore[arg-type]
                                         image_index=_PublisherImageIndex(redis, publisher))
    assert out is not None
    return out


# --- the content key -------------------------------------------------------------


def test_the_exec_content_key_is_stable_and_each_input_changes_it() -> None:
    base = dict(bundle_id="report", requirements=b"", inline_index=b"{}", stack_name="code",
                stack_identity="sha256:a", tooling="t" * 64)
    key = build.exec_content_key(**base)
    assert key == build.exec_content_key(**base) and len(key) == 64
    for name, other in (("bundle_id", "other"), ("requirements", b"x\n"), ("inline_index", b"{ }"),
                        ("stack_name", "python-office"), ("stack_identity", "sha256:b"), ("tooling", "u" * 64)):
        assert build.exec_content_key(**{**base, name: other}) != key, name


def test_the_exec_tooling_hash_covers_the_dockerfile_and_the_build_steps() -> None:
    assert len(build.exec_tooling_sha256()) == 64


# --- reuse at publish ------------------------------------------------------------


def test_unchanged_blocks_reuse_the_pin_without_building(redis: MemoryRedis) -> None:
    backend = _Backend()
    first = _publish(redis, backend, "1.0.0")
    key = first["exec_content_key"]
    assert first["exec_build"]["reused"] is False and first["exec_build"]["content_key"] == key
    entry = registry.get_image(redis, "acme", key)
    assert entry["oci_image_ref"] == first["oci_image_ref"] and entry["exec_build"]["inline"][0]["packages"] == [
        "tabulate==0.9.0"]
    assert "reused" not in entry["exec_build"]

    changed_text = {**FILES, "skills/report/SKILL.md": b"---\nname: report\ndescription: Better.\n---\nRun it.\n"}
    again = _publish(redis, backend, "1.0.1", files=changed_text)
    assert len(backend.builds) == 1
    assert again["oci_image_ref"] == first["oci_image_ref"] and again["exec_content_key"] == key
    assert again["exec_build"]["reused"] is True
    assert again["exec_build"]["inline"] == first["exec_build"]["inline"]
    assert again["base_image_stack"] == "code"


def test_a_changed_block_builds_and_indexes_a_new_pin(redis: MemoryRedis) -> None:
    backend = _Backend()
    first = _publish(redis, backend, "1.0.0")
    files = {**FILES, "skills/report/scripts/report.py": BLOCK.replace("0.9.0", "0.9.1").encode()}
    second = _publish(redis, backend, "1.1.0", files=files)
    assert len(backend.builds) == 2 and second["oci_image_ref"] != first["oci_image_ref"]
    assert len(registry.list_images(redis, "acme")) == 2


def test_requirements_beside_blocks_are_part_of_the_key(redis: MemoryRedis) -> None:
    backend = _Backend()
    files = {**FILES, "exec/requirements.txt": REQS}
    meta = _meta(files, requirements_path="exec/requirements.txt", requirements_sha256=hashlib.sha256(REQS).hexdigest())
    first = _publish(redis, backend, "1.0.0", files=files, meta=meta)
    other = {**files, "exec/requirements.txt": b"rich==13.1.0\n"}
    meta2 = {**meta, "requirements_sha256": hashlib.sha256(other["exec/requirements.txt"]).hexdigest()}
    second = _publish(redis, backend, "1.1.0", files=other, meta=meta2)
    assert len(backend.builds) == 2 and first["exec_content_key"] != second["exec_content_key"]


def test_a_new_stack_image_builds(redis: MemoryRedis) -> None:
    _publish(redis, _Backend(stack_id="sha256:stack-1"), "1.0.0")
    newer = _Backend(stack_id="sha256:stack-2")
    out = _publish(redis, newer, "1.0.1")
    assert newer.builds and out["exec_build"]["reused"] is False


def test_reuse_never_crosses_publishers(redis: MemoryRedis) -> None:
    backend = _Backend()
    _publish(redis, backend, "1.0.0", publisher="acme")
    _publish(redis, backend, "1.0.0", publisher="globex")
    assert len(backend.builds) == 2


def test_a_pin_the_engine_cannot_get_back_is_rebuilt(redis: MemoryRedis) -> None:
    _publish(redis, _Backend(), "1.0.0")
    gone = _Backend(local=False)
    out = _publish(redis, gone, "1.0.1")
    assert gone.builds and out["exec_build"]["reused"] is False


def test_a_stack_without_an_image_id_builds_unindexed(redis: MemoryRedis) -> None:
    backend = _Backend(stack_id="")
    out = _publish(redis, backend, "1.0.0")
    assert backend.builds and "exec_content_key" not in out and "reused" not in out["exec_build"]
    assert registry.list_images(redis, "acme") == []


def test_without_an_index_the_build_records_no_key(redis: MemoryRedis) -> None:
    backend = _Backend()
    out = build.build_and_pin_exec_image(bundle_id="report", bundle_version="1.0.0", bundle_files=FILES,
                                         exec_meta=_meta(FILES), backend=backend)  # type: ignore[arg-type]
    assert out is not None and backend.builds and "exec_content_key" not in out


# --- the re-audit and the listing ------------------------------------------------


def _package(redis: MemoryRedis, version: str, exec_meta: Dict[str, Any], *, publisher: str = "acme") -> None:
    registry.publish_package(redis, owner=publisher, name="report", bundle_version=version,
                             artifact_bytes=b"x" + version.encode(), manifest_version=version,
                             catalog={"exec": exec_meta}, store=MemoryPackageStore())


VULN = {"package": "tabulate", "version": "0.9.0", "id": "GHSA-1", "aliases": [], "fix_versions": ["0.9.1"],
        "severity": ["HIGH"]}


def test_exec_packages_name_what_installs_each() -> None:
    used = reaudit.exec_packages({
        "packages": ["rich==13.0.0", "tabulate==0.9.0"],
        "inline": [{"path": "skills/a/x.py", "packages": ["tabulate==0.9.0"]},
                   {"path": "skills/b/y.py", "packages": ["tabulate==0.9.0", "pypdf==6.1.0"]}],
    })
    assert used == {"rich==13.0.0": ["requirements"],
                    "tabulate==0.9.0": ["requirements", "skills/a/x.py", "skills/b/y.py"],
                    "pypdf==6.1.0": ["skills/b/y.py"]}


def test_the_reaudit_covers_exec_images_and_the_listing_shows_them(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch,
) -> None:
    published: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.workers.events.safe_publish", lambda event: published.append(event))
    backend = _Backend()
    v1 = _publish(redis, backend, "1.0.0")
    _package(redis, "1.0.0", v1)
    v2 = _publish(redis, backend, "1.0.1")
    _package(redis, "1.0.1", v2)

    listing = {v["bundle_version"]: v for v in views.package_listing(redis, "acme")[0]["versions"]}
    view = listing["1.0.1"]["exec_image"]
    assert view["reused"] is True and view["audit"] is None and view["packages"] == ["tabulate==0.9.0"]
    assert view["oci_image_ref"] == v1["oci_image_ref"] and view["content_key"] == v1["exec_content_key"]

    asked: List[List[str]] = []
    summary = reaudit.reaudit_images(
        redis, audit=lambda packages, **kw: asked.append([*packages, kw.get("ecosystem")]) or [dict(VULN)], now=100.0)
    assert asked == [["tabulate==0.9.0", "PyPI"]]
    assert summary["images"] == 1 and summary["fixable"] == 1
    (event,) = published
    assert event["data"]["image"] == "exec" and event["data"]["bundle_id"] == "report"
    assert [v["bundle_version"] for v in event["data"]["versions"]] == ["1.0.0", "1.0.1"]
    assert event["data"]["findings"][0]["used_by"] == ["skills/report/scripts/report.py"]
    listing = {v["bundle_version"]: v for v in views.package_listing(redis, "acme")[0]["versions"]}
    assert listing["1.0.0"]["exec_image"]["audit"]["fixable"][0]["used_by"] == ["skills/report/scripts/report.py"]


def test_a_version_without_a_built_exec_image_has_no_exec_view(redis: MemoryRedis) -> None:
    _package(redis, "1.0.0", {"oci_image_ref": "ghcr.io/x/own@sha256:" + "f" * 64})
    (row,) = views.package_listing(redis, "acme")
    assert "exec_image" not in row["versions"][0]
