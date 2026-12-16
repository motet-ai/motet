"""
Motet - Tenant status: whether a tenant is disabled

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A tenant's ``status`` lives in ``catalog.tenants`` (``active`` or
    ``disabled``). The tenant projection mirrors the disabled ones into the
    Valkey set ``motet:tenant:disabled`` at the tenant's record revision, and
    every place that acts for a tenant asks ``tenant_disabled`` before it
    does: sign-in (JWT, service-account tokens), seat leases and device
    tokens, user grants, command dispatch, seat wakes and schedule fires. A
    disabled tenant keeps all of its data; enabling it again restores it.

Dependencies:
    - motet.core.distributed.redis_manager: the Valkey client
    - motet.core.distributed.tenant_keys: product keys, the platform tenant id
    - motet.core.tenancy.tenant_catalog_record: the stored record, read when the set cannot be trusted
    - motet.core.utils.async_helpers: ``run_blocking_io`` for that read

Usage:
    from motet.core.tenancy.tenant_status import require_tenant_enabled, tenant_disabled
    if tenant_disabled("acme"):
        ...
    require_tenant_enabled("acme", "dispatch")   # raises TenantDisabledError or TenantStatusUnreadable

Notes:
    - An answer is kept in process for ``CACHE_SECONDS`` (5), so a disable
      takes effect everywhere within that time plus the projection's write.
    - The set is trusted only while the projection's sentinel
      (``motet:catalog:projected:tenant``) is present: it is missing after a
      Valkey flush or restore until the platform's projection pass
      (``imf.catalog.project``, every 15 s) has rebuilt the set. When the
      sentinel is missing, or Valkey cannot be read, the answer comes from
      the tenant's row in the stored record (one read, through
      ``run_blocking_io``), cached like any answer.
    - When the stored record cannot be read either, the status is unknown
      and the check refuses (fails closed): ``tenant_disabled`` answers True,
      ``require_tenant_enabled`` raises ``TenantStatusUnreadable`` (a 503,
      not "disabled"). An unknown answer is not cached, so the next call
      reads again.
    - The platform tenant is never disabled.
    - Only fleet processes (the API, the platform worker)
      read the set; on a seat ``tenant_disabled`` answers
      False. A disabled tenant's seats are released, and nothing wakes or
      dispatches to new ones.
"""

from __future__ import annotations

import time
from typing import Dict, Optional, Tuple

import structlog

from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, product_key, normalize_tenant_id
from motet.core.workers.concurrency_primitives import WorkerLock

logger = structlog.get_logger(__name__)

DISABLED_KEY = product_key("tenant:disabled")
CACHE_SECONDS = 5.0

_cache: Dict[str, Tuple[float, bool]] = {}
_cache_lock = WorkerLock()


class TenantDisabledError(PermissionError):
    """The tenant is disabled: nothing acts for it until it is enabled again."""

    def __init__(self, tenant_id: str, action: str = "") -> None:
        self.tenant_id = tenant_id
        self.action = action
        super().__init__(f"Tenant {tenant_id!r} is disabled" + (f"; {action} refused" if action else ""))


class TenantStatusUnreadable(RuntimeError):
    """Neither the disabled set nor the stored record could be read: the check refuses, the tenant may be active."""

    def __init__(self, tenant_id: str, action: str = "") -> None:
        self.tenant_id = tenant_id
        self.action = action
        super().__init__(f"Tenant {tenant_id!r}'s status could not be read" + (f"; {action} refused" if action else ""))


def _from_set(tid: str) -> Optional[bool]:
    """Membership of the disabled set; None when Valkey cannot be read or the projection's sentinel is missing."""
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.tenancy.tenant_projection import SENTINEL_KEY

    try:
        pipe = get_sync_redis_client("tenant_status").pipeline(transaction=False)
        pipe.exists(SENTINEL_KEY)
        pipe.sismember(DISABLED_KEY, tid)
        projected, member = pipe.execute()
    except Exception as exc:
        logger.warning("tenant_status_read_failed", tenant_id=tid, error=str(exc), error_type=type(exc).__name__)
        return None
    if not projected:
        logger.info("tenant_status_not_projected", tenant_id=tid)
        return None
    return bool(member)  # SISMEMBER answers 1 or 0 (True/False)


def _from_record(tid: str) -> Optional[bool]:
    """The status in the tenant's stored row (no row: not disabled); None when the record cannot be read."""
    from motet.core.tenancy.tenant_catalog_record import get_tenant_catalog_record
    from motet.core.utils.async_helpers import run_blocking_io

    try:
        row = run_blocking_io(get_tenant_catalog_record().get_tenant, tid)
    except Exception as exc:
        logger.error("tenant_status_unreadable", tenant_id=tid, error=str(exc), error_type=type(exc).__name__)
        return None
    return row is not None and row.get("status") == "disabled"


def _disabled(tenant_id: Optional[str]) -> Optional[bool]:
    """True or False when the tenant's status is known, None when it is not (cached for ``CACHE_SECONDS``)."""
    tid = normalize_tenant_id(tenant_id)
    if not tid or tid == PLATFORM_TENANT_ID:
        return False
    from motet.core.workers.worker_assignment import serves_whole_fleet

    if not serves_whole_fleet():
        return False  # a seat cannot read the set; the platform and the API decide
    now = time.monotonic()
    hit = _cache.get(tid)
    if hit is not None and now - hit[0] < CACHE_SECONDS:
        return hit[1]
    disabled = _from_set(tid)
    if disabled is None:
        disabled = _from_record(tid)
        if disabled is None:
            return None
    with _cache_lock:
        _cache[tid] = (now, disabled)
    return disabled


def tenant_disabled(tenant_id: Optional[str]) -> bool:
    """True when ``tenant_id`` is disabled, or when its status cannot be read at all (fails closed)."""
    return _disabled(tenant_id) is not False


def require_tenant_enabled(tenant_id: Optional[str], action: str = "") -> None:
    """Raise ``TenantDisabledError`` when ``tenant_id`` is disabled, ``TenantStatusUnreadable`` when unknown."""
    disabled = _disabled(tenant_id)
    if disabled is None:
        raise TenantStatusUnreadable(normalize_tenant_id(tenant_id), action)
    if disabled:
        raise TenantDisabledError(normalize_tenant_id(tenant_id), action)


def forget_cached_status(tenant_id: Optional[str] = None) -> None:
    """Drop the cached answer for one tenant, or all (the process that changed it, tests)."""
    with _cache_lock:
        if tenant_id is None:
            _cache.clear()
        else:
            _cache.pop(normalize_tenant_id(tenant_id), None)


__all__ = [
    "CACHE_SECONDS", "DISABLED_KEY", "TenantDisabledError", "TenantStatusUnreadable", "forget_cached_status",
    "require_tenant_enabled", "tenant_disabled",
]
