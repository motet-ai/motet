"""
Motet - Event handlers: matching events to handlers and delivering batches

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    The platform's side of bundle event handlers. ``match_once`` is the
    pass ``imf.events.match`` runs on the platform worker every 2 s under
    a job lock; for each tenant with handlers it:

    1. reads the tenant's event stream (``{T}:events:stream``) in the
       ``event-match`` consumer group, its own pending entries first, after
       taking over what a dead member left unacknowledged for two minutes;
    2. drops (and counts) an event naming another tenant or deeper than
       the depth cap; stops reading at an event whose publishing bundle is
       past its publish rate (the rest wait in the stream for a later pass);
    3. queues each event on every active or paused handler it
       matches (``motet_sdk.event_matching``: kinds, ``where``, the
       bundle's observe scope, declared events of its dependencies), on
       the handler's queue for the event's project (``provenance.project_id``,
       ``default`` when it names none), and never an event older than the
       handler; another bundle's
       declared event that does not satisfy its schema goes to the
       handler's dead letter at once; a stream entry the handler already
       queued (``{T}:handlers:seen:{id}``, kept an hour) is not queued
       again, so a crash between queueing and acknowledging, which has
       the entry re-read on a later pass, does not deliver it twice;
    4. acknowledges and deletes the entries it handled;
    5. for each active handler: settles its batches in flight from their
       command's stored outcome (delivered, or a failed try; no outcome past
       the deadline is a lost try; an outcome that does not decrypt is
       dead-lettered at once, never sent again), then, while fewer than ``concurrency``
       batches are in flight and the invocation rate allows, takes a retry
       that is due or the next batch from its project queues in turn (the
       first queue after the last one served that is full, or whose
       oldest event is past ``window_seconds``), records it in flight with
       its project and sends ``core.event_handler_invoke`` in that project
       without waiting (the invoker's ``send``).

    A tenant without handlers has its stream trimmed, so a
    handler added later starts with new events. That includes every
    awake tenant that owns no bundle registry (``trim_tenants_without_installs``,
    at most every ``NO_INSTALLS_TRIM_SECONDS`` per tenant): nothing reads
    its stream, and an entry left there is work the Valkey sleep check
    waits for, so its Valkey would never sleep.

    A handler that left the tenant (its bundle uninstalled, or a version
    that drops it) is swept by the same pass (``sweep_removed``): the first
    pass that misses it marks ``removed_at`` in its control; once a sent
    batch has had its deadline (the handler timeout plus
    ``LOST_SLACK_SECONDS``), its queue, retry set and batches in flight are
    deleted and their events counted (``dropped_removed``); its counters,
    dead letter and control stay ``MOTET_EVENT_REMOVED_RETENTION_DAYS``
    (30) after the removal, then go too. A handler that comes back within
    that time keeps them.

    The platform never waits on a handler or a wake. The command runs as
    the handler's ``run_as`` principal, with a command id fixed per batch
    and try and a fresh user grant when grants are on. When routing finds
    no worker for a released seat (a hosted bundle's seat, or the tenant's
    workers), the pass asks for the seat's ensure on the wake lane without
    waiting, once per tenant and seat while ``{T}:handlers:waking:{seat}``
    lives, and the batch goes back on the retry set with the same try for
    a later pass. A failure puts the batch on the retry set with backoff,
    and after the last try into the handler's dead letter (durable), which
    ``replay`` puts back on the queue.

Dependencies:
    - motet.core.event_handlers.keys / installed: keys, settings, the tenant's handlers
    - motet_sdk.event_matching: the matching rules
    - motet.core.workers.invoker_context: the invoker whose ``send`` routes and enqueues a batch
    - motet.core.workers.tenant_wake: ``should_wake_for`` and ``request_wake`` for a parked seat
    - motet.core.records.change_log: the durable dead letter

Usage:
    from motet.core.event_handlers.delivery import match_once, replay
    report = match_once()                         # the platform worker runs this every 2 s
    replay(redis, "acme", "shop:review")         # every dead batch back on the queue

Notes:
    - At least once: an event's id is the same on every try; a handler that
      must not act twice keys on it.
    - A batch holds one project's events, and its command runs in that
      project (its state, memory, artifacts and grant are the project's);
      the settle reads its outcome under the tenant and that project, the
      identity the command was sent with. A batch or dead batch that names
      no project runs in ``default``.
    - Concurrency counts a handler's batches in flight across its
      projects; the queues take turns, so a busy project does not hold
      another's events back past one batch each.
    - A batch held while its seat wakes or by the invocation rate counts
      ``held_waking`` / ``held_invoke_rate`` and records ``last_held_reason``
      and ``last_held_at`` in the handler's stats, which the views show.
    - A pass sends at most ``MOTET_EVENT_DELIVERIES_PER_PASS`` (32) batches;
      a sent batch holds no platform slot, and its outcome is read on a
      later pass (up to one pass, 2 s, after it finished).
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import structlog

from motet.core.commands.public_errors import PublicErrorCode
from motet.core.event_handlers import keys
from motet.core.event_handlers.installed import (
    InstalledHandler,
    controls,
    ensure_control,
    forget_control,
    mark_removed,
    tenant_handlers,
)
from motet.core.security.record_errors import RecordUnreadable
from motet.core.utils.redis_decode import redis_text
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

RECLAIM_IDLE_MS = 120_000
READ_BATCH = 500
# What a send returns: the command is on a worker's stream, or its seat is waking.
SENT = "sent"
WAKING = "waking"
Sender = Callable[[InstalledHandler, Dict[str, Any]], str]
# A delivery whose command neither finished nor failed this long past its timeout is settled by the pass.
LOST_SLACK_SECONDS = 120
# The project of an event or batch that names none (a platform event): its handler runs there.
DEFAULT_PROJECT_ID = "default"


def _now() -> float:
    return time.time()


def _minute(now: Optional[float] = None) -> int:
    return int((now if now is not None else _now()) // 60)


def _loads(raw: Any) -> Optional[Dict[str, Any]]:
    """A stored JSON object; a value the change log restored is its JSON text once more."""
    try:
        value = json.loads(redis_text(raw))
        if isinstance(value, str):
            value = json.loads(value)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), default=str)


def event_project(event: Dict[str, Any]) -> str:
    """The project an event came from (``provenance.project_id``), ``default`` when it names none."""
    provenance = event.get("provenance")
    project = provenance.get("project_id") if isinstance(provenance, dict) else None
    return str(project or "").strip() or DEFAULT_PROJECT_ID


def batch_project(batch: Dict[str, Any]) -> str:
    """The project a batch runs in, ``default`` when it names none."""
    return str(batch.get("project_id") or "").strip() or DEFAULT_PROJECT_ID


def batch_command_id(batch_id: str, attempt: int) -> str:
    """The command id of one try of one batch: a lost try is found again, never run twice in place."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"motet:event-batch:{batch_id}:{int(attempt)}"))


