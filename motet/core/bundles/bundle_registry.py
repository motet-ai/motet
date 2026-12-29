"""
Motet - Bundle Registry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Each owner has a bundle registry in its own keyspace: a product tenant,
    or the platform (``platform``). A registry holds package versions,
    installs and history.

    - A **package version** is a bundle at one content version: its record
      (names, the content catalog with its image pins, where it came from)
      in Valkey and its bytes in the artifact store under the owner's
      tenant and key. It does not change once published, except that the
      deployer completes its catalog from the first workers that load it.
    - An **install** names the version of a bundle the owner runs, and
      which of its workers load it.
    - Installing a package another owner published copies the version into
      the installing owner's registry, so a tenant's workers read one
      keyspace and decrypt with their own key.

    - A **generation** per owner changes whenever the owner's installs
      change. A worker converges on it and writes one **report** row: the
      generation it reached and what it holds from this registry.

    A package's identity is (publisher, name, version). The publisher is
    the owner whose registry the version was published into: the platform,
    or a tenant (its own code, or a vendor's bundle other tenants install).
    Two publishers may each have a ``sales``; a tenant holds one install
    per name, so installing a second publisher's ``sales`` while one is
    installed is refused. ``available_to`` on a version names the tenants
    that may install it (empty is every tenant; the publisher always may).

    The platform keeps an index of installs by bundle (tenant to version,
    and tenant to publisher), which is how an undeploy, a rollback or a
    withdrawal finds the tenants that run one, and a set of the publishers.
    A **withdrawal** removes a version from its publisher's registry and
    records it under ``withdrawn:{name}`` there, so it is not published or
    installed again; the tenants that run it keep their copy and their
    install is marked ``withdrawn`` until they change it.

Dependencies:
    - motet.core.bundles.bundle_record: the record (Postgres) and its write transaction
    - motet.core.bundles.bundle_projection: the owner's projection into Valkey after a write
    - motet.core.artifacts: the artifact store that holds package bytes
    - motet.core.distributed.tenant_keys: the owner's key prefix, product keys
    - motet.core.tools.portal_http: a leased seat's package fetch, on the pooled
      client its vault resolves use
    - motet.core.workers.concurrency_primitives: WorkerLock over the served-package cache
    - pydantic: the record models

Usage:
    from motet.core.bundles import bundle_registry as registry

    record = registry.publish_package(
        redis, owner="platform", name="sales", bundle_version=tree_sha,
        artifact_bytes=tar_gz, manifest_version="1.2.0", catalog=catalog,
    )
    registry.install_package(
        redis, tenant_id="acme", publisher="platform", name="sales",
        bundle_version=tree_sha, installed_by="motet-admin",
    )
    registry.get_install(redis, "acme", "sales").bundle_version
    registry.fetch_package_bytes(redis, "acme", "sales", tree_sha)
    registry.prefetch_seat_packages(redis, [("acme", "sales", tree_sha), ("acme", "crm", crm_sha)])
    record, data = registry.served_package(redis, "acme", "sales", tree_sha)   # the API's seat route
    registry.publishers(redis)                     # ["platform", "acme", ...]
    registry.withdraw_package(redis, publisher="platform", name="sales",
                              bundle_version=tree_sha, reason="CVE", by="ops")
    registry.get_image(redis, "platform", content_key)   # a reusable pin, or None

Notes:
    - ``install_package`` publishes ``core.bundle_installed`` (bundle, version,
      publisher, install / upgrade / reinstall) on the tenant's event channel.
    - The record is Postgres (``bundle_record``); a write function runs as
      one transaction on one owner and then projects that owner into Valkey
      (``bundle_projection``). Read functions read Valkey, the keys
      ``{owner}:bundle_registry:...``, so every process reads alike. The
      generation, the shared generation and ``shared_seen``, and the
      workers' reports are Valkey only.
    - Another tenant's or the platform's work reads a publisher's package
      versions (``get_package``, ``list_versions``, ``list_packages``) and
      its withdrawals (``withdrawn``, ``is_withdrawn``) from
      the record while that publisher's Valkey sleeps, so a publish's
      namespace check, a listing or the gallery never wakes it.
    - ``installs_for`` leaves out an owner whose Valkey sleeps, unless the
      caller names it in ``required``: then the read answers ``ASLEEP``
      (raised), so the owner's own projections are never written from a
      read that left its installs out.
    - The Valkey gateway gives a seat read access to its tenant's registry
      and write access to its own report row (``loaded:{seat}``) alone.
    - A leased seat holds no object storage credentials: it fetches a
      package from the platform API with its lease
      (``GET /api/v1/deploy/{bundle}/package``) over the portal's pooled
      client, so a claim's fetches reuse the connection its tenant key
      resolve opened. Other processes read the artifact store.
    - ``prefetch_seat_packages`` fetches a set of packages at once on that
      client, largest first (a claim's sync loads every bundle its tenant
      runs); what it leaves out is fetched again one at a time by the load.
    - ``served_package`` is the API side of that fetch: it reads the record
      every time and keeps the checked bytes it served in memory for a
      while, keyed by the record's SHA-256.
    - A package that is stored but does not decrypt raises
      ``RecordUnreadable`` from ``fetch_package_bytes`` (the API answers the
      seat 500, which the seat raises as ``BundleRegistryError``); ``None``
      means the record or its bytes are absent.
    - A worker checks the bytes it fetched against ``artifact_sha256`` in
      the package record, which it cannot write, before it unpacks them.
    - A package version is kept while an install or one of the last
      ``MOTET_BUNDLE_ARTIFACT_RETENTION`` history entries names it.
    - A hot install (a local path, for development) has a record and no
      bytes.
    - The **image index** (``image:{content key}``) records each hosted
      bundle image a publisher built: its pin, build record and latest
      audit. A publish whose content key is there reuses the pin instead
      of building; the scheduled re-audit writes ``audit`` on the entry.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, TypeVar

import structlog
from pydantic import BaseModel, Field

from motet.core.bundles.bundle_record import NAME_DECLINED, BundleTx, get_bundle_record
from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, normalize_tenant_id, product_key, tenant_key
from motet.core.utils.env import env_int
from motet.core.utils.redis_decode import redis_text
from motet.core.workers.concurrency_primitives import WorkerLock

logger = structlog.get_logger(__name__)
_T = TypeVar("_T")

FAMILY = "bundle_registry:"
PACKAGE_CONTENT_TYPE = "application/gzip"
PACKAGE_KIND = "bundle_package"
MODE_ARTIFACT = "artifact"
MODE_HOT = "hot"
INSTALL_INDEX = "bundle_installs:"
INSTALL_INDEX_TENANTS = "bundle_installs:_tenants"
INSTALL_INDEX_PUBLISHER = ":publisher"
PUBLISHERS_INDEX = "bundle_publishers"
IMAGE_OWNERS_INDEX = "bundle_image_owners"
AVAILABLE_TO_ALL = "*"
STATUS_WITHDRAWN = "withdrawn"
# Package fetches a claim keeps in flight at once (prefetch_seat_packages).
PACKAGE_PREFETCH_CONCURRENCY = 6
# What the API keeps of the packages it served seats lately (served_package).
SERVED_PACKAGE_CACHE_BYTES = 64 * 1024 * 1024
SERVED_PACKAGE_CACHE_SECONDS = 900.0


class BundleRegistryError(RuntimeError):
    """A registry read or write that cannot be carried out; ``details`` says what was asked."""

    def __init__(self, message: str, *, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.details = details or {}


class PackageRecord(BaseModel):
    """A bundle at one content version, in one owner's registry."""

    name: str = Field(..., description="Bundle name (the manifest's name)")
    bundle_version: str = Field(..., description="Content version: the git tree SHA or the upload's SHA-256")
    manifest_version: str = Field(default="", description="The manifest's version, e.g. '1.2.0'")
    publisher: str = Field(..., description="The owner that published this version")
    mode: str = Field(default=MODE_ARTIFACT, description="'artifact', or 'hot' for a local path with no stored bytes")
    artifact_id: str = Field(default="", description="The artifact that holds the bytes in this owner's store")
    artifact_sha256: str = Field(default="", description="SHA-256 of the package bytes")
    artifact_bytes: int = Field(default=0, description="Size of the package in bytes")
    bundle_ref: str = Field(default="", description="The resolved git commit, when published from git")
    source_fingerprint: str = Field(default="", description="What the publisher published from")
    catalog: Dict[str, Any] = Field(default_factory=dict, description="The content catalog, with the image pins")
    published_at: float = Field(default=0.0, description="When the publisher published it (Unix time)")
    published_by: str = Field(default="", description="The principal that published it")
    available_to: List[str] = Field(default_factory=list, description="Tenants that may install it; empty means every tenant")

    def available_for(self, tenant_id: str) -> bool:
        """Whether ``tenant_id`` may install this version: named, or no tenant named, or the publisher itself."""
        tenant = normalize_owner(tenant_id)
        return not self.available_to or tenant in self.available_to or tenant == self.publisher


