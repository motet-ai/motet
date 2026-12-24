"""
Motet - Tenant roster: the routing view each router reads

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    A router needs the workers a command may go to, and nothing else: the
    command's tenant's workers and the platform worker. The platform worker
    publishes those groups from the full roster, with the tenant routing
    trusts applied (``worker_tenancy.routing_tenants``: the seat registry's
    where it has a record): one hash per group, ``{tenant}:roster`` and
    ``motet:roster:_platform``. Each field is a worker id; each value the
    worker's registration (with the trusted tenant) and whether it is ready.

    Each group carries a version (``{tenant}:roster:ver``,
    ``motet:roster:ver:_platform``), bumped when
    what routing reads of the group changes (membership, state, readiness,
    serves, implements, tenant, concurrency) and when the group empties. Load figures refresh without a bump. A router checks the
    versions of its groups on every route (one MGET) and re-reads only a
    group whose version moved, or whose copy is older than
    ``MOTET_ROSTER_MAX_AGE_SECONDS`` (5, for load).

    A fleet process that changes the roster (registers, removes or changes
    the state of a worker) bumps ``motet:roster:changes``. The publisher
    checks it every ``MOTET_ROSTER_POLL_SECONDS`` (0.1) and publishes at
    once when it moved, at most every 0.25 s; otherwise every
    ``MOTET_TENANT_ROSTER_PUBLISH_SECONDS`` (5). Seats never write the
    counter: what they change about themselves reaches their rows through
    the platform's own paths (a wake publishes once the seat is ready) or
    the periodic publish. A change to one tenant's seats (a start, a
    release, a roll) publishes that tenant's group and its copy of the
    platform group alone (``publish_tenant_roster``), from that tenant's
    workers and the platform's, so its cost does not grow with the fleet.

    A seat (a tenant or blank seat) reads others only from
    its tenant's group and the platform's; it reads its own row directly.
    A tenant's seat reads the platform group from its tenant's copy
    (``{tenant}:roster:platform`` and ``{tenant}:roster:platform:ver``),
    which the publisher writes with the tenant's group, so every key a
    seat reads is its tenant's.
    A fleet process reads the command's tenant's group and the platform's;
    until a publisher has published it reads the full roster.

Dependencies:
    - motet.core.distributed.worker_readiness: the full roster (platform side)
    - motet.core.distributed.worker_tenancy: trusted tenants
    - motet.core.distributed.seats: minted-seat stamps and fresh host observations (dead seats left out)
    - motet.core.distributed.redis_manager: sync client and the publish lock
    - motet.core.workers.concurrency_primitives: WorkerLock, worker_sleep

Usage:
    from motet.core.distributed.tenant_roster import RosterReader, publish_rosters
    publish_rosters()                             # platform, on change and periodically
    publish_tenant_roster("acme")                 # platform, after a change to acme's seats
    reader = RosterReader()
    workers, ready = reader.read(["acme", "_platform"], redis_client)   # cached per group version

Notes:
    - Groups: a worker's trusted tenant (``worker_tenancy.apply_trusted_identity``:
      the seat registry's where one exists); ``_platform`` for the platform
      worker. Workers whose roster disagrees with the registry, blank
      workers and rows with no assignment are in no group; a command pinned
      to one reads that worker's row directly.
    - Each group's hash is replaced whole (written to a temporary key,
      then RENAME) with a 60 s TTL, and a group with no workers left is
      deleted with its platform-group copy. One pipeline holds one plane's
      keys: the fleet groups, or one tenant's group and copy; the set
      ``motet:roster:index`` (written apart) lists the published groups and
      ``motet:roster:published_at`` (60 s TTL) says a publisher is running.
    - A seat never falls back to the fleet roster: until the platform has
      published (or when it stops, after the 60 s TTL) the seat sees no
      other workers and logs ``tenant_roster_empty``.
    - A worker's heavy ``tools`` list is left out; routing uses counts.
    - A minted seat the latest fresh host observation does not list (it
      died without retiring) is left out (``is_ghost_row``). This is what
      keeps routing off a dead seat: the router itself reads no host
      observation. The full roster a fleet process reads before a publish,
      and a pinned target's live row, are not filtered; a waiting caller
      pulls back a command sent to a dead seat
      (``command_reclaim.target_unroutable``) and the reconcile removes the
      row.
"""

