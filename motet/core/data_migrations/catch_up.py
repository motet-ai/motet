"""
Motet - Stored-data migrations: catching up tenants whose Valkey slept through a run

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    A deploy's run leaves every sleeping tenant Valkey asleep and gives
    the tenant a pending row for each migration it missed
    (``catalog.data_migration_pending``). ``catch_up_tenant`` brings one
    tenant up to the stack: under the tenant's migration lease it wakes the
    tenant's Valkey if it sleeps, runs the tenant's pending migrations in
    registry order over that tenant only, then the search index check when
    it is pending, clearing each row as its migration succeeds. With
    nothing left pending it stamps the stack's migration generation on the
    tenant, and a tenant that slept goes back to sleep at once, without the
    sleep grace (``tenant_valkey_sleep.sleep_now``).

    ``migrate_asleep_pass`` is the platform job's pass
    (``imf.tenant_valkeys.migrate_asleep``, every minute): when the stack's
    tenant Valkeys sleep and the pass is on and within its hours, it takes
    the stack's migration lock if no run holds it, picks up to K tenants
    with pending rows (asleep or awake: a tenant woken by use keeps its rows
    until it is caught up), least recently tried first, and catches them up
    side by side.

    ``behind_report`` is what ``finish-deploy`` waits on before the contract
    phase: every tenant with pending rows, and whether the pass will catch
    them up (``pass_state``: now, at some later hour, or never).

Dependencies:
    - motet.core.data_migrations.runner: the per-migration path and index check a deploy runs
    - motet.core.data_migrations.record: the pending rows and the stack's migration lock
    - motet.core.data_migrations.tenant_level: the stack's generation and the tenant's stamp
    - motet.core.data_migrations.at_wake: ``catching_up``, so the catch-up's own wake runs no migration
    - motet.core.distributed.tenant_valkey_sleep: whether a Valkey sleeps, its wake and its sleep
    - motet.core.distributed.redis_manager: the per-tenant migration lease (``DistributedLock``)
    - motet.core.workers.platform_member: the member's token the lease carries
    - motet.core.workers.concurrency_primitives: the pass's pool

Usage:
    from motet.core.data_migrations.catch_up import catch_up_tenant, migrate_asleep_pass

    result = catch_up_tenant(ctx, record, "acme")      # one tenant, now
    result.ok, result.ran, result.left, result.reslept
    report = migrate_asleep_pass(ctx, record)          # the platform job's pass
    behind_report(record, redis)  # {"tenants": {"acme": ["0034_x"]}, "failed": {"acme": "0034_x: ..."}, ...}

Notes:
    - Settings: ``MOTET_TENANT_VALKEY_MIGRATE_ASLEEP`` (on by default) turns
      the pass off; ``MOTET_TENANT_VALKEY_MIGRATE_BATCH`` is K (8 by
      default: each tenant caught up is a resident Valkey for its span, and
      the pass reads no host-memory signal, so K is fixed);
      ``MOTET_TENANT_VALKEY_MIGRATE_HOURS`` holds it to UTC hours
      (``1-6``: from 01:00 to before 06:00, ``22-4`` wraps past midnight;
      empty: any hour). A malformed value keeps the pass from running and is
      logged at error.
    - With sleep off (``MOTET_TENANT_VALKEY_SLEEP``) the pass does nothing:
      a deploy migrates every tenant.
    - The lease is ``lock:platform:tenant_migrate:{T}`` (``take_lease``). A
      pass that finds it held skips the tenant (its rows wait for the next
      pass). A lost platform member's leases are dropped within seconds.
    - A catch-up reaches its own tenant's Valkey and the platform's, never
      another tenant's (``runner.run_checked``, ``plane_router.covering``):
      tenants caught up side by side cannot fail each other.
    - Why a tenant's last try failed is kept in
      ``motet:data_migrations:catch_up_failed`` until it succeeds.
    - The pass holds the stack's migration lock (``try_locked``) for its
      span, so it never runs beside a deploy's run; a run that starts during
      a pass waits for it. A pass that finds the lock held does nothing.
    - A tenant that fails keeps the rows of the migration that failed and
      of those after it, logs ``tenant_valkey_migration_failed`` at error
      (an alarm) and is tried again on a later pass; the other tenants go
      on. The pass records each tenant it tries in
      ``motet:data_migrations:catch_up_tried`` (a sorted set by time), so a
      tenant that keeps failing goes behind the others.
    - A pending id this build's registry does not hold fails the tenant: the
      row is kept for the build that has it.
      The re-key step (``REKEY_ID``, recorded by an emergency key rotation)
      is not a registry migration: it runs first, before any registry row,
      through ``motet.core.retrieval.rekey.rekey_tenant``.
    - Unreadable records fail a tenant's migration unless the id is in
      ``accept_unreadable`` (the command line's ``catch-up --tenant T
      --accept-unreadable ID``); the pass never accepts them.
    - A tenant woken by use before the pass reaches it has run its
      ``at_wake`` rows at that wake (``at_wake``); the pass catches up the
      rest awake and leaves it awake. The pass and a wake share the lease:
      the pass skips a tenant a wake holds, and a wake waits for the pass.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import structlog

from motet.core.data_migrations.base import DataMigration, MigrationContext
from motet.core.data_migrations.record import DataMigrationRecord
from motet.core.data_migrations.runner import (
    INDEX_CHECK_ID, REKEY_ID, IndexCheck, MigrationFailed, counts, index_checker, run_checked, run_index_check,
)
from motet.core.distributed.tenant_keys import normalize_tenant_id, product_key, scoped_lock_key
from motet.core.utils.env import env_flag, env_int
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

ENV_ON = "MOTET_TENANT_VALKEY_MIGRATE_ASLEEP"
ENV_BATCH = "MOTET_TENANT_VALKEY_MIGRATE_BATCH"
ENV_HOURS = "MOTET_TENANT_VALKEY_MIGRATE_HOURS"
DEFAULT_BATCH = 8
# The line ``python -m motet.core.data_migrations behind`` prints its JSON after (finish-deploy reads it).
BEHIND_MARKER = "MIGRATIONS_BEHIND"
# The tenants the pass tried, by when: the least recently tried go first.
TRIED_KEY = product_key("data_migrations:catch_up_tried")
# A tenant's catch-up: up to its slowest migrations (a re-embed is seconds a tenant), with room.
LEASE_TTL_SECONDS = 1800


MIGRATE_LOCK_PREFIX = scoped_lock_key(None, "tenant_migrate:")
# Why each tenant's last catch-up failed (a hash); a tenant that caught up, or has nothing pending, is not in it.
FAILED_KEY = product_key("data_migrations:catch_up_failed")
FAILURE_CHARS = 300


def lease_key(tenant_id: str) -> str:
    """``lock:platform:tenant_migrate:{T}``: one migrator a tenant."""
    return f"{MIGRATE_LOCK_PREFIX}{normalize_tenant_id(tenant_id)}"


def take_lease(tenant_id: str) -> Any:
    """The tenant's migration lease, or None while another migrator holds it.

    Taken on a platform member it carries the member's token, so a member
    that dies holding it loses it within seconds (``platform_member.sweep``),
    not at the end of its TTL.
    """
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync
    from motet.core.workers.platform_member import member_lock_holder

    return acquire_distributed_lock_sync(client_id="tenant_migrate", lock_key=lease_key(tenant_id),
                                         lock_value=member_lock_holder(), ttl_seconds=LEASE_TTL_SECONDS)


@dataclass
class CatchUpResult:
    """What one tenant's catch-up did."""

    tenant_id: str
    # Migration ids (and the index check's) run and cleared, in order.
    ran: List[str] = field(default_factory=list)
    # Pending ids still recorded for the tenant after the catch-up.
    left: List[str] = field(default_factory=list)
    was_asleep: bool = False
    stamped: bool = False
    # The sleep's answer for a tenant that slept (``asleep`` or why it stays up); None when it was awake.
    reslept: Optional[str] = None
    # Why the tenant was not tried (its lease is held).
    skipped: Optional[str] = None
    failure: Optional[MigrationFailed] = None
    duration_ms: int = 0

    @property
    def ok(self) -> bool:
        return self.failure is None and self.skipped is None

    @property
    def caught_up(self) -> bool:
        return self.ok and not self.left


