"""
Motet - Hot Deploy Command Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
Unit tests for the dev-only hot deploy command path in deploy.py,
including restart recovery (#125): stale-worker bypass of no_change and
hot-mode propagate_bundle. A hot deploy writes the version's discovery
descriptors from its catalog and files, and reports ``discovery_failed``.

Dependencies:
- pytest: Test framework
- motet.core.bundles.deploy: hot_deploy_bundle command
- motet.core.bundles.deploy_models: HotDeployBundleData, BundleDeployStatus

Usage:
pytest tests/unit/core/orchestration/test_deploy_hot_command.py

Notes:
- Uses MemoryRedis for the bundle registries and fake MotetContext behavior.
- The discovery publish is a recorder that reports every catalog written.
- Avoids integration dependencies (workers/redis services).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles import bundle_converge
from motet.core.bundles import deploy as deploy_mod
from motet.core.bundles import bundle_catalog
from motet.core.bundles import deploy_models
from tests.fixtures.bundle_installs import SimulatedFleet, install_bundle
from tests.fixtures.memory_redis import MemoryRedis


# The bundle registries are read and written through MemoryRedis.
_FakeRedis = MemoryRedis


class _FakeMotet:
    """Minimal motet object for hot_deploy_bundle tests."""

    def __init__(self, redis_client: _FakeRedis) -> None:
        self.redis = redis_client
        self.command_id = "cmd-hot-1"
        self.task_id = "task-hot-1"
        self.conversation_id = "conv-hot-1"
        self.tenant_id = "platform"
        self.principal_id = "operator"
        self.project_id = "prod"



@pytest.fixture(autouse=True)
def _tenantless_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake workers serve no product tenant: their reports are in the platform's registry (no roster read)."""
    from motet.core.distributed import worker_tenancy

    monkeypatch.setattr(worker_tenancy, "product_tenants", lambda ids: {i: None for i in ids})


