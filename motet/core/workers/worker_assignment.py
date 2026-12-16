"""
Motet - Worker Tenant Assignment

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Process-level tenant assignment for a worker (tenant compute domains).
    A worker advertises exactly one assignment for its whole lifetime:

    - a product tenant id — the worker serves only that tenant's commands,
      loads only that tenant's bundles, registers that tenant's MCP
      servers' tools, and subscribes only to that tenant's event channel (plus the platform
      channel)
    - ``platform`` — the platform's own catalog tenant and lifecycle / admin pool;
      never product traffic; not a claimable compute domain
    - ``unassigned`` — a blank warm-checkout-pool worker; never routable
      until claimed for a tenant
    - ``None`` — a fleet process that is not a worker (the API, the
      scheduler, a CLI): it reads the whole fleet and every tenant's event
      channel but takes no commands. A worker never runs with ``None``:
      ``require_worker_assignment`` refuses it at boot, so every worker is
      the platform's, a tenant's seat, or a blank seat waiting for its claim

    Checkout is one-way: a blank worker can be claimed for a tenant exactly
    once and can never return to the blank pool (Python cannot unload tenant
    bundle code). Recycling means terminating the process.

Dependencies:
    - motet.core.distributed.tenant_keys: tenant id validation and channel names
    - motet.core.workers.concurrency_primitives: pool-agnostic locking

Usage:
    from motet.core.workers.worker_assignment import (
        get_worker_assignment,
        assigned_product_tenant_id,
        is_blank_pool_worker,
        worker_event_channels,
        claim_tenant_assignment,
    )

    require_worker_assignment()               # a worker's boot: raises with no assignment
    assignment = get_worker_assignment()      # "acme" | "platform" | "unassigned" | None (not a worker)
    tenant = assigned_product_tenant_id()     # "acme" | None
    channels = worker_event_channels()        # explicit SUBSCRIBE list, or None for a fleet process
    adopt_seat_kind("media", wake_payload)    # a media or device broker seat's wake

Notes:
    - Assignment is resolved once from ``MOTET_WORKER_ASSIGNED_TENANT_ID`` /
      ``MOTET_WORKER_BLANK_POOL`` and cached; ``claim_tenant_assignment`` and
      a seat's wake (``adopt_seat_assignment``, ``adopt_seat_kind``) are the
      only mutations and only move ``unassigned`` → tenant. Claim sets
      ``MOTET_MCP_ENABLED=true`` before starting the tenant MCP watcher.
    - ``worker_event_channels`` returns ``None`` only for a fleet process
      that is not a worker (the API): its event consumer uses the wildcard
      ``PSUBSCRIBE *:events:channel``. Every worker subscribes to explicit
      channels.
"""

from __future__ import annotations

import os
import time
from typing import List, Optional

import structlog

from ..distributed.tenant_keys import (
    event_bus_channel,
    product_key,
)
from .concurrency_primitives import WorkerLock
from motet.core.utils.env import env_flag
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

# Assignment sentinels. ``platform`` is also the platform's own catalog tenant id
# (valid Redis prefix / catalog row) but is reserved as a *product compute
# domain* — workers get it from env, not from claim/provision.
ASSIGNMENT_PLATFORM = "platform"
ASSIGNMENT_UNASSIGNED = "unassigned"

ENV_ASSIGNED_TENANT = "MOTET_WORKER_ASSIGNED_TENANT_ID"
ENV_BLANK_POOL = "MOTET_WORKER_BLANK_POOL"

_UNRESOLVED = "__unresolved__"
_assignment_lock = WorkerLock()
_assignment: Optional[str] = _UNRESOLVED


def _resolve_from_env() -> Optional[str]:
    """Resolve the boot-time assignment from environment variables."""
    if env_flag(ENV_BLANK_POOL):
        return ASSIGNMENT_UNASSIGNED
    raw = normalize_tenant_id(os.getenv(ENV_ASSIGNED_TENANT, ""))
    if not raw:
        return None
    if raw == ASSIGNMENT_PLATFORM:
        return ASSIGNMENT_PLATFORM
    if raw == ASSIGNMENT_UNASSIGNED:
        return ASSIGNMENT_UNASSIGNED
    try:
        from motet.core.tenancy.tenant_domains import normalize_domain_tenant_id

        return normalize_domain_tenant_id(raw)
    except ValueError as exc:
        # A worker meant for one tenant must not quietly serve everyone: it
        # refuses to start, and the operator sees why.
        logger.error("worker_assignment_invalid_env", env_var=ENV_ASSIGNED_TENANT, value=raw, error=str(exc))
        raise RuntimeError(
            f"{ENV_ASSIGNED_TENANT}={raw!r} is not a usable tenant id ({exc}); "
            "set a valid tenant slug, 'platform' or 'unassigned'"
        ) from exc


