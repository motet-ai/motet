"""
Motet - Stored-data migrations: the catch-up at a tenant's wake

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    A tenant whose Valkey slept through a deploy's run keeps a pending row
    for each migration it missed until the scheduled pass catches it up
    (``catch_up``). A tenant woken by use before the pass reaches it runs
    its pending ``at_wake`` migrations here first, before anything reads
    its data: ``catch_up_at_wake`` is called with the tenant's stamp
    (``{T}:tenant_valkey:migrations``) read beside a read the start makes
    anyway, and compares it with the stack's generation
    (``motet:data_migrations:generation``).

    - Equal: nothing is pending. No further read, no lease.
    - Behind (or no stamp): it reads the tenant's pending rows. None: it
      stamps the stack's generation, so the next wake is one read. Only
      ``background`` rows (or ids this build does not hold): it leaves them
      for the pass and does not stamp. Any ``at_wake`` row (the search index
      check is one): it takes the tenant's migration lease
      (``lock:platform:tenant_migrate:{T}``), waiting while the pass or
      another wake holds it, reads the rows again (the holder may have run
      them), runs the ``at_wake`` ones in registry order through the path
      every run takes (``catch_up.run_tenant_pending``), clearing each row
      as it succeeds, and stamps the generation only when no row at all is
      left.

    It runs in two places, both on the platform: the wake of the tenant's
    Valkey (``tenant_valkeys.provision_tenant_valkey``, after the start's
    fence, whose reads carry the stamp and the generation), whatever woke
    it and on every seat backend; and the gate at every start of a tenant's
    seat (``tenant_restore.gate_tenant``, whose read of the built marker
    carries the stamp), so no seat comes up over data an ``at_wake``
    migration has not converted.

Dependencies:
    - motet.core.data_migrations.catch_up: the per-tenant run, the lease key and its TTL
    - motet.core.data_migrations.record: the pending rows (``PostgresDataMigrationRecord``)
    - motet.core.data_migrations.runner: the stores of a run (``stack_context``) and the index check's id
    - motet.core.data_migrations.tenant_level: the stamp and the stack's generation
    - motet.core.distributed.redis_manager: the lease (``DistributedLock``)
    - motet.core.distributed.tenant_valkey_sleep: whether tenant Valkeys sleep

Usage:
    from motet.core.data_migrations.at_wake import catch_up_at_wake

    result = catch_up_at_wake("acme", stamp=stamp_read, stack=generation_read, stack_fresh=True)
    result.outcome   # "current", "stamped", "background_left", "caught_up", "sleep_off", ...

Notes:
    - With sleep off (``MOTET_TENANT_VALKEY_SLEEP``) it returns at once:
      no tenant sleeps through a run, so every tenant migrates at the
      deploy, and the gate keeps its one ``EXISTS``.
    - Fail closed: a migration that fails, a lease not freed within
      ``MOTET_TENANT_VALKEY_WAKE_MIGRATE_WAIT_SECONDS`` (120 s by default),
      or a record or Valkey that cannot be read raises
      ``TenantWakeMigrationFailed`` (logged ``tenant_valkey_migration_failed``
      at error). The wake puts the Valkey to sleep again, so its gateway holds the
      tenant's clients, and the seat start fails; both are retried (the
      gateway asks for the wake again, a command answers
      ``tenant_wake_failed``). The tenant keeps the rows not run.
    - The stack's generation is read fresh at a wake (in the fence's MGET)
      and cached for ``GENERATION_CACHE_SECONDS`` at a seat start; a stamp
      that differs from the cached value is checked against a fresh read
      before any row is read.
    - The scheduled catch-up of a tenant (``catch_up.catch_up_tenant``)
      holds the lease and wakes the tenant itself; its own wake does not
      run this (``catching_up``), or it would wait on its own lease.
    - Platform-own tenants (no Valkey of their own) are never stamped and
      are skipped.
"""

from __future__ import annotations

import contextvars
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import structlog

from motet.core.data_migrations.base import AT_WAKE, DataMigration
from motet.core.distributed.tenant_keys import normalize_tenant_id
from motet.core.utils.env import env_int

logger = structlog.get_logger(__name__)

ENV_WAIT = "MOTET_TENANT_VALKEY_WAKE_MIGRATE_WAIT_SECONDS"
DEFAULT_WAIT_SECONDS = 120
LEASE_POLL_SECONDS = 0.5
GENERATION_CACHE_SECONDS = 5.0

# Tenants whose catch-up holds their lease in this context: their own wake runs nothing here.
_CATCHING_UP: contextvars.ContextVar[frozenset] = contextvars.ContextVar("tenant_migrate_catching_up",
                                                                          default=frozenset())
_GENERATION: Dict[str, Any] = {"at": -1e9, "value": None}


class TenantWakeMigrationFailed(RuntimeError):
    """A woken tenant's pending ``at_wake`` migrations did not run: its data is not released (retry the wake)."""

    code = "tenant_wake_failed"
    retryable = True

    def __init__(self, tenant_id: str, migration_id: str, reason: str) -> None:
        super().__init__(f"tenant {tenant_id!r}: stored-data migration {migration_id} did not run at its wake: "
                         f"{reason}; retry the wake")
        self.tenant_id = tenant_id
        self.migration_id = migration_id
        self.reason = reason