def _registry(registry: Optional[Sequence[DataMigration]]) -> Sequence[DataMigration]:
    if registry is not None:
        return registry
    from motet.core.data_migrations import REGISTRY

    return REGISTRY


def _stamp(ctx: MigrationContext, tenant_id: str) -> bool:
    """Stamp the stack's generation on the tenant; False when there is none yet or the stamp failed (logged)."""
    from motet.core.data_migrations.tenant_level import read_stack_generation, stamp
    from motet.core.valkey_gateway.planes import tenant_segment

    if not tenant_segment(tenant_id):
        return False
    try:
        gen = read_stack_generation(ctx.redis)
        if gen is None:
            return False
        stamp(ctx.redis, [tenant_id], gen)
    except Exception as exc:
        # The stamp spares a waking tenant a read of the record; without it the wake reads the record.
        logger.warning("data_migration_catch_up_stamp_failed", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__)
        return False
    return True


def _rekey(ctx: MigrationContext, tenant_id: str) -> List[Dict[str, Any]]:
    """The tenant's re-key step; any failure is the step's (``MigrationFailed``), so its row stays pending."""
    from motet.core.retrieval.rekey import rekey_tenant

    try:
        return rekey_tenant(ctx, tenant_id)
    except MigrationFailed:
        raise
    except Exception as exc:
        logger.error("tenant_rekey_failed", tenant_id=tenant_id, error=str(exc), error_type=type(exc).__name__,
                     exc_info=True)
        raise MigrationFailed(REKEY_ID, f"{type(exc).__name__}: {exc}") from exc


