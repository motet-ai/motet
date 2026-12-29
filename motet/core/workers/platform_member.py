"""
Motet - Platform Members

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    Every platform member serves at once. Each has its own worker id and
    consumer name, and its own member lease (``lock:platform:member:<member>``,
    a few seconds' TTL) that it takes at boot and renews on its own thread,
    so a busy event loop cannot lose it. A member reads its streams only
    while the lease is good for longer than the read can block plus a safety
    margin, measured from when the last successful renew was sent; one that
    cannot renew in time stops reading and exits at once (Taskiq's process
    manager starts it again, as a new member). A member whose lease key is
    gone is lost; one whose key exists is live.

    At boot, before it reads, a member fails and acknowledges what its own
    consumer had been delivered in an earlier life ("platform member lost"),
    so no caller waits those out. Every few seconds each member sweeps the
    members that are lost: what is left on a lost member's own stream is
    failed (no one reads it again), the locks it held are dropped (seat
    locks, change-log rebuild and stored-data migration leases, periodic
    jobs' locks: ``member_lock_patterns``; a lock taken on a platform member
    carries the member's token, ``member_lock_holder``, prefix
    ``platform/member/``), and its row goes. The
    entries it held on the role's lane streams and the shared queues are
    reclaimed by the live members' listen loops, and run again or failed by
    the reclaim policy (``platform_lanes.reclaimed_disposition``): on the
    role's streams the sweep ages them past the reclaim idle, so they are
    taken on the next pass; on the shared queues once idle.
    A live member's entries and locks are never touched.

    Each member publishes a status row every two seconds
    (``motet:platform:members``) from its event loop, so a stuck loop shows
    as a stale heartbeat, with its lanes' in-flight and peak counts, the
    loop's worst lag, its resident memory and its platform command check
    (``commands_ok``, ``missing_commands``, ``registry_size``, ``boot_id``;
    ``platform_commands``). A fresh member missing a platform command makes
    the status ``degraded``.

Dependencies:
    - motet.core.distributed.redis_manager: DistributedLock (acquire, atomic renew, release)
    - motet.core.distributed.command_reclaim: fail what a lost member left
    - motet.core.workers.concurrency_primitives: the renew thread
    - motet.core.workers.loop_watchdog: the loop lag window
    - motet.core.workers.platform_commands: the platform command check on each status row

Usage:
    from motet.core.workers.platform_member import PlatformMember

    member = PlatformMember(worker_id, consumer=consumer_name)
    member.join()                          # take the member lease
    member.start_renewing()
    member.sweep(streams, at_boot=True)    # before the first read
    block_ms = member.read_block_ms(2000)  # before each stream read
    member.release()                       # graceful shutdown

    # In a platform container: is this container's member ready?
    # Exits 0 and prints ``PLATFORM_MEMBER_READY <member>``, else 1 and why.
    python -m motet.core.workers.platform_member

Notes:
    - A member is ready once its own status row is fresh and reports every
      platform command (``commands_ok``). The row is written from the
      member's event loop, under the container's host name.
    - ``MOTET_PLATFORM_LEASE_TTL_SECONDS`` (default 6) sets the lease; it is
      renewed every quarter of it, and reads stop 1.5 s before it could lapse.
    - Lease loss exits with code 75 (``LEASE_LOST_EXIT_CODE``).
    - A member that dies costs the commands it held: within a sweep of its
      lease lapsing its locks are dropped and its role entries aged, and the
      next reclaim pass runs or fails them (about 12 s after the loss).
    - The status row of a member that stopped writing ages out of
      ``platform_status`` after a minute.
    - ``platform_streams`` reports, per role stream, the entries no member
      has read yet (``lag``) and those delivered and not acknowledged
      (``pending``), from the stream's consumer groups (Manage's platform
      card).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

import structlog

from motet.core.distributed.tenant_keys import scoped_lock_key
from motet.core.workers.concurrency_primitives import WorkerEvent, WorkerThread
from motet.core.utils.env import env_int
from motet.core.utils.redis_decode import decode_bytes, redis_text

logger = structlog.get_logger(__name__)

MEMBERS_KEY = "motet:platform:members"
# Each member's own lease: a member reads only while it holds one, so a
# member whose key is gone is lost (never a guess from a heartbeat's age).
MEMBER_LEASE_PREFIX = scoped_lock_key(None, "member:")
# A periodic job's lock (``schedule_tasks.platform_job``).
JOB_LOCK_PREFIX = scoped_lock_key(None, "job:")
LOCK_CLIENT_ID = "platform_member"
LEASE_LOST_EXIT_CODE = 75
# Starts the line ``main`` prints for a ready member; a restart waits for it.
READY_MARKER = "PLATFORM_MEMBER_READY"
DEFAULT_LEASE_TTL_S = 6
SAFETY_S = 1.5
STATUS_EVERY_S = 2.0
SWEEP_EVERY_S = 5.0
MEMBER_ROW_MAX_AGE_S = 60.0
STALE_HEARTBEAT_S = 15.0
LOST_MEMBER_DETAIL = "platform member {worker_id} was lost before the command finished"
# Every member's token starts with it, whatever its worker id.
TOKEN_PREFIX = "platform/member/"


def member_lock_patterns() -> Tuple[str, ...]:
    """The locks a lost member's sweep drops: a tenant's seat lock, an MCP server or workspace seat's own lock, a
    change-log rebuild lease, a tenant's migration lease and a periodic job's lock."""
    from motet.core.data_migrations.catch_up import MIGRATE_LOCK_PREFIX
    from motet.core.distributed.seats.tenant import SEAT_ENSURE_LOCK_PREFIX, SEAT_LOCK_PREFIX
    from motet.core.records.rebuild import REBUILD_LOCK_PREFIX

    return tuple(f"{prefix}*" for prefix in (SEAT_ENSURE_LOCK_PREFIX, SEAT_LOCK_PREFIX, REBUILD_LOCK_PREFIX,
                                             MIGRATE_LOCK_PREFIX, JOB_LOCK_PREFIX))


def lease_ttl_seconds() -> int:
    return max(3, env_int("MOTET_PLATFORM_LEASE_TTL_SECONDS", DEFAULT_LEASE_TTL_S))


def member_name() -> str:
    """This process's name among the platform members: its host (container) name and a per-process suffix."""
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"