class InstallRecord(BaseModel):
    """The version of a bundle an owner runs."""

    name: str = Field(..., description="Bundle name")
    bundle_version: str = Field(..., description="The content version that runs")
    manifest_version: str = Field(default="", description="The manifest's version of it")
    publisher: str = Field(..., description="The owner whose package this is")
    mode: str = Field(default=MODE_ARTIFACT, description="'artifact' or 'hot'")
    shared: bool = Field(default=False, description="A platform install every tenant sees on workers that serve several")
    targeting: Dict[str, Any] = Field(default_factory=dict, description="worker_ids, project_ids")
    follow: str = Field(default="pin", description="'pin' keeps the version; 'latest' takes the publisher's newest")
    instance: Dict[str, str] = Field(
        default_factory=dict,
        description="An mcp package's instance scope this owner chose (visibility, lifecycle_duration), never wider "
                    "than the package declares; empty runs it as the package declares")
    tools_off: List[str] = Field(default_factory=list, description="An mcp package's tools this owner's review "
                                                                   "turned off")
    trust_changes: bool = Field(
        default=False,
        description="An mcp server this owner trusts to change its tools while it runs: what the running server "
                    "lists is offered without a review (the tools turned off stay off); false holds it to its review")
    questions_off: bool = Field(
        default=False,
        description="An mcp server this owner does not let ask people questions while one of its tools runs: its "
                    "questions are declined for them; false lets it ask the person whose call it is")
    schedules_project: str = Field(default="", description="The project an app package's declared schedules run "
                                   "in for this owner; default when empty")
    schedule_overrides: Dict[str, Dict[str, Any]] = Field(
        default_factory=dict,
        description="This owner's changes to an app package's declared schedules, by name: cron or "
                    "interval_seconds, timezone, paused; kept across upgrades")
    seats: Dict[str, Any] = Field(
        default_factory=dict,
        description="This owner's seat choice for the package: size_class (at or above the version's min_size) and, "
                    "for a tools package, count (up to its max_seats); empty is the platform's choice")
    status: str = Field(default="", description="The last deploy's status")
    deploy_job_id: str = Field(default="", description="The command that wrote this install")
    installed_at: float = Field(default=0.0, description="When it was written (Unix time)")
    installed_by: str = Field(default="", description="The principal that asked")


def normalize_owner(owner: Optional[str]) -> str:
    """The owner's tenant id, lower case; the platform for none."""
    return normalize_tenant_id(owner) or PLATFORM_TENANT_ID


def _name(name: str) -> str:
    value = str(name or "").strip()
    if not value or ":" in value:
        raise BundleRegistryError(f"not a bundle name: {name!r}", details={"name": name})
    return value


def registry_key(owner: Optional[str], suffix: str) -> str:
    """``{owner}:bundle_registry:{suffix}``."""
    return tenant_key(normalize_owner(owner), f"{FAMILY}{suffix}")


def package_key(owner: Optional[str], name: str, bundle_version: str) -> str:
    return registry_key(owner, f"pkg:{_name(name)}:{bundle_version}")


def versions_key(owner: Optional[str], name: str) -> str:
    return registry_key(owner, f"versions:{_name(name)}")


def packages_key(owner: Optional[str]) -> str:
    return registry_key(owner, "packages")


def install_key(owner: Optional[str], name: str) -> str:
    return registry_key(owner, f"install:{_name(name)}")


def installs_key(owner: Optional[str]) -> str:
    return registry_key(owner, "installs")


def history_key(owner: Optional[str], name: str) -> str:
    return registry_key(owner, f"history:{_name(name)}")


def generation_key(owner: Optional[str]) -> str:
    """A counter the deployer bumps whenever ``owner``'s installs change; workers converge on it."""
    return registry_key(owner, "gen")


def report_key(owner: Optional[str], worker_id: str) -> str:
    """What one worker loaded from ``owner``'s registry: the one row of it a seat writes."""
    return registry_key(owner, f"loaded:{str(worker_id or '').strip()}")


def install_index_key(name: str) -> str:
    """The platform's index of a bundle's installs: a hash of tenant to content version."""
    return product_key(f"{INSTALL_INDEX}{_name(name)}")


def install_publisher_index_key(name: str) -> str:
    """The platform's index of whose package each tenant runs under a name: a hash of tenant to publisher."""
    return product_key(f"{INSTALL_INDEX}{_name(name)}{INSTALL_INDEX_PUBLISHER}")


def image_key(owner: Optional[str], content_key: str) -> str:
    """A hosted bundle image ``owner`` published, by content key: its pin, build record and last audit."""
    return registry_key(owner, f"image:{str(content_key or '').strip()}")


def images_key(owner: Optional[str]) -> str:
    """The content keys of ``owner``'s image index (a set), for the scheduled re-audit."""
    return registry_key(owner, "images")


def withdrawn_key(publisher: Optional[str], name: str) -> str:
    """The versions of ``name`` withdrawn from ``publisher``'s registry: a hash of version to the record."""
    return registry_key(publisher, f"withdrawn:{_name(name)}")


def _load(raw: Any) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    try:
        loaded = json.loads(redis_text(raw))
    except ValueError:
        return None
    return loaded if isinstance(loaded, dict) else None


def _artifact_store(store: Any = None) -> Any:
    if store is not None:
        return store
    from motet.core.artifacts import get_artifact_store

    return get_artifact_store()


def retention() -> int:
    """How many past versions of a bundle an owner keeps beside the installed one."""
    return max(env_int("MOTET_BUNDLE_ARTIFACT_RETENTION", 5), 1)


# --- writes: one record transaction per owner, then its projection ---


def _write(redis_client: Any, owner: Optional[str], fn: Callable[[BundleTx], _T]) -> _T:
    """Run ``fn(tx)`` as one transaction on ``owner``'s record, then project the owner into Valkey.

    The record is the truth. An owner whose Valkey sleeps (and whose work
    this is not) is not woken for the projection: it is skipped
    (``project_owner``) and the catalog pass projects the owner on its first
    pass after the wake, since its revision is behind.
    """
    from motet.core.bundles.bundle_projection import project_owner

    tenant = normalize_owner(owner)
    revision, state, result = get_bundle_record().write(tenant, fn)
    project_owner(redis_client, tenant, revision, state)
    written: _T = result
    return written


