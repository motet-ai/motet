"""
Motet - Stored-data migrations: command line

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    ``status`` lists each migration as applied (with when and which
    release) or pending, then the tenants with pending rows. ``behind``
    prints those tenants as one JSON line (``MIGRATIONS_BEHIND {...}``) with
    whether the scheduled catch-up pass will reach them, for
    ``finish-deploy``. ``plan`` is a dry run of the pending migrations and
    the search index check: one line per record that would change, then
    counts per store and status; it changes no record. ``apply`` runs them,
    records each, and rebuilds drifted indexes. The exit status is 1 when a
    migration raised or found records it cannot read.

Dependencies:
    - motet.core.data_migrations.runner: run_migrations
    - motet.core.data_migrations.record: PostgresDataMigrationRecord
    - motet.core.distributed.redis_manager, motet.core.security.encryption_service,
      motet.core.artifacts, motet.core.security.vault_record / vault_service: the stores

Usage:
    python -m motet.core.data_migrations status
    python -m motet.core.data_migrations plan [--only ID] [--rerun ID] [--tenant T] [--phase expand|contract|all]
    python -m motet.core.data_migrations apply [--rerun ID] [--accept-unreadable ID] [--tenant T] [--phase expand|contract|all]
    python -m motet.core.data_migrations catch-up [--tenant T] [--accept-unreadable ID]
    python -m motet.core.data_migrations behind

Notes:
    - Run in the platform service: ``docker-compose run --rm --no-deps -T
      platform python -m motet.core.data_migrations apply`` (the deploy
      does this), or the local stack's ``data-migrations`` service.
    - ``--accept-unreadable ID`` records migration ID as applied although
      it found records it cannot read; their keys go into its report. Use
      it only after looking at those keys.
    - ``--phase`` limits a run to that phase's migrations: a deploy applies
      ``expand``, and ``contract`` once no seat runs the previous build;
      ``all`` (the default) runs every phase.
    - ``--tenant`` limits a plan or an apply to some tenants and wakes those
      that sleep; an apply limited that way records nothing, so the next
      full run still sweeps every tenant.
    - Without it, neither wakes a sleeping tenant: an apply records it as
      pending, a plan names it at the end and does not look at it.
    - ``catch-up`` runs the pending migrations of the named tenants (every
      tenant with pending rows when none is named) now, as the scheduled
      pass does: it wakes a sleeping one, clears its rows as each migration
      succeeds, stamps it when nothing is left and puts it back to sleep.
      ``--accept-unreadable ID`` lets a tenant's migration ID succeed over
      records it cannot read. It waits for the stack's migration lock.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, List, Optional

from motet.core.data_migrations.base import CURRENT, MigrationContext
from motet.core.deploy_phases import CHOICES, PHASE_ALL, selected
from motet.core.data_migrations.runner import RunResult, counts


def _context(tenants: Optional[List[str]]) -> MigrationContext:
    from motet.core.data_migrations.runner import stack_context

    return stack_context(tenants)


def _print_result(result: RunResult, *, limited: bool) -> None:
    for migration_id, rows in result.rows.items():
        changed = [r for r in rows if r["status"] != CURRENT]
        print(f"== {migration_id}: " + (", ".join(f"{k}={v}" for k, v in counts(rows).items()) or "nothing to do"))
        for row in changed:
            extra = " ".join(f"{k}={row[k]}" for k in ("to", "members", "documents", "entries", "missing", "extra",
                                                         "retyped", "source", "scope", "kind", "removed_text", "reason") if k in row)
            print(f"{row['status']}\t{row['store']}\t{row['key']}\t{extra}".rstrip())
    for migration_id in result.skipped:
        print(f"== {migration_id}: already applied")
    if result.record_missing:
        print("note: catalog.data_migrations does not exist yet (the migrator has not run); planned every migration")
    verb = "applied" if result.apply else "dry-run"
    if result.failure is not None:
        print(f"{verb}: FAILED {result.failure.migration_id}: {result.failure.reason}")
        return
    recorded = ", ".join(result.applied) or ("nothing (limited to tenants)" if limited else "nothing new")
    print(f"{verb}: ok" + (f"; recorded {recorded}" if result.apply else ""))
    if result.asleep:
        print(f"note: {len(result.asleep)} tenant(s) slept through this run and were not "
              + ("woken: " if result.apply else "looked at (--tenant wakes and plans one): ")
              + ", ".join(result.asleep))
        for migration_id, tenants in result.pending.items():
            print(f"pending\t{migration_id}\t{len(tenants)} tenant(s)")
    if result.live_seats:
        print(f"note: {result.live_seats} seat(s) are registered; seats started before this deploy keep the old "
              "code until they are released")


def _catch_up(record: Any, tenants: Optional[List[str]], accept_unreadable: List[str]) -> int:
    """Run each named tenant's pending migrations now (all tenants with pending rows when none is named)."""
    from motet.core.data_migrations.catch_up import catch_up_tenant

    names = tenants or sorted(record.pending())
    if not names:
        print("catch-up: no tenant has pending migrations")
        return 0
    status = 0
    with record.locked():
        for tenant_id in names:
            done = catch_up_tenant(_context([tenant_id]), record, tenant_id, accept_unreadable=accept_unreadable)
            if done.skipped:
                print(f"{tenant_id}\tskipped\t{done.skipped}")
                status = 1
            elif done.failure is not None:
                print(f"{tenant_id}\tFAILED {done.failure.migration_id}: {done.failure.reason}\tleft: "
                      + (", ".join(done.left) or "nothing"))
                status = 1
            else:
                print(f"{tenant_id}\tok\tran: {', '.join(done.ran) or 'nothing'}"
                      + (f"\tasleep again: {done.reslept}" if done.reslept else ""))
    return status


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m motet.core.data_migrations",
                                     description="Stored-data migrations: status, plan, apply, catch-up, behind")
    parser.add_argument("action", choices=("status", "plan", "apply", "catch-up", "behind"))
    parser.add_argument("--only", action="append", default=None, help="Only this migration (repeatable).")
    parser.add_argument("--rerun", action="append", default=[], help="Run this applied migration again.")
    parser.add_argument("--accept-unreadable", action="append", default=[],
                        help="Record this migration although it found records it cannot read.")
    parser.add_argument("--tenant", action="append", default=None, help="Only this tenant (repeatable).")
    parser.add_argument("--phase", choices=CHOICES, default=PHASE_ALL,
                        help="Only this phase's migrations: expand (a deploy), contract (after the seat roll) "
                             "or all (default).")
    args = parser.parse_args(argv)

    from motet.core.data_migrations import REGISTRY
    from motet.core.data_migrations.record import PostgresDataMigrationRecord
    from motet.core.data_migrations.runner import run_migrations

    record = PostgresDataMigrationRecord()
    if args.action == "status":
        applied = record.applied()
        for migration in REGISTRY:
            row: Optional[Any] = applied.get(migration.id)
            state = f"applied {row['applied_at']} ({row['motet_version'] or 'unknown release'})" if row else "pending"
            print(f"{migration.id}\t{migration.phase}\t{state}\t{migration.description}")
        for tenant_id, ids in record.pending().items():
            print(f"pending\t{tenant_id}\t{', '.join(ids)}")
        return 0
    if args.action == "behind":
        from motet.core.data_migrations.catch_up import BEHIND_MARKER, behind_report
        from motet.core.distributed.redis_manager import get_sync_redis_client

        print(f"{BEHIND_MARKER} " + json.dumps(behind_report(record, get_sync_redis_client("data_migrations"))))
        return 0
    if args.action == "catch-up":
        return _catch_up(record, args.tenant, args.accept_unreadable)
    result = run_migrations(_context(args.tenant), record, apply=args.action == "apply", only=args.only,
                            rerun=args.rerun, accept_unreadable=args.accept_unreadable, phase=selected(args.phase))
    _print_result(result, limited=bool(args.tenant))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