def _rss_mib() -> float:
    try:
        with open("/proc/self/statm", encoding="ascii") as handle:
            pages = int(handle.read().split()[1])
        return round(pages * os.sysconf("SC_PAGE_SIZE") / 1024**2, 1)
    except (OSError, ValueError, IndexError):
        import resource

        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)


def _sync_client() -> Any:
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client(LOCK_CLIENT_ID)


class PlatformMember:
    """One platform member's lease, sweep and status row (see the module notes)."""

    def __init__(
        self,
        worker_id: str,
        *,
        consumer: str = "",
        ttl_seconds: Optional[int] = None,
        member: Optional[str] = None,
        clock: Callable[[], float] = time.monotonic,
        exit_process: Callable[[int], Any] = os._exit,
    ) -> None:
        from motet.core.distributed.redis_manager import create_distributed_lock

        self.worker_id = worker_id
        # The broker's consumer name in the motet group (MOTET_WORKER_ID, not the
        # role-prefixed worker id): what a stream's pending list names.
        self.consumer = consumer or worker_id
        self.ttl = int(ttl_seconds or lease_ttl_seconds())
        self.member = member or member_name()
        self.token = f"{TOKEN_PREFIX}{self.member}"
        self._lock = create_distributed_lock(LOCK_CLIENT_ID, f"{MEMBER_LEASE_PREFIX}{self.member}", ttl_seconds=self.ttl)
        self._clock = clock
        self._exit = exit_process
        self._valid_until = 0.0
        self._stop = WorkerEvent()
        self._renewer: Optional[WorkerThread] = None
        self.joined_at: float = 0.0
        self.lost_reason: str = ""

    # --- the lease ---

    def join(self) -> None:
        """Take this member's lease (its name is unique to this process, so nobody else holds it)."""
        global _ACTIVE
        sent = self._clock()
        if not self._lock.acquire_sync(self.token):
            raise RuntimeError(f"platform member lease {MEMBER_LEASE_PREFIX}{self.member} is held by another process")
        self._valid_until = sent + self.ttl
        self.joined_at = time.time()
        _ACTIVE = self
        self._write_member()
        logger.info("platform_member_joined", worker_id=self.worker_id, member=self.member, consumer=self.consumer)

    def renew_once(self) -> bool:
        """One renew; True while the lease is ours. A lease that lapsed, or could not be renewed in time, ends the process."""
        sent = self._clock()
        try:
            renewed = self._lock.renew_sync()
        except Exception as exc:
            renewed = False
            logger.warning("platform_member_renew_error", error=str(exc))
        if renewed:
            self._valid_until = sent + self.ttl
            return True
        if self._read_ok():
            # Valkey answers and the lease is not ours: another member may already have swept this one.
            self.lose("the member lease lapsed before it was renewed")
            return False
        if self._clock() >= self._valid_until - SAFETY_S:
            self.lose("the member lease could not be renewed in time")
            return False
        return True

    def _read_ok(self) -> bool:
        """Valkey answers (a failed renew then means the lease is gone, not that Valkey is down)."""
        try:
            return bool(_sync_client().ping())
        except Exception:
            return False

    def read_block_ms(self, default_ms: int) -> int:
        """How long the next stream read may block; ends the process when the lease is no longer safe to read under."""
        remaining = self._valid_until - SAFETY_S - self._clock()
        if remaining <= 0.05:
            self.lose("the member lease is about to lapse unrenewed")
            return 0
        return max(1, int(min(float(default_ms), remaining * 1000.0)))

    def lose(self, reason: str) -> None:
        """Stop for good: this member's lease is gone, so others treat it as lost."""
        if self.lost_reason:
            return
        self.lost_reason = reason
        self._valid_until = 0.0
        self._stop.set()
        logger.error("platform_member_lease_lost", worker_id=self.worker_id, member=self.member, reason=reason,
                     exit_code=LEASE_LOST_EXIT_CODE)
        self._exit(LEASE_LOST_EXIT_CODE)

    def start_renewing(self) -> None:
        every = max(0.5, self.ttl / 4.0)

        def _run() -> None:
            while not self._stop.wait(every):
                self.renew_once()

        self._renewer = WorkerThread(target=_run, daemon=True)
        self._renewer.start()

    def release(self) -> None:
        """Graceful shutdown: let the lease go at once, so the others sweep this member without waiting it out."""
        self._stop.set()
        try:
            self._lock.release_sync()
        except Exception as exc:
            logger.warning("platform_member_release_failed", error=str(exc))
        self._drop_member_row()
        logger.info("platform_member_released", worker_id=self.worker_id, member=self.member)

    # --- what lost members left ---

    def sweep(self, streams: Optional[List[str]] = None, *, at_boot: bool = False) -> Dict[str, Any]:
        """Fail what lost members left on their own streams, drop their seat locks and rows; at boot, also this consumer's earlier life.

        At boot (before this member reads) every entry delivered to this
        member's consumer on ``streams`` is an earlier life's and is failed.
        A lost member's entries on the role's streams are aged past the
        reclaim idle, so the next reclaim pass (every few seconds) runs or
        fails them without waiting the idle out; on the shared queues, which
        other workers read too, they are left to the idle reclaim.
        """
        from motet.core.distributed.command_reclaim import age_delivered, fail_delivered_on_stream, fail_worker_commands
        from motet.core.workers.platform_lanes import role_streams

        rows = self._member_rows()
        live = self._live_members(rows)
        live_workers = {rows[m][0] for m in live} | {self.worker_id}
        lost = sorted(m for m in rows if m not in live)
        live_consumers = {rows[m][1] for m in live} | {self.consumer}
        aged = 0
        for consumer in dict.fromkeys(rows[m][1] for m in lost):
            if consumer not in live_consumers:
                aged += sum(age_delivered(stream, consumer) for stream in role_streams())
        failed: List[str] = []
        if at_boot:
            detail = LOST_MEMBER_DETAIL.format(worker_id=self.worker_id)
            for stream in streams or []:
                failed.extend(fail_delivered_on_stream(stream, consumer_name=self.consumer, detail=detail))
        for worker_id in dict.fromkeys(rows[m][0] for m in lost):
            if worker_id not in live_workers:
                failed.extend(fail_worker_commands(worker_id, reason=LOST_MEMBER_DETAIL).get("failed") or [])
        dropped = self._drop_lost_locks()
        self._forget_rows(lost)
        if failed or dropped or lost:
            logger.warning("platform_members_swept", worker_id=self.worker_id, member=self.member, at_boot=at_boot,
                           lost_members=lost, failed_commands=len(failed), dropped_locks=dropped,
                           aged_role_entries=aged, live_members=sorted(live))
        return {"failed": failed, "dropped_locks": dropped, "lost_members": lost, "live_members": sorted(live),
                "aged_role_entries": aged}

    def _member_rows(self) -> Dict[str, Tuple[str, str]]:
        """member name -> (worker id, consumer name) for every row of the members table but this member's."""
        try:
            raw = _sync_client().hgetall(MEMBERS_KEY) or {}
        except Exception as exc:
            logger.warning("platform_members_read_failed", error=str(exc))
            return {}
        rows: Dict[str, Tuple[str, str]] = {}
        for name, value in raw.items():
            name = redis_text(name)
            try:
                row = json.loads(decode_bytes(value))
            except (TypeError, ValueError):
                continue
            worker_id = str(row.get("worker_id") or "")
            if name == self.member or not worker_id:
                continue
            rows[name] = (worker_id, str(row.get("consumer") or worker_id))
        return rows

    def _live_members(self, rows: Dict[str, Tuple[str, str]]) -> set:
        """The other members whose lease key exists."""
        live = set()
        try:
            client = _sync_client()
            for name in rows:
                if client.exists(f"{MEMBER_LEASE_PREFIX}{name}"):
                    live.add(name)
        except Exception as exc:
            # Unknown is not lost: sweep nothing this time.
            logger.warning("platform_member_leases_read_failed", error=str(exc))
            return set(rows)
        return live

    def _forget_rows(self, members: List[str]) -> None:
        if not members:
            return
        try:
            _sync_client().hdel(MEMBERS_KEY, *members)
        except Exception as exc:
            logger.warning("platform_member_rows_forget_failed", error=str(exc))

    def _drop_lost_locks(self) -> List[str]:
        """Delete the locks whose holder is a platform member that is lost: its own lease key is gone."""
        from motet.core.distributed.redis_manager import RELEASE_LOCK_SCRIPT

        client = _sync_client()
        dropped: List[str] = []
        try:
            for pattern in member_lock_patterns():
                for raw in client.scan_iter(match=pattern, count=1000):
                    key = redis_text(raw)
                    value = client.get(key)
                    holder = redis_text(value)
                    if not holder.startswith(TOKEN_PREFIX) or holder == self.token:
                        continue
                    if client.exists(f"{MEMBER_LEASE_PREFIX}{holder[len(TOKEN_PREFIX):]}"):
                        continue
                    if client.eval(RELEASE_LOCK_SCRIPT, 1, key, holder):
                        dropped.append(key)
        except Exception as exc:
            logger.warning("platform_member_lock_sweep_failed", error=str(exc))
        return dropped

    # --- status ---

    def _write_member(self, extra: Optional[Dict[str, Any]] = None) -> None:
        row = {"worker_id": self.worker_id, "consumer": self.consumer, "updated_at": time.time(),
               "joined_at": self.joined_at, **(extra or {})}
        try:
            _sync_client().hset(MEMBERS_KEY, self.member, json.dumps(row))
        except Exception as exc:
            logger.warning("platform_member_status_write_failed", error=str(exc))

    def _drop_member_row(self) -> None:
        try:
            _sync_client().hdel(MEMBERS_KEY, self.member)
        except Exception as exc:
            logger.warning("platform_member_status_write_failed", error=str(exc))

    def _commands_status(self) -> Dict[str, Any]:
        """The platform command check for the status row; a check that cannot run says so."""
        from motet.core.workers.platform_commands import check_platform_commands

        try:
            return check_platform_commands(worker_id=self.worker_id)
        except Exception as exc:
            logger.error("platform_commands_check_failed", worker_id=self.worker_id, member=self.member,
                         error=str(exc), error_type=type(exc).__name__, exc_info=True)
            return {"commands_ok": False, "missing_commands": [], "commands_check_error": f"{type(exc).__name__}: {exc}"}

    async def publish_status(self, lanes: Any) -> None:
        """This member's heartbeat row every ``STATUS_EVERY_S``, from its event loop; a sweep every ``SWEEP_EVERY_S``."""
        from motet.core.workers.loop_watchdog import loop_lag_window_ms

        next_sweep = time.monotonic() + SWEEP_EVERY_S
        while not self._stop.is_set():
            extra: Dict[str, Any] = {
                "lanes": lanes.gate.window() if lanes is not None else {},
                "backlog": len(lanes.backlog) if lanes is not None else 0,
                "loop_lag_peak_ms": loop_lag_window_ms(),
                "rss_mib": _rss_mib(),
                **(await asyncio.to_thread(self._commands_status)),
            }
            await asyncio.to_thread(self._write_member, extra)
            if time.monotonic() >= next_sweep:
                next_sweep = time.monotonic() + SWEEP_EVERY_S
                try:
                    await asyncio.to_thread(self.sweep)
                except Exception as exc:
                    logger.error("platform_member_sweep_failed", error=str(exc), exc_info=True)
            await asyncio.sleep(STATUS_EVERY_S)


