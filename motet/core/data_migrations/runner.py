"""
Motet - Stored-data migrations: plan, apply and record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Runs the stored-data migrations in ``REGISTRY`` order against one
    stack. ``plan`` runs each pending migration as a dry run and the search
    index schema check, over the tenants an apply would reach, and writes
    no record.
    ``apply`` holds the stack's migration lock, runs each pending migration,
    records it in ``catalog.data_migrations`` when it succeeded, then
    rebuilds every search index whose schema drifted. A migration recorded
    as applied is skipped unless it is named in ``rerun``.

    A run over every tenant wakes no sleeping tenant Valkey. It reads which
    tenants sleep once, under the lock, then runs each migration that
    reaches tenant Valkeys (and the index check) over the awake tenants,
    with the platform's own: ``ctx.tenants`` names them, and the sleeping
    ones are left out of every pass over tenants (``leaving_asleep``). The
    migration is recorded for the stack, and each sleeping tenant gets a
    pending row for it in the record; so does
    the index check when the code's index schema fingerprint changed. At
    the end it writes the stack's migration generation and stamps it on
    each awake tenant with nothing pending (``tenant_level``).

    ``run_checked`` (one migration, failing on records it cannot read) and
    ``run_index_check`` are the path every run takes, a tenant's later
    catch-up (``catch_up``) included. ``stack_context`` builds the stores
    from the platform service's environment.

Dependencies:
    - motet.core.data_migrations.base: DataMigration, MigrationContext, statuses
    - motet.core.data_migrations.record: the applied-migrations record and lock
    - motet.core.data_migrations.search_index_schema: the index drift check

Usage:
    from motet.core.data_migrations import REGISTRY
    from motet.core.data_migrations.runner import run_migrations

    result = run_migrations(ctx, record, apply=False)          # plan
    result = run_migrations(ctx, record, apply=True)           # apply
    result.ok, result.rows, result.applied
    result = run_migrations(stack_context(), record, apply=True)

Notes:
    - A migration that raises stops the run: it is not recorded and the
      migrations after it do not run.
    - A migration that reports any ``unreadable`` record fails the same way,
      unless its id is in ``accept_unreadable``: then it is recorded with
      those keys in its report.
    - The index check runs only when every migration before it succeeded.
    - A plan on a stack whose migrator has not created the record table
      plans every migration (``record_missing``); an apply there fails.
    - A run limited to some tenants (``ctx.tenants``) wakes those of them
      that sleep. Such an apply changes their data but marks no migration
      done: only an apply over every tenant does that for the stack.
    - A plan over every tenant looks at the awake ones; ``asleep`` names the
      others.
    - A migration of platform data only (``reaches_tenant_valkeys=False``)
      runs over every tenant whether or not some sleep.
    - The index check's record row (``search_index_schema``) holds the
      fingerprint it last ran at; it is not a registry migration.
    - ``REKEY_ID`` names an emergency key rotation's re-key step: a
      pending row for one tenant, run by its catch-up, never by a run.
    - Stamping the generation is a hint for waking tenants: a stamp that
      fails (a host gateway on the previous build refusing the key) is
      logged and the run still succeeds. The stack's generation is written
      either way (a run that cannot write it fails), and a rerun that leaves
      sleeping tenants pending salts it: a tenant whose stamp equals the
      stack's generation has nothing pending, which is all a wake reads
      (``at_wake``).
    - When a migration changed records, the run logs
      ``data_migration_live_seats`` with the number of registered seats:
      a seat started before the deploy runs the old code until it is
      released.
"""

from __future__ import annotations

import time
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import structlog

from motet.core.data_migrations.base import CURRENT, UNREADABLE, DataMigration, MigrationContext, Report
from motet.core.data_migrations.record import DataMigrationRecord, DataMigrationRecordMissing

logger = structlog.get_logger(__name__)

# The index check's row in the record: its fingerprint, not a registry migration.
INDEX_CHECK_ID = "search_index_schema"
# A tenant's pending re-key step after an emergency rotation of its key (``motet.core.retrieval.rekey``): recorded
# for that tenant alone, run at its wake before any seat starts, never by a deploy's run.
REKEY_ID = "tenant_key_rekey"