from __future__ import annotations

import hashlib
import json
import time
from functools import partial
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

import structlog
from motet.core.distributed.tenant_keys import decode_redis_text as _text, normalize_tenant_id, scoped_lock_key, tenant_key
from motet.core.utils.env import env_float

logger = structlog.get_logger(__name__)

ROSTER_PREFIX = "motet:roster:"
ROSTER_INDEX = "motet:roster:index"
VERSION_PREFIX = "motet:roster:ver:"
CHANGES_KEY = "motet:roster:changes"
PUBLISHED_AT_KEY = "motet:roster:published_at"
PLATFORM_GROUP = "_platform"
ROSTER_TTL_SECONDS = 60
MIN_CHANGE_GAP_SECONDS = 0.25
_DROPPED_FIELDS = ("tools",)
_FINGERPRINT_FIELD = "_fingerprint"
# What routing reads of a row, besides membership and readiness. Load
# figures (active commands, heartbeat) are left out: they refresh by age.
_ROUTING_FIELDS = (
    "state", "warmup_completed", "serves", "implements", "assigned_tenant_id", "pool_type",
    "max_concurrency",
)



def observed_running_ids_of(rows: List[Dict[str, Any]]) -> Optional[Set[str]]:
    """Seat ids the hosts report running, when any row is a minted seat's; None when unknown.

    Reads the seat registry's fresh host observations (``observed_running_ids``):
    a fleet process's read, never a seat's.
    """
    try:
        from motet.core.distributed.seats.tenant import _is_minted_seat_stamp

        if not any(_is_minted_seat_stamp(r.get("lifecycle_backend")) for r in rows):
            return None
        from motet.core.distributed.seats.registry import get_seat_registry

        return get_seat_registry().observed_running_ids()
    except Exception as exc:
        logger.warning("roster_observed_running_unknown", error=str(exc), error_type=type(exc).__name__)
        return None  # cannot tell: keep trusting the roster


def is_ghost_row(row: Dict[str, Any], running: Optional[Set[str]]) -> bool:
    """A minted seat's row that no fresh host observation lists: the seat is gone (an agent restart, a recut)."""
    if running is None:
        return False
    from motet.core.distributed.seats.tenant import _is_minted_seat_stamp

    return _is_minted_seat_stamp(row.get("lifecycle_backend")) and str(row.get("worker_id") or "") not in running

def _is_fleet_group(group: str) -> bool:
    return group == PLATFORM_GROUP


def roster_key(group: str, *, copy_in: Optional[str] = None) -> str:
    """A group's roster: ``{tenant}:roster`` for a tenant, ``motet:roster:_platform`` for the platform.

    ``copy_in`` names the tenant whose copy of the platform group is meant
    (``{tenant}:roster:platform``): what that tenant's seats read.
    """
    if group == PLATFORM_GROUP and copy_in:
        return tenant_key(copy_in, "roster:platform")
    return f"{ROSTER_PREFIX}{group}" if _is_fleet_group(group) else tenant_key(group, "roster")


def version_key(group: str, *, copy_in: Optional[str] = None) -> str:
    """A group's version: ``{tenant}:roster:ver``, ``motet:roster:ver:_platform``, or a copy's."""
    if group == PLATFORM_GROUP and copy_in:
        return tenant_key(copy_in, "roster:platform:ver")
    return f"{VERSION_PREFIX}{group}" if _is_fleet_group(group) else tenant_key(group, "roster:ver")


def max_age_seconds() -> float:
    return max(0.5, env_float("MOTET_ROSTER_MAX_AGE_SECONDS", 5.0))


def poll_seconds() -> float:
    return max(0.05, env_float("MOTET_ROSTER_POLL_SECONDS", 0.1))