def _refuse_fleet_bundle_worker(assignment: Optional[str]) -> Optional[str]:
    """A bundle worker serves one tenant (or waits in the blank pool), never the whole fleet.

    A bundle worker with the platform assignment, or none, would read the
    fleet queues next to a tenant's bundle code, so it refuses to start.
    """
    from motet.core.bundles.hosting import ENV_WORKER_BUNDLE, worker_bundle_id

    if worker_bundle_id() and assignment in (None, ASSIGNMENT_PLATFORM):
        raise RuntimeError(
            f"{ENV_WORKER_BUNDLE} is set, so this worker hosts one tenant's bundle; set "
            f"{ENV_ASSIGNED_TENANT} to that tenant (or {ENV_BLANK_POOL}=1 for a pool worker)"
        )
    return assignment


def _tell_tenant_log(assignment: Optional[str]) -> None:
    """The seat log seals content lines under the tenant this worker serves (none for platform, blank, fleet)."""
    from motet.core.seat import tenant_log

    tenant_log.set_tenant(None if assignment in (None, ASSIGNMENT_PLATFORM, ASSIGNMENT_UNASSIGNED) else assignment)


def get_worker_assignment() -> Optional[str]:
    """Current assignment: tenant id, ``platform``, ``unassigned``, or None (a fleet process, not a worker)."""
    global _assignment
    if _assignment == _UNRESOLVED:
        with _assignment_lock:
            if _assignment == _UNRESOLVED:
                _assignment = _refuse_fleet_bundle_worker(_resolve_from_env())
                if _assignment:
                    logger.info("worker_assignment_resolved", assignment=_assignment)
                _tell_tenant_log(_assignment)
    return _assignment


def assigned_product_tenant_id() -> Optional[str]:
    """The product tenant this worker serves, or None (platform / blank / not a worker)."""
    assignment = get_worker_assignment()
    if assignment in (None, ASSIGNMENT_PLATFORM, ASSIGNMENT_UNASSIGNED):
        return None
    return assignment


def is_blank_pool_worker() -> bool:
    """True while this worker sits in the warm checkout pool (never routable)."""
    return get_worker_assignment() == ASSIGNMENT_UNASSIGNED


def is_platform_worker() -> bool:
    """True when this worker is reserved for lifecycle / admin work."""
    return get_worker_assignment() == ASSIGNMENT_PLATFORM


def require_worker_assignment() -> str:
    """This worker's assignment; raises when it has none.

    Every worker is the platform's (``platform``), a tenant's seat (a tenant
    id) or a blank seat waiting for its claim (``unassigned``). A worker
    with none would take every tenant's work, so it refuses to boot and
    names the settings that give it an assignment.
    """
    assignment = get_worker_assignment()
    if assignment is None:
        logger.error("worker_assignment_missing", env_var=ENV_ASSIGNED_TENANT)
        raise RuntimeError(
            f"this worker has no assignment: set {ENV_ASSIGNED_TENANT} to its tenant (or 'platform'), "
            f"or {ENV_BLANK_POOL}=1 for a blank seat that waits for its claim"
        )
    return assignment


def serves_whole_fleet() -> bool:
    """True for the platform worker and for fleet processes that are not workers (the API, the scheduler).

    Only these consume the fleet queues (scheduler ticks, schedule fires,
    unrouted fallbacks), run fleet-wide maintenance (stale-worker cleanup,
    the continuation sweep) and read the full roster. A tenant or blank
    worker runs tenant code: they read only their own stream and their tenant's roster, and touch
    only their own keys.
    """
    return get_worker_assignment() in (None, ASSIGNMENT_PLATFORM)


def roster_tenant() -> Optional[str]:
    """The tenant whose roster this worker reads when it does not serve the whole fleet."""
    return assigned_product_tenant_id()


def worker_event_channels(assignment: Optional[str] = _UNRESOLVED) -> Optional[List[str]]:
    """
    Explicit EventBus channels for this worker's assignment.

    Returns:
        - ``[{tenant}:events:channel, motet:events:channel]`` for a tenant worker
        - ``[motet:events:channel]`` for platform and blank checkout-pool workers
        - ``None`` for a fleet process that is not a worker (the API: wildcard PSUBSCRIBE)
    """
    if assignment == _UNRESOLVED:
        assignment = get_worker_assignment()
    if assignment is None:
        return None
    platform_channel = product_key("events:channel")
    if assignment in (ASSIGNMENT_PLATFORM, ASSIGNMENT_UNASSIGNED):
        return [platform_channel]
    return [event_bus_channel(assignment), platform_channel]