class MigrationFailed(RuntimeError):
    """A stored-data migration that raised or found records it cannot read."""

    def __init__(self, migration_id: str, reason: str, rows: Optional[List[Report]] = None) -> None:
        super().__init__(f"stored-data migration {migration_id} failed: {reason}")
        self.migration_id = migration_id
        self.reason = reason
        # The report rows of a migration that found records it cannot read (None when it raised).
        self.rows = rows


@dataclass
class RunResult:
    """What a plan or apply did: report rows per migration, what was recorded, and the failure if any."""

    apply: bool
    rows: Dict[str, List[Report]] = field(default_factory=dict)
    applied: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    failure: Optional[MigrationFailed] = None
    # Registered seats when an apply changed records (they run the old code until released).
    live_seats: Optional[int] = None
    # A plan on a stack whose migrator has not created the record table: every migration is pending.
    record_missing: bool = False
    # Tenants whose Valkey slept through the run: not woken (an apply records them as pending, a plan only names them).
    asleep: List[str] = field(default_factory=list)
    # Migration id (or the index check's) -> the sleeping tenants recorded as needing it.
    pending: Dict[str, List[str]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.failure is None

    def changed(self) -> int:
        """Rows that changed something (or would)."""
        return sum(1 for rows in self.rows.values() for row in rows if row["status"] not in (CURRENT, UNREADABLE))


def counts(rows: Iterable[Report]) -> Dict[str, int]:
    """``{store}:{status}`` -> rows."""
    out: Dict[str, int] = {}
    for row in rows:
        key = f"{row['store']}:{row['status']}"
        out[key] = out.get(key, 0) + 1
    return dict(sorted(out.items()))


def _summary(rows: List[Report], accepted: List[Report]) -> Dict[str, Any]:
    per_tenant: Dict[str, Dict[str, int]] = {}
    for row in rows:
        tenant = str(row["key"]).split(":", 1)[0] if ":" in str(row["key"]) else ""
        bucket = per_tenant.setdefault(tenant, {})
        key = f"{row['store']}:{row['status']}"
        bucket[key] = bucket.get(key, 0) + 1
    report: Dict[str, Any] = {"counts": counts(rows), "per_tenant": per_tenant}
    if accepted:
        report["accepted_unreadable"] = [{"store": r["store"], "key": r["key"], "reason": r.get("reason", "")}
                                         for r in accepted]
    return report


def _motet_version() -> str:
    try:
        from motet import __version__

        return str(__version__)
    except Exception:  # noqa: BLE001 - the version is a label on the record, never a reason to fail
        return ""


def _live_seat_count() -> int:
    try:
        from motet.core.distributed.seats.registry import get_seat_registry

        return len(get_seat_registry().list())
    except Exception as e:  # noqa: BLE001 - a reminder, not a check
        logger.warning("data_migration_seat_count_failed", error=str(e), error_type=type(e).__name__)
        return -1


def _run_one(migration: DataMigration, ctx: MigrationContext, apply: bool) -> List[Report]:
    started = time.perf_counter()
    logger.info("data_migration_started", migration=migration.id, apply=apply, tenants=ctx.tenants)
    try:
        rows = list(migration.run(ctx, apply))
    except Exception as e:
        logger.error("data_migration_raised", migration=migration.id, apply=apply, error=str(e),
                     error_type=type(e).__name__, exc_info=True)
        raise MigrationFailed(migration.id, f"{type(e).__name__}: {e}") from e
    logger.info("data_migration_finished", migration=migration.id, apply=apply,
                duration_ms=round((time.perf_counter() - started) * 1000), counts=counts(rows))
    return rows


def run_checked(migration: DataMigration, ctx: MigrationContext, apply: bool, *,
                accept_unreadable: bool = False) -> Tuple[List[Report], List[Report]]:
    """Run one migration over ``ctx``: its rows and the unreadable ones among them.

    Raises ``MigrationFailed`` when it raised, or found records it cannot
    read and ``accept_unreadable`` is False. The deploy's run and a
    tenant's catch-up (``catch_up``) both run each migration through here.
    With ``ctx.tenants`` the migration covers those tenants alone
    (``plane_router.covering``): any other may fall asleep meanwhile, and
    reading its Valkey would fail this migration on its ``ASLEEP``.
    """
    from motet.core.distributed.plane_router import covering

    with covering(*ctx.tenants) if ctx.tenants else nullcontext():
        rows = _run_one(migration, ctx, apply)
    unreadable = [r for r in rows if r["status"] == UNREADABLE]
    if unreadable and not accept_unreadable:
        raise MigrationFailed(migration.id, f"{len(unreadable)} record(s) open under no known format; "
                                            f"first: {unreadable[0]['key']}", rows)
    return rows, unreadable


IndexCheck = Callable[[Any, bool, Optional[List[str]]], List[Report]]


def index_checker(check_indexes: Optional[IndexCheck] = None) -> IndexCheck:
    """``check_indexes``, or ``check_search_indexes`` when None."""
    if check_indexes is not None:
        return check_indexes
    from motet.core.data_migrations.search_index_schema import check_search_indexes

    def _check(redis: Any, do: bool, tenants: Optional[List[str]]) -> List[Report]:
        return check_search_indexes(redis, apply=do, tenants=tenants)

    return _check


def run_index_check(check: IndexCheck, redis: Any, apply: bool, tenants: Optional[List[str]]) -> List[Report]:
    """The search index check over ``tenants`` (None: every tenant); raises when an index could not be read."""
    rows = check(redis, apply, tenants)
    unreadable = [r for r in rows if r["status"] == UNREADABLE]
    if unreadable:
        raise MigrationFailed(INDEX_CHECK_ID, f"{len(unreadable)} index(es) could not be read; "
                                              f"first: {unreadable[0]['key']}", rows)
    return rows


def _awake_tenants(asleep: frozenset) -> Optional[List[str]]:
    """Every tenant with a Valkey of its own but ``asleep``, plus the platform's own (whose data is the platform's)."""
    from motet.core.distributed.plane_router import tenants_with_valkeys
    from motet.core.distributed.tenant_keys import PLATFORM_OWN_TENANTS

    mapped = tenants_with_valkeys()
    if mapped is None:
        # A test instance holds every tenant and none sleeps.
        return None
    return sorted((set(mapped) - set(asleep)) | PLATFORM_OWN_TENANTS)


def _default_fingerprint() -> str:
    from motet.core.data_migrations.search_index_schema import schema_fingerprint

    return schema_fingerprint()


def _stamp_generation(ctx: MigrationContext, record: DataMigrationRecord, applied_ids: Iterable[str],
                      fingerprint: str, awake: Optional[List[str]], *, salt: str = "") -> None:
    """Write the stack's generation and stamp it on every awake tenant Valkey with nothing pending.

    The generation is written even when a stamp fails: a tenant that slept
    through this run must not find its older stamp equal to the stack's.
    Raises ``MigrationFailed`` when the generation cannot be written.
    """
    from motet.core.data_migrations.tenant_level import generation, stamp, write_stack_generation
    from motet.core.distributed.plane_router import tenants_with_valkeys
    from motet.core.valkey_gateway.planes import tenant_segment

    gen = generation(applied_ids, fingerprint, salt=salt)
    tenants = awake if awake is not None else sorted(tenants_with_valkeys() or [])
    behind = set(record.pending())
    stamped = 0
    try:
        # Stamps first, the stack's generation last: a tenant is never ahead of a generation not yet written.
        stamped = stamp(ctx.redis, [t for t in tenants if tenant_segment(t) and t not in behind], gen)
    except Exception as exc:
        # A stamp only spares a waking tenant a read of the record; without it the wake reads the record.
        # The run's migrations are recorded either way (e.g. host gateways still on the previous build
        # refuse the stamp key until the deploy reaches them).
        logger.warning("data_migration_generation_stamp_failed", generation=gen, error=str(exc),
                       error_type=type(exc).__name__)
    try:
        write_stack_generation(ctx.redis, gen)
    except Exception as exc:
        # Without the new generation a sleeping tenant's older stamp would pass its wake's one read.
        raise MigrationFailed("generation", f"the stack's migration generation was not written: "
                                            f"{type(exc).__name__}: {exc}") from exc
    logger.info("data_migration_generation_stamped", generation=gen, tenants=stamped, behind=len(behind))


def stack_context(tenants: Optional[List[str]] = None) -> MigrationContext:
    """The stores a run reaches in the platform service: direct Valkey, encryption, artifacts, the vault."""
    from motet.core.artifacts import get_artifact_store
    from motet.core.distributed.redis_manager import get_redis_manager, get_sync_redis_client
    from motet.core.security.encryption_service import get_encryption_service
    from motet.core.security.vault_record import get_vault_record
    from motet.core.security.vault_service import DistributedVaultService

    return MigrationContext(
        redis=get_sync_redis_client("data_migrations"),
        redis_binary=get_redis_manager().get_sync_binary_client("data_migrations_binary"),
        encryption_service=get_encryption_service(),
        artifact_store=get_artifact_store(),
        vault_record=get_vault_record(),
        vault_service=DistributedVaultService(),
        tenants=tenants,
    )


def run_migrations(
    ctx: MigrationContext,
    record: DataMigrationRecord,
    *,
    apply: bool,
    registry: Optional[Sequence[DataMigration]] = None,
    only: Optional[Iterable[str]] = None,
    rerun: Iterable[str] = (),
    accept_unreadable: Iterable[str] = (),
    check_indexes: Optional[IndexCheck] = None,
    phase: Optional[str] = None,
    index_fingerprint: Optional[Callable[[], str]] = None,
) -> RunResult:
    """Plan (``apply=False``) or apply the pending migrations, then the search index check.

    ``phase`` limits the run to that phase's migrations (``expand`` at a
    deploy, ``contract`` after the seat roll); None or ``all`` runs every
    phase, and any other value raises. ``check_indexes(redis, apply,
    tenants)`` is the index check (``check_search_indexes`` by default),
    given the tenants it reaches (None for every one). ``index_fingerprint``
    names the code's index schemas (``search_index_schema.schema_fingerprint``).
    """
    from motet.core.deploy_phases import selected

    phase = selected(phase)
    if registry is None:
        from motet.core.data_migrations import REGISTRY

        registry = REGISTRY
    check = index_checker(check_indexes)
    fingerprint_of = index_fingerprint or _default_fingerprint
    if ctx.tenants:
        # An operator's run for named tenants reaches each of them: a sleeping one is woken first, here,
        # rather than by a wake request its gateway sends to platform workers a deploy may be restarting.
        from motet.core.distributed.tenant_valkey_sleep import wake_asleep, wake_cause

        with wake_cause("data_migrations"):
            woken = wake_asleep(ctx.tenants)
        if woken:
            logger.info("data_migrations_woke_tenant_valkeys", tenants=woken)
    known = {m.id for m in registry}
    for name in [*(only or []), *rerun, *accept_unreadable]:
        if name not in known:
            raise ValueError(f"no stored-data migration {name!r}; known: {', '.join(sorted(known))}")
    wanted = set(only) if only else None
    rerun, accept = set(rerun), set(accept_unreadable)
    result = RunResult(apply=apply)
    # Only an apply over every tenant is the stack's run: it records migrations and the sleeping tenants as
    # pending, and stamps the generation. A plan records nothing; an operator's run for named tenants reaches
    # just them.
    every_tenant = not ctx.tenants
    stack_run = apply and every_tenant

    from contextlib import ExitStack

    from motet.core.distributed.tenant_valkey_sleep import asleep_strict, leaving_asleep, waking

    def _body(scope: ExitStack) -> None:
        try:
            applied = record.applied()
        except DataMigrationRecordMissing as missing:
            if apply:
                raise MigrationFailed("record", str(missing)) from missing
            logger.warning("data_migration_record_missing", note="planning as if nothing were applied")
            applied, result.record_missing = {}, True
        # The set and the seat records both: a tenant either names as asleep is left out, never woken.
        asleep = asleep_strict() if every_tenant else frozenset()
        awake = _awake_tenants(asleep) if asleep else None
        # The tenants the index check reaches: the operator's list, or every awake one. Named, so each one's own
        # Valkey is listed; an unnamed listing is only of the Valkeys this process has reached.
        index_tenants = _awake_tenants(asleep) if every_tenant else ctx.tenants
        if asleep:
            result.asleep = sorted(asleep)
            logger.info("data_migrations_tenants_asleep", tenants=result.asleep,
                        note="their Valkeys are not woken; an apply records what they miss as pending")
        # Tenant work for the tenants it reads: the operator's named ones, or every awake one in a run over all
        # (so one that falls asleep under a migration that takes minutes is woken again). A sleeping tenant is
        # not among them: its logins do not wake it.
        scope.enter_context(waking(*(ctx.tenants or index_tenants or [])))
        for migration in registry:
            if wanted is not None and migration.id not in wanted:
                continue
            if phase is not None and migration.phase != phase:
                continue
            if migration.id in applied and migration.id not in rerun:
                result.skipped.append(migration.id)
                continue
            started = time.perf_counter()
            leaves_asleep = bool(asleep) and migration.reaches_tenant_valkeys
            with leaving_asleep(asleep if leaves_asleep else ()):
                rows, unreadable = run_checked(migration, replace(ctx, tenants=awake) if leaves_asleep else ctx,
                                               apply, accept_unreadable=migration.id in accept)
            result.rows[migration.id] = rows
            if not stack_run:
                continue
            summary = _summary(rows, unreadable)
            if leaves_asleep:
                summary["pending_tenants"] = sorted(asleep)
            record.put(migration.id, motet_version=_motet_version(),
                       duration_ms=round((time.perf_counter() - started) * 1000), report=summary)
            if leaves_asleep:
                record.add_pending(migration.id, asleep)
                result.pending[migration.id] = sorted(asleep)
            result.applied.append(migration.id)
            logger.info("data_migration_recorded", migration=migration.id, accepted_unreadable=len(unreadable),
                        pending_tenants=len(asleep) if leaves_asleep else 0)
        started = time.perf_counter()
        with leaving_asleep(asleep):
            rows = run_index_check(check, ctx.redis, apply, index_tenants)
        result.rows[INDEX_CHECK_ID] = rows
        if not stack_run:
            return
        fingerprint = fingerprint_of()
        last = (applied.get(INDEX_CHECK_ID) or {}).get("report") or {}
        if asleep and last.get("fingerprint") != fingerprint:
            # The code's index schemas changed since the last run (or it never recorded one): each sleeping
            # tenant's indexes still need comparing.
            record.add_pending(INDEX_CHECK_ID, asleep)
            result.pending[INDEX_CHECK_ID] = sorted(asleep)
        record.put(INDEX_CHECK_ID, motet_version=_motet_version(),
                   duration_ms=round((time.perf_counter() - started) * 1000),
                   report={"fingerprint": fingerprint, "counts": counts(rows)})
        applied_ids = (set(applied) | set(result.applied)) - {INDEX_CHECK_ID}
        # A rerun that left sleeping tenants pending applied no new id: salt the generation so their stamps fall behind.
        reran = sorted(m for m in result.pending if m in applied and m != INDEX_CHECK_ID)
        _stamp_generation(ctx, record, applied_ids, fingerprint, awake,
                          salt=f"{','.join(reran)}@{time.time():.0f}" if reran else "")

    try:
        with ExitStack() as scope:
            if apply:
                scope.enter_context(record.locked())
            _body(scope)
    except MigrationFailed as failure:
        result.failure = failure
        if failure.rows is not None:
            result.rows[failure.migration_id] = failure.rows  # the unreadable records the operator looks at
        logger.error("data_migrations_failed", migration=failure.migration_id, reason=failure.reason, apply=apply)
    if apply and result.ok and result.changed():
        result.live_seats = _live_seat_count()
        logger.warning("data_migration_live_seats", seats=result.live_seats,
                       note="seats started before this run keep the old code until they are released")
    return result


__all__ = ["INDEX_CHECK_ID", "REKEY_ID", "IndexCheck", "MigrationFailed", "RunResult", "counts", "index_checker",
           "run_checked", "run_index_check", "run_migrations", "stack_context"]