# --- stream reading ---


def _ensure_group(redis: Any, key: str) -> None:
    try:
        redis.xgroup_create(key, keys.MATCH_GROUP, id="0", mkstream=True)
    except Exception as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def _claim_stale(redis: Any, key: str, consumer: str, count: int) -> int:
    """Take over up to ``count`` entries left unacknowledged for ``RECLAIM_IDLE_MS``; how many were taken.

    They become this consumer's pending entries and are read with them.
    redis-py answers ``XAUTOCLAIM ... JUSTID`` with the claimed ids alone
    (no cursor), so each call starts at the oldest pending entry: one just
    taken is no longer idle, and the next call takes the ones after it.
    """
    taken: Set[str] = set()
    try:
        while len(taken) < count:
            ask = min(READ_BATCH, count - len(taken))
            claimed = {redis_text(entry_id) for entry_id in redis.xautoclaim(
                key, keys.MATCH_GROUP, consumer, min_idle_time=RECLAIM_IDLE_MS, start_id="0-0", count=ask,
                justid=True) or []}
            fresh = claimed - taken
            taken |= fresh
            if not fresh or len(claimed) < ask:
                break
    except Exception as exc:
        logger.warning("event_match_stale_claim_failed", stream=key, error=str(exc))
    if taken:
        logger.warning("event_match_stale_entries_taken", stream=key, consumer=consumer, entries=len(taken))
    return len(taken)


def _read(redis: Any, key: str, consumer: str, start: str, count: int) -> List[Tuple[str, Dict[str, str]]]:
    reply = redis.xreadgroup(keys.MATCH_GROUP, consumer, {key: start}, count=count) or []
    entries: List[Tuple[str, Dict[str, str]]] = []
    for _stream, items in reply:
        for entry_id, fields in items or []:
            entries.append((redis_text(entry_id), {redis_text(k): redis_text(v) for k, v in (fields or {}).items()}))
    return entries


def _entry_ms(entry_id: str) -> int:
    try:
        return int(str(entry_id).split("-", 1)[0])
    except ValueError:
        return 0


# --- matching ---


def _bump(redis: Any, key: str, field: str, by: int = 1) -> None:
    redis.hincrby(key, field, by)


# Why a handler's batch waits: the stats field it counts in and the reason it records.
HELD_WAKING = "waking"
HELD_INVOKE_RATE = "invoke_rate"


def _held(redis: Any, tenant_id: str, handler_id: str, reason: str, now: float) -> None:
    """Count one hold of the handler's next batch and record it as the last one."""
    stats = keys.stats_key(tenant_id, handler_id)
    pipe = redis.pipeline()
    pipe.hincrby(stats, f"held_{reason}", 1)
    pipe.hset(stats, mapping={"last_held_reason": reason, "last_held_at": now})
    pipe.execute()


def _first_sight(redis: Any, tenant_id: str, sub: InstalledHandler, entry_id: str, now: float) -> bool:
    """Record the stream entry on the handler; False when the handler already queued it (a re-read entry)."""
    added = redis.zadd(keys.seen_key(tenant_id, sub.id), {entry_id: now}, nx=True)
    if int(added or 0):
        return True
    _bump(redis, keys.stats_key(tenant_id, sub.id), "duplicates")
    logger.info("event_handler_entry_seen_before", tenant_id=tenant_id, handler_id=sub.id, entry_id=entry_id)
    return False


def _forget_old_sightings(redis: Any, tenant_id: str, subs: List[InstalledHandler], now: float) -> None:
    """Drop the entries older than the retention from each handler's seen set."""
    before = now - keys.seen_retention_seconds()
    for sub in subs:
        redis.zremrangebyscore(keys.seen_key(tenant_id, sub.id), "-inf", before)


def _queue(redis: Any, tenant_id: str, sub: InstalledHandler, event: Dict[str, Any], now: float) -> None:
    """Queue the event on the handler's queue for its project, and list that project as waiting."""
    project = event_project(event)
    key = keys.queue_key(tenant_id, sub.id, project)
    redis.rpush(key, _dumps({"event": event, "queued_at": now}))
    redis.sadd(keys.projects_key(tenant_id, sub.id), project)
    length = int(redis.llen(key) or 0)
    cap = keys.queue_max()
    if length > cap:
        redis.ltrim(key, length - cap, -1)
        _bump(redis, keys.stats_key(tenant_id, sub.id), "dropped_queue_full", length - cap)
        logger.warning("event_handler_queue_full", tenant_id=tenant_id, handler_id=sub.id, project_id=project,
                       dropped=length - cap)
    _bump(redis, keys.stats_key(tenant_id, sub.id), "matched")