_ACTIVE: Optional[PlatformMember] = None


def member_lock_holder() -> Optional[str]:
    """The value a lock taken in this process carries: the member's token on a platform member, else None (the
    default). A lock of ``member_lock_patterns`` taken with it is dropped within seconds of the member's loss."""
    return _ACTIVE.token if _ACTIVE is not None else None


def platform_status(client: Any = None, *, now: Optional[float] = None) -> Dict[str, Any]:
    """The platform members' status rows, for ``/health`` and ``/metrics``.

    ``status`` is ``ok`` while some member's heartbeat is fresher than
    ``STALE_HEARTBEAT_S``, ``stale`` when the freshest is older, ``down``
    when there is none, and ``degraded`` when a fresh member reports
    platform commands missing (``members_missing_commands``,
    ``missing_commands``). ``members_live`` counts the fresh ones. Rows
    older than a minute are left out.
    """
    client = client or _sync_client()
    now = time.time() if now is None else now
    try:
        raw = client.hgetall(MEMBERS_KEY) or {}
    except Exception as exc:
        return {"status": "unknown", "error": str(exc)}
    members: List[Dict[str, Any]] = []
    for name, value in raw.items():
        try:
            row = json.loads(value)
        except (TypeError, ValueError):
            continue
        age = now - float(row.get("updated_at") or 0)
        if age > MEMBER_ROW_MAX_AGE_S:
            continue
        members.append({"member": decode_bytes(name), "heartbeat_age_seconds": round(age, 1), **row})
    members.sort(key=lambda m: m["heartbeat_age_seconds"])
    age = members[0]["heartbeat_age_seconds"] if members else None
    status = "down" if age is None else ("ok" if age <= STALE_HEARTBEAT_S else "stale")
    fresh = [m for m in members if m["heartbeat_age_seconds"] <= STALE_HEARTBEAT_S]
    # A row without the check (a member that has not run one yet) counts as ok.
    lacking = [m for m in fresh if m.get("commands_ok") is False]
    if status == "ok" and lacking:
        status = "degraded"
    return {
        "status": status,
        "heartbeat_age_seconds": age,
        "members_live": len(fresh),
        "members_missing_commands": len(lacking),
        "missing_commands": sorted({c for m in lacking for c in (m.get("missing_commands") or [])}),
        "members": members,
    }


