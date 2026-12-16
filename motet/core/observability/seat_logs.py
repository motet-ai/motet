"""
Motet - Seat logs: reading what the hosts kept, and its retention

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    The platform side of seat logs. Each Firecracker host keeps
    its seats' logs in S3 (``motet_firecracker.seat_logs``):
    ``<prefix>/{tenant|operator}/<tenant>/<YYYY-MM-DD>/<seat>/<chunk>.jsonl.gz``,
    one JSON object per line. ``read_seat_logs`` returns one tenant's lines
    in a time window, oldest first, filtered by seat, role, source and
    commands, and merges the tenant's seat runs from ``audit.seat_usage`` as
    platform lifecycle lines (how each run woke and why it stopped).
    ``live_seat_logs`` asks the hosts of the tenant's running (and
    just-stopped) seats for their newest lines, a few seconds behind where
    the bucket is about a minute behind; its cursor is the host's receive
    time ``rt``. ``apply_retention`` deletes day prefixes older than each
    tenant's seat log retention (``tenant_retention_days``: every
    provisioned tenant's, a sleeping one's from its stored domain record);
    ``delete_tenant_seat_logs`` removes a deleted tenant's.

Dependencies:
    - motet.core.artifacts.s3_transport: list, read and delete in the runtime bucket
    - motet.core.cost.usage_record: the audit read login (seat runs, a user's commands)
    - motet.core.tenancy.tenant_domains: each tenant's retention (the stored record for a tenant whose Valkey sleeps)
    - motet.core.distributed.tenant_valkey_sleep: which tenants' Valkeys sleep

Usage:
    from motet.core.observability.seat_logs import read_seat_logs
    page = read_seat_logs("acme", since=t0, until=t1, source="bundle", limit=200)
    page["lines"], page["next_cursor"]

Notes:
    - The prefix is ``MOTET_SEAT_LOGS_S3``, by default
      ``<MOTET_FC_RUNTIME_S3>/seat-logs``. Without either, a local stack's
      Docker seats keep the tenant channel in files under
      ``MOTET_SEAT_LOGS_DIR`` (``seat_logs_local``), read through the same
      calls; without that too, nothing is kept.
    - A chunk uploaded well before ``since`` holds nothing in the window
      and is not read; the scan stops once ``limit`` lines are certain to
      be the earliest ones (chunks are read in upload order), or after
      ``MAX_CHUNKS`` chunks (``truncated`` says so).
    - A page's ``next_cursor`` is the last line's time and how many lines at
      that time it held.
    - ``command_may_have_lines`` says which audit rows can have lines under
      their command id: a failed command (its failure line), a tool call
      (a workspace command's output) and a bundle's own command. Model
      calls and other core commands write none.
"""

from __future__ import annotations

import gzip
import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

import structlog

logger = structlog.get_logger(__name__)

TENANT = "tenant"
OPERATOR = "operator"
CHANNELS = (TENANT, OPERATOR)
MAX_CHUNKS = 400
MAX_WINDOW_SECONDS = 7 * 86400
# A line's time is at most this much before its chunk's upload (chunks close
# after 30 s and go up on a 30 s cycle; a guest's own clock may lag a little).
CHUNK_LEAD_SECONDS = 180.0
# A live tail still asks a seat this long after it stopped (the host keeps
# a stopped run's lines 120 s).
LIVE_STOPPED_SECONDS = 110.0
DEFAULT_RETENTION_DAYS = 14
MIN_RETENTION_DAYS = 3
MAX_RETENTION_DAYS = 90


def seat_logs_location() -> Optional[Tuple[str, str]]:
    """(bucket, key prefix) where seat logs are kept; None when nowhere is configured.

    The hosts' S3 prefix when there is one; else, on a local stack, the
    local store's directory (``MOTET_SEAT_LOGS_DIR``) as the bucket.
    """
    uri = (os.environ.get("MOTET_SEAT_LOGS_S3") or "").strip()
    if not uri:
        runtime = (os.environ.get("MOTET_FC_RUNTIME_S3") or "").strip().rstrip("/")
        uri = f"{runtime}/seat-logs" if runtime else ""
    if uri.startswith("s3://"):
        bucket, _, prefix = uri[len("s3://"):].partition("/")
        return bucket, prefix.strip("/")
    from motet.core.observability.seat_logs_local import LOCAL_PREFIX, local_root

    root = local_root()
    return (str(root), LOCAL_PREFIX) if root is not None else None


