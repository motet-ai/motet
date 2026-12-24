"""
Motet - Tenant projection: the compute domain and the tenant index in Valkey

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    The write-through projection of the tenant catalog record into the
    Valkey keys seats and other readers without a database login read:
    ``{tenant}:tenant:domain`` (the compute domain hash), the tenant's
    membership of ``motet:tenant:index``, and of ``motet:tenant:disabled``
    when its status is ``disabled``, ``{tenant}:tenant:catalog_file_sharing``
    and ``{tenant}:tenant:catalog_workflow_sharing`` (each project's file and
    workflow sharing settings), ``{tenant}:tenant:catalog_agent_accounts``
    (each project's setting for the agent's own code) and
    ``{tenant}:tenant:catalog_services`` (the organization's record of each
    Lockbox service it narrows or defines, as JSON, read by
    ``security.lockbox_services``). ``project_tenant`` applies one
    tenant's projection after a write, at the record's revision for that
    tenant, in two scripts: the tenant's keys under
    ``{tenant}:tenant:catalog_rev``, then its index and disabled-set
    membership under ``motet:catalog:rev:tenant:{tenant}``. Each refuses an
    older revision on its own, so a slower writer never overwrites a newer
    projection on either plane. ``reconcile_tenant_projection`` (run by
    the platform worker every 15 s) rebuilds every tenant whose Valkey
    revision is missing or behind, and drops index members the record does
    not know, whenever the sentinel ``motet:catalog:projected:tenant`` is
    missing (Valkey was flushed or restored) or two minutes have passed.

Dependencies:
    - motet.core.records.cache: ``ProjectionOp``, ``project``, ``reconcile_projection``
    - motet.core.tenancy.tenant_catalog_record: the record's revisions and snapshots
    - motet.core.distributed.plane_router: ``covered_tenants``, the tenants work in this context is for
    - motet.core.distributed.tenant_valkey_sleep: which tenants a pass leaves out, and an ``ASLEEP`` answer

Usage:
    from motet.core.tenancy.tenant_projection import project_tenant, reconcile_tenant_projection
    project_tenant(redis, record, "acme")          # after a write
    reconcile_tenant_projection(redis, record)     # the platform's periodic task
    for_each_tenant(redis, platform=True)          # ["platform", "acme", ...] for a listing across tenants
    fleet_seat_scopes(for_each_tenant(redis))      # ["", "acme", ...]: the scopes a listing of seats reads
    for raw in scan_each_tenant(redis, "mem:*"):   # each tenant's keys, one tenant at a time
        ...

Notes:
    - No projected key is writable by a seat: the Valkey gateway gives a
      seat read access to its own ``{tenant}:tenant:domain`` and
      ``{tenant}:tenant:catalog_*`` (the revision included) and none to
      ``motet:tenant:index``, ``motet:tenant:disabled`` or the sentinel.
    - A projection that fails after a write is logged, not raised: the
      record holds the write, and the reconcile repairs Valkey.
    - Between a flush and the next reconcile (at most 15 s) a seat may read
      no domain for a tenant; the owner accepted that gap.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Iterator, List, Optional, Set

import structlog

from motet.core.distributed.tenant_keys import (
    PLATFORM_TENANT_ID, normalize_tenant_id, product_key, seat_scope, smembers_ids, tenant_key,
)
from motet.core.records.cache import ProjectionOp, project, reconcile_projection
from motet.core.utils.redis_decode import redis_text
from motet.core.security.lockbox_services import services_key
from motet.core.tenancy.agent_accounts import agent_accounts_key
from motet.core.tenancy.project_sharing import SharedKind, sharing_key
from motet.core.tenancy.tenant_catalog_record import TenantCatalogRecord
from motet.core.tenancy.tenant_status import DISABLED_KEY

logger = structlog.get_logger(__name__)

TENANT_INDEX_KEY = product_key("tenant:index")
DOMAIN_LOGICAL = "tenant:domain"
SENTINEL_KEY = product_key("catalog:projected:tenant")


def revision_key(tenant_id: str) -> str:
    """Under ``{tenant}:tenant:``, which a seat may read and never write."""
    return tenant_key(tenant_id, "tenant:catalog_rev")


def platform_revision_key(tenant_id: str) -> str:
    """The revision of the tenant's members of the platform's index and disabled set."""
    return product_key(f"catalog:rev:tenant:{tenant_id}")


def projection_ops(tenant_id: str, domain_fields: Optional[Dict[str, str]], status: Optional[str],
                   file_sharing: Optional[Dict[str, str]] = None,
                   workflow_sharing: Optional[Dict[str, str]] = None,
                   agent_accounts: Optional[Dict[str, str]] = None,
                   services: Optional[Dict[str, str]] = None) -> List[ProjectionOp]:
    """The tenant's projected keys: its domain hash (or none), its index membership, whether it is disabled,
    its projects' file and workflow sharing settings, whether each project lets members give agents' own code their
    accounts, and its record of each Lockbox service.

    ``status`` is the tenant row's status, None when there is no row.
    """
    return [
        ProjectionOp.hash(tenant_key(tenant_id, DOMAIN_LOGICAL), domain_fields),
        ProjectionOp.member(TENANT_INDEX_KEY, tenant_id, status is not None or bool(domain_fields)),
        ProjectionOp.member(DISABLED_KEY, tenant_id, status == "disabled"),
        ProjectionOp.hash(sharing_key(tenant_id, SharedKind.FILES), file_sharing or None),
        ProjectionOp.hash(sharing_key(tenant_id, SharedKind.WORKFLOWS), workflow_sharing or None),
        ProjectionOp.hash(agent_accounts_key(tenant_id), agent_accounts or None),
        ProjectionOp.hash(services_key(tenant_id), services or None),
    ]


def project_tenant(redis: Any, record: TenantCatalogRecord, tenant_id: str) -> bool:
    """Project one tenant at the record's current revision; True when Valkey took it."""
    try:
        rev, domain_fields, status, file_sharing, workflow_sharing, agent_accounts, services = record.snapshot(tenant_id)
        if rev <= 0:
            return False
        return project(redis, revision_key(tenant_id), rev,
                       projection_ops(tenant_id, domain_fields, status, file_sharing, workflow_sharing, agent_accounts,
                                      services),
                       platform_revision_key=platform_revision_key(tenant_id))
    except Exception as exc:
        logger.error("tenant_projection_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return False


def reconcile_tenant_projection(redis: Any, record: TenantCatalogRecord, *, force: bool = False) -> Dict[str, Any]:
    """Rebuild missing or stale tenant projections and drop index ids the record does not know."""

    def _drop_unknown(_owners: Set[str]) -> Dict[str, Any]:
        known = set(record.indexed_ids())
        stale = sorted({redis_text(m) for m in (redis.smembers(TENANT_INDEX_KEY) or set())} - known)
        if stale:
            redis.srem(TENANT_INDEX_KEY, *stale)
        return {"dropped_from_index": stale}

    return reconcile_projection(
        redis, label="tenant", sentinel_key=SENTINEL_KEY, revisions=record.revisions, revision_key=revision_key,
        rebuild=lambda tenant_id: project_tenant(redis, record, tenant_id), after=_drop_unknown, force=force,
        platform_revision_key=platform_revision_key,
    )


def fleet_tenant_ids(redis: Any) -> List[str]:
    """The platform tenant, then every tenant in the index: what a listing across tenants reads."""
    return fleet_tenants_from(smembers_ids(redis, TENANT_INDEX_KEY))


def fleet_tenants_from(index_members: Iterable[Any]) -> List[str]:
    """``fleet_tenant_ids`` from members of ``TENANT_INDEX_KEY`` an async caller read itself."""
    tenants = {normalize_tenant_id(redis_text(m)) for m in index_members} - {"", PLATFORM_TENANT_ID}
    return [PLATFORM_TENANT_ID, *sorted(tenants)]


def for_each_tenant(redis: Any, *, platform: bool = False) -> List[str]:
    """Every tenant in the index, and the platform tenant first with ``platform``: work across tenants goes one at a time.

    Each tenant's keys are on its own plane, so a pass over tenants reads
    one tenant's keys at a time instead of one pattern over every tenant.
    Work done for named tenants (``plane_router.covering``) gets those
    tenants, whatever the index and the asleep set say. Otherwise a tenant whose own Valkey sleeps is left out unless this is its work
    (``tenant_valkey_sleep.waking``): the pass would only be told it sleeps.
    So is one the current work leaves asleep (``leaving_asleep``: a
    migration run that records it as pending). The asleep set is a hint; a
    tenant it misses is reached with a login that does not wake it, since
    the work is not its own.
    """
    from motet.core.distributed.plane_router import covered_tenants
    from motet.core.distributed.tenant_valkey_sleep import passed_over

    covered = covered_tenants()
    if covered is not None:
        return [t for t in covered if platform or t != PLATFORM_TENANT_ID]
    tenants = fleet_tenant_ids(redis)
    tenants = tenants if platform else tenants[1:]
    skip = passed_over()
    if skip:
        tenants = [t for t in tenants if t not in skip]
    return tenants


def scan_each_tenant(redis: Any, logical_match: str, *, platform: bool = False, count: int = 1000,
                     tenant_ids: Optional[Iterable[str]] = None, **scan_options: Any) -> Iterator[Any]:
    """SCAN ``{tenant}:{logical_match}`` in each tenant in turn: a scan across tenants that never spans planes.

    ``tenant_ids`` limits it to those tenants (``platform`` is then ignored);
    ``scan_options`` go to each ``scan_iter`` (``_type="stream"``). A tenant
    that falls asleep under the scan is passed over (logged), like one
    asleep when it began, unless the work is that tenant's: named in
    ``tenant_ids``, covered (``plane_router.covering``) or woken for
    (``tenant_valkey_sleep.waking``). Then its ``ASLEEP`` is raised.
    """
    from motet.core.distributed.plane_router import covered_tenants
    from motet.core.distributed.tenant_valkey_sleep import skipped_tenant, wakes_for

    named = tenant_ids is not None or covered_tenants() is not None
    tenants = list(tenant_ids) if tenant_ids is not None else for_each_tenant(redis, platform=platform)
    for tenant_id in tenants:
        try:
            yield from redis.scan_iter(match=f"{tenant_id}:{logical_match}", count=count, **scan_options)
        except Exception as exc:
            if named or wakes_for(tenant_id) or not skipped_tenant(exc, what=f"scan {logical_match}",
                                                                   tenant_id=tenant_id):
                raise


def fleet_seat_scopes(tenant_ids: Iterable[str]) -> List[str]:
    """The scopes a listing of seats reads: the unprefixed (platform and blank) keys, then each tenant's."""
    scopes = {seat_scope(t) for t in tenant_ids} - {""}
    return ["", *sorted(scopes)]


__all__ = [
    "SENTINEL_KEY",
    "TENANT_INDEX_KEY",
    "fleet_seat_scopes",
    "fleet_tenant_ids",
    "for_each_tenant",
    "fleet_tenants_from",
    "scan_each_tenant",
    "platform_revision_key",
    "project_tenant",
    "projection_ops",
    "reconcile_tenant_projection",
    "revision_key",
]
