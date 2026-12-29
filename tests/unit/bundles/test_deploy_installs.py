"""
Motet - Deploy Into Tenant Registries Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The deploy commands over a bundle registry per tenant. A publish writes
    the package into the publisher's registry and installs it for the
    tenants its targeting names; two tenants run different versions of one
    bundle; a tenant that did not install it has no row and none of its
    workers is reloaded. A publish that names no tenant is a shared
    install: every known tenant follows the platform's version unless it
    pinned another or uninstalled the bundle. An install that names no
    version takes the publisher's newest one offered to the tenant, and is
    refused when none is. Undeploy, rollback and
    propagate act on the tenants they are given, or on every owner.
    No command carries a bundle to a worker: a deploy bumps each owner's
    generation and sends a notice, the workers converge on their installs
    and report, and the deploy waits for the ones it expects.

    Publishers: a tenant's publish goes into its own registry and is
    private to it; a vendor (a publishing tenant) names who may install;
    two publishers may each have a ``sales`` and a tenant holds one
    install per name; the platform withdraws a version and the tenants
    that run it keep running, marked ``withdrawn``.

    A tenant publishes an app bundle (no code) where the standard workers
    are its own; on standard workers shared by several tenants' bundles a
    publish, hot deploy, upload or install of it is refused before anything
    is built or stored, whoever it is available to, and on a stack that does
    not host bundles a tenant's publish is refused. A platform upload of a hosted bundle that names no tenant is a
    shared install every tenant follows, with no bundle seat started, and
    its discovery descriptors are written for every owner from the catalog.

    A shared skills bundle's tenants follow a new version only while its
    skills reach no more network than theirs: a version that widens it waits
    for each tenant's admin to install it (``awaiting_network_approval``),
    and the listing shows each version's network for the tenant. A
    version whose skills ask for a larger workspace size class waits the
    same way (``awaiting_size_approval``), and so does one that adds or
    changes a credentialed upstream (``awaiting_credential_approval``).
    A version with a credential that names a person's Lockbox entry is
    refused at publish while that kind is off; with it on, its hosts join
    the skill's policy, adding it or raising it to ``write`` is a
    credential change, and the listing shows whose entry it is, the level,
    its service's title and the hosts it adds.

    Every publish reports ``discovery_failed``: the catalogs whose
    discovery source it could not write. One that names a catalog turns a
    complete publish ``degraded``.

Dependencies:
    - motet.core.bundles.deploy: publish_bundle, undeploy_bundle, rollback_bundle,
      propagate_bundle, install_bundle, withdraw_bundle
    - motet.core.bundles.bundle_registry_ops: ensure_shared_installs, namespace ownership
    - motet.core.bundles.deploy_models: the command data models, BundleDeployError
    - motet.core.bundles.bundle_registry, registry_views: the registries
    - tests.fixtures.memory_redis, tests.fixtures.bundle_installs: MemoryRedis, the package store and
      the simulated fleet that converges on each notice

Usage:
    pytest tests/unit/bundles/test_deploy_installs.py -q

Notes:
    - Workers are names: ``core_<tenant>_n`` serves that tenant, anything
      else serves every tenant. ``SimulatedFleet`` runs their syncs inside
      the deployer's ``_notify``.
    - Image builds, disks, discovery (publish and withdraw), MCP records
      and schedules are replaced by recorders; no process is started. A tenant's publish is
      hosted: its worker image comes from a fake Docker backend and its
      descriptors from a describe stub.
"""

from __future__ import annotations

import base64
import io
import re
import tarfile
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles import deploy as deploy_mod
from motet.core.bundles import bundle_converge
from motet.core.bundles import bundle_registry_ops
from motet.core.bundles import deploy_models
from motet.core.bundles import hosting
from motet.core.bundles import registry_views as views
from tests.fixtures.bundle_installs import MemoryPackageStore, SimulatedFleet
from tests.fixtures.memory_redis import MemoryRedis

_PLATFORM = SimpleNamespace(tenant_id="platform")
_WORKER_REQUIREMENTS = b"tabulate==0.9.0\n"
# An app bundle: standard workers load it, nothing is hosted.
_NO_CODE_CATALOG: Dict[str, Any] = {"type": "app", "namespace": "sales", "workflows": ["sales.forecast"]}
_HOSTED_CATALOG: Dict[str, Any] = {"type": "tools", "namespace": "sales", "commands": ["sales.lookup"],
                                   "exec": {"worker_requirements_path": "worker/requirements.txt"}}
# A tenant's app bundle on a stack whose standard workers serve several tenants.
_NOT_HOSTED = re.escape("bundle loads on the standard workers, and this stack's standard workers serve more than "
                        "one tenant")


def _package(marker: str) -> bytes:
    """A bundle's tar.gz whose content, and so its hash, depends on ``marker``."""
    import gzip

    buffer = io.BytesIO()
    # A fixed gzip time, so the same marker always packs to the same bytes.
    with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as gz, tarfile.open(fileobj=gz, mode="w") as tar:
        for name, text in (("manifest.yaml", f"format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '{marker}'\n"),
                           ("commands/lookup.py", f"# {marker}\n"),
                           ("worker/requirements.txt", _WORKER_REQUIREMENTS.decode())):
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _tenant_of(worker_id: str) -> Optional[str]:
    parts = worker_id.split("_")
    if worker_id.startswith("bundle_"):
        return parts[2]
    return parts[1] if worker_id.startswith("core_") and len(parts) == 3 else None


class _Motet:
    """The deploy command's context."""

    def __init__(self, redis_client: MemoryRedis) -> None:
        self.redis = redis_client
        self.command_id = "deploy-1"
        self.task_id = "task-1"
        self.conversation_id = ""
        self.tenant_id = "platform"
        self.principal_id = "motet-admin"
        self.project_id = "prod"

    def do(self, command: Any, data: Any) -> Dict[str, Any]:
        return command.__wrapped__(data, _PLATFORM)




def _sdk_record() -> Dict[str, str]:
    """What a worker image's build summary says of the SDK it holds: this release's wheel."""
    from motet_sdk import bundle_build as sdk_build

    wheel = sdk_build.sdk_wheel()
    return {"name": "motet-sdk", "version": wheel.version, "sha256": wheel.sha256, "asked": ""}


class _WorkerImageBackend:
    """The Docker backend of a hosted bundle's worker image build: counts builds, pins by count."""

    builds = 0
    # The requirements the last build was given: what the image's summary reports back.
    requirements = b""

    def __init__(self, *_a: Any, **_k: Any) -> None:
        pass

    def base_identity(self, base_image: str) -> str:
        return "i" * 64

    def ensure_local(self, image_ref: str) -> bool:
        return True

    def build_dockerfile(self, **kwargs: Any) -> str:
        type(self).builds += 1
        type(self).requirements = (kwargs["context_dir"] / "requirements.in").read_bytes()
        return "ok"

    def read_image_file(self, image_ref: str, path: str) -> bytes:
        import hashlib
        import json as _json

        return _json.dumps({"packages": ["tabulate==0.9.0"], "findings": [], "sbom_sha256": "s" * 64,
                            "python": "3.14.10", "sdk": _sdk_record(),
                            "requirements_sha256": hashlib.sha256(type(self).requirements).hexdigest()}).encode()

    def push_and_pin(self, image_ref: str) -> str:
        return f"reg/motet-bundle-worker-sales@sha256:{type(self).builds:064d}"