def adopt_seat_assignment(tenant_id: str) -> str:
    """A woken bundle, media or device broker seat takes the tenant its wake payload names (no claim sequence).

    The seat comes from a golden with no tenant, like a blank; its wake
    payload is platform-written, so the tenant is adopted directly. Allowed
    from ``unassigned`` or the same tenant; any other assignment raises.
    """
    global _assignment

    from motet.core.tenancy.tenant_domains import normalize_domain_tenant_id

    tid = normalize_domain_tenant_id(tenant_id)
    get_worker_assignment()
    with _assignment_lock:
        if _assignment not in (ASSIGNMENT_UNASSIGNED, tid):
            raise RuntimeError(f"adopt_seat_assignment: worker is assigned to {_assignment!r}, not {tid!r}")
        _assignment = tid
    os.environ[ENV_ASSIGNED_TENANT] = tid
    os.environ.pop(ENV_BLANK_POOL, None)
    _tell_tenant_log(tid)
    logger.info("worker_seat_assignment_adopted", assignment=tid)
    return tid


def adopt_seat_kind(kind: str, payload: dict) -> str:
    """A woken media or device broker seat takes the worker kind and tenant its wake payload names; the tenant.

    Sets ``MOTET_WORKER_KIND``, adopts the tenant (``adopt_seat_assignment``)
    and recomputes the cached worker context's components, which
    registration advertises. Idempotent: a warm restore applies the same
    values again.

    Raises:
        RuntimeError: The payload names another kind, or no tenant.
    """
    from motet.core.workers.components import ENV_WORKER_KIND

    named = str(payload.get("worker_kind") or "").strip()
    if named != kind:
        raise RuntimeError(f"a {kind} seat's wake names worker kind {named!r}")
    tenant_id = str(payload.get("assigned_tenant_id") or "").strip()
    if not tenant_id:
        raise RuntimeError(f"a {kind} seat's wake names no tenant")
    os.environ[ENV_WORKER_KIND] = kind
    tid = adopt_seat_assignment(tenant_id)
    from motet.core.workers.tasks import refresh_cached_components

    refresh_cached_components()
    return tid


