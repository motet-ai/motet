"""
Motet - Records: restore what a tenant's Valkey lost, before the tenant's work is released

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-12

Description:
    One restore of a tenant's working state from its records, run in two
    places with the same leases:

    - the gate (``gate_tenant``): every start of a tenant's seat runs it
      first (``seats.lifecycle.start_gated``), so no work of the tenant starts on a Valkey
      that lost its data. It drains the tenant's change stream into the
      record first (so a delete the stream still holds is not undone),
      then restores, and waits for a restore another platform member is
      running rather than letting work through. Where tenant Valkeys
      sleep, the same read also fetches the tenant's stored-data migration
      stamp, and the gate runs the tenant's pending ``at_wake`` migrations
      before the seat starts (``data_migrations.at_wake``);
    - the audit ingest's housekeeping (``restore_tenant_records``), for a tenant
      whose Valkey is lost while its seats run.

    A restore brings the budget counters up to the spend record, and, when
    the tenant's ``{T}:kv:built`` marker is gone, creates its search
    indexes, rebuilds its artifact listing from S3 and writes its live rows
    back from ``records.kv`` (``change_log.rebuild_if_lost``: counters
    first, the change stream's id moved past the record, under a renewing
    lease), then rebuilds its tool catalog from the restored source intents
    when the catalog lacks a source's documents. The platform's own tenants
    have no tool catalog of their own, so theirs is left out.

Dependencies:
    - motet.core.records.change_log: ``rebuild_if_lost``, the marker key
    - motet.core.audit.ingest: the audit database URL and ``drain_tenant`` (the change stream)
    - motet.core.tools.catalog_publisher: ``rebuild_catalog_if_missing`` (the tool catalog)
    - motet.core.cost.budget_record: ``rebuild_budget_counters``
    - motet.core.artifacts.s3_artifact_store: ``rebuild_artifact_indexes``
    - motet.core.tenancy.search_indexes: ``ensure_tenant_search_indexes``
    - motet.core.devices.registry: ``reconcile_device_locators`` (the token locators of the restored devices)
    - motet.core.data_migrations.at_wake: a woken tenant's pending ``at_wake`` migrations, before its seat starts

Usage:
    from motet.core.records.tenant_restore import gate_tenant, restore_tenant_records

    gate_tenant("acme")                          # the wake path; returns at once when nothing was lost
    restore_tenant_records(redis, conn, "acme", ensure_indexes=lambda: ...)   # the ingest's housekeeping

Notes:
    - The marker is set when a tenant is created (it has no record yet), so a
      missing marker means a loss; revocation and workspace-tombstone checks
      fail closed until it is back.
    - A process that starts seats with no audit database URL has no record
      to restore from: the gate logs an error and marks the state whole.
    - The gate raises ``TenantRecordsNotRestored`` when another member's
      restore has not finished within ``GATE_WAIT_SECONDS``; the wake fails
      and its caller retries, rather than work running against a partial
      restore. It raises ``TenantWakeMigrationFailed`` when a pending
      ``at_wake`` migration did not run, for the same reason.
    - Its read is one ``EXISTS`` with sleep off, and one ``MGET`` (the
      marker and the stamp, both in the tenant's Valkey) with sleep on.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, Optional

import structlog

logger = structlog.get_logger(__name__)

GATE_WAIT_SECONDS = 600.0
GATE_POLL_SECONDS = 1.0


class TenantRecordsNotRestored(RuntimeError):
    """The tenant's working state is still being restored elsewhere; its work waits."""


def restore_tenant_records(redis: Any, conn: Any, tenant_id: str, *,
                   ensure_indexes: Callable[[], Any]) -> Optional[Dict[str, Any]]:
    """Budget counters, then (when the tenant's marker is gone) indexes, artifact listing and live rows.

    Returns the live-row rebuild's counts, or None when nothing was rebuilt
    (the marker stands or another member holds the lease). The device token
    locators are made whole after any rebuild.
    """
    from motet.core.artifacts.s3_artifact_store import rebuild_artifact_indexes
    from motet.core.cost.budget_record import rebuild_budget_counters
    from motet.core.devices.registry import reconcile_device_locators
    from motet.core.records.change_log import rebuild_if_lost

    with conn.cursor() as cur:
        rebuild_budget_counters(redis, cur, tenant_id)

    def _before_rows() -> None:
        # Search indexes first (they index rows as they land), then the artifact listing from S3.
        ensure_indexes()
        rebuild_artifact_indexes(tenant_id)

    counts = rebuild_if_lost(redis, conn, tenant_id, before=_before_rows)
    if counts is None:
        return None
    reconcile_device_locators(redis, tenant_ids=[tenant_id])
    return {**counts, "catalog": _rebuild_catalog(tenant_id)}


