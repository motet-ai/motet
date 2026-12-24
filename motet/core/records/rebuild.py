"""
Motet - Records: rebuild Valkey working state once after a loss

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Valkey working state that is rebuilt from a Postgres record after a
    flush or restore carries a marker key: present while the state is
    whole, gone with everything else when Valkey loses it. ``rebuild_once``
    is the one shape every such family uses: when the marker is missing,
    take a lease, look again, run the rebuild, then set the marker. Every
    platform member may call it on the same pass; one rebuilds, the others
    find the lease held (or the marker back) and skip. The lease is renewed
    on a thread of its own while the rebuild runs, so a long rebuild keeps it.

    Families: a tenant's live data from the change log (with its artifact
    listing and search indexes), a tenant's budget counters from the spend
    record, and the schedule due set from the schedule record.

Dependencies:
    - motet.core.distributed.redis_manager: ``acquire_distributed_lock_sync`` (the lease)
    - motet.core.workers.platform_member: ``member_lock_holder`` (the member token the lease carries)
    - motet.core.workers.concurrency_primitives: ``WorkerThread`` / ``WorkerEvent`` (the lease's renewal)

Usage:
    from motet.core.records.rebuild import rebuild_lock_key, rebuild_once
    rebuilt = rebuild_once(redis, marker_key, rebuild_lock_key("schedules:due"),
                           lambda: write_due_set(redis), label="schedule_due")
    # None: the marker stands, or another member holds the lease

Notes:
    - The lease is a ``DistributedLock`` under the platform member's token,
      named ``lock:platform:kv_rebuild:*``, so the survivors' sweep drops
      a lost member's lease; its TTL ends one nobody sweeps.
    - The marker is set only after ``fn`` returns: a rebuild that raises
      leaves it missing and the next pass tries again.
    - The renewal stops when ``fn`` returns or raises; a renewal that finds
      the lease gone logs a warning and stops. A rebuild that outlives its
      lease is still safe as long as ``fn`` only writes back what Valkey
      lacks (or replaces the whole set).
"""

from __future__ import annotations

import time
from typing import Any, Callable, Optional, TypeVar

import structlog

from motet.core.distributed.tenant_keys import scoped_lock_key

logger = structlog.get_logger(__name__)

T = TypeVar("T")

REBUILD_LOCK_PREFIX = scoped_lock_key(None, "kv_rebuild:")
REBUILD_LEASE_SECONDS = 600
# The lease is renewed every third of its TTL, and never more often than this.
MIN_RENEW_SECONDS = 1.0


def rebuild_lock_key(name: str) -> str:
    """``lock:platform:kv_rebuild:{name}``: the lease one rebuild of ``name`` holds."""
    return f"{REBUILD_LOCK_PREFIX}{name}"


def rebuild_once(
    redis: Any,
    marker_key: str,
    lock_key: str,
    fn: Callable[[], T],
    *,
    label: str,
    ttl_seconds: int = REBUILD_LEASE_SECONDS,
) -> Optional[T]:
    """Run ``fn`` and set ``marker_key`` when the marker is missing and this caller wins ``lock_key``.

    Returns what ``fn`` returned, or None when the marker stands or another
    caller holds the lease. ``fn``'s errors propagate (the marker stays missing).
    """
    if redis.exists(marker_key):
        return None
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync
    from motet.core.workers.platform_member import member_lock_holder

    lease = acquire_distributed_lock_sync(
        client_id="platform_jobs", lock_key=lock_key, lock_value=member_lock_holder(), ttl_seconds=ttl_seconds,
    )
    if lease is None:
        logger.info("record_rebuild_skipped", family=label, lock_key=lock_key, reason="another caller holds the lease")
        return None
    stop_renewing = _renew_while_held(lease, lock_key, ttl_seconds)
    try:
        if redis.exists(marker_key):
            return None
        result = fn()
        redis.set(marker_key, str(int(time.time())))
        return result
    finally:
        stop_renewing()
        lease.release_sync()


def _renew_while_held(lease: Any, lock_key: str, ttl_seconds: int) -> Callable[[], None]:
    """Renew ``lease`` every third of its TTL on a thread of its own; returns the function that stops it."""
    from motet.core.workers.concurrency_primitives import WorkerEvent, WorkerThread

    stopped = WorkerEvent()

    def _renew() -> None:
        while not stopped.wait(max(MIN_RENEW_SECONDS, ttl_seconds / 3)):
            try:
                if not lease.renew_sync():
                    logger.warning("record_rebuild_lease_lost", lock_key=lock_key)
                    return
            except Exception as exc:
                logger.warning("record_rebuild_lease_renew_failed", lock_key=lock_key, error=str(exc),
                               error_type=type(exc).__name__)

    renewer = WorkerThread(target=_renew, daemon=True)
    renewer.start()

    def _stop() -> None:
        stopped.set()
        renewer.join(timeout=5)

    return _stop


__all__ = ["REBUILD_LEASE_SECONDS", "REBUILD_LOCK_PREFIX", "rebuild_lock_key", "rebuild_once"]