def _over_publish_rate(redis: Any, tenant_id: str, publisher: str, now: float) -> bool:
    """Count one event of ``publisher``; True (and the count undone) when it is past the rate this minute."""
    if not publisher or publisher == "core":
        return False
    key = keys.rate_key(tenant_id, "publish", publisher, _minute(now))
    count = int(redis.incr(key) or 0)
    if count == 1:
        redis.expire(key, 120)
    if count > keys.publish_per_minute():
        redis.decr(key)
        return True
    return False


def match_tenant(redis: Any, tenant_id: str, subs: List[InstalledHandler], known: Dict[str, Dict[str, Any]], *,
                 consumer: str, now: Optional[float] = None) -> Dict[str, int]:
    """Read the tenant's stream and queue each event on the handlers it matches."""
    from motet_sdk.event_matching import declared_event_problems, depth_exceeded, handler_matches

    now = _now() if now is None else now
    key = keys.stream_key(tenant_id)
    _ensure_group(redis, key)
    limit = keys.match_per_tenant()
    _claim_stale(redis, key, consumer, limit)
    counts = {"read": 0, "matched": 0, "dropped": 0, "dropped_depth": 0, "held": 0, "duplicates": 0}
    cap = keys.max_depth()
    start, seen = "0", 0
    while seen < limit:
        entries = _read(redis, key, consumer, start, min(READ_BATCH, limit - seen))
        if not entries:
            if start == "0":
                start = ">"
                continue
            break
        seen += len(entries)
        handled: List[str] = []
        held = False
        for entry_id, fields in entries:
            if not fields:
                handled.append(entry_id)  # trimmed while pending
                continue
            event = _loads(fields.get("event"))
            named = normalize_tenant_id(fields.get("tenant_id"))
            if event is None or named != tenant_id:
                counts["dropped"] += 1
                logger.warning("event_match_dropped", tenant_id=tenant_id, entry_id=entry_id, named=named)
                handled.append(entry_id)
                continue
            if depth_exceeded(event, cap):
                counts["dropped_depth"] += 1
                _bump(redis, keys.tenant_stats_key(tenant_id), "dropped_depth")
                logger.info("event_dropped_past_depth", tenant_id=tenant_id, kind=event.get("kind"),
                            depth=(event.get("provenance") or {}).get("depth"), cap=cap)
                handled.append(entry_id)
                continue
            publisher = str((event.get("provenance") or {}).get("publisher") or "core")
            if _over_publish_rate(redis, tenant_id, publisher, now):
                counts["held"] += 1
                _bump(redis, keys.tenant_stats_key(tenant_id), "held_publish_rate")
                logger.info("event_publish_rate_held", tenant_id=tenant_id, publisher=publisher,
                            per_minute=keys.publish_per_minute())
                held = True
                break
            counts["read"] += 1
            entry_ms = _entry_ms(entry_id)
            for sub in subs:
                control = known.get(sub.id) or {}
                if entry_ms and entry_ms < int(control.get("first_seen_ms") or 0):
                    continue
                if handler_matches(sub.kinds, sub.where, event, namespace=sub.namespace, scope=sub.scope,
                                        dependencies=sub.dependencies, declared=sub.declared):
                    problems = declared_event_problems(event, sub.schemas)
                    if problems:
                        _dead_letter(redis, tenant_id, sub.id, {"batch_id": uuid.uuid4().hex, "events": [event],
                                                                "attempt": 0, "project_id": event_project(event)},
                                     f"the event does not match its declared schema: {'; '.join(problems[:5])}", now)
                        continue
                    if not _first_sight(redis, tenant_id, sub, entry_id, now):
                        counts["duplicates"] += 1
                        continue
                    _queue(redis, tenant_id, sub, event, now)
                    counts["matched"] += 1
            handled.append(entry_id)
        if handled:
            redis.xack(key, keys.MATCH_GROUP, *handled)
            redis.xdel(key, *handled)
        if held:
            break
    if counts["read"]:
        _forget_old_sightings(redis, tenant_id, subs, now)
    return counts


# --- dispatch ---


def queued_projects(redis: Any, tenant_id: str, handler_id: str) -> List[str]:
    """The projects listed as having a queue for the handler, sorted."""
    return sorted(redis_text(p) for p in (redis.smembers(keys.projects_key(tenant_id, handler_id)) or []))


def _waiting_projects(redis: Any, tenant_id: str, sub: InstalledHandler) -> List[str]:
    """The projects whose queue for the handler holds events; one found empty leaves the list."""
    waiting: List[str] = []
    for project in queued_projects(redis, tenant_id, sub.id):
        if int(redis.llen(keys.queue_key(tenant_id, sub.id, project)) or 0):
            waiting.append(project)
        else:
            redis.srem(keys.projects_key(tenant_id, sub.id), project)
    return waiting


def in_turn(projects: List[str], last: str) -> List[str]:
    """``projects`` (sorted) starting after ``last``, the project served last, and ending with it."""
    return [p for p in projects if p > last] + [p for p in projects if p <= last]


def _take_next(redis: Any, tenant_id: str, sub: InstalledHandler, projects: List[str], now: float
               ) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
    """(project, events): the next batch from the project queues in turn, or None when none is ready."""
    turn = keys.turn_key(tenant_id, sub.id)
    for project in in_turn(projects, redis_text(redis.get(turn) or "")):
        events = _take_queue(redis, tenant_id, sub, project, now)
        if events:
            redis.set(turn, project)
            return project, events
    return None


