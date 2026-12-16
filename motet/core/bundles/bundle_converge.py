"""
Motet - Bundle Install Convergence

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    How a deploy waits for the workers to take up an install. No command
    carries a bundle to a worker: ``_notify`` advances each owner's registry
    generation and sends ``bundle_registry_changed`` on the owner's event
    channel (the platform's on the platform channel, which every worker
    hears); each worker syncs itself and writes its report row.
    ``_converge`` notifies, then waits for the live workers it expects
    (``_wait_for_reports``, resending the notice every
    ``CONVERGE_RENOTIFY_SECONDS`` for a seat that subscribed late) and sorts
    them into acked, failed and pending, with each acked worker's report
    entry for the catalog.

    ``_resolve_live_targeted_workers`` picks the live workers a targeting
    selects: by heartbeat, by tenant assignment (a tenant-targeted bundle
    resolves to that tenant's pool), by worker id and tags, and a bundle
    worker only for its own bundle. ``_expectation`` and ``_status_of``
    turn that into what each worker should hold and the deploy's status.

Dependencies:
    - motet.core.bundles.bundle_registry: generations and report rows
      (imported where used)
    - motet.core.bundles.bundle_reload: the registry-changed event name and
      the loaded status a report carries
    - motet.core.workers.events: safe_publish for the notice
    - motet.core.distributed.worker_readiness / worker_tenancy: live workers
      and their tenants
    - motet.core.bundles.deploy_models: BundleTargeting, BundleDeployStatus

Usage:
    from motet.core.bundles.bundle_converge import (
        _converge, _expectation, _resolve_live_targeted_workers, _status_of,
    )

    workers = _resolve_live_targeted_workers(redis_client, targeting, bundle_id="sales")
    outcome = _converge(redis_client, bundle_id="sales", owners=["acme"],
                        expect=_expectation(redis_client, "sales", workers, version), reason="publish")
    status = _status_of(outcome["acked"], outcome["failed"] + outcome["pending"])

Notes:
    - ``MOTET_BUNDLE_CONVERGE_TIMEOUT_SECONDS`` (default 60) bounds the wait.
      A worker that is not live, or does not report in time, is ``pending``;
      it converges on its own when it next syncs.
    - With no owner, ``_converge`` sends nothing and returns empty lists.
    - ``_notify`` writes each changed owner's name index
      (``bundle_names.publish_indexes``) before it advances the generation.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

import structlog

from motet.core.utils.env import env_float
from motet.core.bundles.deploy_models import BundleDeployStatus, BundleTargeting
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Live-worker detection
# ---------------------------------------------------------------------------

CONVERGE_TIMEOUT_ENV = "MOTET_BUNDLE_CONVERGE_TIMEOUT_SECONDS"
DEFAULT_CONVERGE_TIMEOUT_SECONDS = 60.0
CONVERGE_POLL_SECONDS = 0.25
# While workers are still expected, the notice is sent again this often: a
# seat that subscribed after the first one (it was still waking) hears it.
CONVERGE_RENOTIFY_SECONDS = 5.0


def converge_timeout_seconds() -> float:
    """How long a deploy waits for the live workers it expects to report."""
    return env_float(CONVERGE_TIMEOUT_ENV, DEFAULT_CONVERGE_TIMEOUT_SECONDS)


def _report_owners(workers: List[str]) -> Dict[str, str]:
    """Worker id to the registry its report is in: its tenant's, or the platform's."""
    from motet.core.bundles.bundle_registry import normalize_owner
    from motet.core.distributed.worker_tenancy import product_tenants

    tenants = product_tenants(list(workers)) if workers else {}
    return {worker_id: normalize_owner(tenants.get(worker_id)) for worker_id in workers}


def _publish_notice(generations: Dict[str, str], *, bundle_id: str, reason: str) -> None:
    """Tell each owner's workers the registry is at ``generations`` (idempotent: the same notice again is harmless).

    A notice about a product tenant goes on that tenant's channel; one
    about the platform on the platform channel, which every worker hears.
    """
    from motet.core.bundles.bundle_reload import REGISTRY_CHANGED_EVENT
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet.core.workers.events import safe_publish

    for owner, generation in generations.items():
        safe_publish({
            "kind": REGISTRY_CHANGED_EVENT,
            "source": "bundle_deploy",
            # No tenant puts the platform's notice on the platform channel, which every worker hears.
            "data": {"tenant_id": None if owner == PLATFORM_TENANT_ID else owner, "owner": owner,
                     "bundle_id": bundle_id, "generation": generation, "reason": reason},
        })


def _notify(redis_client: Any, owners: List[str], *, bundle_id: str, reason: str) -> Dict[str, str]:
    """Write each owner's name index, advance its generation and tell its workers. Returns owner to generation.

    The index is written first, so a worker that converges on the new generation finds the new names.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.bundle_names import publish_indexes

    changed = list(dict.fromkeys(registry.normalize_owner(o) for o in owners))
    publish_indexes(redis_client, changed)
    generations: Dict[str, str] = {}
    for owner in changed:
        generations[owner] = registry.bump_generation(redis_client, owner)
    _publish_notice(generations, bundle_id=bundle_id, reason=reason)
    logger.info("bundle_registry_notified", bundle_id=bundle_id, change=reason, generations=generations)
    return generations


