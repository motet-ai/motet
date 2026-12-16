"""
Motet - Seat usage record: seat runs in Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    The record of seat time: ``audit.seat_usage``, one row per seat run (one
    seat serving one tenant from its start or claim to its stop). The
    platform worker's ingest writes it from each tenant's usage stream
    (``platform:seats:usage:platform``, appended by the seat registry, each entry naming its run's tenant); a
    run's start and stop entries land on one row, keyed by (seat id, run
    start), in either order, and an entry read twice changes nothing.

    The fleet reconcile closes runs no stop reached (``close_lost_runs``):
    a run whose seat record names a newer run, or none, or that hibernated
    without its stop being ingested. The cost API reads seat-hours,
    committed GiB-hours, wakes and cold wakes per tenant, role and day,
    each run counted only for the part of it inside the window asked, and
    the same per package (``seat_packages``: a bundle seat's or workspace's
    bundle, an MCP server seat's service) with the package's largest peak
    and its out-of-memory kills.

    A run that quiesced carries what it used: ``peak_mib`` (the bundle
    process cgroup's peak, else the guest's largest process, since that
    process started), ``oom_kills`` (during this run) and ``quiesce_mib``
    (the guest's memory in use at quiesce). A run that was discarded
    without a quiesce leaves them NULL.

Dependencies:
    - psycopg: the audit database connection (ingest, reconcile, read)
    - motet.core.distributed.seats.usage: the stream entries' fields and stop kinds
    - motet.core.distributed.seats.registry: the seat records the reconcile checks open runs against

Usage:
    from motet.core.cost.seat_usage_record import row_from_usage_event, write_seat_usage, seat_totals
    write_seat_usage(conn, [row_from_usage_event(entry_id, fields)])
    totals = seat_totals(cur, ["acme"], start, end)   # seat_hours, gib_hours, wakes, cold_wakes
    by_package = seat_packages(cur, ["acme"], start, end)   # per package: hours, peak_mib, oom_kills

Notes:
    - Every read filters on its tenants; under the API's reader role,
      row-level security enforces the same scope.
    - A run still open is counted up to now.
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

import structlog

logger = structlog.get_logger(__name__)

TABLE = "audit.seat_usage"
# A run younger than this is never closed by the reconcile: its stop may be on the way.
OPEN_GRACE_SECONDS = 120
CLOSE_BATCH = 1000

COLUMNS = ("seat_id", "started_at", "tenant_id", "role", "host_id", "size_class", "mem_mib", "wake", "wake_seconds",
           "stopped_at", "stop", "package", "peak_mib", "oom_kills", "quiesce_mib")

# A start and its stop meet on one row; each fills what it knows and never blanks what the other wrote.
UPSERT_SQL = (
    f"INSERT INTO {TABLE} ({', '.join(COLUMNS)}) VALUES ({', '.join('%(' + c + ')s' for c in COLUMNS)}) "
    "ON CONFLICT (seat_id, started_at) DO UPDATE SET "
    "tenant_id = EXCLUDED.tenant_id, "
    "role = COALESCE(NULLIF(EXCLUDED.role, ''), seat_usage.role), "
    "host_id = COALESCE(NULLIF(EXCLUDED.host_id, ''), seat_usage.host_id), "
    "size_class = COALESCE(NULLIF(EXCLUDED.size_class, ''), seat_usage.size_class), "
    "mem_mib = GREATEST(EXCLUDED.mem_mib, seat_usage.mem_mib), "
    "wake = COALESCE(NULLIF(EXCLUDED.wake, ''), seat_usage.wake), "
    "wake_seconds = COALESCE(EXCLUDED.wake_seconds, seat_usage.wake_seconds), "
    "stopped_at = COALESCE(EXCLUDED.stopped_at, seat_usage.stopped_at), "
    "stop = COALESCE(NULLIF(EXCLUDED.stop, ''), seat_usage.stop), "
    "package = COALESCE(NULLIF(EXCLUDED.package, ''), seat_usage.package), "
    "peak_mib = GREATEST(EXCLUDED.peak_mib, seat_usage.peak_mib), "
    "oom_kills = COALESCE(EXCLUDED.oom_kills, seat_usage.oom_kills), "
    "quiesce_mib = COALESCE(EXCLUDED.quiesce_mib, seat_usage.quiesce_mib), "
    "updated_at = now()"
)


def _epoch(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _count(value: Any) -> Optional[int]:
    """A non-negative whole number from an entry field; None when absent or not one."""
    if value in (None, ""):
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def row_from_usage_event(_entry_id: str, fields: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """One row from a usage stream entry; None without a seat, tenant or run start."""
    seat_id = str(fields.get("seat_id") or "").strip()
    tenant_id = normalize_tenant_id(fields.get("tenant_id"))
    started_at = _epoch(fields.get("started_at"))
    if not seat_id or not tenant_id or started_at is None:
        return None
    try:
        mem_mib = max(int(float(fields.get("mem_mib") or 0)), 0)
    except (TypeError, ValueError):
        mem_mib = 0
    return {
        "seat_id": seat_id,
        "started_at": started_at,
        "tenant_id": tenant_id,
        "role": str(fields.get("role") or ""),
        "host_id": str(fields.get("host_id") or ""),
        "size_class": str(fields.get("size_class") or ""),
        "mem_mib": mem_mib,
        "wake": str(fields.get("wake") or ""),
        "wake_seconds": _float(fields.get("wake_seconds")),
        "stopped_at": _epoch(fields.get("stopped_at")) if fields.get("stopped_at") else None,
        "stop": str(fields.get("stop") or ""),
        "package": str(fields.get("package") or ""),
        "peak_mib": _count(fields.get("peak_mib")),
        "oom_kills": _count(fields.get("oom_kills")),
        "quiesce_mib": _count(fields.get("quiesce_mib")),
    }


def write_seat_usage(conn: Any, rows: Sequence[Dict[str, Any]]) -> int:
    """Upsert rows in one transaction; the number given."""
    if not rows:
        return 0
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(UPSERT_SQL, list(rows))
    return len(rows)


# --- the reconcile ---


def close_lost_runs(registry: Any, *, connect: Optional[Callable[..., Any]] = None, url: str = "",
                    now: Optional[float] = None, grace_seconds: float = OPEN_GRACE_SECONDS) -> Dict[str, Any]:
    """Close open runs whose seat record no longer runs them; what was closed.

    Same run, hibernated: closed as hibernated when the record last
    changed (its stop entry, when it is ingested, sets the exact time).
    Anything else (no record, a record for a newer run, a run the
    registry stopped without an entry): closed as orphaned, at the newer
    run's start or now. A stop entry ingested later overwrites either.
    """
    from motet.core.audit.ingest import audit_database_url
    from motet.core.distributed.seats.registry import STATE_HIBERNATED, STATE_RUNNING, STATE_STOPPED
    from motet.core.distributed.seats.usage import STOP_HIBERNATED, STOP_ORPHANED, STOP_STOPPED

    url = url or audit_database_url()
    if not url:
        return {"status": "skipped", "reason": "no audit database URL on this worker"}
    if connect is None:
        import psycopg

        connect = psycopg.connect
    moment = time.time() if now is None else float(now)
    cutoff = datetime.fromtimestamp(moment - grace_seconds, tz=timezone.utc)
    closed: List[Dict[str, Any]] = []
    with connect(url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT seat_id, started_at FROM {TABLE} WHERE stopped_at IS NULL AND started_at < %s "
                        "ORDER BY started_at LIMIT %s", (cutoff, CLOSE_BATCH))
            open_runs = cur.fetchall()
        updates = []
        for seat_id, started_at in open_runs:
            begun = started_at.timestamp()
            record = registry.get(seat_id)
            same_run = record is not None and abs(float(record.run_started_at or 0) - begun) < 0.001
            if same_run and record.state == STATE_RUNNING:
                continue
            if same_run and record.state == STATE_HIBERNATED:
                stop, at = STOP_HIBERNATED, max(float(record.updated_at or moment), begun)
            elif same_run and record.state == STATE_STOPPED:
                stop, at = STOP_STOPPED, max(float(record.updated_at or moment), begun)
            elif record is not None and float(record.run_started_at or 0) > begun:
                stop, at = STOP_ORPHANED, min(float(record.run_started_at), moment)
            else:
                stop, at = STOP_ORPHANED, moment
            updates.append((datetime.fromtimestamp(at, tz=timezone.utc), stop, seat_id, started_at))
            closed.append({"seat_id": seat_id, "started_at": begun, "stop": stop})
        if updates:
            with conn.transaction(), conn.cursor() as cur:
                cur.executemany(f"UPDATE {TABLE} SET stopped_at = %s, stop = %s, updated_at = now() "
                                "WHERE seat_id = %s AND started_at = %s AND stopped_at IS NULL", updates)
    if closed:
        logger.info("seat_usage_runs_closed", closed=len(closed), seats=sorted({c["seat_id"] for c in closed})[:20])
    return {"status": "success", "open": len(open_runs), "closed": closed}


# --- reads ---


def _seconds(start_param: str, end_param: str) -> str:
    """A run's seconds inside [start, end); an open run counts to ``now``."""
    return (f"GREATEST(0, EXTRACT(EPOCH FROM (LEAST(COALESCE(stopped_at, %(now)s), {end_param}) "
            f"- GREATEST(started_at, {start_param}))))")


