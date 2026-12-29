"""
Motet - Bundle Deployment Commands

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Distributed commands for the bundle-based deployment pipeline.
    All commands in this module are the platform component and run
    exclusively on the platform worker (Compose service ``platform``).

    Command hierarchy:
    - core.deploy_bundle:   Top-level orchestrator (fetch → validate → publish → reload)
    - core.deploy_bundle_upload: Deploy from uploaded zip (no git; lint → publish → reload)
    - core.validate_bundle_upload: Validate (lint-only) uploaded zip; streams SSE lint events
    - core.validate_bundle: Fetch from git + run lint gate; streams SSE lint events
    - core.publish_bundle:  Store the package, install it, wait for the workers to converge
    - core.hot_deploy_bundle: Dev-only shared-path hot deploy (no artifact publish)
    - core.undeploy_bundle: Uninstall; wait for the workers to drop it; cancel schedules;
      delete the bundle's credential space in each tenant that leaves
    - core.withdraw_bundle: The platform withdraws a package version from its publisher's
      registry; tenants that run it keep running, marked ``withdrawn``
    - core.rollback_bundle: Re-publish a stored prior artifact (skip fetch + lint)
    - core.propagate_bundle: Have each owner's workers converge on its installed version again
    - core.set_declared_schedules: An organization's project and overrides for an app package's
      declared schedules, then its schedules reconciled to them
    - core.set_bundle_seats: An organization's size class and seat count for a package it runs
      (``seat_settings``), then its MCP server instances started over on the new class

    No command carries a bundle to a worker. A deploy writes the install,
    advances the owner's generation and sends ``bundle_registry_changed``
    on the owner's event channel (``bundle_converge._notify``); each worker
    syncs itself (``bundle_reload.sync_installs``) and writes its report row;
    the deploy waits for the live workers it expects (``bundle_converge._converge``,
    ``MOTET_BUNDLE_CONVERGE_TIMEOUT_SECONDS``, default 60). The bundle's
    source in the discovery catalogs (``bundle_discovery.publish_version``)
    is built from the version's catalog and files (``catalog_descriptors``:
    a hosted bundle's describe output, its workflows and its skills)
    and written in every installing owner's catalog, with or without a live
    worker. A catalog whose source the publish could not write (its lock
    held, or the apply failed) is named in ``discovery_failed`` and makes
    the deploy ``degraded``; propagate writes it again. Undeploy withdraws
    the source. ``republish_tenant_discovery`` writes a tenant's own
    installs' sources from the records (a tenant whose source intents were
    lost); ``entry_discovery`` is the descriptors both read.

    An installed mcp bundle version reaches its tenants' workers
    through the platform's installed-servers projection
    (``motet.core.bundles.mcp_installs``, written with the name index on
    every registry change); each tenant's running workers are told what changed.

    A hosted bundle (its catalog's ``hosted``: it ships command or tool
    modules, or declares ``config/exec.yaml`` ``worker_requirements_path``;
    one with no requirements gets its SDK alone) installs for the tenants it
    names, or, published by the platform naming none, as a shared install
    every tenant follows: publish then starts no bundle seat, and each
    tenant's seat is woken on first use (a running one is brought to the
    new pin at publish, a parked one re-mints itself when it wakes). An install or rollback of a stored version keeps the
    image that version was published with; a new version's image comes
    from the publisher's image index when its content key is there (no
    build, the same pin), else it is built and indexed; an exec image (a
    skill workspace's) is looked up and indexed the same way. Publish runs the
    bundle process in describe mode inside that image and stores its
    command and tool descriptors in the catalog (``hosted_descriptors``),
    starts each targeted tenant's bundle seat on the new pin
    (``ensure_bundle_seat``), then waits for every live targeted worker in
    one round: the bundle seats start the process, the standard workers
    register the descriptors as proxies. A publish whose bundle seats did
    not load the bundle fails. Hot deploy goes by type, possible when no
    image has to change: an ``app`` bundle always; a ``tools`` bundle keeps
    the published worker image while its worker requirements and its
    runtime are unchanged and describes the new tree in it the same way; a ``skills`` bundle keeps
    the published exec image while its exec requirements are unchanged
    (``_hot_deploy_pinned_skills_exec``); each refuses otherwise.

    Catalog extraction (``bundle_catalog``) names the commands and tools;
    their descriptions and Pydantic JSON Schemas are the descriptors the
    bundle's own ``describe`` produced in its image at publish, which the
    manage/API command list reads without loading the bundle.
    Bundle ``config/surfaces.yaml`` entries (``id``, ``display_name``,
    ``description``) are validated at publish time and set in each owner's
    surface catalog as ``<bundle>.<id>`` by publish, hot deploy and
    propagate (undeploy removes them): the platform is the catalogs' one
    writer. An app bundle's declared schedules (``schedules/<name>.yaml``)
    are reconciled the same way in each installing organization
    (``declared_schedules.reconcile``, with the install's project and
    overrides; undeploy cancels them) and reported as
    ``declared_schedules``.

Dependencies:
    - motet.core.commands.decorator / motet: @motet.command, get_motet_context
    - motet.core.bundles.deploy_models: command-data models, BundleTargeting,
      BundleDeployStatus, BundleDeployError and the size limits
    - motet.core.bundles.bundle_git: ref resolve, file fetch, repo credentials, source fingerprint
    - motet.core.bundles.bundle_manifest: manifest parse and name check, agents and surfaces config
    - motet.core.bundles.bundle_artifact: package pack and read, uploaded zip read
    - motet.core.bundles.bundle_registry_ops: publisher, installs, refusals, install status
    - motet.core.bundles.bundle_catalog: catalog extraction, schema merge, catalog store and reads
    - motet.core.bundles.bundle_converge: notify, wait for the workers' reports, live targeted workers
    - motet.core.bundles.bundle_discovery: the bundle's source in the discovery catalogs
    - motet.core.bundles.catalog_descriptors: a version's discovery descriptors from its catalog and files
    - motet.core.distributed.worker_readiness: Worker heartbeat / live-worker detection
    - pydantic: Data validation
    - motet.core.bundles.bundle_lint: AST/YAML/skills/exec lint helpers (issue #158)
    - hashlib: bundle version hashing (package bytes and local trees)

Usage:
    from motet.core.bundles.deploy import (
        deploy_bundle, validate_bundle, publish_bundle,
        undeploy_bundle, rollback_bundle, propagate_bundle, withdraw_bundle,
    )
    from motet.core.bundles.deploy_models import (
        DeployBundleData, BundleTargeting, BundleDeployStatus,
    )

Notes:
    - Installing a server that acts as the organization writes its use of
      the organization's entry in the installer's name and project when the
      installer is a person of that organization
      (``_organization_entry_uses``); uninstalling a bundle forgets the
      organization-entry shares of the principals it declared
      (``_forget_lockbox_shares``) and the organization's use records for
      its server (``_forget_organization_server_uses``; owners whose
      records stay are named in the result as
      ``organization_uses_not_forgotten``, and the next install of the
      name forgets them first).
    - Publish lints and extracts a catalog as its publisher
      (``bundle_lint.publishing_as``), so a version may name the publishing
      organization's own Lockbox services; publish and install refuse such a
      version for any other tenant (``_refuse_organization_entries_elsewhere``).
    - Lint/AST helpers extracted to bundle_lint.py (issue #158).
    - Every command here is the platform component (``motet.core.workers.components``).
    - ``depends_on`` (``motet.core.bundles.dependencies``): an uninstall is
      refused while an owner's installed package depends on the bundle
      (``with_dependents`` removes those too); an install or rollback is
      refused while a dependency is not installed (``with_dependencies``
      installs them first on an install); a publish installs anyway and
      reports ``missing_dependencies``, warning for a new version.
    - An install's refusals (``_install_checks``: another publisher's
      package under the name, the namespace, publishable; then the seat
      settings and budget) run for the asked-for package and for each
      dependency it plans before anything is installed; the publish the
      install runs checks its owners again, as every publish does.
    - Publish and hot deploy end an install the same way
      (``_converge_install``): the missing dependencies, the surfaces and
      declared schedules, a hosted bundle's seats, one converge round, the
      discovery source and the install status. Hot deploy registers the
      surfaces after the workers converge and refuses when no worker is
      live or no bundle seat loaded the bundle; publish fails the status
      instead. ``publish_bundle`` runs in stages: the refusals, the stored
      version, the images, the MCP server's pin and tool list, the pinned
      catalog (written once, before the install copies it), the install.
    - An install of a tools package and ``core.set_bundle_seats`` are refused
      when the package's own seats and the organization's seats that always
      run would pass its seat budget (``seat_budget.fixed_budget_problem``).
    - A publish writes the package version into the publisher's bundle
      registry and installs it for the owners its targeting names
      (``bundle_registry``, ``registry_views``): the tenants named, or the
      platform as a shared install with every known tenant following it.
    - Package bytes are in the artifact store under the owner's tenant;
      the store's size limit applies, under the 100 MB hard limit here.
    - A version is kept while an install names it, and the newest
      MOTET_BUNDLE_ARTIFACT_RETENTION (default 5) others beside it.
    - Undeploy, rollback and propagate act on every owner that has the
      bundle installed, or on the ``tenant_ids`` they are given.
    - A package's identity is (publisher, name, version). ``publisher`` on
      each command's data names the registry a publish writes into or an
      install reads from (the API sets it: a tenant's admin its own, the
      platform's any); a tenant holds one install per name, so another
      publisher's package under it is refused before anything is built.
      ``available_to`` names who may install a version (``*`` for every
      tenant); a tenant's publish that names no one is private to it.
    - Every publisher publishes every type, where the stack can run it
      (``_require_publishable``): a ``tools`` bundle needs a stack that
      hosts bundles; a tenant's ``app`` or ``skills`` bundle is refused on a
      stack whose standard workers serve more than one tenant with bundles;
      a tenant's ``mcp`` bundle is a remote server or a stdio server from a
      ``source`` (``mcp.tenant_servers``), published with its reviewed tools
      under an id the platform does not use. It runs in publish,
      validate, upload before lint, hot deploy and the install or rollback
      of a stored version, before anything is built or stored.
    - An ``mcp`` bundle's server image is pinned by digest at publish
      (``bundle_image_build.pin_mcp_server_image``; a tenant's server from
      a PyPI or npm package is built first, ``mcp.package_build``, and its
      build kept in the catalog as ``server_build``) and, on Firecracker,
      exported into the version's bundle disk; hot deploy refuses an
      ``mcp`` bundle. A remote server has no image: its stored tool list
      is its reviewed tools, which the API checks against the server's
      listing just before it publishes. Its server id must
      be one no other namespace could claim (``namespaces``). Its tool
      list is taken once at publish in an MCP server seat and stored
      with the version (``mcp_listing``); a server that does not list fails
      the publish.
    - A package's catalog may include ``exec`` from optional config/exec.yaml.
    - A worker that is not live, or does not report within the converge
      timeout, is ``pending``; it converges on its own when it next syncs.
      The deploy's status counts it with the failed workers.
    - A private repo's token reaches git (``bundle_git``) as an ``Authorization: Basic`` header
      scoped to the repo URL's https origin, through ``GIT_CONFIG_COUNT`` /
      ``GIT_CONFIG_KEY_n`` / ``GIT_CONFIG_VALUE_n`` (git 2.31+), never in argv
      or the URL. A token with an ``ssh://``, ``git@`` or ``http://`` URL is
      refused. Git stderr in errors and logs has the token redacted.
"""

from __future__ import annotations

import hashlib
import base64
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from motet import motet

import structlog
from motet_sdk.bundle_types import TYPE_MCP, TYPE_SKILLS, TYPE_TOOLS, declared_namespace, declared_type

from motet.core.commands.decorator import get_motet_context
from motet.core.utils.env import env_flag
from motet.core.bundles.deploy_models import (
    BUNDLE_SIZE_LIMIT_BYTES,
    BUNDLE_SIZE_WARN_BYTES,
    BundleDeployError,
    BundleDeployStatus,
    BundleSeatsData,
    BundleTargeting,
    DeclaredSchedulesData,
    DeployBundleData,
    DeployBundleUploadData,
    HotDeployBundleData,
    InstallBundleData,
    McpInstallReview,
    PropagateBundleData,
    PublishBundleData,
    RollbackBundleData,
    UndeployBundleData,
    ValidateBundleData,
    ValidateBundleUploadData,
    WithdrawBundleData,
)
from motet.core.bundles.bundle_git import (
    _compute_source_fingerprint,
    _fetch_bundle_files,
    _repo_credentials,
    _resolve_ref_and_tree_sha,
    tenant_repo_rules,
)
from motet.core.bundles.bundle_manifest import (
    _parse_and_validate_manifest,
    _register_bundle_surfaces,
)
from motet.core.bundles.bundle_artifact import (
    _artifact_to_bundle_files,
    _package_artifact,
    _zip_to_bundle_files,
)
from motet.core.bundles.dependencies import DEPENDS_ON_VERSIONS
from motet.core.bundles.namespaces import refuse_namespace_claim, refuse_namespace_installs
from motet.core.bundles.bundle_registry_ops import (
    _available_to,
    _fetch_artifact,
    _install_published,
    _installed_at,
    _lookup_bundle_id_by_source,
    _publisher,
    _refuse_other_publishers_installs,
    _refuse_withdrawn,
    _set_install_status,
    _validate_namespace_ownership,
)
from motet.core.bundles.bundle_catalog import (
    _extract_bundle_catalog,
    _get_catalog,
    _store_catalog,
)
from motet.core.distributed.tenant_keys import normalize_tenant_id
from motet.core.bundles.bundle_converge import (
    _converge,
    _expectation,
    _notify,
    _report_owners,
    _resolve_live_targeted_workers,
    _status_of,
)

logger = structlog.get_logger(__name__)


# Lint helpers live in bundle_lint.py (issue #158); re-exported for call sites.
from motet.core.bundles.bundle_lint import (  # noqa: E402
    _ENV_REQUIRE_DIGEST_PINNED_PUBLISH,
    _collect_lint_errors,
    publishing_as,
    _fatal_lint_errors,
    _lint_bundle,
)

# The extracted catalog's keys about the row, not the version's content, which a stored catalog leaves out.
_CATALOG_ROW_KEYS = ("bundle_id", "bundle_version", "targeting", "extracted_at")

# ---------------------------------------------------------------------------
# Publish digest pinning (ADR-0100) — stays with deploy/publish path
# ---------------------------------------------------------------------------


def _digest_pinning_enforced() -> bool:
    return env_flag(_ENV_REQUIRE_DIGEST_PINNED_PUBLISH)


def _is_oci_ref_digest_pinned(ref: str) -> bool:
    """Return True iff ``ref`` is of the form ``name@sha256:<64hex>`` (ADR-0100 §rule 2).

    Empty / whitespace-only / unset refs return True (caller decides whether
    absence is allowed — e.g. a tier-only bundle has no concrete ref to pin).
    """
    ref = (ref or "").strip()
    if not ref:
        return True
    if "@sha256:" not in ref:
        return False
    digest = ref.split("@sha256:", 1)[1]
    return len(digest) == 64 and all(c in "0123456789abcdef" for c in digest.lower())


def _enforce_publish_digest_pinning(bundle_id: str, exec_meta: Dict[str, Any]) -> None:
    """Hard-fail publish when enforcement is on and ``exec.oci_image_ref`` is
    set to a mutable tag. Called *after* the deployer build hook so a deployer
    rewrite of a bundle-supplied mutable tag still passes — this only catches
    operators who:

    1. Bundle-pinned with a mutable tag (deployer build is a no-op when bundle
       declares any ``oci_image_ref``).
    2. Have the deployer build disabled and pre-pinned the catalog row out of band.

    A bundle that declared no ``oci_image_ref`` at all (e.g. tier-only) is
    NOT rejected here — the exec image merge path handles the empty case
    according to the worker's own backend rules.
    """
    if not _digest_pinning_enforced():
        return
    ref = (exec_meta or {}).get("oci_image_ref", "") or ""
    ref = ref.strip()
    if not ref:
        return
    if _is_oci_ref_digest_pinned(ref):
        return
    raise BundleDeployError(
        "Publish rejected: catalog.exec.oci_image_ref must be digest-pinned "
        "(name@sha256:<64hex>) when MOTET_REQUIRE_DIGEST_PINNED_PUBLISH=true. "
        "Either pin the bundle to a digest or enable the deployer-side build "
        "(MOTET_DEPLOYER_BUILD_ENABLED=true) so Motet pins it for you.",
        details={
            "bundle_id": bundle_id,
            "oci_image_ref": ref,
            "rule": "ADR-0100 §rule 2",
        },
    )


def _catalog_tenants_for_bundle(targeting: Optional[BundleTargeting]) -> List[Optional[str]]:
    """The catalogs that receive this bundle's discovery snapshot: each targeted tenant's, or None for the platform's.

    The platform owner's catalog is the shared platform catalog (``bundle_discovery.scope_of_owner``), which every
    tenant's seats receive as a blob, never a tenant catalog named ``platform``."""
    from motet.core.bundles.bundle_discovery import scope_of_owner

    if targeting is not None:
        ids = [scope_of_owner(t) for t in (targeting.tenant_ids or []) if normalize_tenant_id(t)]
        if ids:
            return list(dict.fromkeys(ids))
    return [None]


def _version_discovery(bundle_id: str, catalog: Optional[Dict[str, Any]],
                       bundle_files: Dict[str, bytes]) -> List[Dict[str, Any]]:
    """The version's discovery descriptors from its catalog and files (``catalog_descriptors``)."""
    from motet.core.bundles.catalog_descriptors import version_descriptors

    return version_descriptors(bundle_id, dict(catalog or {}), bundle_files)


def _publish_bundle_discovery(
    bundle_id: str,
    targeting: Optional[BundleTargeting],
    *,
    bundle_version: str,
    owners: List[str],
    descriptors: List[Dict[str, Any]],
    redis_client: Any = None,
) -> Dict[str, str]:
    """Publish ``bundle:{id}`` in every installing owner's catalog and every targeted one (``bundle_discovery``).

    The descriptors are built from the version's catalog and files, so no
    worker is needed: a shared install's followers find the bundle before
    any seat of theirs loads it. The outcome per catalog (``""`` is the
    platform's); a ``busy`` or ``failed`` one is the deploy's to report,
    and the next publish or propagate of the version tries again.
    """
    from motet.core.bundles import bundle_discovery

    if redis_client is None:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        redis_client = get_sync_redis_client(bundle_discovery.REDIS_CLIENT_ID)
    scopes = list(dict.fromkeys([*_catalog_tenants_for_bundle(targeting),
                                 *(bundle_discovery.scope_of_owner(o) for o in owners)]))
    outcomes: Dict[str, str] = {}
    for tenant_id in scopes:
        outcome = bundle_discovery.publish_version(
            redis_client, tenant_id, bundle_id, bundle_version, descriptors,
            wait_seconds=bundle_discovery.DEPLOY_LOCK_WAIT_SECONDS, writer="deploy",
        )
        outcomes[tenant_id or ""] = outcome
        logger.info("publish_bundle_discovery_source", bundle_id=bundle_id, bundle_version=bundle_version,
                    tenant_id=tenant_id, outcome=outcome, descriptor_count=len(descriptors))
    return outcomes


def _discovery_failed(bundle_id: str, outcomes: Dict[str, str]) -> List[str]:
    """The catalogs whose source the publish did not write (lock held, or the apply failed); logged as an error."""
    from motet.core.bundles import bundle_discovery

    failed = sorted(scope or "platform" for scope, outcome in outcomes.items()
                    if outcome in (bundle_discovery.BUSY, bundle_discovery.FAILED))
    if failed:
        logger.error("publish_bundle_discovery_incomplete", bundle_id=bundle_id, catalogs=failed,
                     outcomes=outcomes)
    return failed


def _discovery_changed(outcomes: Dict[str, str]) -> bool:
    from motet.core.bundles import bundle_discovery

    return any(outcome == bundle_discovery.PUBLISHED for outcome in outcomes.values())


def _withdraw_bundle_discovery(
    bundle_id: str,
    targeting: Optional[BundleTargeting],
    owners: List[str],
    redis_client: Any = None,
) -> List[Optional[str]]:
    """Tombstone ``bundle:{id}`` in the targeted catalogs and every catalog of ``owners`` that holds it; the catalogs."""
    from motet.core.bundles import bundle_discovery

    if redis_client is None:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        redis_client = get_sync_redis_client(bundle_discovery.REDIS_CLIENT_ID)
    scopes = list(dict.fromkeys([
        *_catalog_tenants_for_bundle(targeting),
        *(s for s in (bundle_discovery.scope_of_owner(o) for o in owners)
          if bundle_discovery.has_source(s, bundle_id)),
    ]))
    for tenant_id in scopes:
        outcome = bundle_discovery.withdraw(redis_client, tenant_id, bundle_id)
        logger.info("withdraw_bundle_discovery_source", bundle_id=bundle_id, tenant_id=tenant_id, outcome=outcome)
    return scopes