def _is_local(bucket: str) -> bool:
    return bucket.startswith("/")


def _transport(bucket: str) -> Any:
    if _is_local(bucket):
        from motet.core.observability.seat_logs_local import LocalSeatLogStore

        return LocalSeatLogStore(bucket)
    from motet.core.artifacts.s3_transport import make_s3_transport
    from motet.core.config import get_config

    return make_s3_transport(get_config(), bucket=bucket)


def _days(since: float, until: float) -> List[str]:
    day = datetime.fromtimestamp(since, tz=timezone.utc).date()
    last = datetime.fromtimestamp(until, tz=timezone.utc).date()
    out = []
    while day <= last:
        out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def _decode_cursor(cursor: Optional[str]) -> Tuple[Optional[float], int]:
    if not cursor:
        return None, 0
    try:
        t, _, skip = cursor.partition(":")
        return float(t), int(skip or 0)
    except ValueError as exc:
        raise ValueError("invalid cursor") from exc


def read_seat_logs(
    tenant_id: str, *, since: float, until: float, channel: str = TENANT, seat_id: Optional[str] = None,
    role: Optional[str] = None, source: Optional[str] = None, command_ids: Optional[Set[str]] = None,
    limit: int = 500, cursor: Optional[str] = None, include_runs: bool = True, transport: Any = None,
    runs: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """One tenant's seat log lines in ``[since, until)``, oldest first, at most ``limit``.

    ``command_ids``, when given, keeps only lines of those commands (a
    user's own); platform lifecycle lines are then left out. ``runs`` are
    the tenant's seat runs (``seat_runs``) to merge; read from the usage
    record when left out and ``include_runs`` is on.
    """
    if channel not in CHANNELS:
        raise ValueError(f"channel must be one of {', '.join(CHANNELS)}")
    if until <= since:
        raise ValueError("until must be after since")
    if until - since > MAX_WINDOW_SECONDS:
        raise ValueError("the window is at most 7 days")
    after, skip = _decode_cursor(cursor)
    start = after if after is not None else since
    location = seat_logs_location()
    lines: List[Dict[str, Any]] = []
    scanned, truncated = 0, False
    if location is not None:
        bucket, prefix = location
        transport = transport or _transport(bucket)
        objects: List[Dict[str, Any]] = []
        for day in _days(start - CHUNK_LEAD_SECONDS, until):
            base = f"{prefix}/{channel}/{tenant_id}/{day}/" + (f"{seat_id}/" if seat_id else "")
            objects.extend(o for o in transport.list_objects(base)
                           if float(o.get("last_modified") or 0) >= start)
        objects.sort(key=lambda o: (float(o.get("last_modified") or 0), o["key"]))
        for obj in objects:
            if scanned >= MAX_CHUNKS:
                truncated = True
                break
            # Lines are earliest-first across chunks once a chunk cannot hold anything earlier than the page.
            if len(lines) >= limit + skip:
                lines.sort(key=_order)
                if float(obj.get("last_modified") or 0) - CHUNK_LEAD_SECONDS > lines[limit + skip - 1]["t"]:
                    break
            scanned += 1
            lines.extend(_chunk_lines(transport, obj["key"], start, until, role, source, command_ids))
    if include_runs and channel == TENANT and command_ids is None and source in (None, "platform"):
        for run_line in _run_lines(tenant_id, start, until, seat_id, role, runs):
            lines.append(run_line)
    lines.sort(key=_order)
    if after is not None:
        lines = [line for line in lines if line["t"] >= after]
        lines = lines[skip:] if skip else lines
    page = lines[:limit]
    next_cursor = None
    if len(lines) > limit and page:
        last_t = page[-1]["t"]
        same = sum(1 for line in page if line["t"] == last_t)
        if after is not None and last_t == after:
            same += skip
        next_cursor = f"{last_t}:{same}"
    return {"lines": page, "next_cursor": next_cursor, "scanned_chunks": scanned, "truncated": truncated}


def _order(line: Dict[str, Any]) -> Tuple[float, str, str]:
    return float(line.get("t") or 0), str(line.get("seat") or ""), str(line.get("line") or "")


def _chunk_lines(transport: Any, key: str, since: float, until: float, role: Optional[str], source: Optional[str],
                 command_ids: Optional[Set[str]]) -> Iterable[Dict[str, Any]]:
    try:
        raw = transport.get(key)
        if raw[:2] == b"\x1f\x8b":  # the hosts' chunks are gzipped; the local store's files are not
            raw = gzip.decompress(raw)
    except Exception as exc:
        logger.warning("seat_log_chunk_unreadable", key=key, error=str(exc))
        return []
    out = []
    for text in raw.decode("utf-8", "replace").splitlines():
        try:
            line = json.loads(text)
        except ValueError:
            continue
        t = float(line.get("t") or 0)
        if not (since <= t < until):
            continue
        if role and line.get("role") != role:
            continue
        if source and line.get("source") != source:
            continue
        if command_ids is not None and line.get("command_id") not in command_ids:
            continue
        out.append(line)
    return out


def seat_runs(tenant_id: str, since: float, until: float, *, cursor: Any = None) -> List[Dict[str, Any]]:
    """The tenant's seat runs overlapping the window, from ``audit.seat_usage``."""
    from motet.core.cost.usage_record import read_connection

    def _query(cur: Any) -> List[Dict[str, Any]]:
        cur.execute(
            "SELECT seat_id, role, host_id, size_class, mem_mib, wake, wake_seconds, "
            "EXTRACT(EPOCH FROM started_at), EXTRACT(EPOCH FROM stopped_at), stop FROM audit.seat_usage "
            "WHERE tenant_id = %s AND started_at < to_timestamp(%s) "
            "AND COALESCE(stopped_at, now()) >= to_timestamp(%s) ORDER BY started_at LIMIT 5000",
            (tenant_id, until, since),
        )
        cols = ("seat_id", "role", "host_id", "size_class", "mem_mib", "wake", "wake_seconds", "started_at",
                "stopped_at", "stop")
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    if cursor is not None:
        return _query(cursor)
    with read_connection(tenant_id) as cur:
        return _query(cur)


def _run_lines(tenant_id: str, since: float, until: float, seat_id: Optional[str], role: Optional[str],
               runs: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    if runs is None:
        try:
            runs = seat_runs(tenant_id, since, until)
        except Exception as exc:
            logger.warning("seat_log_runs_unreadable", tenant_id=tenant_id, error=str(exc))
            return []
    out = []
    for run in runs:
        if seat_id and run.get("seat_id") != seat_id or role and run.get("role") != role:
            continue
        base = {"tenant": tenant_id, "seat": run.get("seat_id"), "role": run.get("role"), "host": run.get("host_id"),
                "source": "platform", "stream": "lifecycle"}
        started = float(run.get("started_at") or 0)
        if since <= started < until:
            wake = run.get("wake") or ""
            detail = [f"{wake} wake" if wake else "started"]
            if run.get("wake_seconds") is not None:
                detail.append(f"{float(run['wake_seconds']):.2f}s")
            if run.get("size_class") or run.get("mem_mib"):
                detail.append(f"{run.get('size_class') or 'size'} {int(run.get('mem_mib') or 0)} MiB")
            out.append({**base, "t": round(started, 3), "event": "run_started",
                        "line": f"seat run started on {run.get('host_id')} ({', '.join(detail)})"})
        stopped = run.get("stopped_at")
        if stopped is not None and since <= float(stopped) < until:
            out.append({**base, "t": round(float(stopped), 3), "event": "run_stopped",
                        "line": f"seat run ended ({run.get('stop') or 'stopped'})"})
    return out


def principal_command_ids(tenant_id: str, principal_id: str, since: float, until: float) -> Set[str]:
    """The commands ``principal_id`` ran in the window (a user reads only those lines)."""
    from motet.core.cost.usage_record import read_connection

    with read_connection(tenant_id) as cur:
        cur.execute(
            "SELECT command_id FROM audit.command_events WHERE tenant_id = %s AND principal_id = %s "
            "AND created_at >= to_timestamp(%s) - interval '1 hour' AND created_at < to_timestamp(%s) LIMIT 20000",
            (tenant_id, principal_id, since, until),
        )
        return {str(row[0]) for row in cur.fetchall()}


def command_owners(tenant_id: str, command_ids: Iterable[str]) -> Dict[str, Tuple[str, str]]:
    """Each command's (principal, project): from the audit record, else its working metadata (newer than the ingest)."""
    from motet.core.cost.usage_record import read_connection
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_keys import command_key
    from motet.core.utils.redis_decode import redis_text

    wanted = sorted({str(c) for c in command_ids if c})
    owners: Dict[str, Tuple[str, str]] = {}
    if not wanted:
        return owners
    with read_connection(tenant_id) as cur:
        cur.execute(
            "SELECT DISTINCT ON (command_id) command_id, principal_id, project_id FROM audit.command_events "
            "WHERE tenant_id = %s AND command_id = ANY(%s)",
            (tenant_id, wanted),
        )
        for command_id, principal_id, project_id in cur.fetchall():
            if principal_id:
                owners[str(command_id)] = (str(principal_id), str(project_id or ""))
    missing = [c for c in wanted if c not in owners]
    if missing:
        client = get_sync_redis_client("seat_logs")
        pipe = client.pipeline(transaction=False)
        for command_id in missing:
            pipe.hmget(command_key(tenant_id, "meta", command_id), ["principal_id", "project_id"])
        for command_id, (principal_id, project_id) in zip(missing, pipe.execute()):
            if principal_id:
                owners[command_id] = (redis_text(principal_id), redis_text(project_id) if project_id else "")
    return owners


# Commands that write tenant-channel lines under their own id: a tool call
# (a workspace command's output) and a bundle's own command (its output).
# A failure writes a line under any command's id (``emit_command_failure``).
_LINE_WRITING_CORE_TYPES = frozenset({"core.tool_execution"})
_LINELESS_PREFIXES = ("core.", "api.", "credential_read:")


def command_may_have_lines(command_type: Optional[str], status: Optional[str]) -> bool:
    """Whether a command can have tenant-channel lines under its id (False means it has none)."""
    if (status or "").lower() == "failed":
        return True
    kind = (command_type or "").strip()
    if not kind:
        return False
    if kind in _LINE_WRITING_CORE_TYPES:
        return True
    return not kind.startswith(_LINELESS_PREFIXES)


# --- live ---


def _host_backends() -> Dict[str, Any]:
    """host id → a backend that can ask that host's agent (the fleet's, or one per registry host)."""
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    from motet.core.distributed.seats.backends import Capability

    backend = get_lifecycle_service()._backend
    if Capability.MULTI_HOST in backend.capabilities:
        return dict(backend.backends())
    if Capability.SEAT_LOGS in backend.capabilities:
        return {backend.registry_host_id: backend}
    return {}


def _received(line: Dict[str, Any]) -> float:
    return float(line.get("rt") or line.get("t") or 0)


def live_seat_logs(
    tenant_id: str, *, after: float, seat_id: Optional[str] = None, role: Optional[str] = None,
    source: Optional[str] = None, command_ids: Optional[Set[str]] = None, limit: int = 500,
    registry: Any = None, backends: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The newest tenant lines of the tenant's seats that the hosts received after ``after``.

    Seconds behind the seats rather than the bucket's minute: each host
    holds what its collector read last, stamped ``rt`` with the host's
    receive time, and ``after`` / ``last_t`` are in those stamps (a guest's
    own ``t`` can be off after a snapshot restore). Seats running now and
    seats that stopped within ``LIVE_STOPPED_SECONDS`` are asked, so a
    tail sees a seat's last lines and its ``hibernated`` line. A host that
    does not answer is named in ``unreachable_hosts``. At most ``limit``
    lines, the newest; ``skipped`` counts older ones left out.
    """
    location = seat_logs_location()
    if location is not None and _is_local(location[0]) and backends is None:
        return _live_local(tenant_id, location, after=after, seat_id=seat_id, role=role, source=source,
                           command_ids=command_ids, limit=limit)
    from motet.core.distributed.seats.registry import STATE_RUNNING, get_seat_registry

    registry = registry or get_seat_registry()
    recent = time.time() - LIVE_STOPPED_SECONDS
    by_host: Dict[str, List[str]] = {}
    for record in registry.list(tenant_id=tenant_id):
        if record.state != STATE_RUNNING and float(record.updated_at or 0) < recent:
            continue
        if seat_id and record.seat_id != seat_id or role and record.role != role:
            continue
        by_host.setdefault(record.host_id, []).append(record.seat_id)
    backends = backends if backends is not None else (_host_backends() if by_host else {})
    lines: List[Dict[str, Any]] = []
    unreachable: List[str] = []
    for host_id, seats in sorted(by_host.items()):
        backend = backends.get(host_id)
        if backend is None:
            unreachable.append(host_id)
            continue
        try:
            got = backend.seat_log_tail(sorted(seats), after=after, limit=limit)
        except Exception as exc:
            logger.warning("seat_log_tail_unavailable", host_id=host_id, error=str(exc))
            unreachable.append(host_id)
            continue
        for line in got:
            if line.get("tenant") != tenant_id or _received(line) <= after:
                continue  # never another tenant's line, whatever a host answers
            if source and line.get("source") != source:
                continue
            if command_ids is not None and line.get("command_id") not in command_ids:
                continue
            lines.append(line)
    lines.sort(key=lambda line: (_received(line), _order(line)))
    skipped = max(0, len(lines) - limit)
    lines = lines[-limit:] if limit else lines
    last = max((_received(line) for line in lines), default=after)
    return {"lines": lines, "last_t": last, "skipped": skipped, "unreachable_hosts": unreachable,
            "seats": sum(len(v) for v in by_host.values())}


def _live_local(tenant_id: str, location: Tuple[str, str], *, after: float, seat_id: Optional[str],
                role: Optional[str], source: Optional[str], command_ids: Optional[Set[str]], limit: int,
                transport: Any = None) -> Dict[str, Any]:
    """The live tail on a local stack: the tenant's seat files written to after ``after``."""
    bucket, prefix = location
    transport = transport or _transport(bucket)
    lines: List[Dict[str, Any]] = []
    seats: Set[str] = set()
    for day in _days(after - 60, time.time()):
        base = f"{prefix}/{TENANT}/{tenant_id}/{day}/" + (f"{seat_id}/" if seat_id else "")
        for obj in transport.list_objects(base):
            seats.add(obj["key"].rsplit("/", 2)[-2])
            if float(obj.get("last_modified") or 0) < after:
                continue
            for line in _chunk_lines(transport, obj["key"], 0.0, float("inf"), role, source, command_ids):
                if _received(line) > after:
                    lines.append(line)
    lines.sort(key=lambda line: (_received(line), _order(line)))
    skipped = max(0, len(lines) - limit)
    lines = lines[-limit:] if limit else lines
    last = max((_received(line) for line in lines), default=after)
    return {"lines": lines, "last_t": last, "skipped": skipped, "unreachable_hosts": [], "seats": len(seats)}


# --- retention ---


def effective_seat_log_retention_days(record: Any = None) -> int:
    """Days a tenant's seat logs are kept: its own setting or the platform default, within [3, 90]."""
    from motet.core.utils.env import env_int

    days = int(getattr(record, "seat_log_retention_days", 0) or 0) if record is not None else 0
    if days <= 0:
        days = env_int("MOTET_SEAT_LOG_RETENTION_DAYS", DEFAULT_RETENTION_DAYS)
    return min(max(days, MIN_RETENTION_DAYS), MAX_RETENTION_DAYS)


def tenant_retention_days(domains: Any = None) -> Dict[str, int]:
    """Each provisioned tenant's seat log retention in days, for ``apply_retention``.

    The listing of domains leaves out a tenant whose Valkey sleeps (its
    projection is there), so those tenants' settings come from the stored
    record (``TenantDomainRegistry.stored_domains``): no tenant Valkey is
    read or woken, and a sleeping tenant's longer setting still holds.
    ``domains`` is the registry to read (the default one when None).
    """
    from motet.core.distributed.tenant_valkey_sleep import asleep_tenants
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry

    registry = domains if domains is not None else TenantDomainRegistry()
    days = {d.tenant_id: effective_seat_log_retention_days(d) for d in registry.list_domains() if d.tenant_id}
    asleep = sorted(t for t in asleep_tenants() if t and t not in days)
    if asleep:
        for tid, record in registry.stored_domains(asleep).items():
            days[tid] = effective_seat_log_retention_days(record)
    return days


def stored_retention_days(tenant_id: str, domains: Any = None) -> Optional[int]:
    """A tenant's seat log retention from its stored record, for a tenant ``tenant_retention_days`` did not
    name (it fell asleep after the listing, or the asleep set could not be read); None when it has no domain (a
    deleted tenant, whose logs go by the default). Raises when the record cannot be read."""
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry

    registry = domains if domains is not None else TenantDomainRegistry()
    record = registry.stored_domains([tenant_id]).get(tenant_id)
    return effective_seat_log_retention_days(record) if record is not None else None


def operator_retention_days() -> int:
    from motet.core.utils.env import env_int

    days = env_int("MOTET_SEAT_LOG_OPERATOR_RETENTION_DAYS", DEFAULT_RETENTION_DAYS)
    return min(max(days, MIN_RETENTION_DAYS), MAX_RETENTION_DAYS)


def _delete_prefix(transport: Any, prefix: str) -> int:
    keys = transport.list_keys(prefix)
    for key in keys:
        transport.delete(key)
    return len(keys)


def apply_retention(tenant_days: Dict[str, int], *, now: Optional[float] = None, transport: Any = None,
                    missing: Optional[Callable[[str], Optional[int]]] = None) -> Dict[str, Any]:
    """Delete day prefixes past retention: each tenant's tenant channel, every tenant's operator channel.

    A tenant with logs that ``tenant_days`` does not name is asked of
    ``missing`` (``stored_retention_days``) before the default is used, so a
    tenant the listing lost is never pruned by a shorter setting than its
    own; when that cannot be answered, nothing of its tenant channel is
    deleted this pass (``unknown``). Deleting is not undone.
    """
    location = seat_logs_location()
    if location is None:
        return {"status": "skipped", "reason": "no seat log prefix"}
    bucket, prefix = location
    transport = transport or _transport(bucket)
    moment = now if now is not None else time.time()
    report: Dict[str, Any] = {"status": "success", "deleted": {}}
    asked: Dict[str, Optional[int]] = {}
    unknown: Set[str] = set()

    def kept_days(tenant: str) -> Optional[int]:
        """The tenant's retention; None when it could not be told (nothing of its is deleted)."""
        if tenant in tenant_days:
            return tenant_days[tenant]
        if tenant in unknown:
            return None
        if tenant not in asked:
            try:
                asked[tenant] = missing(tenant) if missing is not None else None
            except Exception as exc:
                unknown.add(tenant)
                logger.warning("seat_log_retention_unknown", tenant_id=tenant, error=str(exc),
                               error_type=type(exc).__name__)
                return None
        found = asked[tenant]
        return found if found is not None else effective_seat_log_retention_days()

    operator_cut = datetime.fromtimestamp(moment - operator_retention_days() * 86400, tz=timezone.utc).date()
    for channel in CHANNELS:
        keys = transport.list_keys(f"{prefix}/{channel}/")
        days_by_tenant: Dict[Tuple[str, str], int] = {}
        for key in keys:
            parts = key[len(prefix) + 1:].split("/")
            if len(parts) < 4:
                continue
            tenant, day = parts[1], parts[2]
            days_by_tenant[(tenant, day)] = days_by_tenant.get((tenant, day), 0) + 1
        for (tenant, day), _count in sorted(days_by_tenant.items()):
            try:
                day_date = datetime.strptime(day, "%Y-%m-%d").date()
            except ValueError:
                continue
            if channel == TENANT:
                keep = kept_days(tenant)
                if keep is None:
                    continue
                cut = datetime.fromtimestamp(moment - keep * 86400, tz=timezone.utc).date()
            else:
                cut = operator_cut
            if day_date < cut:
                removed = _delete_prefix(transport, f"{prefix}/{channel}/{tenant}/{day}/")
                report["deleted"][f"{channel}/{tenant}/{day}"] = removed
    if unknown:
        report["unknown"] = sorted(unknown)
    if report["deleted"]:
        logger.info("seat_log_retention_applied", deleted=len(report["deleted"]))
    return report


def delete_tenant_seat_logs(tenant_id: str, *, transport: Any = None) -> int:
    """Remove every seat log object of a deleted tenant, in both channels; how many."""
    location = seat_logs_location()
    if location is None or not tenant_id:
        return 0
    bucket, prefix = location
    transport = transport or _transport(bucket)
    return sum(_delete_prefix(transport, f"{prefix}/{channel}/{tenant_id}/") for channel in CHANNELS)


__all__ = [
    "CHANNELS", "MAX_RETENTION_DAYS", "MIN_RETENTION_DAYS", "OPERATOR", "TENANT", "apply_retention",
    "command_may_have_lines", "delete_tenant_seat_logs", "effective_seat_log_retention_days", "live_seat_logs", "principal_command_ids",
    "read_seat_logs",
    "seat_logs_location", "seat_runs", "stored_retention_days", "tenant_retention_days",
]