def _rebuild_catalog(tenant_id: str) -> str:
    """The tenant's tool catalog from its restored source intents (documents re-embedded); a failure is logged.

    The platform's own tenants have no catalog of their own (``none``): the
    platform catalog's sources are not in any tenant's record.
    """
    from motet.core.distributed.tenant_keys import PLATFORM_OWN_TENANTS
    from motet.core.tools.catalog_publisher import rebuild_catalog_if_missing

    if tenant_id in PLATFORM_OWN_TENANTS:
        return "none"

    try:
        outcome = rebuild_catalog_if_missing(tenant_id, lock_owner="records_restore")
    except Exception as exc:
        logger.error("tenant_catalog_rebuild_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return "failed"
    if outcome["status"] != "whole":
        logger.info("tenant_catalog_rebuilt_after_restore", tenant_id=tenant_id, **outcome)
    return str(outcome["status"])


def gate_tenant(tenant_id: str, *, redis: Any = None, connect: Optional[Callable[..., Any]] = None,
                wait_seconds: float = GATE_WAIT_SECONDS) -> Optional[Dict[str, Any]]:
    """Restore ``tenant_id``'s working state if its Valkey lost it, before its work is released.

    Returns the rebuild's counts, or None when the marker stood (one
    ``EXISTS``, or with sleep on one ``MGET`` that also reads the tenant's
    migration stamp) or there is no record on this process. With sleep on,
    the tenant's pending ``at_wake`` migrations run before it returns.

    Raises:
        TenantRecordsNotRestored: another member's restore did not finish within ``wait_seconds``.
        TenantWakeMigrationFailed: a pending ``at_wake`` migration did not run.
    """
    from motet.core.data_migrations.tenant_level import tenant_level_key
    from motet.core.distributed.tenant_valkey_sleep import sleep_enabled
    from motet.core.records.change_log import built_marker_key, mark_built

    if redis is None:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        redis = get_portal_redis_client("records_restore")
    marker = built_marker_key(tenant_id)
    if sleep_enabled():
        built, stamp = redis.mget([marker, tenant_level_key(tenant_id)])
        if built is not None:
            _catch_up_at_wake(tenant_id, stamp)
            return None
    elif redis.exists(marker):
        return None
    from motet.core.audit.ingest import CHANGES, audit_database_url, drain_tenant

    url = audit_database_url()
    if not url:
        # This process starts seats but holds no record to restore from: the loss is final here.
        # Say so loudly, then mark the state whole so the tenant's work (and its fail-closed
        # revocation and tombstone checks) can go on.
        logger.error("tenant_records_gate_without_record", tenant_id=tenant_id,
                     reason="no audit database URL on a process that starts seats; nothing was restored")
        mark_built(redis, tenant_id)
        return None
    if connect is None:
        import psycopg

        connect = psycopg.connect
    from motet.core.tenancy.search_indexes import ensure_tenant_search_indexes
    from motet.core.workers.concurrency_primitives import worker_sleep
    from motet.core.workers.worker_utils import get_worker_id

    started = time.monotonic()
    with connect(url, autocommit=True) as conn:
        # A delete the stream still holds reaches the record before any row is written back.
        drain_tenant(redis, conn, tenant_id, consumer=get_worker_id(), spec=CHANGES)
        rebuilt = restore_tenant_records(redis, conn, tenant_id,
                                 ensure_indexes=lambda: ensure_tenant_search_indexes(tenant_ids=[tenant_id]))
    while not redis.exists(marker):
        if time.monotonic() - started >= wait_seconds:
            raise TenantRecordsNotRestored(
                f"tenant {tenant_id!r}: its working state is still being restored; retry the wake")
        worker_sleep(GATE_POLL_SECONDS)
    logger.info("tenant_records_gate_passed", tenant_id=tenant_id, rebuilt=rebuilt is not None,
                seconds=round(time.monotonic() - started, 3))
    if sleep_enabled():
        # The Valkey lost its data, and the stamp with it: the catch-up reads the record.
        _catch_up_at_wake(tenant_id, None)
    return rebuilt


def _catch_up_at_wake(tenant_id: str, stamp: Any) -> None:
    from motet.core.data_migrations.at_wake import catch_up_at_wake

    catch_up_at_wake(tenant_id, stamp=stamp)


__all__ = ["GATE_WAIT_SECONDS", "TenantRecordsNotRestored", "gate_tenant", "restore_tenant_records"]
