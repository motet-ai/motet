"""
Motet - Command audit retention: rows are deleted by policy, not by accident

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    The retention side of the command audit record, run by the platform
    worker (``imf.audit.retention``) with the ``motet_audit_retainer``
    login (``MOTET_AUDIT_RETENTION_DATABASE_URL``):

    1. The partitions for this month and the next two exist
       (``audit.ensure_month_partition``), so ingest never waits on one.
    2. Each tenant's rows older than its retention are deleted, in
       batches: the tenant's ``audit_retention_days`` or the platform
       default (365 days), held between 30 days and the operator maximum
       (``MOTET_AUDIT_RETENTION_MAX_DAYS``, 730). Every tenant the catalog
       record knows is read from its stored domain record, a tenant whose
       Valkey sleeps included, so no tenant Valkey is read or woken; a
       tenant whose record cannot be read has nothing deleted that pass
       and is named in the report's ``unknown``.
    3. Whole partitions whose month ended before the operator maximum are
       dropped (``audit.drop_partitions_before``), which also covers the
       rows of tenants that no longer exist. After a drop this process's
       writers forget which partitions they have seen
       (``store.forget_partitions``).
    4. The cost record (``audit.model_usage``) gets the same partitions
       ahead, and its whole partitions older than
       ``MOTET_COST_RETENTION_DAYS`` (default 400) are dropped; seat runs
       (``audit.seat_usage``) that ended before the same cut are deleted,
       and so are the days of held workspace storage
       (``audit.workspace_storage``) before it.
    5. The change log (``records.kv``) loses tombstones older than 30 days
       and rows past their expiry; live rows are kept, so conversations
       stay as long as they exist.
    6. The activity record (``audit.activity_entries``) loses entries past
       their ``expires_at`` (7 days after the diagnostics part that
       recorded them ended, or the action record's retention).
    7. Machine check outcomes (``audit.check_outcomes``) go after 90 days.

Dependencies:
    - psycopg: the retention connection
    - motet.core.tenancy.tenant_domains: each tenant's stored domain and its retention
    - motet.core.audit.store: month arithmetic

Usage:
    from motet.core.audit.retention import run_retention
    report = run_retention()

Notes:
    - Batches of 5,000 rows, each its own transaction, so a large first
      run never holds a long lock.
    - Without a retention URL on this worker the run does nothing.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import structlog

from motet.core.audit.store import TABLE, forget_partitions, month_start, next_month
from motet.core.utils.env import env_int

logger = structlog.get_logger(__name__)

BATCH = 5000
# The partitioned tables this pass keeps partitions ahead for.
PARTITIONED = ("command_events", "model_usage")
COST_RETENTION_DAYS_ENV = "MOTET_COST_RETENTION_DAYS"
DEFAULT_COST_RETENTION_DAYS = 400
# A change-log tombstone outlives any change older than it that could still be in flight.
TOMBSTONE_DAYS = 30


def cost_retention_days() -> int:
    """How long cost history is kept: ``MOTET_COST_RETENTION_DAYS`` (default 400, at least 31)."""
    return max(env_int(COST_RETENTION_DAYS_ENV, DEFAULT_COST_RETENTION_DAYS), 31)
_DELETE_SQL = f"""
DELETE FROM {TABLE} WHERE (created_at, tenant_id, command_id) IN (
    SELECT created_at, tenant_id, command_id FROM {TABLE}
    WHERE tenant_id = %(tenant_id)s AND created_at < %(cutoff)s
    LIMIT %(batch)s
)
"""


def retention_database_url() -> str:
    return (os.environ.get("MOTET_AUDIT_RETENTION_DATABASE_URL") or "").strip()


def tenant_retention_days(domains: Any = None) -> Tuple[Dict[str, int], List[str]]:
    """Each tenant's audit retention in days, and the tenants whose setting could not be read.

    Every tenant the catalog record knows is read from its stored domain
    record (``TenantDomainRegistry.stored_domains``), a tenant whose Valkey
    sleeps included: no tenant Valkey is read or woken. A tenant with no
    domain is not named (its rows go when their month's partition is
    dropped at the operator maximum). A tenant whose record cannot be read
    is in the second list and is not named either, so nothing of its is
    deleted that pass. ``domains`` is the registry to read (the default one
    when None).
    """
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry, effective_audit_retention_days

    registry = domains if domains is not None else TenantDomainRegistry()
    days = {PLATFORM_TENANT_ID: effective_audit_retention_days(None)}
    unknown: List[str] = []
    for tenant_id in registry.record.indexed_ids():
        if not tenant_id or tenant_id == PLATFORM_TENANT_ID:
            continue
        try:
            record = registry.stored_domains([tenant_id]).get(tenant_id)
        except Exception as exc:
            unknown.append(tenant_id)
            logger.warning("audit_retention_unknown", tenant_id=tenant_id, error=str(exc),
                           error_type=type(exc).__name__)
            continue
        if record is not None:
            days[tenant_id] = effective_audit_retention_days(record)
    return days, unknown


def run_retention(*, connect: Optional[Callable[..., Any]] = None, now: Optional[datetime] = None,
                  tenant_days: Optional[Dict[str, int]] = None, url: str = "") -> Dict[str, Any]:
    """One retention pass; what it created, deleted and dropped."""
    from motet.core.tenancy.tenant_domains import max_audit_retention_days

    url = url or retention_database_url()
    if not url:
        return {"status": "skipped", "reason": "no audit retention URL on this worker"}
    if connect is None:
        import psycopg

        connect = psycopg.connect
    moment = now or datetime.now(timezone.utc)
    unknown: List[str] = []
    if tenant_days is not None:
        days = tenant_days
    else:
        days, unknown = tenant_retention_days()
    report: Dict[str, Any] = {"status": "success", "partitions": [], "deleted": {}, "dropped": [],
                              "cost_dropped": []}
    if unknown:
        report["unknown"] = unknown
    with connect(url, autocommit=True) as conn:
        with conn.cursor() as cur:
            for parent in PARTITIONED:
                ahead = month_start(moment)
                for _ in range(3):
                    cur.execute("SELECT audit.ensure_month_partition_of(%s, %s)", (parent, ahead))
                    report["partitions"].append(cur.fetchone()[0])
                    ahead = next_month(ahead)
        for tenant_id, keep in sorted(days.items()):
            cutoff = moment - timedelta(days=keep)
            total = 0
            while True:
                with conn.transaction(), conn.cursor() as cur:
                    cur.execute(_DELETE_SQL, {"tenant_id": tenant_id, "cutoff": cutoff, "batch": BATCH})
                    removed = cur.rowcount or 0
                total += removed
                if removed < BATCH:
                    break
            if total:
                report["deleted"][tenant_id] = total
        with conn.cursor() as cur:
            cur.execute("SELECT audit.drop_partitions_before(%s)",
                        (moment - timedelta(days=max_audit_retention_days()),))
            report["dropped"] = list(cur.fetchone()[0] or [])
            cur.execute("SELECT audit.drop_partitions_of_before(%s, %s)",
                        ("model_usage", moment - timedelta(days=cost_retention_days())))
            report["cost_dropped"] = list(cur.fetchone()[0] or [])
        if report["dropped"] or report["cost_dropped"]:
            forget_partitions()  # this process's writers ask for their months again
        from motet.core.cost.seat_usage_record import delete_before

        report["seat_runs_deleted"] = delete_before(conn, moment - timedelta(days=cost_retention_days()), batch=BATCH)
        from motet.core.cost.workspace_storage_record import delete_before as delete_storage_before

        report["storage_days_deleted"] = delete_storage_before(
            conn, (moment - timedelta(days=cost_retention_days())).date())
        from motet.core.activity.store import delete_expired

        report["activity_expired"] = delete_expired(conn, batch=BATCH)
        from motet.core.oversight.checks import delete_expired_outcomes

        report["check_outcomes_expired"] = delete_expired_outcomes(conn, batch=BATCH)
        with conn.transaction(), conn.cursor() as cur:
            cur.execute("DELETE FROM records.kv WHERE (deleted AND updated_at < %s) OR expires_at < %s",
                        (moment - timedelta(days=TOMBSTONE_DAYS), moment))
            report["kv_removed"] = max(cur.rowcount, 0)
    if (report["deleted"] or report["dropped"] or report["cost_dropped"] or report.get("kv_removed")
            or report.get("seat_runs_deleted") or report.get("storage_days_deleted") or report.get("activity_expired")
            or report.get("check_outcomes_expired")):
        logger.info("audit_retention_applied", deleted=report["deleted"], dropped=report["dropped"],
                    cost_dropped=report["cost_dropped"], kv_removed=report.get("kv_removed", 0),
                    seat_runs_deleted=report.get("seat_runs_deleted", 0),
                    storage_days_deleted=report.get("storage_days_deleted", 0),
                    activity_expired=report.get("activity_expired", 0),
                    check_outcomes_expired=report.get("check_outcomes_expired", 0))
    return report


__all__ = ["BATCH", "PARTITIONED", "TOMBSTONE_DAYS", "cost_retention_days", "retention_database_url", "run_retention",
           "tenant_retention_days"]