@dataclass
class WakeCatchUp:
    """What the catch-up at one wake did."""

    tenant_id: str
    # current | stamped | background_left | caught_up | sleep_off | own_catch_up | platform_own
    outcome: str
    ran: List[str] = field(default_factory=list)
    # Pending ids left for the pass (``background`` ones, and ids this build does not hold).
    left: List[str] = field(default_factory=list)
    stamped: bool = False
    # Seconds waited for the lease (another migrator held it).
    waited: float = 0.0


@contextmanager
def catching_up(tenant_id: str) -> Iterator[None]:
    """The tenant's catch-up holds its lease here: a wake it makes runs no migration of its own."""
    token = _CATCHING_UP.set(_CATCHING_UP.get() | {normalize_tenant_id(tenant_id)})
    try:
        yield
    finally:
        _CATCHING_UP.reset(token)


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    return value.decode() if isinstance(value, bytes) else str(value)


def _platform_client() -> Any:
    from motet.core.distributed.tenant_valkeys import _platform

    return _platform()


def stack_generation(*, fresh: bool = False, now: Optional[float] = None) -> Optional[str]:
    """The stack's generation, read at most every ``GENERATION_CACHE_SECONDS`` unless ``fresh``. Raises when unreadable."""
    from motet.core.data_migrations.tenant_level import read_stack_generation

    now = time.monotonic() if now is None else now
    if not fresh and now - _GENERATION["at"] < GENERATION_CACHE_SECONDS:
        return _text(_GENERATION["value"])
    value = read_stack_generation(_platform_client())
    _GENERATION.update(at=now, value=value)
    return value


def remember_generation(value: Optional[str], *, now: Optional[float] = None) -> None:
    """A fresh read of the stack's generation made elsewhere (the fence's MGET) refreshes the cache."""
    _GENERATION.update(at=time.monotonic() if now is None else now, value=_text(value))


def _registry(registry: Optional[Sequence[DataMigration]]) -> Sequence[DataMigration]:
    if registry is not None:
        return registry
    from motet.core.data_migrations import REGISTRY

    return REGISTRY


def split_pending(pending: Sequence[str], registry: Sequence[DataMigration]) -> Tuple[List[str], List[str]]:
    """``(at_wake, left)``: the rows a wake runs (registry order, the index check last) and those it leaves."""
    from motet.core.data_migrations.runner import INDEX_CHECK_ID

    wanted = set(pending)
    at_wake = [m.id for m in registry if m.id in wanted and m.catch_up == AT_WAKE]
    if INDEX_CHECK_ID in wanted:
        at_wake.append(INDEX_CHECK_ID)
    left = [p for p in pending if p not in at_wake]
    return at_wake, left


def _record(record: Any) -> Any:
    if record is not None:
        return record
    from motet.core.data_migrations.record import PostgresDataMigrationRecord

    return PostgresDataMigrationRecord()


def _stamp(tenant_id: str, gen: Optional[str], ctx: Any) -> bool:
    """Stamp ``gen`` on the woken tenant; False when there is none or the write failed (logged: only a hint)."""
    from motet.core.data_migrations.tenant_level import stamp
    from motet.core.distributed.tenant_valkey_sleep import waking

    if not gen:
        return False
    try:
        with waking(tenant_id):
            stamp(ctx.redis if ctx is not None else _tenant_writer(), [tenant_id], gen)
    except Exception as exc:
        # The rows are the record; without the stamp the next wake reads them again.
        logger.warning("data_migration_wake_stamp_failed", tenant_id=tenant_id, generation=gen, error=str(exc),
                       error_type=type(exc).__name__)
        return False
    return True


def _tenant_writer() -> Any:
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client("data_migrations")


def _take_lease(tenant_id: str, wait_seconds: float) -> Tuple[Any, float]:
    """The tenant's migration lease, waiting while another migrator holds it; raises past ``wait_seconds``."""
    from motet.core.data_migrations.catch_up import LEASE_TTL_SECONDS, lease_key
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync
    from motet.core.workers.concurrency_primitives import worker_sleep

    started = time.monotonic()
    while True:
        lease = acquire_distributed_lock_sync(client_id="tenant_migrate", lock_key=lease_key(tenant_id),
                                              ttl_seconds=LEASE_TTL_SECONDS)
        if lease is not None:
            return lease, round(time.monotonic() - started, 3)
        if time.monotonic() - started >= wait_seconds:
            raise TenantWakeMigrationFailed(tenant_id, "lease", f"another migrator held the tenant's migration "
                                                                f"lease for {wait_seconds:g}s")
        worker_sleep(LEASE_POLL_SECONDS)