def run_tenant_pending(ctx: MigrationContext, record: DataMigrationRecord, tenant_id: str, pending: List[str],
                       registry: Sequence[DataMigration], check: IndexCheck, accept: frozenset,
                       result: CatchUpResult) -> None:
    """Run ``pending`` for the tenant in registry order, clearing each row as it succeeds; raises on the first failure.

    The pass runs every pending row; a wake (``at_wake``) only its ``at_wake`` ones.
    """
    known = {m.id for m in registry}
    unknown = [m for m in pending if m not in (INDEX_CHECK_ID, REKEY_ID) and m not in known]
    one = replace(ctx, tenants=[tenant_id])
    if REKEY_ID in pending:
        # Search under the tenant's new key comes before any migration reads or writes it.
        rows = _rekey(one, tenant_id)
        record.clear_pending(tenant_id, [REKEY_ID])
        result.ran.append(REKEY_ID)
        logger.info("data_migration_tenant_caught_up_one", tenant_id=tenant_id, migration=REKEY_ID,
                    counts=counts(rows))
    for migration in registry:
        if migration.id not in pending:
            continue
        rows, _ = run_checked(migration, one, True, accept_unreadable=migration.id in accept)
        record.clear_pending(tenant_id, [migration.id])
        result.ran.append(migration.id)
        logger.info("data_migration_tenant_caught_up_one", tenant_id=tenant_id, migration=migration.id,
                    counts=counts(rows))
    if unknown:
        raise MigrationFailed(unknown[0], "not in this build's registry; the row waits for a build that has it")
    if INDEX_CHECK_ID in pending:
        rows = run_index_check(check, ctx.redis, True, [tenant_id])
        record.clear_pending(tenant_id, [INDEX_CHECK_ID])
        result.ran.append(INDEX_CHECK_ID)
        logger.info("data_migration_tenant_caught_up_one", tenant_id=tenant_id, migration=INDEX_CHECK_ID,
                    counts=counts(rows))