def _take_queue(redis: Any, tenant_id: str, sub: InstalledHandler, project: str, now: float) -> List[Dict[str, Any]]:
    """The next batch from one project's queue, when it is full or its oldest event waited the window."""
    key = keys.queue_key(tenant_id, sub.id, project)
    length = int(redis.llen(key) or 0)
    if length == 0:
        return []
    if length < sub.batch and sub.window_seconds > 0:
        oldest = _loads(redis.lindex(key, 0)) or {}
        if now - float(oldest.get("queued_at") or now) < sub.window_seconds:
            return []
    raw = redis.lrange(key, 0, sub.batch - 1) or []
    redis.ltrim(key, len(raw), -1)
    return [item["event"] for item in (_loads(r) for r in raw) if item and isinstance(item.get("event"), dict)]


def _take_retry(redis: Any, tenant_id: str, sub: InstalledHandler, now: float) -> Optional[Dict[str, Any]]:
    key = keys.retry_key(tenant_id, sub.id)
    due = redis.zrangebyscore(key, "-inf", now, start=0, num=1) or []
    if not due:
        return None
    if not redis.zrem(key, due[0]):
        return None  # another taker had it
    return _loads(due[0])


def _invoke_rate_allows(redis: Any, tenant_id: str, sub: InstalledHandler, now: float) -> bool:
    key = keys.rate_key(tenant_id, "invoke", sub.id, _minute(now))
    count = int(redis.incr(key) or 0)
    if count == 1:
        redis.expire(key, 120)
    if count > keys.invoke_per_minute():
        redis.decr(key)
        return False
    return True


def _retry_entry(batch: Dict[str, Any]) -> Dict[str, Any]:
    """A batch as the retry set keeps it: without the fields of one dispatch."""
    return {k: v for k, v in batch.items() if k not in ("dispatched_at", "deadline", "command_id")}


def _start(redis: Any, tenant_id: str, sub: InstalledHandler, batch: Dict[str, Any], send: Sender,
           now: float) -> bool:
    """Record the batch in flight and send its command without waiting; False when it was not sent.

    A batch whose bundle's seat is waking, or whose send failed, goes back
    on the retry set at once with the same try: the next pass takes it again.
    """
    attempt = int(batch.get("attempt") or 1)
    batch = {**batch, "handler_id": sub.id, "attempt": attempt, "dispatched_at": now,
             "command_id": batch_command_id(batch["batch_id"], attempt),
             "deadline": now + keys.handler_timeout_seconds() + LOST_SLACK_SECONDS}
    redis.hset(keys.inflight_key(tenant_id, sub.id), batch["batch_id"], _dumps(batch))
    try:
        ran = _stored_outcome(batch["command_id"], tenant_id, batch_project(batch)) is not None
    except RecordUnreadable:
        ran = True  # stored, so this try ran; the settle dead-letters it
    if ran:
        return True  # this try already ran (a send that failed after its enqueue): the settle reads it
    try:
        sent = send(sub, batch)
    except Exception as exc:
        sent = ""
        logger.error("event_handler_delivery_send_failed", tenant_id=tenant_id, handler_id=sub.id,
                     batch_id=batch["batch_id"], error=str(exc), exc_info=True)
    if sent == SENT:
        return True
    redis.hdel(keys.inflight_key(tenant_id, sub.id), batch["batch_id"])
    redis.zadd(keys.retry_key(tenant_id, sub.id), {_dumps(_retry_entry(batch)): now})
    if sent == WAKING:
        _held(redis, tenant_id, sub.id, HELD_WAKING, now)
    return False


def _settle(redis: Any, tenant_id: str, sub: InstalledHandler, now: float) -> int:
    """Settle the handler's batches in flight; how many remain in flight.

    A batch whose command stored an outcome is delivered or failed by it; one
    with no outcome past its deadline (the handler timeout plus
    ``LOST_SLACK_SECONDS``) was lost and fails. One whose stored outcome
    does not decrypt goes to the dead letter at once with the reason; an
    outage reading an outcome raises (the tenant's pass fails and every
    batch stays in flight for the next pass).
    """
    inflight = redis.hgetall(keys.inflight_key(tenant_id, sub.id)) or {}
    remaining = 0
    for batch_id, raw in inflight.items():
        batch = _loads(raw)
        if batch is None:
            redis.hdel(keys.inflight_key(tenant_id, sub.id), batch_id)
            continue
        try:
            outcome = _stored_outcome(batch.get("command_id") or "", tenant_id, batch_project(batch))
        except RecordUnreadable as exc:
            # The try ran and what it did cannot be read: never "no outcome",
            # so it is not lost and never sent again.
            _unreadable(redis, tenant_id, sub.id, batch, exc, now)
            continue
        if outcome is not None:
            if _succeeded(outcome):
                _delivered(redis, tenant_id, sub.id, batch, now)
                logger.info("event_handler_delivered", tenant_id=tenant_id, handler_id=sub.id,
                            batch_id=batch["batch_id"], events=len(batch.get("events") or []),
                            attempt=batch.get("attempt"),
                            seconds=round(now - float(batch.get("dispatched_at") or now), 3))
            else:
                _failed(redis, tenant_id, sub.id, batch, _error_of(outcome), now)
            continue
        if float(batch.get("deadline") or 0) > now:
            remaining += 1
            continue
        _failed(redis, tenant_id, sub.id, batch, "the delivery was lost (no outcome past its deadline)", now)
    return remaining