def _read_bundle_files_local(root: Path) -> Dict[str, bytes]:
    """Read local bundle files into {relative_path: bytes}."""
    files: Dict[str, bytes] = {}
    for fp in root.rglob("*"):
        if fp.is_file() and not {".git", "__pycache__", "node_modules"} & set(fp.relative_to(root).parts):
            rel = str(fp.relative_to(root))
            files[rel] = fp.read_bytes()
    return files


def _compute_bundle_version_local(bundle_files: Dict[str, bytes]) -> str:
    """Compute deterministic content hash for a local bundle source tree."""
    digest = hashlib.sha256()
    for rel_path in sorted(bundle_files.keys()):
        digest.update(rel_path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(bundle_files[rel_path])
        digest.update(b"\0")
    return digest.hexdigest()


def _is_hot_deploy_enabled() -> bool:
    """Return True if dev-only hot deploy mode is enabled via env flag."""
    return env_flag("MOTET_ENABLE_HOT_DEPLOY")


# ---------------------------------------------------------------------------
# Deployer worker commands
# ---------------------------------------------------------------------------

def _require_platform_caller(motet: Any, command: str) -> None:
    """Deploy commands run only under the platform tenant: they write bundle code onto other workers."""
    from motet.core.tenancy.caller import require_platform_caller

    require_platform_caller(motet, command)


@motet.command(
    description="Deploy a bundle from git: validate, publish artifact, and reload on targeted workers.",
    timeout_seconds=960,
)
def deploy_bundle(data: DeployBundleData, motet: Any = None) -> Dict[str, Any]:
    """
    Top-level bundle deployment orchestrator (ADR-0071).

    Calls core.validate_bundle (fetch + lint) then core.publish_bundle
    (artifact store + worker reload dispatch). Returns deploy job metadata
    including bundle_id, bundle_version, and per-worker ack status.
    """
    _require_platform_caller(motet, "core.deploy_bundle")
    motet = get_motet_context()


    logger.info(
        "deploy_bundle_start",
        repo_url=data.repo_url,
        branch=data.branch,
        path=data.path,
    )

    # Step 1: validate (fetch + lint + no-op detection).
    # conversation_id propagates automatically to child commands via motet.do().
    validated = _do_child(
        motet, validate_bundle,
        ValidateBundleData(
            repo_url=data.repo_url,
            branch=data.branch,
            path=data.path,
            targeting=data.targeting,
            repo_creds_path=data.repo_creds_path,
            caller_tenant=data.caller_tenant,
            publisher=data.publisher,
        ),
    )

    # No-op: content unchanged
    if validated.get("deploy_status") == BundleDeployStatus.NO_CHANGE.value:
        return validated

    # Step 2: publish (artifact store + worker reload)
    # validate_bundle returns artifact_b64 (base64-encoded) for JSON-safe transport
    result = _do_child(
        motet, publish_bundle,
        PublishBundleData(
            bundle_id=validated["bundle_id"],
            bundle_version=validated["bundle_version"],
            bundle_ref=validated["bundle_ref"],
            source_fingerprint=validated["source_fingerprint"],
            artifact_b64=validated["artifact_b64"],
            targeting=data.targeting,
            manifest_version=validated.get("manifest_version"),
            catalog=validated.get("catalog"),
            publisher=data.publisher,
            available_to=list(data.available_to),
        ),
    )

    logger.info(
        "deploy_bundle_complete",
        bundle_id=validated["bundle_id"],
        bundle_version=validated["bundle_version"],
        deploy_status=result.get("deploy_status"),
        acked_workers=result.get("acked_workers"),
        failed_workers=result.get("failed_workers"),
    )
    return result


@motet.command(
    description="Dev-only: hot-deploy a bundle from a shared local filesystem path without the full publish pipeline.",
    timeout_seconds=120,
)
def hot_deploy_bundle(data: HotDeployBundleData, motet: Any = None) -> Dict[str, Any]:
    """
    Dev-only local hot deploy from a shared filesystem path.

    Reads the local bundle source, optionally lints, computes a local content
    hash, records a hot install (workers copy the tree from the path) and
    waits for the live targeted workers to converge on it.
    """
    _require_platform_caller(motet, "core.hot_deploy_bundle")
    if not _is_hot_deploy_enabled():
        raise BundleDeployError(
            "Hot deploy mode is disabled. Set MOTET_ENABLE_HOT_DEPLOY=true in local environments.",
            details={"env_var": "MOTET_ENABLE_HOT_DEPLOY"},
        )

    motet = get_motet_context()
    redis_client = motet.redis
    if redis_client is None:
        raise BundleDeployError("Redis client unavailable", details={})
    bundle_root = Path(data.bundle_path).resolve()
    if not bundle_root.exists() or not bundle_root.is_dir():
        raise BundleDeployError(
            f"Hot deploy bundle path does not exist or is not a directory: {bundle_root}",
            details={"bundle_path": str(bundle_root)},
        )

    bundle_files = _read_bundle_files_local(bundle_root)
    if not bundle_files:
        raise BundleDeployError("Bundle path is empty — no files found", details={"bundle_path": str(bundle_root)})

    manifest, bundle_id = _parse_and_validate_manifest(bundle_files)

    if data.lint:
        with publishing_as(_publisher(data)):
            lint_passed, all_errors = _lint_bundle(bundle_files)
        fatal_errors = [e for e in all_errors if e.severity == "error"]
        if not lint_passed:
            raise BundleDeployError(
                "Bundle lint failed",
                details={"lint_errors": [e.model_dump() for e in fatal_errors]},
            )

    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import registry_views as views

    bundle_version = _compute_bundle_version_local(bundle_files)
    source_fingerprint = f"hot:{bundle_root}"
    publisher = _publisher(data)
    named = views.tenant_ids_of(data.targeting)
    if _installed_at(redis_client, bundle_id, bundle_version, data.targeting):
        # Same content: the workers converge on what is installed (a
        # restarted one registers it again), and nothing is written.
        owners_now = views.owners_of(redis_client, bundle_id, named)
        live_workers = _resolve_live_targeted_workers(redis_client, data.targeting, bundle_id=bundle_id,
                                                      owners=owners_now)
        converged = _converge(redis_client, bundle_id=bundle_id, owners=owners_now,
                              expect=_expectation(redis_client, bundle_id, live_workers, bundle_version),
                              reason="hot_deploy")
        return {
            "deploy_status": BundleDeployStatus.NO_CHANGE.value,
            "bundle_id": bundle_id,
            "bundle_version": bundle_version,
            "bundle_path": str(bundle_root),
            "acked_workers": converged["acked"],
            "failed_workers": converged["failed"],
            "pending_workers": converged["pending"],
            "skipped_workers": [],
            "catalog": views.fleet_catalog(redis_client, bundle_id, named) or {},
            "worker_state": views.fleet_worker_state(redis_client, bundle_id),
        }

    with publishing_as(publisher):
        catalog = _extract_bundle_catalog(bundle_id, bundle_files)
    _require_publishable(bundle_id, catalog, publisher)
    if declared_type(catalog) == TYPE_MCP:
        raise BundleDeployError(
            f"Bundle '{bundle_id}' is refused: an mcp bundle is published, not hot deployed (an image server's "
            "image is pinned at publish, a remote server's tools are stored at publish); publish it",
            details={"bundle_id": bundle_id, "type": TYPE_MCP},
        )
    from motet.core.bundles.hosting import catalog_is_hosted

    # Hot deploy by type: possible when no image has to change. An app bundle has none; a tools or
    # skills bundle keeps the image publish pinned while its requirements are unchanged (mcp bundles are
    # refused above).
    hosted = catalog_is_hosted(catalog)
    if hosted:
        # Code-only edits: the new code describes itself in the pinned
        # worker image, so the catalog carries its descriptors before the
        # seats reload.
        catalog["exec"] = _hot_deploy_pinned_exec(redis_client, bundle_id, catalog.get("exec") or {}, named)
        catalog.update(_describe_hosted(bundle_id, str(catalog["exec"].get("worker_image_ref") or ""), bundle_files))
    elif declared_type(catalog) == TYPE_SKILLS and catalog.get("exec"):
        # SKILL.md and scripts are files placed in the workspace on every call; the exec image stays.
        catalog["exec"] = _hot_deploy_pinned_skills_exec(redis_client, bundle_id, catalog["exec"], named)

    # A hot install has a record and no stored bytes: workers read the path.
    hot_owners = views.publish_owners(publisher, named)
    _refuse_other_publishers_installs(redis_client, bundle_id, publisher, hot_owners)
    refuse_namespace_claim(redis_client, bundle_id=bundle_id, publisher=publisher, catalog=catalog,
                           available_to=_available_to(publisher, data.targeting, data.available_to))
    refuse_namespace_installs(redis_client, bundle_id=bundle_id, publisher=publisher, catalog=catalog,
                              owners=hot_owners)
    from motet.core.bundles.dependencies import depends_on_versions

    # Stored as a publish stores it (``_store_catalog``): the version's content, without the row's own keys.
    catalog = {**{k: v for k, v in catalog.items() if k not in _CATALOG_ROW_KEYS},
               DEPENDS_ON_VERSIONS: depends_on_versions(redis_client, publisher, catalog)}
    registry.publish_package(
        redis_client, owner=publisher, name=bundle_id, bundle_version=bundle_version, artifact_bytes=None,
        manifest_version=str((manifest or {}).get("version") or "") if isinstance(manifest, dict) else "",
        source_fingerprint=source_fingerprint, catalog=catalog, mode=registry.MODE_HOT,
        published_by=str(getattr(motet, "principal_id", "") or ""),
        available_to=_available_to(publisher, data.targeting, data.available_to),
    )
    views.claim_source(redis_client, publisher, bundle_id, source_fingerprint)
    installed = _install_published(
        redis_client, motet, bundle_id=bundle_id, bundle_version=bundle_version, targeting=data.targeting,
        publisher=publisher, live_tenants=_live_product_tenants(),
    )
    owners: List[str] = installed["owners"]
    converged = _converge_install(
        redis_client, motet, bundle_id=bundle_id, bundle_version=bundle_version, catalog=catalog,
        version_files=bundle_files, targeting=data.targeting, owners=owners, reason="hot_deploy",
        warn_missing=True, strict=True, details={"bundle_path": str(bundle_root)},
    )

    return {
        "deploy_status": converged["status"],
        "bundle_id": bundle_id,
        "bundle_version": bundle_version,
        "bundle_path": str(bundle_root),
        "installed_for": owners,
        "kept_their_version": installed["pinned"],
        "missing_dependencies": converged["missing_dependencies"],
        "acked_workers": converged["acked"],
        "failed_workers": converged["failed"],
        "pending_workers": converged["pending"],
        "skipped_workers": [],
        "discovery_failed": converged["discovery_failed"],
        "catalog": views.fleet_catalog(redis_client, bundle_id, named) or {},
        "worker_state": views.fleet_worker_state(redis_client, bundle_id),
    }


UPLOAD_SOURCE_FINGERPRINT = "upload"


def _uploaded_files(zip_b64: str) -> Dict[str, bytes]:
    """An uploaded zip's files, refused past the 100 MB upload limit or when it is not a bundle zip."""
    zip_bytes = base64.b64decode(zip_b64)
    if len(zip_bytes) > BUNDLE_SIZE_LIMIT_BYTES:
        raise BundleDeployError(
            f"Upload exceeds 100MB limit ({len(zip_bytes) // (1024 * 1024)} MB).",
            details={"upload_kb": len(zip_bytes) // 1024},
        )
    try:
        return _zip_to_bundle_files(zip_bytes)
    except ValueError as e:
        raise BundleDeployError(str(e), details={}) from e


def _source_catalog(redis_client: Any, bundle_id: str, bundle_files: Dict[str, bytes], source_fingerprint: str,
                    publisher: str) -> Dict[str, Any]:
    """The checks a source makes before lint: the bundle name is the publisher's for this source
    (``_validate_namespace_ownership``) and this stack can run what it is (``_require_publishable``, drafts
    allowed). Returns its extracted catalog."""
    try:
        _validate_namespace_ownership(redis_client, bundle_id, source_fingerprint, publisher)
    except RuntimeError as e:
        raise BundleDeployError(str(e), details={}) from e
    with publishing_as(publisher):
        catalog = _extract_bundle_catalog(bundle_id, bundle_files)
    _require_publishable(bundle_id, catalog, publisher, draft_ok=True)
    _require_own_server_within_plan(redis_client, bundle_id, catalog, publisher)
    return catalog


def _lint_gate(bundle_files: Dict[str, bytes], bundle_id: str, *, motet: Any, publisher: str = "") -> List[Any]:
    """Lint the files as ``publisher`` publishes them (its own Lockbox services are known); a fatal error refuses
    the bundle. With ``motet``, lint progress and ``lint_complete`` are streamed (validate's SSE); without, nothing
    is. Returns every lint finding."""
    with publishing_as(publisher):
        all_errors = _collect_lint_errors(bundle_files, motet=motet)
    fatal_errors = _fatal_lint_errors(all_errors)
    if motet is not None:
        motet.stream_event(
            "lint_complete",
            passed=not fatal_errors,
            bundle_id=bundle_id,
            errors=[e.model_dump() for e in all_errors],
        )
    if fatal_errors:
        raise BundleDeployError(
            "Bundle lint failed",
            details={"lint_errors": [e.model_dump() for e in fatal_errors]},
        )
    return all_errors


def _do_child(motet: Any, command: Any, data: Any) -> Any:
    """``motet.do`` for a deploy command's child validate or publish: the child's refusal stays a refusal.

    ``motet.do`` raises a child's failure as ``CommandExecutionError``; a
    child that refused (``BundleDeployError``: a failed lint, a bundle whose
    code does not import in its image) is raised again as
    ``BundleDeployError`` with the child's message and details, so the API
    answers it 422 with the reason. Any other failure raises as it is (500).
    """
    from motet.core.commands.response_models import CommandExecutionError

    try:
        return motet.do(command, data=data)
    except CommandExecutionError as exc:
        if exc.error_type != BundleDeployError.__name__:
            raise
        raised = exc.details.get("details") if isinstance(exc.details, dict) else None
        raise BundleDeployError(exc.message, details=dict(raised) if isinstance(raised, dict) else {}) from exc


@motet.command(
    description="Deploy a bundle from an uploaded zip (no git fetch): validate, publish, and reload workers.",
    timeout_seconds=960,
)
def deploy_bundle_upload(data: DeployBundleUploadData, motet: Any = None) -> Dict[str, Any]:
    """
    Deploy a bundle from an uploaded zip (no git fetch).
    Extracts zip → lint → package as tar.gz → publish_bundle.
    Use for local dev or when the deployer worker cannot reach the repo (e.g. file:// in Docker).
    """
    _require_platform_caller(motet, "core.deploy_bundle_upload")
    motet = get_motet_context()
    redis_client = motet.redis
    if redis_client is None:
        raise BundleDeployError("Redis client unavailable", details={})

    bundle_files = _uploaded_files(data.zip_b64)

    manifest, bundle_id = _parse_and_validate_manifest(bundle_files)

    # Refused here, before lint, packaging or any build: the API answers it as the request's to fix.
    catalog = _source_catalog(redis_client, bundle_id, bundle_files, UPLOAD_SOURCE_FINGERPRINT, _publisher(data))
    # Lint gate (same as validate_bundle, no stream events for upload)
    _lint_gate(bundle_files, bundle_id, motet=None, publisher=_publisher(data))

    artifact_bytes = _package_artifact(bundle_files)
    if len(artifact_bytes) > BUNDLE_SIZE_LIMIT_BYTES:
        raise BundleDeployError(
            f"Bundle artifact exceeds 100MB limit ({len(artifact_bytes) // (1024 * 1024)} MB).",
            details={"artifact_kb": len(artifact_bytes) // 1024},
        )
    bundle_version = hashlib.sha256(artifact_bytes).hexdigest()

    return _do_child(
        motet, publish_bundle,
        PublishBundleData(
            bundle_id=bundle_id,
            bundle_version=bundle_version,
            bundle_ref="",
            source_fingerprint=UPLOAD_SOURCE_FINGERPRINT,
            artifact_b64=base64.b64encode(artifact_bytes).decode(),
            targeting=data.targeting,
            manifest_version=manifest.get("version"),
            catalog=catalog,
            publisher=data.publisher,
            available_to=list(data.available_to),
        ),
    )


@motet.command(
    description="Lint-validate an uploaded bundle zip without publishing or reloading workers.",
    timeout_seconds=120,
)
def validate_bundle_upload(data: ValidateBundleUploadData, motet: Any = None) -> Dict[str, Any]:
    """
    Validate (lint-only) an uploaded zip without deploying.
    Streams lint_file, lint_error, lint_complete via motet.stream_event() for SSE.
    Use POST /api/v1/deploy/validate-upload with multipart zip.
    """
    _require_platform_caller(motet, "core.validate_bundle_upload")
    motet = get_motet_context()
    redis_client = motet.redis
    if redis_client is None:
        raise BundleDeployError("Redis client unavailable", details={})

    bundle_files = _uploaded_files(data.zip_b64)

    manifest, bundle_id = _parse_and_validate_manifest(bundle_files, motet=motet)

    _source_catalog(redis_client, bundle_id, bundle_files, UPLOAD_SOURCE_FINGERPRINT, _publisher(data))
    # Lint gate with stream events (same shape as validate_bundle)
    all_errors = _lint_gate(bundle_files, bundle_id, motet=motet, publisher=_publisher(data))

    return {
        "bundle_id": bundle_id,
        "passed": True,
        "lint_errors": [e.model_dump() for e in all_errors],
    }


@motet.command(
    description="Fetch a git bundle path and run the lint/validate gate without deploying.",
    timeout_seconds=120,
)
def validate_bundle(data: ValidateBundleData, motet: Any = None) -> Dict[str, Any]:
    """
    Fetch the git repo path and run the lint gate (ADR-0071 §3).

    Used by:
    - core.deploy_bundle (via motet.do) before publishing
    - POST /api/v1/deploy/validate directly (validate-only, no artifact publish)

    Streams lint progress via motet.stream_event() to the task stream:
    lint_file, lint_error, lint_complete events — consumed by the SSE endpoint.

    Returns validated bundle metadata + packaged artifact bytes (not stored here).
    Raises BundleDeployError if lint fails (fatal errors found).
    """
    _require_platform_caller(motet, "core.validate_bundle")
    motet = get_motet_context()

    redis_client = motet.redis
    if redis_client is None:
        raise BundleDeployError("Redis client unavailable", details={})
    # A tenant's admin is held to the tenant: a public https repository, pinned for git, and its own vault.
    rules = tenant_repo_rules(data.repo_url, data.caller_tenant) if data.caller_tenant else None
    creds = (_repo_credentials(motet, data.repo_creds_path, tenant=data.caller_tenant)
             if data.repo_creds_path else None)

    # --- Lightweight no-op check (resolve ref → tree SHA before downloading) ---
    source_fingerprint = _compute_source_fingerprint(data.repo_url, data.path)
    existing_bundle_id = _lookup_bundle_id_by_source(redis_client, source_fingerprint, _publisher(data))

    bundle_ref, bundle_version = _resolve_ref_and_tree_sha(
        data.repo_url, data.branch, data.path, credentials=creds, rules=rules
    )

    if bundle_ref and bundle_version and existing_bundle_id:
        if _installed_at(redis_client, existing_bundle_id, bundle_version, data.targeting):
            logger.info("validate_bundle_no_change", bundle_id=existing_bundle_id, bundle_version=bundle_version)
            motet.stream_event("lint_complete", passed=True, no_change=True, bundle_id=existing_bundle_id, bundle_version=bundle_version)
            return {
                "deploy_status": BundleDeployStatus.NO_CHANGE.value,
                "bundle_id": existing_bundle_id,
                "bundle_version": bundle_version,
                "bundle_ref": bundle_ref,
                "source_fingerprint": source_fingerprint,
            }

    # --- Full fetch ---
    logger.info("validate_bundle_fetch_start", repo_url=data.repo_url, branch=data.branch, path=data.path)
    try:
        bundle_files = _fetch_bundle_files(data.repo_url, data.branch, data.path, credentials=creds, rules=rules)
    except RuntimeError as e:
        raise BundleDeployError(f"Bundle fetch failed: {e}", details={"error": str(e)}) from e

    if not bundle_files:
        raise BundleDeployError("Bundle path is empty — no files found", details={})

    # --- Parse + validate manifest ---
    manifest, bundle_id = _parse_and_validate_manifest(bundle_files, motet=motet)

    # --- Namespace ownership; content catalog (commands, tools, workflows, agents, MCP servers, model IDs);
    # who may publish it ---
    catalog = _source_catalog(redis_client, bundle_id, bundle_files, source_fingerprint, _publisher(data))

    # --- Lint gate ---
    logger.info("validate_bundle_lint_start", bundle_id=bundle_id, file_count=len(bundle_files))
    all_errors = _lint_gate(bundle_files, bundle_id, motet=motet, publisher=_publisher(data))

    # --- Package artifact (size check) ---
    artifact_bytes = _package_artifact(bundle_files)
    artifact_size = len(artifact_bytes)
    if artifact_size > BUNDLE_SIZE_LIMIT_BYTES:
        raise BundleDeployError(
            f"Bundle artifact exceeds 100MB limit ({artifact_size // (1024 * 1024)} MB). "
            "Bundles are code and config only — move large assets to Motet Artifacts (ADR-0061).",
            details={"artifact_kb": artifact_size // 1024},
        )
    if artifact_size > BUNDLE_SIZE_WARN_BYTES:
        logger.warning(
            "validate_bundle_size_warning",
            bundle_id=bundle_id,
            artifact_kb=artifact_size // 1024,
            message="Bundle exceeds 50MB soft limit — consider moving large assets to Motet Artifacts",
        )

    resolved_version = bundle_version or hashlib.sha256(artifact_bytes).hexdigest()[:16]

    logger.info(
        "validate_bundle_success",
        bundle_id=bundle_id,
        bundle_version=resolved_version,
        artifact_kb=artifact_size // 1024,
        lint_errors=len(all_errors),
        lint_warnings=len([e for e in all_errors if e.severity == "warning"]),
        catalog_commands=catalog["commands"],
    )

    return {
        "bundle_id": bundle_id,
        "bundle_version": resolved_version,
        "bundle_ref": bundle_ref,
        "source_fingerprint": source_fingerprint,
        "manifest_version": manifest.get("version"),
        # Base64-encode so the result can be JSON-serialized through the distributed command chain
        "artifact_b64": base64.b64encode(artifact_bytes).decode(),
        "lint_errors": [e.model_dump() for e in all_errors],
        "catalog": catalog,
    }


# How long publish waits for each tenant's bundle seat to take work.
HOSTED_SEAT_WAIT_SECONDS = 90.0


def _hot_deploy_pinned_exec(
    redis_client: Any, bundle_id: str, exec_meta: Dict[str, Any], tenant_ids: Optional[List[str]] = None
) -> Dict[str, Any]:
    """A hosted bundle's hot deploy keeps the published worker image while its dependencies are unchanged.

    Returns the exec block with the pinned ``worker_image_ref`` and
    ``worker_build`` of the version ``tenant_ids`` have installed; raises
    when the bundle was never published as hosted or its worker
    dependencies (a Python runtime's requirements, a Node runtime's
    ``package.json`` and lockfile) or its runtime changed (only publish
    builds images). A Node bundle's hot install runs its ``.ts`` as the
    author wrote it: Node strips the types as it loads them.
    """
    from motet.core.bundles import registry_views

    published = ((registry_views.fleet_catalog(redis_client, bundle_id, tenant_ids) or {}).get("exec") or {})
    ref = str(published.get("worker_image_ref") or "")
    if "@sha256:" not in ref:
        raise BundleDeployError(
            f"Hosted bundle '{bundle_id}' has no published worker image; publish it before hot deploying",
            details={"bundle_id": bundle_id},
        )
    from motet_sdk.bundle_runtimes import DEFAULT_RUNTIME, LANGUAGE_NODE, RUNTIME_KEY, runtime_language

    # A Node runtime's dependencies are its package.json and lockfile; a Python runtime's, its requirements.
    dependency_key = ("worker_dependencies_sha256"
                      if runtime_language(str(exec_meta.get(RUNTIME_KEY) or DEFAULT_RUNTIME)) == LANGUAGE_NODE
                      else "worker_requirements_sha256")
    want = str(exec_meta.get(dependency_key) or "")
    have = str(published.get(dependency_key) or "")
    if not want or want != have:
        raise BundleDeployError(
            f"Hosted bundle '{bundle_id}' changed its worker dependencies; publish it to build its worker image",
            details={"bundle_id": bundle_id, dependency_key: want, "published": have},
        )

    # Another runtime is another interpreter and base: only publish builds its image.
    want_runtime = str(exec_meta.get(RUNTIME_KEY) or DEFAULT_RUNTIME)
    have_runtime = str(published.get(RUNTIME_KEY) or DEFAULT_RUNTIME)
    if want_runtime != have_runtime:
        raise BundleDeployError(
            f"Hosted bundle '{bundle_id}' changed its runtime to {want_runtime}; publish it to build its worker image",
            details={"bundle_id": bundle_id, "runtime": want_runtime, "published": have_runtime},
        )
    return {**exec_meta, "worker_image_ref": ref, **({"worker_build": published["worker_build"]} if published.get("worker_build") else {})}


def _hot_deploy_pinned_skills_exec(
    redis_client: Any, bundle_id: str, exec_meta: Dict[str, Any], tenant_ids: Optional[List[str]] = None
) -> Dict[str, Any]:
    """A skills bundle's hot deploy keeps the published exec image while its exec requirements are unchanged.

    A bundle that names no ``requirements_path`` and whose scripts have no
    ``# /// script`` block (or that pins its own ``oci_image_ref``) has no
    image publish built: its exec block is kept as it is. Otherwise returns
    the block with the ``oci_image_ref`` of the version ``tenant_ids`` have
    installed; raises when none was published or the requirements or the
    scripts' blocks changed (only publish builds images).
    """
    from motet.core.bundles import registry_views

    built = exec_meta.get("requirements_path") or exec_meta.get("inline_scripts")
    if not built or exec_meta.get("oci_image_ref"):
        return dict(exec_meta)
    published = ((registry_views.fleet_catalog(redis_client, bundle_id, tenant_ids) or {}).get("exec") or {})
    ref = str(published.get("oci_image_ref") or "")
    if "@sha256:" not in ref:
        raise BundleDeployError(
            f"Skills bundle '{bundle_id}' has no published exec image; publish it before hot deploying",
            details={"bundle_id": bundle_id},
        )
    for key, what in (("requirements_sha256", "exec requirements"),
                      ("inline_dependencies_sha256", "skill scripts' '# /// script' blocks")):
        want = str(exec_meta.get(key) or "")
        have = str(published.get(key) or "")
        if want != have:
            raise BundleDeployError(
                f"Skills bundle '{bundle_id}' changed its {what}; publish it to build its exec image",
                details={"bundle_id": bundle_id, key: want, "published": have},
            )
    keep = {k: published[k] for k in ("exec_build", "base_image_stack", "exec_content_key") if published.get(k)}
    return {**exec_meta, **keep, "oci_image_ref": ref}


class _PublisherImageIndex:
    """The publisher's image index (``bundle_registry`` image entries) for the exec, worker and MCP server builds."""

    def __init__(self, redis_client: Any, publisher: str) -> None:
        self.redis_client = redis_client
        self.publisher = publisher

    def get(self, content_key: str) -> Optional[Dict[str, Any]]:
        from motet.core.bundles import bundle_registry as registry

        return registry.get_image(self.redis_client, self.publisher, content_key)

    def put(self, content_key: str, entry: Dict[str, Any]) -> None:
        from motet.core.bundles import bundle_registry as registry

        registry.put_image(self.redis_client, self.publisher, content_key, entry)


def _strip_node_package(bundle_id: str, catalog: Optional[Dict[str, Any]], artifact_bytes: bytes) -> bytes:
    """A Node runtime's package with its TypeScript stripped to JavaScript; any other package as it is.

    The strip runs in the runtime's bundle-base-node with the release's SDK
    (``motet_sdk.bundle_build.strip``), off the loop. The same sources on the
    same base give the same bytes, so a version published again keeps its
    digest; a package already stripped (an install or rollback) has nothing
    left to strip and runs no container.
    """
    from motet.core.bundles.hosting import version_runtime
    from motet_sdk.bundle_runtimes import LANGUAGE_NODE, runtime_language

    runtime = version_runtime(catalog)
    if runtime is None or runtime_language(runtime) != LANGUAGE_NODE:
        return artifact_bytes
    from motet_sdk.bundle_build.strip import StripError, sources, strip_in_image

    from motet.core.bundles.bundle_image_build import default_backend, runtime_base_image
    from motet.core.utils.async_helpers import run_blocking_io

    files = _artifact_to_bundle_files(artifact_bytes)
    if not sources(files):
        return artifact_bytes
    base = runtime_base_image(runtime)
    if not base or not default_backend().ensure_local(base):
        raise BundleDeployError(f"Bundle '{bundle_id}' cannot be stripped: bundle-base-node {base or '(unset)'} "
                                "is not reachable", details={"bundle_id": bundle_id, "base_image": base})
    try:
        stripped = run_blocking_io(strip_in_image, base, files)
    except StripError as exc:
        logger.error("publish_bundle_strip_failed", bundle_id=bundle_id, error=str(exc), details=exc.details)
        raise BundleDeployError(f"Bundle '{bundle_id}': {exc}", details={"bundle_id": bundle_id, **exc.details}) from exc
    logger.info("publish_bundle_types_stripped", bundle_id=bundle_id, files=len(sources(files)), base_image=base)
    return _package_artifact(stripped)


def _describe_hosted(bundle_id: str, image_ref: str, bundle_files: Dict[str, bytes]) -> Dict[str, Any]:
    """Run the bundle process's describe inside ``image_ref``: the catalog's descriptors and handlers.

    Raises ``BundleDeployError`` when the image cannot describe the bundle
    (an import error, an SDK whose protocol this runtime does not serve).
    """
    from motet.core.bundles.hosting import HOSTED_DESCRIPTORS_KEY
    from motet.core.bundles.process.registration import descriptors_from_describe
    from motet_sdk.bundle_build.describe import DescribeError, describe_in_image

    if not image_ref:
        raise BundleDeployError(f"hosted bundle '{bundle_id}' has no worker image to describe it in",
                                details={"bundle_id": bundle_id})
    try:
        described = describe_in_image(image_ref, bundle_id, bundle_files)
    except DescribeError as exc:
        logger.error("publish_bundle_describe_failed", bundle_id=bundle_id, image_ref=image_ref, error=str(exc),
                     details=exc.details)
        raise BundleDeployError(f"Bundle describe failed: {exc}",
                                details={"bundle_id": bundle_id, "image_ref": image_ref, **exc.details}) from exc
    logger.info("bundle_described_in_image", bundle_id=bundle_id, image_ref=image_ref,
                commands=len(described.get("commands") or []), tools=len(described.get("tools") or []),
                sdk=described.get("sdk"))
    from motet.core.bundles.bundle_catalog import declared_bundle_identity

    namespace = declared_bundle_identity(bundle_files)[1]
    if declared_namespace(described) != namespace:
        # An SDK from before namespaces registers names under the bundle id and answers none: the image
        # must hold an SDK that knows them.
        sdk = described.get("sdk") or {}
        raise BundleDeployError(
            f"Bundle '{bundle_id}' cannot be described in its image: the image's SDK "
            f"({sdk.get('name', '?')} {sdk.get('version', '?')}) answered namespace "
            f"{described.get('namespace')!r}, not {namespace!r}; publish it again with this release",
            details={"bundle_id": bundle_id, "image_ref": image_ref, "sdk": sdk, "namespace": namespace},
        )
    descriptors = descriptors_from_describe(bundle_id, described)
    # The process's own account of its commands, tools and event handlers is the catalog's.
    handlers = [dict(h) for h in described.get("handlers") or []
                if isinstance(h, dict) and str(h.get("name") or "").startswith(f"{namespace}.")]
    commands = sorted(str(d["name"]) for d in descriptors if d.get("kind") == "command")
    tools = sorted(str(d["name"]) for d in descriptors if d.get("kind") == "tool")
    return {HOSTED_DESCRIPTORS_KEY: descriptors, "commands": commands, "tools": tools, "handlers": handlers,
            "bundle_process": {"sdk": described.get("sdk"), "protocol": described.get("protocol")}}


def _standard_workers_shared(publisher: str) -> bool:
    """Whether this stack's standard workers serve more than one tenant with bundles.

    A ready standard worker with no tenant assignment serves every tenant;
    the stack counts as shared when one exists and more than one product
    tenant (the publisher included) has a bundle registry. A stack of one
    tenant is not shared.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_keys import is_platform_tenant_id
    from motet.core.distributed.worker_readiness import WorkerReadinessService
    from motet.core.workers.components import BUNDLE_PREFIX

    service = WorkerReadinessService()
    shared = False
    for worker_id in service.get_ready_workers():
        info = service.get_worker_info(worker_id)
        if info is None or info.assigned_tenant_id is not None:
            continue
        if any(str(c).startswith(BUNDLE_PREFIX) for c in info.serves or []):
            continue
        shared = True
        break
    if not shared:
        return False
    tenants = {o for o in registry.registry_owners(get_sync_redis_client()) if not is_platform_tenant_id(o)}
    if publisher and not is_platform_tenant_id(publisher):
        tenants.add(publisher)
    return len(tenants) > 1


# Server ids no tenant's own MCP server (remote or stdio) may take, beside the platform's own servers.
TENANT_RESERVED_SERVER_IDS = frozenset({"core", "motet", "motet_admin", "platform", "workflow", "remote", "mcp"})


def tenant_server_id_refusal(server_id: str) -> Optional[str]:
    """Why a tenant may not publish its own MCP server (remote or stdio) under ``server_id``, or None."""
    from motet.core.bundles.mcp_installs import server_definitions
    from motet.core.security.lockbox_services import service_definition

    if server_id in TENANT_RESERVED_SERVER_IDS:
        return f"Bundle '{server_id}' is refused: {server_id!r} is reserved"
    if server_id in server_definitions():
        return (f"Bundle '{server_id}' is refused: the platform publishes a server named {server_id!r}; "
                "choose another server id")
    if service_definition(server_id, None) is not None:
        # A service's id is the platform's: a server of that id would sign in to itself under a name whose
        # sign-in, token and hosts the Lockbox already defines.
        return (f"Bundle '{server_id}' is refused: {server_id!r} is the name of a Lockbox service; "
                "choose another server id")
    return None


def _require_publishable(bundle_id: str, catalog: Optional[Dict[str, Any]], publisher: str, *,
                         draft_ok: bool = False) -> None:
    """Every publisher publishes every type, where the stack can run it.

    - ``tools``: its code runs only in a bundle process, so the stack must
      host bundles (``MOTET_BUNDLE_HOSTING_ENABLED``).
    - ``app`` and ``skills``: definitions the tenant's own core seat reads
      and skills its workspaces run. A tenant's is refused on a stack whose
      standard workers serve more than one tenant with bundles
      (``_standard_workers_shared``); the platform's never is.
    - ``mcp``: the platform publishes the operator's servers. A tenant
      publishes remote servers (``transport: remote``, no image) and stdio
      servers from a ``source`` (``mcp.tenant_servers.tenant_server_problems``:
      only what a tenant may choose), with reviewed tools, under a server id
      the platform does not publish, no reserved word claims and no Lockbox
      service is named (``tenant_server_id_refusal``); a tenant's server
      without either is refused.
      ``draft_ok`` (publish, upload and validation) lets a tenant's stdio
      server with no tools be published as a draft for its review, which
      publish never installs; install, rollback and hot deploy refuse one.

    Every type: ``resources`` within what the publisher may ask for
    (``motet_sdk.seat_resources.publisher_cap_problem``: up to ``large``
    and four seats, the platform up to ``xlarge``).

    Runs before anything is built or stored.
    """
    from motet.core.bundles.bundle_image_build import ENV_HOSTING_ENABLED, hosting_enabled
    from motet.core.distributed.tenant_keys import is_platform_tenant_id
    from motet_sdk.bundle_types import TYPE_APP, TYPE_TOOLS

    kind = declared_type(catalog)
    message = ""
    if kind == TYPE_MCP:
        from motet.core.mcp.remote_servers import is_draft, is_remote

        server = dict((catalog or {}).get("server") or {})
        if is_remote(server) and is_draft(server):
            message = (f"Bundle '{bundle_id}' is refused: a remote server is published with its reviewed tools "
                       "(server.yaml names no tools)")
        elif not is_platform_tenant_id(publisher):
            from motet.core.mcp.tenant_servers import is_tenant_stdio, own_scope_problem, tenant_server_problems

            if is_remote(server):
                scope = own_scope_problem(server)
                message = tenant_server_id_refusal(bundle_id) or (
                    f"Bundle '{bundle_id}' is refused: {scope}" if scope else "")
            elif is_tenant_stdio(server):
                problems = tenant_server_problems(bundle_id, server, draft_ok=draft_ok)
                message = tenant_server_id_refusal(bundle_id) or (
                    f"Bundle '{bundle_id}' is refused: {'; '.join(problems)}" if problems else "")
            else:
                message = (f"Bundle '{bundle_id}' from '{publisher or 'no publisher'}' is refused: a tenant's server "
                           "is remote (transport: remote) or names its source (source: {kind: image, ref: ...}); "
                           "only the platform names an image directly")
    elif kind == TYPE_TOOLS:
        if not hosting_enabled():
            message = (f"Bundle '{bundle_id}' is refused: it has code, which runs only in a bundle process, and this "
                       f"stack does not host bundles ({ENV_HOSTING_ENABLED} is off)")
    elif kind in (TYPE_APP, TYPE_SKILLS):
        if not is_platform_tenant_id(publisher) and _standard_workers_shared(publisher):
            message = (f"Bundle '{bundle_id}' from '{publisher or 'no publisher'}' is refused: a {kind} bundle loads "
                       "on the standard workers, and this stack's standard workers serve more than one tenant")
    else:
        message = f"Bundle '{bundle_id}' is refused: its catalog names no bundle type"
    if not message:
        from motet_sdk.seat_resources import publisher_cap_problem

        cap = publisher_cap_problem((catalog or {}).get("resources"), platform=is_platform_tenant_id(publisher))
        message = f"Bundle '{bundle_id}' from '{publisher or 'no publisher'}' is refused: {cap}" if cap else ""
    if not message:
        return
    logger.warning("publish_bundle_refused_type", bundle_id=bundle_id, publisher=publisher, bundle_type=kind,
                   reason=message)
    raise BundleDeployError(message, details={"bundle_id": bundle_id, "publisher": publisher, "type": kind})


def _require_own_server_within_plan(redis_client: Any, bundle_id: str, catalog: Optional[Dict[str, Any]],
                                    publisher: str) -> None:
    """Refuse a tenant's own stdio MCP server whose seat class (its ``x-seat``, the version's minimum) is above the
    publisher's plan's largest; the class its installed version already runs in is kept
    (``seat_settings.own_mcp_server_problem``). Runs before anything is built or stored."""
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    if declared_type(catalog) != TYPE_MCP or is_platform_tenant_id(publisher):
        return
    from motet.core.bundles.seat_settings import min_size, own_mcp_server_problem
    from motet.core.mcp.tenant_servers import is_tenant_stdio

    server = dict((catalog or {}).get("server") or {})
    if not is_tenant_stdio(server):
        return
    raw_seat = server.get("x-seat")
    seat: Dict[str, Any] = raw_seat if isinstance(raw_seat, dict) else {}
    size = min_size(dict(catalog or {})) or str(seat.get("size_class") or "") or "small"
    problem = own_mcp_server_problem(redis_client, publisher, bundle_id, size)
    if problem:
        logger.warning("publish_bundle_refused_seat_class", bundle_id=bundle_id, publisher=publisher,
                       size_class=size, reason=problem)
        raise BundleDeployError(f"Bundle '{bundle_id}' cannot run in a {size} seat for {publisher!r}: {problem}",
                                details={"bundle_id": bundle_id, "publisher": publisher, "size_class": size})


def _bundle_workers(bundle_id: str, worker_ids: List[str]) -> List[str]:
    """The members of ``worker_ids`` that are ``bundle_id``'s bundle workers."""
    from motet.core.workers.components import bundle_component
    from motet.core.distributed.worker_readiness import get_readiness_service

    svc = get_readiness_service()
    component = bundle_component(bundle_id)
    out = []
    for worker_id in worker_ids:
        info = svc.get_worker_info(worker_id)
        if info is not None and component in set(info.serves or []):
            out.append(worker_id)
    return out


def _running_bundle_seat_tenants(bundle_id: str, owners: List[str]) -> List[str]:
    """The tenants among ``owners`` with a seat for ``bundle_id`` (any of its seats) running now."""
    from motet.core.distributed.seats.registry import STATE_RUNNING
    from motet.core.distributed.seats.tenant import bundle_seat_records
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID

    out = []
    for owner in owners:
        tenant_id = normalize_tenant_id(owner)
        if not tenant_id or tenant_id == PLATFORM_TENANT_ID:
            continue
        if bundle_seat_records(tenant_id, bundle_id, state=STATE_RUNNING):
            out.append(tenant_id)
    return out


def _ensure_hosted_bundle_seats(
    bundle_id: str, targeting: Optional["BundleTargeting"], owners: Optional[List[str]] = None,
) -> Dict[str, str]:
    """Start (or re-mint on the new pin) the bundle seats a hosted publish must bring to its version.

    The tenants the targeting names. A shared install (no tenant named)
    starts no seat: each tenant's is woken on first use, and a parked one
    re-mints itself on the new pin when it wakes. Only the seats running
    now (``owners`` with a running record) are brought to the new pin here,
    so none keeps serving a version it cannot load. Runs on the platform
    worker, which is the lifecycle worker. Returns ``{tenant: error}`` for
    the tenants whose seat did not start; publish goes on with the seats
    that did, and fails when none loaded the bundle.
    """
    from motet.core.distributed.seats.tenant import ensure_bundle_seat

    named = [normalize_tenant_id(t) for t in (targeting.tenant_ids if targeting else []) if normalize_tenant_id(t)]
    tenants = named or _running_bundle_seat_tenants(bundle_id, list(owners or []))
    errors: Dict[str, str] = {}
    for tenant_id in tenants:
        try:
            ensure_bundle_seat(tenant_id=tenant_id, bundle_id=bundle_id, requested_by="publish",
                               wait_timeout_seconds=HOSTED_SEAT_WAIT_SECONDS)
        except Exception as e:
            logger.error("publish_bundle_seat_failed", bundle_id=bundle_id, tenant_id=tenant_id, error=str(e))
            errors[tenant_id] = str(e)
    return errors


def _retire_hosted_bundle_seats(bundle_id: str, targeting: Optional["BundleTargeting"]) -> Dict[str, Any]:
    """Remove each targeted tenant's seat for a hosted bundle that is being withdrawn.

    Runs on the platform worker, which is the lifecycle worker. Returns the
    tenants whose seat was retired and ``{tenant: error}`` for the ones
    whose was not; the undeploy goes on either way and reports both.
    """
    from motet.core.distributed.seats.tenant import discard_bundle_seat

    outcome: Dict[str, Any] = {"retired": [], "errors": {}}
    for tenant_id in [normalize_tenant_id(t) for t in (targeting.tenant_ids if targeting else []) if normalize_tenant_id(t)]:
        try:
            discard_bundle_seat(tenant_id=tenant_id, bundle_id=bundle_id, requested_by="undeploy")
            outcome["retired"].append(tenant_id)
        except Exception as e:
            logger.error(
                "undeploy_bundle_seat_retire_failed",
                bundle_id=bundle_id,
                tenant_id=tenant_id,
                error=str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )
            outcome["errors"][tenant_id] = str(e)
    return outcome


def _live_product_tenants() -> List[str]:
    """The product tenants that have a ready worker."""
    try:
        from motet.core.distributed.worker_readiness import WorkerReadinessService
        from motet.core.distributed.worker_tenancy import product_tenants

        return sorted({t for t in product_tenants(WorkerReadinessService().get_ready_workers()).values() if t})
    except Exception as e:
        logger.warning("live_product_tenants_unreadable", error=str(e), error_type=type(e).__name__)
        return []


def _missing_dependencies_warning(redis_client: Any, motet: Any, bundle_id: str, catalog: Optional[Dict[str, Any]],
                                  owners: List[str], *, warn: bool) -> Dict[str, List[str]]:
    """Each owner's names the version depends on that it does not run; with ``warn``, a warning on the result.

    A publish installs without the check an admin's install makes (a
    product's packages are published one at a time), so it says instead.
    """
    from motet.core.bundles.dependencies import missing_dependencies

    missing = {owner: found for owner in owners
               for found in [missing_dependencies(redis_client, owner, catalog)] if found}
    if missing:
        logger.info("publish_bundle_dependencies_missing", bundle_id=bundle_id, missing=missing)
        if warn and motet is not None and hasattr(motet, "add_warning"):
            said = "; ".join(f"{owner} does not run {', '.join(names)}" for owner, names in sorted(missing.items()))
            motet.add_warning(f"{bundle_id} depends on packages not installed where it was installed ({said}); "
                              "install them (deploy install --with-deps) or publish them for those organizations")
    return missing


def unbuilt_requirements_warning(exec_meta: Dict[str, Any], built: Optional[Dict[str, Any]]) -> str:
    """Why a declared ``requirements_path`` will be missing at run time, or "" when it is not.

    Nothing installs packages when a skill runs: a bundle that names
    requirements and no image of its own needs the exec image publish builds.
    When the build did not run (deployer builds off), its scripts run on the
    bare stack.
    """
    if built is not None or exec_meta.get("oci_image_ref"):
        return ""
    unbuilt = []
    if exec_meta.get("requirements_path"):
        unbuilt.append(f"requirements_path {exec_meta['requirements_path']!r}")
    if exec_meta.get("inline_scripts"):
        unbuilt.append("the skill scripts' '# /// script' dependencies")
    if not unbuilt:
        return ""
    return (f"{' and '.join(unbuilt)} {'were' if len(unbuilt) > 1 else 'was'} not built into an exec image "
            "(deployer builds are off); the skills' scripts run on the stack without those packages")


def _surfaces_and_schedules(redis_client: Any, bundle_id: str, catalog: Dict[str, Any],
                            owners: List[str]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Set the version's surfaces in each owner's catalog (the platform is their one writer) and reconcile its
    declared schedules: ``(surface stats, declared schedules)``. Raises what either raises."""
    surfaces = _register_bundle_surfaces(bundle_id, list(catalog.get("surfaces") or []), owners)
    schedules = _reconcile_declared_schedules(redis_client, bundle_id, list(catalog.get("schedules") or []),
                                              list(owners), declared_namespace(catalog))
    return surfaces, schedules


def _register_version_surfaces(redis_client: Any, bundle_id: str, catalog: Optional[Dict[str, Any]],
                               owners: List[str], *, event: str) -> Dict[str, Any]:
    """``_surfaces_and_schedules`` for an install, logged under ``event``; a failure fails the deploy. Returns the
    declared schedules ({} for no catalog)."""
    if not catalog:
        return {}
    try:
        surface_stats, schedules = _surfaces_and_schedules(redis_client, bundle_id, catalog, owners)
    except Exception as e:
        logger.error(f"{event}_surfaces_register_failed", bundle_id=bundle_id, error=str(e), exc_info=True)
        raise BundleDeployError(
            f"Failed to register bundle surfaces: {e}",
            details={"bundle_id": bundle_id},
        ) from e
    logger.info(f"{event}_surfaces_registered", bundle_id=bundle_id, owners=surface_stats)
    return schedules


def _notify_discovery(redis_client: Any, bundle_id: str, owners: List[str], acked: List[str],
                      discovery: Dict[str, str]) -> None:
    """Tell the owners' workers to adopt the catalog when a worker loaded the version or its discovery changed:
    their bundle workers take the bundle's proxies from it."""
    if acked or _discovery_changed(discovery):
        _notify(redis_client, owners, bundle_id=bundle_id, reason="discovery")


def _converge_install(
    redis_client: Any,
    motet: Any,
    *,
    bundle_id: str,
    bundle_version: str,
    catalog: Optional[Dict[str, Any]],
    version_files: Dict[str, bytes],
    targeting: Optional[BundleTargeting],
    owners: List[str],
    reason: str,
    warn_missing: bool,
    strict: bool,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """What follows an install of a version for ``owners``, on publish and hot deploy.

    The dependencies an owner does not run (a warning with
    ``warn_missing``); the version's surfaces and declared schedules; a
    hosted bundle's seats on the new pin; one converge round of the live
    targeted workers; the version's discovery source in every owner's
    catalog, and the owners told; the install status. ``reason`` names the
    converge and the log events (``{reason}_bundle_*``).

    ``strict`` (hot deploy) registers the surfaces only once the workers
    converged, and raises when no targeted worker is live or no bundle seat
    loaded a hosted bundle (``details`` joins the first refusal's details).
    Otherwise (publish) the surfaces come first, and a hosted bundle no
    bundle seat loaded fails the status with a ``note``.

    Returns ``acked``, ``failed``, ``pending``, ``status``,
    ``discovery_failed``, ``missing_dependencies``, ``declared_schedules``
    and ``note`` (None unless it failed so).
    """
    from motet.core.bundles.hosting import catalog_is_hosted

    event = f"{reason}_bundle"
    missing = _missing_dependencies_warning(redis_client, motet, bundle_id, catalog, owners, warn=warn_missing)
    declared_schedules = ({} if strict else
                          _register_version_surfaces(redis_client, bundle_id, catalog, owners, event=event))
    hosted = catalog_is_hosted(catalog)
    # A hosted bundle's seats run its new pin before anything reloads: one
    # per targeted tenant, started (or re-minted on the new image) here.
    seat_errors = _ensure_hosted_bundle_seats(bundle_id, targeting, owners) if hosted else {}
    seat_details: Dict[str, Any] = {"bundle_seats": seat_errors} if seat_errors else {}
    live_workers = _resolve_live_targeted_workers(redis_client, targeting, bundle_id=bundle_id, owners=owners)
    if strict and not live_workers:
        raise BundleDeployError(
            "No live targeted workers available for hot deploy",
            details={"bundle_id": bundle_id, **(details or {}), **seat_details},
        )
    # A hosted bundle's descriptors came from describe, so its bundle seats
    # and the standard workers converge in one round: the seats confirm the
    # process loaded, the standard workers register the proxies.
    seat_workers = _bundle_workers(bundle_id, live_workers) if hosted else []
    logger.info(f"{event}_converge", bundle_id=bundle_id, live_workers=live_workers, bundle_workers=seat_workers,
                hosted=hosted, owners=owners)
    converged = _converge(redis_client, bundle_id=bundle_id, owners=owners,
                          expect=_expectation(redis_client, bundle_id, live_workers, bundle_version), reason=reason)
    acked: List[str] = converged["acked"]
    failed: List[str] = converged["failed"]
    pending: List[str] = converged["pending"]
    note: Optional[str] = None
    if hosted and seat_workers and not any(w in acked for w in seat_workers):
        # The bundle's commands route to its seat: without a seat that loaded it, nothing runs.
        if strict:
            raise BundleDeployError(
                f"No bundle seat loaded hosted bundle '{bundle_id}'",
                details={"bundle_id": bundle_id, "bundle_workers": seat_workers, "failed": failed,
                         "pending": pending, **seat_details},
            )
        note = "no bundle seat loaded the bundle"
        if seat_errors:
            note += f" (bundle seats: {seat_errors})"
        logger.error(f"{event}_no_bundle_worker", bundle_id=bundle_id, bundle_workers=seat_workers, failed=failed,
                     pending=pending)
    if strict:
        declared_schedules = _register_version_surfaces(redis_client, bundle_id, catalog, owners, event=event)

    # Every owner's catalog gets the version's descriptors, built from the
    # catalog and files, whether or not a worker of that owner is awake.
    discovery = _publish_bundle_discovery(
        bundle_id, targeting, bundle_version=bundle_version, owners=owners,
        descriptors=_version_discovery(bundle_id, catalog, version_files), redis_client=redis_client,
    )
    discovery_failed = _discovery_failed(bundle_id, discovery)
    _notify_discovery(redis_client, bundle_id, owners, acked, discovery)

    # A hosted bundle no bundle seat loaded is not deployed; a worker that did not report in time counts as failed.
    status = BundleDeployStatus.FAILED.value if note else _status_of(acked, failed + pending)
    if discovery_failed and status == BundleDeployStatus.COMPLETE.value:
        status = BundleDeployStatus.DEGRADED.value
    _set_install_status(redis_client, bundle_id, owners, status)
    return {"acked": acked, "failed": failed, "pending": pending, "status": status,
            "discovery_failed": discovery_failed, "missing_dependencies": missing,
            "declared_schedules": declared_schedules, "note": note}


@motet.command(
    description="Store a bundle's package, install it for the owners its targeting names, and wait for their workers to load it.",
    timeout_seconds=900,
)
def publish_bundle(data: PublishBundleData, motet: Any = None) -> Dict[str, Any]:
    """
    Write the package into the publisher's registry, install it for the
    owners the targeting names, and wait for their live workers to report
    it loaded.

    Returns aggregated ack/fail/skip worker lists and overall deploy status.
    """
    _require_platform_caller(motet, "core.publish_bundle")
    motet = get_motet_context()

    redis_client = motet.redis
    if redis_client is None:
        raise BundleDeployError("Redis client unavailable", details={})
    _require_publishable(data.bundle_id, data.catalog, _publisher(data), draft_ok=True)
    _require_own_server_within_plan(redis_client, data.bundle_id, data.catalog, _publisher(data))

    # --- Decode and size-check artifact ---
    artifact_bytes = base64.b64decode(data.artifact_b64)
    if len(artifact_bytes) > BUNDLE_SIZE_LIMIT_BYTES:
        raise BundleDeployError(
            "Bundle artifact exceeds 100MB hard limit",
            details={"artifact_kb": len(artifact_bytes) // 1024},
        )

    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import registry_views as views

    publisher = _publisher(data)
    available_to = _refuse_publish_conflicts(redis_client, data, publisher)
    data, stored, stored_pin, artifact_bytes = _store_version(redis_client, motet, data, publisher, available_to,
                                                              artifact_bytes)
    catalog_to_store = _build_bundle_images(redis_client, motet, data, publisher, artifact_bytes, stored_pin)
    catalog_to_store, remote_server, tenant_server = _pin_mcp_server_image(redis_client, data, publisher,
                                                                           catalog_to_store)

    # --- Workspace seats: the bundle's environment as a disk on the Firecracker host ---
    # An mcp bundle's is its server's image, which its MCP server seats run.
    bundle_disk = _export_bundle_disk(data.bundle_id, *_disk_image(catalog_to_store or {}))
    if tenant_server:
        _require_tenant_server_disk(data.bundle_id, data.bundle_version, bundle_disk)
    # Bundle seats: the hosted bundle's packages (its worker image's /opt/bundle) as a disk.
    bundle_packages_disk = _export_bundle_packages_disk(data.bundle_id, (catalog_to_store or {}).get("exec") or {})

    _list_server_tools(redis_client, data, publisher, catalog_to_store, remote_server=remote_server,
                       tenant_server=tenant_server)
    _store_pinned_catalog(redis_client, data, publisher, catalog_to_store)

    # --- A tenant's draft server: published and listed for its review, never installed ---
    if tenant_server and dict((catalog_to_store or {}).get("server") or {}).get("tools") is None:
        listed = dict((catalog_to_store or {}).get("server_tools") or {})
        logger.info("publish_bundle_mcp_draft", bundle_id=data.bundle_id, bundle_version=data.bundle_version,
                    tools=len(listed.get("tools") or []))
        return {"deploy_status": "draft", "bundle_id": data.bundle_id, "bundle_version": data.bundle_version,
                "manifest_version": data.manifest_version, "publisher": publisher,
                "listed": list(listed.get("tools") or []), "signature": (catalog_to_store or {}).get("server_signature")}

    # --- Install the version for the owners the targeting names, then the workers converge on it ---
    # The package carries its pinned catalog by now, so each owner's copy does too.
    installed = _install_published(
        redis_client, motet, bundle_id=data.bundle_id, bundle_version=data.bundle_version,
        targeting=data.targeting, publisher=publisher, live_tenants=_live_product_tenants(),
        mcp_review=data.mcp_review,
    )
    owners: List[str] = installed["owners"]
    # A publish installs without the dependency check an admin's install makes; a new version says what is missing.
    converged = _converge_install(
        redis_client, motet, bundle_id=data.bundle_id, bundle_version=data.bundle_version, catalog=catalog_to_store,
        version_files=_artifact_to_bundle_files(artifact_bytes), targeting=data.targeting, owners=owners,
        reason="publish", warn_missing=stored is None, strict=False,
    )
    declared_schedules = converged["declared_schedules"]
    hosted_note = converged["note"]

    return {
        "deploy_status": converged["status"],
        "bundle_id": data.bundle_id,
        "bundle_version": data.bundle_version,
        "manifest_version": data.manifest_version or "",
        "bundle_ref": data.bundle_ref,
        "publisher": publisher,
        "available_to": [] if available_to == [registry.AVAILABLE_TO_ALL] else available_to,
        "installed_for": owners,
        "kept_their_version": installed["pinned"],
        "held_by_other_publisher": installed["other_publisher"],
        # Skipped: the tenant's Valkey could not forget the organization's use records of the server; its next seat
        # start installs the shared version.
        "skipped_uses_not_forgotten": installed.get("uses_not_forgotten") or {},
        # Their admin installs it from the install screen: its skills, or a tools bundle's code, reach more
        # network than theirs.
        "awaiting_network_approval": installed["network_widened"],
        # The same for a version whose skills ask for a larger workspace size class.
        "awaiting_size_approval": installed["size_raised"],
        # The same for a version that sends a secret somewhere new (a credentialed upstream added or changed).
        "awaiting_credential_approval": installed["credentials_added"],
        # The same for an MCP server's version whose Lockbox entry changes (each person's, or the organization's).
        "awaiting_entry_approval": installed["entry_from_changed"],
        "acked_workers": converged["acked"],
        "failed_workers": converged["failed"],
        "pending_workers": converged["pending"],
        "skipped_workers": [],
        "discovery_failed": converged["discovery_failed"],
        # The names the version depends on that an owner it was installed for does not run.
        "missing_dependencies": converged["missing_dependencies"],
        # Each owner's declared schedules: created, updated, cancelled, kept and failed, by name.
        **({"declared_schedules": declared_schedules} if declared_schedules else {}),
        "catalog": data.catalog or {},
        "worker_state": views.fleet_worker_state(redis_client, data.bundle_id),
        "bundle_disk": bundle_disk,
        "bundle_packages_disk": bundle_packages_disk,
        **({"note": hosted_note} if hosted_note else {}),
    }


def _refuse_unknown_tenants(redis_client: Any, bundle_id: str, publisher: str, available_to: List[str]) -> None:
    """Refuse a publish offered to a tenant that does not exist, naming it.

    A mistyped id would offer the package to no one, and then to whoever
    creates a tenant of that name.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet.core.tenancy.tenant_registry import catalog_tenant_ids

    named = [t for t in available_to if t not in (registry.AVAILABLE_TO_ALL, PLATFORM_TENANT_ID, publisher)]
    if not named:
        return
    known = set(catalog_tenant_ids(redis_client))
    unknown = sorted(t for t in named if t not in known)
    if unknown:
        raise BundleDeployError(
            f"Bundle '{bundle_id}' cannot be offered to {', '.join(unknown)}: "
            + ("no organization has that id" if len(unknown) == 1 else "no organizations have those ids"),
            details={"bundle_id": bundle_id, "publisher": publisher, "unknown_tenants": unknown},
        )


def _refuse_publish_conflicts(redis_client: Any, data: PublishBundleData, publisher: str) -> List[str]:
    """The refusals a publish makes before anything is built or written; returns who may install the version.

    A withdrawn version; a tenant it is offered to or installed for that
    does not exist; an owner it installs for that runs another
    publisher's package under the name (a tenant holds one install per
    name); a namespace another publisher holds, or one of its names
    another bundle's (``refuse_namespace_claim``); a namespace an owner
    uses another way (``refuse_namespace_installs``).
    """
    from motet.core.bundles import registry_views as views

    publish_for = views.publish_owners(publisher, views.tenant_ids_of(data.targeting))
    _refuse_withdrawn(redis_client, data.bundle_id, data.bundle_version, publisher)
    _refuse_other_publishers_installs(redis_client, data.bundle_id, publisher, publish_for)
    available_to = _available_to(publisher, data.targeting, data.available_to)
    _refuse_unknown_tenants(redis_client, data.bundle_id, publisher, available_to)
    _refuse_organization_entries_elsewhere(data.bundle_id, data.catalog, publisher, [*publish_for, *available_to])
    refuse_namespace_claim(redis_client, bundle_id=data.bundle_id, publisher=publisher, catalog=data.catalog,
                           available_to=available_to)
    refuse_namespace_installs(redis_client, bundle_id=data.bundle_id, publisher=publisher, catalog=data.catalog,
                              owners=publish_for)
    return available_to


def _store_version(redis_client: Any, motet: Any, data: PublishBundleData, publisher: str, available_to: List[str],
                   artifact_bytes: bytes) -> Tuple[PublishBundleData, Any, str, bytes]:
    """Write the package version into the publisher's registry with the catalog it came with.

    Returns ``(data, stored, stored_pin, artifact_bytes)``: the data with
    ``depends_on_versions`` recorded in its catalog for a new version (a
    stored version keeps its record, also when its content is published
    again with a fresh catalog); the version as it was stored before this
    publish, or None; the worker image that stored version was published
    with, when this publish's catalog names the same (an install or
    rollback keeps it: one image per package version, every tenant the
    same), else ""; and the stored bytes (a Node runtime's TypeScript is
    stored stripped: its seats run the JavaScript).
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import registry_views as views

    stored = registry.get_package(redis_client, publisher, data.bundle_id, data.bundle_version)
    stored_pin = str(((stored.catalog if stored is not None else {}).get("exec") or {}).get("worker_image_ref") or "")
    if stored_pin != str(((data.catalog or {}).get("exec") or {}).get("worker_image_ref") or ""):
        stored_pin = ""
    if data.catalog is not None and DEPENDS_ON_VERSIONS not in data.catalog:
        from motet.core.bundles.dependencies import depends_on_versions

        kept = (stored.catalog or {}).get(DEPENDS_ON_VERSIONS) if stored is not None else None
        if stored is None or kept is not None:
            record = kept if kept is not None else depends_on_versions(redis_client, publisher, data.catalog)
            data = data.model_copy(update={"catalog": {**data.catalog, DEPENDS_ON_VERSIONS: record}})
    artifact_bytes = _strip_node_package(data.bundle_id, data.catalog, artifact_bytes)
    try:
        registry.publish_package(
            redis_client,
            owner=publisher,
            name=data.bundle_id,
            bundle_version=data.bundle_version,
            artifact_bytes=artifact_bytes,
            manifest_version=data.manifest_version or "",
            bundle_ref=data.bundle_ref,
            source_fingerprint=data.source_fingerprint,
            catalog=data.catalog or {},
            published_by=str(getattr(motet, "principal_id", "") or ""),
            available_to=available_to,
        )
    except Exception as e:
        logger.error("publish_bundle_package_store_failed", bundle_id=data.bundle_id,
                     bundle_version=data.bundle_version, error=str(e), error_type=type(e).__name__, exc_info=True)
        raise BundleDeployError(
            f"Could not store the package for bundle '{data.bundle_id}': {e}",
            details={"bundle_id": data.bundle_id, "bundle_version": data.bundle_version,
                     "artifact_kb": len(artifact_bytes) // 1024},
        ) from e
    views.claim_source(redis_client, publisher, data.bundle_id, data.source_fingerprint)
    logger.info(
        "publish_bundle_artifact_stored",
        bundle_id=data.bundle_id,
        bundle_version=data.bundle_version,
        publisher=publisher,
        artifact_kb=len(artifact_bytes) // 1024,
    )
    return data, stored, stored_pin, artifact_bytes


def _build_bundle_images(redis_client: Any, motet: Any, data: PublishBundleData, publisher: str,
                         artifact_bytes: bytes, stored_pin: str, *,
                         image_index: Any = None) -> Optional[Dict[str, Any]]:
    """The catalog with the bundle's exec and worker images built (or reused) and pinned by digest.

    The exec image: with deployer builds on and a
    ``config/exec.yaml`` that pins no ``oci_image_ref`` of its own, the
    deployer worker builds the image from the bundle's requirements,
    pushes it to MOTET_DEPLOYER_BUILD_REGISTRY and pins ``exec`` to it, so
    a skill pulls a digest-pinned image. Runtime workers never build. A
    hosted bundle (it has code, or declares worker requirements) also gets
    its worker image: its runtime's base plus its SDK and packages,
    audited; or the publisher's existing
    pin for the same content key; or the stored version's pin, whose
    descriptors it keeps. A failed build fails the publish: a bundle whose
    declared dependencies could not be baked is never half-published.
    ``image_index`` stands in for the publisher's image index (a rebuild's
    dry run reads it and records nothing).
    """
    catalog_to_store: Optional[Dict[str, Any]] = data.catalog
    if not data.catalog:
        return catalog_to_store
    # Imported outside the try on purpose: the handler below catches
    # BundleImageBuildError, so the name must be bound before the try is
    # entered. Importing it inside means an ImportError leaves the name
    # unbound, and evaluating the except clause raises UnboundLocalError
    # over the top of the real failure.
    from motet.core.bundles.bundle_image_build import (
        BundleImageBuildError,
        build_and_pin_exec_image,
        build_and_pin_worker_image,
    )
    from motet.core.bundles.hosting import catalog_is_hosted

    try:
        exec_meta = data.catalog.get("exec") or {}
        hosted_bundle = catalog_is_hosted(data.catalog)
        bundle_files = _artifact_to_bundle_files(artifact_bytes) if (exec_meta or hosted_bundle) else {}
        if image_index is None:
            image_index = _PublisherImageIndex(redis_client, publisher)
        updated_exec = build_and_pin_exec_image(
            bundle_id=data.bundle_id,
            bundle_version=data.bundle_version,
            bundle_files=bundle_files,
            exec_meta=exec_meta,
            image_index=image_index,
        )
        unmet = unbuilt_requirements_warning(exec_meta, updated_exec)
        if unmet:
            logger.warning("publish_bundle_exec_requirements_unbuilt", bundle_id=data.bundle_id,
                           bundle_version=data.bundle_version, requirements_path=exec_meta.get("requirements_path"),
                           inline_scripts=len(exec_meta.get("inline_scripts") or []))
            if motet is not None and hasattr(motet, "add_warning"):
                motet.add_warning(unmet)
        if updated_exec is not None:
            # Don't mutate the input model: a shallow copy of the catalog with the exec block replaced.
            catalog_to_store = dict(data.catalog)
            catalog_to_store["exec"] = updated_exec
            logger.info(
                "publish_bundle_exec_image_pinned",
                bundle_id=data.bundle_id,
                bundle_version=data.bundle_version,
                oci_image_ref=updated_exec.get("oci_image_ref"),
            )
        hosted_exec = build_and_pin_worker_image(
            bundle_id=data.bundle_id,
            bundle_version=data.bundle_version,
            bundle_files=bundle_files,
            exec_meta=(catalog_to_store or {}).get("exec") or exec_meta,
            image_index=image_index,
            stored_pin=stored_pin,
            hosted=hosted_bundle,
        )
        if hosted_exec is not None:
            catalog_to_store = dict(catalog_to_store or data.catalog)
            catalog_to_store["exec"] = hosted_exec
            logger.info(
                "publish_bundle_worker_image_pinned",
                bundle_id=data.bundle_id,
                bundle_version=data.bundle_version,
                worker_image_ref=hosted_exec.get("worker_image_ref"),
            )
            # The bundle process describes itself inside the built image:
            # the catalog is complete before any seat wakes, and an SDK
            # this runtime does not serve fails here, not at a call. A
            # stored version that kept its pin keeps its descriptors too.
            from motet.core.bundles.hosting import HOSTED_DESCRIPTORS_KEY

            kept_pin = bool(stored_pin) and hosted_exec.get("worker_image_ref") == stored_pin
            if not (kept_pin and catalog_to_store.get(HOSTED_DESCRIPTORS_KEY)):
                catalog_to_store.update(_describe_hosted(
                    data.bundle_id, str(hosted_exec.get("worker_image_ref") or ""), bundle_files))
    except BundleImageBuildError as e:
        # Re-wrap so the standard error envelope picks up details.
        logger.error(
            "publish_bundle_exec_image_build_failed",
            bundle_id=data.bundle_id,
            bundle_version=data.bundle_version,
            error=str(e),
            details=getattr(e, "details", {}),
        )
        raise BundleDeployError(
            f"Bundle exec image build failed: {e}",
            details={
                "bundle_id": data.bundle_id,
                "bundle_version": data.bundle_version,
                **getattr(e, "details", {}),
            },
        ) from e
    return catalog_to_store


def _pin_mcp_server_image(redis_client: Any, data: PublishBundleData, publisher: str,
                          catalog_to_store: Optional[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], bool, bool]:
    """An mcp bundle's server image pinned by digest, one image per version; a remote server has none.

    A tenant's stdio server from a package is built first, and a tenant's
    image is signed and copied into the stack's registry even when it names
    a digest. Returns ``(catalog, remote_server, tenant_server)``.
    """
    from motet.core.distributed.tenant_keys import is_platform_tenant_id
    from motet.core.mcp.remote_servers import is_remote as _is_remote_server
    from motet.core.mcp.tenant_servers import is_package_source, is_tenant_stdio, source_image

    is_mcp = declared_type(catalog_to_store) == TYPE_MCP
    remote_server = is_mcp and _is_remote_server(dict((catalog_to_store or {}).get("server") or {}))
    tenant_server = (is_mcp and not is_platform_tenant_id(publisher)
                     and is_tenant_stdio(dict((catalog_to_store or {}).get("server") or {})))
    if not is_mcp or remote_server:
        return catalog_to_store, remote_server, tenant_server
    from motet.core.bundles.bundle_image_build import BundleImageBuildError, pin_mcp_server_image

    declared = dict((catalog_to_store or {}).get("server") or {})
    if tenant_server and is_package_source(declared):
        declared, catalog_to_store = _tenant_package_server(data.bundle_id, data.bundle_version, publisher,
                                                            declared, dict(catalog_to_store or {}),
                                                            _PublisherImageIndex(redis_client, publisher))
    elif tenant_server:
        if not declared.get("exec_image"):
            declared["exec_image"] = source_image(declared)
        catalog_to_store = _tenant_server_signature(data.bundle_id, data.bundle_version, declared,
                                                    dict(catalog_to_store or {}))
    try:
        # A tenant's image is copied into the stack's registry even when it names a digest.
        server = pin_mcp_server_image(bundle_id=data.bundle_id, bundle_version=data.bundle_version,
                                      server=declared, copy_digest=tenant_server)
    except BundleImageBuildError as e:
        logger.error("publish_bundle_mcp_server_image_failed", bundle_id=data.bundle_id,
                     bundle_version=data.bundle_version, error=str(e), details=getattr(e, "details", {}))
        raise BundleDeployError(
            f"Bundle '{data.bundle_id}': its MCP server image could not be pinned: {e}",
            details={"bundle_id": data.bundle_id, "bundle_version": data.bundle_version,
                     **getattr(e, "details", {})},
        ) from e
    return {**dict(catalog_to_store or {}), "server": server}, remote_server, tenant_server


def _list_server_tools(redis_client: Any, data: PublishBundleData, publisher: str,
                       catalog_to_store: Optional[Dict[str, Any]], *, remote_server: bool,
                       tenant_server: bool) -> None:
    """Set an mcp version's tool list (``server_tools``) in ``catalog_to_store``.

    A remote server's is its reviewed tools, checked against its listing
    before the publish. An image server's is taken once, from the
    version's own image (its disk is exported first), and stored with the
    version; a stored version keeps its own. The listing seat runs the
    version's pinned image, which it reads from the stored catalog, so the
    catalog is stored before it lists.
    """
    if catalog_to_store is not None and remote_server:
        from motet.core.bundles.mcp_listing import list_version_key
        from motet.core.mcp.tool_review import reviewed_tools

        catalog_to_store["server_tools"] = {
            "tools": reviewed_tools(dict(catalog_to_store.get("server") or {})),
            "version": list_version_key(data.bundle_version, ""),
            "listed_by": "review",
        }
        return
    if catalog_to_store is None or declared_type(catalog_to_store) != TYPE_MCP:
        return
    server = dict(catalog_to_store.get("server") or {})
    from motet.core.bundles.mcp_listing import (
        VersionListingError,
        list_version_tools,
        stored_list_current,
    )

    if stored_list_current(catalog_to_store, data.bundle_version):
        return
    _store_catalog(redis_client, data.bundle_id, data.bundle_version, catalog_to_store,
                   targeting=data.targeting, publisher=publisher)
    try:
        catalog_to_store["server_tools"] = list_version_tools(
            bundle_id=data.bundle_id, bundle_version=data.bundle_version, server=server, publisher=publisher)
    except VersionListingError as e:
        raise BundleDeployError(
            f"Bundle '{data.bundle_id}': its MCP server was not listed: {e}",
            details={"bundle_id": data.bundle_id, "bundle_version": data.bundle_version},
        ) from e
    if tenant_server:
        catalog_to_store["server_tools"] = _tenant_server_tools(
            data.bundle_id, data.bundle_version, server, catalog_to_store["server_tools"])


def _store_pinned_catalog(redis_client: Any, data: PublishBundleData, publisher: str,
                          catalog_to_store: Optional[Dict[str, Any]]) -> None:
    """Hold the pinned catalog to digest pinning, then write it into every registry that holds the publisher's
    version, before it is installed: each owner's copy, made from the publisher's, carries it.

    The digest check (``MOTET_REQUIRE_DIGEST_PINNED_PUBLISH``) runs after
    the deployer build, so a deployer-rewritten tag passes; only a mutable
    ref the operator or bundle pinned itself is caught.
    """
    if catalog_to_store:
        _enforce_publish_digest_pinning(data.bundle_id, catalog_to_store.get("exec") or {})
    if catalog_to_store is None:
        return
    _store_catalog(redis_client, data.bundle_id, data.bundle_version, catalog_to_store,
                   targeting=data.targeting, publisher=publisher)
    logger.info(
        "publish_bundle_catalog_stored",
        bundle_id=data.bundle_id,
        commands=catalog_to_store.get("commands", []),
        agents=catalog_to_store.get("agents", []),
        surfaces=[s.get("id") for s in (catalog_to_store.get("surfaces") or []) if isinstance(s, dict)],
    )


def _export_bundle_packages_disk(bundle_id: str, exec_meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """After a hosted bundle's pin: have the Firecracker host export its worker image's /opt/bundle into a disk.

    Only where the lifecycle backend can (Firecracker); a Docker bundle seat
    runs the pinned image itself. Never fails the publish: a bundle seat's
    start pulls the disk from the runtime bucket, or is refused with the
    reason. Returns the host's answer (a failure when the lifecycle backend
    cannot be reached), or None when there was nothing to do.
    """
    ref = str((exec_meta or {}).get("worker_image_ref") or "").strip()
    if not ref or "@sha256:" not in ref:
        return None
    try:
        from motet.core.distributed.seats.lifecycle import get_lifecycle_service

        backend = get_lifecycle_service()._backend
    except Exception as e:
        logger.warning("publish_bundle_packages_disk_backend_unavailable", bundle_id=bundle_id, error=str(e))
        return {"success": False, "error": f"lifecycle backend unavailable: {e}", "image": ref}
    from motet.core.distributed.seats.backends import Capability

    if Capability.BUNDLE_DISK not in backend.capabilities:
        return None
    try:
        answer = backend.build_bundle_disk(ref, packages_only=True)
    except Exception as e:
        logger.warning("publish_bundle_packages_disk_failed", bundle_id=bundle_id, worker_image_ref=ref, error=str(e))
        return {"success": False, "error": str(e), "image": ref}
    level = logger.info if answer.get("success") else logger.warning
    level("publish_bundle_packages_disk", bundle_id=bundle_id, worker_image_ref=ref, success=answer.get("success"),
          file=answer.get("file"), error=answer.get("error"))
    return answer


def _tenant_package_server(bundle_id: str, bundle_version: str, publisher: str, server: Dict[str, Any],
                           catalog: Dict[str, Any], image_index: "_PublisherImageIndex",
                           ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """A package server built (or its build reused) with its image and command set, and the catalog with its build
    (``server_build``). A version the platform already pinned keeps its image, command and build."""
    from motet.core.bundles.bundle_image_build import BundleImageBuildError, platform_pinned_mcp_image
    from motet.core.mcp.package_build import build_package_server

    if platform_pinned_mcp_image(bundle_id, str(server.get("exec_image") or "")):
        return server, catalog
    try:
        built, build = build_package_server(bundle_id=bundle_id, bundle_version=bundle_version, publisher=publisher,
                                            server=server, image_index=image_index)
    except BundleImageBuildError as e:
        logger.error("publish_bundle_mcp_package_build_failed", bundle_id=bundle_id, bundle_version=bundle_version,
                     error=str(e), details=getattr(e, "details", {}))
        raise BundleDeployError(f"Bundle '{bundle_id}': its server could not be built: {e}",
                                details={"bundle_id": bundle_id, "bundle_version": bundle_version,
                                         **getattr(e, "details", {})}) from e
    return built, {**catalog, "server_build": build}


def _tenant_server_signature(bundle_id: str, bundle_version: str, server: Dict[str, Any],
                             catalog: Dict[str, Any]) -> Dict[str, Any]:
    """The catalog with the tenant's image's signature (``server_signature``), read before the image is copied.

    A version already pinned by the platform keeps the one its first publish recorded. A signer the source names
    that does not verify fails the publish.
    """
    from motet.core.bundles.bundle_image_build import platform_pinned_mcp_image
    from motet.core.bundles.image_signatures import SignatureRefused, signature_status
    from motet.core.mcp.tenant_servers import source_image, source_signer

    if platform_pinned_mcp_image(bundle_id, str(server.get("exec_image") or "")):
        return catalog
    try:
        signature = signature_status(source_image(server), signed_by=source_signer(server))
    except SignatureRefused as e:
        raise BundleDeployError(f"Bundle '{bundle_id}': {e}",
                                details={"bundle_id": bundle_id, "bundle_version": bundle_version}) from e
    logger.info("publish_mcp_image_signature", bundle_id=bundle_id, status=signature.get("status"))
    return {**catalog, "server_signature": signature}


def _require_tenant_server_disk(bundle_id: str, bundle_version: str, disk: Optional[Dict[str, Any]]) -> None:
    """A tenant's server runs only from its version's disk on Firecracker: a failed export fails the publish."""
    if disk is not None and not disk.get("success"):
        raise BundleDeployError(
            f"Bundle '{bundle_id}': its MCP server image could not be exported for its seats: "
            f"{disk.get('error') or 'the host refused it'}",
            details={"bundle_id": bundle_id, "bundle_version": bundle_version})


def _tenant_server_tools(bundle_id: str, bundle_version: str, server: Dict[str, Any],
                         listed: Dict[str, Any]) -> Dict[str, Any]:
    """A tenant's server stores its reviewed tools, as a remote server does; its listing proves they still fit.

    A draft (no tools) keeps the whole listing, for its review.
    """
    from motet.core.mcp.tool_review import listing_mismatch, reviewed_tools

    if server.get("tools") is None:
        return {**listed, "listed_by": "publish"}
    mismatch = listing_mismatch(server, list(listed.get("tools") or []))
    if mismatch:
        raise BundleDeployError(f"Bundle '{bundle_id}': {mismatch}",
                                details={"bundle_id": bundle_id, "bundle_version": bundle_version})
    return {**listed, "tools": reviewed_tools(server), "listed_by": "review"}


def _disk_image(catalog: Dict[str, Any]) -> Tuple[str, str]:
    """The pinned image a version's bundle disk is exported from, and its size class.

    A skills bundle's exec image (``exec.oci_image_ref``), or an mcp
    bundle's server image (``server.exec_image``); ("", "") for neither.
    """
    is_server = declared_type(catalog) == TYPE_MCP
    block: Dict[str, Any] = dict(catalog.get("server" if is_server else "exec") or {})
    raw_seat = block.get("x-seat")
    seat: Dict[str, Any] = raw_seat if isinstance(raw_seat, dict) else {}
    ref = block.get("exec_image" if is_server else "oci_image_ref")
    return str(ref or ""), str(seat.get("size_class") or "")


def _export_bundle_disk(bundle_id: str, image_ref: str, size_class: str = "") -> Optional[Dict[str, Any]]:
    """After the pin: have the Firecracker host export the version's image into a bundle disk and push it.

    Only where the lifecycle backend can (Firecracker); a Docker stack has
    nothing to export. Never fails the publish: workers pull the pinned
    image as before, and a workspace seat start pulls or refuses with the
    reason. Returns the host's answer (a failure when the lifecycle backend
    cannot be reached), or None when there was nothing to do.
    """
    ref = (image_ref or "").strip()
    if not ref or "@sha256:" not in ref:
        return None
    try:
        from motet.core.distributed.seats.lifecycle import get_lifecycle_service

        backend = get_lifecycle_service()._backend
    except Exception as e:
        logger.warning("publish_bundle_disk_backend_unavailable", bundle_id=bundle_id, error=str(e))
        return {"success": False, "error": f"lifecycle backend unavailable: {e}", "image": ref}
    from motet.core.distributed.seats.backends import Capability

    if Capability.BUNDLE_DISK not in backend.capabilities:
        return None
    try:
        answer = backend.build_bundle_disk(ref, size_class=size_class)
    except Exception as e:
        logger.warning("publish_bundle_disk_failed", bundle_id=bundle_id, oci_image_ref=ref, error=str(e))
        return {"success": False, "error": str(e), "image": ref}
    if answer.get("success"):
        logger.info("publish_bundle_disk_exported", bundle_id=bundle_id, oci_image_ref=ref, file=answer.get("file"), changed=answer.get("changed"), pushed=bool(answer.get("pushed")))
    else:
        logger.warning("publish_bundle_disk_failed", bundle_id=bundle_id, oci_image_ref=ref, error=answer.get("error"))
    return answer


@motet.command(
    description="Uninstall a bundle: unload it from its owners' workers, remove their installs, cancel related schedules and delete its credential space in each tenant.",
    timeout_seconds=300,
)
def undeploy_bundle(data: UndeployBundleData, motet: Any = None) -> Dict[str, Any]:
    """
    Uninstall a bundle for the tenants named, or for every owner that has it installed.

    Unloads it from their workers, removes the seats of a hosted bundle,
    removes its discovery and MCP records, cancels its schedules, deletes
    its credential space (``bundle:{bundle}:…``) in each of those tenants and
    removes the installs. A tenant that uninstalls a shared bundle is not
    given it again. When no owner runs a publisher's package under the
    name any more, its packages and its claim on the name go too, but only
    for an uninstall from every owner (no ``tenant_ids``) or one that
    includes the publisher itself. An organization that uninstalls another
    publisher's package leaves it: taking a package out of everyone's
    gallery is ``core.withdraw_bundle``'s act. ``publisher`` limits the act
    to the owners that run that publisher's package.

    An owner's installed package that names the bundle in ``depends_on``
    refuses the uninstall, before anything changes, naming it. With
    ``with_dependents`` those packages, and the ones that depend on them,
    are uninstalled for the same owners first (``removed_with``): a split
    product's two halves name each other, so this is how they leave
    together.
    """
    _require_platform_caller(motet, "core.undeploy_bundle")
    motet = get_motet_context()
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import registry_views as views

    redis_client = motet.redis
    if redis_client is None:
        raise RuntimeError("Redis client unavailable for undeploy")
    named = [registry.normalize_owner(t) for t in data.tenant_ids if normalize_tenant_id(t)]
    owners = views.owners_of(redis_client, data.bundle_id, named, publisher=data.publisher or None)
    extra = _dependents_leaving(redis_client, data.bundle_id, owners)
    if extra and not data.with_dependents:
        _refuse_dependents(data.bundle_id, extra)
    removed_with: List[Dict[str, Any]] = []
    for package, its_owners in extra.items():
        logger.info("undeploy_bundle_dependent", bundle_id=data.bundle_id, dependent=package, owners=its_owners)
        done = _undeploy(UndeployBundleData(bundle_id=package, tenant_ids=its_owners), motet)
        removed_with.append({"bundle_id": package, "uninstalled_for": done["uninstalled_for"],
                             "deploy_status": done["deploy_status"]})
    result = _undeploy(data, motet)
    if removed_with:
        result["removed_with"] = removed_with
        if any(r["deploy_status"] != "undeployed" for r in removed_with):
            result["deploy_status"] = "partial"
    return result


def _dependents_leaving(redis_client: Any, bundle_id: str, owners: List[str]) -> Dict[str, List[str]]:
    """The packages an uninstall of ``bundle_id`` for ``owners`` would leave without it, and whose; dependents first.

    Each owner's installed packages that name it in ``depends_on``, and
    those that name them, in the order they would be uninstalled.
    """
    from motet.core.bundles.dependencies import removal_set

    extra: Dict[str, List[str]] = {}
    for owner in owners:
        for package in removal_set(redis_client, owner, bundle_id):
            if package != bundle_id:
                extra.setdefault(package, []).append(owner)
    return extra


def _refuse_dependents(bundle_id: str, extra: Dict[str, List[str]]) -> None:
    """Refuse an uninstall that would leave packages without ``bundle_id``, naming them by owner."""
    from motet.core.bundles.dependencies import DEPENDENTS_INSTALLED

    by_owner: Dict[str, List[str]] = {}
    for package, its_owners in extra.items():
        for owner in its_owners:
            by_owner.setdefault(owner, []).append(package)
    said = "; ".join(f"{owner} runs {', '.join(sorted(packages))}" for owner, packages in sorted(by_owner.items()))
    together = sorted(extra)
    raise BundleDeployError(
        f"Bundle '{bundle_id}' is not uninstalled: other packages depend on it ({said}). Uninstall "
        f"{', '.join(together)} with it (with_dependents), or uninstall {'them' if len(together) > 1 else 'it'} first",
        details={"reason": DEPENDENTS_INSTALLED, "bundle_id": bundle_id,
                 "dependents": {owner: sorted(packages) for owner, packages in sorted(by_owner.items())}},
    )


def _undeploy(data: UndeployBundleData, motet: Any) -> Dict[str, Any]:
    """The uninstall itself, for the owners ``data`` names (the dependency check is the caller's)."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import registry_views as views
    from motet.core.bundles.hosting import catalog_is_hosted
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID

    redis_client = motet.redis
    if redis_client is None:
        raise RuntimeError("Redis client unavailable for undeploy")
    named = [registry.normalize_owner(t) for t in data.tenant_ids if normalize_tenant_id(t)]
    owners = views.owners_of(redis_client, data.bundle_id, named, publisher=data.publisher or None)
    if not owners and not named:
        raise RuntimeError(f"Bundle '{data.bundle_id}' not found in registry")
    # Whose package each leaving owner runs: a publisher's packages go when no owner of its package remains.
    leaving_publishers = {
        owner: install.publisher for owner in owners
        for install in [registry.get_install(redis_client, owner, data.bundle_id)] if install is not None
    }

    before = views.fleet_entry(redis_client, data.bundle_id) or {}
    everyone = bool(before.get("shared")) and PLATFORM_TENANT_ID in owners
    remaining = [o for o in views.owners_of(redis_client, data.bundle_id) if o not in owners]
    leaving = [o for o in owners if o != PLATFORM_TENANT_ID]
    selectors = {k: v for k, v in (before.get("targeting") or {}).items() if k != "tenant_ids"}
    targeting = BundleTargeting(**{**selectors, "tenant_ids": [] if everyone else (leaving or named)})

    hosted_for = [o for o in owners if catalog_is_hosted(views.catalog(redis_client, data.bundle_id, o))]

    # What each live worker of the leaving owners should hold afterwards: nothing,
    # or, on a worker that serves every tenant, the version the remaining owners run.
    # The leaving tenants' bundle seats are retired, not waited for.
    live_workers = _resolve_live_targeted_workers(redis_client, targeting, bundle_id=data.bundle_id)
    seat_workers = set(_bundle_workers(data.bundle_id, live_workers)) if hosted_for else set()
    report_owners = _report_owners(live_workers)
    still = views.fleet_entry(redis_client, data.bundle_id, remaining) if remaining else None
    expect: Dict[str, Optional[str]] = {
        w: (str(still["bundle_version"]) if still and report_owners[w] == PLATFORM_TENANT_ID else None)
        for w in live_workers if w not in seat_workers
    }

    asked_by = str(getattr(motet, "principal_id", "") or "")
    for owner in owners:
        registry.remove_install(redis_client, owner, data.bundle_id, removed_by=asked_by)
        if remaining and before.get("shared") and owner != PLATFORM_TENANT_ID:
            registry.decline(redis_client, owner, data.bundle_id)
    if PLATFORM_TENANT_ID in owners and before.get("shared"):
        registry.bump_shared_generation(redis_client)

    _cancel_bundle_schedules(data.bundle_id, None if not remaining else leaving)
    _reconcile_declared_schedules(redis_client, data.bundle_id, [], list(owners))
    credential_spaces = _delete_credential_spaces(data.bundle_id, owners)
    _forget_lockbox_shares(data.bundle_id, owners)
    uses_not_forgotten = _forget_organization_server_uses(data.bundle_id, owners)
    if owners:
        _withdraw_bundle_discovery(data.bundle_id, targeting, owners, redis_client=redis_client)
    surfaces_removed: Dict[str, Any] = {}
    try:
        surfaces_removed = _register_bundle_surfaces(data.bundle_id, [], owners)
    except Exception as e:
        # The install is gone; a surface left in an owner's catalog names a bundle it no longer runs.
        logger.error("bundle_surfaces_remove_failed", bundle_id=data.bundle_id, owners=owners, error=str(e),
                     exc_info=True)
        surfaces_removed = {"error": str(e)}

    # The owners' workers drop the bundle (a bundle worker its proxies for it) on this notice.
    converged = _converge(redis_client, bundle_id=data.bundle_id, owners=owners, expect=expect if owners else {},
                          reason="undeploy")
    acked, failed, pending = converged["acked"], converged["failed"], converged["pending"]

    # A hosted bundle's seats have nothing left to run: they are removed, not parked.
    # A tenant named without an install may still hold one, from a retire that failed.
    bundle_seats: Dict[str, Any] = {"retired": [], "errors": {}}
    seat_tenants = sorted({o for o in hosted_for if o != PLATFORM_TENANT_ID} | {t for t in named if t not in owners})
    if seat_tenants:
        bundle_seats = _retire_hosted_bundle_seats(data.bundle_id, BundleTargeting(tenant_ids=seat_tenants))

    # A publisher uninstalling its own package, or an uninstall from every owner, takes the packages too; an
    # organization that removes another publisher's package (a gallery server, an operator package) leaves it.
    still_from = registry.installed_publishers(redis_client, data.bundle_id)
    for publisher in sorted(set(leaving_publishers.values())):
        if publisher in still_from.values() or (named and publisher not in owners):
            continue
        for bundle_version in registry.list_versions(redis_client, publisher, data.bundle_id):
            registry.delete_package(redis_client, publisher, data.bundle_id, bundle_version)
        views.release_claim(redis_client, publisher, data.bundle_id)
        logger.info("undeploy_bundle_packages_removed", bundle_id=data.bundle_id, publisher=publisher)

    logger.info(
        "undeploy_bundle_complete",
        bundle_id=data.bundle_id,
        uninstalled_for=owners,
        still_installed_for=remaining,
        acked_workers=acked,
        failed_workers=failed,
        pending_workers=pending,
    )
    return {
        "deploy_status": "undeployed" if not failed and not pending else "partial",
        "bundle_id": data.bundle_id,
        "uninstalled_for": owners,
        "still_installed_for": remaining,
        "acked_workers": acked,
        "failed_workers": failed,
        "pending_workers": pending,
        "bundle_seats": bundle_seats,
        "credential_spaces": credential_spaces,
        "surfaces": surfaces_removed,
        **({"organization_uses_not_forgotten": uses_not_forgotten} if uses_not_forgotten else {}),
    }


def _organization_entry_uses(motet: Any, redis_client: Any, bundle_id: str,
                             tenants: List[str]) -> Dict[str, str]:
    """Write the organization's use record for an installed server that acts as the organization, in the
    installer's name and project: the install is the admin's consent for the organization's own entry.

    Only a person of that organization consents so (the install route is
    its admin's). Any other installer (a service account's deploy, the
    platform, another organization's admin) writes nothing, and the
    server uses nothing until an admin switches it on in the organization's
    lockbox. Answers ``{tenant: "recorded" | "not_recorded: <why>"}`` for each
    tenant whose installed server acts as the organization. A failure is
    logged and named; the install stands.
    """
    from motet.core.bundles.mcp_installs import installed_package
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet.core.security.lockbox import person_refusal
    from motet.core.security.lockbox_org import ORGANIZATION_PRINCIPAL
    from motet.core.security.lockbox_uses import mcp_consumer, set_use
    from motet.core.security.vault_mcp_integration import organization_entry

    installer = str(getattr(motet, "principal_id", "") or "")
    project = str(getattr(motet, "project_id", "") or "") or "default"
    out: Dict[str, str] = {}
    for tenant in tenants:
        if tenant == PLATFORM_TENANT_ID:
            continue
        try:
            found = installed_package(redis_client, tenant, bundle_id)
            config = dict((found[0] if found else {}).get("config") or {})
            entry = organization_entry(config.get("auth") if isinstance(config.get("auth"), dict) else None)
            if not entry or config.get("visibility") != "project":
                continue
            caller_tenant = str(getattr(motet, "tenant_id", "") or "")
            why = person_refusal(tenant, installer) or ("" if caller_tenant == tenant else "another organization's")
            if why:
                logger.info("organization_entry_use_not_recorded", bundle_id=bundle_id, tenant_id=tenant,
                            installer=installer, reason=why)
                out[tenant] = f"not_recorded: {why}"
                continue
            set_use(tenant, entry, project, ORGANIZATION_PRINCIPAL, mcp_consumer(bundle_id), on=True, by=installer)
            logger.info("organization_entry_use_recorded", bundle_id=bundle_id, tenant_id=tenant, entry=entry,
                        project_id=project, installer=installer)
            out[tenant] = "recorded"
        except Exception as exc:
            logger.error("organization_entry_use_record_failed", bundle_id=bundle_id, tenant_id=tenant,
                         error=str(exc), error_type=type(exc).__name__, exc_info=True)
            out[tenant] = f"not_recorded: {type(exc).__name__}"
    return out


def _forget_lockbox_shares(bundle_id: str, owners: List[str]) -> None:
    """Forget each owner's organization-entry shares with the principals the bundle declared: an uninstalled
    bundle's service principals use nothing, and a later install of a bundle of that name is asked again. A failure
    is logged; such a share gives nothing anyway, since no installed bundle declares its principal for it."""
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet.core.security import lockbox_shares

    for owner in owners:
        if owner == PLATFORM_TENANT_ID:
            continue
        try:
            lockbox_shares.forget_bundle(owner, bundle_id)
        except Exception as exc:
            logger.error("bundle_lockbox_shares_forget_failed", bundle_id=bundle_id, tenant_id=owner, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)


def _forget_organization_server_uses(bundle_id: str, owners: List[str]) -> List[str]:
    """Forget each owner's organization use records (``_org``) for the uninstalled server ``mcp:{bundle_id}``, in
    every entry and project: a later install of a server of that name, which may read another entry or another's
    (``auth.from``), is asked again rather than inheriting the old answer.

    Returns the owners whose records could not be forgotten; the uninstall names them
    (``organization_uses_not_forgotten``). Nothing reads such a record as an answer: the owner runs no server of
    that name, and the next install of one forgets them before it installs
    (``bundle_registry_ops.forget_uses_on_entry_change``), refusing the install when it cannot."""
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet.core.security.lockbox import ORGANIZATION_PRINCIPAL
    from motet.core.security.lockbox_uses import forget_principal_consumer, mcp_consumer

    not_forgotten: List[str] = []
    for owner in owners:
        if owner == PLATFORM_TENANT_ID:
            continue
        try:
            forget_principal_consumer(owner, ORGANIZATION_PRINCIPAL, mcp_consumer(bundle_id))
        except Exception as exc:
            not_forgotten.append(owner)
            logger.error("bundle_organization_uses_forget_failed", bundle_id=bundle_id, tenant_id=owner,
                         error=str(exc), error_type=type(exc).__name__, exc_info=True)
    return not_forgotten


def _delete_credential_spaces(bundle_id: str, owners: List[str]) -> Dict[str, Any]:
    """Uninstall deletes the bundle's credential space (``bundle:{bundle_id}:…``) in each tenant that leaves.

    Upgrade and withdrawal keep it: the space is keyed by the bundle's
    name, not its version. Returns ``{tenant: {deleted, failed}}`` (ids
    only), or ``{tenant: {error}}`` when the vault could not be read.
    """
    if not owners:
        return {}
    from motet.core.bundles.credential_space import delete_bundle_space
    from motet.core.security.vault_service import DistributedVaultService

    out: Dict[str, Any] = {}
    try:
        vault = DistributedVaultService()
    except Exception as e:
        logger.error("undeploy_credential_space_vault_unavailable", bundle_id=bundle_id, owners=owners, error=str(e),
                     error_type=type(e).__name__, exc_info=True)
        return {owner: {"error": str(e)} for owner in owners}
    for owner in owners:
        try:
            out[owner] = delete_bundle_space(vault, owner, bundle_id)
        except Exception as e:
            logger.error("undeploy_credential_space_failed", bundle_id=bundle_id, tenant_id=owner, error=str(e),
                         error_type=type(e).__name__, exc_info=True)
            out[owner] = {"error": str(e)}
    return out


def _install_version(
    motet: Any,
    redis_client: Any,
    *,
    bundle_id: str,
    bundle_version: str,
    tenant_ids: List[str],
    everyone: bool,
    publisher: str,
    selectors: Optional[Dict[str, Any]] = None,
    mcp_review: Optional[McpInstallReview] = None,
) -> Dict[str, Any]:
    """Publish ``publisher``'s stored package version again for ``tenant_ids`` (or, ``everyone``, as a shared install).

    Reads the package from the publisher's registry, or from one of the
    tenants that still holds the publisher's copy of the version. A
    withdrawn version is refused. What rollback and install share.
    """
    import base64

    from motet.core.bundles import bundle_registry as registry

    _refuse_withdrawn(redis_client, bundle_id, bundle_version, publisher)
    holders = [publisher, *tenant_ids]
    package = None
    artifact_bytes: Optional[bytes] = None
    held_by = ""
    for holder in dict.fromkeys(holders):
        package = registry.get_package(redis_client, holder, bundle_id, bundle_version)
        if package is not None and package.publisher != publisher:
            package = None
        if package is not None:
            artifact_bytes = registry.fetch_package_bytes(redis_client, holder, bundle_id, bundle_version)
            if artifact_bytes:
                held_by = holder
                break
    if package is not None:
        _require_publishable(bundle_id, package.catalog, publisher)
    if not artifact_bytes or package is None:
        raise BundleDeployError(
            f"Artifact for bundle '{bundle_id}' version '{bundle_version}' not found in store. "
            "It may have been evicted (retention window). Try re-deploying from git.",
            details={"bundle_id": bundle_id, "bundle_version": bundle_version, "publisher": publisher,
                     "looked_in": list(dict.fromkeys(holders))},
        )
    tenants = [] if everyone else list(tenant_ids)
    targeting = BundleTargeting(**{**(selectors or {}), "tenant_ids": tenants}) if (selectors or tenants) else None
    # conversation_id from the execution context flows through motet.do() automatically
    return _do_child(
        motet, publish_bundle,
        PublishBundleData(
            bundle_id=bundle_id,
            bundle_version=bundle_version,
            bundle_ref=package.bundle_ref,
            source_fingerprint=package.source_fingerprint,
            artifact_b64=base64.b64encode(artifact_bytes).decode(),
            targeting=targeting,
            manifest_version=package.manifest_version or None,
            catalog=dict(package.catalog) or None,
            publisher=publisher,
            mcp_review=mcp_review,
            # From a tenant's copy, the publish writes the file back into the publisher's store: its Valkey wakes.
            already_published=held_by == publisher,
        ),
    )


def _resolve_publisher(redis_client: Any, bundle_id: str, tenants: List[str], asked: str = "") -> str:
    """The publisher whose ``bundle_id`` an install or rollback for ``tenants`` means.

    The one asked for; else the one the tenants already run (one install
    per name); else the one publisher that offers the name to them. Two
    publishers offering it, with no install to go by, is refused: the
    caller names one.
    """
    from motet.core.bundles import bundle_registry as registry

    if asked:
        return registry.normalize_owner(asked)
    running = sorted({
        install.publisher for tenant in tenants
        for install in [registry.get_install(redis_client, tenant, bundle_id)] if install is not None
    })
    if len(running) == 1:
        return running[0]
    if len(running) > 1:
        raise BundleDeployError(
            f"Bundle '{bundle_id}' is run from different publishers by the tenants named ({', '.join(running)}); "
            "name the publisher",
            details={"bundle_id": bundle_id, "tenant_ids": tenants, "publishers": running},
        )
    from motet.core.bundles.dependencies import offering_publishers

    offering = [publisher for publisher, _package in offering_publishers(redis_client, bundle_id, tenants)]
    if len(offering) == 1:
        return offering[0]
    if not offering:
        return registry.normalize_owner(None)
    raise BundleDeployError(
        f"Bundle '{bundle_id}' is offered by {', '.join(offering)}; name the publisher",
        details={"bundle_id": bundle_id, "tenant_ids": tenants, "publishers": offering},
    )


@motet.command(
    description="Roll back to a stored package version of a bundle without re-fetching or re-linting from git.",
    timeout_seconds=180,
)
def rollback_bundle(data: RollbackBundleData, motet: Any = None) -> Dict[str, Any]:
    """
    Install a stored package version again, for the tenants named or for every owner of the bundle.
    """
    _require_platform_caller(motet, "core.rollback_bundle")
    motet = get_motet_context()
    from motet.core.bundles import registry_views as views

    logger.info(
        "rollback_bundle_start",
        bundle_id=data.bundle_id,
        bundle_version=data.bundle_version,
        tenant_ids=data.tenant_ids,
    )
    redis_client = motet.redis
    if redis_client is None:
        raise BundleDeployError("Redis client unavailable", details={})
    named = [o for o in (views.owners_of(redis_client, data.bundle_id, data.tenant_ids) if data.tenant_ids else [])]
    publisher = _resolve_publisher(redis_client, data.bundle_id, named or views.owners_of(redis_client, data.bundle_id),
                                   data.publisher)
    owners = views.owners_of(redis_client, data.bundle_id, data.tenant_ids, publisher=publisher)
    entry = views.fleet_entry(redis_client, data.bundle_id, owners) if owners else None
    entry = entry or {}
    selectors = {k: v for k, v in (entry.get("targeting") or {}).items() if k != "tenant_ids"}
    everyone = bool(entry.get("shared")) and not data.tenant_ids
    tenant_ids = [o for o in owners if o != publisher or not entry.get("shared")]
    _refuse_rollback_without_dependencies(redis_client, data.bundle_id, data.bundle_version, publisher,
                                          [*tenant_ids, *([publisher] if everyone else [])])
    result = _install_version(
        motet, redis_client, bundle_id=data.bundle_id, bundle_version=data.bundle_version,
        tenant_ids=tenant_ids, everyone=everyone, publisher=publisher, selectors=selectors,
    )
    logger.info(
        "rollback_bundle_outcome",
        bundle_id=data.bundle_id,
        bundle_version=data.bundle_version,
        deploy_status=result.get("deploy_status"),
        acked_workers=result.get("acked_workers"),
        failed_workers=result.get("failed_workers"),
    )
    return result


def _refuse_rollback_without_dependencies(redis_client: Any, bundle_id: str, bundle_version: str, publisher: str,
                                          owners: List[str]) -> None:
    """Refuse a rollback to a version that depends on a package an owner does not run (installed first, by hand)."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.dependencies import DEPENDENCIES_MISSING, missing_dependencies

    package = None
    for holder in dict.fromkeys([publisher, *owners]):
        package = registry.get_package(redis_client, holder, bundle_id, bundle_version)
        if package is not None:
            break
    if package is None:
        return  # _install_version says the version is not in the store
    missing = {owner: found for owner in owners
               for found in [missing_dependencies(redis_client, owner, dict(package.catalog or {}))] if found}
    if missing:
        said = "; ".join(f"{owner} does not run {', '.join(names)}" for owner, names in sorted(missing.items()))
        raise BundleDeployError(
            f"Bundle '{bundle_id}' is not rolled back to {package.manifest_version or bundle_version[:12]}: that "
            f"version depends on packages not installed ({said}). Install them first",
            details={"reason": DEPENDENCIES_MISSING, "bundle_id": bundle_id, "bundle_version": bundle_version,
                     "missing": missing})


def _newest_offered_version(redis_client: Any, bundle_id: str, publisher: str, tenants: List[str]) -> str:
    """The version an install that names none takes: ``publisher``'s newest offered to every one of ``tenants``.

    "" when the publisher has published none (the caller's "no published
    version" refusal); refused when it has, but offers none to them.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.dependencies import newest_offered

    package = newest_offered(redis_client, publisher, bundle_id, tenants, hot=True)
    if package is not None:
        return str(package.bundle_version)
    if not registry.latest_version(redis_client, publisher, bundle_id):
        return ""
    raise BundleDeployError(
        f"No version of bundle '{bundle_id}' from '{publisher}' is offered to {', '.join(tenants)}",
        details={"bundle_id": bundle_id, "bundle_version": "", "publisher": publisher, "refused": tenants},
    )


@motet.command(
    description="Install a published package version of a bundle for tenants that may have it.",
    timeout_seconds=300,
)
def install_bundle(data: InstallBundleData, motet: Any = None) -> Dict[str, Any]:
    """
    Install a package version a publisher holds for the tenants named: when none is given, the newest
    offered to every one of them.

    The publisher is the one named, else the one the tenants already run,
    else the one publisher that offers the name to them. Each tenant must
    be one the version is available to (the tenants the publish named, or
    every tenant when it named none), and must not run another publisher's
    package under the name. The tenant's workers load it, and a hosted
    bundle gets its seat.

    A package its ``depends_on`` names that a tenant does not run refuses
    the install, naming it and the version that would be installed; with
    ``with_dependencies`` those packages are checked and installed first
    (``dependencies_installed``). Rollback refuses the same way, without
    installing anything else.
    """
    _require_platform_caller(motet, "core.install_bundle")
    motet = get_motet_context()
    from motet.core.bundles import bundle_registry as registry

    redis_client = motet.redis
    if redis_client is None:
        raise BundleDeployError("Redis client unavailable", details={})
    tenants = [registry.normalize_owner(t) for t in data.tenant_ids if normalize_tenant_id(t)]
    publisher = _resolve_publisher(redis_client, data.bundle_id, tenants, data.publisher)
    # Before the version is looked up: a tenant running another publisher's package names that first.
    _refuse_other_publishers_installs(redis_client, data.bundle_id, publisher, tenants)
    bundle_version = data.bundle_version or _newest_offered_version(redis_client, data.bundle_id, publisher, tenants)
    package = registry.get_package(redis_client, publisher, data.bundle_id, bundle_version) if bundle_version else None
    if package is None:
        if bundle_version:
            _refuse_withdrawn(redis_client, data.bundle_id, bundle_version, publisher)
        # A publisher the caller did not name and no tenant runs is a guess (the platform's): leave it out.
        chosen = bool(data.publisher) or any(
            registry.get_install(redis_client, tenant, data.bundle_id) is not None for tenant in tenants)
        raise BundleDeployError(
            f"Bundle '{data.bundle_id}' has no published version" + (f" '{bundle_version}'" if bundle_version else "")
            + (f" from '{publisher}'" if chosen else f" that {', '.join(tenants)} may install"),
            details={"bundle_id": data.bundle_id, "bundle_version": bundle_version, "publisher": publisher},
        )
    refused = [t for t in tenants if not package.available_for(t)]
    if refused:
        raise BundleDeployError(
            f"Bundle '{data.bundle_id}' version '{package.manifest_version or bundle_version}' from '{publisher}' "
            f"is not available to {', '.join(refused)}",
            details={"bundle_id": data.bundle_id, "bundle_version": bundle_version, "publisher": publisher,
                     "refused": refused, "available_to": package.available_to},
        )
    _install_checks(redis_client, data.bundle_id, publisher, package.catalog, tenants, other_publishers=False)
    logger.info("install_bundle_start", bundle_id=data.bundle_id, bundle_version=bundle_version, tenant_ids=tenants,
                publisher=publisher, requested_by=str(getattr(motet, "principal_id", "") or ""))
    if data.mcp_review is not None:
        _require_mcp_review(data.bundle_id, package.catalog, data.mcp_review)
    choosing = data.size_class is not None or data.seat_count is not None
    if choosing:
        for tenant in tenants:
            _require_seat_settings(data.bundle_id, package.catalog, tenant, data.size_class, data.seat_count)
    from motet.core.bundles.seat_settings import seats_setting

    _require_hosted_seat_budgets(redis_client, data.bundle_id, package.catalog, tenants,
                                 seats_setting(data.size_class or None, data.seat_count))
    # The packages it depends on that a tenant does not run: refused, or (with_dependencies) installed first.
    planned = _require_dependencies(redis_client, data.bundle_id, publisher, dict(package.catalog or {}), tenants,
                                    with_dependencies=data.with_dependencies)
    dependencies_installed: List[Dict[str, Any]] = []
    for (name, version, from_whom), entry in planned.items():
        logger.info("install_bundle_dependency", bundle_id=data.bundle_id, dependency=name, bundle_version=version,
                    publisher=from_whom, tenant_ids=entry["tenant_ids"])
        done = _install_version(motet, redis_client, bundle_id=name, bundle_version=version,
                                tenant_ids=entry["tenant_ids"], everyone=False, publisher=from_whom)
        dependencies_installed.append({**entry["plan"], "tenant_ids": entry["tenant_ids"],
                                       "deploy_status": done.get("deploy_status", "")})
    result = _install_version(
        motet, redis_client, bundle_id=data.bundle_id, bundle_version=bundle_version, tenant_ids=tenants,
        everyone=False, publisher=publisher, mcp_review=data.mcp_review,
    )
    if dependencies_installed:
        result["dependencies_installed"] = dependencies_installed
    organization_uses = _organization_entry_uses(motet, redis_client, data.bundle_id, tenants)
    if organization_uses:
        result["organization_entry_uses"] = organization_uses
    if choosing:
        result["seats"] = {tenant: _apply_seat_settings(redis_client, tenant, data.bundle_id, data.size_class,
                                                        data.seat_count) for tenant in tenants}
    return {**result, "manifest_version": package.manifest_version}


def _require_dependencies(redis_client: Any, bundle_id: str, publisher: str, catalog: Dict[str, Any],
                          tenants: List[str], *, with_dependencies: bool) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
    """What an install of ``catalog``'s version must add for ``tenants``, checked, in install order; or the refusal.

    Without ``with_dependencies`` any missing dependency refuses the
    install, naming it and the version that would be installed. With it,
    every check an install makes runs for each planned package first
    (the tenants it may be installed for, another publisher's package or
    namespace, its seats against the budget), so nothing is installed
    when one of them would be refused. A dependency that cannot be
    planned (an MCP server, which needs the organization's review; a
    name no publisher, or two, offer) refuses either way. Returns
    ``{(name, version, publisher): {"plan": ..., "tenant_ids": [...]}}``.
    """
    from motet.core.bundles.dependencies import DEPENDENCIES_MISSING, dependency_plan

    planned: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    problems: List[str] = []
    missing: Dict[str, List[Dict[str, Any]]] = {}
    catalogs: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for tenant in tenants:
        plan, found = dependency_plan(redis_client, tenant, bundle_id, publisher, catalog)
        problems.extend(p for p in found if p not in problems)
        for step in plan:
            key = (step.bundle_id, step.bundle_version, step.publisher)
            planned.setdefault(key, {"plan": step.as_dict(), "tenant_ids": []})["tenant_ids"].append(tenant)
            catalogs[key] = step.catalog
            missing.setdefault(tenant, []).append(step.as_dict())
    if not planned and not problems:
        return {}
    labels = [f"{name} {(v['plan']['manifest_version'] or version[:12])} from {who}"
              for (name, version, who), v in planned.items()]
    names = sorted({name for name, _, _ in planned})
    details = {"reason": DEPENDENCIES_MISSING, "bundle_id": bundle_id, "tenant_ids": tenants, "missing": missing,
               "problems": problems}
    if problems:
        raise BundleDeployError(
            f"Bundle '{bundle_id}' is not installed: it depends on packages that cannot be installed with it: "
            + "; ".join(problems), details=details)
    if not with_dependencies:
        who = ", ".join(tenants)
        raise BundleDeployError(
            f"Bundle '{bundle_id}' is not installed: it depends on {', '.join(n for n in names)}, which {who} "
            f"{'does' if len(tenants) == 1 else 'do'} not run. Install {'it' if len(names) == 1 else 'them'} with it "
            f"(with_dependencies), which would install {'; '.join(labels)}",
            details=details)
    for (name, version, who), entry in planned.items():
        found_catalog = catalogs[(name, version, who)]
        _install_checks(redis_client, name, who, found_catalog, entry["tenant_ids"])
        _require_hosted_seat_budgets(redis_client, name, found_catalog, entry["tenant_ids"], {})
    return planned


def _refuse_organization_entries_elsewhere(bundle_id: str, catalog: Optional[Dict[str, Any]], publisher: str,
                                           tenants: List[str]) -> None:
    """Refuse a version that names an organization's own Lockbox service (an ``org_`` id) for any tenant but the
    organization that published it: there it is not offered, since the id is that organization's alone and another
    organization's service of the same id is a different one."""
    from motet.core.bundles.bundle_lint import organization_entries

    named = organization_entries(dict(catalog or {}))
    others = sorted({str(t) for t in tenants if str(t) and str(t) != publisher})
    if named and others:
        raise BundleDeployError(
            f"Bundle '{bundle_id}' names {', '.join(named)}, {publisher}'s own service"
            f"{'s' if len(named) > 1 else ''}: it is offered only to {publisher}, not to {', '.join(others)}",
            details={"bundle_id": bundle_id, "publisher": publisher, "entries": list(named), "tenants": others})


def _install_checks(redis_client: Any, bundle_id: str, publisher: str, catalog: Optional[Dict[str, Any]],
                    tenants: List[str], *, other_publishers: bool = True) -> None:
    """The refusals an install makes for ``tenants`` before anything is installed: a tenant that runs another
    publisher's package under the name (``other_publishers``; an install that checked it already passes False),
    a namespace a tenant uses another way, a version this stack cannot run (``_require_publishable``).

    The main package of an install and each dependency it plans take the
    same checks, so nothing is installed when one of them would be
    refused. The publish the install runs checks the targeting's owners
    again, as every publish does.
    """
    if other_publishers:
        _refuse_other_publishers_installs(redis_client, bundle_id, publisher, tenants)
    _refuse_organization_entries_elsewhere(bundle_id, catalog, publisher, tenants)
    refuse_namespace_installs(redis_client, bundle_id=bundle_id, publisher=publisher, catalog=catalog, owners=tenants)
    _require_publishable(bundle_id, catalog, publisher)


def _require_hosted_seat_budgets(redis_client: Any, bundle_id: str, catalog: Optional[Dict[str, Any]],
                                 tenants: List[str], choice: Dict[str, Any]) -> None:
    """Refuse a hosted package whose seats (each tenant's held setting with ``choice`` over it) would pass a
    tenant's seat budget; a package with no code has no bundle seat to count."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.hosting import catalog_is_hosted

    if not catalog_is_hosted(catalog):
        return
    for tenant in tenants:
        held = registry.get_install(redis_client, tenant, bundle_id)
        _require_seat_budget(bundle_id, catalog, tenant, {**(dict(held.seats) if held is not None else {}), **choice})


def _require_seat_settings(bundle_id: str, catalog: Optional[Dict[str, Any]], tenant: str,
                           size_class: Optional[str], count: Optional[int]) -> None:
    """Refuse a size class or seat count the version or the tenant's plan does not allow (``settings_problem``)."""
    from motet.core.bundles.seat_settings import plan_caps, settings_problem

    problem = settings_problem(dict(catalog or {}), size_class or None, count, plan_caps(tenant))
    if problem:
        raise BundleDeployError(f"Bundle '{bundle_id}' cannot run that way for {tenant!r}: {problem}",
                                details={"bundle_id": bundle_id, "tenant_id": tenant, "size_class": size_class,
                                         "count": count})


def _require_seat_budget(bundle_id: str, catalog: Optional[Dict[str, Any]], tenant: str, seats: Dict[str, Any]) -> None:
    """Refuse an install or seat choice whose seats, with the tenant's seats that always run, would pass its seat budget."""
    from motet.core.distributed.seats.seat_budget import fixed_budget_problem

    problem = fixed_budget_problem(tenant, bundle_id, dict(catalog or {}), seats)
    if problem:
        raise BundleDeployError(f"Bundle '{bundle_id}' cannot run that way for {tenant!r}: {problem}",
                                details={"bundle_id": bundle_id, "tenant_id": tenant, "seats": seats,
                                         "reason": "seat_budget_full"})


def _apply_seat_settings(redis_client: Any, tenant: str, bundle_id: str, size_class: Optional[str],
                         count: Optional[int], *, replace: bool = False) -> Dict[str, Any]:
    """Write a checked seat choice on ``tenant``'s install (``None`` keeps that part; ``replace`` makes it the
    whole choice, an empty class and no count being the platform's), then start its seats over on a new class.

    An MCP server package's instances start over: the moment is recorded
    (``server_control.end_seats``) and the platform's sweep discards the
    seats started before it, so the next call starts one on the new class; a seat
    released with its memory in the old class is discarded at its next
    start (``tenant._discard_released_seat_of_another_class``). A skill's
    workspace takes the class at its next start. A tools package's running
    bundle seats are re-minted and started on the new class at once, as a
    new pin re-mints them (``_restart_bundle_seats``). A new seat count on a
    running tools package starts the extra seats or retires the surplus at
    once; on a package with no seat running, the surplus is retired and the
    next start runs the new count. Returns what runs now.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.seat_settings import (
        COUNT_KEY, SIZE_KEY, effective_seat_count, effective_seat_size, installed_catalog, seats_setting,
    )

    install, catalog = installed_catalog(redis_client, tenant, bundle_id)
    if install is None or catalog is None:
        raise BundleDeployError(f"{tenant!r} does not run {bundle_id!r}", details={"bundle_id": bundle_id})
    before = effective_seat_size(catalog, install.seats)
    before_count = effective_seat_count(catalog, install.seats)
    chosen = (seats_setting(size_class, count) if replace else
              seats_setting(size_class if size_class is not None else install.seats.get(SIZE_KEY),
                            count if count is not None else install.seats.get(COUNT_KEY)))
    install = registry.set_seat_settings(redis_client, tenant, bundle_id, chosen) or install
    after = effective_seat_size(catalog, install.seats)
    after_count = effective_seat_count(catalog, install.seats)
    restarted = False
    if after != before and declared_type(catalog) == TYPE_MCP:
        restarted = _announce_seats_changed(tenant, bundle_id)
    elif (after != before or after_count != before_count) and declared_type(catalog) == TYPE_TOOLS:
        restarted = _restart_bundle_seats(tenant, bundle_id, was=f"{before}x{before_count}",
                                          now=f"{after}x{after_count}")
    logger.info("bundle_seats_set", tenant_id=tenant, bundle_id=bundle_id, seats=install.seats, size_class=after,
                was=before, count=after_count, was_count=before_count, instances_restarted=restarted)
    return {"size_class": after, "count": after_count, "chosen": dict(install.seats),
            "instances_restarted": restarted}


def _restart_bundle_seats(tenant: str, bundle_id: str, *, was: str, now: str) -> bool:
    """Bring ``tenant``'s running seats of ``bundle_id`` to the install's class and count at once; whether any restarted.

    With a seat running, ``ensure_bundle_seat`` re-mints each seat whose
    record names another class than the install's
    (``remint_bundle_seat_on_new_pin``: stopped, warm snapshot dropped, work
    it was given and never finished failed at once), starts the seats a
    higher count adds, retires the ones a lower count drops, and waits until
    they take work, so commands routed meanwhile wait on their streams. With
    none running, only the surplus is retired: the next start re-mints the
    rest and runs the new count. ``was`` and ``now`` (``class x count``) are
    for the log.
    """
    from motet.core.distributed.seats.registry import STATE_RUNNING
    from motet.core.distributed.seats.tenant import (
        bundle_seat_records, ensure_bundle_seat, retire_surplus_bundle_seats,
    )

    try:
        if not bundle_seat_records(tenant, bundle_id, state=STATE_RUNNING):
            retire_surplus_bundle_seats(tenant_id=tenant, bundle_id=bundle_id)
            return False
        answer = ensure_bundle_seat(tenant_id=tenant, bundle_id=bundle_id, requested_by="seat_settings_change")
    except Exception as exc:
        # The choice is saved; the seats take it at their next start (their records name the old class).
        logger.error("bundle_seat_settings_restart_failed", tenant_id=tenant, bundle_id=bundle_id, was=was, now=now,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
        return False
    started = answer.get("start")
    reminted = bool(started.get("reminted")) if isinstance(started, dict) else False
    return reminted or len(answer.get("seats") or []) > 1 or bool(answer.get("retired"))


def _announce_seats_changed(tenant: str, service_id: str) -> bool:
    """Record that ``service_id``'s running seats in ``tenant`` are no longer wanted (its class changed); whether it was.

    The platform's sweep discards the seats started before this moment
    (``server_control.end_seats``), and the next call starts one on the
    new class.
    """
    from motet.core.mcp import server_control

    try:
        server_control.end_seats(tenant, service_id)
        return True
    except Exception as exc:
        # The choice is saved; running instances keep their class until they are next released.
        logger.error("bundle_seats_announce_failed", tenant_id=tenant, service_id=service_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return False


def _require_mcp_review(bundle_id: str, catalog: Optional[Dict[str, Any]], review: McpInstallReview) -> None:
    """A review is of an mcp package: its tools turned off are the version's, its instance scope within its floor."""
    from motet.core.mcp.gallery import review_problem

    if declared_type(catalog) != TYPE_MCP:
        raise BundleDeployError(f"Bundle '{bundle_id}' is not an MCP server; only one is installed with a review",
                                details={"bundle_id": bundle_id})
    problem = review_problem(dict(catalog or {}), tools_off=list(review.tools_off), instance=dict(review.instance))
    if problem:
        raise BundleDeployError(f"Bundle '{bundle_id}' cannot be installed with that review: {problem}",
                                details={"bundle_id": bundle_id})


# How long a withdrawal goes on waking tenants for their idle copies: with one last wake it ends within its timeout.
_IDLE_COPIES_SECONDS = 60.0


def _remove_idle_copies(redis_client: Any, tenants: List[str], bundle_id: str, bundle_version: str) -> Tuple[List[str], List[str]]:
    """Remove each tenant's idle copy of a withdrawn version, waking that tenant; who lost it, and who kept it.

    A package file's metadata and listing are in its owner's Valkey, so a
    sleeping owner's file cannot be deleted. A tenant that does not wake,
    or is not reached in time, keeps the record beside the file.
    """
    import time

    from motet.core.bundles import bundle_registry as registry
    from motet.core.distributed.tenant_valkey_sleep import waking

    removed: List[str] = []
    kept: List[str] = []
    deadline = time.monotonic() + _IDLE_COPIES_SECONDS
    for tenant in tenants:
        if time.monotonic() >= deadline:
            kept.append(tenant)
            continue
        try:
            with waking(tenant):
                redis_client.get(registry.generation_key(tenant))  # the login that wakes it, before the record changes
                registry.delete_package(redis_client, tenant, bundle_id, bundle_version)
        except Exception as exc:
            logger.warning("withdraw_bundle_copy_kept", tenant_id=tenant, bundle_id=bundle_id,
                           bundle_version=bundle_version, error=str(exc), error_type=type(exc).__name__)
            kept.append(tenant)
        else:
            removed.append(tenant)
    return removed, kept


@motet.command(
    description="Withdraw a package version from its publisher's registry; tenants that run it keep running and are told.",
    timeout_seconds=120,
)
def withdraw_bundle(data: WithdrawBundleData, motet: Any = None) -> Dict[str, Any]:
    """
    Withdraw a package version (a scanning finding) from its publisher's registry.

    The version and its bytes leave the publisher's registry, the
    withdrawal is recorded there so the version is not published or
    installed again, and the package listing no longer offers it. The
    tenants that run it keep running: their install's status and history
    say ``withdrawn``, with the reason. A tenant that holds the version
    without running it (a kept older version) loses its copy, since a
    rollback to it is refused: that tenant's Valkey is woken for it, since
    it lists the file. One that cannot be woken keeps its copy, record and
    file (``copies_kept``), until its older versions are collected.
    """
    _require_platform_caller(motet, "core.withdraw_bundle")
    motet = get_motet_context()
    from motet.core.bundles import bundle_registry as registry

    redis_client = motet.redis
    if redis_client is None:
        raise BundleDeployError("Redis client unavailable", details={})
    publisher = _publisher(data)
    asked_by = str(getattr(motet, "principal_id", "") or "")
    try:
        entry = registry.withdraw_package(
            redis_client, publisher=publisher, name=data.bundle_id, bundle_version=data.bundle_version,
            reason=data.reason, by=asked_by,
        )
    except registry.BundleRegistryError as e:
        raise BundleDeployError(str(e), details=dict(e.details)) from e

    from_whom = registry.installed_publishers(redis_client, data.bundle_id)
    running: List[str] = []
    idle: List[str] = []
    for tenant, version in sorted(registry.installed_tenants(redis_client, data.bundle_id).items()):
        if from_whom.get(tenant, publisher) != publisher:
            continue
        if version == data.bundle_version:
            registry.mark_install_withdrawn(redis_client, tenant, data.bundle_id, reason=data.reason, by=asked_by)
            running.append(tenant)
        elif tenant != publisher and registry.get_package(redis_client, tenant, data.bundle_id, data.bundle_version):
            idle.append(tenant)
    # Last: waking a tenant can be slow, and every install that runs the version is marked by now.
    copies_removed, copies_kept = _remove_idle_copies(redis_client, idle, data.bundle_id, data.bundle_version)
    logger.warning("withdraw_bundle_complete", bundle_id=data.bundle_id, bundle_version=data.bundle_version,
                   publisher=publisher, reason=data.reason, running=running, copies_removed=copies_removed,
                   copies_kept=copies_kept,
                   requested_by=asked_by)
    return {
        "deploy_status": "withdrawn",
        "bundle_id": data.bundle_id,
        "bundle_version": data.bundle_version,
        "manifest_version": entry.get("manifest_version", ""),
        "publisher": publisher,
        "reason": data.reason,
        "running": running,
        "copies_removed": copies_removed,
        "copies_kept": copies_kept,
    }


def entry_discovery(redis_client: Any, bundle_id: str,
                    entry: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """An installed version's stored catalog and its discovery descriptors, from its files (a hot path or the artifact).

    Raises:
        BundleDeployError: a hot install without its path, or an artifact that is not available.
    """
    from motet.core.bundles.bundle_registry import MODE_HOT

    bundle_version = str(entry.get("bundle_version") or "")
    owner = str(entry.get("owner") or "")
    fingerprint = str(entry.get("source_fingerprint") or "")
    if entry.get("mode") == MODE_HOT:
        if not fingerprint.startswith("hot:"):
            raise BundleDeployError(
                f"Hot bundle '{bundle_id}' is missing a hot: source fingerprint",
                details={"bundle_id": bundle_id, "bundle_version": bundle_version, "source_fingerprint": fingerprint},
            )
        version_files = _read_bundle_files_local(Path(fingerprint[len("hot:"):]))
    else:
        artifact_bytes = _fetch_artifact(redis_client, bundle_id, bundle_version, owner=owner)
        if not artifact_bytes:
            raise BundleDeployError(
                f"Artifact for '{bundle_id}' version '{bundle_version}' not available",
                details={"bundle_id": bundle_id, "bundle_version": bundle_version, "owner": owner},
            )
        version_files = _artifact_to_bundle_files(artifact_bytes)
    catalog = _get_catalog(redis_client, bundle_id, owner=owner) or {}
    return catalog, _version_discovery(bundle_id, catalog, version_files)


def republish_tenant_discovery(redis_client: Any, tenant_id: str) -> Dict[str, str]:
    """Write the discovery source of every bundle ``tenant_id`` installed itself into its catalog, from the records.

    For a tenant whose source intents were lost: a shared platform install
    reaches the tenant's seats in the platform catalog blob, so only the
    tenant's own installs are written. A version marker naming a version
    whose source is gone is dropped first, so the publish writes it. The
    outcome per bundle (``bundle_discovery`` outcomes, or ``failed: …``).
    """
    from motet.core.bundles import bundle_discovery
    from motet.core.bundles import registry_views as views

    tid = normalize_tenant_id(tenant_id)
    outcomes: Dict[str, str] = {}
    for entry in views.entries(redis_client, tid):
        bundle_id = str(entry.get("bundle_id") or "")
        if not bundle_id or entry.get("shared") or tid not in (entry.get("tenant_ids") or []):
            continue
        if not bundle_discovery.has_source(tid, bundle_id):
            redis_client.hdel(bundle_discovery.versions_key(tid), bundle_id)
        try:
            _catalog, descriptors = entry_discovery(redis_client, bundle_id, entry)
            outcomes[bundle_id] = bundle_discovery.publish_version(
                redis_client, tid, bundle_id, str(entry.get("bundle_version") or ""), descriptors,
                wait_seconds=bundle_discovery.DEPLOY_LOCK_WAIT_SECONDS, writer="republish",
            )
        except Exception as exc:
            logger.error("republish_bundle_discovery_failed", tenant_id=tid, bundle_id=bundle_id, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
            outcomes[bundle_id] = f"failed: {exc}"
    return outcomes


def _propagate_version(
    motet: Any,
    redis_client: Any,
    bundle_id: str,
    entry: Dict[str, Any],
) -> Dict[str, Any]:
    """Have the live workers of the owners that run one installed version of a bundle converge on it again."""
    from motet.core.bundles.bundle_registry import MODE_HOT

    bundle_version = str(entry.get("bundle_version") or "")
    owners = list(entry.get("tenant_ids") or [])
    is_hot = entry.get("mode") == MODE_HOT
    targeting = BundleTargeting(**(entry.get("targeting") or {}))

    outcome: Dict[str, Any] = {"bundle_version": bundle_version, "owners": owners, "acked": [], "failed": [],
                               "pending": [], "mode": "hot" if is_hot else "artifact"}
    # The version's discovery source is written again where it is missing,
    # live workers or not: this is how a publish that could not write it is repaired.
    catalog, descriptors = entry_discovery(redis_client, bundle_id, entry)
    discovery = _publish_bundle_discovery(
        bundle_id, targeting, bundle_version=bundle_version, owners=owners,
        descriptors=descriptors, redis_client=redis_client,
    )
    outcome["discovery_failed"] = _discovery_failed(bundle_id, discovery)
    # The version's surfaces in each owner's catalog too: the platform is their one writer.
    # With no stored catalog nothing says what they are, so the owners' rows stay.
    if catalog:
        try:
            outcome["surfaces"], outcome["schedules"] = _surfaces_and_schedules(redis_client, bundle_id, catalog,
                                                                                owners)
        except Exception as e:
            logger.error("propagate_bundle_surfaces_register_failed", bundle_id=bundle_id, error=str(e),
                         exc_info=True)
            outcome["surfaces_error"] = str(e)

    live_workers = _resolve_live_targeted_workers(redis_client, targeting, bundle_id=bundle_id, owners=owners)
    if not live_workers:
        logger.warning("propagate_bundle_no_live_workers", bundle_id=bundle_id, bundle_version=bundle_version,
                       owners=owners, mode=outcome["mode"])
    else:
        converged = _converge(redis_client, bundle_id=bundle_id, owners=owners,
                              expect=_expectation(redis_client, bundle_id, live_workers, bundle_version),
                              reason="propagate")
        outcome["acked"] = converged["acked"]
        outcome["failed"] = converged["failed"]
        outcome["pending"] = converged["pending"]
    _notify_discovery(redis_client, bundle_id, owners, outcome["acked"], discovery)
    return outcome


def override_problems(schedules: List[Dict[str, Any]], overrides: Dict[str, Dict[str, Any]]) -> List[str]:
    """Why an organization's overrides of an app package's declared schedules cannot be kept ([] when they can)."""
    from motet.core.orchestration.scheduling.cron_utils import timezone_problem, validate_cron_expression
    from motet_sdk.schedule_files import cadence_problem

    names = {s["name"] for s in schedules}
    problems: List[str] = []
    for name, override in overrides.items():
        if name not in names:
            problems.append(f"{name!r} is not one of the package's declared schedules")
            continue
        extra = sorted(set(override) - {"cron", "interval_seconds", "timezone", "paused"})
        if extra:
            problems.append(f"{name}: {', '.join(extra)} cannot be changed; only the timing and paused")
        cron, interval = override.get("cron"), override.get("interval_seconds")
        if cron and interval:
            problems.append(f"{name}: one of cron or interval_seconds")
        if cron and not validate_cron_expression(str(cron)):
            problems.append(f"{name}: {cron!r} is not a cron expression")
        cadence = cadence_problem(cron or None, interval)
        if cadence:
            problems.append(f"{name}: {cadence}")
        problem = timezone_problem(override.get("timezone"))
        if problem:
            problems.append(f"{name}: {problem}")
    return problems


@motet.command(
    description="Set an organization's project and overrides for an app package's declared schedules, then make "
                "its schedules match them.",
    timeout_seconds=120,
)
def set_declared_schedules(data: DeclaredSchedulesData, motet: Any = None) -> Dict[str, Any]:
    """Keep the organization's choices on its install and reconcile its schedules the package declared."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.declared_schedules import reconcile

    _require_platform_caller(motet, "core.set_declared_schedules")
    motet = get_motet_context()
    redis_client = motet.redis
    tenant = normalize_tenant_id(data.tenant_id)
    install = registry.get_install(redis_client, tenant, data.bundle_id)
    if install is None:
        raise BundleDeployError(f"{tenant!r} does not run {data.bundle_id!r}", details={"bundle_id": data.bundle_id})
    catalog = _get_catalog(redis_client, data.bundle_id, owner=tenant) or {}
    schedules = list(catalog.get("schedules") or [])
    problems = override_problems(schedules, data.overrides or {}) if data.overrides is not None else []
    if problems:
        raise BundleDeployError("; ".join(problems), details={"bundle_id": data.bundle_id})
    install = registry.set_schedule_choices(redis_client, tenant, data.bundle_id, project=data.project,
                                            overrides=data.overrides) or install
    report = reconcile(tenant, data.bundle_id, schedules, namespace=declared_namespace(catalog),
                       project_id=install.schedules_project, overrides=dict(install.schedule_overrides))
    return {"bundle_id": data.bundle_id, "tenant_id": tenant, "project": install.schedules_project or "default",
            "overrides": dict(install.schedule_overrides), "reconciled": report}


@motet.command(
    description="Set an organization's size class and seat count for a package it runs, then start its MCP server "
                "instances over on the new class.",
    timeout_seconds=120,
)
def set_bundle_seats(data: BundleSeatsData, motet: Any = None) -> Dict[str, Any]:
    """Keep the organization's seat choice on its install, checked against the version and its plan."""
    from motet.core.bundles.seat_settings import installed_catalog

    _require_platform_caller(motet, "core.set_bundle_seats")
    motet = get_motet_context()
    redis_client = motet.redis
    tenant = normalize_tenant_id(data.tenant_id)
    install, catalog = installed_catalog(redis_client, tenant, data.bundle_id)
    if install is None or catalog is None:
        raise BundleDeployError(f"{tenant!r} does not run {data.bundle_id!r}", details={"bundle_id": data.bundle_id})
    _require_seat_settings(data.bundle_id, catalog, tenant, data.size_class, data.count)
    from motet.core.bundles.seat_settings import seats_setting

    _require_seat_budget(data.bundle_id, catalog, tenant, seats_setting(data.size_class or None, data.count))
    applied = _apply_seat_settings(redis_client, tenant, data.bundle_id, data.size_class or "", data.count,
                                   replace=True)
    return {"bundle_id": data.bundle_id, "tenant_id": tenant, **applied}


@motet.command(
    description="Have the live workers of a bundle's owners converge on the version each has installed.",
    timeout_seconds=180,
)
def propagate_bundle(data: PropagateBundleData, motet: Any = None) -> Dict[str, Any]:
    """
    Have the live workers of a bundle's owners converge on the version each
    owner has installed, without re-fetching or re-linting.

    Each owner's discovery entries for the version are written where they
    are missing (``discovery_failed`` names any that could not be), live
    workers or not; then each owner's live workers converge.
    """
    _require_platform_caller(motet, "core.propagate_bundle")
    motet = get_motet_context()
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import registry_views as views

    redis_client = motet.redis
    if redis_client is None:
        raise BundleDeployError("Redis client unavailable", details={})
    owners = views.owners_of(redis_client, data.bundle_id, data.tenant_ids)
    if not owners:
        raise BundleDeployError(f"Bundle '{data.bundle_id}' not found in registry", details={})

    by_version: Dict[str, List[str]] = {}
    for owner in owners:
        held = registry.get_install(redis_client, owner, data.bundle_id)
        if held is not None:
            by_version.setdefault(held.bundle_version, []).append(owner)

    outcomes = [
        _propagate_version(motet, redis_client, data.bundle_id,
                           views.fleet_entry(redis_client, data.bundle_id, group) or {})
        for group in by_version.values()
    ]
    acked = [w for o in outcomes for w in o["acked"]]
    failed = [w for o in outcomes for w in o["failed"]]
    pending = [w for o in outcomes for w in o["pending"]]
    lead = outcomes[0]
    if not acked and not failed and not pending:
        return {
            "deploy_status": BundleDeployStatus.FAILED.value,
            "bundle_id": data.bundle_id,
            "bundle_version": lead["bundle_version"],
            "acked_workers": [],
            "failed_workers": [],
            "discovery_failed": sorted({c for o in outcomes for c in o.get("discovery_failed") or []}),
            "note": "No live targeted workers available for propagate",
        }

    status = _status_of(acked, failed + pending)
    _set_install_status(redis_client, data.bundle_id, owners, status)
    return {
        "deploy_status": status,
        "bundle_id": data.bundle_id,
        "bundle_version": lead["bundle_version"],
        "versions": {o["bundle_version"]: o["owners"] for o in outcomes},
        "acked_workers": acked,
        "failed_workers": failed,
        "pending_workers": pending,
        "discovery_failed": sorted({c for o in outcomes for c in o.get("discovery_failed") or []}),
        "mode": lead["mode"],
    }


# ---------------------------------------------------------------------------
# Schedule cancellation helper
# ---------------------------------------------------------------------------

def _reconcile_declared_schedules(redis_client: Any, bundle_id: str, schedules: List[Dict[str, Any]],
                                  owners: List[str], namespace: str = "") -> Dict[str, Any]:
    """Each owner's schedules the bundle declared made to match ``schedules`` (empty: cancelled), with the
    owner's project and overrides from its install. The platform's own install has none."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.declared_schedules import declared_rows, reconcile
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    out: Dict[str, Any] = {}
    for owner in dict.fromkeys(o for o in owners if o and not is_platform_tenant_id(o)):
        try:
            if not schedules and not declared_rows(owner, bundle_id):
                continue
            install = registry.get_install(redis_client, owner, bundle_id)
            out[owner] = reconcile(owner, bundle_id, schedules, namespace=namespace,
                                   project_id=install.schedules_project if install else "",
                                   overrides=dict(install.schedule_overrides) if install else {})
        except Exception as e:
            logger.error("declared_schedules_reconcile_failed", bundle_id=bundle_id, owner=owner, error=str(e),
                         error_type=type(e).__name__, exc_info=True)
            out[owner] = {"error": str(e)}
    return out


def _cancel_bundle_schedules(bundle_id: str, tenant_ids: Optional[List[str]] = None) -> None:
    """Cancel the active schedules that reference ``bundle_id``: every tenant's, or only ``tenant_ids``'."""
    only = {normalize_tenant_id(t) for t in (tenant_ids or []) if normalize_tenant_id(t)}
    try:
        from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
        from motet.core.orchestration.scheduling.models import ScheduleFilter

        manager = ScheduledCommandManager()
        # Every schedule, not one page of them.
        all_schedules = manager.list_schedules(ScheduleFilter(limit=None))
        for sched in all_schedules:
            # ScheduleMetadata stores command payload in metadata["original_command_data"]
            cmd_data = (sched.metadata or {}).get("original_command_data") if hasattr(sched, "metadata") else {}
            sched_bundle = getattr(sched, "bundle_id", None) or (cmd_data.get("bundle_id") if isinstance(cmd_data, dict) else None)
            if sched_bundle != bundle_id:
                continue
            if only and normalize_tenant_id(getattr(sched, "tenant_id", "")) not in only:
                continue
            try:
                manager.delete_schedule(sched.schedule_id)
                logger.info("bundle_schedule_cancelled", schedule_id=sched.schedule_id, bundle_id=bundle_id)
            except Exception as e:
                logger.warning("bundle_schedule_cancel_failed", schedule_id=getattr(sched, "schedule_id", "?"), error=str(e))
    except Exception as e:
        logger.warning("cancel_bundle_schedules_failed", bundle_id=bundle_id, error=str(e))