def seat_totals(cur: Any, tenant_ids: Sequence[str], start: datetime, end: datetime, *,
                now: Optional[datetime] = None) -> Dict[str, Any]:
    """Seat time in [start, end) for the tenants: seat-hours, committed GiB-hours, wakes and cold wakes."""
    params = {"tenants": list(tenant_ids), "start": start, "end": end, "now": now or datetime.now(timezone.utc)}
    cur.execute(
        f"SELECT coalesce(sum(secs), 0), coalesce(sum(secs * mem_mib), 0), "
        "count(*) FILTER (WHERE started_at >= %(start)s), "
        "count(*) FILTER (WHERE started_at >= %(start)s AND wake = 'cold') "
        f"FROM (SELECT started_at, wake, mem_mib, {_seconds('%(start)s', '%(end)s')} AS secs FROM {TABLE} "
        "WHERE tenant_id = ANY(%(tenants)s) AND started_at < %(end)s "
        "AND COALESCE(stopped_at, %(now)s) > %(start)s) runs",
        params,
    )
    secs, mib_secs, wakes, cold = cur.fetchone()
    return {
        "seat_hours": round(float(secs) / 3600, 4),
        "seat_gib_hours": round(float(mib_secs) / 1024 / 3600, 4),
        "seat_wakes": int(wakes),
        "seat_cold_wakes": int(cold),
    }