def _tx_package(tx: BundleTx, owner: str, name: str, bundle_version: str) -> Optional[PackageRecord]:
    found = tx.get_package(owner, name, bundle_version)
    return PackageRecord(**found) if found else None


def _tx_install(tx: BundleTx, owner: str, name: str) -> Optional[InstallRecord]:
    found = tx.get_install(owner, name)
    return InstallRecord(**found) if found else None


def _tx_put_package(tx: BundleTx, record: PackageRecord) -> None:
    tx.put_package(record.name, record.bundle_version, record.model_dump(), record.published_at or time.time())


# --- package versions ---


def _asleep_owner(owner: Optional[str], exc: BaseException) -> bool:
    """Whether ``exc`` says ``owner``'s Valkey sleeps, so the record answers the read instead (logged at info).

    A publisher's package versions are what it offers other tenants: a
    publish, a listing or the gallery reads them as the platform's or
    another tenant's work, which never wakes the publisher. While its Valkey
    sleeps the record answers instead, the system of record the projection
    is built from.
    """
    from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

    if not is_asleep_error(exc):
        return False
    logger.info("bundle_registry_packages_read_from_record", owner=normalize_owner(owner),
                reason="tenant_valkey_asleep")
    return True


def _record_packages(owner: Optional[str]) -> Dict[Tuple[str, str], Tuple[Dict[str, Any], float]]:
    return get_bundle_record().packages(normalize_owner(owner))


def _record_withdrawn(owner: Optional[str], name: str) -> Dict[str, Dict[str, Any]]:
    _revision, state = get_bundle_record().snapshot(normalize_owner(owner))
    return {version: dict(entry) for version, entry in (state.withdrawn.get(_name(name)) or {}).items()}


def get_package(redis_client: Any, owner: Optional[str], name: str, bundle_version: str) -> Optional[PackageRecord]:
    """The package version in ``owner``'s registry, or None (from the record while ``owner``'s Valkey sleeps)."""
    try:
        loaded = _load(redis_client.get(package_key(owner, name, bundle_version)))
    except Exception as exc:
        if not _asleep_owner(owner, exc):
            raise
        loaded = dict((_record_packages(owner).get((_name(name), str(bundle_version))) or ({}, 0.0))[0])
    return PackageRecord(**loaded) if loaded else None


def list_versions(redis_client: Any, owner: Optional[str], name: str) -> List[str]:
    """The content versions of ``name`` in ``owner``'s registry, oldest first (from the record while it sleeps)."""
    try:
        return [redis_text(v) for v in (redis_client.zrange(versions_key(owner, name), 0, -1) or [])]
    except Exception as exc:
        if not _asleep_owner(owner, exc):
            raise
        found = [(at, version) for (n, version), (_r, at) in _record_packages(owner).items() if n == _name(name)]
        return [version for _at, version in sorted(found)]


def list_packages(redis_client: Any, owner: Optional[str]) -> List[str]:
    """The names of the bundles ``owner``'s registry holds package versions of (from the record while it sleeps)."""
    try:
        return sorted(redis_text(n) for n in (redis_client.smembers(packages_key(owner)) or set()))
    except Exception as exc:
        if not _asleep_owner(owner, exc):
            raise
        return sorted({n for n, _v in _record_packages(owner)})


def latest_version(redis_client: Any, owner: Optional[str], name: str) -> Optional[str]:
    """The newest published version of ``name`` in ``owner``'s registry, or None."""
    versions = list_versions(redis_client, owner, name)
    return versions[-1] if versions else None


def _store_principal(owner: str) -> str:
    """Who a package is stored as: the owner's service principal, which no user's request carries."""
    return f"service:{owner}"


def _put_bytes(owner: str, name: str, bundle_version: str, artifact_bytes: bytes, store: Any) -> str:
    artifact_id: str = _artifact_store(store).put(
        bytes(artifact_bytes),
        content_type=PACKAGE_CONTENT_TYPE,
        kind=PACKAGE_KIND,
        metadata={"bundle": name, "bundle_version": bundle_version},
        tenant_id=owner,
        # Under the owner's service principal: a user's listing and download do not reach it.
        principal_id=_store_principal(owner),
    )
    return artifact_id


def publish_package(
    redis_client: Any,
    *,
    owner: Optional[str],
    name: str,
    bundle_version: str,
    artifact_bytes: Optional[bytes],
    manifest_version: str = "",
    bundle_ref: str = "",
    source_fingerprint: str = "",
    catalog: Optional[Dict[str, Any]] = None,
    published_by: str = "",
    mode: str = MODE_ARTIFACT,
    available_to: Optional[Iterable[str]] = None,
    store: Any = None,
) -> PackageRecord:
    """Write a package version into its publisher's registry.

    Publishing the same version again keeps the stored bytes when they are
    the same and replaces the record, so a republish after a failed deploy
    does not pile up copies. ``available_to`` names the tenants that may
    install the version; the tenants an earlier publish of the same
    version named stay, and an empty list or ``"*"`` opens it to every
    tenant. A version the publisher withdrew is refused.
    """
    publisher = normalize_owner(owner)
    asked = [str(t or "").strip() for t in (available_to or []) if str(t or "").strip()]
    named = [normalize_owner(t) for t in asked if t != AVAILABLE_TO_ALL]

    def _publish(tx: BundleTx) -> PackageRecord:
        withdrawals = tx.withdrawn(publisher, name)
        if bundle_version in withdrawals:
            raise BundleRegistryError(
                f"{publisher!r} withdrew {name!r} at {bundle_version!r}; it cannot be published again",
                details={"owner": publisher, "bundle": name, "bundle_version": bundle_version,
                         **withdrawals[bundle_version]},
            )
        existing = _tx_package(tx, publisher, name, bundle_version)
        if available_to is None and existing is not None:
            allowed = list(existing.available_to)
        elif AVAILABLE_TO_ALL in asked or not named or (
            existing is not None and not existing.available_to and existing.artifact_id
        ):
            allowed = []
        else:
            allowed = sorted({*(existing.available_to if existing is not None else []), *named})
        record = PackageRecord(
            name=_name(name), bundle_version=bundle_version, manifest_version=manifest_version or "",
            publisher=publisher, mode=mode, bundle_ref=bundle_ref or "", source_fingerprint=source_fingerprint or "",
            catalog=dict(catalog or {}), published_at=time.time(), published_by=published_by or "",
            available_to=allowed,
        )
        if mode == MODE_ARTIFACT:
            if not artifact_bytes:
                raise BundleRegistryError("a package version needs its bytes", details={"name": name})
            digest = hashlib.sha256(artifact_bytes).hexdigest()
            if existing is not None and existing.artifact_id and existing.artifact_sha256 == digest:
                record.artifact_id = existing.artifact_id
            else:
                record.artifact_id = _put_bytes(publisher, record.name, bundle_version, artifact_bytes, store)
                if existing is not None and existing.artifact_id:
                    replaced = existing.artifact_id
                    tx.after_commit(lambda: _delete_bytes(publisher, replaced, store))
            record.artifact_sha256 = digest
            record.artifact_bytes = len(artifact_bytes)
        _tx_put_package(tx, record)
        tx.add_publisher()
        return record

    record = _write(redis_client, publisher, _publish)
    logger.info("bundle_package_published", owner=publisher, bundle=record.name, bundle_version=bundle_version,
                manifest_version=record.manifest_version, mode=mode, artifact_bytes=record.artifact_bytes,
                available_to=record.available_to)
    return record


def publishers(redis_client: Any) -> List[str]:
    """Every owner that has published a package, the platform first."""
    found = {redis_text(p) for p in (redis_client.smembers(product_key(PUBLISHERS_INDEX)) or set())}
    rest = sorted(found - {PLATFORM_TENANT_ID})
    return ([PLATFORM_TENANT_ID] if PLATFORM_TENANT_ID in found else []) + rest


