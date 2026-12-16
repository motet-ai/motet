"""
Motet - Command audit ingest: tenant audit streams into Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    The platform side of the command audit record, the cost record, seat
    usage and the change log of tenants' live data. A scheduled task on
    every platform member (``imf.audit.ingest``, every 2 seconds) reads every tenant's audit
    stream (``{tid}:audit:events``), cost stream
    (``{tid}:cost:model_usage:{tid}``), change stream (``{tid}:changes:{tid}``)
    the platform's seat usage stream (``platform:seats:usage:platform``, every
    tenant's seat runs: each row is metered to the tenant its entry names), the
    platform's stream of audit rows for tenants whose Valkey slept
    (``platform:audit:events:tenants``: each row is written to the tenant its
    entry names), activity record
    stream (``{tid}:activity:entries``: entries and tombstones), approval
    requests (``{tid}:approvals:requests``) and machine check outcomes
    (``{tid}:checks:outcomes``) in the
    ``audit-ingest`` consumer group, checks each event belongs to the stream
    it came from, writes each stream's batch to Postgres in one transaction
    (``motet.core.audit.store``, ``motet.core.cost.usage_record``,
    ``motet.core.records.change_log``,
    ``motet.core.cost.seat_usage_record``, ``motet.core.activity.store``),
    and only then acknowledges and
    deletes those entries. The streams are buffers; the Postgres rows are
    the record. The tenants drained are the platform, every tenant the
    catalog record knows and every tenant in the tenant index (a compute
    domain with no catalog row), each read from its own keys. Once the tenants' streams are drained the caller's
    ``after_tenant`` runs for each (the rebuilds of what Valkey lost: budget
    counters, the tenant's live data and its artifact listing).

    A pass first checks every stream's length in one pipelined round trip
    for each Valkey (the ingest deletes an entry once Postgres has it, so a
    stream's length is exactly what is not yet written, a dead member's
    pending entries included) and visits only the tenants with a non-empty
    stream; an idle pass opens no Postgres connection. More than
    ``LENGTH_CHECK_SERIAL`` Valkeys are asked side by side, up to
    ``DRAIN_WORKERS`` at a time.

    A visit (``drain_streams``) is two Valkey round trips for the tenant,
    whatever the number of its busy streams. The first, for every busy
    stream: the stream's and the group's counts (what tells entries removed
    unread), the takeover of entries left unacknowledged for two minutes
    (which also names the ones the stream no longer holds), this consumer's
    pending entries and the new ones. Each stream's batch is then written
    in a
    transaction of its own. The second acknowledges and deletes the entries
    of the streams that were written, and reads each stream's oldest
    remaining entry. A stream that has no group yet is given one and read
    in a round trip of its own (its first visit), and a stream that
    returned a full batch is read again. A stream whose read, write or
    acknowledge failed keeps its entries pending and is named in the
    report; the tenant's other streams are written and acknowledged all the
    same. After its rows are written the visit publishes ``records_changed``
    (``runs`` with the task ids, ``actions``, ``approvals``, ``checks``,
    ``cost``, ``seat_usage``) so the tenant's open pages refresh.

    Tenants are visited side by side: up to ``DRAIN_WORKERS`` workers
    (``WorkerExecutor``) take tenants off one list, each worker on a
    Postgres connection of its own, opened for the pass. A tenant whose
    Valkey does not answer, or whose rows the database refuses, fails
    alone. A pass with one busy tenant runs on the calling thread.

    The rebuilds run at most every 30 seconds across
    platform members (a gate key), after the pass's visits, one tenant after
    another on the pass's own connection; the tenant list (tenants with a Valkey
    of their own, and the platform) is cached for 30 seconds and read
    again at once when a tenant on it has since been deleted, and a member
    skips a scheduled pass while its previous one still runs
    (``scheduled_pass``). A stream that still holds an entry older
    than 30 seconds after its visit raises ``ingest_lagging``, and each pass's
    time is kept for ``/metrics`` (``ingest_metrics_lines``). The model
    and tool calls in the audit batches a pass acknowledged are added to the
    fleet's call totals (``totals.py``), in one write per pass.

    A batch that cannot be written stays pending and is read again first
    on the next run, so a database outage delays rows but loses none
    (within the stream's cap). An event whose tenant does not match its
    stream, or that cannot be placed, is dropped and counted.

    A pass is a sweep (``tenant_valkey_sleep.sweeping``), and so is each of
    its workers, which runs in a copy of the pass's context: a tenant whose
    Valkey sleeps answers its length checks ``ASLEEP`` and is passed over,
    its housekeeping too; it is never woken by the ingest, which drained it
    before it slept.

Dependencies:
    - psycopg: the audit database connection (``MOTET_AUDIT_DATABASE_URL``)
    - motet.core.distributed.redis_manager: portal-aware Redis client (the sync client on a job's threads)
    - motet.core.workers.concurrency_primitives: ``WorkerExecutor`` (the visits side by side), ``WorkerLock``
    - motet.core.tenancy.tenant_catalog_record: the tenants to drain
    - motet.core.audit.events / store: stream names, rows, upserts
    - motet.core.cost.usage_record: cost rows and their insert
    - motet.core.records.change_log: change rows and their upsert into ``records.kv``
    - motet.core.cost.seat_usage_record: seat run rows and their upsert into ``audit.seat_usage``

Usage:
    from motet.core.audit.ingest import ingest_once
    report = ingest_once()   # one pass; the platform worker's job calls scheduled_pass() every 2 seconds

    # one stream of one tenant, on a connection the caller holds (the wake gate's change stream)
    counts = drain_tenant(redis, conn, "acme", consumer=worker_id, spec=CHANGES)

Notes:
    - Only the platform worker holds the audit database URL; seats and
      tenant workers only append events.
    - A pass opens at most ``DRAIN_WORKERS`` connections, and one more on a
      housekeeping pass; none outlives the pass.
    - Every write is idempotent (insert on conflict; the newest change per
      key), so a batch taken over from a run that was only slow, or written
      and not acknowledged, is written twice harmlessly.
    - An entry acknowledged but not deleted would keep a stream non-empty:
      a visit that reads nothing from a stream whose group holds nothing
      pending deletes the entries up to the group's last delivered id.
    - The lost-entries alarm (``ingest_entries_lost``) is raised once for a
      stream at the end of a visit that found entries gone from it
      unwritten, with their number (``entries``) split into ``unread`` and
      ``pending``.
    - Unread: entries removed before the group read them, by a cap
      (``MAXLEN``) that trimmed past the group or an ``XDEL``. The test
      (``_lost_unread``): the group has a read count, every entry the
      stream holds is past the group's last delivered id, and more entries
      were added since that id (``entries-added`` less ``entries-read``)
      than the stream holds (``length``); the difference is the number
      lost. The same visit's read puts the group's count right, so a loss
      is counted once. A group with no read count counts nothing: one that
      has delivered nothing yet, and one whose last read stopped short of
      the stream's end while another member's unwritten batch sat at the
      stream's front, until a read reaches the end.
    - Pending: entries the group had read and not yet written (a batch
      waiting out a database outage) that a cap then trimmed. The takeover
      (``XAUTOCLAIM``) drops such an entry from the pending list and names
      it, and one not yet idle for two minutes comes back from the pending
      read with no fields; both are counted, and the second is acknowledged
      whatever becomes of the rest of its batch, so each is counted once.
      An entry written whose acknowledgement was lost and that a cap then
      trimmed is counted too: the number is what may be missing from the
      record, at most.
    - ``scripts/audit_ingest_bench.py`` times a pass against a real Valkey
      and Postgres and splits it by step.
"""