@pytest.fixture()
def stack(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from motet.core.bundles import bundle_image_build as build
    from motet.core.distributed import worker_tenancy
    from motet.core.tenancy.tenant_registry import TENANT_INDEX_KEY

    redis_client = MemoryRedis()
    store = MemoryPackageStore()
    motet = _Motet(redis_client)
    workers = ["core_acme_1", "core_globex_1", "core_initech_1", "worker-shared"]
    fleet = SimulatedFleet(redis_client, {w: _tenant_of(w) for w in workers})
    recorded: Dict[str, List[Any]] = {"discovery": [], "withdrawn": [], "seats": [], "retired": [], "schedules": []}
    for tenant in ("acme", "globex", "initech"):
        redis_client.sadd(TENANT_INDEX_KEY, tenant)

    def _live(_redis: Any, targeting: Any, bundle_id: Optional[str] = None, owners: Optional[List[str]] = None) -> List[str]:
        named = views.tenant_ids_of(targeting)
        out = []
        for worker_id in fleet.workers:
            tenant = _tenant_of(worker_id)
            if tenant and ((named and tenant not in named) or (owners is not None and tenant not in owners)):
                continue
            out.append(worker_id)
        return out

    monkeypatch.setattr(deploy_mod, "get_motet_context", lambda: motet)
    monkeypatch.setattr(registry, "_artifact_store", lambda store_=None: store_ or store)
    monkeypatch.setattr(worker_tenancy, "product_tenants", lambda ids: {i: _tenant_of(i) for i in ids})
    monkeypatch.setattr(deploy_mod, "_resolve_live_targeted_workers", _live)
    monkeypatch.setattr(deploy_mod, "_notify", fleet.notify)
    monkeypatch.setattr(bundle_converge, "_notify", fleet.notify)
    monkeypatch.setattr(views, "live_workers", lambda: list(fleet.workers))
    monkeypatch.setattr(deploy_mod, "_live_product_tenants", lambda: [])
    monkeypatch.setattr(deploy_mod, "_standard_workers_shared", lambda publisher: False)
    monkeypatch.setattr(deploy_mod, "_export_bundle_disk", lambda *a, **k: None)
    monkeypatch.setattr(deploy_mod, "_export_bundle_packages_disk", lambda *a, **k: None)
    monkeypatch.setattr(deploy_mod, "_register_bundle_surfaces", lambda *a, **k: {})
    def _discovery(bundle_id: str, targeting: Any, *, bundle_version: str, owners: List[str],
                   descriptors: List[Dict[str, Any]], redis_client: Any = None) -> Dict[str, str]:
        """Each owner's catalog already holds the version: nothing changed, nothing failed."""
        recorded["discovery"].append((views.tenant_ids_of(targeting), sorted(owners), bundle_version, descriptors))
        return {("" if o == "platform" else o): "present" for o in owners}

    def _withdraw(bundle_id: str, targeting: Any, owners: List[str], redis_client: Any = None) -> List[Any]:
        recorded["withdrawn"].append((views.tenant_ids_of(targeting), sorted(owners)))
        return list(owners)

    monkeypatch.setattr(deploy_mod, "_publish_bundle_discovery", _discovery)
    monkeypatch.setattr(deploy_mod, "_withdraw_bundle_discovery", _withdraw)
    monkeypatch.setattr(deploy_mod, "_cancel_bundle_schedules",
                        lambda bundle_id, tenant_ids=None: recorded["schedules"].append(tenant_ids))
    monkeypatch.setattr(deploy_mod, "_retire_hosted_bundle_seats",
                        lambda bundle_id, targeting: recorded["retired"].append(views.tenant_ids_of(targeting))
                        or {"retired": views.tenant_ids_of(targeting), "errors": {}})
    # A tenant's bundle is hosted: its worker image is built (faked) and described (stubbed).
    for key, value in ((build.ENV_HOSTING_ENABLED, "true"), (build.ENV_ENABLED, "true"),
                       (build.ENV_REGISTRY, "reg"), (build.ENV_BUNDLE_BASE_IMAGE, "reg/bundle-base:v1")):
        monkeypatch.setenv(key, value)
    _WorkerImageBackend.builds = 0
    monkeypatch.setattr(build, "_DockerCliBackend", _WorkerImageBackend)
    monkeypatch.setattr(deploy_mod, "_describe_hosted", lambda bundle_id, image_ref, files: {
        "hosted_descriptors": [{"kind": "command", "name": "sales.lookup", "schema": {}}],
        "commands": ["sales.lookup"], "tools": []})
    # No worker here is a bundle seat (the readiness service is not consulted).
    monkeypatch.setattr(deploy_mod, "_bundle_workers", lambda bundle_id, worker_ids: [])
    monkeypatch.setattr(deploy_mod, "_ensure_hosted_bundle_seats",
                        lambda bundle_id, targeting, owners=None: recorded["seats"].append(views.tenant_ids_of(targeting)) or {})
    yield SimpleNamespace(redis=redis_client, store=store, motet=motet, fleet=fleet, recorded=recorded)


def _publish(stack: SimpleNamespace, version: str, tenants: List[str], *, manifest_version: str = "1.0.0",
             publisher: str = "", available_to: Optional[List[str]] = None, source: str = "src",
             catalog: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Publish ``sales``; a tenant's publish is hosted unless ``catalog`` says otherwise."""
    stack.fleet.synced.clear()
    stack.fleet.notices.clear()
    if catalog is None:
        # A tenant publishes its own bundle named sales in a namespace of its own: the platform holds sales.
        catalog = _NO_CODE_CATALOG if publisher in ("", "platform") else {**_HOSTED_CATALOG, "namespace": publisher}
    return deploy_mod.publish_bundle.__wrapped__(deploy_models.PublishBundleData(
        bundle_id="sales", bundle_version=version, bundle_ref="ref", source_fingerprint=source,
        artifact_b64=base64.b64encode(_package(version)).decode(), manifest_version=manifest_version,
        targeting=deploy_models.BundleTargeting(tenant_ids=tenants) if tenants else None,
        catalog=dict(catalog), publisher=publisher, available_to=list(available_to or []),
    ), _PLATFORM)


def _install(stack: SimpleNamespace, tenant: str, *, version: str = "", publisher: str = "") -> Dict[str, Any]:
    stack.fleet.synced.clear()
    return deploy_mod.install_bundle.__wrapped__(deploy_models.InstallBundleData(
        bundle_id="sales", bundle_version=version, tenant_ids=[tenant], publisher=publisher), _PLATFORM)


def _listing(stack: SimpleNamespace, tenant: Optional[str]) -> Dict[str, Dict[str, Any]]:
    """The package listing keyed by publisher: what ``GET /api/v1/deploy/packages`` shows ``tenant``."""
    return {p["publisher"]: p for p in views.package_listing(stack.redis, tenant)}


def test_a_publish_installs_for_the_tenants_it_names_and_for_no_other(stack) -> None:
    result = _publish(stack, "v1", ["acme"])
    assert result["deploy_status"] == "complete" and result["installed_for"] == ["acme"]
    assert result["publisher"] == "platform" and result["manifest_version"] == "1.0.0"
    # The package is the publisher's; the install is the tenant's, with its own copy of the bytes.
    assert registry.get_package(stack.redis, "platform", "sales", "v1").artifact_bytes == len(_package("v1"))
    assert registry.get_install(stack.redis, "platform", "sales") is None
    assert registry.get_install(stack.redis, "acme", "sales").bundle_version == "v1"
    assert registry.fetch_package_bytes(stack.redis, "acme", "sales", "v1") == _package("v1")
    # Its workers load from its registry, the worker that serves every tenant included; the
    # publish waited for both, and told them again once discovery was published.
    assert stack.fleet.loads() == [("core_acme_1", "v1", "acme"), ("worker-shared", "v1", "acme")]
    assert result["acked_workers"] == ["core_acme_1", "worker-shared"] and result["pending_workers"] == []
    assert stack.fleet.notices == [("publish", ["acme"]), ("discovery", ["acme"])]
    # Discovery was written for acme from the version's catalog, and nothing failed.
    assert stack.recorded["discovery"] == [(["acme"], ["acme"], "v1", [])]
    assert result["discovery_failed"] == []
    assert registry.generation(stack.redis, "acme") == "2" and registry.generation(stack.redis, "globex") == "0"
    # A tenant that did not install it has nothing, and sees nothing.
    assert not list(stack.redis.scan_iter("globex:*"))
    assert views.entries(stack.redis, "globex") == [] and views.catalogs(stack.redis, "globex") == {}
    assert [e["bundle_id"] for e in views.entries(stack.redis, "acme")] == ["sales"]


def test_two_tenants_run_different_versions_of_one_bundle(stack) -> None:
    _publish(stack, "v1", ["acme", "globex"], manifest_version="1.0.0")
    result = _publish(stack, "v2", ["globex"], manifest_version="1.1.0")
    assert result["installed_for"] == ["globex"]
    # globex's worker loads v2; the worker that serves every tenant holds one version of a name, the
    # first owner's, and the publish expects no other of it.
    assert stack.fleet.loads() == [("core_globex_1", "v2", "globex")]
    assert stack.fleet.held["worker-shared"] == {"sales": "v1"} and result["deploy_status"] == "complete"
    assert registry.installed_tenants(stack.redis, "sales") == {"acme": "v1", "globex": "v2"}
    assert views.entry_for(stack.redis, "sales", "acme")["manifest_version"] == "1.0.0"
    assert views.entry_for(stack.redis, "sales", "globex")["manifest_version"] == "1.1.0"
    # The deployer's view names who is on which.
    fleet = views.fleet_entry(stack.redis, "sales")
    assert fleet["tenant_ids"] == ["acme"] and fleet["other_versions"] == {"globex": "v2"}


def test_a_publish_that_names_no_tenant_is_shared_and_every_known_tenant_follows_it(stack) -> None:
    result = _publish(stack, "v1", [])
    assert result["installed_for"] == ["platform", "acme", "globex", "initech"]
    platform = registry.get_install(stack.redis, "platform", "sales")
    assert platform.shared and platform.follow == "latest"
    assert registry.get_install(stack.redis, "acme", "sales").follow == "latest"
    # Every worker loads it, each from the registry of the tenant it serves.
    assert stack.fleet.loads() == [
        ("core_acme_1", "v1", "acme"), ("core_globex_1", "v1", "globex"), ("core_initech_1", "v1", "initech"),
        ("worker-shared", "v1", "platform")]

    # acme pins the version it has; globex uninstalls the bundle. The next shared publish leaves both alone.
    registry.install_package(stack.redis, tenant_id="acme", publisher="platform", name="sales",
                             bundle_version="v1", follow="pin")
    deploy_mod.undeploy_bundle.__wrapped__(deploy_models.UndeployBundleData(bundle_id="sales", tenant_ids=["globex"]),
                                           _PLATFORM)
    result = _publish(stack, "v2", [])
    assert result["installed_for"] == ["platform", "initech"] and result["kept_their_version"] == {"acme": "v1"}
    assert stack.fleet.loads() == [("core_initech_1", "v2", "initech"), ("worker-shared", "v2", "platform")]
    assert registry.installed_tenants(stack.redis, "sales") == {"platform": "v2", "acme": "v1", "initech": "v2"}
    assert registry.declined(stack.redis, "globex") == ["sales"]


def test_a_tenant_whose_use_records_cannot_be_forgotten_is_skipped_not_the_shared_publish(stack, monkeypatch) -> None:
    """A first install forgets the organization's use records of the server in that tenant's Valkey. When that
    Valkey fails, the shared pass skips the tenant and names it; the others install, the shared generation moves,
    and the tenant's next seat start installs it, or waits for the one after when it fails again."""
    real = bundle_registry_ops.forget_uses_on_entry_change
    down = {"globex"}

    def forget(redis_client, owner, bundle_id, catalog):  # type: ignore[no-untyped-def]
        if owner in down:
            raise ConnectionError("globex's Valkey is down")
        return real(redis_client, owner, bundle_id, catalog)

    monkeypatch.setattr(bundle_registry_ops, "forget_uses_on_entry_change", forget)
    result = _publish(stack, "v1", [])
    assert result["installed_for"] == ["platform", "acme", "initech"]
    assert result["skipped_uses_not_forgotten"] == {"globex": "ConnectionError"}
    assert registry.get_install(stack.redis, "globex", "sales") is None
    # Its seat start: still down, nothing installed and the generation not marked seen; then it comes back.
    assert bundle_registry_ops.ensure_shared_installs(stack.redis, "globex") == []
    assert not bundle_registry_ops.shared_installs_current(stack.redis, "globex")
    down.clear()
    assert bundle_registry_ops.ensure_shared_installs(stack.redis, "globex") == ["sales"]
    assert bundle_registry_ops.shared_installs_current(stack.redis, "globex")


def test_a_tenant_the_platform_first_hears_of_gets_the_shared_bundles_before_its_seat_starts(stack) -> None:
    from motet.core.tenancy.tenant_registry import TENANT_INDEX_KEY

    _publish(stack, "v1", [])
    stack.redis.sadd(TENANT_INDEX_KEY, "umbrella")  # provisioned after the publish; its seat is about to start
    assert bundle_registry_ops.ensure_shared_installs(stack.redis, "umbrella") == ["sales"]
    install = registry.get_install(stack.redis, "umbrella", "sales")
    assert (install.bundle_version, install.follow, install.installed_by) == ("v1", "latest", "service:umbrella")
    # Nothing changed since: one read, no writes.
    reads: List[str] = []
    original = stack.redis.get
    stack.redis.get = lambda key: reads.append(key) or original(key)  # type: ignore[method-assign]
    assert bundle_registry_ops.ensure_shared_installs(stack.redis, "umbrella") == []
    assert reads == ["platform:bundle_registry:shared_gen", "umbrella:bundle_registry:shared_seen"]
    stack.redis.get = original  # type: ignore[method-assign]
    # A new shared version reaches it on the next ensure.
    _publish(stack, "v2", [])
    assert registry.get_install(stack.redis, "umbrella", "sales").bundle_version == "v2"
    # The platform itself and a tenant-named bundle are not shared installs.
    assert bundle_registry_ops.ensure_shared_installs(stack.redis, "platform") == []


def test_whether_a_tenant_is_up_to_date_is_two_reads_and_no_write(stack) -> None:
    """What a seat start asks first, portal-aware: the answer nearly every start gets, with no install path."""
    from motet.core.tenancy.tenant_registry import TENANT_INDEX_KEY

    _publish(stack, "v1", [])
    stack.redis.sadd(TENANT_INDEX_KEY, "umbrella")
    assert bundle_registry_ops.shared_installs_current(stack.redis, "umbrella") is False  # never brought up to date
    assert registry.get_install(stack.redis, "umbrella", "sales") is None                 # and asking installs nothing
    bundle_registry_ops.ensure_shared_installs(stack.redis, "umbrella")
    reads: List[str] = []
    writes: List[str] = []
    get, set_ = stack.redis.get, stack.redis.set
    stack.redis.get = lambda key: reads.append(key) or get(key)  # type: ignore[method-assign]
    stack.redis.set = lambda key, *a, **kw: writes.append(key) or set_(key, *a, **kw)  # type: ignore[method-assign]
    assert bundle_registry_ops.shared_installs_current(stack.redis, "umbrella") is True
    assert sorted(reads) == ["platform:bundle_registry:shared_gen", "umbrella:bundle_registry:shared_seen"]
    assert writes == []
    stack.redis.get, stack.redis.set = get, set_  # type: ignore[method-assign]
    # A new shared version puts the tenant behind again until the install path has run for it.
    registry.bump_shared_generation(stack.redis)
    assert bundle_registry_ops.shared_installs_current(stack.redis, "umbrella") is False
    # The platform has no shared installs of its own to catch up on.
    assert bundle_registry_ops.shared_installs_current(stack.redis, "platform") is True


def _skills_catalog(network: Optional[Dict[str, Any]] = None, size_class: str = "",
                    credentials: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
    """A skills bundle's catalog; ``network``, ``size_class`` and ``credentials`` are its exec.yaml's as publish records them."""
    exec_meta = {"base_image_stack": "code", **({"network": network} if network is not None else {}),
                 **({"size_class": size_class} if size_class else {}),
                 **({"credentials": credentials} if credentials else {})}
    return {"type": "skills", "namespace": "sales", "skills": [{"id": "sales.translate"}], "exec": exec_meta,
            "resources": {"min_size": size_class}}


def test_a_shared_skills_version_that_widens_its_network_waits_for_each_tenants_admin(stack) -> None:
    from motet.core.tenancy.tenant_registry import TENANT_INDEX_KEY

    deepl = {"mode": "hosts", "hosts": ["api.deepl.com"]}
    # The platform's skills declare no network: for every tenant, another publisher's, so none.
    _publish(stack, "v1", [], catalog=_skills_catalog())
    assert _listing(stack, "acme")["platform"]["versions"][0]["network"] == {
        "mode": "none", "hosts": [], "text": "no network", "credentials": [], "subject": "skills"}

    # v2 reaches DeepL: no tenant follows it on its own.
    result = _publish(stack, "v2", [], catalog=_skills_catalog(deepl))
    assert result["installed_for"] == ["platform"]
    assert result["awaiting_network_approval"] == {"acme": "v1", "globex": "v1", "initech": "v1"}
    assert registry.installed_tenants(stack.redis, "sales") == {
        "platform": "v2", "acme": "v1", "globex": "v1", "initech": "v1"}
    # A tenant brought up to date before its seat starts keeps it too; a new tenant gets v2 outright.
    assert bundle_registry_ops.ensure_shared_installs(stack.redis, "acme") == []
    stack.redis.sadd(TENANT_INDEX_KEY, "umbrella")  # provisioned after the publish; its seat is about to start
    assert bundle_registry_ops.ensure_shared_installs(stack.redis, "umbrella") == ["sales"]
    assert registry.get_install(stack.redis, "umbrella", "sales").bundle_version == "v2"
    # The install screen shows both versions' network; the admin installs v2 there.
    versions = {v["bundle_version"]: v["network"] for v in _listing(stack, "acme")["platform"]["versions"]}
    assert versions["v2"] == {"mode": "hosts", "hosts": ["api.deepl.com"], "text": "only api.deepl.com",
                              "credentials": [], "subject": "skills"}
    _install(stack, "acme", version="v2")
    assert registry.get_install(stack.redis, "acme", "sales").bundle_version == "v2"

    # v3 reaches the same host: acme follows it; the tenants still on v1 wait.
    result = _publish(stack, "v3", [], catalog=_skills_catalog(deepl))
    assert "acme" in result["installed_for"] and "umbrella" in result["installed_for"]
    assert result["awaiting_network_approval"] == {"globex": "v1", "initech": "v1"}


def _tools_catalog(network: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """A tools bundle's catalog; ``network`` is its exec.yaml's as publish records it (None: it declares none)."""
    exec_meta = {**_HOSTED_CATALOG["exec"], **({"network": network} if network is not None else {})}
    return {**_HOSTED_CATALOG, "exec": exec_meta}


def test_a_shared_tools_version_whose_code_reaches_more_than_the_approved_hosts_waits_for_the_admin(stack) -> None:
    crm = {"mode": "hosts", "hosts": ["api.crm.example"]}
    wider = {"mode": "hosts", "hosts": ["api.crm.example", "files.crm.example"]}
    # v1 declares the hosts its code reaches: the install screen shows them as its code's.
    _publish(stack, "v1", [], catalog=_tools_catalog(crm))
    assert _listing(stack, "acme")["platform"]["versions"][0]["network"] == {
        "mode": "hosts", "hosts": ["api.crm.example"], "text": "only api.crm.example", "credentials": [],
        "subject": "code"}
    # v2 keeps the list: every tenant follows it.
    result = _publish(stack, "v2", [], catalog=_tools_catalog(crm))
    assert result["awaiting_network_approval"] == {}
    assert registry.get_install(stack.redis, "acme", "sales").bundle_version == "v2"
    # v3 adds a host, and v4 declares none (any public host): neither is taken without the admin.
    result = _publish(stack, "v3", [], catalog=_tools_catalog(wider))
    assert result["awaiting_network_approval"] == {"acme": "v2", "globex": "v2", "initech": "v2"}
    result = _publish(stack, "v4", [], catalog=_tools_catalog())
    assert result["awaiting_network_approval"] == {"acme": "v2", "globex": "v2", "initech": "v2"}
    # The admin installs v3 from the install screen; a later version with fewer hosts follows on its own.
    _install(stack, "acme", version="v3")
    result = _publish(stack, "v5", [], catalog=_tools_catalog(crm))
    assert "acme" in result["installed_for"]
    assert result["awaiting_network_approval"] == {}


def test_a_tools_version_that_declares_no_hosts_has_no_network_line_and_holds_nothing(stack) -> None:
    from motet.core.bundles.exec_approval import version_code_network, version_network_view

    # No declaration: the code reaches any public host, the install screen has no network line.
    assert version_code_network(_tools_catalog()) is None
    assert version_network_view(_tools_catalog(), publisher="platform", tenant="acme") is None
    assert version_code_network(_tools_catalog({"mode": "none", "hosts": []})).describe() == "no network"
    # Only a tools bundle's code has this declaration.
    assert version_code_network(_skills_catalog({"mode": "hosts", "hosts": ["api.deepl.com"]})) is None
    assert version_code_network(_NO_CODE_CATALOG) is None
    # An install whose version declares none approved that: a version that lists hosts narrows it.
    _publish(stack, "v1", [], catalog=_tools_catalog())
    result = _publish(stack, "v2", [], catalog=_tools_catalog({"mode": "hosts", "hosts": ["api.crm.example"]}))
    assert result["awaiting_network_approval"] == {}
    assert registry.get_install(stack.redis, "acme", "sales").bundle_version == "v2"


def test_a_tenants_own_skills_reach_the_internet_unless_they_declare_otherwise() -> None:
    from motet.core.bundles.exec_approval import version_network

    assert version_network(_skills_catalog(), publisher="acme", tenant="acme").describe() == "the internet"
    assert version_network(_skills_catalog(), publisher="platform", tenant="acme").describe() == "no network"
    assert version_network(_skills_catalog({"mode": "none", "hosts": []}), publisher="acme",
                           tenant="acme").describe() == "no network"
    # Only a skills bundle has a network policy.
    assert version_network(_NO_CODE_CATALOG, publisher="platform", tenant="acme") is None


def test_a_shared_skills_version_that_raises_its_workspace_size_waits_for_each_tenants_admin(stack) -> None:
    from motet.core.bundles.exec_approval import installed_size_class

    _publish(stack, "v1", [], catalog=_skills_catalog())
    assert _listing(stack, "acme")["platform"]["versions"][0]["workspace"] == {
        "size_class": "small", "text": "512 MiB memory, 1 vCPU, 2 GiB disk"}
    assert installed_size_class(stack.redis, "acme", "sales") == "small"
    result = _publish(stack, "v2", [], catalog=_skills_catalog(size_class="medium"))
    assert result["awaiting_size_approval"] == {"acme": "v1", "globex": "v1", "initech": "v1"}
    assert result["awaiting_network_approval"] == {}
    assert bundle_registry_ops.ensure_shared_installs(stack.redis, "acme") == []
    versions = {v["bundle_version"]: v["workspace"] for v in _listing(stack, "acme")["platform"]["versions"]}
    assert versions["v2"] == {"size_class": "medium", "text": "1 GiB memory, 2 vCPUs, 5 GiB disk"}
    _install(stack, "acme", version="v2")  # the admin approves it on the install screen
    assert installed_size_class(stack.redis, "acme", "sales") == "medium"
    # A version at the same class (or smaller) is followed.
    result = _publish(stack, "v3", [], catalog=_skills_catalog(size_class="medium"))
    assert "acme" in result["installed_for"] and "acme" not in result["awaiting_size_approval"]


def test_a_shared_skills_version_that_adds_or_changes_a_credential_waits_for_each_tenants_admin(stack) -> None:
    from motet.core.bundles.exec_approval import installed_credentials

    deepl = {"mode": "hosts", "hosts": ["api.deepl.com", "api-free.deepl.com"]}
    key = {"name": "deepl", "host": "api.deepl.com", "header": "Authorization", "scheme": "DeepL-Auth-Key"}
    _publish(stack, "v1", [], catalog=_skills_catalog(deepl))  # a first install: every tenant gets it
    result = _publish(stack, "v2", [], catalog=_skills_catalog(deepl, credentials=[key]))
    assert result["awaiting_credential_approval"] == {"acme": "v1", "globex": "v1", "initech": "v1"}
    assert result["awaiting_network_approval"] == {}
    # The install screen says where the secret goes; the admin installs v2 there.
    versions = {v["bundle_version"]: v["network"] for v in _listing(stack, "acme")["platform"]["versions"]}
    assert versions["v2"]["credentials"] == [{**key, "text": "api.deepl.com with the secret deepl (in Authorization)"}]
    _install(stack, "acme", version="v2")
    assert [c.name for c in installed_credentials(stack.redis, "acme", "sales")] == ["deepl"]
    # The same credential: followed. Sent to another host: asked again.
    assert "acme" in _publish(stack, "v3", [], catalog=_skills_catalog(deepl, credentials=[key]))["installed_for"]
    moved = _publish(stack, "v4", [], catalog=_skills_catalog(deepl, credentials=[{**key, "host": "api-free.deepl.com"}]))
    assert moved["awaiting_credential_approval"] == {"acme": "v3", "globex": "v1", "initech": "v1"}


def _github_credential(**extra: Any) -> Dict[str, Any]:
    """A credential that names a person's GitHub entry, as publish records it (expanded)."""
    from motet.core.security.lockbox_services import proxy_parts
    from motet_sdk.exec_config import declared_credentials

    (credential,) = declared_credentials({"credentials": [
        {"name": "github", "entry": "github", "from": "person", **extra}]}, parts=proxy_parts(None))
    return credential.as_dict()


def test_a_version_with_a_credential_that_names_a_persons_entry_is_published_and_installed(stack) -> None:
    from motet.core.bundles.exec_approval import installed_credentials

    catalog = _skills_catalog({"mode": "hosts", "hosts": []}, credentials=[_github_credential(access="read")])
    _publish(stack, "v1", ["acme"], catalog=catalog)
    (named,) = installed_credentials(stack.redis, "acme", "sales")  # what the tenant's workers read at run time
    assert (named.name, named.entry, named.access) == ("github", "github", "read")
    assert "api.github.com" in named.rule_hosts


def test_an_entry_credentials_hosts_join_the_policy_and_adding_one_is_a_credential_change(stack, monkeypatch) -> None:
    from motet.core.bundles import exec_approval
    from motet.core.bundles.exec_approval import installed_network, version_network, version_own_network

    own = {"mode": "hosts", "hosts": ["pypi.org"]}
    read, write = _github_credential(access="read"), _github_credential()
    github_hosts = ["api.github.com", "uploads.github.com", "github.com", "codeload.github.com",
                    "objects.githubusercontent.com"]
    catalog = _skills_catalog(own, credentials=[read])
    # The skill's policy is its own hosts and the credential's; its own list is what an upgrade compares.
    assert version_network(catalog, publisher="platform", tenant="acme").hosts == ("pypi.org", *github_hosts)
    assert version_own_network(catalog, publisher="platform", tenant="acme").hosts == ("pypi.org",)
    only = _skills_catalog({"mode": "hosts", "hosts": []}, credentials=[read])
    assert version_network(only, publisher="platform", tenant="acme").hosts == tuple(github_hosts)
    _publish(stack, "v1", [], catalog=_skills_catalog(own))
    # Adding the credential waits as a credential change, not a network one.
    result = _publish(stack, "v2", [], catalog=catalog)
    assert result["awaiting_credential_approval"] == {"acme": "v1", "globex": "v1", "initech": "v1"}
    assert result["awaiting_network_approval"] == {}
    _install(stack, "acme", version="v2")
    assert installed_network(stack.redis, "acme", "sales").hosts == ("pypi.org", *github_hosts)
    # The same credential is followed; read to write asks again; write to read does not.
    assert "acme" in _publish(stack, "v3", [], catalog=catalog)["installed_for"]
    raised = _publish(stack, "v4", [], catalog=_skills_catalog(own, credentials=[write]))
    assert raised["awaiting_credential_approval"]["acme"] == "v3" and raised["awaiting_network_approval"] == {}
    _install(stack, "acme", version="v4")
    assert "acme" in _publish(stack, "v5", [], catalog=catalog)["installed_for"]
    # A version of a bundle with no network that takes an empty list and the credential: still a credential change.
    _install(stack, "globex", version="v1")
    none_before = _publish(stack, "v6", ["globex"], catalog=_skills_catalog({"mode": "none", "hosts": []}))
    assert "globex" in none_before["installed_for"]
    held = exec_approval.held_back_by(stack.redis, "globex", "sales", only, publisher="platform")
    assert held == exec_approval.CREDENTIALS_ADDED


def test_the_listing_shows_an_entry_credential_with_its_level_its_title_and_the_hosts_it_adds(stack, monkeypatch) -> None:
    from motet.core.bundles import exec_approval
    from motet.core.bundles.exec_approval import network_view, version_network_view

    own = {"mode": "hosts", "hosts": ["pypi.org", "github.com"]}
    deepl = {"name": "deepl", "host": "pypi.org", "header": "Authorization", "scheme": "Bearer"}
    described = _github_credential(access="read", description="Your GitHub account, to read pull requests")
    _publish(stack, "v1", [], catalog=_skills_catalog(own))
    held = _publish(stack, "v2", [], catalog=_skills_catalog(own, credentials=[deepl, described]))
    assert held["awaiting_credential_approval"] == {"acme": "v1", "globex": "v1", "initech": "v1"}
    # The version waiting for the admin is listed with its lines: the install screen shows what is new.
    versions = {v["bundle_version"]: v["network"] for v in _listing(stack, "acme")["platform"]["versions"]}
    assert versions["v1"]["credentials"] == [] and versions["v1"]["hosts"] == ["pypi.org", "github.com"]
    network = versions["v2"]
    assert network["hosts"] == ["pypi.org", "github.com", "api.github.com", "uploads.github.com",
                                "codeload.github.com", "objects.githubusercontent.com"]
    flat, github = network["credentials"]
    assert flat == {**deepl, "text": "pypi.org with the secret deepl (in Authorization)"}   # unchanged
    assert github == {
        "name": "github", "entry": "github", "title": "GitHub", "from": "person", "access": "read",
        "scopes_needed": [], "description": "Your GitHub account, to read pull requests", "intercept": True,
        "hosts": ["api.github.com", "uploads.github.com", "github.com", "codeload.github.com",
                  "objects.githubusercontent.com"],
        "rule_hosts": ["api.github.com", "uploads.github.com", "github.com"],
        # github.com is the skill's own already: the credential adds the rest.
        "adds_hosts": ["api.github.com", "uploads.github.com", "codeload.github.com", "objects.githubusercontent.com"],
        "text": ("api.github.com, uploads.github.com and github.com as each person, with their own github entry, "
                 "to read"),
    }
    # Nothing of how the credential is sent (rules, placeholders, what read admits) is on the view.
    assert not {"rules", "env", "levels"} & set(github)
    # A view of a policy alone (a skill's activation) names the entry and its title, and no added hosts.
    (alone,) = network_view(exec_approval.version_network(_skills_catalog(own, credentials=[described]),
                                                          publisher="platform", tenant="acme"),
                            exec_approval.version_credentials(_skills_catalog(own, credentials=[described]))
                            )["credentials"]
    assert alone["title"] == "GitHub" and "adds_hosts" not in alone
    # A service with no template reads by its id.
    monkeypatch.setattr("motet.core.security.lockbox_templates.get_template", lambda entry: None)
    view = version_network_view(_skills_catalog(own, credentials=[described]), publisher="platform", tenant="acme")
    assert view["credentials"][0]["title"] == "github"
    # The admin installs the waiting version; one that raises the level waits again, with the new line.
    _install(stack, "acme", version="v2")
    raised = _publish(stack, "v3", [], catalog=_skills_catalog(own, credentials=[deepl, _github_credential()]))
    assert raised["awaiting_credential_approval"]["acme"] == "v2"
    versions = {v["bundle_version"]: v["network"] for v in _listing(stack, "acme")["platform"]["versions"]}
    assert [c.get("access") for c in versions["v3"]["credentials"]] == [None, "write"]


def test_an_undeploy_for_one_tenant_leaves_the_others_and_the_package(stack) -> None:
    _publish(stack, "v1", ["acme", "globex"], catalog=_HOSTED_CATALOG)
    stack.fleet.synced.clear()
    stack.fleet.notices.clear()
    result = deploy_mod.undeploy_bundle.__wrapped__(
        deploy_models.UndeployBundleData(bundle_id="sales", tenant_ids=["acme"]), _PLATFORM)
    assert result["deploy_status"] == "undeployed"
    assert (result["uninstalled_for"], result["still_installed_for"]) == (["acme"], ["globex"])
    # acme's workers drop it; the worker that serves every tenant keeps it for globex; globex's are not told.
    assert stack.fleet.synced == [("core_acme_1", "sales", None, "acme")]
    assert stack.fleet.notices == [("undeploy", ["acme"])]
    assert result["acked_workers"] == ["core_acme_1", "worker-shared"] and result["failed_workers"] == []
    assert stack.fleet.held["worker-shared"] == {"sales": "v1"}
    assert stack.recorded["retired"] == [["acme"]] and stack.recorded["schedules"] == [["acme"]]
    assert stack.recorded["withdrawn"] == [(["acme"], ["acme"])]
    assert registry.get_install(stack.redis, "acme", "sales") is None
    assert not [k for k in stack.store.objects if k[0] == "acme"]
    assert registry.get_install(stack.redis, "globex", "sales").bundle_version == "v1"
    assert registry.get_package(stack.redis, "platform", "sales", "v1") is not None


def test_an_undeploy_for_every_owner_removes_the_packages_and_the_claim(stack) -> None:
    _publish(stack, "v1", ["acme", "globex"])
    assert views.claimed_source(stack.redis, "platform", "sales") == "src"
    result = deploy_mod.undeploy_bundle.__wrapped__(deploy_models.UndeployBundleData(bundle_id="sales"), _PLATFORM)
    assert result["uninstalled_for"] == ["acme", "globex"] and result["still_installed_for"] == []
    assert stack.recorded["schedules"] == [None]
    assert registry.installed_tenants(stack.redis, "sales") == {}
    assert registry.list_versions(stack.redis, "platform", "sales") == [] and stack.store.objects == {}
    assert views.claimed_source(stack.redis, "platform", "sales") == ""
    with pytest.raises(RuntimeError, match="not found in registry"):
        deploy_mod.undeploy_bundle.__wrapped__(deploy_models.UndeployBundleData(bundle_id="sales"), _PLATFORM)


def test_an_organization_uninstalling_the_last_install_of_another_publishers_package_leaves_it(stack) -> None:
    """Removing a gallery server must not take it out of everyone's gallery (dev-ovh, 2026-11-09: weather)."""
    _publish(stack, "v1", ["acme"])
    result = deploy_mod.undeploy_bundle.__wrapped__(
        deploy_models.UndeployBundleData(bundle_id="sales", tenant_ids=["acme"], publisher="platform"), _PLATFORM)
    assert result["uninstalled_for"] == ["acme"] and result["still_installed_for"] == []
    assert registry.installed_tenants(stack.redis, "sales") == {}
    assert registry.list_versions(stack.redis, "platform", "sales") == ["v1"]
    assert views.claimed_source(stack.redis, "platform", "sales") == "src"


def test_an_undeploy_can_retire_the_seat_of_a_tenant_whose_install_is_already_gone(stack) -> None:
    """A retire that failed left the seat with no install to undeploy (dev, 2026-09-29)."""
    result = deploy_mod.undeploy_bundle.__wrapped__(
        deploy_models.UndeployBundleData(bundle_id="sales", tenant_ids=["acme"]), _PLATFORM)
    assert result["uninstalled_for"] == [] and result["bundle_seats"]["retired"] == ["acme"]
    assert stack.recorded["retired"] == [["acme"]]
    # No install changed, so no worker is told and nothing is withdrawn from discovery.
    assert stack.fleet.notices == [] and result["acked_workers"] == []
    assert stack.recorded["withdrawn"] == []


def test_a_rollback_for_one_tenant_installs_the_stored_version_for_it_alone(stack) -> None:
    _publish(stack, "v1", ["acme", "globex"])
    _publish(stack, "v2", ["acme", "globex"])
    stack.fleet.synced.clear()
    result = deploy_mod.rollback_bundle.__wrapped__(
        deploy_models.RollbackBundleData(bundle_id="sales", bundle_version="v1", tenant_ids=["acme"]), _PLATFORM)
    assert result["deploy_status"] == "complete" and result["installed_for"] == ["acme"]
    assert registry.installed_tenants(stack.redis, "sales") == {"acme": "v1", "globex": "v2"}
    assert ("core_acme_1", "v1", "acme") in stack.fleet.loads()
    assert [e["event"] for e in registry.history(stack.redis, "acme", "sales")] == ["install", "upgrade", "upgrade"]
    with pytest.raises(deploy_models.BundleDeployError, match="not found in store"):
        deploy_mod.rollback_bundle.__wrapped__(
            deploy_models.RollbackBundleData(bundle_id="sales", bundle_version="v9"), _PLATFORM)


def test_a_propagate_has_each_owners_workers_converge_on_its_installed_version(stack) -> None:
    _publish(stack, "v1", ["acme", "globex"])
    _publish(stack, "v2", ["globex"])
    stack.fleet.workers.pop("worker-shared")
    # A worker that lost what it held (a restart) loads it again; the others report what they hold.
    stack.fleet.held["core_acme_1"] = {}
    stack.fleet.synced.clear()
    stack.fleet.notices.clear()
    result = deploy_mod.propagate_bundle.__wrapped__(deploy_models.PropagateBundleData(bundle_id="sales"), _PLATFORM)
    assert result["deploy_status"] == "complete"
    assert result["versions"] == {"v1": ["acme"], "v2": ["globex"]}
    assert sorted(result["acked_workers"]) == ["core_acme_1", "core_globex_1"]
    assert stack.fleet.loads() == [("core_acme_1", "v1", "acme")]
    assert [n[0] for n in stack.fleet.notices] == ["propagate", "discovery", "propagate", "discovery"]
    # Only one tenant's workers, when it is named.
    stack.fleet.notices.clear()
    result = deploy_mod.propagate_bundle.__wrapped__(
        deploy_models.PropagateBundleData(bundle_id="sales", tenant_ids=["globex"]), _PLATFORM)
    assert result["acked_workers"] == ["core_globex_1"]
    assert stack.fleet.notices == [("propagate", ["globex"]), ("discovery", ["globex"])]
    with pytest.raises(deploy_models.BundleDeployError, match="not found in registry"):
        deploy_mod.propagate_bundle.__wrapped__(deploy_models.PropagateBundleData(bundle_id="crm"), _PLATFORM)


def test_a_package_the_store_refuses_fails_the_publish_and_installs_nothing(stack, monkeypatch) -> None:
    def _refuse(*_args: Any, **_kwargs: Any) -> str:
        raise ValueError("artifact payload too large: 30000000 bytes > 25000000")

    monkeypatch.setattr(stack.store, "put", _refuse)
    with pytest.raises(deploy_models.BundleDeployError, match="Could not store the package") as refused:
        _publish(stack, "v1", ["acme"])
    assert "too large" in str(refused.value)
    assert registry.installed_tenants(stack.redis, "sales") == {} and stack.fleet.notices == []


def test_a_worker_that_does_not_report_in_time_is_pending_and_the_deploy_is_degraded(stack, monkeypatch) -> None:
    monkeypatch.setenv(bundle_converge.CONVERGE_TIMEOUT_ENV, "0.3")
    slept: List[float] = []
    monkeypatch.setattr("motet.core.workers.concurrency_primitives.worker_sleep", lambda s: slept.append(s))
    # globex's worker never syncs: it holds no report at the new generation.
    stack.fleet.workers["core_globex_1"] = "nowhere"
    result = _publish(stack, "v1", ["acme", "globex"])
    assert result["deploy_status"] == "degraded"
    assert result["acked_workers"] == ["core_acme_1", "worker-shared"]
    assert result["pending_workers"] == ["core_globex_1"] and result["failed_workers"] == []
    assert slept and all(s == bundle_converge.CONVERGE_POLL_SECONDS for s in slept)
    # A worker whose load failed is failed, with its error in the report.
    stack.fleet.workers["core_globex_1"] = "globex"
    stack.fleet.fail.add("core_globex_1")
    result = _publish(stack, "v2", ["acme", "globex"])
    assert result["deploy_status"] == "degraded" and result["failed_workers"] == ["core_globex_1"]
    assert views.worker_state(stack.redis, "sales", "globex")["core_globex_1"]["error"] == "down"
    assert registry.get_install(stack.redis, "globex", "sales").status == "degraded"


def test_a_publish_whose_discovery_could_not_be_written_is_degraded_and_names_the_catalog(
        stack, monkeypatch) -> None:
    monkeypatch.setattr(deploy_mod, "_publish_bundle_discovery",
                        lambda *_a, **_k: {"acme": "failed", "globex": "present"})
    result = _publish(stack, "v1", ["acme", "globex"])
    # Every worker converged; the catalog that holds no source is what makes it degraded.
    assert result["failed_workers"] == [] and result["pending_workers"] == []
    assert result["deploy_status"] == "degraded" and result["discovery_failed"] == ["acme"]
    assert registry.get_install(stack.redis, "acme", "sales").status == "degraded"
    # A busy platform catalog is named "platform".
    monkeypatch.setattr(deploy_mod, "_publish_bundle_discovery", lambda *_a, **_k: {"": "busy", "acme": "present"})
    assert _publish(stack, "v2", [])["discovery_failed"] == ["platform"]


def test_an_install_takes_the_publishers_newest_version_for_a_tenant_it_is_available_to(stack) -> None:
    _publish(stack, "v1", ["acme"], manifest_version="1.0.0")
    _publish(stack, "v2", ["acme"], manifest_version="1.1.0")
    result = deploy_mod.install_bundle.__wrapped__(
        deploy_models.InstallBundleData(bundle_id="sales", tenant_ids=["acme"]), _PLATFORM)
    assert (result["deploy_status"], result["bundle_version"], result["manifest_version"]) == ("complete", "v2", "1.1.0")
    assert result["installed_for"] == ["acme"] and stack.fleet.held["core_acme_1"] == {"sales": "v2"}
    # No version the publish named acme for is globex's to install; a shared one is everyone's.
    with pytest.raises(deploy_models.BundleDeployError, match="No version of bundle 'sales' from 'platform' is offered to globex"):
        deploy_mod.install_bundle.__wrapped__(
            deploy_models.InstallBundleData(bundle_id="sales", tenant_ids=["globex"]), _PLATFORM)
    _publish(stack, "v3", [], manifest_version="1.2.0")
    assert registry.get_package(stack.redis, "platform", "sales", "v3").available_to == []
    result = deploy_mod.install_bundle.__wrapped__(
        deploy_models.InstallBundleData(bundle_id="sales", bundle_version="v3", tenant_ids=["globex"]), _PLATFORM)
    assert registry.get_install(stack.redis, "globex", "sales").bundle_version == "v3"
    # A version that was never published cannot be installed.
    with pytest.raises(deploy_models.BundleDeployError, match="no published version"):
        deploy_mod.install_bundle.__wrapped__(
            deploy_models.InstallBundleData(bundle_id="sales", bundle_version="v9", tenant_ids=["acme"]), _PLATFORM)
    # No publisher was named and acme runs none: the message names no publisher (it would be a guess).
    with pytest.raises(deploy_models.BundleDeployError, match="Bundle 'crm' has no published version that acme may install"):
        deploy_mod.install_bundle.__wrapped__(deploy_models.InstallBundleData(bundle_id="crm", tenant_ids=["acme"]), _PLATFORM)
    with pytest.raises(deploy_models.BundleDeployError, match="Bundle 'crm' has no published version from 'globex'"):
        deploy_mod.install_bundle.__wrapped__(
            deploy_models.InstallBundleData(bundle_id="crm", tenant_ids=["acme"], publisher="globex"), _PLATFORM)


def test_a_publish_offered_to_an_organization_that_does_not_exist_is_refused(stack) -> None:
    """A mistyped id would offer the package to no one, then to whoever takes that name."""
    with pytest.raises(deploy_models.BundleDeployError,
                       match="Bundle 'sales' cannot be offered to globx: no organization has that id") as err:
        _publish(stack, "a1", ["acme"], publisher="acme", available_to=["globex", "globx"])
    assert err.value.details["unknown_tenants"] == ["globx"]
    assert registry.get_package(stack.redis, "acme", "sales", "a1") is None  # nothing was stored
    with pytest.raises(deploy_models.BundleDeployError, match="initec, umbrela: no organizations have those ids"):
        _publish(stack, "a1", ["acme"], publisher="acme", available_to=["umbrela", "initec"])
    # A tenant the publish installs for is checked the same way.
    with pytest.raises(deploy_models.BundleDeployError, match="cannot be offered to acmee"):
        _publish(stack, "v1", ["acmee"])
    # Everyone, the publisher itself and existing organizations pass.
    _publish(stack, "a1", ["acme"], publisher="acme", available_to=["globex"])
    _publish(stack, "a2", ["acme"], publisher="acme", available_to=["*"])


def test_an_install_that_names_no_version_takes_the_newest_one_offered_to_the_tenant(stack) -> None:
    _publish(stack, "a1", ["acme"], publisher="acme", available_to=["globex"], manifest_version="1.0.0")
    # The publisher's newest is offered to initech only.
    _publish(stack, "a2", ["acme"], publisher="acme", available_to=["initech"], manifest_version="1.1.0")
    assert registry.latest_version(stack.redis, "acme", "sales") == "a2"
    installed = _install(stack, "globex", publisher="acme")
    assert (installed["bundle_version"], installed["manifest_version"]) == ("a1", "1.0.0")
    assert registry.get_install(stack.redis, "globex", "sales").bundle_version == "a1"
    # A version named that is not offered to the tenant is refused as before.
    with pytest.raises(deploy_models.BundleDeployError, match="version '1.1.0' from 'acme' is not available to globex"):
        _install(stack, "globex", version="a2", publisher="acme")
    assert registry.get_install(stack.redis, "globex", "sales").bundle_version == "a1"
    # No version offered to hooli: refused, naming it.
    with pytest.raises(deploy_models.BundleDeployError,
                       match="No version of bundle 'sales' from 'acme' is offered to hooli") as refused:
        _install(stack, "hooli", publisher="acme")
    assert refused.value.details["refused"] == ["hooli"]
    assert registry.get_install(stack.redis, "hooli", "sales") is None


def test_a_later_publish_widens_who_may_install_a_version_and_a_shared_one_opens_it(stack) -> None:
    _publish(stack, "v1", ["acme"])
    assert registry.get_package(stack.redis, "platform", "sales", "v1").available_to == ["acme"]
    _publish(stack, "v1", ["globex"])
    assert registry.get_package(stack.redis, "platform", "sales", "v1").available_to == ["acme", "globex"]
    _publish(stack, "v1", [])
    assert registry.get_package(stack.redis, "platform", "sales", "v1").available_to == []
    assert registry.list_packages(stack.redis, "platform") == ["sales"]


# --- publishers: tenants and vendors publish; the platform withdraws ---


def test_a_tenants_publish_goes_into_its_own_registry_and_is_private_to_it(stack) -> None:
    result = _publish(stack, "a1", ["acme"], publisher="acme", manifest_version="0.1.0")
    assert result["deploy_status"] == "complete"
    assert (result["publisher"], result["installed_for"], result["available_to"]) == ("acme", ["acme"], ["acme"])
    # The package is in acme's registry, under acme's key, and nowhere in the platform's.
    package = registry.get_package(stack.redis, "acme", "sales", "a1")
    assert package.publisher == "acme" and registry.fetch_package_bytes(stack.redis, "acme", "sales", "a1") == _package("a1")
    assert registry.get_package(stack.redis, "platform", "sales", "a1") is None
    assert registry.list_packages(stack.redis, "platform") == [] and registry.publishers(stack.redis) == ["acme"]
    install = registry.get_install(stack.redis, "acme", "sales")
    assert (install.publisher, install.bundle_version, install.follow) == ("acme", "a1", "pin")
    assert stack.fleet.loads() == [("core_acme_1", "a1", "acme"), ("worker-shared", "a1", "acme")]
    # The name claim is acme's: the platform may publish a sales of its own from another source.
    assert views.claimed_source(stack.redis, "acme", "sales") == "src"
    assert views.claimed_source(stack.redis, "platform", "sales") == ""
    bundle_registry_ops._validate_namespace_ownership(stack.redis, "sales", "other-src", "platform")
    with pytest.raises(RuntimeError, match="already claimed"):
        bundle_registry_ops._validate_namespace_ownership(stack.redis, "sales", "other-src", "acme")
    # globex neither sees it nor may install it; acme sees it as its own; the platform sees every publisher's.
    assert _listing(stack, "globex") == {}
    assert _listing(stack, "acme")["acme"]["installed"]["publisher"] == "acme"
    assert [v["available_to"] for v in _listing(stack, None)["acme"]["versions"]] == [["acme"]]
    with pytest.raises(deploy_models.BundleDeployError, match="no published version"):
        _install(stack, "globex")
    with pytest.raises(deploy_models.BundleDeployError, match="from 'acme' is offered to globex"):
        _install(stack, "globex", publisher="acme")
    assert registry.get_install(stack.redis, "globex", "sales") is None


def test_a_vendor_publishes_and_names_who_may_install(stack) -> None:
    # acme, acting as a vendor, publishes for itself and names globex; initech is not named.
    result = _publish(stack, "a1", ["acme"], publisher="acme", available_to=["globex"], manifest_version="1.0.0")
    assert result["available_to"] == ["acme", "globex"] and result["installed_for"] == ["acme"]
    assert _listing(stack, "globex")["acme"]["installed"] is None
    assert _listing(stack, "initech") == {}
    # globex installs it: the copy comes from acme's registry, whoever asked, and its workers load it.
    installed = _install(stack, "globex")
    assert (installed["deploy_status"], installed["publisher"], installed["installed_for"]) == ("complete", "acme", ["globex"])
    copy = registry.get_package(stack.redis, "globex", "sales", "a1")
    assert copy.publisher == "acme" and registry.fetch_package_bytes(stack.redis, "globex", "sales", "a1") == _package("a1")
    assert registry.get_install(stack.redis, "globex", "sales").publisher == "acme"
    assert ("core_globex_1", "a1", "globex") in stack.fleet.loads()
    assert registry.installed_publishers(stack.redis, "sales") == {"acme": "acme", "globex": "acme"}
    assert _listing(stack, "globex")["acme"]["installed"]["publisher"] == "acme"
    # initech was not named: refused, with the publisher in the message.
    with pytest.raises(deploy_models.BundleDeployError, match="from 'acme' is offered to initech"):
        _install(stack, "initech", publisher="acme")
    # A version open to every tenant ('*') reaches initech too.
    _publish(stack, "a2", ["acme"], publisher="acme", available_to=["*"], manifest_version="1.1.0")
    assert registry.get_package(stack.redis, "acme", "sales", "a2").available_to == []
    assert _install(stack, "initech")["bundle_version"] == "a2"
    assert registry.get_install(stack.redis, "initech", "sales").publisher == "acme"


def test_two_publishers_may_each_have_a_sales_and_a_tenant_holds_one_install_per_name(stack) -> None:
    from motet.core.tenancy.tenant_registry import TENANT_INDEX_KEY

    _publish(stack, "p1", ["globex"], manifest_version="2.0.0", source="platform-src")
    _publish(stack, "a1", ["acme"], publisher="acme", available_to=["globex"], manifest_version="1.0.0")
    assert sorted(registry.publishers(stack.redis)) == ["acme", "platform"]
    assert registry.installed_publishers(stack.redis, "sales") == {"acme": "acme", "globex": "platform"}
    # globex runs the platform's sales: acme's is offered but blocked, by name.
    listing = _listing(stack, "globex")
    assert listing["platform"]["installed"]["publisher"] == "platform" and listing["platform"]["blocked_by"] is None
    assert listing["acme"]["installed"] is None and listing["acme"]["blocked_by"] == "platform"
    with pytest.raises(deploy_models.BundleDeployError, match="globex runs sales from 'platform'; uninstall it first"):
        _install(stack, "globex", publisher="acme")
    # The registry holds the same line, whoever asks.
    with pytest.raises(registry.BundleRegistryError, match="runs 'sales' from 'platform'"):
        registry.install_package(stack.redis, tenant_id="globex", publisher="acme", name="sales", bundle_version="a1")
    assert registry.get_install(stack.redis, "globex", "sales").publisher == "platform"
    # An install that names no publisher takes the one the tenant runs; a platform publish for globex is not
    # blocked by acme's, and the platform's shared publish leaves acme, which runs its own, alone.
    assert _install(stack, "globex")["publisher"] == "platform"
    result = _publish(stack, "p2", [], manifest_version="2.1.0", source="platform-src")
    assert result["held_by_other_publisher"] == {"acme": "acme"}
    assert registry.get_install(stack.redis, "acme", "sales").publisher == "acme"
    assert bundle_registry_ops.ensure_shared_installs(stack.redis, "acme") == []
    # Two publishers offering the name to a tenant that runs neither: it names one.
    _publish(stack, "a2", ["acme"], publisher="acme", available_to=["*"], manifest_version="1.1.0")
    stack.redis.sadd(TENANT_INDEX_KEY, "umbrella")  # a tenant provisioned after both publishes
    with pytest.raises(deploy_models.BundleDeployError, match="offered by platform, acme; name the publisher"):
        _install(stack, "umbrella")
    assert _install(stack, "umbrella", publisher="acme")["bundle_version"] == "a2"
    # After globex uninstalls the platform's, acme's may go in; the platform's packages stay (initech runs them).
    deploy_mod.undeploy_bundle.__wrapped__(deploy_models.UndeployBundleData(bundle_id="sales", tenant_ids=["globex"]), _PLATFORM)
    assert _install(stack, "globex", publisher="acme")["publisher"] == "acme"
    assert registry.list_versions(stack.redis, "platform", "sales") == ["p1", "p2"]
    # The worker that serves every tenant holds one sales, the first owner's; the rest are logged.
    assert stack.fleet.held["worker-shared"]["sales"] in {"a1", "a2", "p2"}


def test_an_undeploy_removes_a_publishers_packages_only_when_no_owner_runs_its_package(stack) -> None:
    _publish(stack, "p1", ["globex"], source="platform-src")
    _publish(stack, "a1", ["acme"], publisher="acme", available_to=["initech"])
    _install(stack, "initech", publisher="acme")
    # The platform's undeploy of everyone removes every owner's install; acme's packages and claim go with the
    # last owner of acme's package, the platform's with the last of its own.
    result = deploy_mod.undeploy_bundle.__wrapped__(
        deploy_models.UndeployBundleData(bundle_id="sales", tenant_ids=["initech"]), _PLATFORM)
    assert result["uninstalled_for"] == ["initech"] and result["still_installed_for"] == ["acme", "globex"]
    assert registry.list_versions(stack.redis, "acme", "sales") == ["a1"]
    # Limited to a publisher: only the owners that run its package.
    result = deploy_mod.undeploy_bundle.__wrapped__(
        deploy_models.UndeployBundleData(bundle_id="sales", publisher="acme"), _PLATFORM)
    assert result["uninstalled_for"] == ["acme"] and result["still_installed_for"] == ["globex"]
    assert registry.list_versions(stack.redis, "acme", "sales") == [] and views.claimed_source(stack.redis, "acme", "sales") == ""
    assert registry.list_versions(stack.redis, "platform", "sales") == ["p1"]
    assert views.claimed_source(stack.redis, "platform", "sales") == "platform-src"


def test_the_platform_withdraws_a_version_and_the_tenants_that_run_it_keep_running(stack) -> None:
    _publish(stack, "v1", ["acme", "globex"], manifest_version="1.0.0")
    _publish(stack, "v2", ["acme"], manifest_version="1.1.0", available_to=["globex"])
    stack.fleet.synced.clear()
    stack.fleet.notices.clear()
    result = deploy_mod.withdraw_bundle.__wrapped__(
        deploy_models.WithdrawBundleData(bundle_id="sales", bundle_version="v1", reason="CVE-2026-1 in requests"), _PLATFORM)
    assert (result["deploy_status"], result["publisher"], result["manifest_version"]) == ("withdrawn", "platform", "1.0.0")
    # globex runs it and is told; acme keeps v2 and loses its idle copy of v1.
    assert result["running"] == ["globex"] and result["copies_removed"] == ["acme"]
    assert registry.get_package(stack.redis, "platform", "sales", "v1") is None
    assert registry.list_versions(stack.redis, "acme", "sales") == ["v2"]
    globex = registry.get_install(stack.redis, "globex", "sales")
    assert (globex.bundle_version, globex.status) == ("v1", "withdrawn")
    assert registry.fetch_package_bytes(stack.redis, "globex", "sales", "v1") == _package("v1")
    last = registry.history(stack.redis, "globex", "sales")[-1]
    assert (last["event"], last["reason"], last["by"]) == ("withdrawn", "CVE-2026-1 in requests", "motet-admin")
    # No worker was told to change anything: the tenants keep running until they change the install.
    assert stack.fleet.notices == [] and stack.fleet.synced == []
    assert stack.fleet.held["core_globex_1"] == {"sales": "v1"}
    # The listing no longer offers v1 (v2 is still globex's to take), shows the platform what was withdrawn,
    # and marks globex's install.
    assert [v["bundle_version"] for v in _listing(stack, "globex")["platform"]["versions"]] == ["v2"]
    assert _listing(stack, "globex")["platform"]["installed"]["status"] == "withdrawn"
    withdrawn = _listing(stack, None)["platform"]["withdrawn"]
    assert [(w["bundle_version"], w["reason"]) for w in withdrawn] == [("v1", "CVE-2026-1 in requests")]
    assert registry.withdrawn(stack.redis, "platform", "sales")["v1"]["available_to"] == ["acme", "globex"]
    # It is not installed, rolled back to, or published again.
    with pytest.raises(deploy_models.BundleDeployError, match="version '1.0.0' was withdrawn by 'platform': CVE"):
        _install(stack, "acme", version="v1")
    with pytest.raises(deploy_models.BundleDeployError, match="was withdrawn"):
        deploy_mod.rollback_bundle.__wrapped__(
            deploy_models.RollbackBundleData(bundle_id="sales", bundle_version="v1", tenant_ids=["acme"]), _PLATFORM)
    with pytest.raises(deploy_models.BundleDeployError, match="was withdrawn"):
        _publish(stack, "v1", ["acme"])
    assert registry.get_install(stack.redis, "acme", "sales").bundle_version == "v2"
    # globex moves on to v2 when told to; a version the publisher does not have cannot be withdrawn.
    assert _install(stack, "globex", version="v2")["deploy_status"] == "complete"
    assert registry.get_install(stack.redis, "globex", "sales").status == "complete"
    with pytest.raises(deploy_models.BundleDeployError, match="has no package"):
        deploy_mod.withdraw_bundle.__wrapped__(deploy_models.WithdrawBundleData(bundle_id="sales", bundle_version="v9"), _PLATFORM)


def test_a_withdrawal_names_the_publisher_whose_registry_holds_the_version(stack) -> None:
    _publish(stack, "a1", ["acme"], publisher="acme", available_to=["globex"])
    _install(stack, "globex")
    _publish(stack, "a1", ["initech"], source="platform-src")  # the platform's own sales, same version string
    result = deploy_mod.withdraw_bundle.__wrapped__(
        deploy_models.WithdrawBundleData(bundle_id="sales", bundle_version="a1", publisher="acme", reason="finding"), _PLATFORM)
    assert result["running"] == ["acme", "globex"] and result["copies_removed"] == []
    # The platform's a1 and initech's install are untouched.
    assert registry.get_package(stack.redis, "platform", "sales", "a1") is not None
    assert registry.get_install(stack.redis, "initech", "sales").status == "complete"
    assert registry.get_install(stack.redis, "globex", "sales").status == "withdrawn"


def test_an_install_publishes_the_stored_version_with_its_pin(stack, monkeypatch) -> None:
    """One image per package version: a second tenant's install keeps the version's pin, with no build or describe."""
    from motet.core.bundles import bundle_image_build as build

    calls: Dict[str, int] = {"build": 0, "push": 0, "describe": 0}

    class _Backend:
        def __init__(self, *_a, **_k) -> None:
            pass

        def base_identity(self, base_image: str) -> str:
            return "i" * 64

        def ensure_local(self, image_ref: str) -> bool:
            return True

        def build_dockerfile(self, **kwargs) -> str:
            calls["build"] += 1
            return "ok"

        def read_image_file(self, image_ref: str, path: str) -> bytes:
            import hashlib
            import json as _json

            return _json.dumps({"packages": ["tabulate==0.9.0"], "findings": [], "sbom_sha256": "s" * 64,
                                "python": "3.14.10", "sdk": _sdk_record(),
                                "requirements_sha256": hashlib.sha256(b"tabulate==0.9.0\n").hexdigest()}).encode()

        def push_and_pin(self, image_ref: str) -> str:
            calls["push"] += 1
            return f"reg/motet-bundle-worker-sales@sha256:{calls['push']:064d}"

    def describe(bundle_id, image_ref, files):
        calls["describe"] += 1
        return {"hosted_descriptors": [{"kind": "command", "name": "sales.lookup", "schema": {}}],
                "commands": ["sales.lookup"], "tools": []}

    for key, value in ((build.ENV_HOSTING_ENABLED, "true"), (build.ENV_ENABLED, "true"),
                       (build.ENV_REGISTRY, "reg"), (build.ENV_BUNDLE_BASE_IMAGE, "reg/bundle-base:v1")):
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(build, "_DockerCliBackend", _Backend)
    monkeypatch.setattr(deploy_mod, "_describe_hosted", describe)
    monkeypatch.setattr(deploy_mod, "_artifact_to_bundle_files",
                        lambda _bytes: {"worker/requirements.txt": b"tabulate==0.9.0\n"})
    catalog = {"type": "tools", "namespace": "sales", "commands": ["sales.lookup"],
               "exec": {"worker_requirements_path": "worker/requirements.txt"}}
    deploy_mod.publish_bundle.__wrapped__(deploy_models.PublishBundleData(
        bundle_id="sales", bundle_version="v1", bundle_ref="ref", source_fingerprint="src",
        artifact_b64=base64.b64encode(_package("v1")).decode(), manifest_version="1.0.0",
        targeting=deploy_models.BundleTargeting(tenant_ids=["acme"]), catalog=catalog, available_to=["globex"],
    ), _PLATFORM)
    pin = registry.get_package(stack.redis, "platform", "sales", "v1").catalog["exec"]["worker_image_ref"]
    assert calls == {"build": 1, "push": 1, "describe": 1}
    try:
        _install(stack, "globex", version="v1")
    except deploy_models.BundleDeployError:
        pass  # the simulated fleet has no bundle seat; the image is what this test watches
    assert calls == {"build": 1, "push": 1, "describe": 1}
    stored = registry.get_package(stack.redis, "platform", "sales", "v1").catalog
    assert stored["exec"]["worker_image_ref"] == pin and stored["exec"]["worker_build"]["reused"] is True
    assert stored["hosted_descriptors"][0]["name"] == "sales.lookup"


# --- who may publish a bundle without code ---


def _nothing_stored(stack: SimpleNamespace) -> None:
    assert registry.publishers(stack.redis) == [] and stack.store.objects == {}
    assert _WorkerImageBackend.builds == 0
    for tenant in ("acme", "globex", "initech"):
        assert registry.get_install(stack.redis, tenant, "sales") is None
    assert stack.fleet.notices == []


def _shared_standard_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deploy_mod, "_standard_workers_shared", lambda publisher: True)


@pytest.mark.parametrize("available_to", [[], ["globex"], ["*"]], ids=["private", "named", "everyone"])
def test_a_tenants_app_bundle_on_shared_standard_workers_is_refused_before_anything_is_stored(
        stack, monkeypatch, available_to) -> None:
    _shared_standard_workers(monkeypatch)
    with pytest.raises(deploy_models.BundleDeployError, match=_NOT_HOSTED) as refused:
        _publish(stack, "a1", ["acme"], publisher="acme", available_to=available_to, catalog=_NO_CODE_CATALOG)
    assert str(refused.value).startswith("Bundle 'sales' from 'acme' is refused")
    assert refused.value.details["publisher"] == "acme" and refused.value.details["type"] == "app"
    _nothing_stored(stack)


def test_a_tenants_app_bundle_publishes_where_standard_workers_are_its_own(stack) -> None:
    result = _publish(stack, "a1", ["acme"], publisher="acme", catalog=_NO_CODE_CATALOG)
    assert result["deploy_status"] == "complete", result
    assert _WorkerImageBackend.builds == 0


def test_a_tenants_publish_with_no_catalog_is_refused(stack) -> None:
    stack.fleet.notices.clear()
    with pytest.raises(deploy_models.BundleDeployError, match="names no bundle type"):
        deploy_mod.publish_bundle.__wrapped__(deploy_models.PublishBundleData(
            bundle_id="sales", bundle_version="a1", bundle_ref="ref", source_fingerprint="src",
            artifact_b64=base64.b64encode(_package("a1")).decode(),
            targeting=deploy_models.BundleTargeting(tenant_ids=["acme"]), catalog=None, publisher="acme",
        ), _PLATFORM)
    _nothing_stored(stack)


def test_a_tenants_publish_is_refused_on_a_stack_that_does_not_host_bundles(stack, monkeypatch) -> None:
    from motet.core.bundles import bundle_image_build as build

    monkeypatch.setenv(build.ENV_HOSTING_ENABLED, "false")
    stack.fleet.notices.clear()
    with pytest.raises(deploy_models.BundleDeployError, match="MOTET_BUNDLE_HOSTING_ENABLED is off") as refused:
        _publish(stack, "a1", ["acme"], publisher="acme")
    assert "it has code, which runs only in a bundle process" in str(refused.value)
    _nothing_stored(stack)
    # An app bundle has no code to host.
    assert _publish(stack, "v1", ["acme"])["deploy_status"] == "complete"


def _hosted_for(stack: SimpleNamespace, tenant: str) -> bool:
    return hosting.catalog_is_hosted(views.catalog(stack.redis, "sales", tenant))


def test_a_tenants_hosted_publish_is_hosted_for_each_owner(stack) -> None:
    result = _publish(stack, "a1", ["acme"], publisher="acme", available_to=["globex"])
    assert result["deploy_status"] == "complete" and _WorkerImageBackend.builds == 1
    assert result["discovery_failed"] == []
    # Its discovery descriptors are the ones describe produced in its image.
    [(_, owners, version, descriptors)] = stack.recorded["discovery"]
    assert (owners, version, [d["name"] for d in descriptors]) == (["acme"], "a1", ["sales.lookup"])
    assert _hosted_for(stack, "acme")
    assert stack.recorded["seats"] == [["acme"]]
    _install(stack, "globex")
    assert _hosted_for(stack, "globex")


def test_an_install_of_a_tenants_stored_app_bundle_on_shared_standard_workers_is_refused(stack, monkeypatch) -> None:
    _shared_standard_workers(monkeypatch)
    registry.publish_package(stack.redis, owner="acme", name="sales", bundle_version="a1",
                             artifact_bytes=_package("a1"), catalog=dict(_NO_CODE_CATALOG), source_fingerprint="src",
                             available_to=["acme", "globex"])
    with pytest.raises(deploy_models.BundleDeployError, match=_NOT_HOSTED):
        _install(stack, "globex", publisher="acme")
    assert registry.get_install(stack.redis, "globex", "sales") is None
    assert stack.fleet.notices == []


def test_a_tenants_hot_deploy_of_an_app_bundle_on_shared_standard_workers_is_refused(stack, monkeypatch,
                                                                                      tmp_path) -> None:
    """An app bundle loads on the standard workers, which here serve more than one tenant."""
    _shared_standard_workers(monkeypatch)
    monkeypatch.setenv("MOTET_ENABLE_HOT_DEPLOY", "true")
    (tmp_path / "manifest.yaml").write_text("format_version: '1'\ntype: app\nnamespace: sales\nname: sales\nversion: '0.1.0'\n")
    (tmp_path / "README.md").write_text("# sales\n")
    with pytest.raises(deploy_models.BundleDeployError, match=_NOT_HOSTED):
        deploy_mod.hot_deploy_bundle.__wrapped__(deploy_models.HotDeployBundleData(
            bundle_path=str(tmp_path), targeting=deploy_models.BundleTargeting(tenant_ids=["acme"]),
            publisher="acme"), _PLATFORM)
    _nothing_stored(stack)


def test_a_tenants_upload_of_an_app_bundle_on_shared_standard_workers_is_refused_before_lint(stack, monkeypatch) -> None:
    import zipfile

    _shared_standard_workers(monkeypatch)
    def _no_lint(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("linted a refused upload")

    monkeypatch.setattr(deploy_mod, "_collect_lint_errors", _no_lint)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("manifest.yaml", "format_version: '1'\ntype: app\nnamespace: sales\nname: sales\nversion: '0.1.0'\n")
        zf.writestr("README.md", "# sales\n")
    with pytest.raises(deploy_models.BundleDeployError, match=_NOT_HOSTED):
        deploy_mod.deploy_bundle_upload.__wrapped__(deploy_models.DeployBundleUploadData(
            zip_b64=base64.b64encode(buffer.getvalue()).decode(),
            targeting=deploy_models.BundleTargeting(tenant_ids=["acme"]), publisher="acme"), _PLATFORM)
    _nothing_stored(stack)


def test_a_platform_upload_of_a_hosted_bundle_that_names_no_tenant_is_a_shared_install(stack, monkeypatch) -> None:
    """Every tenant follows it and none gets a seat at publish: each tenant's seat is woken on first use."""
    import zipfile

    monkeypatch.setattr(deploy_mod, "_collect_lint_errors", lambda *_a, **_k: [])
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("manifest.yaml", "format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '0.1.0'\n")
        zf.writestr("commands/lookup.py", "from motet_sdk import motet\n\n@motet.command()\ndef lookup(data, motet):\n    return {}\n")
    result = deploy_mod.deploy_bundle_upload.__wrapped__(deploy_models.DeployBundleUploadData(
        zip_b64=base64.b64encode(buffer.getvalue()).decode()), _PLATFORM)
    assert result["deploy_status"] == "complete", result
    assert registry.get_install(stack.redis, "platform", "sales").shared
    # No requirements: its image is built like any other and holds the SDK alone.
    assert _WorkerImageBackend.builds == 1 and _WorkerImageBackend.requirements == b""
    for tenant in ("acme", "globex", "initech"):
        assert registry.get_install(stack.redis, tenant, "sales") is not None
        assert _hosted_for(stack, tenant)
    assert stack.recorded["seats"] == [[]]
    # Discovery is written from the catalog for the platform and every follower, no worker needed.
    [(_, owners, _, descriptors)] = stack.recorded["discovery"]
    assert owners == ["acme", "globex", "initech", "platform"]
    assert [d["name"] for d in descriptors] == ["sales.lookup"]
    assert result["discovery_failed"] == []


# --- a sleeping publisher: other work reads its packages from the record, never waking it ---


def _put_to_sleep(stack: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tenant: str) -> List[str]:
    """``tenant``'s Valkey answers ``ASLEEP`` to every read and write of its keys, as its gateway does a sleeping one.

    A stack whose tenant Valkeys sleep runs each tenant on its own seats: no worker serves every tenant.
    """
    reached: List[str] = []
    stack.fleet.workers.pop("worker-shared", None)

    def _guard(method: Any) -> Any:
        def _call(*args: Any, **kwargs: Any) -> Any:
            keys = [a for a in args if isinstance(a, (str, bytes))]
            keys += [k for a in args if isinstance(a, (list, tuple)) for k in a if isinstance(k, (str, bytes))]
            if any((k.decode() if isinstance(k, bytes) else k).startswith(f"{tenant}:") for k in keys):
                reached.append(method.__name__)
                raise ConnectionError(f"ASLEEP tenant '{tenant}''s Valkey is asleep")
            return method(*args, **kwargs)
        return _call

    for name in ("get", "mget", "set", "delete", "exists", "smembers", "sismember", "sadd", "srem", "scard",
                 "zrange", "zrevrange", "zadd", "zrem", "zscore", "hget", "hgetall", "hexists", "hset", "hmget", "incr"):
        if hasattr(stack.redis, name):
            monkeypatch.setattr(stack.redis, name, _guard(getattr(stack.redis, name)))
    return reached


def test_a_publish_reads_a_sleeping_publishers_packages_from_the_record(stack, monkeypatch) -> None:
    """The namespace and server id checks read every publisher's packages; a sleeping one is answered by the record."""
    _publish(stack, "g1", ["globex"], publisher="globex")
    reached = _put_to_sleep(stack, monkeypatch, "globex")
    assert registry.list_packages(stack.redis, "globex") == ["sales"]
    assert registry.list_versions(stack.redis, "globex", "sales") == ["g1"]
    assert registry.get_package(stack.redis, "globex", "sales", "g1").publisher == "globex"
    assert registry.get_package(stack.redis, "globex", "sales", "nope") is None
    reached.clear()
    result = _publish(stack, "v1", ["acme"])
    assert result["deploy_status"] == "complete" and result["installed_for"] == ["acme"]
    # globex's Valkey was asked (and answered ASLEEP) only for what the record then answered.
    assert set(reached) <= {"smembers", "zrange", "get"}, reached


def test_an_install_from_a_sleeping_publisher_reads_its_withdrawals_from_the_record(stack, monkeypatch) -> None:
    """Installing a vendor's package does not wake the vendor, and a version it withdrew stays refused.

    On the S3 artifact store: it keeps a package file's metadata in the vendor's Valkey too.
    """
    from tests.unit.core.artifacts.test_s3_artifact_store import FakeS3Client, _make_store

    files = _make_store(stack.redis, FakeS3Client())
    monkeypatch.setattr(registry, "_artifact_store", lambda store=None: files)
    _publish(stack, "g1", ["globex"], publisher="globex", available_to=["acme"])
    _publish(stack, "g2", ["globex"], publisher="globex", available_to=["acme"])
    registry.withdraw_package(stack.redis, publisher="globex", name="sales", bundle_version="g1", reason="GHSA-1")
    _put_to_sleep(stack, monkeypatch, "globex")
    assert registry.is_withdrawn(stack.redis, "globex", "sales", "g1")
    assert not registry.is_withdrawn(stack.redis, "globex", "sales", "g2")
    assert registry.withdrawn(stack.redis, "globex", "sales")["g1"]["reason"] == "GHSA-1"

    def install(version: str) -> Dict[str, Any]:
        return deploy_mod.install_bundle.__wrapped__(deploy_models.InstallBundleData(
            bundle_id="sales", bundle_version=version, tenant_ids=["acme"], publisher="globex"), _PLATFORM)

    with pytest.raises(deploy_models.BundleDeployError, match="GHSA-1"):
        install("g1")
    steps: List[Any] = []
    do_child = deploy_mod._do_child
    monkeypatch.setattr(deploy_mod, "_do_child", lambda motet, command, data: (
        steps.append(data), do_child(motet, command, data))[1])
    install("g2")
    # The publish it hands over to runs as acme's work alone.
    assert [(s.publisher, s.already_published) for s in steps] == [("globex", True)]
    assert registry.get_install(stack.redis, "acme", "sales").bundle_version == "g2"
    assert registry.fetch_package_bytes(stack.redis, "acme", "sales", "g2")


@pytest.mark.parametrize("wakes", [True, False])
def test_a_withdrawal_wakes_a_sleeping_tenant_to_remove_its_idle_copy(stack, monkeypatch, wakes: bool) -> None:
    """The copy's file goes with its record; a tenant that does not wake keeps both, and the answer says so.

    A sleeping tenant that runs the version is marked from the record and stays asleep.
    """
    from motet.core.distributed import tenant_valkey_sleep
    from tests.unit.core.artifacts.test_s3_artifact_store import FakeS3Client, _make_store

    files = _make_store(stack.redis, FakeS3Client())
    monkeypatch.setattr(registry, "_artifact_store", lambda store=None: files)
    _publish(stack, "g1", ["acme", "initech"], publisher="globex", available_to=["acme", "initech"])
    _publish(stack, "g2", ["acme"], publisher="globex", available_to=["acme", "initech"])
    copy = registry.get_package(stack.redis, "acme", "sales", "g1")
    objects = [k for k in files._transport.list_keys("") if copy.artifact_id in k]
    assert objects
    awake = {name: getattr(stack.redis, name) for name in dir(stack.redis) if name in (
        "get", "mget", "set", "delete", "exists", "smembers", "sismember", "sadd", "srem", "scard", "zrange", "zrevrange",
        "zadd", "zrem", "zscore", "hget", "hgetall", "hexists", "hset", "hmget", "incr")}
    _put_to_sleep(stack, monkeypatch, "acme")
    _put_to_sleep(stack, monkeypatch, "initech")
    woken: List[str] = []
    waking = tenant_valkey_sleep.waking

    @contextmanager
    def _waking(*tenants: Any) -> Any:
        woken.extend(tenants)
        with waking(*tenants):
            if wakes:
                for name, method in awake.items():
                    monkeypatch.setattr(stack.redis, name, method)
            yield

    monkeypatch.setattr(tenant_valkey_sleep, "waking", _waking)
    result = deploy_mod.withdraw_bundle.__wrapped__(deploy_models.WithdrawBundleData(
        bundle_id="sales", bundle_version="g1", publisher="globex", reason="GHSA-1"), _PLATFORM)
    assert woken == ["acme"] and result["running"] == ["initech"]
    left = [k for k in files._transport.list_keys("") if copy.artifact_id in k]
    held = registry.get_package(stack.redis, "acme", "sales", "g1")
    if wakes:
        assert (result["copies_removed"], result["copies_kept"]) == (["acme"], [])
        assert left == [] and held is None
    else:
        assert (result["copies_removed"], result["copies_kept"]) == ([], ["acme"])
        assert left == objects and held is not None


def test_a_withdrawal_stops_waking_tenants_when_its_time_is_up(stack, monkeypatch) -> None:
    """What it did not reach keeps its copy and is named; the publisher's version is withdrawn all the same."""
    _publish(stack, "g1", ["acme"], publisher="globex", available_to=["acme"])
    _publish(stack, "g2", ["acme"], publisher="globex", available_to=["acme"])
    monkeypatch.setattr(deploy_mod, "_IDLE_COPIES_SECONDS", 0.0)
    result = deploy_mod.withdraw_bundle.__wrapped__(deploy_models.WithdrawBundleData(
        bundle_id="sales", bundle_version="g1", publisher="globex"), _PLATFORM)
    assert (result["copies_removed"], result["copies_kept"]) == ([], ["acme"])
    assert registry.get_package(stack.redis, "acme", "sales", "g1") is not None
    assert registry.get_package(stack.redis, "globex", "sales", "g1") is None


def test_a_sleeping_publishers_namespace_still_refuses_another_publisher(stack, monkeypatch) -> None:
    """The record answers, it does not leave the sleeper out: a shared publish into its namespace is refused."""
    _publish(stack, "g1", ["globex"], publisher="globex")
    _put_to_sleep(stack, monkeypatch, "globex")
    with pytest.raises(deploy_models.BundleDeployError, match="namespace 'globex' belongs to 'globex'"):
        _publish(stack, "v1", [], catalog={**_NO_CODE_CATALOG, "namespace": "globex"})


def _mcp_catalog(min_size: str = "") -> Dict[str, Any]:
    """An mcp bundle's catalog, its server a pinned image, its minimum as publish records it."""
    return {"type": "mcp", "namespace": "sales", "mcp_servers": ["sales"], "resources": {"min_size": min_size},
            "server": {"exec_image": "reg/sales@sha256:" + "a" * 64, "command": "sales-mcp"}}


def test_an_install_chooses_its_seats_class_and_an_upgrade_keeps_it(stack, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import seat_settings

    monkeypatch.setattr(seat_settings, "plan_caps", lambda tenant, domain=None: seat_settings.PlanCaps())
    monkeypatch.setattr(deploy_mod, "_announce_seats_changed", lambda tenant, service_id: True)
    _publish(stack, "v1", ["acme"], catalog=_skills_catalog(size_class="small"))
    result = deploy_mod.install_bundle.__wrapped__(deploy_models.InstallBundleData(
        bundle_id="sales", bundle_version="v1", tenant_ids=["acme"], size_class="large"), _PLATFORM)
    assert result["seats"]["acme"]["size_class"] == "large"
    assert registry.get_install(stack.redis, "acme", "sales").seats == {"size_class": "large"}
    _publish(stack, "v2", ["acme"], catalog=_skills_catalog(size_class="small"))
    assert registry.get_install(stack.redis, "acme", "sales").seats == {"size_class": "large"}
    with pytest.raises(deploy_models.BundleDeployError, match="a skills bundle runs in small, medium, large"):
        deploy_mod.install_bundle.__wrapped__(deploy_models.InstallBundleData(
            bundle_id="sales", bundle_version="v2", tenant_ids=["acme"], size_class="xlarge"), _PLATFORM)
    monkeypatch.setattr(seat_settings, "plan_caps", lambda tenant, domain=None: seat_settings.PlanCaps("medium"))
    with pytest.raises(deploy_models.BundleDeployError, match="above 'medium', the largest your plan allows"):
        deploy_mod.install_bundle.__wrapped__(deploy_models.InstallBundleData(
            bundle_id="sales", bundle_version="v2", tenant_ids=["acme"], size_class="large"), _PLATFORM)


def test_the_settings_command_changes_an_mcp_servers_class_and_starts_its_instances_over(
        stack, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import seat_settings

    monkeypatch.setattr(seat_settings, "plan_caps", lambda tenant, domain=None: seat_settings.PlanCaps())
    released: List[str] = []
    monkeypatch.setattr(deploy_mod, "_announce_seats_changed",
                        lambda tenant, service_id: released.append(f"{tenant}/{service_id}") is None)
    # The version as publish leaves it (its listing is the seat's, not this test's).
    registry.publish_package(stack.redis, owner="platform", name="sales", bundle_version="v1", artifact_bytes=None,
                             catalog=_mcp_catalog("medium"), mode=registry.MODE_HOT, available_to=["acme"])
    registry.install_package(stack.redis, tenant_id="acme", publisher="platform", name="sales", bundle_version="v1")

    def _seats(size: str = "", count: Optional[int] = None) -> Dict[str, Any]:
        return deploy_mod.set_bundle_seats.__wrapped__(deploy_models.BundleSeatsData(
            bundle_id="sales", tenant_id="acme", size_class=size, count=count), _PLATFORM)

    out = _seats("large")
    assert (out["size_class"], out["instances_restarted"], released) == ("large", True, ["acme/sales"])
    assert _seats("large")["instances_restarted"] is False  # the same class: nothing starts over
    with pytest.raises(deploy_models.BundleDeployError, match="needs at least 'medium'"):
        _seats("small")
    with pytest.raises(deploy_models.BundleDeployError, match="only a tools bundle takes a seat count"):
        _seats("", 2)
    back = _seats("")  # the platform's choice: the version's minimum
    assert back["size_class"] == "medium" and registry.get_install(stack.redis, "acme", "sales").seats == {}
    assert len(released) == 2


def test_a_tools_packages_class_or_count_change_restarts_its_bundle_seats(stack, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import seat_settings

    monkeypatch.setattr(seat_settings, "plan_caps", lambda tenant, domain=None: seat_settings.PlanCaps())
    restarted: List[tuple] = []
    monkeypatch.setattr(deploy_mod, "_restart_bundle_seats",
                        lambda tenant, bundle_id, *, was, now: restarted.append((tenant, bundle_id, was, now)) is None)
    registry.publish_package(stack.redis, owner="platform", name="sales", bundle_version="v1", artifact_bytes=None,
                             catalog={"type": "tools", "namespace": "sales", "resources": {"min_size": "", "max_seats": 4}},
                             mode=registry.MODE_HOT, available_to=["acme"])
    registry.install_package(stack.redis, tenant_id="acme", publisher="platform", name="sales", bundle_version="v1")

    def _seats(size: str = "", count: Optional[int] = None) -> Dict[str, Any]:
        # The command's choice is the whole choice: the class and the count together.
        return deploy_mod.set_bundle_seats.__wrapped__(deploy_models.BundleSeatsData(
            bundle_id="sales", tenant_id="acme", size_class=size, count=count), _PLATFORM)

    out = _seats("large")
    assert (out["size_class"], out["count"], out["instances_restarted"]) == ("large", 1, True)
    out = _seats("large", 2)
    assert (out["size_class"], out["count"], out["instances_restarted"]) == ("large", 2, True)
    assert _seats("large", 2)["instances_restarted"] is False  # the same class and count: nothing starts over
    assert restarted == [("acme", "sales", "mediumx1", "largex1"), ("acme", "sales", "largex1", "largex2")]


def test_a_seat_choice_past_the_seat_budget_is_refused_and_one_that_lowers_it_is_not(
    stack, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from motet.core.bundles import seat_settings

    monkeypatch.setattr(seat_settings, "plan_caps", lambda tenant, domain=None: seat_settings.PlanCaps())
    monkeypatch.setattr(deploy_mod, "_restart_bundle_seats", lambda tenant, bundle_id, *, was, now: True)
    # Fixed today: 2 GiB worker, 2 media, 1 broker, 0.25 Valkey, and the package's first seat (1).
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.get_tenant_domain",
                        lambda tid: SimpleNamespace(tenant_id=tid, tier="standard", seat_budget_gib=8))
    registry.publish_package(stack.redis, owner="platform", name="sales", bundle_version="v1", artifact_bytes=None,
                             catalog={"type": "tools", "namespace": "sales", "resources": {"min_size": "", "max_seats": 4}},
                             mode=registry.MODE_HOT, available_to=["acme"])
    registry.install_package(stack.redis, tenant_id="acme", publisher="platform", name="sales", bundle_version="v1")

    def _seats(size: str = "", count: Optional[int] = None) -> Dict[str, Any]:
        return deploy_mod.set_bundle_seats.__wrapped__(deploy_models.BundleSeatsData(
            bundle_id="sales", tenant_id="acme", size_class=size, count=count), _PLATFORM)

    with pytest.raises(deploy_models.BundleDeployError, match="would hold 9.5 GiB of its 8 GiB seat budget"):
        _seats("large", 2)
    assert _seats("medium", 1)["count"] == 1


def test_a_settings_change_restarts_running_bundle_seats_and_retires_the_surplus_of_released_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """dev-ovh 2026-11-08: a seat discarded and not started again left the next command waiting on its stream."""
    from motet.core.distributed.seats import tenant as tenant_mod
    from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
    from motet.core.distributed.seats.tenant import bundle_seat_ids

    seats = SeatRegistry(MemorySeatStore())
    set_seat_registry(seats)
    ensured: List[tuple] = []
    trimmed: List[str] = []
    answer: Dict[str, Any] = {"start": {"success": True, "reminted": "class_changed"}, "seats": ["one"], "retired": []}
    monkeypatch.setattr(tenant_mod, "ensure_bundle_seat", lambda **kw: ensured.append(
        (kw["tenant_id"], kw["bundle_id"], kw["requested_by"])) or answer)
    monkeypatch.setattr(tenant_mod, "retire_surplus_bundle_seats", lambda **kw: trimmed.append(kw["tenant_id"]) or [])
    first, second = bundle_seat_ids("acme", "sales", 2)
    try:
        assert deploy_mod._restart_bundle_seats("acme", "sales", was="mediumx1", now="largex1") is False  # no seat yet
        assert trimmed == ["acme"] and ensured == []
        # Only the second seat runs: the package still has a seat taking work, so all of them are restarted.
        seats.record_start(second, role="bundle", tenant_id="acme", host_id="h1", size_class="medium",
                           fields={"bundle_id": "sales"})
        assert deploy_mod._restart_bundle_seats("acme", "sales", was="mediumx2", now="largex2") is True
        seats.record_release(second, "hibernated", snapshot_id="bundle-x-1")
        assert deploy_mod._restart_bundle_seats("acme", "sales", was="largex2", now="largex1") is False  # its next start
        # A count change that started an extra (no re-mint) still says the seats changed.
        seats.record_start(first, role="bundle", tenant_id="acme", host_id="h1", size_class="large",
                           fields={"bundle_id": "sales"})
        answer.update(start={"success": True, "note": "already_running"}, seats=[first, second])
        assert deploy_mod._restart_bundle_seats("acme", "sales", was="largex1", now="largex2") is True
    finally:
        set_seat_registry(None)
    assert ensured == [("acme", "sales", "seat_settings_change")] * 2
    assert trimmed == ["acme", "acme"]