def _converged(report: Dict[str, Any], targets: Dict[str, str]) -> bool:
    """Whether a worker's report reached ``targets`` for the registries it reads."""
    seen = report.get("generations") or {}
    relevant = {owner: generation for owner, generation in targets.items() if owner in seen}
    if not relevant:
        return False
    try:
        return all(int(seen[owner]) >= int(generation) for owner, generation in relevant.items())
    except (TypeError, ValueError):
        return False


def _wait_for_reports(
    redis_client: Any, workers: List[str], targets: Dict[str, str], bundle_id: str, *,
    timeout: Optional[float] = None, reason: str = "",
) -> Tuple[Dict[str, Optional[Dict[str, Any]]], List[str]]:
    """Wait until each worker's report reaches ``targets``.

    Returns (worker to what it holds of ``bundle_id``, None when nothing) for
    the workers that reported, and the ones that did not in time. While
    workers are still expected the notice goes out again every
    ``CONVERGE_RENOTIFY_SECONDS``, for a seat that subscribed after the
    first (it was still waking when the notice went out).
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.workers.concurrency_primitives import worker_sleep

    owners = _report_owners(workers)
    started = time.monotonic()
    deadline = started + (converge_timeout_seconds() if timeout is None else timeout)
    next_notice = started + CONVERGE_RENOTIFY_SECONDS
    held: Dict[str, Optional[Dict[str, Any]]] = {}
    pending = list(workers)
    while pending:
        for worker_id in list(pending):
            report = registry.get_report(redis_client, owners[worker_id], worker_id)
            if report is not None and _converged(report, targets):
                held[worker_id] = (report.get("bundles") or {}).get(bundle_id)
                pending.remove(worker_id)
        now = time.monotonic()
        if not pending or now >= deadline:
            break
        if now >= next_notice:
            _publish_notice(targets, bundle_id=bundle_id, reason=reason or "again")
            logger.info("bundle_registry_notified_again", bundle_id=bundle_id, pending=pending, generations=targets)
            next_notice = now + CONVERGE_RENOTIFY_SECONDS
        worker_sleep(CONVERGE_POLL_SECONDS)
    return held, pending


def _converge(
    redis_client: Any,
    *,
    bundle_id: str,
    owners: List[str],
    expect: Dict[str, Optional[str]],
    reason: str,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """Tell the owners' workers the registry changed and wait for the ones in ``expect`` to report.

    ``expect`` maps a worker to the version it should then hold, or None
    when it should hold none. Returns the workers that reported that
    (``acked``), another version or a failed load (``failed``), nothing in
    time (``pending``), and each acked worker's report entry (``results``), the
    ack a catalog is completed from. With no owner nothing is sent.
    """
    from motet.core.bundles.bundle_reload import LOAD_LOADED

    outcome: Dict[str, Any] = {"generations": {}, "acked": [], "failed": [], "pending": [], "results": []}
    if not owners:
        return outcome
    targets = _notify(redis_client, owners, bundle_id=bundle_id, reason=reason)
    held, pending = _wait_for_reports(redis_client, list(expect), targets, bundle_id, timeout=timeout, reason=reason)
    outcome["generations"] = targets
    outcome["pending"] = pending
    for worker_id, wanted in expect.items():
        if worker_id in pending:
            logger.warning("bundle_converge_timed_out", bundle_id=bundle_id, worker_id=worker_id, change=reason)
            continue
        entry = held.get(worker_id) or {}
        status = str(entry.get("load_status") or "")
        version = str(entry.get("bundle_version") or "")
        if wanted is None:
            if entry:
                logger.warning("bundle_converge_still_held", bundle_id=bundle_id, worker_id=worker_id,
                               bundle_version=version, status=status)
                outcome["failed"].append(worker_id)
            else:
                outcome["acked"].append(worker_id)
        elif status == LOAD_LOADED and version == str(wanted):
            outcome["acked"].append(worker_id)
            outcome["results"].append({**entry, "worker_id": worker_id})
        else:
            logger.warning("bundle_converge_worker_failed", bundle_id=bundle_id, worker_id=worker_id,
                           wanted=wanted, held_version=version, status=status, error=entry.get("error"))
            outcome["failed"].append(worker_id)
    logger.info("bundle_converged", bundle_id=bundle_id, change=reason, acked=outcome["acked"],
                failed=outcome["failed"], pending=pending)
    return outcome


def _fleet_version(redis_client: Any, bundle_id: str) -> Optional[str]:
    """The version a worker that serves every tenant holds of ``bundle_id``: the first owner's."""
    from motet.core.bundles import bundle_registry as registry

    for _owner, install in registry.installs_for(redis_client, registry.registry_owners(redis_client)):
        if install.name == bundle_id:
            return install.bundle_version
    return None