from __future__ import annotations

import contextvars
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import structlog

from motet.core.utils.redis_decode import redis_text
from motet.core.audit.events import AUDIT_STREAM_LOGICAL, audit_stream_key, tenant_actions_stream_key
from motet.core.audit.store import row_from_event, write_rows
from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, product_key, normalize_tenant_id
from motet.core.audit import totals as audit_totals
from motet.core.workers.concurrency_primitives import WorkerExecutor, WorkerLock

logger = structlog.get_logger(__name__)

GROUP = "audit-ingest"
BATCH = 500
MAX_PER_TENANT = 5000
# How many tenants a pass drains side by side, each worker on a Postgres connection of its own.
DRAIN_WORKERS = 8
# A pass over more Valkeys than this checks their streams' lengths side by side too.
LENGTH_CHECK_SERIAL = 8
# A batch another run took and has not acknowledged for this long belongs to a
# run that died (a write takes seconds): this run takes it over. Every write
# is idempotent (insert on conflict; the newest change per key), so a batch
# taken from a run that was only slow is written twice harmlessly.
RECLAIM_IDLE_MS = 120_000
# How often (across platform members) a pass also runs the rebuilds of what Valkey lost (``after_tenant``).
HOUSEKEEPING_SECONDS = 30
HOUSEKEEPING_GATE_KEY = product_key("audit:ingest:housekeeping")
# How long a pass reuses the tenant list before reading the catalog again.
TENANTS_CACHE_SECONDS = 30
# A stream still holding an entry this old after a pass raises ``ingest_lagging``.
LAG_LIMIT_SECONDS = 30
# A repeated failure or alarm is logged at most this often per stream.
REPEAT_LOG_SECONDS = 60
# Each member's last pass (time, streams drained), read for /metrics.
PASSES_KEY = product_key("audit:ingest:passes")
# A member's pass row older than this is left out of /metrics (a member that left).
PASS_ROW_MAX_AGE_SECONDS = 600

_tenant_cache: Tuple[float, List[str]] = (0.0, [])
_last_logged: Dict[str, float] = {}
_pass_lock = WorkerLock()


def audit_database_url() -> str:
    """The platform's audit database URL; empty when this process has none (then nothing is ingested)."""
    url = (os.environ.get("MOTET_AUDIT_DATABASE_URL") or "").strip()
    if url:
        return url
    try:
        from motet.core.config import get_config

        return (get_config().audit_database_url or "").strip()
    except Exception:
        return ""


def _tenants(redis: Any) -> List[str]:
    """Every tenant whose streams may hold entries.

    The platform, every tenant the catalog record knows (disabled tenants
    included) and every tenant in the tenant index (a compute domain with
    no catalog row). The tenant index alone when the record cannot be read.
    Each tenant's streams are its own keys: there is no scan over every
    tenant's keys.
    """
    from motet.core.tenancy.tenant_catalog_record import get_tenant_catalog_record
    from motet.core.tenancy.tenant_projection import for_each_tenant

    tids = set(for_each_tenant(redis, platform=True))
    try:
        tids.update(t for t in get_tenant_catalog_record().indexed_ids() if t)
    except Exception as exc:
        logger.error("ingest_catalog_tenants_failed", error=str(exc), error_type=type(exc).__name__)
    from motet.core.distributed.plane_router import tenants_with_valkeys
    from motet.core.valkey_gateway.planes import tenant_segment

    mapped = tenants_with_valkeys()
    if mapped is not None:
        # A tenant with no Valkey of its own (deleted, or not provisioned yet) has no streams to read.
        tids = {t for t in tids if not tenant_segment(t) or t in mapped}
    return sorted(tids)


def _cached_tenants(redis: Any) -> List[str]:
    """``_tenants``, read again at most every ``TENANTS_CACHE_SECONDS``."""
    global _tenant_cache
    at, tids = _tenant_cache
    if tids and time.monotonic() - at < TENANTS_CACHE_SECONDS:
        return tids
    tids = _tenants(redis)
    _tenant_cache = (time.monotonic(), tids)
    return tids