def routing_groups(tenant_id: Optional[str]) -> List[str]:
    """The groups a fleet router reads for a command of ``tenant_id``."""
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    tenant = normalize_tenant_id(tenant_id)
    if not tenant or is_platform_tenant_id(tenant):
        return [PLATFORM_GROUP]
    return [tenant, PLATFORM_GROUP]


def mark_roster_changed(redis_client: Any) -> None:
    """Tell the publisher the roster changed (a fleet process's write); never raises."""
    try:
        redis_client.incr(CHANGES_KEY)
    except Exception as exc:
        logger.warning("tenant_roster_change_mark_failed", error=str(exc))


def publish_interval_seconds() -> float:
    return max(1.0, env_float("MOTET_TENANT_ROSTER_PUBLISH_SECONDS", 5.0))


def _group_for(trusted: Optional[str]) -> Optional[str]:
    from motet.core.distributed.worker_tenancy import MISMATCH

    if trusted in (None, "", "unassigned", MISMATCH):
        return None
    if trusted == "platform":
        return PLATFORM_GROUP
    return trusted


def _fingerprint(fields: Dict[str, str]) -> str:
    """What routing reads of a group, hashed: the version moves when this does."""
    rows = []
    for worker_id in sorted(fields):
        data = json.loads(fields[worker_id])
        rows.append([worker_id, bool(data.get("_ready"))] + [data.get(name) for name in _ROUTING_FIELDS])
    return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()[:16]


def build_rosters(readiness: Any = None, *, tenant_id: Optional[str] = None,
                  unread: Optional[Set[str]] = None) -> Dict[str, Dict[str, str]]:
    """group -> {worker_id: json}, from the full roster with the platform's records applied.

    With ``tenant_id``, only that tenant's group and the platform's, built
    from that tenant's workers and the platform's
    (``get_tenant_workers``): the same rows a full build gives those two
    groups, without listing the rest of the fleet.

    ``unread`` is given the tenants a full build could not read (their
    Valkeys do not answer): they have no group here and may still run
    workers.
    """
    from motet.core.distributed.worker_readiness import get_readiness_service
    from motet.core.distributed.worker_tenancy import apply_trusted_identity

    readiness = readiness or get_readiness_service()
    tenant_id = normalize_tenant_id(tenant_id) or None
    unread = set() if unread is None else unread
    if tenant_id:
        workers = readiness.get_tenant_workers(tenant_id)
        ready: Set[str] = set(readiness.get_tenant_ready_workers(tenant_id))
    else:
        workers = readiness.get_all_workers(unread=unread)
        ready = set(readiness.get_ready_workers(unread=unread))
    rows = []
    for worker_id, info in workers.items():
        data = info.to_dict()
        for name in _DROPPED_FIELDS:
            data.pop(name, None)
        data["worker_id"] = worker_id
        rows.append(data)
    apply_trusted_identity(rows)
    # A dead minted seat is left out here, the one place routing is kept off it:
    # a seat cannot read the host observations, and a router does not read them per route.
    running = observed_running_ids_of(rows)
    rows = [row for row in rows if not is_ghost_row(row, running)]
    groups: Dict[str, Dict[str, str]] = {}
    for data in rows:
        group = _group_for(data.get("assigned_tenant_id"))
        if group is None or group in unread:
            continue  # read in one listing and not the other: its workers would be published as not ready
        if tenant_id and group not in (tenant_id, PLATFORM_GROUP):
            # Not this tenant's: its own scope was not listed, so its group here would be a part of it.
            continue
        data["_ready"] = data["worker_id"] in ready
        groups.setdefault(group, {})[data["worker_id"]] = json.dumps(data, default=str)
    return groups


# One roster hash to write: its key, its version key, its rows and their fingerprint.
_RosterWrite = Tuple[str, str, Dict[str, str], str]


