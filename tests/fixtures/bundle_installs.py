"""
Motet - Bundle Install Fixtures

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    Puts a bundle into the bundle registries for a test: a package version
    in the platform's registry and an install for each tenant named, or a
    shared install for the platform when none is; each tenant named is
    filed in the tenant index, as every real tenant is (passes over install
    owners visit only tenants). ``MemoryPackageStore``
    stands in for the artifact store. ``SimulatedFleet`` stands in for the
    workers: on each notice the deployer sends, every live worker that
    reads a bumped registry converges on its installs and writes its
    report, as ``sync_installs`` does.

Dependencies:
    - motet.core.bundles.bundle_registry, registry_views: the registries
    - tests.fixtures.memory_redis: MemoryRedis, which the tests pass in

Usage:
    from tests.fixtures.bundle_installs import MemoryPackageStore, SimulatedFleet, install_bundle

    install_bundle(redis, "sales", "v1", catalog=hosted_catalog, hosted=True)          # shared
    install_bundle(redis, "sales", "v1", tenants=["acme"], artifact_bytes=tar_gz, store=store)

    fleet = SimulatedFleet(redis, {"core_acme_1": "acme", "worker-shared": None})
    monkeypatch.setattr(deploy_mod, "_notify", fleet.notify)
    monkeypatch.setattr(bundle_converge, "_notify", fleet.notify)  # _converge's notice
    ...  # publish; then fleet.loads() == [("core_acme_1", "v1", "acme"), ...]

Notes:
    - Without ``artifact_bytes`` the package is a hot one: a record and no bytes.
    - ``hosted=True`` makes the catalog a ``tools`` bundle's (in its own
      namespace unless the catalog names one), which is what routing and
      the bundle seat read.
    - A fleet worker named in ``bundle_of`` is that bundle's worker and
      holds only it; a standard worker reports a hosted bundle as failed
      when the catalog holds no descriptors for the version.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles import registry_views as views
from motet.core.distributed.tenant_keys import product_key


class MemoryPackageStore:
    """Package bytes by (tenant, artifact id), as the artifact store keeps them."""

    def __init__(self) -> None:
        self.objects: Dict[Tuple[str, str], bytes] = {}
        self.kinds: Dict[str, str] = {}
        self.count = 0

    def put(self, payload: Any, tenant_id: Optional[str] = None, kind: str = "", **_kwargs: Any) -> str:
        assert tenant_id, "a package is stored under its owner"
        self.count += 1
        artifact_id = f"art-{self.count}"
        self.objects[(tenant_id, artifact_id)] = bytes(payload)
        self.kinds[artifact_id] = str(getattr(kind, "value", kind))
        return artifact_id

    def get(self, artifact_id: str, tenant_id: Optional[str] = None, **_kwargs: Any) -> Optional[bytes]:
        return self.objects.get((tenant_id or "", artifact_id))

    def delete(self, artifact_id: str, tenant_id: Optional[str] = None, **_kwargs: Any) -> bool:
        return self.objects.pop((tenant_id or "", artifact_id), None) is not None


def install_bundle(
    redis_client: Any,
    name: str,
    bundle_version: str,
    *,
    catalog: Optional[Dict[str, Any]] = None,
    tenants: Iterable[str] = (),
    targeting: Optional[Dict[str, Any]] = None,
    artifact_bytes: Optional[bytes] = None,
    source_fingerprint: str = "",
    hosted: bool = False,
    store: Any = None,
) -> List[str]:
    """Publish ``name`` at ``bundle_version`` for the platform and install it; returns the owners.

    Writes each owner's name index afterwards, as the platform's deploy does before it notifies.
    """
    from motet.core.bundles import bundle_names

    mode = registry.MODE_ARTIFACT if artifact_bytes else registry.MODE_HOT
    catalog = dict(catalog or {})
    if hosted:
        catalog.setdefault("type", "tools")
        catalog.setdefault("namespace", name)
    registry.publish_package(
        redis_client, owner="platform", name=name, bundle_version=bundle_version, artifact_bytes=artifact_bytes,
        catalog=catalog, source_fingerprint=source_fingerprint, mode=mode, store=store,
    )
    named = [str(t) for t in tenants]
    owners = named or ["platform"]
    if named:
        redis_client.sadd(product_key("tenant:index"), *named)
    for owner in owners:
        registry.install_package(
            redis_client, tenant_id=owner, publisher="platform", name=name, bundle_version=bundle_version,
            targeting=targeting, shared=not named, store=store,
        )
    bundle_names.publish_indexes(redis_client, owners)
    bundle_names.invalidate()
    return owners


class SimulatedFleet:
    """The workers of a test stack, converging on each notice as ``sync_installs`` does.

    ``workers`` maps a worker id to the tenant it serves, or None for a
    worker that serves every tenant. ``synced`` records what each sync
    changed: ``(worker, bundle, version, owner)`` for a load and
    ``(worker, bundle, None, owner)`` for an unload. ``fail`` names workers
    whose loads fail; ``commands`` the command names a bundle registers.
    """

    def __init__(
        self,
        redis_client: Any,
        workers: Dict[str, Optional[str]],
        *,
        bundle_of: Optional[Dict[str, str]] = None,
        commands: Optional[Dict[str, List[str]]] = None,
    ) -> None:
        self.redis = redis_client
        self.workers: Dict[str, Optional[str]] = dict(workers)
        self.bundle_of: Dict[str, str] = dict(bundle_of or {})
        self.commands: Dict[str, List[str]] = dict(commands or {})
        self.fail: set = set()
        self.held: Dict[str, Dict[str, str]] = {worker: {} for worker in workers}
        self.synced: List[Tuple[str, str, Optional[str], str]] = []
        self.notices: List[Tuple[str, List[str]]] = []

    def owner_of(self, worker: str) -> str:
        return registry.normalize_owner(self.workers.get(worker))

    def reads(self, worker: str) -> List[str]:
        tenant = self.workers.get(worker)
        if tenant:
            return [registry.normalize_owner(tenant)]
        return views.read_owners(self.redis)

    def loads(self) -> List[Tuple[str, Optional[str], str]]:
        """(worker, version, owner) for each load recorded, in order."""
        return [(w, v, o) for w, _b, v, o in self.synced if v is not None]

    def notify(self, redis_client: Any, owners: List[str], *, bundle_id: str, reason: str) -> Dict[str, str]:
        """What the deployer's ``_notify`` does, with the workers' syncs run in place of the event bus."""
        generations = {o: registry.bump_generation(redis_client, o)
                       for o in dict.fromkeys(registry.normalize_owner(o) for o in owners)}
        self.notices.append((reason, list(generations)))
        for worker in list(self.workers):
            if any(owner in self.reads(worker) for owner in generations):
                self.sync(worker)
        return generations

    def _names(self, bundle_id: str) -> List[str]:
        return self.commands.get(bundle_id, [f"{bundle_id}.lookup"])

    def sync(self, worker: str) -> Dict[str, Any]:
        """One worker's sync: its installs against what it holds, then its report."""
        from motet.core.bundles.bundle_catalog import _get_catalog
        from motet.core.bundles.hosting import HOSTED_DESCRIPTORS_KEY, catalog_is_hosted

        tenant = self.workers.get(worker)
        own_bundle = self.bundle_of.get(worker)
        # The worker reads the registries its process reads: its tenant's alone, or every one.
        saved = views.process_owner
        views.process_owner = lambda: registry.normalize_owner(tenant) if tenant else None  # type: ignore[assignment]
        try:
            entries = views.entries(self.redis)
        finally:
            views.process_owner = saved  # type: ignore[assignment]
        wanted = {e["bundle_id"]: e for e in entries if not own_bundle or e["bundle_id"] == own_bundle}
        held = self.held[worker]
        for bundle_id in sorted(set(held) - set(wanted)):
            self.synced.append((worker, bundle_id, None, self.owner_of(worker)))
            held.pop(bundle_id)
        report: Dict[str, Any] = {}
        for bundle_id, entry in sorted(wanted.items()):
            version, owner = str(entry["bundle_version"]), str(entry["owner"])
            hosted = catalog_is_hosted(_get_catalog(self.redis, bundle_id, owner=owner))
            line: Dict[str, Any] = {"bundle_version": version, "load_status": "loaded",
                                    "registered_commands": self._names(bundle_id), "registered_tools": []}
            if worker in self.fail:
                line.update(load_status="failed", registered_commands=[], error="down")
            elif hosted and not own_bundle:
                catalog = _get_catalog(self.redis, bundle_id, owner=owner) or {}
                if catalog.get(HOSTED_DESCRIPTORS_KEY) is None or str(catalog.get("bundle_version")) != version:
                    line.update(load_status="failed", registered_commands=[], error="no descriptors in its catalog")
            if line["load_status"] == "loaded":
                if held.get(bundle_id) != version:
                    self.synced.append((worker, bundle_id, version, owner))
                    held[bundle_id] = version
            report[bundle_id] = line
        registry.write_report(self.redis, self.owner_of(worker), worker, {
            "worker_id": worker, "owner": self.owner_of(worker),
            "generations": {o: registry.generation(self.redis, o) for o in self.reads(worker)},
            "bundles": report,
        })
        return report
