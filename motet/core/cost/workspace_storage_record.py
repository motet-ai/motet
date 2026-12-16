"""
Motet - Workspace storage record: released workspaces' held volumes, metered in GiB-days

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    A released workspace (hibernated or stopped) holds its volume until it wakes or retires; that
    held storage is a metered cost line, in GiB-days. A released volume does
    not change, so the platform samples it: every pass of
    ``imf.workspaces.storage_meter`` sums, per tenant, the bytes its
    released kept workspaces use (their last reports,
    ``workspace_usage``) and charges the bytes held since the tenant's
    previous sample for the time between, split at UTC midnight, to
    ``audit.workspace_storage`` (one row per tenant and UTC day, in
    byte-seconds). ``audit.workspace_storage_samples`` keeps each tenant's
    last sample (its held bytes, each released workspace's bytes, and when),
    read and written under a row lock, so two platform members never charge
    one interval twice.

    A tenant whose Valkey sleeps cannot have its reports read (they live
    there, and the meter wakes no one), and nothing can write to its
    workspaces while it sleeps. The meter charges it from its last sample
    instead: the bytes recorded there for the workspaces the seat registry
    still shows released, sampled again each pass, so its sleep is billed as
    it goes and never falls into the ``MAX_GAP_S`` cap.

    The cost API reads GiB-days per tenant and day and over a window
    (``storage_days``, ``storage_gib_days``).

Dependencies:
    - psycopg: the audit database connection (the meter, reads, retention)
    - motet.core.distributed.seats.registry: the workspace records, which say which are released
    - motet.core.distributed.seats.workspace_usage: each workspace's last reported use
    - motet.core.distributed.tenant_valkey_sleep: ``sweeping`` and ``is_asleep_error`` (a sleeping tenant's reads)

Usage:
    from motet.core.cost.workspace_storage_record import meter_held_storage, storage_days, storage_gib_days
    meter_held_storage(get_seat_registry())                   # the platform job, every 5 minutes
    storage_gib_days(cur, ["acme"], start_day, end_day)       # 12.5
    storage_days(cur, ["acme"], start_day, 7)                 # [{"date", "tenant_id", "gib_days"}, ...]

Notes:
    - A running workspace is not metered here: its seat time is (``seat_usage_record``).
    - A gap between samples longer than ``MAX_GAP_S`` (the meter did not
      run) is charged for ``MAX_GAP_S`` only: what was held then is not known.
    - A workspace that never reported counts nothing. A tenant whose
      Valkey sleeps (``ASLEEP``) is charged from its sample's per-workspace
      bytes (its ``held_bytes`` when the sample has none); a workspace
      retired while it sleeps drops out. A tenant whose reports cannot be
      read for any other reason is skipped this pass and keeps its last
      sample.
    - Every read filters on its tenants; under the API's reader role,
      row-level security enforces the same scope.
"""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import structlog

logger = structlog.get_logger(__name__)

DAYS_TABLE = "audit.workspace_storage"
SAMPLES_TABLE = "audit.workspace_storage_samples"
METER_INTERVAL_S = 300
MAX_GAP_S = 3600
GIB_DAY_BYTE_SECONDS = (1 << 30) * 86400

_ADD_SQL = (
    f"INSERT INTO {DAYS_TABLE} (tenant_id, day, byte_seconds) VALUES (%s, %s, %s) "
    "ON CONFLICT (tenant_id, day) DO UPDATE SET byte_seconds = workspace_storage.byte_seconds + EXCLUDED.byte_seconds, "
    "updated_at = now()"
)
_SAMPLE_SQL = (
    f"INSERT INTO {SAMPLES_TABLE} (tenant_id, held_bytes, seat_bytes, sampled_at) VALUES (%s, %s, %s::jsonb, %s) "
    "ON CONFLICT (tenant_id) DO UPDATE SET held_bytes = EXCLUDED.held_bytes, seat_bytes = EXCLUDED.seat_bytes, "
    "sampled_at = EXCLUDED.sampled_at"
)