def _streams_with_entries(redis: Any, tenants: Iterable[str], streams: Tuple["StreamSpec", ...],
                          unreadable: Optional[Dict[str, str]] = None) -> List[Tuple[str, "StreamSpec"]]:
    """The (tenant, stream) pairs whose stream holds entries: one pipelined ``XLEN`` round trip per Valkey.

    More than ``LENGTH_CHECK_SERIAL`` Valkeys are asked side by side, up to
    ``DRAIN_WORKERS`` at a time, each worker in a copy of the pass's context
    (the same sweep). A Valkey's streams always go in one round trip.

    With ``unreadable`` given, a round trip that fails does not fail the
    sweep: every Valkey is then asked on its own, and each one that does not
    answer is left out, its tenants named in ``unreadable`` with the error.
    Without it the failure is raised.
    """
    from motet.core.distributed.plane_router import pipelined_by_valkey, plane_url
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet.core.distributed.tenant_valkey_sleep import asleep_not_woken, sleep_enabled
    from motet.core.valkey_gateway.planes import PLATFORM, plane_of

    pairs = [(tid, spec) for tid in tenants for spec in streams if not spec.platform_only or tid == PLATFORM_TENANT_ID]
    keys = [spec.key(tid) for tid, spec in pairs]

    def _lengths(indexes: Sequence[int]) -> List[Any]:
        return pipelined_by_valkey(redis, [keys[i] for i in indexes], lambda pipe, key: pipe.xlen(key))

    # The keys by the Valkey they live on; a sleeping tenant's are not sent anywhere (``pipelined_by_valkey``).
    asleep = asleep_not_woken() if sleep_enabled() else frozenset()
    by_valkey: Dict[str, List[int]] = {}
    for index, key in enumerate(keys):
        plane = plane_of(key)
        unsent = plane.name != PLATFORM and plane.tenant_id in asleep
        by_valkey.setdefault("" if unsent else plane_url(plane), []).append(index)
    lengths: List[Any] = [None] * len(keys)
    try:
        if len(by_valkey) <= LENGTH_CHECK_SERIAL:
            lengths = _lengths(range(len(keys)))
        else:
            workers = min(DRAIN_WORKERS, len(by_valkey))
            shares: List[List[int]] = [[] for _ in range(workers)]
            for n, indexes in enumerate(by_valkey.values()):
                shares[n % workers].extend(indexes)
            with WorkerExecutor(max_workers=workers) as pool:
                futures = [pool.submit(contextvars.copy_context().run, _lengths, share) for share in shares]
            for share, future in zip(shares, futures):
                for index, length in zip(share, future.result()):  # raises what the share's round trip raised
                    lengths[index] = length
    except Exception as swept:
        if unreadable is None:
            raise
        # One Valkey did not answer: ask each on its own, so the others' streams are still drained this pass.
        if _repeat_due("lengths_one_by_one"):
            logger.warning("ingest_lengths_one_by_one", error=str(swept), error_type=type(swept).__name__)
        lengths = [None] * len(keys)
        for indexes in by_valkey.values():
            try:
                for index, length in zip(indexes, _lengths(indexes)):
                    lengths[index] = length
            except Exception as exc:
                for tid in sorted({pairs[index][0] for index in indexes}):
                    unreadable[tid] = f"{type(exc).__name__}: {exc}"[:200]
                    if _repeat_due(f"lengths:{tid}"):
                        logger.error("ingest_tenant_valkey_unreadable", tenant_id=tid, error=unreadable[tid])
    return [pair for pair, n in zip(pairs, lengths) if not isinstance(n, Exception) and int(n or 0) > 0]


def _housekeeping_due(redis: Any) -> bool:
    """True for one platform member every ``HOUSEKEEPING_SECONDS`` (and when the gate cannot be read)."""
    try:
        return bool(redis.set(HOUSEKEEPING_GATE_KEY, str(int(time.time())), nx=True, ex=HOUSEKEEPING_SECONDS))
    except Exception as exc:
        logger.warning("ingest_housekeeping_gate_failed", error=str(exc), error_type=type(exc).__name__)
        return True


def _repeat_due(key: str) -> bool:
    """Whether a repeated log line or alarm for ``key`` is due (at most every ``REPEAT_LOG_SECONDS``)."""
    now = time.monotonic()
    if now - _last_logged.get(key, -REPEAT_LOG_SECONDS) < REPEAT_LOG_SECONDS:
        return False
    _last_logged[key] = now
    return True


def _log_failed(tenant_id: str, label: str, error: BaseException) -> None:
    """Log a stream whose read or acknowledge Valkey refused, at most every ``REPEAT_LOG_SECONDS`` for the stream."""
    if _repeat_due(f"failed:{label}:{tenant_id}"):
        logger.error("ingest_tenant_failed", tenant_id=tenant_id, kind=label, error=str(error),
                     error_type=type(error).__name__, exc_info=error)


def _entry_age_seconds(entry_id: str, now: float) -> float:
    """A stream entry's age from its id (``<ms>-<seq>``)."""
    ms, _, _seq = str(entry_id).partition("-")
    return max(0.0, now - int(ms or 0) / 1000.0)


def _raise_lagging(tenant_id: str, drain: "StreamDrain", now: float) -> None:
    """Raise ``ingest_lagging`` when the stream still held an entry older than ``LAG_LIMIT_SECONDS`` after its visit."""
    if not drain.oldest_id:
        return
    age = _entry_age_seconds(drain.oldest_id, now)
    if age > LAG_LIMIT_SECONDS and _repeat_due(f"lag:{drain.key}"):
        from motet.core.distributed.alarms import INGEST_LAGGING, raise_alarm

        raise_alarm(INGEST_LAGGING, drain.spec.label, tenant_id=tenant_id, stream=drain.key, age_seconds=round(age))


def _record_pass(redis: Any, consumer: str, ms: float, drained: int) -> None:
    """Keep this member's last pass for ``/metrics``; never raises."""
    try:
        redis.hset(PASSES_KEY, consumer or "unknown",
                   json.dumps({"ms": round(ms, 1), "at": time.time(), "streams": drained}, separators=(",", ":")))
    except Exception as exc:
        logger.warning("ingest_pass_record_failed", error=str(exc), error_type=type(exc).__name__)


def ingest_metrics_lines(redis: Any) -> str:
    """Each platform member's last pass as Prometheus gauges (its time, and how long ago it ran)."""
    raw = redis.hgetall(PASSES_KEY) or {}
    now = time.time()
    # Each family's samples follow its own HELP and TYPE lines, as the exposition format requires.
    took = ["# HELP motet_audit_ingest_pass_ms How long a platform member's last audit ingest pass took.",
            "# TYPE motet_audit_ingest_pass_ms gauge"]
    ages = ["# HELP motet_audit_ingest_last_pass_age_seconds How long ago a platform member's last ingest pass ran.",
            "# TYPE motet_audit_ingest_last_pass_age_seconds gauge"]
    for member, value in sorted((redis_text(k), redis_text(v)) for k, v in raw.items()):
        try:
            row = json.loads(value)
        except ValueError:
            continue
        age = now - float(row.get("at") or 0)
        if age > PASS_ROW_MAX_AGE_SECONDS:
            continue
        safe = member.replace("\\", "\\\\").replace('"', '\\"')
        took.append(f'motet_audit_ingest_pass_ms{{member="{safe}"}} {float(row.get("ms") or 0)}')
        ages.append(f'motet_audit_ingest_last_pass_age_seconds{{member="{safe}"}} {round(age, 1)}')
    return "\n".join(took + ages) + "\n"


