"""
Motet - Stored-data migration 0010: seat ids name their role

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    A seat id starts with the role the seat serves (``core_``, ``media_``,
    ``bundle_``, ``mcp_``, ``manager_``, ``broker_``, ``workspace_``;
    ``motet.core.workers.worker_utils.ROLE_PREFIXES``), and routing takes
    only such ids as a worker's. A seat recorded under any other id cannot
    be routed to, woken or verified, so this migration retires each one:
    its registry record goes (``record_discard``: the lease dies, the seats it
    owned are retired with it) and the snapshot inventory rows naming it
    are marked gone. A seat the host still runs is then unknown to the
    registry and the reconcile stops it; the tenant's next request wakes a
    seat under a role-named id. Usage and audit rows keep the old ids as
    history.

Dependencies:
    - motet.core.distributed.seats.registry: ``get_seat_registry``
    - motet.core.distributed.seats.snapshot_record: ``get_seat_snapshot_record``
    - motet.core.workers.worker_utils: ``is_valid_worker_id``

Usage:
    python -m motet.core.data_migrations plan --only 0010_seat_ids_by_role
    python -m motet.core.data_migrations apply

Notes:
    - Report rows are keyed ``{tenant}:{seat_id}`` (so the runner counts
      them per tenant) and name the seat id, role, tenant, state and how
      many inventory rows went with it. A second run finds no such record.
    - This is a cut, not a rename: every seat under an old id restarts
      once. It runs in the deploy's expand phase, before the roll.
"""

from __future__ import annotations

import time
from typing import List

from motet.core.data_migrations.base import DataMigration, MigrationContext, Report

MIGRATION_ID = "0010_seat_ids_by_role"


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """One row per seat record whose id names no role (only ``ctx.tenants`` when given); each is retired when ``apply``."""
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.seats.snapshot_record import get_seat_snapshot_record
    from motet.core.workers.worker_utils import is_valid_worker_id

    registry = get_seat_registry()
    inventory = get_seat_snapshot_record()
    now = time.time()
    reports: List[Report] = []
    for record in sorted(registry.list(), key=lambda r: r.seat_id):
        if is_valid_worker_id(record.seat_id):
            continue
        if ctx.tenants is not None and record.tenant_id not in ctx.tenants:
            continue
        rows = [r for r in inventory.list(tenant_id=record.tenant_id or None, role=record.role)
                if getattr(r, "seat_id", "") == record.seat_id and not getattr(r, "gone_at", None)]
        report: Report = {"store": "seats", "key": f"{record.tenant_id}:{record.seat_id}", "seat_id": record.seat_id,
                          "role": record.role, "tenant_id": record.tenant_id, "state": record.state,
                          "snapshots": len(rows)}
        if apply:
            owned = registry.record_discard(record.seat_id)
            if rows:
                inventory.mark_gone([(r.snapshot_id, r.host_id) for r in rows], now)
            report["status"] = "retired"
            report["owned_retired"] = owned
        else:
            report["status"] = "would_retire"
        reports.append(report)
    return reports


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Retire every seat recorded under an id that does not name its role",
    run=run,
)