def _write_rosters(redis_client: Any, writes: List[_RosterWrite], now: str) -> None:
    """Replace each hash whole (temporary key, RENAME, TTL) and bump its version when what routing reads moved.

    ``writes`` are one plane's keys (the fleet groups, or one tenant's group
    and its copy of the platform group), so no pipeline spans planes.
    """
    read = redis_client.pipeline(transaction=False)
    for key, _ver, _fields, _fp in writes:
        read.hget(key, _FINGERPRINT_FIELD)
    previous = [_text(raw) for raw in read.execute()]
    for (key, ver, fields, fingerprint), before in zip(writes, previous):
        tmp = f"{key}:tmp"
        pipe = redis_client.pipeline(transaction=True)
        pipe.delete(tmp)
        pipe.hset(tmp, mapping={**fields, "_updated_at": now, _FINGERPRINT_FIELD: fingerprint})
        pipe.rename(tmp, key)
        # A publisher that stops leaves no stale roster behind.
        pipe.expire(key, ROSTER_TTL_SECONDS)
        if before != fingerprint:
            pipe.incr(ver)
        pipe.execute()


def _drop_rosters(redis_client: Any, keys: List[Tuple[str, str]]) -> None:
    """Delete one plane's roster hashes and bump their versions."""
    pipe = redis_client.pipeline(transaction=True)
    for key, ver in keys:
        pipe.delete(key)
        pipe.incr(ver)
    pipe.execute()


def _tenant_writes(tenant: str, rows: Dict[str, str], platform_rows: Dict[str, str], platform_fp: str,
                   ) -> List[_RosterWrite]:
    """A tenant's two hashes: its group, and its copy of the platform group (what its seats read)."""
    return [
        (roster_key(tenant), version_key(tenant), rows, _fingerprint(rows)),
        (roster_key(PLATFORM_GROUP, copy_in=tenant), version_key(PLATFORM_GROUP, copy_in=tenant),
         platform_rows, platform_fp),
    ]


def _tenant_keys(group: str) -> List[Tuple[str, str]]:
    """The (hash, version) keys a group's roster is: a tenant's also has its copy of the platform group."""
    keys = [(roster_key(group), version_key(group))]
    if not _is_fleet_group(group):
        keys.append((roster_key(PLATFORM_GROUP, copy_in=group), version_key(PLATFORM_GROUP, copy_in=group)))
    return keys


def _drop_group(redis_client: Any, group: str) -> None:
    """Delete a group that has no worker left and take it out of the index (left listed when its Valkey sleeps)."""
    if _unless_passed_over(group, partial(_drop_rosters, redis_client, _tenant_keys(group))):
        redis_client.srem(ROSTER_INDEX, group)


def _unless_passed_over(group: str, write: Callable[[], Any]) -> bool:
    """Run one tenant group's write; False when its Valkey is going to sleep or does not answer (a later pass
    writes it)."""
    from motet.core.distributed.tenant_valkey_sleep import skipped_tenant

    try:
        write()
        return True
    except Exception as exc:
        if not skipped_tenant(exc, what="tenant_roster", tenant_id=group):
            raise
        return False


def publish_rosters(redis_client: Any = None, readiness: Any = None) -> Dict[str, int]:
    """Replace every group's roster hash and bump the versions that changed; group -> worker count.

    Each tenant's group is written with its copy of the platform group, the
    one that tenant's seats read; the fleet groups and the index are the
    platform's, written apart. A tenant whose Valkey does not answer is
    left out (``unread``): the others are published, and what it had
    published stands until it expires or the tenant is read again.
    """
    if redis_client is None:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        redis_client = get_sync_redis_client("tenant_roster")
    unread: Set[str] = set()
    groups = build_rosters(readiness, unread=unread)
    platform_rows = groups.get(PLATFORM_GROUP, {})
    platform_fp = _fingerprint(platform_rows)
    now = str(time.time())
    fleet = [g for g in groups if _is_fleet_group(g)]
    if fleet:
        _write_rosters(redis_client, [(roster_key(g), version_key(g), groups[g], _fingerprint(groups[g]))
                                      for g in fleet], now)
    for tenant in (g for g in groups if not _is_fleet_group(g)):
        _unless_passed_over(tenant, partial(_write_rosters, redis_client,
                                            _tenant_writes(tenant, groups[tenant], platform_rows, platform_fp), now))
    if groups:
        redis_client.sadd(ROSTER_INDEX, *groups)
    published = {_text(m) for m in redis_client.smembers(ROSTER_INDEX)}
    for group in published - set(groups) - unread:
        _drop_group(redis_client, group)
    redis_client.set(PUBLISHED_AT_KEY, now, ex=ROSTER_TTL_SECONDS)
    return {group: len(fields) for group, fields in groups.items()}