def _ensure_group(redis: Any, key: str) -> None:
    try:
        redis.xgroup_create(key, GROUP, id="0", mkstream=True)
    except Exception as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def _entries(reply: Any) -> List[Tuple[str, Dict[str, str]]]:
    """An ``XREADGROUP`` reply's entries as (id, fields)."""
    entries: List[Tuple[str, Dict[str, str]]] = []
    for _stream, items in reply or []:
        for entry_id, fields in items or []:
            entries.append((redis_text(entry_id), {redis_text(k): redis_text(v) for k, v in (fields or {}).items()}))
    return entries


@dataclass(frozen=True)
class StreamSpec:
    """A per-tenant stream the ingest drains: its key, how an entry becomes a row, and how rows are written."""

    label: str
    key: Callable[[str], str]
    row: Callable[[str, Dict[str, str]], Optional[Dict[str, Any]]]
    write: Callable[[Any, List[Dict[str, Any]]], int]
    # One stream for every tenant, on the platform (written only by the platform): read for the platform
    # tenant alone, and each entry names the tenant its row is metered to.
    platform_only: bool = False


def _audit_row(_entry_id: str, fields: Dict[str, str]) -> Optional[Dict[str, Any]]:
    return row_from_event(fields)


def _cost_key(tenant_id: str) -> str:
    from motet.core.cost.usage_record import cost_stream_logical
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, cost_stream_logical(tenant_id))


def _cost_row(entry_id: str, fields: Dict[str, str]) -> Optional[Dict[str, Any]]:
    from motet.core.cost.usage_record import row_from_cost_event

    return row_from_cost_event(entry_id, fields)


def _cost_write(conn: Any, rows: List[Dict[str, Any]]) -> int:
    from motet.core.cost.usage_record import write_usage_rows

    return write_usage_rows(conn, rows)


def _changes_key(tenant_id: str) -> str:
    from motet.core.records.change_log import stream_key

    return stream_key(tenant_id)


def _changes_row(entry_id: str, fields: Dict[str, str]) -> Optional[Dict[str, Any]]:
    from motet.core.records.change_log import row_from_change

    return row_from_change(entry_id, fields)


def _changes_write(conn: Any, rows: List[Dict[str, Any]]) -> int:
    from motet.core.records.change_log import write_changes

    return write_changes(conn, rows)


def _seat_usage_key(_tenant_id: str) -> str:
    from motet.core.distributed.seats.usage import usage_stream_key

    return usage_stream_key()


def _seat_usage_row(entry_id: str, fields: Dict[str, str]) -> Optional[Dict[str, Any]]:
    from motet.core.cost.seat_usage_record import row_from_usage_event

    return row_from_usage_event(entry_id, fields)


def _seat_usage_write(conn: Any, rows: List[Dict[str, Any]]) -> int:
    from motet.core.cost.seat_usage_record import write_seat_usage

    return write_seat_usage(conn, rows)


def _activity_key(tenant_id: str) -> str:
    from motet.core.activity.record import stream_key

    return stream_key(tenant_id)


def _activity_row(entry_id: str, fields: Dict[str, str]) -> Optional[Dict[str, Any]]:
    from motet.core.activity.store import row_from_activity_event

    return row_from_activity_event(entry_id, fields)


def _activity_write(conn: Any, rows: List[Dict[str, Any]]) -> int:
    from motet.core.activity.store import write_activity

    return write_activity(conn, rows)


def _approvals_key(tenant_id: str) -> str:
    from motet.core.oversight.approvals import stream_key

    return stream_key(tenant_id)


def _approvals_row(entry_id: str, fields: Dict[str, str]) -> Optional[Dict[str, Any]]:
    from motet.core.oversight.approvals import row_from_request_event

    return row_from_request_event(entry_id, fields)


def _checks_key(tenant_id: str) -> str:
    from motet.core.oversight.checks import stream_key

    return stream_key(tenant_id)


def _checks_row(entry_id: str, fields: Dict[str, str]) -> Optional[Dict[str, Any]]:
    from motet.core.oversight.checks import row_from_outcome_event

    return row_from_outcome_event(entry_id, fields)


def _checks_write(conn: Any, rows: List[Dict[str, Any]]) -> int:
    from motet.core.oversight.checks import write_outcomes

    return write_outcomes(conn, rows)


def _approvals_write(conn: Any, rows: List[Dict[str, Any]]) -> int:
    # Requests go to catalog.approvals through the catalog login, not the audit connection.
    from motet.core.oversight.approvals import write_requests

    return write_requests(conn, rows)


AUDIT = StreamSpec("audit", audit_stream_key, _audit_row, write_rows)
# The rows a platform pass wrote for tenants whose Valkey slept (``events.tenant_actions_stream_key``).
TENANT_ACTIONS = StreamSpec("tenant_actions", lambda _tenant_id: tenant_actions_stream_key(), _audit_row, write_rows,
                            platform_only=True)
COST = StreamSpec("cost", _cost_key, _cost_row, _cost_write)
CHANGES = StreamSpec("changes", _changes_key, _changes_row, _changes_write)
SEAT_USAGE = StreamSpec("seat_usage", _seat_usage_key, _seat_usage_row, _seat_usage_write, platform_only=True)
ACTIVITY = StreamSpec("activity", _activity_key, _activity_row, _activity_write)
APPROVALS = StreamSpec("approvals", _approvals_key, _approvals_row, _approvals_write)
CHECKS = StreamSpec("checks", _checks_key, _checks_row, _checks_write)
STREAMS = (AUDIT, TENANT_ACTIONS, COST, CHANGES, SEAT_USAGE, ACTIVITY, APPROVALS, CHECKS)
# The record a page watches, by stream (the change log feeds no page).
RECORD_NAMES: Dict[str, str] = {"audit": "runs", "tenant_actions": "runs", "activity": "actions", "approvals": "approvals", "checks": "checks",
                                "cost": "cost", "seat_usage": "seat_usage"}


def _group_row(reply: Any) -> Optional[Dict[str, Any]]:
    """The ingest group's row of an ``XINFO GROUPS`` reply; None when the stream has no such group (or the read failed)."""
    if isinstance(reply, Exception):
        return None
    for group in reply or []:
        row = {redis_text(k): v for k, v in (group.items() if isinstance(group, dict) else [])}
        if redis_text(row.get("name")) == GROUP:
            return row
    return None


