"""
Motet - Worker tenancy: the tenant routing may trust for a worker

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A worker writes its own roster row (``worker:registration:{id}``),
    including ``assigned_tenant_id``, and a seat runs tenant code, so the
    roster is the worker's claim, not a fact. The seat registry
    (``motet:seats:rec:{seat_id}``) is written only by the platform and
    records the tenant each seat was started or claimed for.
    ``routing_tenants`` gives each worker the tenant routing uses:

    - a worker with a seat record (a worker or bundle seat's): its tenant,
      once its roster agrees (a roster still ``unassigned`` stays unassigned until
      the claim lands); a roster naming anything else (another tenant,
      ``platform``, or nothing) is ``MISMATCH``, which matches no tenant
      and no platform work, and is logged;
    - a worker with no record (the platform worker, a Docker blank from the
      checkout pool): its roster value, which the operator set.

    ``apply_trusted_identity`` rewrites roster rows' ``assigned_tenant_id``
    to the trusted tenant for routing.

Dependencies:
    - motet.core.distributed.seats.registry: record keys and the store
    - structlog: mismatch warnings

Usage:
    from motet.core.distributed.worker_tenancy import product_tenants, routing_tenants
    tenants = routing_tenants({"core_acme_1": "acme", "worker-1": "acme"})
    tenants["core_acme_1"]   # "acme", or MISMATCH if the registry disagrees
    product_tenants(["core_acme_1"])   # {"core_acme_1": "acme"}; None for platform or unknown workers

Notes:
    - One MGET for seat records per call; the router calls it once per
      roster refresh.
    - ``product_tenants`` narrows that to the product tenant a worker
      serves, for the platform sending each worker its commands under it
      (bundle reloads) and for fan-outs that skip other tenants' workers.
    - A registry that cannot be read leaves every worker at its roster
      value and logs an error: routing keeps working, and the gateway is
      what stops a seat editing the record.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Mapping, Optional

import structlog

from motet.core.distributed.seats.registry import TASKIQ_SEAT_ROLES
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

# Matches no tenant id (tenant ids cannot contain "!"), so
# worker_eligible_for_tenant never routes tenant or platform work to it and
# the roster publisher puts it in no group.
MISMATCH = "!tenant-mismatch"
_UNASSIGNED = "unassigned"


def _registry_store(store: Any = None) -> Any:
    if store is not None:
        return store
    from motet.core.distributed.seats.registry import get_seat_registry

    return get_seat_registry().store


def _record_tenants(worker_ids: Iterable[str], store: Any = None) -> Dict[str, str]:
    """worker id -> the seat registry's record of its tenant ("" for a seat woken for nobody)."""
    from motet.core.distributed.seats.registry import _key

    ids = [w for w in dict.fromkeys(worker_ids) if w]
    if not ids:
        return {}
    store = _registry_store(store)
    raws = store.mget([_key("rec", w) for w in ids])
    tenants: Dict[str, str] = {}
    for worker_id, raw in zip(ids, raws):
        if not raw:
            continue
        try:
            record = json.loads(raw)
        except ValueError:
            logger.error("worker_tenancy_record_unreadable", worker_id=worker_id)
            continue
        # Taskiq seats only: an MCP server or workspace seat's record names no worker's tenant.
        if record.get("role", "worker") not in TASKIQ_SEAT_ROLES:
            continue
        tenants[worker_id] = normalize_tenant_id(record.get("tenant_id"))
    return tenants


def record_tenant(worker_id: str, store: Any = None) -> Optional[str]:
    """The seat registry's tenant for one worker seat: None with no record, "" for a seat woken for nobody."""
    return _record_tenants([worker_id], store).get(worker_id)


def resolve(roster_assigned: Optional[str], record_tenant: Optional[str], *, worker_id: str = "") -> Optional[str]:
    """The routing tenant from the roster value and the registry's (None = no record)."""
    roster = (roster_assigned or "").strip().lower() or None
    if record_tenant is None:
        return roster
    if roster == _UNASSIGNED:
        return _UNASSIGNED
    if record_tenant and roster == record_tenant:
        return record_tenant
    logger.warning(
        "worker_tenant_mismatch",
        worker_id=worker_id,
        roster_tenant=roster,
        registry_tenant=record_tenant or None,
        note="excluded from routing until the roster matches the seat registry",
    )
    return MISMATCH


def routing_tenants(roster: Mapping[str, Optional[str]], *, store: Any = None) -> Dict[str, Optional[str]]:
    """worker id -> the tenant routing may use, for each worker id -> roster ``assigned_tenant_id``.

    A worker that does not serve the whole fleet reads other workers only
    from the platform-published tenant roster, whose tenants are already
    the trusted ones: the values are returned as they are.
    """
    from motet.core.workers.worker_assignment import serves_whole_fleet

    if store is None and not serves_whole_fleet():
        return {worker_id: (assigned or None) for worker_id, assigned in roster.items()}
    try:
        records = _record_tenants(roster.keys(), store)
    except Exception as exc:
        logger.error("worker_tenancy_registry_read_failed", error=str(exc), exc_info=True)
        records = {}
    return {
        worker_id: resolve(assigned, records.get(worker_id), worker_id=worker_id)
        for worker_id, assigned in roster.items()
    }


def apply_trusted_identity(rows: List[Dict[str, Any]], *, store: Any = None) -> None:
    """Overwrite each roster row's self-declared ``assigned_tenant_id`` with the routing tenant.

    A worker that does not serve the whole fleet reads other workers from
    the platform-published tenant roster, whose rows already carry the
    trusted tenant; it leaves them as they are.
    """
    from motet.core.workers.worker_assignment import serves_whole_fleet

    if store is None and not serves_whole_fleet():
        return
    ids = [str(row.get("worker_id") or "") for row in rows]
    trusted = routing_tenants({wid: row.get("assigned_tenant_id") for wid, row in zip(ids, rows)}, store=store)
    for wid, row in zip(ids, rows):
        row["assigned_tenant_id"] = trusted.get(wid)


def routing_tenant(worker_id: str, roster_assigned: Optional[str], *, store: Any = None) -> Optional[str]:
    """``routing_tenants`` for one worker."""
    return routing_tenants({worker_id: roster_assigned}, store=store)[worker_id]


def product_tenants(worker_ids: Iterable[str]) -> Dict[str, Optional[str]]:
    """worker id -> the product tenant it serves (None: platform, blank, unassigned, mismatched or unknown)."""
    from motet.core.distributed.worker_readiness import get_readiness_service
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    readiness = get_readiness_service()
    roster: Dict[str, Optional[str]] = {}
    for worker_id in worker_ids:
        info = readiness.get_worker_info(worker_id)
        roster[worker_id] = getattr(info, "assigned_tenant_id", None) if info else None
    return {
        worker_id: tenant if tenant and tenant not in (_UNASSIGNED, MISMATCH) and not is_platform_tenant_id(tenant) else None
        for worker_id, tenant in routing_tenants(roster).items()
    }


__all__ = [
    "MISMATCH", "apply_trusted_identity", "product_tenants", "record_tenant", "resolve", "routing_tenant",
    "routing_tenants",
]