@pytest.fixture(autouse=True)
def discovery(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """The deploy's discovery publish, recorded: every catalog it names is written."""
    calls: List[Dict[str, Any]] = []

    def _publish(bundle_id: str, targeting: Any, *, bundle_version: str, owners: List[str],
                 descriptors: List[Dict[str, Any]], redis_client: Any = None) -> Dict[str, str]:
        calls.append({"bundle_id": bundle_id, "bundle_version": bundle_version, "owners": list(owners),
                      "names": [d["name"] for d in descriptors]})
        return {("" if o == "platform" else o): "published" for o in owners}

    monkeypatch.setattr(deploy_mod, "_publish_bundle_discovery", _publish)
    return calls


def _fleet(monkeypatch: pytest.MonkeyPatch, redis_client: Any, workers: List[str], **kwargs: Any) -> SimulatedFleet:
    """Workers that serve every tenant, converging on each notice; the deploy resolves them as live."""
    fleet = SimulatedFleet(redis_client, {w: None for w in workers},
                           commands={"hello-world": ["hello-world.hello_world"], "sales": ["sales.hello_world"]},
                           **kwargs)
    monkeypatch.setattr(deploy_mod, "_notify", fleet.notify)
    monkeypatch.setattr(bundle_converge, "_notify", fleet.notify)
    monkeypatch.setattr(deploy_mod, "_resolve_live_targeted_workers", lambda _r, _t, **_k: list(fleet.workers))
    return fleet


# Deploy commands are platform operations (review item 6): the tests call them as the platform.
_PLATFORM = SimpleNamespace(tenant_id="platform")


def _as_platform(command):
    return lambda data, **kwargs: command.__wrapped__(data, _PLATFORM, **kwargs)

def _write_workflow_bundle(root: Path, name: str = "hello-world") -> None:
    """An app bundle: not hosted, so its standard workers load it."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.yaml").write_text(
        f'format_version: "1"\ntype: app\nnamespace: "{name}"\nname: "{name}"\nversion: "0.1.0"\n',
        encoding="utf-8",
    )
    (root / "workflows").mkdir(exist_ok=True)
    (root / "workflows" / "greet.yaml").write_text(
        "workflow_id: greet\nname: Greet\ndescription: Say hello.\nsteps: []\n", encoding="utf-8",
    )


def _write_min_bundle(root: Path, name: str = "hello-world") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.yaml").write_text(
        f'format_version: "1"\ntype: tools\nnamespace: "{name}"\nname: "{name}"\nversion: "0.1.0"\n',
        encoding="utf-8",
    )
    (root / "commands").mkdir(exist_ok=True)
    (root / "commands" / "hello_world.py").write_text(
        "from motet import motet\n"
        "from pydantic import BaseModel\n"
        "class Input(BaseModel):\n"
        "    value: str\n"
        "@motet.command()\n"
        "def hello_world(data: Input):\n"
        "    return {'ok': True}\n",
        encoding="utf-8",
    )


def test_hot_deploy_bundle_happy_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                     discovery: List[Dict[str, Any]]) -> None:
    """hot_deploy_bundle records a hot install, waits for the workers to converge and returns complete."""
    monkeypatch.setenv("MOTET_ENABLE_HOT_DEPLOY", "true")
    bundle_root = tmp_path / "bundle"
    _write_workflow_bundle(bundle_root)
    fake_redis = _FakeRedis()
    fake_motet = _FakeMotet(fake_redis)
    monkeypatch.setattr(deploy_mod, "get_motet_context", lambda: fake_motet)
    fleet = _fleet(monkeypatch, fake_redis, ["worker-a", "worker-b"])

    result = _as_platform(deploy_mod.hot_deploy_bundle)(
        deploy_models.HotDeployBundleData(bundle_path=str(bundle_root), lint=False)
    )

    assert result["deploy_status"] == deploy_models.BundleDeployStatus.COMPLETE.value
    assert result["bundle_id"] == "hello-world"
    assert result["acked_workers"] == ["worker-a", "worker-b"]
    assert result["failed_workers"] == [] and result["pending_workers"] == []
    assert result["catalog"].get("workflows") == ["hello-world.greet"] and result["catalog"]["type"] != "tools"
    # The install is a hot one the workers copied from the path; each was told twice.
    install = registry.get_install(fake_redis, "platform", "hello-world")
    assert install.mode == "hot" and install.shared
    assert registry.get_package(fake_redis, "platform", "hello-world", install.bundle_version).source_fingerprint == f"hot:{bundle_root}"
    assert fleet.loads() == [("worker-a", install.bundle_version, "platform"), ("worker-b", install.bundle_version, "platform")]
    assert [n[0] for n in fleet.notices] == ["hot_deploy", "discovery"]
    # The version's workflow went to the platform's catalog, from the files, and nothing failed.
    assert discovery == [{"bundle_id": "hello-world", "bundle_version": install.bundle_version,
                          "owners": ["platform"], "names": ["hello-world.greet"]}]
    assert result["discovery_failed"] == []


def test_hot_deploy_bundle_no_change_still_has_the_workers_converge(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Unchanged local content writes nothing, but a worker that lost the bundle (a restart) loads it again."""
    monkeypatch.setenv("MOTET_ENABLE_HOT_DEPLOY", "true")
    bundle_root = tmp_path / "bundle"
    _write_workflow_bundle(bundle_root)
    fake_redis = _FakeRedis()
    fake_motet = _FakeMotet(fake_redis)
    monkeypatch.setattr(deploy_mod, "get_motet_context", lambda: fake_motet)
    fleet = _fleet(monkeypatch, fake_redis, ["worker-a"])

    first = _as_platform(deploy_mod.hot_deploy_bundle)(
        deploy_models.HotDeployBundleData(bundle_path=str(bundle_root), lint=False)
    )
    assert first["deploy_status"] == deploy_models.BundleDeployStatus.COMPLETE.value
    fleet.held["worker-a"] = {}  # restarted: holds nothing
    fleet.synced.clear()
    second = _as_platform(deploy_mod.hot_deploy_bundle)(
        deploy_models.HotDeployBundleData(bundle_path=str(bundle_root), lint=False)
    )
    assert second["deploy_status"] == deploy_models.BundleDeployStatus.NO_CHANGE.value
    assert second["acked_workers"] == ["worker-a"] and second["bundle_version"] == first["bundle_version"]
    assert fleet.loads() == [("worker-a", first["bundle_version"], "platform")]
    assert [e["event"] for e in registry.history(fake_redis, "platform", "hello-world")] == ["install"]


def test_propagate_bundle_hot_mode_has_the_workers_converge_on_the_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, discovery: List[Dict[str, Any]],
) -> None:
    """propagate_bundle of a hot install: the workers copy the tree from the path again and report."""
    bundle_root = tmp_path / "bundle"
    _write_min_bundle(bundle_root)
    fake_redis = _FakeRedis()
    fake_motet = _FakeMotet(fake_redis)
    install_bundle(fake_redis, "hello-world", "abc123", source_fingerprint=f"hot:{bundle_root}")
    monkeypatch.setattr(deploy_mod, "get_motet_context", lambda: fake_motet)
    fleet = _fleet(monkeypatch, fake_redis, ["worker-a"])

    result = _as_platform(deploy_mod.propagate_bundle)(
        deploy_models.PropagateBundleData(bundle_id="hello-world")
    )

    assert result["deploy_status"] == deploy_models.BundleDeployStatus.COMPLETE.value
    assert result["mode"] == "hot"
    assert result["acked_workers"] == ["worker-a"]
    assert fleet.loads() == [("worker-a", "abc123", "platform")]
    assert [n[0] for n in fleet.notices] == ["propagate", "discovery"]
    assert [(c["bundle_version"], c["owners"]) for c in discovery] == [("abc123", ["platform"])]
    assert result["discovery_failed"] == []
    # A fingerprint that names no path is refused before anyone is told.
    install_bundle(fake_redis, "other", "def456", source_fingerprint="")
    with pytest.raises(deploy_models.BundleDeployError, match="missing a hot: source fingerprint"):
        _as_platform(deploy_mod.propagate_bundle)(deploy_models.PropagateBundleData(bundle_id="other"))