def _stream_row(reply: Any) -> Optional[Dict[str, Any]]:
    """An ``XINFO STREAM`` reply by field name; None when the read failed (the stream does not exist)."""
    if isinstance(reply, Exception) or not isinstance(reply, dict):
        return None
    return {redis_text(k): v for k, v in reply.items()}


def _id_key(entry_id: Any) -> Tuple[int, int]:
    """A stream id (``<ms>-<seq>``) as numbers, for comparing."""
    ms, _, seq = (redis_text(entry_id) or "0-0").partition("-")
    return int(ms or 0), int(seq or 0)


def _lost_unread(stream: Optional[Dict[str, Any]], group: Optional[Dict[str, Any]]) -> int:
    """How many entries were removed from the stream before the group read them; 0 when none, or it cannot be told.

    ``stream`` and ``group`` are the stream's ``XINFO STREAM`` row and the
    group's ``XINFO GROUPS`` row, the stream's read first. Valkey counts
    every entry a stream was ever given (``entries-added``) and the group's
    place in that count (``entries-read``); a cap that trims entries, or an
    ``XDEL``, lowers only the stream's ``length``. Once every entry the
    stream holds is past the group's last delivered id, the entries added
    since that id are exactly the ones it holds, unless some were removed
    unread: the shortfall is their number. A group's ``lag`` does not show
    it: after a trim it stays a number.

    The group's next read sets its count right again (a read that starts
    past a trim or a deletion is counted from the stream, not from the
    group's old place), so the same loss is not found twice. A group with
    no read count answers 0 (it has delivered nothing yet, or its last read
    stopped short of the stream's end behind another member's unwritten
    batch), and so does a stream that still holds an entry at or before the
    last delivered id (a batch not yet written): nothing past such an entry
    can have been trimmed.
    """
    if stream is None or group is None:
        return 0
    added, read = stream.get("entries-added"), group.get("entries-read")
    length = int(stream.get("length") or 0)
    if added is None or read is None or not length:
        return 0
    if _id_key(stream.get("recorded-first-entry-id")) <= _id_key(group.get("last-delivered-id")):
        return 0
    return max(0, int(added) - int(read) - length)


def _trim_acknowledged(redis: Any, key: str, row: Optional[Dict[str, Any]]) -> None:
    """Delete entries the group already delivered and acknowledged (an ``XDEL`` lost after its ``XACK``).

    ``row`` is the group's row read at the start of the visit: with nothing
    pending, every entry up to its last delivered id was acknowledged.
    """
    if row is None or int(row.get("pending") or 0):
        return
    try:
        last = redis_text(row.get("last-delivered-id")) or "0-0"
        ids = [redis_text(entry_id) for entry_id, _ in (redis.xrange(key, "-", last, count=BATCH) or [])]
        if ids:
            redis.xdel(key, *ids)
            logger.warning("ingest_acknowledged_entries_trimmed", stream=key, entries=len(ids))
    except Exception as exc:
        logger.warning("ingest_trim_failed", stream=key, error=str(exc), error_type=type(exc).__name__)


@dataclass
class StreamDrain:
    """One stream's part of a visit: what was written, and what stopped it when something did."""

    spec: StreamSpec
    key: str
    # for_tenants: the other tenants the platform's seat usage stream wrote rows for (their pages refresh too).
    # own: the rows written for the visited tenant itself (a platform-only stream's others are for_tenants').
    # totals: the model and tool call increments of the batches written and acknowledged (``totals.fold``).
    counts: Dict[str, Any] = field(default_factory=lambda: {"written": 0, "dropped": 0, "own": 0, "task_ids": [],
                                                              "for_tenants": [], "totals": {}})
    # What failed this stream's read, write or acknowledge; its entries stay pending and are read again.
    error: Optional[BaseException] = None
    seen: int = 0
    # The oldest entry the stream still holds after the visit ("" when it is empty, or was not asked).
    oldest_id: str = ""
    # The stream's and the group's rows (``XINFO STREAM``, ``XINFO GROUPS``) as the visit found them.
    stream: Optional[Dict[str, Any]] = None
    group: Optional[Dict[str, Any]] = None
    more: bool = False
    # Entries the visit found gone from the stream unwritten: removed before the group read them, and
    # read (pending) but trimmed before they were written.
    lost_unread: int = 0
    lost_pending: int = 0


def _read_round(redis: Any, tenant_id: str, drains: List[StreamDrain], consumer: str, count: int, *,
                first: bool) -> Dict[str, List[Tuple[str, Dict[str, str]]]]:
    """One round trip for every stream in ``drains``: take over stale entries, read pending, read new.

    The first round also reads each stream's row and its group's (their
    counts, for the lost-entries alarm, and what a trim needs). A stream
    with no group yet is given one and read in a second round trip. A
    stream whose read failed carries the error; the others are not held up
    by it.

    The takeover drops from the group's pending list every entry the stream
    no longer holds, this consumer's own included once idle as long, and
    its reply is the only place they are named: they are counted here
    (``lost_pending``).
    """
    pipe = redis.pipeline(transaction=False)
    for drain in drains:
        if first:
            # The stream's counts before the group's: a read or a delete by another member between the two
            # can only hide a loss from ``_lost_unread``, never invent one.
            pipe.xinfo_stream(drain.key)
            pipe.xinfo_groups(drain.key)
        # A dead run's batch becomes this consumer's pending, and is read with it.
        # The whole reply, not JUSTID: only it names the pending entries the stream no longer holds.
        pipe.xautoclaim(drain.key, GROUP, consumer, min_idle_time=RECLAIM_IDLE_MS, start_id="0-0", count=count)
        pipe.xreadgroup(GROUP, consumer, {drain.key: "0"}, count=count)  # a batch a failed run left unacknowledged
        pipe.xreadgroup(GROUP, consumer, {drain.key: ">"}, count=count)
    replies = iter(pipe.execute(raise_on_error=False))
    read: Dict[str, List[Tuple[str, Dict[str, str]]]] = {}
    ungrouped: List[StreamDrain] = []
    for drain in drains:
        if first:
            drain.stream, drain.group = _stream_row(next(replies)), _group_row(next(replies))
        claimed, pending, new = next(replies), next(replies), next(replies)
        if any(isinstance(reply, Exception) and "NOGROUP" in str(reply) for reply in (pending, new)):
            ungrouped.append(drain)
            continue
        taken = 0
        if isinstance(claimed, Exception):
            logger.warning("ingest_stale_claim_failed", stream=drain.key, error=str(claimed))
        else:
            _cursor, stale, gone = claimed or ("0-0", [], [])
            taken = len(stale) + len(gone)
            if stale:
                logger.warning("ingest_stale_batch_taken", stream=drain.key, consumer=consumer, entries=len(stale))
            drain.lost_pending += len(gone)
            drain.seen += len(gone)
        failed = next((reply for reply in (pending, new) if isinstance(reply, Exception)), None)
        if failed is not None:
            drain.error = failed
            _log_failed(tenant_id, drain.spec.label, failed)
            continue
        pending_entries, new_entries = _entries(pending), _entries(new)
        read[drain.key] = pending_entries + new_entries
        drain.more = max(taken, len(pending_entries), len(new_entries)) >= count
    if ungrouped:
        pipe = redis.pipeline(transaction=False)
        for drain in ungrouped:
            pipe.xgroup_create(drain.key, GROUP, id="0", mkstream=True)
            pipe.xreadgroup(GROUP, consumer, {drain.key: ">"}, count=count)
        replies = iter(pipe.execute(raise_on_error=False))
        for drain in ungrouped:
            created, new = next(replies), next(replies)
            failed = created if isinstance(created, Exception) and "BUSYGROUP" not in str(created) else None
            if failed is None and isinstance(new, Exception):
                failed = new
            if failed is not None:
                drain.error = failed
                _log_failed(tenant_id, drain.spec.label, failed)
                continue
            read[drain.key] = _entries(new)
            drain.more = len(read[drain.key]) >= count
    return read


