"""
Motet - Seat usage events: one stream entry per seat run start and stop

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    The Valkey side of seat metering. A run is one seat serving one tenant
    from a start (or a blank's claim) to its stop. The seat registry appends
    an entry to the platform's usage stream (``platform:seats:usage:platform``)
    naming the run's tenant when a run opens and when it closes;
    the platform worker's audit ingest drains the streams into
    ``audit.seat_usage`` (``motet.core.cost.seat_usage_record``), keyed by
    (seat id, run start), so a start and its stop meet in one row in either
    order. A blank seat not yet claimed runs under the platform tenant.

    Every entry carries the run's identity (seat, tenant, role, host, size
    class, committed MiB, start, and the package it runs: a bundle seat's or
    workspace's bundle, an MCP server seat's service), so a stop whose start
    was never ingested still makes a whole row. A start adds how the seat
    woke (``warm``: a tenant's version restored; ``cold``: from a golden;
    ``claim``: a running blank claimed) and the wake's seconds; a stop adds
    its time and kind, and, when the seat quiesced, what the run used
    (``run_usage``: its peak MiB, its out-of-memory kills, the guest's memory
    in use at quiesce).

    Every seat's entries go to that one platform stream, whatever its role
    or tenant: only the platform writes seat usage, it is a lifecycle event
    (not per command), and it never waits on a tenant's own Valkey (a tenant
    Valkey's stop is recorded once it sleeps). The ingest meters each row to
    the tenant its entry names.

Dependencies:
    - motet.core.distributed.tenant_keys: tenant-prefixed stream keys, the platform tenant
    - the seat registry's store (``xadd``): Valkey, or memory in tests

Usage:
    from motet.core.distributed.seats.usage import emit_start, emit_stop, STOP_HIBERNATED
    emit_start(store, record, wake="warm", wake_seconds=1.6)
    emit_stop(store, record, STOP_HIBERNATED, usage=run_usage(host_answer))

Notes:
    - An append that fails is logged and the seat operation goes on, as a
      priced model call's cost entry does; the reconcile closes a run whose
      stop never reached the record (``close_lost_runs``).
    - Streams are capped (approximately ``STREAM_MAXLEN`` entries) as a
      buffer, not a record; the ingest drains them every 30 seconds.
"""

from __future__ import annotations

from motet.core.distributed.seats.backends import OUTCOME_HIBERNATED, OUTCOME_STOPPED
from motet.core.distributed.tenant_keys import normalize_tenant_id
import time
from typing import Any, Dict, Mapping, Optional

import structlog

logger = structlog.get_logger(__name__)

USAGE_STREAM_FAMILY = "seats:usage"
STREAM_MAXLEN = 100_000

WAKE_WARM = "warm"
WAKE_COLD = "cold"
WAKE_CLAIM = "claim"

STOP_HIBERNATED = OUTCOME_HIBERNATED
STOP_STOPPED = OUTCOME_STOPPED  # released with its volume kept (a workspace, a tenant Valkey)
STOP_TERMINATED = "terminated"
STOP_CLAIMED = "claimed"  # a blank's platform run ends where its tenant's begins
STOP_RESTARTED = "restarted"  # a start found the seat's previous run open
STOP_ORPHANED = "orphaned"  # the reconcile closed a run no stop reached
STOP_KINDS = (STOP_HIBERNATED, STOP_STOPPED, STOP_TERMINATED, STOP_CLAIMED, STOP_RESTARTED, STOP_ORPHANED)


def usage_tenant(tenant_id: str) -> str:
    """The tenant a run is metered to: its own, or the platform's for a blank no tenant has claimed."""
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID

    return normalize_tenant_id(tenant_id) or PLATFORM_TENANT_ID


def usage_stream_key() -> str:
    """The seat usage stream: the platform's, holding every tenant's runs."""
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, tenant_key

    return tenant_key(PLATFORM_TENANT_ID, f"{USAGE_STREAM_FAMILY}:{PLATFORM_TENANT_ID}")