def publish_tenant_roster(tenant_id: str, redis_client: Any = None, readiness: Any = None) -> int:
    """Replace one tenant's roster hash and its copy of the platform group; the tenant's worker count.

    What ``publish_rosters`` does for that tenant, from that tenant's
    workers and the platform's alone: a change to one tenant's seats (a
    start, a release, a roll) publishes with this, so a burst of them does
    not list and rewrite the whole fleet once for each. A tenant with no
    worker left has its published roster deleted, as the full publish
    deletes it. Other tenants' groups, the fleet groups and the
    publisher's mark are left to the publisher.
    """
    tenant = normalize_tenant_id(tenant_id)
    group = _group_for(tenant)
    if group is None or _is_fleet_group(group):
        # The platform's own group, or no tenant: nothing narrower than the fleet to publish.
        return sum(publish_rosters(redis_client, readiness).values())
    groups = build_rosters(readiness, tenant_id=tenant)
    rows = groups.get(tenant, {})
    if redis_client is None:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        redis_client = get_sync_redis_client("tenant_roster")
    if not rows:
        if redis_client.sismember(ROSTER_INDEX, tenant):
            _drop_group(redis_client, tenant)
        return 0
    platform_rows = groups.get(PLATFORM_GROUP, {})
    writes = _tenant_writes(tenant, rows, platform_rows, _fingerprint(platform_rows))
    if _unless_passed_over(tenant, partial(_write_rosters, redis_client, writes, str(time.time()))):
        redis_client.sadd(ROSTER_INDEX, tenant)
    return len(rows)


def publish_now(reason: str, *, tenant_id: Optional[str] = None) -> None:
    """Publish from a fleet process that just woke or released seats, so the next route sees it; never raises.

    A seat retires and registers its own rows, which do not signal the
    publisher; the platform driving the change publishes instead. With
    ``tenant_id`` (a change to that tenant's seats) only that tenant's
    roster is published (``publish_tenant_roster``).
    """
    from motet.core.workers.worker_assignment import serves_whole_fleet

    if not serves_whole_fleet():
        return
    try:
        if tenant_id:
            publish_tenant_roster(tenant_id)
        else:
            publish_rosters()
    except Exception as exc:
        logger.warning("tenant_roster_publish_now_failed", reason=reason, tenant_id=tenant_id, error=str(exc),
                       exc_info=True)


def _read_group(group: str, redis_client: Any, copy_in: Optional[str]) -> Tuple[Dict[str, Any], Set[str]]:
    from motet.core.distributed.worker_readiness import WorkerInfo, WorkerState

    workers: Dict[str, Any] = {}
    ready: Set[str] = set()
    for raw_id, raw in (redis_client.hgetall(roster_key(group, copy_in=copy_in)) or {}).items():
        worker_id = _text(raw_id)
        if worker_id.startswith("_"):
            continue
        try:
            data = json.loads(raw)
            is_ready = bool(data.pop("_ready", False))
            if isinstance(data.get("state"), str):
                data["state"] = WorkerState(data["state"])
            workers[worker_id] = WorkerInfo.from_dict(data)
        except Exception as exc:
            logger.warning("tenant_roster_entry_unreadable", group=group, worker_id=worker_id, error=str(exc))
            continue
        if is_ready:
            ready.add(worker_id)
    return workers, ready