def _rows(drain: StreamDrain, tenant_id: str, entries: List[Tuple[str, Dict[str, str]]]) -> List[Dict[str, Any]]:
    """The rows of a batch; an event whose tenant does not match its stream, or that cannot be placed, is dropped."""
    spec, counts = drain.spec, drain.counts
    rows: List[Dict[str, Any]] = []
    for entry_id, fields in entries:
        event_tenant = normalize_tenant_id(fields.get("tenant_id")) or PLATFORM_TENANT_ID
        # A platform-only stream names each row's tenant (only the platform writes it); every other
        # stream holds its own tenant's events only.
        ours = event_tenant == tenant_id or (spec.platform_only and tenant_id == PLATFORM_TENANT_ID)
        row = spec.row(entry_id, fields) if ours else None
        if row is None:
            counts["dropped"] += 1
            logger.warning("ingest_event_dropped", stream=drain.key, kind=spec.label, entry_id=entry_id,
                           event_tenant=event_tenant)
            continue
        rows.append(row)
        if event_tenant == tenant_id:
            counts["own"] += 1
        elif event_tenant not in counts["for_tenants"]:
            counts["for_tenants"].append(event_tenant)
    return rows


def _raise_lost(tenant_id: str, drain: StreamDrain) -> None:
    """Raise ``ingest_entries_lost`` for the entries a visit found gone from the stream unwritten, once for the stream."""
    lost = drain.lost_unread + drain.lost_pending
    if lost:
        from motet.core.distributed.alarms import INGEST_ENTRIES_LOST, raise_alarm

        raise_alarm(INGEST_ENTRIES_LOST, drain.spec.label, tenant_id=tenant_id, stream=drain.key, entries=lost,
                    unread=drain.lost_unread, pending=drain.lost_pending)


def drain_streams(redis: Any, conn: Any, tenant_id: str, specs: Sequence[StreamSpec], *, consumer: str,
                  batch: int = BATCH, max_entries: int = MAX_PER_TENANT, lag: bool = False) -> List[StreamDrain]:
    """Ingest one tenant's streams in one visit: pending entries first, then new ones, up to ``max_entries`` each.

    Two Valkey round trips for the tenant whatever the number of streams:
    one that takes over stale entries and reads every stream, and, once
    each stream's batch is in Postgres (a transaction of its own), one that
    acknowledges and deletes the written entries. A stream that returned a
    full batch is read again. A stream whose read, write or acknowledge
    failed carries its ``error`` (logged here, at most once a minute for
    the stream) and keeps its entries pending; the others are written and
    acknowledged all the same. With ``lag`` the last round trip also reads
    each stream's oldest remaining entry (``oldest_id``).

    A pending entry that comes back with no fields is one the stream no
    longer holds (a cap trimmed it before it was written): there is
    nothing to write, so it is acknowledged whether or not the rest of its
    batch is written, and counted (``lost_pending``) when the
    acknowledgement took. What the visit found gone, unread or pending,
    raises ``ingest_entries_lost`` once for the stream as the visit ends,
    also when a Valkey failure ends it early.
    """
    drains = [StreamDrain(spec, spec.key(tenant_id)) for spec in specs]
    reading = list(drains)
    first = True
    try:
        while reading:
            read = _read_round(redis, tenant_id, reading, consumer, batch, first=first)
            finish = redis.pipeline(transaction=False)
            # What each reply of the second round trip answers, in the order queued.
            queued: List[Tuple[str, StreamDrain]] = []
            # This round's call totals per audit stream, kept once its entries are acknowledged.
            folded: List[Tuple[StreamDrain, Dict[str, int]]] = []
            for drain in reading:
                if first:
                    drain.lost_unread = _lost_unread(drain.stream, drain.group)
                entries = read.get(drain.key) or []
                gone = [entry_id for entry_id, fields in entries if not fields]
                live = [(entry_id, fields) for entry_id, fields in entries if fields]
                if drain.error is None:
                    drain.seen += len(entries)
                    if gone:
                        finish.xack(drain.key, GROUP, *gone)
                        queued.append(("gone", drain))
                if drain.error is None and live:
                    rows = _rows(drain, tenant_id, live)
                    try:
                        drain.counts["written"] += drain.spec.write(conn, rows)
                    except Exception as exc:
                        drain.error = exc  # nothing acknowledged: read again next run
                        if _repeat_due(f"failed:{drain.spec.label}:{tenant_id}"):
                            logger.error("ingest_tenant_failed", tenant_id=tenant_id, kind=drain.spec.label,
                                         error=str(exc), error_type=type(exc).__name__, exc_info=True)
                    else:
                        if drain.spec is AUDIT:
                            folded.append((drain, audit_totals.fold(rows)))
                        if drain.spec is AUDIT or drain.spec is TENANT_ACTIONS:
                            # Only the stream's own tenant's: another tenant's task ids are never published on
                            # this one's channel.
                            drain.counts["task_ids"].extend(
                                str(r["task_id"]) for r in rows
                                if r.get("task_id") and (normalize_tenant_id(r.get("tenant_id"))
                                                         or PLATFORM_TENANT_ID) == tenant_id)
                        ids = [entry_id for entry_id, _ in live]
                        finish.xack(drain.key, GROUP, *ids)
                        finish.xdel(drain.key, *ids)
                        queued.extend((("written", drain), ("written", drain)))
                elif drain.error is None and first and not entries:
                    _trim_acknowledged(redis, drain.key, drain.group)  # the stream is not empty, yet nothing was read
                drain.more = drain.more and drain.error is None and drain.seen < max_entries
            for drain in reading:
                if lag and not drain.more:
                    finish.xrange(drain.key, "-", "+", count=1)
                    queued.append(("oldest", drain))
            if queued:
                for (kind, drain), reply in zip(queued, finish.execute(raise_on_error=False)):
                    if kind == "oldest":
                        if not isinstance(reply, Exception) and reply:
                            drain.oldest_id = redis_text(reply[0][0])
                    elif isinstance(reply, Exception):
                        drain.more = False
                        if drain.error is None:
                            drain.error = reply  # written, not acknowledged: written again next run
                            _log_failed(tenant_id, drain.spec.label, reply)
                    elif kind == "gone":
                        drain.lost_pending += int(reply or 0)
            for drain, increments in folded:
                if drain.error is None:  # acknowledged: a batch written again after a failed ack counts once
                    audit_totals.merge(drain.counts["totals"], increments)
            reading = [drain for drain in reading if drain.more]
            first = False
    finally:
        for drain in drains:
            _raise_lost(tenant_id, drain)
    return drains