def ready_member(status: Dict[str, Any], host: str) -> Optional[str]:
    """The member of ``host`` that ``status`` (``platform_status``) shows ready, or None.

    Ready: a heartbeat fresher than ``STALE_HEARTBEAT_S`` and a platform
    command check that passed (``commands_ok``). ``host`` is a member name's
    first part, so another container's row, the replaced one's included,
    never counts.
    """
    for row in status.get("members") or []:
        name = str(row.get("member") or "")
        if (name.startswith(f"{host}-") and row.get("commands_ok") is True
                and row["heartbeat_age_seconds"] <= STALE_HEARTBEAT_S):
            return name
    return None


def main() -> int:
    """Say whether this container's platform member is ready: exit 0 and the ready line, else 1 and why."""
    host = socket.gethostname()
    status = platform_status()
    member = ready_member(status, host)
    if member:
        print(f"{READY_MARKER} {member}")
        return 0
    mine = [row for row in status.get("members") or [] if str(row.get("member") or "").startswith(f"{host}-")]
    missing = sorted({c for row in mine for c in (row.get("missing_commands") or [])})
    if status.get("error"):
        why = f"the status rows could not be read: {status['error']}"
    elif missing:
        why = f"platform commands missing: {', '.join(missing)}"
    elif mine:
        why = "its status row is stale or has no passed command check yet"
    else:
        why = "no status row of this container yet"
    print(f"platform member of {host} is not ready: {why}")
    return 1