def update_package_catalog(
    redis_client: Any, owner: Optional[str], name: str, bundle_version: str, catalog: Dict[str, Any],
    *, publisher: Optional[str] = None,
) -> Optional[PackageRecord]:
    """Replace a package version's catalog: the deployer completes it from the workers that loaded it.

    With ``publisher``, only a record of that publisher's package is
    written: an owner may hold another publisher's package under the name.
    """
    tenant = normalize_owner(owner)

    def _update(tx: BundleTx) -> Optional[PackageRecord]:
        record = _tx_package(tx, tenant, name, bundle_version)
        if record is None or (publisher is not None and record.publisher != normalize_owner(publisher)):
            return None
        record.catalog = dict(catalog or {})
        _tx_put_package(tx, record)
        return record

    return _write(redis_client, tenant, _update)


def seat_package_url(name: str, bundle_version: str) -> Optional[str]:
    """Where a leased seat fetches a package: the platform API, beside the vault resolve URL it already has.

    None on a process that is not a leased seat: it reads the artifact
    store itself.
    """
    resolve = (os.environ.get("MOTET_VAULT_RESOLVE_URL") or "").strip()
    lease = (os.environ.get("MOTET_VAULT_AUTH_TOKEN") or "").strip()
    marker = "/api/v1/vault/resolve"
    if not lease or marker not in resolve:
        return None
    from urllib.parse import quote

    base = resolve[: resolve.index(marker)]
    return f"{base}/api/v1/deploy/{quote(_name(name), safe='')}/package?bundle_version={quote(bundle_version, safe='')}"


def _fetch_as_seat(url: str, tenant: str, name: str, bundle_version: str) -> Optional[bytes]:
    """A leased seat's fetch: the platform reads the store and serves the seat's own tenant's package.

    It rides the portal's pooled client, the one the vault resolve uses: a
    claim fetches its tenant's key and then each package from the same API,
    and a fresh client per package (DNS, a TLS handshake, a CA bundle load)
    cost 0.05 to 0.35 s each on a just-restored guest (dev-ovh, 2026-10-11).
    """
    import httpx

    from motet.core.tools.portal_http import portal_request

    lease = (os.environ.get("MOTET_VAULT_AUTH_TOKEN") or "").strip()
    headers = {"Authorization": f"Bearer {lease}"}
    try:
        response = portal_request("GET", url, headers=headers, timeout=60.0)
    except (httpx.ReadError, httpx.RemoteProtocolError) as stale:
        # A pooled connection the API side already closed; the retry dials fresh.
        logger.info("bundle_package_fetch_retry", bundle=name, bundle_version=bundle_version,
                    error=type(stale).__name__)
        response = portal_request("GET", url, headers=headers, timeout=60.0)
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise BundleRegistryError(
            f"the platform refused the package of {name!r} at {bundle_version!r}: HTTP {response.status_code}",
            details={"owner": tenant, "bundle": name, "bundle_version": bundle_version,
                     "status": response.status_code, "body": response.text[:300]},
        )
    return response.content


def fetch_package_bytes(
    redis_client: Any, owner: Optional[str], name: str, bundle_version: str, *, store: Any = None
) -> Optional[bytes]:
    """The package's bytes, checked against the record in ``owner``'s registry; None when they are not there.

    A leased seat holds no object storage credentials: it asks the platform
    API with its lease. Any other process reads the artifact store. Either
    way the bytes must match the SHA-256 in the package row, which a seat
    cannot write. Raises ``BundleRegistryError`` when they do not: they are
    not what was published, and are not unpacked.
    """
    tenant = normalize_owner(owner)
    record = get_package(redis_client, tenant, name, bundle_version)
    if record is None or not record.artifact_id:
        return None
    return _checked_bytes(record, tenant, store)


def _checked_bytes(record: PackageRecord, tenant: str, store: Any = None) -> Optional[bytes]:
    """The bytes of ``record`` in ``tenant``'s store, checked against its SHA-256 (see ``fetch_package_bytes``)."""
    name, bundle_version = record.name, record.bundle_version
    url = seat_package_url(name, bundle_version) if store is None else None
    if url:
        payload = _fetch_as_seat(url, tenant, name, bundle_version)
    else:
        payload = _artifact_store(store).get(record.artifact_id, tenant_id=tenant,
                                             principal_id=_store_principal(tenant))
    if payload is None:
        logger.error("bundle_package_bytes_missing", owner=tenant, bundle=name, bundle_version=bundle_version,
                     artifact_id=record.artifact_id)
        return None
    return _verified(record, tenant, payload)


def _verified(record: PackageRecord, tenant: str, payload: Any) -> bytes:
    """``payload`` as bytes when its SHA-256 is the record's; raises ``BundleRegistryError`` when it is not."""
    name, bundle_version = record.name, record.bundle_version
    data = payload if isinstance(payload, (bytes, bytearray)) else str(payload).encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    if digest != record.artifact_sha256:
        logger.error("bundle_package_bytes_mismatch", owner=tenant, bundle=name, bundle_version=bundle_version,
                     expected=record.artifact_sha256, found=digest)
        raise BundleRegistryError(
            f"the stored package for {name!r} at {bundle_version!r} is not what was published",
            details={"owner": tenant, "bundle": name, "bundle_version": bundle_version,
                     "expected_sha256": record.artifact_sha256, "found_sha256": digest},
        )
    return bytes(data)


_served_lock = WorkerLock()
_served: "OrderedDict[Tuple[str, str, str], Tuple[float, bytes]]" = OrderedDict()
_served_total = 0


def _served_hit(key: Tuple[str, str, str]) -> Optional[bytes]:
    now = time.monotonic()
    with _served_lock:
        hit = _served.get(key)
        if hit is None or now - hit[0] >= SERVED_PACKAGE_CACHE_SECONDS:
            return None
        _served.move_to_end(key)
        return hit[1]


def _served_keep(key: Tuple[str, str, str], data: bytes) -> None:
    global _served_total
    if len(data) > SERVED_PACKAGE_CACHE_BYTES:
        return
    now = time.monotonic()
    with _served_lock:
        old = _served.pop(key, None)
        _served_total -= len(old[1]) if old else 0
        _served[key] = (now, data)
        _served_total += len(data)
        while _served_total > SERVED_PACKAGE_CACHE_BYTES or (
                _served and now - next(iter(_served.values()))[0] >= SERVED_PACKAGE_CACHE_SECONDS):
            _, (_, dropped) = _served.popitem(last=False)
            _served_total -= len(dropped)


def served_package(
    redis_client: Any, owner: Optional[str], name: str, bundle_version: str
) -> Tuple[Optional[PackageRecord], Optional[bytes]]:
    """``owner``'s record of a package version and its checked bytes, for the API to serve a seat.

    The record is read on every call, so a package removed or never
    installed is not served. The bytes are kept in this process for
    ``SERVED_PACKAGE_CACHE_SECONDS``, at most ``SERVED_PACKAGE_CACHE_BYTES``
    in all, keyed by the record's artifact and SHA-256: every claim fetches
    each package its tenant runs, and reading a 3.4 MB package from the
    store again took 0.12 to 0.20 s on dev-ovh (2026-10-27). ``(record,
    None)`` when the record has no bytes, ``(None, None)`` when there is no
    record; raises like ``fetch_package_bytes``.
    """
    tenant = normalize_owner(owner)
    record = get_package(redis_client, tenant, name, bundle_version)
    if record is None or not record.artifact_id:
        return record, None
    key = (tenant, record.artifact_id, record.artifact_sha256)
    data = _served_hit(key)
    if data is None:
        data = _checked_bytes(record, tenant)
        if data is not None:
            _served_keep(key, data)
    return record, data