def _stamp(value: float) -> str:
    return repr(float(value))


def run_package(record: Any) -> str:
    """The package a seat runs: a bundle seat's or workspace's bundle, an MCP server seat's service; "" for the rest."""
    fields = getattr(record, "fields", None) or {}
    return str(fields.get("bundle_id") or getattr(record, "service_id", "") or "")


def run_fields(record: Any) -> Dict[str, str]:
    """The run's identity from a seat record (``run_started_at`` set)."""
    return {
        "seat_id": record.seat_id,
        "tenant_id": usage_tenant(record.tenant_id),
        "role": record.role or "",
        "host_id": record.host_id or "",
        "size_class": record.size_class or "",
        "mem_mib": str(int(record.mem_mib or 0)),
        "package": run_package(record),
        "started_at": _stamp(record.run_started_at),
    }


def _whole(value: Any) -> Optional[int]:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def run_usage(answer: Mapping[str, Any]) -> Dict[str, int]:
    """What a run used, from a host's hibernate answer; {} when the seat never quiesced.

    ``peak_mib``: the guest's ``guest_mem_mib["peak"]`` (the bundle process
    cgroup's peak, else the largest process's ``VmHWM``, both since the
    process started); ``oom_kills``: the answer's count for this run;
    ``quiesce_mib``: the guest's memory in use at quiesce (``memtotal``
    less ``memavailable``). A value the answer lacks is left out.
    """
    usage: Dict[str, int] = {}
    raw = answer.get("guest_mem_mib")
    mem: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    peak = _whole(mem.get("peak"))
    if peak is not None:
        usage["peak_mib"] = peak
    oom = _whole(answer.get("oom_kills"))
    if oom is not None:
        usage["oom_kills"] = oom
    total, available = _whole(mem.get("memtotal")), _whole(mem.get("memavailable"))
    if total is not None and available is not None and total >= available:
        usage["quiesce_mib"] = total - available
    return usage


def _append(store: Any, fields: Dict[str, str]) -> None:
    try:
        store.xadd(usage_stream_key(), fields, maxlen=STREAM_MAXLEN)
    except Exception as exc:
        logger.warning("seat_usage_append_failed", seat_id=fields.get("seat_id"), tenant_id=fields.get("tenant_id"),
                       entry="stop" if fields.get("stop") else "start", error=str(exc), error_type=type(exc).__name__)


def emit_start(store: Any, record: Any, *, wake: str = "", wake_seconds: Optional[float] = None) -> None:
    """A run opened (``record.run_started_at``). Never raises."""
    fields = run_fields(record)
    if wake:
        fields["wake"] = wake
    if wake_seconds is not None:
        fields["wake_seconds"] = repr(round(float(wake_seconds), 3))
    _append(store, fields)


def emit_stop(
    store: Any, record: Any, stop: str, *, stopped_at: Optional[float] = None, usage: Optional[Mapping[str, int]] = None,
) -> None:
    """The record's run closed with ``stop`` (one of ``STOP_KINDS``), with what it used (``run_usage``). Never raises."""
    fields = run_fields(record)
    fields["stopped_at"] = _stamp(stopped_at if stopped_at is not None else time.time())
    fields["stop"] = stop
    for name, value in (usage or {}).items():
        fields[name] = str(int(value))
    _append(store, fields)


__all__ = [
    "STOP_CLAIMED", "STOP_HIBERNATED", "STOP_KINDS", "STOP_ORPHANED", "STOP_RESTARTED", "STOP_STOPPED", "STOP_TERMINATED",
    "STREAM_MAXLEN", "USAGE_STREAM_FAMILY", "WAKE_CLAIM", "WAKE_COLD", "WAKE_WARM", "emit_start", "emit_stop",
    "run_fields", "run_package", "run_usage", "usage_stream_key", "usage_tenant",
]