def catch_up_at_wake(
    tenant_id: str,
    *,
    stamp: Optional[str],
    stack: Optional[str] = None,
    stack_fresh: bool = False,
    record: Any = None,
    ctx: Any = None,
    registry: Optional[Sequence[DataMigration]] = None,
    check_indexes: Any = None,
    wait_seconds: Optional[float] = None,
) -> WakeCatchUp:
    """Run ``tenant_id``'s pending ``at_wake`` migrations before its data is read; one comparison when none are.

    ``stamp`` is the tenant's stamp as the caller read it (None: absent).
    ``stack`` is the stack's generation when the caller read it fresh
    (``stack_fresh``); otherwise the cached one is used, and read fresh only
    when the stamp differs from it.

    Raises:
        TenantWakeMigrationFailed: a pending ``at_wake`` migration did not run (fail closed).
    """
    from motet.core.distributed.tenant_valkey_sleep import sleep_enabled
    from motet.core.valkey_gateway.planes import tenant_segment

    tid = normalize_tenant_id(tenant_id)
    if not sleep_enabled():
        return WakeCatchUp(tid, "sleep_off")
    if not tenant_segment(tid):
        return WakeCatchUp(tid, "platform_own")
    if tid in _CATCHING_UP.get():
        return WakeCatchUp(tid, "own_catch_up")
    stamp = _text(stamp)
    if stack_fresh:
        remember_generation(stack)
    try:
        gen = _text(stack) if stack_fresh else stack_generation()
        if stamp is not None and stamp == gen:
            return WakeCatchUp(tid, "current")
        if not stack_fresh:
            gen = stack_generation(fresh=True)
            if stamp is not None and stamp == gen:
                return WakeCatchUp(tid, "current")
        return _behind(tid, gen, _record(record), ctx, _registry(registry), check_indexes,
                       float(env_int(ENV_WAIT, DEFAULT_WAIT_SECONDS) if wait_seconds is None else wait_seconds))
    except TenantWakeMigrationFailed as failed:
        logger.error("tenant_valkey_migration_failed", tenant_id=tid, at="wake", migration=failed.migration_id,
                     reason=failed.reason, note="the wake fails closed and is retried")
        raise
    except Exception as exc:
        logger.error("tenant_valkey_migration_failed", tenant_id=tid, at="wake", migration="catch_up",
                     reason=f"{type(exc).__name__}: {exc}", exc_info=True,
                     note="the wake fails closed and is retried")
        raise TenantWakeMigrationFailed(tid, "catch_up", f"{type(exc).__name__}: {exc}") from exc


def _behind(tid: str, gen: Optional[str], record: Any, ctx: Any, registry: Sequence[DataMigration],
            check_indexes: Any, wait_seconds: float) -> WakeCatchUp:
    """The tenant's stamp is not the stack's generation: read its rows and run what a wake runs."""
    from motet.core.data_migrations.catch_up import CatchUpResult, run_tenant_pending
    from motet.core.data_migrations.runner import MigrationFailed, index_checker, stack_context
    from motet.core.distributed.tenant_valkey_sleep import waking

    pending = record.pending(tid).get(tid, [])
    if not pending:
        stamped = _stamp(tid, gen, ctx)
        logger.info("data_migration_wake_stamped", tenant_id=tid, generation=gen, stamped=stamped)
        return WakeCatchUp(tid, "stamped", stamped=stamped)
    at_wake, left = split_pending(pending, registry)
    if not at_wake:
        logger.info("data_migration_wake_left_for_pass", tenant_id=tid, left=left)
        return WakeCatchUp(tid, "background_left", left=left)
    started = time.monotonic()
    lease, waited = _take_lease(tid, wait_seconds)
    out = WakeCatchUp(tid, "caught_up", waited=waited)
    try:
        # The holder we waited for (the pass, another wake) may have run them.
        pending = record.pending(tid).get(tid, [])
        at_wake, _ = split_pending(pending, registry)
        if at_wake:
            run = ctx if ctx is not None else stack_context()
            progress = CatchUpResult(tenant_id=tid)
            try:
                with waking(tid):
                    run_tenant_pending(run, record, tid, at_wake, registry, index_checker(check_indexes),
                                       frozenset(), progress)
            except MigrationFailed as failed:
                raise TenantWakeMigrationFailed(tid, failed.migration_id, failed.reason) from failed
            finally:
                out.ran = list(progress.ran)
            ctx = run
        out.left = record.pending(tid).get(tid, [])
        if not out.left:
            out.stamped = _stamp(tid, gen, ctx)
    finally:
        try:
            lease.release_sync()
        except Exception as exc:
            logger.warning("data_migration_wake_lease_release_failed", tenant_id=tid, error=str(exc))
    logger.info("data_migration_wake_caught_up", tenant_id=tid, ran=out.ran, left=out.left, stamped=out.stamped,
                waited_seconds=waited, seconds=round(time.monotonic() - started, 3))
    return out


__all__ = ["DEFAULT_WAIT_SECONDS", "ENV_WAIT", "GENERATION_CACHE_SECONDS", "TenantWakeMigrationFailed", "WakeCatchUp",
           "catch_up_at_wake", "catching_up", "remember_generation", "split_pending", "stack_generation"]