def claim_tenant_assignment(tenant_id: str, *, worker_id: str) -> dict:
    """
    Claim this blank checkout-pool worker for a tenant (one-way).

    Orchestrates the full checkout sequence:

    1. Validate: worker must currently be ``unassigned``; tenant must have a
       provisioned domain in the tenant catalog.
    2. Flip the process assignment.
    3. Re-register readiness with ``assigned_tenant_id`` so the router can
       select this worker for the tenant.
    4. Narrow the event subscription to the tenant + platform channels.
    5. Adopt the tenant discovery catalog (``{tenant}:fd:``) and swap the
       worker's active function-discovery store.
    6. Run bundle startup catch-up (now permitted by the tenant gate).
    7. Reconcile the tenant discovery index (adopt the published catalog).
    8. Start the MCP watcher for the tenant, last, so its
       background catch-up (parallel tool-list reads + tool registration)
       does not contend with bundle loading for CPU on small hosts. The
       catch-up is asynchronous either way; nothing in the claim waits on it.

    The returned dict includes ``step_seconds`` — wall-clock seconds per
    step plus ``total`` — so claim latency is attributable per phase.

    Raises:
        RuntimeError: when the worker is not blank or the tenant domain is
            missing — checkout must fail loudly, never silently degrade.
    """
    global _assignment

    from motet.core.tenancy.tenant_domains import (
        get_tenant_domain,
        normalize_domain_tenant_id,
    )

    try:
        tid = normalize_domain_tenant_id(tenant_id)
    except ValueError as e:
        raise RuntimeError(f"claim_tenant_assignment: invalid tenant id {tenant_id!r}") from e

    domain = get_tenant_domain(tid)
    if domain is None:
        raise RuntimeError(
            f"claim_tenant_assignment: tenant {tid!r} has no provisioned domain; "
            "run core.provision_tenant first"
        )

    # Resolve before taking the lock (get_worker_assignment acquires the same
    # non-reentrant lock when the env has not been read yet).
    get_worker_assignment()
    with _assignment_lock:
        current = _assignment
        if current != ASSIGNMENT_UNASSIGNED:
            raise RuntimeError(
                f"claim_tenant_assignment: worker assignment is {current!r}; "
                "only blank (unassigned) checkout-pool workers can be claimed, "
                "and checkout is one-way"
            )
        _assignment = tid
    _tell_tenant_log(tid)

    os.environ["MOTET_MCP_ENABLED"] = "true"
    os.environ[ENV_ASSIGNED_TENANT] = tid
    os.environ.pop(ENV_BLANK_POOL, None)

    steps: dict = {"tenant_id": tid}
    step_seconds: dict = {}
    claim_started = time.monotonic()

    # 3. Listen on the tenant's stream, then move the registration under the
    #    tenant (routing resolves the seat there once its row is), then carry
    #    over what the old stream holds unread.
    step_started = time.monotonic()
    try:
        from motet.core.distributed.worker_readiness import get_readiness_service
        from motet.core.workers.taskiq_app import move_listen_stream

        def _move_registration() -> None:
            if not get_readiness_service().move_to_tenant(worker_id, tid):
                raise RuntimeError(f"blank worker {worker_id!r} has no registration to move")

        stream = move_listen_stream(worker_id, tid, then=_move_registration)
        steps["registration"] = "moved"
        steps["stream"] = stream
    except Exception as e:
        logger.error("worker_claim_registration_failed", worker_id=worker_id,
                     tenant_id=tid, error=str(e), exc_info=True)
        raise RuntimeError(f"claim registration update failed: {e}") from e
    finally:
        step_seconds["registration"] = round(time.monotonic() - step_started, 3)

    # 4. Narrow event subscription (picked up by the consumer loop).
    step_started = time.monotonic()
    try:
        from .event_observer_manager import get_event_observer_manager

        get_event_observer_manager().request_resubscribe(worker_event_channels(tid))
        steps["event_channels"] = worker_event_channels(tid)
    except Exception as e:
        logger.warning("worker_claim_event_resubscribe_failed",
                       worker_id=worker_id, tenant_id=tid, error=str(e))
        steps["event_channels"] = f"failed: {e}"
    step_seconds["event_resubscribe"] = round(time.monotonic() - step_started, 3)

    # 5. Adopt tenant discovery catalog and swap the active store.
    step_started = time.monotonic()
    try:
        from motet.core.workers.tasks import activate_tenant_discovery_store

        outcome = activate_tenant_discovery_store(tid)
        steps["discovery"] = outcome
        from motet.core.workers import tasks as _tasks_mod

        if _tasks_mod._last_discovery_activate_phase_seconds:
            step_seconds["discovery_activate_phases"] = dict(
                _tasks_mod._last_discovery_activate_phase_seconds
            )
    except Exception as e:
        logger.error("worker_claim_discovery_activation_failed",
                     worker_id=worker_id, tenant_id=tid, error=str(e), exc_info=True)
        steps["discovery"] = f"failed: {e}"
    step_seconds["discovery_activate"] = round(time.monotonic() - step_started, 3)

    # 6. Bundle sync under the new assignment.
    step_started = time.monotonic()
    try:
        from motet.core.bundles.bundle_reload import sync_installs

        synced = sync_installs("claim")
        steps["bundles_loaded"] = len(synced.get("loaded") or [])
    except Exception as e:
        logger.warning("worker_claim_bundle_catchup_failed",
                       worker_id=worker_id, tenant_id=tid, error=str(e))
        steps["bundles_loaded"] = f"failed: {e}"
    step_seconds["bundle_catchup"] = round(time.monotonic() - step_started, 3)

    # 7. Reconcile the tenant discovery index now that bundles are loaded
    #    (reconcile before bundle load would drop tenant bundle extras).
    step_started = time.monotonic()
    try:
        from motet.core.workers.tasks import reconcile_function_discovery

        reconcile_function_discovery(worker_id)
        steps["discovery_reconciled"] = True
    except Exception as e:
        logger.warning("worker_claim_discovery_reconcile_failed",
                       worker_id=worker_id, tenant_id=tid, error=str(e))
        steps["discovery_reconciled"] = f"failed: {e}"
    step_seconds["discovery_reconcile"] = round(time.monotonic() - step_started, 3)

    # 8. MCP watcher for the tenant (deferred at blank boot).
    #    Started last: the watcher's background catch-up runs parallel
    #    list_tools + tool registration in this same process, and on small
    #    hosts that starves bundle loading of CPU if both run at once. The
    #    catch-up is asynchronous by design — the claim never waits on it —
    #    so starting it after bundle catch-up only shifts when MCP tools
    #    finish registering, not what the claim returns.
    step_started = time.monotonic()
    try:
        from motet.core.workers.mcp_watcher import ensure_mcp_watcher_started
        from motet.core.workers.tasks import _worker_context_cache

        ctx = _worker_context_cache.get(os.getpid()) or {}
        tool_registry = ctx.get("tool_registry")
        if tool_registry is None:
            raise RuntimeError("worker context has no tool_registry")
        ensure_mcp_watcher_started(worker_id, tool_registry)
        steps["mcp_watcher"] = "started"
    except Exception as e:
        logger.warning("worker_claim_mcp_watcher_failed",
                       worker_id=worker_id, tenant_id=tid, error=str(e))
        steps["mcp_watcher"] = f"failed: {e}"
    step_seconds["mcp_watcher_start"] = round(time.monotonic() - step_started, 3)

    step_seconds["total"] = round(time.monotonic() - claim_started, 3)
    steps["step_seconds"] = step_seconds

    logger.info("worker_claimed_for_tenant", worker_id=worker_id, **{
        k: v for k, v in steps.items() if k != "event_channels"
    })
    return steps