def prefetch_seat_packages(
    redis_client: Any, wanted: Iterable[Tuple[str, str, str]]
) -> Dict[Tuple[str, str], bytes]:
    """A leased seat's packages for ``(owner, name, version)`` triples, fetched at once; ``{}`` off a seat.

    A claim loads every bundle its tenant runs, and one fetch at a time was
    about 60 ms a package on dev-ovh (2026-10-27, nine bundles). These go
    out together on the portal's pooled client, the largest asked first so
    it does not wait for a slot behind the small ones (one 3.4 MB package
    among ten on dev-ovh, 2026-10-27). Each is checked against its
    record like ``fetch_package_bytes``. A package that is absent, refused,
    not what was published or whose request failed is left out: the load
    fetches it again on its own and reports that error.
    """
    lease = (os.environ.get("MOTET_VAULT_AUTH_TOKEN") or "").strip()
    asks: List[Tuple[PackageRecord, str, str]] = []
    for owner, name, bundle_version in wanted:
        url = seat_package_url(name, bundle_version)
        if url is None:
            return {}
        tenant = normalize_owner(owner)
        record = get_package(redis_client, tenant, name, bundle_version)
        if record is not None and record.artifact_id:
            asks.append((record, tenant, url))
    if len(asks) < 2:
        return {}
    asks.sort(key=lambda ask: ask[0].artifact_bytes, reverse=True)
    from motet.core.tools.portal_http import portal_request_many

    started = time.monotonic()
    answers = portal_request_many("GET", [url for _, _, url in asks], headers={"Authorization": f"Bearer {lease}"},
                                  timeout=60.0, concurrency=PACKAGE_PREFETCH_CONCURRENCY)
    fetched: Dict[Tuple[str, str], bytes] = {}
    for (record, tenant, _), answer in zip(asks, answers):
        key = (record.name, record.bundle_version)
        if isinstance(answer, BaseException) or answer.status_code != 200:
            logger.info("bundle_package_prefetch_skipped", owner=tenant, bundle=record.name,
                        bundle_version=record.bundle_version,
                        why=type(answer).__name__ if isinstance(answer, BaseException) else f"HTTP {answer.status_code}")
            continue
        try:
            fetched[key] = _verified(record, tenant, answer.content)
        except BundleRegistryError:
            continue  # logged by _verified; the load's own fetch raises it
    logger.info("bundle_packages_prefetched", asked=len(asks), fetched=len(fetched),
                seconds=round(time.monotonic() - started, 3))
    return fetched


def _delete_bytes(owner: str, artifact_id: str, store: Any = None) -> None:
    try:
        _artifact_store(store).delete(artifact_id, tenant_id=owner, principal_id=_store_principal(owner))
    except Exception as exc:
        logger.warning("bundle_package_bytes_delete_failed", owner=owner, artifact_id=artifact_id,
                       error=str(exc), error_type=type(exc).__name__)


def delete_package(redis_client: Any, owner: Optional[str], name: str, bundle_version: str, *, store: Any = None) -> bool:
    """Remove a package version and its bytes from ``owner``'s registry."""
    tenant = normalize_owner(owner)
    return bool(_write(redis_client, tenant, lambda tx: _tx_delete_package(tx, name, bundle_version, store)))


def _tx_delete_package(tx: BundleTx, name: str, bundle_version: str, store: Any = None) -> bool:
    record = _tx_package(tx, tx.owner, name, bundle_version)
    if record is None:
        return False
    tx.delete_package(name, bundle_version)
    if record.artifact_id:
        artifact_id, owner = record.artifact_id, tx.owner
        tx.after_commit(lambda: _delete_bytes(owner, artifact_id, store))
    return True


def _tx_copy_package(tx: BundleTx, src: str, name: str, bundle_version: str, store: Any = None) -> PackageRecord:
    dst = tx.owner
    record = _tx_package(tx, src, name, bundle_version)
    if record is None:
        raise BundleRegistryError(
            f"{src!r} has no package {name!r} at {bundle_version!r}",
            details={"owner": src, "bundle": name, "bundle_version": bundle_version},
        )
    if src == dst:
        return record
    copied = record.model_copy(deep=True)
    existing = _tx_package(tx, dst, name, bundle_version)
    if record.mode == MODE_ARTIFACT:
        if existing is not None and existing.artifact_id and existing.artifact_sha256 == record.artifact_sha256:
            copied.artifact_id = existing.artifact_id
        else:
            data = _checked_bytes(record, src, store) if record.artifact_id else None
            if data is None:
                raise BundleRegistryError(
                    f"the bytes of {name!r} at {bundle_version!r} are not in {src!r}'s store",
                    details={"owner": src, "bundle": name, "bundle_version": bundle_version},
                )
            copied.artifact_id = _put_bytes(dst, copied.name, bundle_version, data, store)
            if existing is not None and existing.artifact_id:
                replaced = existing.artifact_id
                tx.after_commit(lambda: _delete_bytes(dst, replaced, store))
    _tx_put_package(tx, copied)
    return copied


# --- installs ---


def get_install(redis_client: Any, owner: Optional[str], name: str) -> Optional[InstallRecord]:
    """``owner``'s install of ``name``, or None."""
    loaded = _load(redis_client.get(install_key(owner, name)))
    return InstallRecord(**loaded) if loaded else None


def list_installs(redis_client: Any, owner: Optional[str]) -> List[InstallRecord]:
    """``owner``'s installs, by name."""
    names = sorted(redis_text(n) for n in (redis_client.smembers(installs_key(owner)) or set()))
    found = [get_install(redis_client, owner, name) for name in names]
    return [install for install in found if install is not None]


def _tx_history(tx: BundleTx, name: str, event: str, install: Optional[InstallRecord], by: str,
                **extra: Any) -> None:
    now = time.time()
    entry = {"event": event, "at": now, "by": by or "", "bundle": name, **extra,
             **(install.model_dump() if install is not None else {})}
    tx.add_history(name, now, entry)


def history(redis_client: Any, owner: Optional[str], name: str) -> List[Dict[str, Any]]:
    """What happened to ``name`` in ``owner``'s registry, oldest first."""
    entries = [_load(raw) for raw in (redis_client.zrange(history_key(owner, name), 0, -1) or [])]
    return [entry for entry in entries if entry]


def write_install(redis_client: Any, owner: Optional[str], install: InstallRecord, *, event: str = "install") -> InstallRecord:
    """Write ``owner``'s install row, its history entry and the platform's index."""
    return _write(redis_client, owner, lambda tx: _tx_write_install(tx, install, event))


def _tx_write_install(tx: BundleTx, install: InstallRecord, event: str) -> InstallRecord:
    if not install.installed_at:
        install.installed_at = time.time()
    tx.put_install(install.name, install.model_dump())
    _tx_history(tx, install.name, event, install, install.installed_by)
    return install