class RosterReader:
    """Group copies, re-read when a group's version moves or its copy passes the max age."""

    def __init__(self) -> None:
        from motet.core.workers.concurrency_primitives import WorkerLock

        self._lock = WorkerLock()
        # group -> (version, read at, workers, ready)
        self._groups: Dict[str, Tuple[str, float, Dict[str, Any], Set[str]]] = {}

    def clear(self) -> None:
        with self._lock:
            self._groups.clear()

    def group_of(self, worker_id: str) -> Optional[str]:
        """The group a held copy lists ``worker_id`` in, None when no held copy does (no read)."""
        with self._lock:
            for group, (_version, _at, workers, _ready) in self._groups.items():
                if worker_id in workers:
                    return group
        return None

    def read(
        self, groups: Iterable[str], redis_client: Any, *, need_publisher: bool = False,
        copy_in: Optional[str] = None,
    ) -> Optional[Tuple[Dict[str, Any], Set[str]]]:
        """(workers, ready) across ``groups``; None when ``need_publisher`` and none has published.

        ``copy_in`` (a seat's tenant) reads the platform group from that
        tenant's copy, so every key the seat reads is its tenant's.
        """
        names = list(dict.fromkeys(groups))
        keys = [version_key(group, copy_in=copy_in) for group in names] + ([PUBLISHED_AT_KEY] if need_publisher else [])
        from motet.core.distributed.plane_router import pipelined_by_valkey

        # The tenant's group and the platform's are on different planes: a read per Valkey.
        values = [_text(raw) for raw in pipelined_by_valkey(redis_client, keys, lambda pipe, key: pipe.get(key))]
        if need_publisher and not values.pop():
            return None
        now = time.monotonic()
        max_age = max_age_seconds()
        workers: Dict[str, Any] = {}
        ready: Set[str] = set()
        for group, version in zip(names, values):
            with self._lock:
                cached = self._groups.get(group)
            if cached is None or cached[0] != version or now - cached[1] >= max_age:
                group_workers, group_ready = _read_group(group, redis_client, copy_in)
                cached = (version, now, group_workers, group_ready)
                with self._lock:
                    self._groups[group] = cached
            workers.update(cached[2])
            ready |= cached[3]
        return workers, ready



def _publish_once(interval: float) -> None:
    """One publish under the publisher lock. It is not tenant work, so it wakes no sleeping tenant Valkey:
    a tenant whose Valkey sleeps runs no seat and has no roster to build."""
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync

    lock = None
    try:
        # One publisher at a time across fleet workers.
        lock = acquire_distributed_lock_sync("tenant_roster", scoped_lock_key(None, "roster:publish"), ttl_seconds=int(interval * 3))
        if lock:
            publish_rosters()
    except Exception as exc:
        logger.error("tenant_roster_publish_failed", error=str(exc), exc_info=True)
    finally:
        if lock:
            try:
                lock.release_sync()
            except Exception as exc:
                logger.warning("tenant_roster_publish_lock_release_failed", error=str(exc))


def run_publisher(stop_event: Any) -> None:
    """Publish when the roster changes, else every interval, until ``stop_event`` is set."""
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.workers.concurrency_primitives import worker_sleep

    interval = publish_interval_seconds()
    poll = poll_seconds()
    logger.info("tenant_roster_publisher_started", interval_seconds=interval, poll_seconds=poll)
    seen: Optional[str] = None
    last = 0.0
    while not stop_event.is_set():
        try:
            changes = _text(get_sync_redis_client("tenant_roster").get(CHANGES_KEY))
        except Exception as exc:
            logger.warning("tenant_roster_change_read_failed", error=str(exc))
            changes = seen
        now = time.monotonic()
        changed = changes != seen and now - last >= MIN_CHANGE_GAP_SECONDS
        if changed or now - last >= interval:
            seen = changes
            last = now
            _publish_once(interval)
        worker_sleep(poll)


__all__ = [
    "CHANGES_KEY", "PLATFORM_GROUP", "PUBLISHED_AT_KEY", "ROSTER_INDEX", "ROSTER_PREFIX",
    "RosterReader", "build_rosters", "mark_roster_changed", "publish_rosters", "publish_tenant_roster", "roster_key",
    "publish_now", "routing_groups", "run_publisher", "version_key",
]