def platform_streams(client: Any = None) -> List[Dict[str, Any]]:
    """Per platform role stream: entries no member has read yet (``lag``) and those delivered, not acknowledged (``pending``)."""
    from motet.core.workers.platform_lanes import role_streams

    client = client or _sync_client()
    out: List[Dict[str, Any]] = []
    for stream in role_streams():
        try:
            groups = client.xinfo_groups(stream) or []
        except Exception as exc:  # a stream no one has written yet has no groups
            if "no such key" not in str(exc).lower():
                raise
            groups = []
        groups = [{decode_bytes(k): v for k, v in g.items()} for g in groups]
        lag = sum(int(g.get("lag") or 0) for g in groups)
        pending = sum(int(g.get("pending") or 0) for g in groups)
        out.append({"stream": stream, "lag": lag, "pending": pending, "groups": len(groups)})
    return out


def platform_members_lacking(command_type: str, status: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """The fresh members' rows when every fresh member reports ``command_type`` missing, else None."""
    fresh = [m for m in status.get("members") or [] if float(m.get("heartbeat_age_seconds") or 0) <= STALE_HEARTBEAT_S]
    if not fresh or not all(command_type in (m.get("missing_commands") or []) for m in fresh):
        return None
    return fresh


__all__ = [
    "LEASE_LOST_EXIT_CODE", "LOST_MEMBER_DETAIL", "MEMBER_LEASE_PREFIX", "MEMBERS_KEY", "PlatformMember",
    "STALE_HEARTBEAT_S", "lease_ttl_seconds", "platform_members_lacking", "platform_status", "member_lock_holder",
    "READY_MARKER", "ready_member",
]


if __name__ == "__main__":
    sys.exit(main())