def install_package(
    redis_client: Any,
    *,
    tenant_id: Optional[str],
    publisher: Optional[str],
    name: str,
    bundle_version: str,
    targeting: Optional[Dict[str, Any]] = None,
    shared: bool = False,
    installed_by: str = "",
    deploy_job_id: str = "",
    status: str = "",
    follow: Optional[str] = None,
    instance: Optional[Dict[str, str]] = None,
    tools_off: Optional[List[str]] = None,
    seats: Optional[Dict[str, Any]] = None,
    store: Any = None,
) -> InstallRecord:
    """Install a published package version for ``tenant_id``: copy it in, then name it as the one that runs.

    ``follow`` is ``pin`` or ``latest``; left out, the install keeps what
    it had, and a first install pins. ``instance`` (an mcp package's
    instance scope, ``{}`` for the package's own) and ``tools_off`` (the
    tools its review turned off) and ``seats`` (the owner's size class and
    seat count, ``{}`` for the platform's choice) are kept the same way. A
    tenant holds one install per name:
    while it runs one publisher's ``name``, another publisher's is refused.
    A version its publisher withdrew is refused.
    """
    tenant = normalize_owner(tenant_id)
    source = normalize_owner(publisher)

    def _install(tx: BundleTx) -> Tuple[InstallRecord, str]:
        previous = _tx_install(tx, tenant, name)
        if previous is not None and previous.publisher != source:
            raise BundleRegistryError(
                f"{tenant!r} runs {name!r} from {previous.publisher!r}; uninstall it before installing {source!r}'s",
                details={"owner": tenant, "bundle": name, "held_publisher": previous.publisher, "publisher": source},
            )
        withdrawals = tx.withdrawn(source, name)
        if bundle_version in withdrawals:
            raise BundleRegistryError(
                f"{source!r} withdrew {name!r} at {bundle_version!r}",
                details={"owner": tenant, "bundle": name, "bundle_version": bundle_version, "publisher": source,
                         **withdrawals[bundle_version]},
            )
        record = _tx_copy_package(tx, source, name, bundle_version, store)
        install = InstallRecord(
            name=record.name, bundle_version=bundle_version, manifest_version=record.manifest_version,
            publisher=record.publisher, mode=record.mode, shared=bool(shared) and tenant == PLATFORM_TENANT_ID,
            targeting={k: v for k, v in (targeting or {}).items() if k != "tenant_ids"},
            follow=follow or (previous.follow if previous is not None else "pin"),
            instance=dict(instance if instance is not None else (previous.instance if previous is not None else {})),
            tools_off=sorted(set(tools_off if tools_off is not None else
                                 (previous.tools_off if previous is not None else []))),
            # The owner's trust in the server is its own choice: an upgrade or a new review keeps it.
            trust_changes=bool(previous.trust_changes) if previous is not None else False,
            questions_off=bool(previous.questions_off) if previous is not None else False,
            # The organization's choices for an app package's declared schedules survive an upgrade.
            schedules_project=previous.schedules_project if previous is not None else "",
            schedule_overrides=dict(previous.schedule_overrides) if previous is not None else {},
            seats=dict(seats if seats is not None else (previous.seats if previous is not None else {})),
            status=status, deploy_job_id=deploy_job_id, installed_by=installed_by,
        )
        event = "install" if previous is None else (
            "reinstall" if previous.bundle_version == bundle_version else "upgrade")
        _tx_write_install(tx, install, event)
        tx.set_name(NAME_DECLINED, install.name, False)
        _tx_collect_packages(tx, name, store)
        return install, event

    install, event = _write(redis_client, tenant, _install)
    logger.info("bundle_installed", tenant_id=tenant, bundle=name, bundle_version=bundle_version,
                publisher=install.publisher, change=event, installed_by=installed_by)
    from motet.core.workers.core_events import BUNDLE_INSTALLED, publish_core_event

    publish_core_event(BUNDLE_INSTALLED, {
        "bundle_id": name, "version": bundle_version, "publisher": install.publisher, "change": event,
        "installed_by": installed_by,
    }, tenant_id=tenant, source="bundle_registry", project_id="")  # the whole tenant's: its handlers run in default
    return install


def set_schedule_choices(redis_client: Any, owner: Optional[str], name: str, *, project: Optional[str] = None,
                         overrides: Optional[Dict[str, Dict[str, Any]]] = None) -> Optional[InstallRecord]:
    """Set the owner's project for an app package's declared schedules and its overrides (None keeps each); the
    install, or None when the owner does not run ``name``."""

    def _set(tx: BundleTx) -> Optional[InstallRecord]:
        install = _tx_install(tx, tx.owner, name)
        if install is None:
            return None
        if project is not None:
            install.schedules_project = project
        if overrides is not None:
            install.schedule_overrides = {k: dict(v) for k, v in overrides.items() if v}
        tx.put_install(name, install.model_dump())
        return install

    return _write(redis_client, owner, _set)


def _set_install_flag(redis_client: Any, owner: Optional[str], name: str, field: str, value: bool) -> Optional[bool]:
    """Set one yes-or-no field of the owner's install of ``name``; True when that changed the install, False when
    it already said so, None when the owner does not run ``name``."""

    def _set(tx: BundleTx) -> Optional[bool]:
        install = _tx_install(tx, tx.owner, name)
        if install is None:
            return None
        if bool(getattr(install, field)) == bool(value):
            return False
        setattr(install, field, bool(value))
        _tx_write_install(tx, install, field)
        return True

    return _write(redis_client, owner, _set)


def set_questions_off(redis_client: Any, owner: Optional[str], name: str, off: bool) -> Optional[bool]:
    """Set whether the installed mcp server ``name`` is kept from asking the owner's people questions; True when
    that changed the install, False when it already said so, None when the owner does not run ``name``."""
    return _set_install_flag(redis_client, owner, name, "questions_off", off)


def set_trust_changes(redis_client: Any, owner: Optional[str], name: str, trusted: bool) -> Optional[bool]:
    """Set whether the owner trusts the installed mcp server ``name`` to change its tools while it runs; True when
    that changed the install, False when it already said so, None when the owner does not run ``name``."""
    return _set_install_flag(redis_client, owner, name, "trust_changes", trusted)


def set_seat_settings(redis_client: Any, owner: Optional[str], name: str, seats: Dict[str, Any]) -> Optional[InstallRecord]:
    """Set the owner's seat choice for a package (``seats``: size_class, count; {} for the platform's); the install,
    or None when the owner does not run ``name``. Checked by the caller (``seat_settings.settings_problem``)."""

    def _set(tx: BundleTx) -> Optional[InstallRecord]:
        install = _tx_install(tx, tx.owner, name)
        if install is None:
            return None
        install.seats = dict(seats)
        _tx_write_install(tx, install, "seats")
        return install

    return _write(redis_client, owner, _set)


def set_install_status(redis_client: Any, owner: Optional[str], name: str, status: str) -> Optional[InstallRecord]:
    """Record the outcome of the deploy that wrote the install."""
    return _write(redis_client, owner, lambda tx: _tx_set_install_status(tx, name, status))


def _tx_set_install_status(tx: BundleTx, name: str, status: str) -> Optional[InstallRecord]:
    install = _tx_install(tx, tx.owner, name)
    if install is None:
        return None
    install.status = status
    tx.put_install(name, install.model_dump())
    return install


def remove_install(redis_client: Any, owner: Optional[str], name: str, *, removed_by: str = "", store: Any = None,
                   keep_packages: bool = False) -> bool:
    """Uninstall ``name`` for ``owner``: the install and its packages go; the history stays.

    ``keep_packages`` leaves the owner's package versions: a publisher that stops running its own package (the
    platform dropping a shared install) still offers them.
    """
    tenant = normalize_owner(owner)

    def _remove(tx: BundleTx) -> Optional[InstallRecord]:
        install = _tx_install(tx, tenant, name)
        tx.delete_install(name)
        for bundle_version in [] if keep_packages else tx.versions(tenant, name):
            _tx_delete_package(tx, name, bundle_version, store)
        if install is not None:
            _tx_history(tx, name, "uninstall", install, removed_by)
        return install

    install = _write(redis_client, tenant, _remove)
    if install is not None:
        logger.info("bundle_uninstalled", tenant_id=tenant, bundle=name, bundle_version=install.bundle_version,
                    removed_by=removed_by)
    return install is not None