def held_by_workspace(records: Sequence[Any], errors: Dict[str, str],
                      asleep: Optional[Dict[str, List[str]]] = None) -> Dict[str, Dict[str, int]]:
    """Per tenant with a released kept workspace (hibernated or stopped): each one's bytes, by its last report.

    A tenant whose Valkey sleeps goes in ``asleep`` (its released seat ids),
    read without waking it; one whose reports cannot be read for another
    reason goes in ``errors``. Both are left out of the answer.
    """
    from motet.core.distributed.seats.registry import is_released
    from motet.core.distributed.seats.roles import is_fresh_workspace
    from motet.core.distributed.seats.workspace_usage import read_usage
    from motet.core.distributed.tenant_valkey_sleep import is_asleep_error, sweeping

    released_seats: Dict[str, List[str]] = {}
    for record in records:
        if is_released(record.state) and not is_fresh_workspace(record) and record.tenant_id:
            released_seats.setdefault(record.tenant_id, []).append(record.seat_id)
    held: Dict[str, Dict[str, int]] = {}
    for tid, seat_ids in sorted(released_seats.items()):
        try:
            with sweeping():  # the platform's pass: a sleeping tenant answers ASLEEP and stays asleep
                reports = read_usage(tid)
        except Exception as exc:
            if is_asleep_error(exc) and asleep is not None:  # charged from its last sample
                logger.info("workspace_storage_tenant_asleep", tenant_id=tid, workspaces=len(seat_ids))
                asleep[tid] = sorted(seat_ids)
                continue
            # this tenant keeps its last sample; the next pass charges it
            logger.warning("workspace_storage_reports_unreadable", tenant_id=tid, error=str(exc))
            errors[tid] = str(exc)
            continue
        held[tid] = {s: reports[s].used_bytes for s in sorted(seat_ids) if s in reports}
    return held


def held_bytes_by_tenant(records: Sequence[Any], errors: Dict[str, str],
                         asleep: Optional[Dict[str, List[str]]] = None) -> Dict[str, int]:
    """Per tenant with a released kept workspace: the bytes those use, by their last reports (``held_by_workspace``)."""
    return {tid: sum(seats.values()) for tid, seats in held_by_workspace(records, errors, asleep).items()}


def carried_forward(row: Optional[Sequence[Any]], seat_ids: Sequence[str]) -> Tuple[int, Dict[str, int]]:
    """A sleeping tenant's held bytes, from its sample ``(held_bytes, sampled_at, seat_bytes)``, for ``seat_ids``.

    ``seat_ids`` are its workspaces the registry still shows released. A
    sample without per-workspace bytes (``{}``) carries its total; with no
    released workspace left it holds nothing.
    """
    if row is None or not seat_ids:
        return 0, {}
    recorded = row[2] if len(row) > 2 else None
    if isinstance(recorded, str):
        recorded = json.loads(recorded)
    if not recorded:
        return int(row[0] or 0), {}
    seats = {s: int(recorded[s]) for s in seat_ids if s in recorded}
    return sum(seats.values()), seats


def day_slices(since: float, until: float) -> List[Tuple[date, float]]:
    """The seconds of [since, until) in each UTC day, oldest first."""
    out: List[Tuple[date, float]] = []
    at = since
    while at < until:
        moment = datetime.fromtimestamp(at, tz=timezone.utc)
        midnight = datetime(moment.year, moment.month, moment.day, tzinfo=timezone.utc) + timedelta(days=1)
        stop = min(until, midnight.timestamp())
        out.append((moment.date(), stop - at))
        at = stop
    return out


def charge(cur: Any, tenant_id: str, held: int, now: float, *, seat_bytes: Optional[Dict[str, int]] = None,
           asleep_seats: Optional[Sequence[str]] = None) -> int:
    """Charge the tenant's previous sample up to ``now`` and record ``held`` as its sample; the byte-seconds charged.

    ``seat_bytes`` is ``held`` by workspace, kept in the sample.

    With ``asleep_seats`` (the tenant's Valkey sleeps; its released
    workspaces) the new sample is the previous one's bytes for those
    workspaces (``carried_forward``) and ``held`` is ignored. The caller
    holds a transaction: the sample row is locked first.
    """
    cur.execute(f"SELECT held_bytes, sampled_at, seat_bytes FROM {SAMPLES_TABLE} WHERE tenant_id = %s FOR UPDATE",
                (tenant_id,))
    row = cur.fetchone()
    if asleep_seats is not None:
        held, seat_bytes = carried_forward(row, asleep_seats)
    charged = 0
    if row is not None and int(row[0] or 0) > 0:
        since = max(row[1].timestamp(), now - MAX_GAP_S)
        for day, seconds in day_slices(since, now):
            amount = int(int(row[0]) * seconds)
            if amount > 0:
                cur.execute(_ADD_SQL, (tenant_id, day, amount))
                charged += amount
    cur.execute(_SAMPLE_SQL, (tenant_id, int(held), json.dumps(seat_bytes or {}, sort_keys=True),
                              datetime.fromtimestamp(now, tz=timezone.utc)))
    return charged