def dispatch_tenant(redis: Any, tenant_id: str, subs: List[InstalledHandler], known: Dict[str, Dict[str, Any]], *,
                    budget: int, send: Sender, now: Optional[float] = None) -> int:
    """Settle what finished, then start what each active handler may start now; how many were sent."""
    now = _now() if now is None else now
    started = 0
    for sub in subs:
        if budget - started <= 0:
            break
        if (known.get(sub.id) or {}).get("paused"):
            continue
        in_flight = _settle(redis, tenant_id, sub, now)
        while in_flight < sub.concurrency and budget - started > 0:
            batch = _take_retry(redis, tenant_id, sub, now)
            if batch is not None:
                if not _invoke_rate_allows(redis, tenant_id, sub, now):
                    redis.zadd(keys.retry_key(tenant_id, sub.id), {_dumps(batch): now})
                    break
            else:
                projects = _waiting_projects(redis, tenant_id, sub)
                if not projects:
                    break
                if not _invoke_rate_allows(redis, tenant_id, sub, now):
                    _held(redis, tenant_id, sub.id, HELD_INVOKE_RATE, now)
                    break
                taken = _take_next(redis, tenant_id, sub, projects, now)
                if taken is None:
                    redis.decr(keys.rate_key(tenant_id, "invoke", sub.id, _minute(now)))
                    break
                project, events = taken
                batch = {"batch_id": uuid.uuid4().hex, "events": events, "attempt": 1, "project_id": project}
            if not _start(redis, tenant_id, sub, batch, send, now):
                # Not sent (its seat is waking, or the send failed): give the
                # invocation back and leave this handler until the next pass.
                redis.decr(keys.rate_key(tenant_id, "invoke", sub.id, _minute(now)))
                break
            in_flight += 1
            started += 1
    return started


# --- removed handlers ---


def removed_grace_seconds() -> float:
    """How long a removed handler's delivery state stays: a batch sent before the removal reaches its deadline."""
    return float(keys.handler_timeout_seconds() + LOST_SLACK_SECONDS)


def _batch_events(raw: Any) -> int:
    batch = _loads(raw) or {}
    return len(batch.get("events") or [])


def _queue_keys(redis: Any, tenant_id: str, handler_id: str) -> List[str]:
    """The handler's project queues, its project list and its turn marker."""
    return ([keys.queue_key(tenant_id, handler_id, project) for project in queued_projects(redis, tenant_id, handler_id)]
            + [keys.projects_key(tenant_id, handler_id), keys.turn_key(tenant_id, handler_id)])


def _drop_delivery_state(redis: Any, tenant_id: str, handler_id: str) -> int:
    """Delete the handler's queues, retry set, batches in flight and seen entries; how many events they held."""
    queues = _queue_keys(redis, tenant_id, handler_id)
    retry, inflight = keys.retry_key(tenant_id, handler_id), keys.inflight_key(tenant_id, handler_id)
    events = sum(int(redis.llen(queue) or 0) for queue in queues[:-2])
    events += sum(_batch_events(raw) for raw in redis.zrange(retry, 0, -1) or [])
    events += sum(_batch_events(raw) for raw in (redis.hgetall(inflight) or {}).values())
    redis.delete(*queues, retry, inflight, keys.seen_key(tenant_id, handler_id))
    return events


def _forget_removed(redis: Any, tenant_id: str, handler_id: str) -> int:
    """Delete what a removed handler kept (counters, dead letter, control); how many dead batches went."""
    from motet.core.records import change_log

    batch_ids = [redis_text(b) for b in (redis.hkeys(keys.dead_key(tenant_id, handler_id)) or [])]
    queues = _queue_keys(redis, tenant_id, handler_id)
    pipe = redis.pipeline()
    for batch_id in batch_ids:
        change_log.delete(pipe, tenant_id, keys.dead_logical(handler_id), family=keys.CHANGE_FAMILY,
                          member=batch_id, kind=change_log.KIND_FIELD)
    pipe.delete(keys.dead_key(tenant_id, handler_id), keys.stats_key(tenant_id, handler_id), *queues,
                keys.retry_key(tenant_id, handler_id), keys.inflight_key(tenant_id, handler_id))
    pipe.execute()
    forget_control(redis, tenant_id, handler_id)
    return len(batch_ids)


def sweep_removed(redis: Any, tenant_id: str, current: List[str], known: Dict[str, Dict[str, Any]],
                  now: Optional[float] = None) -> Dict[str, int]:
    """Clean up after the handlers in ``known`` (the tenant's controls) that are not in ``current``.

    The first pass that misses a handler marks it removed and leaves its
    state alone, so a batch already sent can finish and a registry read that
    briefly missed it costs only a control write. Past ``removed_grace_seconds`` its
    queue, retry set and batches in flight are deleted (their events counted
    as ``dropped_removed``). Past ``MOTET_EVENT_REMOVED_RETENTION_DAYS`` its
    counters, dead letter and control are deleted too.
    """
    now = _now() if now is None else now
    counts = {"removed": 0, "dropped": 0, "forgotten": 0}
    present = set(current)
    grace = removed_grace_seconds()
    retention = max(keys.removed_retention_days() * 86_400, grace)
    for handler_id, control in list(known.items()):
        if handler_id in present:
            continue
        removed_at = float(control.get("removed_at") or 0)
        if not removed_at:
            known[handler_id] = mark_removed(redis, tenant_id, handler_id, control, now=now)
            counts["removed"] += 1
            logger.info("event_handler_removed", tenant_id=tenant_id, handler_id=handler_id,
                        keep_days=keys.removed_retention_days())
            continue
        if now - removed_at >= retention:
            dead = _forget_removed(redis, tenant_id, handler_id)
            known.pop(handler_id, None)
            counts["forgotten"] += 1
            logger.info("event_handler_forgotten", tenant_id=tenant_id, handler_id=handler_id,
                        removed_at=removed_at, dead_batches=dead)
            continue
        if not control.get("delivery_dropped_at") and now - removed_at >= grace:
            events = _drop_delivery_state(redis, tenant_id, handler_id)
            if events:
                _bump(redis, keys.stats_key(tenant_id, handler_id), "dropped_removed", events)
            known[handler_id] = mark_removed(redis, tenant_id, handler_id, control, now=now,
                                             delivery_dropped_at=now)
            counts["dropped"] += events
            logger.info("event_handler_delivery_state_dropped", tenant_id=tenant_id, handler_id=handler_id,
                        events=events, removed_at=removed_at)
    return counts