@pytest.mark.parametrize("name", [
    "deploy_bundle", "hot_deploy_bundle", "deploy_bundle_upload", "validate_bundle_upload", "validate_bundle",
    "publish_bundle", "undeploy_bundle", "rollback_bundle", "propagate_bundle",
])
def test_every_deploy_command_refuses_a_product_tenant_envelope(name: str) -> None:
    """Review item 6: the deploy commands checked no caller; routing was their only gate, and a
    tenant's command pinned to the platform worker (or asking for the deployment capability) got past it."""
    command = getattr(deploy_mod, name)
    with pytest.raises(PermissionError, match=f"core.{name} is a platform operation"):
        command.__wrapped__(None, SimpleNamespace(tenant_id="acme"))
    with pytest.raises(PermissionError):
        command.__wrapped__(None, SimpleNamespace(tenant_id=""))


HOSTED_IMAGE = "localhost:5050/motet-bundle-worker-sales@sha256:" + "a" * 64


def _write_hosted_bundle(root: Path, requirements: str = "tabulate==0.9.0\n") -> None:
    _write_min_bundle(root, name="sales")
    (root / "config").mkdir(exist_ok=True)
    (root / "config" / "exec.yaml").write_text("worker_requirements_path: worker/requirements.txt\n", encoding="utf-8")
    (root / "worker").mkdir(exist_ok=True)
    (root / "worker" / "requirements.txt").write_text(requirements, encoding="utf-8")


