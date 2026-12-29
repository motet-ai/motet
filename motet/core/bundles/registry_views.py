"""
Motet - Bundle Registry Views

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    What the deployer, the workers and the API read from the bundle
    registries (``bundle_registry``): which registries a process reads,
    which registries a deploy installs into, and an install as the entry
    and the catalog the loaders and the listings consume.

    - A deploy that names tenants installs for them. One that names none
      installs for the platform as a shared install, and for every known
      tenant, which then follows the platform's version.
    - A worker that serves one tenant reads that tenant's registry. The
      platform worker reads the platform's. A worker that serves every
      tenant reads them all, the platform's first.
    - An entry's ``targeting.tenant_ids`` is the owners the bundle is
      installed for, or empty for a shared install, so the rules that
      gate a load and a listing by tenant apply unchanged.
    - ``bundle_state`` folds ``worker_state`` into the one state an
      organization sees (installed, starting, failed with the reason),
      without the workers behind it.
    - ``package_listing`` is what ``GET /api/v1/deploy/packages`` returns:
      every publisher's versions a tenant may install, with the one it
      runs and the publisher that blocks another's under the same name.
      A skills bundle's version carries ``network``: what its skills may
      reach for that tenant (``exec_approval.version_network``), and
      ``workspace``: the size class its skills run in
      (``version_size_class_view``), which the install screen shows for the
      admin's consent.
      A tools bundle's version carries ``runtime``, the runtime its bundle
      process runs on (``hosting.version_runtime``), with ``sdk_version``
      and ``interface_version``, the SDK and bundle interface version that
      process speaks (``hosting.version_process``; None when not recorded).

Dependencies:
    - motet.core.bundles.bundle_registry: the registries
    - motet.core.workers.worker_assignment: the tenant this process serves
    - motet.core.distributed.tenant_keys: the platform's tenant id, the tenant index

Usage:
    from motet.core.bundles import registry_views as views

    views.install_owners(["acme"])            # ["acme"]
    views.install_owners([])                  # ["platform"] (a shared install)
    views.read_owners(redis)                  # the registries this process reads
    views.entries(redis)                      # installs as loader entries
    views.entries(redis, with_catalog=True)   # each with its package's content catalog
    views.catalog(redis, "sales", owner="acme")
    views.fleet_entry(redis, "sales")          # the deployer's view, across registries
    views.fetch_bytes(redis, "sales", version, owner="acme")
    views.package_listing(redis, "acme")       # what acme may install, from every publisher

Notes:
    - A seat reads through the Valkey gateway, which gives it its own
      tenant's registry only.
    - An entry names the registry it came from as ``owner``.
    - A read for a tenant leaves out its registry while its Valkey sleeps
      and this is not its work. ``own=True`` (``installs``, ``entries``,
      ``catalogs``) raises an ``ASLEEP`` answer instead: for a writer of
      the tenant's own projections, which must not write the platform's
      shared installs alone as the tenant's.
    - ``every_entry`` lists every organization's installs from the record,
      asleep organizations included.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

import structlog

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles.bundle_registry import InstallRecord, PackageRecord
from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, normalize_tenant_id
from motet.core.utils.redis_decode import redis_text
from motet_sdk.bundle_types import declared_namespace, declared_type

logger = structlog.get_logger(__name__)

FOLLOW_LATEST = "latest"
FOLLOW_PIN = "pin"


def tenant_ids_of(targeting: Any) -> List[str]:
    """The tenants a targeting names, lower case, in order, once each."""
    raw = targeting.get("tenant_ids") if isinstance(targeting, dict) else getattr(targeting, "tenant_ids", None)
    seen: List[str] = []
    for tenant in raw or []:
        tid = normalize_tenant_id(tenant)
        if tid and tid not in seen:
            seen.append(tid)
    return seen


def targeting_allows(
    targeting: Any,
    *,
    tenant_id: Optional[str],
    project_id: Optional[str],
    unset_matches: bool = False,
) -> bool:
    """Whether a bundle's targeting allows ``tenant_id`` / ``project_id``.

    Empty targeting (or one naming neither tenants nor projects) is global.
    A non-empty list must name the id; tenant ids compare lower case. A
    caller without that id fails the list, unless ``unset_matches`` (a
    listing filter such as Manage's All Tenants, never an access check).
    """
    if not targeting:
        return True
    raw_projects = targeting.get("project_ids") if isinstance(targeting, dict) else getattr(targeting, "project_ids", None)
    project_ids = [str(p) for p in (raw_projects or []) if str(p or "").strip()]
    tenant_ids = tenant_ids_of(targeting)
    if not project_ids and not tenant_ids:
        return True
    tid = normalize_tenant_id(tenant_id)
    pid = str(project_id or "").strip()
    tenant_ok = not tenant_ids or (unset_matches and not tid) or tid in tenant_ids
    project_ok = not project_ids or (unset_matches and not pid) or pid in project_ids
    return tenant_ok and project_ok


def install_owners(tenant_ids: Iterable[str]) -> List[str]:
    """The registries a deploy installs into: the tenants it names, or the platform's for a shared install."""
    named = [registry.normalize_owner(t) for t in tenant_ids if normalize_tenant_id(t)]
    return named or [PLATFORM_TENANT_ID]


def publish_owners(publisher: str, named: Iterable[str]) -> List[str]:
    """The registries a publish installs into: the tenants it names, the platform's shared install, or its own."""
    named = list(named)
    return install_owners(named) if named or publisher == PLATFORM_TENANT_ID else [registry.normalize_owner(publisher)]


def known_tenants(redis_client: Any, *, also: Iterable[str] = ()) -> List[str]:
    """Every product tenant the platform knows: the tenant index, the registries, and ``also``."""
    from motet.core.tenancy.tenant_registry import TENANT_INDEX_KEY

    members = redis_client.smembers(TENANT_INDEX_KEY) or set()
    found = {redis_text(m).strip().lower() for m in members}
    found.update(registry.registry_owners(redis_client))
    found.update(str(t or "").strip().lower() for t in also)
    found.discard("")
    found.discard(PLATFORM_TENANT_ID)
    return sorted(found)


def process_owner() -> Optional[str]:
    """The one registry this process reads, or None for a process that serves every tenant.

    The assignment comes from the environment; a bundle worker configured to
    serve every tenant raises there, and that refusal propagates.
    """
    from motet.core.workers.worker_assignment import (
        ASSIGNMENT_PLATFORM,
        ASSIGNMENT_UNASSIGNED,
        get_worker_assignment,
    )

    assignment = get_worker_assignment()
    if assignment is None:
        return None
    if assignment == ASSIGNMENT_PLATFORM:
        return PLATFORM_TENANT_ID
    if assignment == ASSIGNMENT_UNASSIGNED:
        # A blank seat loads nothing; it reads a registry once it is claimed.
        return PLATFORM_TENANT_ID
    return registry.normalize_owner(assignment)


def read_owners(redis_client: Any, tenant_id: Optional[str] = None) -> List[str]:
    """The registries to read, in order: for ``tenant_id``, else for this process."""
    if tenant_id:
        tenant = registry.normalize_owner(tenant_id)
        return [tenant] if tenant == PLATFORM_TENANT_ID else [tenant, PLATFORM_TENANT_ID]
    own = process_owner()
    if own is not None:
        return [own]
    owners = registry.registry_owners(redis_client)
    return owners or [PLATFORM_TENANT_ID]


def _visible(owner: str, install: InstallRecord, tenant_id: Optional[str]) -> bool:
    """Whether ``tenant_id`` sees an install in ``owner``'s registry: its own, or the platform's shared ones."""
    if not tenant_id:
        return True
    tenant = registry.normalize_owner(tenant_id)
    return owner == tenant or (owner == PLATFORM_TENANT_ID and install.shared)


def installs(
    redis_client: Any, tenant_id: Optional[str] = None, *, own: bool = False
) -> List[Tuple[str, InstallRecord]]:
    """(owner, install) this process, or ``tenant_id``, sees. One version of a name; the first owner's wins.

    ``own`` requires ``tenant_id``'s own registry: while its Valkey sleeps
    the read raises an ``ASLEEP`` answer (``installs_for``'s ``required``)
    instead of answering with the platform's shared installs alone.
    """
    required = [tenant_id] if own and tenant_id else []
    found = registry.installs_for(redis_client, read_owners(redis_client, tenant_id), required=required)
    return [(owner, install) for owner, install in found if _visible(owner, install, tenant_id)]


def owners_of(
    redis_client: Any, bundle_id: str, tenant_ids: Optional[Iterable[str]] = None, publisher: Optional[str] = None
) -> List[str]:
    """The owners that have ``bundle_id`` installed, the platform first; only ``tenant_ids`` when given.

    With ``publisher``, only the owners that run that publisher's package
    under the name: two publishers may each have a ``sales``.
    """
    installed = registry.installed_tenants(redis_client, bundle_id)
    wanted = [registry.normalize_owner(t) for t in (tenant_ids or []) if normalize_tenant_id(t)]
    owners = [o for o in installed if not wanted or o in wanted]
    if publisher:
        source = registry.normalize_owner(publisher)
        from_whom = registry.installed_publishers(redis_client, bundle_id)
        owners = [o for o in owners if from_whom.get(o, PLATFORM_TENANT_ID) == source]
    return sorted(owners, key=lambda o: (o != PLATFORM_TENANT_ID, o))


def _installed_image(redis_client: Any, owner: Optional[str], installed: Optional[InstallRecord]) -> str:
    """The worker image pin of the version ``owner`` runs ("" when it is not hosted or not held)."""
    if installed is None:
        return ""
    record = registry.get_package(redis_client, owner, installed.name, installed.bundle_version)
    return str(((record.catalog if record else {}).get("exec") or {}).get("worker_image_ref") or "")


def _image_view(redis_client: Any, publisher: str, record: Any, running_image: str) -> Dict[str, Any]:
    """A hosted version's image for the install screen: the pin, its build, its latest audit.

    ``dependencies_unchanged`` is True when the version runs the image the
    tenant's installed version runs (a code-only upgrade), None when the
    tenant runs no hosted version of the bundle.
    """
    exec_meta = record.catalog.get("exec") or {}
    ref = str(exec_meta.get("worker_image_ref") or "")
    if not ref:
        return {}
    build = dict(exec_meta.get("worker_build") or {})
    key = str(exec_meta.get("worker_content_key") or build.get("content_key") or "")
    entry = registry.get_image(redis_client, publisher, key) if key else None
    audit = dict((entry or {}).get("audit") or {})
    return {"image": {
        "worker_image_ref": ref,
        "content_key": key,
        "reused": bool(build.get("reused")),
        "packages": list(build.get("packages") or []),
        "build_findings": list(build.get("findings") or []),
        "audit": {"at": audit.get("at"), "findings": list(audit.get("findings") or []),
                  "fixable": list(audit.get("fixable") or [])} if audit else None,
        "dependencies_unchanged": (ref == running_image) if running_image else None,
    }}


def _exec_image_view(redis_client: Any, publisher: str, record: Any) -> Dict[str, Any]:
    """The exec image publish built for a version's skill workspaces: its pin, its packages, its build's findings and
    its latest audit; empty when the platform built none (no requirements or blocks, or the bundle's own image)."""
    from motet.core.bundles.reaudit import exec_packages

    exec_meta = record.catalog.get("exec") or {}
    build = dict(exec_meta.get("exec_build") or {})
    ref = str(exec_meta.get("oci_image_ref") or "")
    if not (ref and build):
        return {}
    key = str(exec_meta.get("exec_content_key") or build.get("content_key") or "")
    entry = registry.get_image(redis_client, publisher, key) if key else None
    audit = dict((entry or {}).get("audit") or {})
    findings = list(build.get("findings") or [])
    for script in build.get("inline") or []:
        findings.extend({**f, "used_by": [script.get("path")]} for f in script.get("findings") or [])
    return {"exec_image": {
        "oci_image_ref": ref,
        "content_key": key,
        "reused": bool(build.get("reused")),
        "packages": sorted(exec_packages(build)),
        "build_findings": findings,
        "audit": {"at": audit.get("at"), "findings": list(audit.get("findings") or []),
                  "fixable": list(audit.get("fixable") or [])} if audit else None,
    }}


def _server_image_view(redis_client: Any, publisher: str, record: Any) -> Dict[str, Any]:
    """An ``mcp`` version's server image: where it came from (an image or a PyPI or npm package), its pin, its
    signature (an image), its build (a package: its packages, findings, executable) and its latest audit."""
    from motet.core.mcp.tenant_servers import source_block

    server = dict(record.catalog.get("server") or {})
    source = source_block(server)
    build = dict(record.catalog.get("server_build") or {})
    if not source and not build:
        return {}
    key = str(build.get("content_key") or "")
    entry = registry.get_image(redis_client, publisher, key) if key else None
    audit = dict((entry or {}).get("audit") or {})
    return {"server_image": {
        "source": source,
        "exec_image": str(server.get("exec_image") or ""),
        "signature": record.catalog.get("server_signature"),
        "content_key": key,
        "reused": bool(build.get("reused")),
        "bin": build.get("bin"),
        "packages": list(build.get("packages") or []),
        "build_findings": list(build.get("findings") or []),
        "audit": {"at": audit.get("at"), "findings": list(audit.get("findings") or []),
                  "fixable": list(audit.get("fixable") or [])} if audit else None,
    }}


def package_listing(redis_client: Any, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """The package versions ``tenant_id`` may install, from every publisher's registry, newest first.

    One entry per (publisher, name): the publisher's own versions (an owner's
    copies of another publisher's package are not its own), the versions a
    tenant may install when one is named, and every version for the
    platform. ``installed`` is the tenant's install when it runs this
    publisher's, with ``missing_dependencies``: the names its version
    depends on that the tenant does not run; each version carries
    ``depends_on_versions`` (the version of each dependency its publisher
    held at publish, None when not recorded); ``blocked_by`` names the publisher whose package it runs
    otherwise, since a tenant holds one install per name. ``type`` and
    ``namespace`` are the newest version's (each version carries its
    own). ``withdrawn``
    lists the versions the publisher withdrew. A hosted version carries
    ``image``: its pin, content key, whether publish reused it, its
    packages, the findings of its build and of its latest scheduled audit,
    and whether its dependencies are the ones the tenant runs. An ``mcp``
    version from an image or a package carries ``server_image``: its source,
    pin, signature, build and latest audit. A version whose skill scripts
    run in an exec image publish built carries ``exec_image``: its pin,
    content key, whether publish reused it, its packages (the requirements'
    and every script's), the findings of its build and of its latest
    scheduled audit (each naming what installs the package). A skills
    bundle's version carries ``network``, its policy for the tenant named
    (for the platform's listing, for a tenant that did not publish it).
    """
    from motet.core.bundles.dependencies import missing_dependencies
    from motet.core.bundles.seat_settings import installed_catalog
    from motet.core.bundles.exec_approval import permissions_view, version_network_view, version_size_class_view
    from motet.core.bundles.hosting import version_process, version_runtime

    scope = registry.normalize_owner(tenant_id) if tenant_id else None
    listing: List[Dict[str, Any]] = []
    for publisher in registry.publishers(redis_client):
        for name in registry.list_packages(redis_client, publisher):
            installed = registry.get_install(redis_client, scope, name) if scope else None
            runs_this = installed is not None and installed.publisher == publisher
            running_image = _installed_image(redis_client, scope, installed) if runs_this else ""
            versions = []
            for bundle_version in reversed(registry.list_versions(redis_client, publisher, name)):
                record = registry.get_package(redis_client, publisher, name, bundle_version)
                if record is None or record.mode != registry.MODE_ARTIFACT or record.publisher != publisher:
                    continue
                if scope and not record.available_for(scope):
                    continue
                versions.append({
                    "bundle_version": bundle_version, "manifest_version": record.manifest_version,
                    "published_at": record.published_at, "published_by": record.published_by,
                    "available_to": list(record.available_to),
                    "type": declared_type(record.catalog),
                    "namespace": declared_namespace(record.catalog),
                    "hosted": bool((record.catalog.get("exec") or {}).get("worker_image_ref")),
                    # The runtime its bundle process runs on; None for a bundle without code.
                    "runtime": version_runtime(record.catalog),
                    # The SDK and bundle interface version that process speaks; None when not recorded.
                    **version_process(record.catalog),
                    # What the version's code may reach, for the install screen's consent step.
                    "permissions": permissions_view(record.catalog.get("permissions") or {}, scope or None),
                    "depends_on": list(record.catalog.get("depends_on") or []),
                    # The version of each dependency its publisher held at publish; None before it was recorded.
                    "depends_on_versions": record.catalog.get("depends_on_versions"),
                    # The secrets an admin sets on it, which the install form asks for.
                    "secrets": list(record.catalog.get("secrets") or []),
                    # What its skills may reach, which the admin consents to with the rest.
                    "network": version_network_view(record.catalog, publisher=publisher, tenant=scope or ""),
                    # The workspace size its skills run in, which the admin consents to with the rest.
                    "workspace": version_size_class_view(record.catalog),
                    # Where an imported skills package's folders came from (config/source.yaml).
                    "source": dict(record.catalog.get("source") or {}) or None,
                    **_image_view(redis_client, publisher, record, running_image),
                    **_server_image_view(redis_client, publisher, record),
                    **_exec_image_view(redis_client, publisher, record),
                })
            withdrawn = [
                {"bundle_version": v, **entry} for v, entry in sorted(
                    registry.withdrawn(redis_client, publisher, name).items(),
                    key=lambda item: float(item[1].get("at") or 0), reverse=True)
            ] if scope is None or scope == publisher else []
            # A tenant sees what it runs even when nothing of it is offered any more (a withdrawn version).
            if not versions and not withdrawn and not runs_this:
                continue
            newest = registry.latest_version(redis_client, publisher, name)
            newest_record = registry.get_package(redis_client, publisher, name, newest) if newest else None
            newest_catalog = dict(newest_record.catalog or {}) if newest_record is not None else {}
            listing.append({
                "bundle_id": name, "publisher": publisher, "versions": versions,
                # The newest version's type and namespace (each version records its own).
                "type": declared_type(newest_catalog),
                "namespace": declared_namespace(newest_catalog),
                "installed": {
                    "bundle_version": installed.bundle_version, "manifest_version": installed.manifest_version,
                    "follow": installed.follow, "publisher": installed.publisher, "status": installed.status,
                    # The names the installed version depends on that the tenant does not run.
                    "missing_dependencies": missing_dependencies(
                        redis_client, scope, installed_catalog(redis_client, scope, name)[1]),
                } if runs_this and scope else None,
                "blocked_by": installed.publisher if installed is not None and not runs_this else None,
                "withdrawn": withdrawn,
            })
    return listing


def entry_targeting(owners: Iterable[str], install: InstallRecord) -> Dict[str, Any]:
    """An install's targeting as the loaders read it: its worker selectors, and the tenants it is for."""
    targeting = {k: v for k, v in (install.targeting or {}).items() if k != "tenant_ids"}
    targeting.setdefault("worker_ids", [])
    targeting.setdefault("project_ids", [])
    targeting["tenant_ids"] = [] if install.shared else sorted({registry.normalize_owner(o) for o in owners})
    return targeting


def entry(owners: List[str], install: InstallRecord, package: Optional[PackageRecord]) -> Dict[str, Any]:
    """An install as a registry entry: what a loader, a listing and a status read."""
    return {
        "bundle_id": install.name,
        "bundle_version": install.bundle_version,
        "manifest_version": install.manifest_version,
        "bundle_ref": package.bundle_ref if package is not None else "",
        "source_fingerprint": package.source_fingerprint if package is not None else "",
        "mode": install.mode,
        "targeting": entry_targeting(owners, install),
        "owner": owners[0],
        "tenant_ids": sorted(owners),
        "publisher": install.publisher,
        "shared": install.shared,
        "follow": install.follow,
        "status": install.status,
        "deploy_job_id": install.deploy_job_id,
        "deployed_at": install.installed_at,
        "installed_by": install.installed_by,
        # The organization's seat choice (``seat_settings``); empty is the platform's.
        "seats": dict(install.seats or {}),
    }


def entries(redis_client: Any, tenant_id: Optional[str] = None, *, with_catalog: bool = False,
            own: bool = False) -> List[Dict[str, Any]]:
    """The installs this process, or ``tenant_id``, sees, one entry per bundle.

    An entry's owners are the registries that hold the bundle at the
    entry's version; its bytes are read from the first. ``with_catalog``
    adds the package's content catalog (``catalog``), read with the entry,
    for a loader that registers from it. ``own`` as for ``installs``.
    """
    grouped: Dict[str, Tuple[List[str], InstallRecord]] = {}
    for owner, install in installs(redis_client, tenant_id, own=own):
        held = grouped.get(install.name)
        if held is None:
            grouped[install.name] = ([owner], install)
        else:
            held[0].append(owner)
            if install.shared and not held[1].shared:
                grouped[install.name] = (held[0], install)
    out = []
    for name in sorted(grouped):
        owners, install = grouped[name]
        if install.shared:
            owners = [PLATFORM_TENANT_ID] + [o for o in owners if o != PLATFORM_TENANT_ID]
        package = registry.get_package(redis_client, owners[0], name, install.bundle_version)
        out.append(_with_catalog(entry(owners, install, package), package) if with_catalog else entry(owners, install, package))
    return out


def every_entry() -> List[Dict[str, Any]]:
    """Every organization's installs, one entry with its catalog per organization and bundle.

    Read from the record in one query, so an organization whose Valkey
    sleeps is listed and none is woken. ``owner`` is whose install it is; the
    platform's own come under ``platform``, a shared one (``shared``)
    beside each organization's copy of it.
    """
    from motet.core.bundles.bundle_record import get_bundle_record

    out = []
    for owner, raw_install, raw_package in get_bundle_record().all_installs():
        install, package = InstallRecord(**raw_install), PackageRecord(**raw_package) if raw_package else None
        out.append({**entry([owner], install, package), "catalog": catalog_of([owner], install, package)})
    return out


def _with_catalog(found: Dict[str, Any], package: Optional[PackageRecord]) -> Dict[str, Any]:
    return {**found, "catalog": dict(package.catalog) if package is not None else {}}


def entry_of(
    redis_client: Any, owner: Optional[str], bundle_id: str, *, with_catalog: bool = False
) -> Optional[Dict[str, Any]]:
    """``owner``'s install of ``bundle_id`` as an entry, read by its own keys (what a bundle seat may read)."""
    tenant = registry.normalize_owner(owner)
    install = registry.get_install(redis_client, tenant, bundle_id)
    if install is None:
        return None
    package = registry.get_package(redis_client, tenant, bundle_id, install.bundle_version)
    found = entry([tenant], install, package)
    return _with_catalog(found, package) if with_catalog else found


def entry_for(redis_client: Any, bundle_id: str, tenant_id: Optional[str] = None, *,
              own: bool = False) -> Optional[Dict[str, Any]]:
    """The entry of ``bundle_id`` as this process, or ``tenant_id``, sees it; None when it is not installed.
    ``own`` as for ``installs``."""
    for found in entries(redis_client, tenant_id, own=own):
        if found["bundle_id"] == bundle_id:
            return found
    return None


def catalog_of(owners: List[str], install: InstallRecord, package: Optional[PackageRecord]) -> Dict[str, Any]:
    """A package's content catalog with what a listing filters on."""
    return {
        **(dict(package.catalog) if package is not None else {}),
        "bundle_id": install.name,
        "bundle_version": install.bundle_version,
        "manifest_version": install.manifest_version,
        "targeting": entry_targeting(owners, install),
    }


def catalog(redis_client: Any, bundle_id: str, owner: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The catalog of the version of ``bundle_id`` that ``owner``, or this process, runs."""
    own = owner or process_owner()
    # A process with one registry reads the bundle's rows by name: a bundle seat may read no others.
    found = entry_of(redis_client, own, bundle_id) if own else None
    if found is None:
        found = entry_for(redis_client, bundle_id, owner)
    if found is None:
        return None
    install = registry.get_install(redis_client, found["owner"], bundle_id)
    if install is None:
        return None
    package = registry.get_package(redis_client, found["owner"], bundle_id, install.bundle_version)
    return catalog_of(list(found["tenant_ids"]), install, package)


def catalogs(redis_client: Any, tenant_id: Optional[str] = None, *, own: bool = False) -> Dict[str, Dict[str, Any]]:
    """Bundle id to catalog, for the installs this process, or ``tenant_id``, sees (``own`` as for ``installs``)."""
    out: Dict[str, Dict[str, Any]] = {}
    for found in entries(redis_client, tenant_id, own=own):
        install = registry.get_install(redis_client, found["owner"], found["bundle_id"])
        if install is None:
            continue
        package = registry.get_package(redis_client, found["owner"], found["bundle_id"], install.bundle_version)
        out[found["bundle_id"]] = catalog_of(list(found["tenant_ids"]), install, package)
    return out


def fetch_bytes(redis_client: Any, bundle_id: str, bundle_version: str, owner: Optional[str] = None) -> Optional[bytes]:
    """A package's bytes from ``owner``'s registry, or from the first registry this process reads that holds it.

    Looking through the registries, one whose owner sleeps (and whose work
    this is not) is passed over, never woken; a named ``owner`` is read.
    """
    from motet.core.distributed.tenant_valkey_sleep import asleep_not_woken, skipped_tenant

    if owner:
        return registry.fetch_package_bytes(redis_client, registry.normalize_owner(owner), bundle_id, bundle_version)
    asleep = asleep_not_woken()
    for candidate in read_owners(redis_client):
        if candidate in asleep:
            continue
        try:
            data = registry.fetch_package_bytes(redis_client, candidate, bundle_id, bundle_version)
        except Exception as exc:
            if skipped_tenant(exc, what="bundle_package_bytes", tenant_id=candidate):
                continue
            raise
        if data is not None:
            return data
    return None


def fleet_entry(
    redis_client: Any, bundle_id: str, tenant_ids: Optional[Iterable[str]] = None
) -> Optional[Dict[str, Any]]:
    """``bundle_id`` across every registry that has it installed, whatever this process serves.

    The deployer's view. The entry is the platform's install when there is
    one, else the first tenant's; ``tenant_ids`` are the owners on that
    version and ``other_versions`` the owners on another.
    """
    from motet.core.distributed.tenant_valkey_sleep import awake_only, skipped_tenant

    held = []
    for owner in awake_only(owners_of(redis_client, bundle_id, tenant_ids)):
        try:
            install = registry.get_install(redis_client, owner, bundle_id)
        except Exception as exc:
            if skipped_tenant(exc, what="bundle_fleet_entry", tenant_id=owner):
                continue
            raise
        if install is not None:
            held.append((owner, install))
    if not held:
        return None
    lead_owner, lead = held[0]
    same = [owner for owner, install in held if install.bundle_version == lead.bundle_version]
    found = entry(same, lead, registry.get_package(redis_client, lead_owner, bundle_id, lead.bundle_version))
    found["other_versions"] = {
        owner: install.bundle_version for owner, install in held if install.bundle_version != lead.bundle_version
    }
    return found


def fleet_catalog(redis_client: Any, bundle_id: str, tenant_ids: Optional[Iterable[str]] = None) -> Optional[Dict[str, Any]]:
    """The catalog of ``fleet_entry``'s version."""
    found = fleet_entry(redis_client, bundle_id, tenant_ids)
    if found is None:
        return None
    install = registry.get_install(redis_client, found["owner"], bundle_id)
    package = registry.get_package(redis_client, found["owner"], bundle_id, found["bundle_version"])
    return catalog_of(list(found["tenant_ids"]), install, package) if install is not None else None


def live_workers() -> List[str]:
    """The workers the readiness roster lists as ready; empty when it cannot be read."""
    try:
        from motet.core.distributed.worker_readiness import get_readiness_service

        return sorted(get_readiness_service().get_ready_workers())
    except Exception as exc:
        logger.warning("bundle_live_workers_unreadable", error=str(exc), error_type=type(exc).__name__)
        return []


def reports(redis_client: Any, owner: Optional[str], worker_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """Worker id to its report in ``owner``'s registry, for the workers that have one."""
    found: Dict[str, Dict[str, Any]] = {}
    for worker_id in worker_ids:
        report = registry.get_report(redis_client, owner, worker_id)
        if report is not None:
            found[worker_id] = report
    return found


def _bundle_state(report: Dict[str, Any], bundle_id: str) -> Optional[Dict[str, Any]]:
    held = (report.get("bundles") or {}).get(bundle_id)
    if not isinstance(held, dict):
        return None
    return {
        "bundle_version": held.get("bundle_version", ""),
        "status": held.get("load_status", ""),
        "commands": list(held.get("registered_commands") or []),
        "tools": list(held.get("registered_tools") or []),
        "loaded_at": held.get("loaded_at", ""),
        "generation": report.get("generation", ""),
        **({"error": held["error"]} if held.get("error") else {}),
    }


def _worker_state(redis_client: Any, bundle_id: str, owners: Iterable[str]) -> Dict[str, Any]:
    """What each live worker holds of ``bundle_id``, from ``owners``' reports.

    A sweep: an owner whose Valkey sleeps runs no worker, so it is skipped
    and never woken, whatever work asks (a publish's report).
    """
    from motet.core.distributed.tenant_valkey_sleep import awake_only, skipped_tenant, sweeping

    state: Dict[str, Any] = {}
    workers = live_workers()
    with sweeping():
        for owner in awake_only(owners):
            try:
                held_reports = reports(redis_client, owner, workers)
            except Exception as exc:
                if skipped_tenant(exc, what="bundle_worker_state", tenant_id=owner):
                    continue
                raise
            for worker_id, report in held_reports.items():
                held = _bundle_state(report, bundle_id)
                if held is not None:
                    state[worker_id] = held
    return state


def worker_states(redis_client: Any, bundle_ids: Iterable[str], tenant_id: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """``worker_state`` for each of ``bundle_ids``, reading each live worker's report once."""
    states: Dict[str, Dict[str, Any]] = {bundle_id: {} for bundle_id in bundle_ids}
    workers = live_workers()
    for owner in read_owners(redis_client, tenant_id):
        for worker_id, report in reports(redis_client, owner, workers).items():
            for bundle_id, state in states.items():
                held = _bundle_state(report, bundle_id)
                if held is not None:
                    state[worker_id] = held
    return states


def every_worker_state(redis_client: Any, bundles: Iterable[Tuple[str, str]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """``worker_state`` for each (owner, bundle id), from the owner's own registry.

    A sweep, as ``_worker_state``: an owner whose Valkey sleeps runs no
    worker, so it is skipped and never woken. Each report is read once.
    """
    from motet.core.distributed.tenant_valkey_sleep import awake_only, skipped_tenant, sweeping

    states: Dict[Tuple[str, str], Dict[str, Any]] = {key: {} for key in bundles}
    workers = live_workers()
    with sweeping():
        for owner in awake_only(sorted({owner for owner, _bundle_id in states})):
            try:
                held_reports = reports(redis_client, owner, workers)
            except Exception as exc:
                if skipped_tenant(exc, what="bundle_worker_state", tenant_id=owner):
                    continue
                raise
            for (state_owner, bundle_id), state in states.items():
                if state_owner != owner:
                    continue
                for worker_id, report in held_reports.items():
                    held = _bundle_state(report, bundle_id)
                    if held is not None:
                        state[worker_id] = held
    return states


def fleet_worker_state(redis_client: Any, bundle_id: str) -> Dict[str, Any]:
    """Live worker id to what it holds of ``bundle_id``, from the reports in every registry."""
    return _worker_state(redis_client, bundle_id, sorted({PLATFORM_TENANT_ID, *registry.registry_owners(redis_client)}))


def worker_state(redis_client: Any, bundle_id: str, tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """Live worker id to what it holds of ``bundle_id``, across the owners ``tenant_id``, or this process, sees."""
    return _worker_state(redis_client, bundle_id, read_owners(redis_client, tenant_id))


BUNDLE_INSTALLED = "installed"
BUNDLE_STARTING = "starting"
BUNDLE_FAILED = "failed"


def bundle_state(state_by_worker: Dict[str, Any], bundle_version: str) -> Dict[str, str]:
    """One state for an organization's install: ``installed``, ``starting`` or ``failed`` with the reason.

    ``state_by_worker`` is ``worker_state``'s answer. A worker that loaded the
    installed version makes it installed; one that failed to load it, with
    none loaded, makes it failed (its error is the reason); reports of other
    versions only are starting. No report at all is installed: a hosted
    bundle's seat sleeps between calls and starts it on the next one.
    """
    held = [h for h in state_by_worker.values() if isinstance(h, dict)]
    current = [h for h in held if not bundle_version or h.get("bundle_version") == bundle_version]
    if any(h.get("status") == "loaded" for h in current) or not held:
        return {"state": BUNDLE_INSTALLED, "state_error": ""}
    failed = [h for h in current if h.get("status") == "failed"]
    if failed:
        return {"state": BUNDLE_FAILED, "state_error": str(failed[0].get("error") or "It did not start")[:300]}
    return {"state": BUNDLE_STARTING, "state_error": ""}


def history(redis_client: Any, bundle_id: str, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """What happened to ``bundle_id`` in the registries ``tenant_id``, or this process, sees, oldest first."""
    found: List[Dict[str, Any]] = []
    for owner in read_owners(redis_client, tenant_id):
        found.extend({**item, "owner": owner} for item in registry.history(redis_client, owner, bundle_id))
    return sorted(found, key=lambda item: float(item.get("at") or 0))


def claimed_source(redis_client: Any, publisher: Optional[str], bundle_id: str) -> str:
    """What ``publisher`` publishes ``bundle_id`` from; empty when it has no claim."""
    raw = redis_client.get(registry.claim_key(publisher, bundle_id))
    return redis_text(raw)


def bundle_of_source(redis_client: Any, publisher: Optional[str], source_fingerprint: str) -> Optional[str]:
    """The bundle ``publisher`` publishes from ``source_fingerprint``, or None."""
    raw = redis_client.hget(registry.sources_key(publisher), source_fingerprint)
    if not raw:
        return None
    return redis_text(raw)


claim_source = registry.claim_source
release_claim = registry.release_claim


__all__ = [
    "BUNDLE_FAILED",
    "BUNDLE_INSTALLED",
    "BUNDLE_STARTING",
    "FOLLOW_LATEST",
    "FOLLOW_PIN",
    "bundle_of_source",
    "bundle_state",
    "worker_states",
    "catalog",
    "catalogs",
    "claim_source",
    "claimed_source",
    "entries",
    "entry",
    "entry_for",
    "entry_of",
    "entry_targeting",
    "fetch_bytes",
    "fleet_catalog",
    "fleet_entry",
    "fleet_worker_state",
    "live_workers",
    "history",
    "install_owners",
    "installs",
    "known_tenants",
    "owners_of",
    "package_listing",
    "process_owner",
    "read_owners",
    "release_claim",
    "tenant_ids_of",
    "reports",
    "worker_state",
]