def drain_tenant(redis: Any, conn: Any, tenant_id: str, *, consumer: str, batch: int = BATCH,
                 max_entries: int = MAX_PER_TENANT, spec: StreamSpec = AUDIT) -> Dict[str, Any]:
    """Ingest one stream of one tenant (``drain_streams`` for it alone); raises what failed it.

    Returns ``written`` and ``dropped`` counts and, for the audit stream,
    the ``task_ids`` written.
    """
    (drain,) = drain_streams(redis, conn, tenant_id, [spec], consumer=consumer, batch=batch, max_entries=max_entries)
    if drain.error is not None:
        raise drain.error
    return drain.counts


def ingest_once(*, redis: Any = None, connect: Optional[Callable[..., Any]] = None,
                tenants: Optional[List[str]] = None, consumer: str = "",
                streams: Tuple[StreamSpec, ...] = STREAMS,
                after_tenant: Optional[Callable[[Any, Any, str], None]] = None,
                housekeeping: Optional[bool] = None) -> Dict[str, Any]:
    """One pass: drain every non-empty stream of every awake tenant, then tell their pages.

    A sweep (``tenant_valkey_sleep.sweeping``): a tenant whose Valkey sleeps
    answers ``ASLEEP`` and is passed over, never woken; it was drained
    before it slept.
    """
    from motet.core.distributed.tenant_valkey_sleep import sweeping

    with sweeping():
        return _ingest_once(redis=redis, connect=connect, tenants=tenants, consumer=consumer, streams=streams,
                            after_tenant=after_tenant, housekeeping=housekeeping)


def _asleep(tenant_id: str) -> bool:
    from motet.core.distributed.tenant_valkey_sleep import sleep_enabled, valkey_asleep

    return sleep_enabled() and valkey_asleep(tenant_id)


def _ingest_once(*, redis: Any, connect: Optional[Callable[..., Any]], tenants: Optional[List[str]], consumer: str,
                 streams: Tuple[StreamSpec, ...], after_tenant: Optional[Callable[[Any, Any, str], None]],
                 housekeeping: Optional[bool]) -> Dict[str, Any]:
    """``ingest_once``'s pass.

    ``after_tenant(redis, conn, tenant_id)`` runs for every tenant on a
    housekeeping pass (``housekeeping``; by default one member every
    ``HOUSEKEEPING_SECONDS``), and not for a tenant whose drain failed in
    that pass (the rebuilds after a Valkey loss, which need the record up
    to date).
    """
    url = audit_database_url()
    if not url:
        return {"status": "skipped", "reason": "no audit database URL on this worker"}
    if redis is None:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        redis = get_portal_redis_client("audit")
    if connect is None:
        import psycopg

        connect = psycopg.connect
    if not consumer:
        from motet.core.workers.worker_utils import get_worker_id

        consumer = get_worker_id()
    started = time.perf_counter()
    report: Dict[str, Any] = {"status": "success", "written": {}, "dropped": {}, "failed": {}}
    tids = list(tenants) if tenants is not None else _cached_tenants(redis)
    unreadable: Dict[str, str] = {}
    try:
        busy = _streams_with_entries(redis, tids, streams)
    except Exception as exc:
        if tenants is not None:
            raise
        # A tenant deleted since the list was cached (no map entry, or its Valkey's password gone): read the
        # list again rather than fail every tenant's pass. A Valkey that still does not answer is its
        # tenants' failure, not the pass's: the others are drained.
        if _repeat_due("list_stale"):
            logger.warning("ingest_tenant_list_stale", error=str(exc), error_type=type(exc).__name__)
        global _tenant_cache
        _tenant_cache = (0.0, [])
        tids = _cached_tenants(redis)
        busy = _streams_with_entries(redis, tids, streams, unreadable)
        for tid, error in unreadable.items():
            report["failed"][f"lengths:{tid}"] = error
    if housekeeping is None:
        housekeeping = after_tenant is not None and _housekeeping_due(redis)
    by_tenant: Dict[str, List[StreamSpec]] = {}
    for tid, spec in busy:
        by_tenant.setdefault(tid, []).append(spec)
    visits = _visit_side_by_side(redis, connect, url, by_tenant, consumer) if len(by_tenant) > 1 else {}
    if housekeeping or len(by_tenant) == 1:
        # Autocommit: each batch's transaction (spec.write) commits before its
        # entries are acknowledged, so a crash between the two re-reads them.
        with connect(url, autocommit=True) as conn:
            for tid, specs in by_tenant.items():
                if tid not in visits:
                    visits[tid] = _visit(redis, conn, tid, specs, consumer)
            undrained = _report_visits(report, visits)
            if housekeeping and after_tenant is not None:
                for tid in tids:
                    if tid in undrained or tid in unreadable or (tid not in by_tenant and _asleep(tid)):
                        continue  # not drained this pass; or a sleeping Valkey: drained before it slept, rebuilt at its wake
                    try:
                        after_tenant(redis, conn, tid)
                    except Exception as exc:
                        from motet.core.distributed.tenant_valkey_sleep import skipped_asleep

                        if skipped_asleep(exc, what="ingest_housekeeping", tenant_id=tid):
                            continue  # its housekeeping runs on the pass after its wake
                        logger.error("ingest_after_tenant_failed", tenant_id=tid, error=str(exc), exc_info=True)
                        report["failed"][f"after:{tid}"] = str(exc)[:200]
    else:
        _report_visits(report, visits)
    pass_totals: Dict[str, int] = {}
    for drains in visits.values():
        for drain in drains:
            audit_totals.merge(pass_totals, drain.counts.get("totals"))
    audit_totals.add(redis, pass_totals)  # one round trip for the whole pass; never raises
    elapsed_ms = (time.perf_counter() - started) * 1000
    _record_pass(redis, consumer, elapsed_ms, len(busy))
    report["streams"] = len(busy)
    report["housekeeping"] = bool(housekeeping)
    if report["written"] or report["dropped"] or report["failed"]:
        logger.info("audit_ingested", written=report["written"], dropped=report["dropped"],
                    failed=sorted(report["failed"]), ms=round(elapsed_ms, 1))
    return report