def _hosted_setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, requirements: str = "tabulate==0.9.0\n"):
    import hashlib


    from motet.core.bundles import bundle_image_build

    monkeypatch.setenv("MOTET_ENABLE_HOT_DEPLOY", "true")
    monkeypatch.setenv(bundle_image_build.ENV_HOSTING_ENABLED, "true")
    root = tmp_path / "sales"
    _write_hosted_bundle(root, requirements)
    fake_redis = _FakeRedis()
    published_sha = hashlib.sha256(b"tabulate==0.9.0\n").hexdigest()
    # What a publish left: acme runs v0 of the hosted bundle, on this pinned image.
    install_bundle(fake_redis, "sales", "v0", tenants=["acme"], hosted=True, catalog={"exec": {
        "worker_requirements_path": "worker/requirements.txt", "worker_requirements_sha256": published_sha,
        "worker_image_ref": HOSTED_IMAGE, "worker_build": {"packages": ["tabulate==0.9.0"]},
    }})
    motet = _FakeMotet(fake_redis)
    hosted_calls: List[Any] = []
    monkeypatch.setattr(deploy_mod, "get_motet_context", lambda: motet)
    monkeypatch.setattr(deploy_mod, "_ensure_hosted_bundle_seats",
                        lambda bid, t, owners=None: hosted_calls.append(("seats", bid)) or {})
    monkeypatch.setattr(deploy_mod, "_bundle_workers", lambda bid, ws: [w for w in ws if w.startswith("bundle_")])
    # The bundle process describes the new tree inside the pinned image; here the run is stood in for.
    monkeypatch.setattr(deploy_mod, "_describe_hosted", lambda bid, image_ref, files: hosted_calls.append(("describe", bid, image_ref)) or {
        "hosted_descriptors": [{"kind": "command", "name": "sales.hello_world", "schema": {}}],
        "commands": ["sales.hello_world"], "tools": [],
    })
    fleet = SimulatedFleet(fake_redis, {"bundle_1": "acme", "worker-a": "acme"}, bundle_of={"bundle_1": "sales"},
                           commands={"sales": ["sales.hello_world"]})
    monkeypatch.setattr(deploy_mod, "_notify", fleet.notify)
    monkeypatch.setattr(bundle_converge, "_notify", fleet.notify)
    monkeypatch.setattr(deploy_mod, "_resolve_live_targeted_workers", lambda _r, _t, **_k: list(fleet.workers))
    from motet.core.distributed import worker_tenancy

    monkeypatch.setattr(worker_tenancy, "product_tenants", lambda ids: {i: "acme" for i in ids})
    data = deploy_models.HotDeployBundleData(bundle_path=str(root), lint=False,
                                          targeting=deploy_models.BundleTargeting(tenant_ids=["acme"]))
    return fake_redis, fleet, hosted_calls, data


def test_hot_deploy_of_a_hosted_bundle_keeps_its_pin_and_describes_the_new_tree_in_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_redis, fleet, hosted_calls, data = _hosted_setup(monkeypatch, tmp_path)
    result = _as_platform(deploy_mod.hot_deploy_bundle)(data)
    assert result["deploy_status"] == deploy_models.BundleDeployStatus.COMPLETE.value
    # The descriptors came from describe before the notice: the seat and the standard worker load on the first one.
    assert [n[0] for n in fleet.notices] == ["hot_deploy", "discovery"]
    assert [(w, v is not None) for w, _b, v, _o in fleet.synced] == [("bundle_1", True), ("worker-a", True)]
    assert result["acked_workers"] == ["bundle_1", "worker-a"]
    assert ("seats", "sales") in hosted_calls
    assert ("describe", "sales", HOSTED_IMAGE) in hosted_calls
    assert result["installed_for"] == ["acme"]
    # The install is acme's: its registry names the hot version, and no other tenant has a row.
    assert registry.get_install(fake_redis, "acme", "sales").bundle_version == result["bundle_version"]
    assert registry.installed_tenants(fake_redis, "sales") == {"acme": result["bundle_version"]}
    catalog = bundle_catalog._get_catalog(fake_redis, "sales", owner="acme")
    assert catalog["exec"]["worker_image_ref"] == HOSTED_IMAGE and catalog["type"] == "tools"
    assert catalog["hosted_descriptors"] == [{"kind": "command", "name": "sales.hello_world", "schema": {}}]