def _expectation(redis_client: Any, bundle_id: str, workers: List[str], bundle_version: str) -> Dict[str, Optional[str]]:
    """What each of ``workers`` should hold after the install: the version, or, on a worker that serves
    every tenant, the version the first owner runs (it holds one version of a name)."""
    owners = _report_owners(workers)
    fleet = _fleet_version(redis_client, bundle_id) if any(o == "platform" for o in owners.values()) else None
    return {w: (fleet if owners[w] == "platform" and fleet else bundle_version) for w in workers}


def _status_of(acked: List[str], failed: List[str]) -> str:
    """complete when nothing failed; degraded when some worker loaded; failed otherwise."""
    if not failed:
        return BundleDeployStatus.COMPLETE.value
    return BundleDeployStatus.DEGRADED.value if acked else BundleDeployStatus.FAILED.value


def _resolve_live_targeted_workers(
    redis_client: Any,
    targeting: Optional[BundleTargeting],
    bundle_id: Optional[str] = None,
    owners: Optional[List[str]] = None,
) -> List[str]:
    """
    Return list of currently live worker IDs that match the bundle targeting.

    ``owners`` are the registries that hold the version being deployed: a
    worker assigned to a product tenant outside them is left out, since its
    tenant runs another version or none.

    Uses the worker readiness heartbeat keys (worker:readiness:{worker_id}).
    A worker is considered live if its heartbeat was seen within WORKER_HEARTBEAT_STALE_SECS.
    A bundle seat (it serves ``bundle:<id>``) is a candidate only for its
    own ``bundle_id``; a platform worker never is.
    """
    from motet.core.distributed.tenant_keys import is_platform_tenant_id
    from motet.core.workers.components import BUNDLE_PREFIX, PLATFORM, bundle_component

    try:
        from motet.core.distributed.worker_readiness import WorkerReadinessService
        svc = WorkerReadinessService()
        # get_ready_workers() returns List[str] (worker IDs)
        ready_ids: List[str] = svc.get_ready_workers()
    except Exception as e:
        logger.warning("live_worker_detection_failed", error=str(e))
        return []

    tenant_ids = (
        [normalize_tenant_id(t) for t in (targeting.tenant_ids or []) if normalize_tenant_id(t)]
        if targeting is not None
        else []
    )

    # Tenant-targeted bundles resolve to that tenant's worker pool
    # automatically (ADR-0151) — operators do not list worker_ids by hand.

    from motet.core.distributed.worker_tenancy import MISMATCH, routing_tenants

    infos = {worker_id: svc.get_worker_info(worker_id) for worker_id in ready_ids}
    # A seat's tenant is the seat registry's, never only its own roster row:
    # a bundle is tenant code and must not reach another tenant's seat.
    trusted = routing_tenants(
        {wid: getattr(info, "assigned_tenant_id", None) if info else None for wid, info in infos.items()}
    )
    candidates = []
    for worker_id in ready_ids:
        worker_info = infos.get(worker_id)
        served = set(worker_info.serves or []) if worker_info else set()
        assigned = trusted.get(worker_id)
        if assigned == MISMATCH:
            continue

        # Platform workers are orchestrators, not AI workers, even when targeting is omitted.
        if PLATFORM in served:
            continue
        # Blank checkout-pool workers never receive bundles until claimed, and
        # a row with no assignment serves no tenant.
        if not assigned or assigned == "unassigned":
            continue
        own_bundle = {c for c in served if c.startswith(BUNDLE_PREFIX)}
        if own_bundle and (not bundle_id or bundle_component(bundle_id) not in own_bundle):
            continue
        if not is_platform_tenant_id(assigned) and owners is not None and assigned not in owners:
            continue

        candidates.append((worker_id, assigned))

    matched = []
    for worker_id, assigned in candidates:
        if targeting is None:
            matched.append(worker_id)
            continue

        if tenant_ids and assigned not in tenant_ids:
            # Fail-closed: only the targeted tenants' pools.
            continue

        # Worker ID filter
        if targeting.worker_ids and worker_id not in targeting.worker_ids:
            continue
        matched.append(worker_id)
    return matched