def declined_key(owner: Optional[str]) -> str:
    return registry_key(owner, "declined")


def decline(redis_client: Any, owner: Optional[str], name: str) -> None:
    """Record that ``owner`` uninstalled a shared bundle, so it is not given it again."""
    _write(redis_client, owner, lambda tx: tx.set_name(NAME_DECLINED, _name(name), True))


def declined(redis_client: Any, owner: Optional[str]) -> List[str]:
    return sorted(redis_text(n) for n in (redis_client.smembers(declined_key(owner)) or set()))


def shared_generation(redis_client: Any) -> str:
    """A counter that changes whenever the platform's shared installs change."""
    return redis_text(redis_client.get(registry_key(PLATFORM_TENANT_ID, "shared_gen")) or "0")


def bump_shared_generation(redis_client: Any) -> None:
    redis_client.incr(registry_key(PLATFORM_TENANT_ID, "shared_gen"))


def shared_seen(redis_client: Any, owner: Optional[str]) -> str:
    """The shared generation ``owner``'s installs were last brought up to; empty when never."""
    return redis_text(redis_client.get(registry_key(owner, "shared_seen")) or "")


def mark_shared_seen(redis_client: Any, owner: Optional[str], generation: str) -> None:
    redis_client.set(registry_key(owner, "shared_seen"), generation)


def installed_tenants(redis_client: Any, name: str) -> Dict[str, str]:
    """Tenant to content version, for every owner that has ``name`` installed and is a tenant now (the platform's index).

    An index field naming an owner that is not a tenant (not in the tenant
    index) is left out and logged (``bundle_registry_orphan_owners``): its
    keys would have no Valkey to live in, and a write for it would make a
    registry for no one.
    """
    raw = redis_client.hgetall(install_index_key(name)) or {}
    installed = {redis_text(tenant): redis_text(version) for tenant, version in raw.items()}
    if not installed:
        return installed
    tenants = {redis_text(t) for t in (redis_client.smembers(product_key("tenant:index")) or set())}
    kept = {t: v for t, v in installed.items() if t == PLATFORM_TENANT_ID or t in tenants}
    if len(kept) < len(installed):
        logger.warning("bundle_registry_orphan_owners", index=install_index_key(name),
                       owners=sorted(set(installed) - set(kept)),
                       note="install index fields for owners that are not tenants; data migration 0032 removes them")
    return kept


def installed_publishers(redis_client: Any, name: str) -> Dict[str, str]:
    """Tenant to the publisher whose ``name`` it runs, for every owner that has it installed."""
    raw = redis_client.hgetall(install_publisher_index_key(name)) or {}
    return {redis_text(tenant): redis_text(publisher) for tenant, publisher in raw.items()}


# --- withdrawal ---


def withdrawn(redis_client: Any, publisher: Optional[str], name: str) -> Dict[str, Dict[str, Any]]:
    """Version to withdrawal record (``reason``, ``at``, ``by``) for the versions withdrawn from ``publisher``'s registry
    (from the record while it sleeps)."""
    try:
        raw = redis_client.hgetall(withdrawn_key(publisher, name)) or {}
    except Exception as exc:
        if not _asleep_owner(publisher, exc):
            raise
        return _record_withdrawn(publisher, name)
    out: Dict[str, Dict[str, Any]] = {}
    for version, record in raw.items():
        loaded = _load(record)
        if loaded is not None:
            out[redis_text(version)] = loaded
    return out


def is_withdrawn(redis_client: Any, publisher: Optional[str], name: str, bundle_version: str) -> bool:
    """Whether ``publisher`` withdrew the version (from the record while its Valkey sleeps)."""
    try:
        return bool(redis_client.hexists(withdrawn_key(publisher, name), bundle_version))
    except Exception as exc:
        if not _asleep_owner(publisher, exc):
            raise
        return bundle_version in _record_withdrawn(publisher, name)


def withdraw_package(
    redis_client: Any, *, publisher: Optional[str], name: str, bundle_version: str, reason: str = "", by: str = "",
    store: Any = None,
) -> Dict[str, Any]:
    """Withdraw a version from its publisher's registry: the record and bytes go, and the withdrawal is kept.

    The tenants that run it are not touched here (``mark_install_withdrawn``
    records it on each); a later publish or install of the version is
    refused. Raises when the publisher has no such version.
    """
    source = normalize_owner(publisher)

    def _withdraw(tx: BundleTx) -> Dict[str, Any]:
        record = _tx_package(tx, source, name, bundle_version)
        if record is None:
            raise BundleRegistryError(
                f"{source!r} has no package {name!r} at {bundle_version!r}",
                details={"owner": source, "bundle": name, "bundle_version": bundle_version},
            )
        entry = {"reason": reason or "", "at": time.time(), "by": by or "",
                 "manifest_version": record.manifest_version, "available_to": list(record.available_to)}
        tx.put_withdrawn(name, bundle_version, entry)
        _tx_delete_package(tx, name, bundle_version, store)
        return entry

    entry = _write(redis_client, source, _withdraw)
    logger.warning("bundle_package_withdrawn", owner=source, bundle=name, bundle_version=bundle_version,
                   reason=reason, by=by)
    return entry


def mark_install_withdrawn(
    redis_client: Any, owner: Optional[str], name: str, *, reason: str = "", by: str = ""
) -> Optional[InstallRecord]:
    """Record on ``owner``'s install of ``name`` that the version it runs was withdrawn; it keeps running."""
    tenant = normalize_owner(owner)

    def _mark(tx: BundleTx) -> Optional[InstallRecord]:
        install = _tx_set_install_status(tx, name, STATUS_WITHDRAWN)
        if install is not None:
            _tx_history(tx, name, STATUS_WITHDRAWN, install, by, reason=reason or "")
        return install

    install = _write(redis_client, tenant, _mark)
    if install is not None:
        logger.warning("bundle_install_withdrawn", tenant_id=tenant, bundle=name,
                       bundle_version=install.bundle_version, publisher=install.publisher, reason=reason)
    return install


def registry_owners(redis_client: Any) -> List[str]:
    """Every owner that has had an install and is a tenant now (in the tenant index), the platform first.

    An owner in the install set that is not a tenant has no Valkey for its
    keys: passes over owners never visit it, and it is logged
    (``bundle_registry_orphan_owners``) as data to clean up.
    """
    owners = {redis_text(o) for o in (redis_client.smembers(product_key(INSTALL_INDEX_TENANTS)) or set())}
    tenants = {redis_text(t) for t in (redis_client.smembers(product_key("tenant:index")) or set())}
    rest = sorted((owners & tenants) - {PLATFORM_TENANT_ID})
    orphans = sorted(owners - tenants - {PLATFORM_TENANT_ID})
    if orphans:
        logger.warning("bundle_registry_orphan_owners", index=product_key(INSTALL_INDEX_TENANTS), owners=orphans,
                       note="install owners that are not tenants; data migration 0032 removes them")
    return ([PLATFORM_TENANT_ID] if PLATFORM_TENANT_ID in owners else []) + rest


def _tx_collect_packages(tx: BundleTx, name: str, store: Any = None) -> List[str]:
    """Remove the versions of ``name`` nothing names: not the install, not the newest ``retention()`` others."""
    versions = tx.versions(tx.owner, name)
    install = _tx_install(tx, tx.owner, name)
    keep = {install.bundle_version} if install is not None else set()
    others = [v for v in versions if v not in keep]
    keep.update(others[-retention():])
    removed = [v for v in versions if v not in keep]
    for bundle_version in removed:
        _tx_delete_package(tx, name, bundle_version, store)
    if removed:
        logger.info("bundle_packages_collected", owner=tx.owner, bundle=name, removed=removed)
    return removed