def catch_up_tenant(
    ctx: MigrationContext,
    record: DataMigrationRecord,
    tenant_id: str,
    *,
    registry: Optional[Sequence[DataMigration]] = None,
    check_indexes: Optional[IndexCheck] = None,
    accept_unreadable: Iterable[str] = (),
    seat_registry: Any = None,
    only: Optional[Iterable[str]] = None,
) -> CatchUpResult:
    """Bring ``tenant_id`` up to the stack's migrations, under its migration lease.

    Wakes its Valkey if it sleeps, runs its pending migrations and the index
    check over it, stamps the stack's generation when nothing is left, and
    puts a Valkey that slept back to sleep at once. A failure is in
    ``result.failure`` (logged at error); the tenant keeps the rows not run.
    ``only`` runs just those of its pending rows and leaves the rest
    pending (an emergency key rotation runs its re-key step alone).
    """
    from motet.core.data_migrations.at_wake import catching_up
    from motet.core.distributed.tenant_valkey_sleep import valkey_asleep, wake, wake_cause, waking

    tid = normalize_tenant_id(tenant_id)
    result = CatchUpResult(tenant_id=tid)
    started = time.perf_counter()
    lease = take_lease(tid)
    if lease is None:
        result.skipped = "another migrator holds the tenant's migration lease"
        logger.info("data_migration_catch_up_skipped", tenant_id=tid, reason=result.skipped)
        return result
    try:
        result.was_asleep = valkey_asleep(tid, seat_registry)
        try:
            # The tenant's own upkeep: its logins wake its Valkey, and the wake is waited for here. It holds the
            # lease, so its own wake runs no migration (``at_wake``).
            with waking(tid), catching_up(tid), wake_cause("migration_catch_up"):
                if result.was_asleep:
                    wake(tid)
                pending = record.pending(tid).get(tid, [])
                if only is not None:
                    wanted = set(only)
                    pending = [m for m in pending if m in wanted]
                run_tenant_pending(ctx, record, tid, pending, _registry(registry), index_checker(check_indexes),
                                   frozenset(accept_unreadable), result)
        except MigrationFailed as failure:
            result.failure = failure
        except Exception as exc:
            result.failure = MigrationFailed("catch_up", f"{type(exc).__name__}: {exc}")
            logger.error("data_migration_catch_up_raised", tenant_id=tid, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
        result.left = record.pending(tid).get(tid, [])
        if result.failure is None and not result.left:
            result.stamped = _stamp(ctx, tid)
        if result.was_asleep:
            result.reslept = resleep(tid, seat_registry)
    finally:
        try:
            lease.release_sync()
        except Exception as exc:
            logger.warning("data_migration_catch_up_lease_release_failed", tenant_id=tid, error=str(exc))
    result.duration_ms = round((time.perf_counter() - started) * 1000)
    _note_failure(ctx.redis, tid, result.failure)
    if result.failure is not None:
        logger.error("tenant_valkey_migration_failed", tenant_id=tid, migration=result.failure.migration_id,
                     reason=result.failure.reason, left=result.left, note="retried on the next pass")
    else:
        logger.info("data_migration_tenant_caught_up", tenant_id=tid, ran=result.ran, left=result.left,
                    stamped=result.stamped, was_asleep=result.was_asleep, reslept=result.reslept,
                    duration_ms=result.duration_ms)
    return result


def _note_failure(redis: Any, tenant_id: str, failure: Optional[MigrationFailed]) -> None:
    """Keep why the tenant's catch-up failed for ``behind_report``, or forget an earlier failure; never raises."""
    try:
        if failure is None:
            redis.hdel(FAILED_KEY, tenant_id)
        else:
            redis.hset(FAILED_KEY, tenant_id, f"{failure.migration_id}: {failure.reason}"[:FAILURE_CHARS])
    except Exception as exc:
        logger.warning("data_migration_catch_up_failure_not_kept", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__, note="the log has the reason")


def _failures(redis: Any, tenants: Iterable[str]) -> Dict[str, str]:
    """Why the last catch-up of each of ``tenants`` failed, for those whose did (empty when it cannot be read)."""
    try:
        kept = {redis_text(t): redis_text(reason) for t, reason in (redis.hgetall(FAILED_KEY) or {}).items()}
    except Exception as exc:
        logger.warning("data_migration_catch_up_failures_unread", error=str(exc), error_type=type(exc).__name__)
        return {}
    return {t: kept[t] for t in sorted(tenants) if t in kept}


def resleep(tenant_id: str, seat_registry: Any = None) -> str:
    """Put a tenant the catch-up woke back to sleep; the answer, or why the sleep failed (logged)."""
    from motet.core.distributed.tenant_valkey_sleep import sleep_now

    try:
        answer = sleep_now(tenant_id, registry=seat_registry)
    except Exception as exc:
        logger.warning("data_migration_catch_up_resleep_failed", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__, note="the idle sweep sleeps it after its grace")
        return f"sleep failed: {exc}"
    if answer != "asleep":
        logger.info("data_migration_catch_up_left_awake", tenant_id=tenant_id, reason=answer)
    return answer


def parse_hours(value: str) -> Optional[Tuple[int, int]]:
    """``"1-6"`` -> (1, 6): UTC hours from the first to before the second; None for empty. Raises when malformed."""
    text = (value or "").strip()
    if not text:
        return None
    start, sep, end = text.partition("-")
    if not sep:
        raise ValueError(f"{ENV_HOURS} must be START-END in UTC hours (e.g. 1-6), not {value!r}")
    first, last = int(start), int(end)
    if not (0 <= first <= 23 and 0 <= last <= 24) or first == last % 24:
        raise ValueError(f"{ENV_HOURS} must name two different hours from 0 to 24, not {value!r}")
    return first, last % 24


def within_hours(hours: Optional[Tuple[int, int]], now: datetime) -> bool:
    """Whether ``now`` (UTC) falls in ``hours`` (always, when None)."""
    if hours is None:
        return True
    first, last = hours
    hour = now.astimezone(timezone.utc).hour
    return first <= hour < last if first < last else (hour >= first or hour < last)


def pick_tenants(pending: Dict[str, List[str]], tried: Dict[str, float], batch: int) -> List[str]:
    """Up to ``batch`` tenants with pending rows, least recently tried first (never tried before all others)."""
    return sorted(pending, key=lambda t: (tried.get(t, 0.0), t))[:max(0, batch)]


@dataclass(frozen=True)
class PassState:
    """Whether the scheduled pass catches tenants up: now (``runs``), at some hour (``will_run``), and why not."""

    runs: bool
    will_run: bool
    reason: str = ""
    # The hours setting is malformed: the pass never runs until it is fixed.
    invalid: bool = False


def pass_state(now: Optional[datetime] = None) -> PassState:
    """What the pass would do at ``now`` (UTC), from its settings and whether tenant Valkeys sleep."""
    from motet.core.distributed.tenant_valkey_sleep import sleep_enabled

    if not sleep_enabled():
        return PassState(False, False, "tenant Valkeys do not sleep: a deploy migrates every tenant")
    if not env_flag(ENV_ON, True):
        return PassState(False, False, f"turned off ({ENV_ON})")
    try:
        hours = parse_hours(os.environ.get(ENV_HOURS, ""))
    except ValueError as exc:
        return PassState(False, False, str(exc), invalid=True)
    if not within_hours(hours, now or datetime.now(timezone.utc)):
        return PassState(False, True, f"outside its hours ({os.environ.get(ENV_HOURS, '').strip()} UTC)")
    return PassState(True, True)


def behind_report(record: DataMigrationRecord, redis: Any, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The tenants behind the stack's migrations (their pending rows) and whether the pass will catch them up.

    ``failed`` says why the last try of each of them failed, where it did.
    ``finish-deploy`` reads it (``python -m motet.core.data_migrations
    behind``) before the contract phase. ``pass_will_run`` False means
    nothing but the ``catch-up`` command clears the rows.
    """
    state = pass_state(now)
    pending = record.pending()
    return {"tenants": pending, "pass_runs": state.runs, "pass_will_run": state.will_run,
            "pass_reason": state.reason, "failed": _failures(redis, pending) if pending else {}}


def _tried(redis: Any) -> Dict[str, float]:
    rows = redis.zrange(TRIED_KEY, 0, -1, withscores=True) or []
    return {(m.decode() if isinstance(m, bytes) else str(m)): float(score) for m, score in rows}


def _skipped(reason: str) -> Dict[str, Any]:
    logger.info("tenant_valkey_migrate_asleep_skipped", reason=reason)
    return {"status": "skipped", "reason": reason}


def migrate_asleep_pass(
    ctx: MigrationContext,
    record: DataMigrationRecord,
    *,
    now: Optional[datetime] = None,
    batch: Optional[int] = None,
    registry: Optional[Sequence[DataMigration]] = None,
    check_indexes: Optional[IndexCheck] = None,
) -> Dict[str, Any]:
    """One pass of ``imf.tenant_valkeys.migrate_asleep``: catch up to K tenants with pending migrations."""
    from motet.core.workers.concurrency_primitives import WorkerExecutor

    now = now or datetime.now(timezone.utc)
    state = pass_state(now)
    if state.invalid:
        logger.error("tenant_valkey_migrate_asleep_hours_invalid", error=state.reason)
        return {"status": "error", "error": state.reason}
    if not state.runs:
        return _skipped(state.reason)
    k = env_int(ENV_BATCH, DEFAULT_BATCH) if batch is None else batch
    with record.try_locked() as taken:
        if not taken:
            return _skipped("a stored-data migration run holds the stack's lock")
        pending = record.pending()
        tried = _tried(ctx.redis)
        gone = [t for t in tried if t not in pending]
        if gone:
            ctx.redis.zrem(TRIED_KEY, *gone)
            ctx.redis.hdel(FAILED_KEY, *gone)
        if not pending:
            return {"status": "success", "tenants": 0, "pending_tenants": 0}
        picked = pick_tenants(pending, tried, k)
        if not picked:
            return {"status": "success", "tenants": 0, "pending_tenants": len(pending)}
        ctx.redis.zadd(TRIED_KEY, {t: now.timestamp() for t in picked})

        def _one(tenant_id: str) -> CatchUpResult:
            return catch_up_tenant(ctx, record, tenant_id, registry=registry, check_indexes=check_indexes)

        results: Dict[str, CatchUpResult] = {}
        with WorkerExecutor(max_workers=max(1, len(picked))) as pool:
            futures = {t: pool.submit(_one, t) for t in picked}
            for tenant_id, future in futures.items():
                try:
                    results[tenant_id] = future.result()
                except Exception as exc:
                    # catch_up_tenant reports a migration's failure itself; this is its lease or record failing.
                    logger.error("tenant_valkey_migration_failed", tenant_id=tenant_id, migration="catch_up",
                                 reason=f"{type(exc).__name__}: {exc}", exc_info=True)
                    results[tenant_id] = CatchUpResult(
                        tenant_id=tenant_id, failure=MigrationFailed("catch_up", f"{type(exc).__name__}: {exc}"))
        caught_up = sorted(t for t, r in results.items() if r.caught_up)
        if caught_up:
            ctx.redis.zrem(TRIED_KEY, *caught_up)
    failed = {t: f"{r.failure.migration_id}: {r.failure.reason}" for t, r in results.items() if r.failure}
    skipped = {t: r.skipped for t, r in results.items() if r.skipped}
    report: Dict[str, Any] = {
        "status": "partial" if failed else "success",
        "tenants": len(picked),
        "caught_up": caught_up,
        "failed": failed,
        "skipped": skipped,
        "reslept": {t: r.reslept for t, r in results.items() if r.reslept is not None},
        "pending_tenants": len(pending) - len(caught_up),
    }
    logger.info("tenant_valkey_migrate_asleep_pass", **report)
    return report


__all__ = ["BEHIND_MARKER", "CatchUpResult", "DEFAULT_BATCH", "ENV_BATCH", "ENV_HOURS", "ENV_ON", "TRIED_KEY", "catch_up_tenant",
           "PassState", "behind_report", "lease_key", "migrate_asleep_pass", "parse_hours", "pass_state",
           "pick_tenants", "resleep", "run_tenant_pending", "take_lease", "within_hours"]
