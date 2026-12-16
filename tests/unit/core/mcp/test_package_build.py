"""
Motet - MCP Server Package Build Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    A tenant's MCP server from a PyPI or npm package: publish builds its
    image from the in-repo recipe (the package's registry is the target),
    refuses an image with a fixable HIGH or CRITICAL finding before it is
    pushed, records the build under its content key so an unchanged source
    reuses the pin, counts builds per tenant a day, and runs the package's
    executable. The source rules a tenant's server.yaml is held to, and the
    re-audit of a package build in its own ecosystem.

Dependencies:
    - motet.core.mcp.package_build (fake Docker backend, fake OSV)
    - motet.core.mcp.tenant_servers: the package source rules
    - motet.core.bundles.reaudit: the daily audit of indexed builds
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/core/mcp/test_package_build.py -q
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from motet.core.bundles import bundle_image_build as build
from motet.core.bundles import bundle_registry as registry
from motet.core.bundles import reaudit
from motet.core.bundles.bundle_image_build import BundleImageBuildError
from motet.core.bundles.deploy import _PublisherImageIndex
from motet.core.mcp import package_build
from motet.core.mcp.tenant_servers import tenant_server_problems
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

HIGH = {"package": "werkzeug", "version": "2.0.0", "id": "GHSA-x", "aliases": [], "fix_versions": ["2.0.3"],
        "severity": ["HIGH"]}


class _Backend:
    """A fake Docker backend: records each build; each push pins a new digest."""

    def __init__(self, *, bins: Tuple[str, ...] = ("mcp-server-time",), size: int = 100 << 20) -> None:
        self.builds: List[Dict[str, Any]] = []
        self.pushed: List[str] = []
        self.bins = list(bins)
        self.size = size

    def ensure_local(self, image_ref: str) -> bool:
        return True

    def build_dockerfile(self, *, context_dir: Path, dockerfile: Path, image_ref: str, build_args: Dict[str, str],
                         target: Optional[str] = None) -> str:
        self.builds.append({"context": sorted(p.name for p in context_dir.iterdir()), "dockerfile": dockerfile,
                            "image_ref": image_ref, "args": dict(build_args), "target": target})
        return "ok"

    def read_image_file(self, image_ref: str, path: str) -> bytes:
        assert path == package_build.SUMMARY_PATH
        args = self.builds[-1]["args"]
        return json.dumps({"registry": self.builds[-1]["target"], "package": args["PACKAGE"],
                           "version": args["VERSION"], "packages": [f"{args['PACKAGE']}=={args['VERSION']}",
                                                                    "werkzeug==2.0.0"],
                           "bins": self.bins, "sbom_sha256": "s" * 64}).encode()

    def image_facts(self, image_ref: str) -> Tuple[str, str, int]:
        return "amd64", "linux", self.size

    def engine_platform(self) -> Tuple[str, str]:
        return "amd64", "linux"

    def push_and_pin(self, image_ref: str) -> str:
        self.pushed.append(image_ref)
        return f"{image_ref.rsplit(':', 1)[0]}@sha256:{len(self.pushed):064d}"


@pytest.fixture()
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    monkeypatch.setenv(build.ENV_ENABLED, "true")
    monkeypatch.setenv(build.ENV_REGISTRY, "localhost:5050")
    client = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: client)
    return client


@pytest.fixture()
def audits(monkeypatch: pytest.MonkeyPatch) -> List[Tuple[List[str], str]]:
    """The OSV audits the builds asked for: (packages, ecosystem); a clean answer unless a test says otherwise."""
    seen: List[Tuple[List[str], str]] = []

    def audit(packages: List[str], *, ecosystem: str = "PyPI", **_: Any) -> List[Dict[str, Any]]:
        seen.append((list(packages), ecosystem))
        return []

    monkeypatch.setattr(reaudit, "osv_audit", audit)
    return seen


def _server(kind: str = "pypi", package: str = "mcp-server-time", version: str = "2026.10.28",
            bin_name: str = "") -> Dict[str, Any]:
    source: Dict[str, Any] = {"kind": kind, "package": package, "version": version}
    if bin_name:
        source["bin"] = bin_name
    return {"transport": "stdio", "source": source, "args": ["--local-timezone=UTC"], "visibility": "tenant"}


def _build(redis: MemoryRedis, backend: _Backend, bundle_version: str = "1", **server: Any) -> Tuple[Dict, Dict]:
    return package_build.build_package_server(bundle_id="clock", bundle_version=bundle_version, publisher="acme",
                                              server=_server(**server), image_index=_PublisherImageIndex(redis, "acme"),
                                              backend=backend)


def test_a_pypi_package_is_built_from_the_recipe_audited_pushed_and_run_by_its_executable(
        redis: MemoryRedis, audits: List) -> None:
    backend = _Backend()
    server, built = _build(redis, backend)
    assert backend.builds[0]["target"] == "pypi"
    assert backend.builds[0]["args"] == {"PACKAGE": "mcp-server-time", "VERSION": "2026.10.28"}
    assert backend.builds[0]["context"] == ["build_npm.mjs", "build_pypi.py", "python_bytecode.py"]
    assert backend.builds[0]["dockerfile"].name == "Dockerfile"
    assert audits == [(["mcp-server-time==2026.10.28", "werkzeug==2.0.0"], "PyPI")]
    assert server["exec_image"] == f"localhost:5050/motet-mcp-clock@sha256:{1:064d}"
    assert server["command"] == "/opt/mcp/bin/mcp-server-time"
    assert server["args"] == ["--local-timezone=UTC"]
    assert built["bin"] == "mcp-server-time" and built["reused"] is False
    assert built["packages"] == ["mcp-server-time==2026.10.28", "werkzeug==2.0.0"]
    assert build.platform_pinned_mcp_image("clock", server["exec_image"])


def test_an_unchanged_source_reuses_the_build_and_a_new_version_builds_again(redis: MemoryRedis, audits: List) -> None:
    backend = _Backend()
    first, _ = _build(redis, backend, "1")
    again, built = _build(redis, backend, "2")
    assert len(backend.builds) == 1 and again["exec_image"] == first["exec_image"] and built["reused"] is True
    newer, _ = _build(redis, backend, "3", version="2026.11.1")
    assert len(backend.builds) == 2 and newer["exec_image"] != first["exec_image"]
    assert len(registry.list_images(redis, "acme")) == 2


def test_an_npm_package_runs_from_node_modules_bin(redis: MemoryRedis, audits: List) -> None:
    backend = _Backend(bins=("mcp-server-everything",))
    server, _ = _build(redis, backend, kind="npm", package="@modelcontextprotocol/server-everything",
                       version="2.1.0")
    assert backend.builds[0]["target"] == "npm"
    assert audits[0][1] == "npm"
    assert server["command"] == "/opt/mcp/node_modules/.bin/mcp-server-everything"


def test_the_executable_is_the_one_named_the_only_one_or_the_one_named_after_the_package() -> None:
    choose = package_build.choose_bin
    assert choose({"package": "x", "bins": ["a", "b"]}, "b") == "b"
    assert choose({"package": "x", "bins": ["only"]}, "") == "only"
    assert choose({"package": "@scope/srv", "bins": ["cli", "srv"]}, "") == "srv"
    with pytest.raises(BundleImageBuildError, match="choose one"):
        choose({"package": "x", "bins": ["a", "b"]}, "")
    with pytest.raises(BundleImageBuildError, match="has no executable 'c'"):
        choose({"package": "x", "bins": ["a", "b"]}, "c")
    with pytest.raises(BundleImageBuildError, match="no executable to run"):
        choose({"package": "x", "bins": []}, "")


def test_a_fixable_high_finding_or_an_image_too_large_refuses_before_the_push(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reaudit, "osv_audit", lambda packages, **_: [dict(HIGH)])
    backend = _Backend()
    with pytest.raises(BundleImageBuildError, match="werkzeug 2.0.0 GHSA-x"):
        _build(redis, backend)
    monkeypatch.setattr(reaudit, "osv_audit", lambda packages, **_: [])
    with pytest.raises(BundleImageBuildError, match="GiB"):
        _build(redis, _Backend(size=3 << 30))
    assert backend.pushed == [] and registry.list_images(redis, "acme") == []


def test_a_tenant_starts_at_most_its_daily_builds(redis: MemoryRedis, audits: List,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(package_build.ENV_BUILDS_PER_DAY, "2")
    backend = _Backend()
    _build(redis, backend, "1", version="1.0")
    _build(redis, backend, "2", version="1.1")
    _build(redis, backend, "3", version="1.1")  # reused: not a build
    with pytest.raises(BundleImageBuildError, match="2 package builds today"):
        _build(redis, backend, "4", version="1.2")


def test_a_package_source_is_an_exact_version_of_a_named_package_with_no_command_of_its_own(
        redis: MemoryRedis) -> None:
    ok = {**_server(), "tools": []}
    assert tenant_server_problems("clock", ok) == []
    assert tenant_server_problems("clock", {**_server("npm", "@scope/srv", "1.2.0", "srv"), "tools": []}) == []
    assert any("exact version" in p for p in tenant_server_problems("clock", {**_server("npm", "x", "^1.0.0"),
                                                                              "tools": []}))
    assert any("not a pypi package name" in p for p in tenant_server_problems(
        "clock", {**_server(package="bad name"), "tools": []}))
    assert any("publish sets its command" in p for p in tenant_server_problems(
        "clock", {**ok, "command": "/bin/sh"}))
    assert any("does not have" in p for p in tenant_server_problems(
        "clock", {**ok, "source": {**ok["source"], "index_url": "https://x"}}))


def test_the_daily_reaudit_asks_osv_in_the_builds_own_ecosystem_and_the_listing_shows_it(
        redis: MemoryRedis, audits: List, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import registry_views as views
    from tests.fixtures.bundle_installs import MemoryPackageStore

    monkeypatch.setattr("motet.core.workers.events.safe_publish", lambda event: None)
    server, built = _build(redis, _Backend(bins=("srv",)), kind="npm", package="srv", version="1.0.0")
    registry.publish_package(redis, owner="acme", name="clock", bundle_version="1", artifact_bytes=b"x",
                             manifest_version="1", store=MemoryPackageStore(),
                             catalog={"type": "mcp", "server": server, "server_build": built})
    asked: List[str] = []

    def audit(packages: List[str], *, ecosystem: str = "PyPI", **_: Any) -> List[Dict[str, Any]]:
        asked.append(ecosystem)
        return [dict(HIGH)]

    summary = reaudit.reaudit_images(redis, audit=audit, now=5.0)
    assert asked == ["npm"] and summary["images"] == 1 and summary["fixable"] == 1
    (row,) = [r for r in views.package_listing(redis, "acme") if r["bundle_id"] == "clock"]
    image = row["versions"][0]["server_image"]
    assert image["source"] == {"kind": "npm", "package": "srv", "version": "1.0.0"}
    assert image["bin"] == "srv" and image["exec_image"] == server["exec_image"]
    assert image["audit"]["at"] == 5.0 and image["audit"]["fixable"][0]["id"] == "GHSA-x"


def test_the_reaudit_wakes_no_publisher_and_one_failing_publisher_stops_no_other(
        redis: MemoryRedis, audits: List, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed import tenant_valkey_sleep

    monkeypatch.setattr(registry, "image_owners", lambda client: ["acme", "globex"])
    woken: List[str] = []
    monkeypatch.setattr(tenant_valkey_sleep, "wake_if_asleep", lambda tid: woken.append(tid) or True)
    monkeypatch.setattr(tenant_valkey_sleep, "wake", lambda tid: woken.append(tid) or {})
    audited: List[str] = []

    def publisher(client: Any, owner: str, **kw: Any) -> None:
        if owner == "acme":
            raise RuntimeError("its registry could not be read")
        audited.append(owner)

    monkeypatch.setattr(reaudit, "_reaudit_publisher", publisher)
    summary = reaudit.reaudit_images(redis, now=5.0)
    assert woken == [] and audited == ["globex"] and summary["errors"] == 1


def test_the_lint_takes_a_package_server_whose_command_publish_sets() -> None:
    """dev-ovh 2026-11-02: Review of a package server failed the lint, which asked for a command publish sets."""
    from motet.core.bundles.bundle_lint import _lint_mcp_server
    from motet.core.mcp.tenant_server_admin import bundle_files, image_server_definition
    from motet_sdk.bundle_types import manifest_problems

    server = image_server_definition(args=[], env={}, key_env="", visibility="tenant", size_class="small",
                                     package={"registry": "npm", "name": "@modelcontextprotocol/server-everything",
                                              "version": "2.1.0", "bin": ""})
    files = {name: text if isinstance(text, bytes) else text.encode()
             for name, text in bundle_files("probe_everything", server, version="1").items()}
    manifest = {"format_version": "1", "type": "mcp", "namespace": "probe_everything", "name": "probe_everything",
                "version": "1"}
    assert "command" not in server
    assert manifest_problems(manifest, files) == []
    assert _lint_mcp_server(files) == []