# --- the generation workers converge on, and what each reported ---


def generation(redis_client: Any, owner: Optional[str]) -> str:
    """The current generation of ``owner``'s installs ("0" before any change)."""
    return redis_text(redis_client.get(generation_key(owner)) or "0")


def bump_generation(redis_client: Any, owner: Optional[str]) -> str:
    """Advance ``owner``'s generation; returns the new value."""
    return redis_text(redis_client.incr(generation_key(owner)))


def report_ttl() -> int:
    """How long a worker's report stands without being refreshed (seconds)."""
    return env_int("MOTET_BUNDLE_REPORT_TTL_SECONDS", 24 * 3600)


def write_report(redis_client: Any, owner: Optional[str], worker_id: str, report: Dict[str, Any]) -> None:
    """Record what ``worker_id`` holds from ``owner``'s registry, and the generation it converged on."""
    redis_client.set(report_key(owner, worker_id), json.dumps(report), ex=report_ttl())


def touch_report(redis_client: Any, owner: Optional[str], worker_id: str) -> None:
    """Keep a worker's report standing while nothing changes."""
    redis_client.expire(report_key(owner, worker_id), report_ttl())


def get_report(redis_client: Any, owner: Optional[str], worker_id: str) -> Optional[Dict[str, Any]]:
    return _load(redis_client.get(report_key(owner, worker_id)))


def get_image(redis_client: Any, owner: Optional[str], content_key: str) -> Optional[Dict[str, Any]]:
    """The image ``owner`` built for ``content_key``, or None: ``worker_image_ref``, ``worker_build``, ``audit``."""
    return _load(redis_client.get(image_key(owner, content_key))) if content_key else None


def put_image(redis_client: Any, owner: Optional[str], content_key: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    """Record the image built for ``content_key`` in ``owner``'s index (the publisher's: reuse never crosses publishers)."""
    record = {**entry, "content_key": content_key, "recorded_at": time.time()}
    _write(redis_client, owner, lambda tx: tx.put_image(content_key, record))
    return record


def image_owners(redis_client: Any) -> List[str]:
    """Every owner whose image index has held an entry (a failed publish can leave one with no package)."""
    return sorted(redis_text(o) for o in (redis_client.smembers(product_key(IMAGE_OWNERS_INDEX)) or set()))


def list_images(redis_client: Any, owner: Optional[str]) -> List[str]:
    """The content keys in ``owner``'s image index."""
    return sorted(redis_text(k) for k in (redis_client.smembers(images_key(owner)) or set()))


def record_image_audit(redis_client: Any, owner: Optional[str], content_key: str,
                       audit: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Put the latest audit of an indexed image's dependencies on its entry."""
    tenant = normalize_owner(owner)

    def _audit(tx: BundleTx) -> Optional[Dict[str, Any]]:
        entry = tx.get_image(tenant, content_key)
        if entry is None:
            return None
        entry["audit"] = dict(audit)
        tx.put_image(content_key, entry)
        return entry

    return _write(redis_client, tenant, _audit)


def drop_image(redis_client: Any, owner: Optional[str], content_key: str) -> None:
    """Forget an indexed image no package version of ``owner`` names any more."""
    _write(redis_client, owner, lambda tx: tx.delete_image(content_key))


# --- source claims: what a publisher publishes each name from ---


def claim_key(publisher: Optional[str], name: str) -> str:
    """Where a publisher records what it publishes a name from."""
    return registry_key(publisher, f"claim:{name}")


def sources_key(publisher: Optional[str]) -> str:
    """A publisher's index of its sources: a hash of source fingerprint to bundle name."""
    return registry_key(publisher, "sources")


def claim_source(redis_client: Any, publisher: Optional[str], name: str, source_fingerprint: str) -> None:
    """Record that ``publisher`` publishes ``name`` from ``source_fingerprint``."""
    _write(redis_client, publisher, lambda tx: tx.put_claim(name, source_fingerprint or ""))


def release_claim(redis_client: Any, publisher: Optional[str], name: str) -> None:
    """Forget what ``publisher`` publishes ``name`` from."""
    _write(redis_client, publisher, lambda tx: tx.delete_claim(name))


# --- what a process loads ---


def installs_for(
    redis_client: Any, owners: Iterable[str], *, required: Iterable[str] = ()
) -> List[Tuple[str, InstallRecord]]:
    """(owner, install) for each of ``owners``, in order; a name a later owner repeats at another version is left out.

    A worker that serves several owners holds one version of a name. The
    first owner's stays; the refused ones are logged with both versions.
    An owner whose Valkey sleeps and whose work this is not is left out (it
    runs no worker), and is never woken for the read. An owner in
    ``required`` is not left out: while its Valkey sleeps (or is falling
    asleep, the asleep set leading the seat record) the read raises
    ``TenantNotRead``, an ``ASLEEP`` answer, so a caller that
    writes from the result (the owner's own projections) skips the owner
    instead of writing what it sees without its own installs.
    """
    from motet.core.distributed.plane_router import TenantNotRead
    from motet.core.distributed.tenant_valkey_sleep import asleep_not_woken, skipped_tenant

    chosen: Dict[str, Tuple[str, InstallRecord]] = {}
    found: List[Tuple[str, InstallRecord]] = []
    asleep = asleep_not_woken()
    must = {normalize_owner(o) for o in required}
    for owner in owners:
        if owner in asleep:
            if owner in must:
                raise TenantNotRead(f"ASLEEP tenant {owner!r}'s Valkey sleeps: its installs were not read")
            continue
        try:
            listed = list_installs(redis_client, owner)
        except Exception as exc:
            if owner not in must and skipped_tenant(exc, what="bundle_installs", tenant_id=owner):
                continue
            raise
        for install in listed:
            held = chosen.get(install.name)
            if held is None:
                chosen[install.name] = (owner, install)
                found.append((owner, install))
            elif held[1].bundle_version == install.bundle_version:
                found.append((owner, install))
            else:
                logger.error(
                    "bundle_install_version_conflict", bundle=install.name, owner=owner,
                    bundle_version=install.bundle_version, publisher=install.publisher, held_by=held[0],
                    held_version=held[1].bundle_version, held_publisher=held[1].publisher,
                    note="a worker that serves several tenants holds one version of a bundle",
                )
    return found


__all__ = [
    "AVAILABLE_TO_ALL",
    "BundleRegistryError",
    "set_schedule_choices",
    "set_questions_off", "set_trust_changes",
    "FAMILY",
    "InstallRecord",
    "MODE_ARTIFACT",
    "MODE_HOT",
    "PACKAGE_KIND",
    "PackageRecord",
    "STATUS_WITHDRAWN",
    "installed_publishers",
    "is_withdrawn",
    "mark_install_withdrawn",
    "publishers",
    "withdraw_package",
    "withdrawn",
    "decline",
    "declined",
    "delete_package",
    "fetch_package_bytes",
    "prefetch_seat_packages",
    "get_install",
    "get_package",
    "generation",
    "get_report",
    "history",
    "install_package",
    "installed_tenants",
    "installs_for",
    "latest_version",
    "list_installs",
    "list_packages",
    "list_versions",
    "bump_generation",
    "bump_shared_generation",
    "claim_key",
    "claim_source",
    "mark_shared_seen",
    "normalize_owner",
    "shared_generation",
    "shared_seen",
    "publish_package",
    "registry_key",
    "registry_owners",
    "release_claim",
    "sources_key",
    "seat_package_url",
    "remove_install",
    "set_install_status",
    "touch_report",
    "update_package_catalog",
    "write_install",
    "write_report",
]