def meter_held_storage(registry: Any, *, connect: Optional[Callable[..., Any]] = None, url: str = "",
                       now: Optional[float] = None) -> Dict[str, Any]:
    """One pass: every tenant holding released volumes, or held some at its last sample, is charged and sampled.

    A tenant whose Valkey sleeps is charged from its last sample (``charge`` with ``asleep_seats``).
    """
    from motet.core.audit.ingest import audit_database_url

    url = url or audit_database_url()
    if not url:
        return {"status": "skipped", "reason": "no audit database URL on this worker"}
    if connect is None:
        import psycopg

        connect = psycopg.connect
    moment = time.time() if now is None else float(now)
    errors: Dict[str, str] = {}
    asleep: Dict[str, List[str]] = {}
    seats = held_by_workspace(registry.list(role="workspace"), errors, asleep)
    held = {tid: sum(by_seat.values()) for tid, by_seat in seats.items()}
    charged: Dict[str, int] = {}
    with connect(url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT tenant_id FROM {SAMPLES_TABLE} WHERE held_bytes > 0")
            was_holding: Set[str] = {str(r[0]) for r in cur.fetchall()}
        for tid in sorted((set(held) | set(asleep) | was_holding) - set(errors)):
            with conn.transaction(), conn.cursor() as cur:
                amount = charge(cur, tid, held.get(tid, 0), moment, seat_bytes=seats.get(tid),
                                asleep_seats=asleep.get(tid))
            if amount:
                charged[tid] = amount
    report: Dict[str, Any] = {"status": "success", "held": held, "charged": charged}
    if asleep:
        report["asleep"] = sorted(asleep)
    if errors:
        report["errors"] = errors
    return report


def storage_gib_days(cur: Any, tenant_ids: Sequence[str], start: date, end: date) -> float:
    """GiB-days of held workspace storage charged to the tenants for the UTC days in [start, end)."""
    cur.execute(f"SELECT coalesce(sum(byte_seconds), 0) FROM {DAYS_TABLE} "
                "WHERE tenant_id = ANY(%s) AND day >= %s AND day < %s", (list(tenant_ids), start, end))
    return round(float(cur.fetchone()[0]) / GIB_DAY_BYTE_SECONDS, 4)


def storage_days(cur: Any, tenant_ids: Sequence[str], start: date, days: int) -> List[Dict[str, Any]]:
    """GiB-days per UTC day and tenant for ``days`` days from ``start``, oldest first; days with none are left out."""
    cur.execute(f"SELECT day, tenant_id, byte_seconds FROM {DAYS_TABLE} "
                "WHERE tenant_id = ANY(%s) AND day >= %s AND day < %s ORDER BY day, tenant_id",
                (list(tenant_ids), start, start + timedelta(days=days)))
    return [{"date": day.strftime("%Y-%m-%d"), "tenant_id": tenant_id,
             "gib_days": round(float(amount) / GIB_DAY_BYTE_SECONDS, 4)} for day, tenant_id, amount in cur.fetchall()]


def delete_before(conn: Any, cutoff: date) -> int:
    """Delete the day rows before ``cutoff``; how many."""
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(f"DELETE FROM {DAYS_TABLE} WHERE day < %s", (cutoff,))
        return int(cur.rowcount or 0)


__all__ = [
    "DAYS_TABLE", "GIB_DAY_BYTE_SECONDS", "MAX_GAP_S", "METER_INTERVAL_S", "SAMPLES_TABLE", "carried_forward", "charge",
    "day_slices", "delete_before", "held_by_workspace", "held_bytes_by_tenant", "meter_held_storage", "storage_days",
    "storage_gib_days",
]