def seat_days(cur: Any, tenant_ids: Sequence[str], start: datetime, days: int, *,
              now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Seat time per UTC day, tenant and role for ``days`` days from ``start``, oldest first."""
    end = start + timedelta(days=days)
    params = {"tenants": list(tenant_ids), "start": start, "end": end, "now": now or datetime.now(timezone.utc)}
    in_day = _seconds("d.day", "(d.day + interval '1 day')")
    cur.execute(
        "SELECT day, tenant_id, role, sum(secs), sum(secs * mem_mib), "
        "count(*) FILTER (WHERE started_at >= day), count(*) FILTER (WHERE started_at >= day AND wake = 'cold') "
        f"FROM (SELECT d.day, u.tenant_id, u.role, u.started_at, u.wake, u.mem_mib, "
        f"{in_day} AS secs "
        "FROM generate_series(%(start)s::timestamptz, %(end)s::timestamptz - interval '1 day', interval '1 day') AS d(day) "
        f"JOIN {TABLE} u ON u.started_at < d.day + interval '1 day' AND COALESCE(u.stopped_at, %(now)s) > d.day "
        "WHERE u.tenant_id = ANY(%(tenants)s)) runs "
        "GROUP BY day, tenant_id, role ORDER BY day, tenant_id, role",
        params,
    )
    out: List[Dict[str, Any]] = []
    for day, tenant_id, role, secs, mib_secs, wakes, cold in cur.fetchall():
        out.append({
            "date": day.astimezone(timezone.utc).strftime("%Y-%m-%d"),
            "tenant_id": tenant_id,
            "role": role,
            "seat_hours": round(float(secs or 0) / 3600, 4),
            "seat_gib_hours": round(float(mib_secs or 0) / 1024 / 3600, 4),
            "seat_wakes": int(wakes),
            "seat_cold_wakes": int(cold),
        })
    return out


def seat_packages(cur: Any, tenant_ids: Sequence[str], start: datetime, end: datetime, *,
                  now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Seat time in [start, end) per tenant, role and package, with what the package's runs used; largest first.

    Only runs that name a package (bundle, workspace for a skill, MCP server
    seats). ``peak_mib`` is the largest peak any of its runs reported
    (None when none quiesced), ``oom_kills`` their sum, ``measured_runs``
    how many reported a peak, ``size_class`` the class of its latest run.
    """
    params = {"tenants": list(tenant_ids), "start": start, "end": end, "now": now or datetime.now(timezone.utc)}
    cur.execute(
        "SELECT tenant_id, role, package, sum(secs), sum(secs * mem_mib), count(*), max(peak_mib), "
        "coalesce(sum(oom_kills), 0), count(peak_mib), (array_agg(size_class ORDER BY started_at DESC))[1] "
        f"FROM (SELECT tenant_id, role, package, started_at, size_class, mem_mib, peak_mib, oom_kills, "
        f"{_seconds('%(start)s', '%(end)s')} AS secs FROM {TABLE} "
        "WHERE tenant_id = ANY(%(tenants)s) AND package <> '' AND started_at < %(end)s "
        "AND COALESCE(stopped_at, %(now)s) > %(start)s) runs "
        "GROUP BY tenant_id, role, package ORDER BY sum(secs * mem_mib) DESC, tenant_id, role, package",
        params,
    )
    out: List[Dict[str, Any]] = []
    for tenant_id, role, package, secs, mib_secs, runs, peak, oom, measured, size_class in cur.fetchall():
        out.append({
            "tenant_id": tenant_id,
            "role": role,
            "package": package,
            "size_class": size_class or "",
            "seat_hours": round(float(secs or 0) / 3600, 4),
            "seat_gib_hours": round(float(mib_secs or 0) / 1024 / 3600, 4),
            "runs": int(runs),
            "measured_runs": int(measured),
            "peak_mib": int(peak) if peak is not None else None,
            "oom_kills": int(oom or 0),
        })
    return out


def delete_before(conn: Any, cutoff: datetime, *, batch: int = 5000) -> int:
    """Delete runs that ended before ``cutoff``, in batches; how many."""
    total = 0
    while True:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(
                f"DELETE FROM {TABLE} WHERE (seat_id, started_at) IN ("
                f"SELECT seat_id, started_at FROM {TABLE} WHERE stopped_at < %s LIMIT %s)",
                (cutoff, batch),
            )
            removed = cur.rowcount or 0
        total += removed
        if removed < batch:
            return total


__all__ = ["COLUMNS", "OPEN_GRACE_SECONDS", "TABLE", "UPSERT_SQL", "close_lost_runs", "delete_before",
           "row_from_usage_event", "seat_days", "seat_packages", "seat_totals", "write_seat_usage"]