def _send(redis: Any, sub: InstalledHandler, batch: Dict[str, Any]) -> str:
    """Send one batch's ``core.event_handler_invoke`` without waiting: ``SENT``, or ``WAKING`` while its seat starts.

    The command runs as the handler's ``run_as`` principal with a fresh user
    grant (``mint_for``, as a schedule fire). When routing finds no worker
    for a released seat (``should_wake_for``), the seat's ensure goes to
    the platform's wake lane without waiting, once per tenant and bundle
    while ``{T}:handlers:waking:{seat}`` lives, and the batch waits.
    """
    from motet.core.commands.public_errors import CommandDispatchError
    from motet.core.security.user_grant_dispatch import mint_for
    from motet.core.workers.invoker_context import get_distributed_invoker
    from motet.core.workers.tenant_wake import request_wake, seat_to_wake, should_wake_for, wake_timeout_seconds

    command = _invoke_command(sub, batch)
    command.distributed_context.user_grant = None
    # A handler always runs as a service principal of its bundle: its grant says so.
    mint_for(command, run_as_bundle=sub.bundle_id)
    invoker = get_distributed_invoker()
    try:
        invoker.send(command)
        return SENT
    except CommandDispatchError as exc:
        if not should_wake_for(tenant_id=sub.tenant_id, target_worker_id=None, error=str(exc.detail),
                               command_type=str(command.get_command_type())):
            raise
    seat = seat_to_wake(command)
    if seat is None:
        raise RuntimeError(f"{command.get_command_type()} found no worker and no seat serves it on demand")
    marker = keys.waking_key(sub.tenant_id, seat.key())
    if redis.set(marker, str(int(_now())), nx=True, ex=wake_timeout_seconds()):
        try:
            request_wake(sub.tenant_id, send=invoker.send, seat=seat)
        except Exception:
            redis.delete(marker)
            raise
    return WAKING


# A tenant that owns no bundle registry has no handlers; its stream is emptied at most this often.
NO_INSTALLS_TRIM_SECONDS = 30.0
_no_installs_trimmed_at: Dict[str, float] = {}


def _pass_tenants(redis: Any) -> Tuple[List[str], List[str]]:
    """The tenants a pass visits, none whose Valkey sleeps (its events wait in its stream until it wakes).

    First every owner of a bundle registry but the platform (they may have
    handlers), then every other tenant in the index (they have none).
    """
    from motet.core.bundles.bundle_registry import registry_owners
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet.core.distributed.tenant_valkey_sleep import asleep_not_woken
    from motet.core.tenancy.tenant_projection import fleet_tenant_ids

    asleep = asleep_not_woken()
    skip = {PLATFORM_TENANT_ID, "motet", ""} | set(asleep)
    owners = sorted(t for t in registry_owners(redis) if t not in skip)
    others = sorted(t for t in fleet_tenant_ids(redis) if t not in skip and t not in set(owners))
    return owners, others


def trim_tenants_without_installs(redis: Any, tenant_ids: List[str], *, now: float) -> int:
    """Empty the event stream of each tenant that owns no bundle registry, at most every ``NO_INSTALLS_TRIM_SECONDS``.

    Nothing reads such a stream, and the Valkey sleep check counts an entry
    left in it as unfinished work. Returns how many streams were trimmed.
    """
    from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

    trimmed = 0
    for tenant_id in tenant_ids:
        if now - _no_installs_trimmed_at.get(tenant_id, 0.0) < NO_INSTALLS_TRIM_SECONDS:
            continue
        try:
            redis.xtrim(keys.stream_key(tenant_id), maxlen=0)
        except Exception as exc:
            if is_asleep_error(exc):
                continue  # it fell asleep after the asleep set was read: its stream waits for its wake
            logger.warning("event_stream_trim_failed", tenant_id=tenant_id, error=str(exc), error_type=type(exc).__name__)
            continue
        _no_installs_trimmed_at[tenant_id] = now
        trimmed += 1
    return trimmed