def _visit(redis: Any, conn: Any, tenant_id: str, specs: Sequence[StreamSpec], consumer: str) -> List[StreamDrain]:
    """One tenant's visit: drain its busy streams, then tell its pages what was written. Never raises."""
    from motet.core.records.changed import records_changed

    try:
        drains = drain_streams(redis, conn, tenant_id, specs, consumer=consumer, lag=True)
    except Exception as exc:  # its Valkey did not answer: every stream's entries stay where they are
        if _repeat_due(f"failed:visit:{tenant_id}"):
            logger.error("ingest_tenant_failed", tenant_id=tenant_id, kind="visit", error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
        return [StreamDrain(spec, spec.key(tenant_id), error=exc) for spec in specs]
    changed: Set[str] = set()
    task_ids: List[str] = []
    for drain in drains:
        if drain.error is not None:
            continue
        spec, counts = drain.spec, drain.counts
        # The tenant-actions stream's rows are other tenants' (for_tenants): the platform's own
        # pages refresh only for rows of its own.
        own = counts["own"] if spec is TENANT_ACTIONS else counts["written"]
        if own and spec.label in RECORD_NAMES:
            changed.add(RECORD_NAMES[spec.label])
            task_ids.extend(counts["task_ids"])
        for other in counts["for_tenants"]:
            # A tenant Valkey's run, from the platform's stream: its own tenant's pages refresh.
            records_changed(other, {RECORD_NAMES[spec.label]}, redis=redis)
    records_changed(tenant_id, changed, task_ids=task_ids, redis=redis)
    return drains


def _visit_side_by_side(redis: Any, connect: Callable[..., Any], url: str, by_tenant: Dict[str, List[StreamSpec]],
                        consumer: str) -> Dict[str, List[StreamDrain]]:
    """Every busy tenant's visit, up to ``DRAIN_WORKERS`` at a time; each worker holds a connection of its own.

    The workers take tenants off one list, so a tenant with a long batch
    holds up only the worker that drew it. A worker that cannot connect
    leaves the list to the others; when none could, the pass fails as it
    does on one connection. Each worker runs in a copy of the pass's
    context, so it is the same sweep (no tenant Valkey is woken).
    """
    waiting = sorted(by_tenant, reverse=True)
    visits: Dict[str, List[StreamDrain]] = {}
    lock = WorkerLock()

    def _work() -> None:
        with connect(url, autocommit=True) as conn:
            while True:
                with lock:
                    if not waiting:
                        return
                    tid = waiting.pop()
                drains = _visit(redis, conn, tid, by_tenant[tid], consumer)
                with lock:
                    visits[tid] = drains

    workers = min(DRAIN_WORKERS, len(by_tenant))
    with WorkerExecutor(max_workers=workers) as pool:
        futures = [pool.submit(contextvars.copy_context().run, _work) for _ in range(workers)]
    errors = [exc for exc in (future.exception() for future in futures) if exc is not None]
    if errors:
        logger.error("ingest_worker_failed", workers=workers, failed=len(errors), undrained=len(waiting),
                     error=str(errors[0]), error_type=type(errors[0]).__name__)
        if waiting:
            raise errors[0]
    return visits


def _report_visits(report: Dict[str, Any], visits: Dict[str, List[StreamDrain]]) -> Set[str]:
    """Fold the visits into the pass's report and raise each lagging stream's alarm; the tenants a stream failed for."""
    undrained: Set[str] = set()
    now = time.time()
    for tid in sorted(visits):
        for drain in visits[tid]:
            label = drain.spec.label
            if drain.error is not None:
                report["failed"][f"{label}:{tid}"] = str(drain.error)[:200]
                undrained.add(tid)
            else:
                for name in ("written", "dropped"):
                    if drain.counts[name]:
                        report[name][label] = report[name].get(label, 0) + drain.counts[name]
            _raise_lagging(tid, drain, now)
    return undrained


def scheduled_pass(*, after_tenant: Optional[Callable[[Any, Any, str], None]] = None) -> Dict[str, Any]:
    """The scheduled job's pass; skipped while this process's previous pass still runs."""
    if not _pass_lock.acquire(blocking=False):
        return {"status": "skipped", "reason": "the previous pass is still running"}
    try:
        return ingest_once(after_tenant=after_tenant)
    finally:
        _pass_lock.release()


__all__ = ["APPROVALS", "AUDIT", "CHECKS", "TENANT_ACTIONS", "AUDIT_STREAM_LOGICAL", "CHANGES", "COST", "GROUP", "RECORD_NAMES",
           "SEAT_USAGE", "STREAMS", "StreamSpec", "audit_database_url", "drain_tenant", "ingest_metrics_lines",
           "ingest_once", "scheduled_pass"]