def test_hot_deploy_of_a_hosted_bundle_refuses_changed_requirements(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fake_redis, fleet, _calls, data = _hosted_setup(monkeypatch, tmp_path, requirements="tabulate==0.9.0\nrich==13.0\n")
    with pytest.raises(deploy_models.BundleDeployError, match="changed its worker dependencies; publish it"):
        _as_platform(deploy_mod.hot_deploy_bundle)(data)
    assert fleet.notices == []



SKILLS_IMAGE = "registry.example/exec-sales@sha256:" + "e" * 64


def _published_skills_exec(monkeypatch: pytest.MonkeyPatch, requirements_sha256: str) -> None:
    from motet.core.bundles import registry_views

    monkeypatch.setattr(registry_views, "fleet_catalog", lambda _r, _b, _t=None: {"exec": {
        "requirements_path": "exec/requirements.txt", "requirements_sha256": requirements_sha256,
        "oci_image_ref": SKILLS_IMAGE}})


def test_a_skills_bundles_hot_deploy_keeps_its_exec_image_while_its_requirements_are_unchanged(
        monkeypatch: pytest.MonkeyPatch) -> None:
    exec_meta = {"requirements_path": "exec/requirements.txt", "requirements_sha256": "a" * 64}
    _published_skills_exec(monkeypatch, "a" * 64)
    kept = deploy_mod._hot_deploy_pinned_skills_exec(None, "sales-skills", exec_meta, ["acme"])
    assert kept["oci_image_ref"] == SKILLS_IMAGE
    _published_skills_exec(monkeypatch, "b" * 64)
    with pytest.raises(deploy_models.BundleDeployError, match="changed its exec requirements; publish it"):
        deploy_mod._hot_deploy_pinned_skills_exec(None, "sales-skills", exec_meta, ["acme"])


def test_a_skills_bundle_with_no_built_exec_image_hot_deploys_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import registry_views

    monkeypatch.setattr(registry_views, "fleet_catalog", lambda *_a: pytest.fail("nothing to read"))
    assert deploy_mod._hot_deploy_pinned_skills_exec(None, "s", {"runtime_capabilities": ["x"]}) == {
        "runtime_capabilities": ["x"]}
    pinned = {"requirements_path": "r.txt", "oci_image_ref": SKILLS_IMAGE}
    assert deploy_mod._hot_deploy_pinned_skills_exec(None, "s", pinned) == pinned



def test_a_skills_bundles_hot_deploy_compares_its_scripts_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bundle with only '# /// script' blocks has a built image too: kept while the blocks are unchanged."""
    from motet.core.bundles import registry_views

    published = {"inline_scripts": [{"path": "skills/a/scripts/x.py"}], "inline_dependencies_sha256": "c" * 64,
                 "oci_image_ref": SKILLS_IMAGE, "base_image_stack": "code", "exec_build": {"inline": []}}
    monkeypatch.setattr(registry_views, "fleet_catalog", lambda _r, _b, _t=None: {"exec": published})
    exec_meta = {"inline_scripts": [{"path": "skills/a/scripts/x.py"}], "inline_dependencies_sha256": "c" * 64}
    kept = deploy_mod._hot_deploy_pinned_skills_exec(None, "s", exec_meta, ["acme"])
    assert kept["oci_image_ref"] == SKILLS_IMAGE and kept["base_image_stack"] == "code" and "exec_build" in kept
    with pytest.raises(deploy_models.BundleDeployError, match="changed its skill scripts' '# /// script' blocks"):
        deploy_mod._hot_deploy_pinned_skills_exec(
            None, "s", {**exec_meta, "inline_dependencies_sha256": "d" * 64}, ["acme"])