def match_once(*, redis: Any = None, tenants: Optional[List[str]] = None, consumer: str = "",
               send: Optional[Sender] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """One pass: match every tenant's new events, settle finished deliveries and send the ones that may start."""
    if redis is None:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        redis = get_portal_redis_client("handlers")
    if not consumer:
        from motet.core.workers.worker_utils import get_worker_id

        consumer = get_worker_id()
    if send is None:
        from motet.core.workers.invoker_context import set_worker_context
        from motet.core.workers.tasks import _create_worker_context

        set_worker_context(_create_worker_context())
        client = redis
        send = lambda sub, batch: _send(client, sub, batch)  # noqa: E731
    report: Dict[str, Any] = {"status": "success", "tenants": 0, "matched": 0, "dropped_depth": 0, "held": 0, "duplicates": 0,
                              "started": 0, "removed": 0, "failed": {}}
    budget = keys.deliveries_per_pass()
    others: List[str] = []
    if tenants is None:
        tenants, others = _pass_tenants(redis)
    for tenant_id in tenants:
        try:
            subs = tenant_handlers(redis, tenant_id)
            stamp = now if now is not None else _now()
            # Controls are read when the tenant has handlers or once had some.
            known = controls(redis, tenant_id) if subs or redis.hlen(keys.control_key(tenant_id)) else {}
            for sub in subs:
                ensure_control(redis, tenant_id, sub.id, known, now_ms=int(stamp * 1000))
            if known:
                report["removed"] += sweep_removed(redis, tenant_id, [s.id for s in subs], known, stamp)["removed"]
            if not subs:
                redis.xtrim(keys.stream_key(tenant_id), maxlen=0)
                continue
            report["tenants"] += 1
            counts = match_tenant(redis, tenant_id, subs, known, consumer=consumer, now=now)
            for name in ("matched", "dropped_depth", "held", "duplicates"):
                report[name] += counts[name]
            started = dispatch_tenant(redis, tenant_id, subs, known, budget=budget - report["started"],
                                      send=send, now=now)
            report["started"] += started
        except Exception as exc:
            from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

            if is_asleep_error(exc):
                # It fell asleep after the asleep set was read: its work waits for its wake.
                logger.info("event_match_tenant_asleep", tenant_id=tenant_id)
                continue
            logger.error("event_match_tenant_failed", tenant_id=tenant_id, error=str(exc), exc_info=True)
            report["failed"][tenant_id] = str(exc)[:200]
    if others:
        report["trimmed_without_installs"] = trim_tenants_without_installs(
            redis, others, now=now if now is not None else _now())
    if report["matched"] or report["started"] or report["failed"] or report["dropped_depth"] or report["removed"]:
        logger.info("event_match_pass", **{k: v for k, v in report.items() if k != "status"})
    return report


# --- delivery ---


def _stored_outcome(command_id: str, tenant_id: str, project_id: str) -> Optional[Dict[str, Any]]:
    """The try's stored outcome under the batch's project, or None when nothing is stored.

    ``RecordUnreadable`` when one is stored but does not open; an outage
    raises as itself.
    """
    if not command_id:
        return None
    from motet.core.distributed.redis_command_data_manager import get_redis_command_data_manager

    outcome = get_redis_command_data_manager().find_command_wait_outcome(
        command_id, tenant_id=tenant_id, project_id=project_id,
    )
    return outcome if isinstance(outcome, dict) else None


def _delivered(redis: Any, tenant_id: str, handler_id: str, batch: Dict[str, Any], now: float) -> None:
    redis.hdel(keys.inflight_key(tenant_id, handler_id), batch["batch_id"])
    stats = keys.stats_key(tenant_id, handler_id)
    pipe = redis.pipeline()
    pipe.hincrby(stats, "delivered", len(batch.get("events") or []))
    pipe.hincrby(stats, "invocations", 1)
    pipe.hset(stats, mapping={"last_delivery_at": now, "last_status": "delivered", "last_command_id":
                              str(batch.get("command_id") or "")})
    pipe.execute()


def _failed(redis: Any, tenant_id: str, handler_id: str, batch: Dict[str, Any], error: str, now: float) -> str:
    """Record a failed try: back on the retry set with backoff, or into the dead letter after the last try."""
    redis.hdel(keys.inflight_key(tenant_id, handler_id), batch["batch_id"])
    attempt = int(batch.get("attempt") or 1)
    stats = keys.stats_key(tenant_id, handler_id)
    redis.hincrby(stats, "failed_tries", 1)
    redis.hset(stats, mapping={"last_status": "failed", "last_error": str(error)[:500], "last_failure_at": now})
    if attempt < keys.attempts():
        due = now + keys.retry_delay(attempt)
        redis.zadd(keys.retry_key(tenant_id, handler_id), {_dumps({**_retry_entry(batch), "attempt": attempt + 1,
                                                                        "last_error": str(error)[:500]}): due})
        logger.warning("event_handler_delivery_failed", tenant_id=tenant_id, handler_id=handler_id,
                       batch_id=batch["batch_id"], attempt=attempt, retry_in=round(due - now, 1), error=str(error)[:300])
        return "retry"
    _dead_letter(redis, tenant_id, handler_id, batch, error, now)
    return "dead"


def _unreadable(redis: Any, tenant_id: str, handler_id: str, batch: Dict[str, Any], exc: RecordUnreadable,
                now: float) -> None:
    """A try that ran but whose outcome does not decrypt: into the dead letter now, never retried."""
    error = f"the try ran but its outcome could not be read ({PublicErrorCode.RECORD_UNREADABLE.value}): {exc.reason}"
    redis.hdel(keys.inflight_key(tenant_id, handler_id), batch["batch_id"])
    stats = keys.stats_key(tenant_id, handler_id)
    redis.hincrby(stats, "failed_tries", 1)
    redis.hset(stats, mapping={"last_status": "failed", "last_error": error[:500], "last_failure_at": now})
    _dead_letter(redis, tenant_id, handler_id, batch, error, now)


def _dead_letter(redis: Any, tenant_id: str, handler_id: str, batch: Dict[str, Any], error: str,
                 now: float) -> None:
    from motet.core.records import change_log

    entry = {"batch_id": batch["batch_id"], "project_id": batch_project(batch), "events": batch.get("events") or [],
             "attempts": int(batch.get("attempt") or 1), "error": str(error)[:2000], "at": now}
    value = _dumps(entry)
    logical = keys.dead_logical(handler_id)
    pipe = redis.pipeline()
    pipe.hset(keys.dead_key(tenant_id, handler_id), batch["batch_id"], value)
    change_log.put_field(pipe, tenant_id, logical, batch["batch_id"], value, family=keys.CHANGE_FAMILY)
    pipe.hincrby(keys.stats_key(tenant_id, handler_id), "dead", 1)
    pipe.execute()
    logger.error("event_handler_batch_dead_lettered", tenant_id=tenant_id, handler_id=handler_id,
                 batch_id=batch["batch_id"], project_id=entry["project_id"], attempts=entry["attempts"],
                 events=len(entry["events"]),
                 error=str(error)[:300])
    entries = dead_letters(redis, tenant_id, handler_id)
    cap = keys.dead_letter_max()
    for old in entries[: max(0, len(entries) - cap)]:
        _drop_dead(redis, tenant_id, handler_id, old["batch_id"])


def _drop_dead(redis: Any, tenant_id: str, handler_id: str, batch_id: str) -> None:
    from motet.core.records import change_log

    pipe = redis.pipeline()
    pipe.hdel(keys.dead_key(tenant_id, handler_id), batch_id)
    change_log.delete(pipe, tenant_id, keys.dead_logical(handler_id), family=keys.CHANGE_FAMILY,
                      member=batch_id, kind=change_log.KIND_FIELD)
    pipe.execute()


def dead_letters(redis: Any, tenant_id: str, handler_id: str) -> List[Dict[str, Any]]:
    """The handler's dead batches, oldest first."""
    out = []
    for _batch_id, raw in (redis.hgetall(keys.dead_key(tenant_id, handler_id)) or {}).items():
        entry = _loads(raw)
        if entry and entry.get("batch_id"):
            out.append(entry)
    return sorted(out, key=lambda e: float(e.get("at") or 0))


def replay(redis: Any, tenant_id: str, handler_id: str, batch_ids: Optional[List[str]] = None, *,
           by: str = "") -> int:
    """Put dead batches (all, or ``batch_ids``) back at the head of their project's queue for a fresh set of tries."""
    entries = [e for e in dead_letters(redis, tenant_id, handler_id)
               if not batch_ids or e["batch_id"] in set(batch_ids)]
    if not entries:
        return 0
    now = _now()
    by_project: Dict[str, List[Dict[str, Any]]] = {}
    for entry in entries:
        by_project.setdefault(batch_project(entry), []).extend(entry.get("events") or [])
    events = [event for project_events in by_project.values() for event in project_events]
    for project, project_events in by_project.items():
        queue = keys.queue_key(tenant_id, handler_id, project)
        for event in reversed(project_events):
            redis.lpush(queue, _dumps({"event": event, "queued_at": now, "replayed": True}))
        redis.sadd(keys.projects_key(tenant_id, handler_id), project)
    for entry in entries:
        _drop_dead(redis, tenant_id, handler_id, entry["batch_id"])
    redis.hincrby(keys.stats_key(tenant_id, handler_id), "replayed", len(entries))
    logger.info("event_handler_replayed", tenant_id=tenant_id, handler_id=handler_id, batches=len(entries),
                events=len(events), by=by)
    return len(entries)


def _invoke_command(sub: InstalledHandler, batch: Dict[str, Any]) -> Any:
    from motet.core.commands.builtin.event_handler import EventHandlerInvokeData, event_handler_invoke
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.core.commands.distributed import DistributedCommand
    from motet_sdk.event_matching import event_depth

    DistributedCommand._ensure_commands_registered()
    registration = command_type_registry.get(event_handler_invoke.__command_type__)
    if registration is None:
        raise RuntimeError(f"{event_handler_invoke.__command_type__} is not registered on this worker")
    events = list(batch.get("events") or [])
    data = EventHandlerInvokeData(
        bundle_id=sub.bundle_id, handler=sub.handler, handler_id=sub.id, batch_id=batch["batch_id"],
        attempt=int(batch.get("attempt") or 1), events=events, event_model=sub.event_model,
        depth=max([event_depth(e) for e in events] or [0]), schemas=sub.schemas,
    )
    return registration.implementation(
        data=data, command_id=batch["command_id"], task_id=str(uuid.uuid4()), tenant_id=sub.tenant_id,
        principal_id=sub.run_as, project_id=batch_project(batch), conversation_id="",
        timeout_seconds=keys.handler_timeout_seconds(),
    )


def _error_of(result: Dict[str, Any]) -> str:
    error = result.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("type") or error)
    inner = result.get("result")
    if isinstance(inner, dict) and inner.get("status") == "error":
        nested = inner.get("error")
        if isinstance(nested, dict):
            return str(nested.get("message") or nested)
        return str(nested or "the handler failed")
    return str(error or result.get("status") or "the handler failed")


def _succeeded(result: Dict[str, Any]) -> bool:
    if result.get("status") not in ("completed", "success"):
        return False
    inner = result.get("result")
    return not (isinstance(inner, dict) and inner.get("status") == "error")


__all__ = [
    "DEFAULT_PROJECT_ID",
    "HELD_INVOKE_RATE",
    "HELD_WAKING",
    "SENT",
    "WAKING",
    "batch_command_id",
    "batch_project",
    "dead_letters",
    "dispatch_tenant",
    "event_project",
    "in_turn",
    "match_once",
    "match_tenant",
    "queued_projects",
    "removed_grace_seconds",
    "replay",
    "sweep_removed",
]
