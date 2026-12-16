"""
Motet - Stored-data migration 0033: schedules of an unsupported type deleted

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    A schedule is ``immediate``, ``delayed`` or ``recurring``. The CHECK
    ``schedules_supported_type`` on ``catalog.schedules`` refuses any other
    type on insert and update, but it was added ``NOT VALID``, so rows
    written before it (``conditional`` schedules, which never fired) can
    still be there. This migration deletes every row whose type is not one
    of the three, and takes each one's member out of the due set
    (``motet:schedules:due``). The platform migration
    ``0042_schedules_type_validated`` then validates the CHECK.

Dependencies:
    - motet.core.records.catalog: the catalog pool (``catalog_rw`` may delete rows)
    - motet.core.orchestration.scheduling.due: the due set's key

Usage:
    python -m motet.core.data_migrations plan --only 0033_conditional_schedules
    python -m motet.core.data_migrations apply --phase expand

Notes:
    - Expand phase: the previous build reads such a row as absent and
      cannot write one (the CHECK binds every insert and update), so
      deleting it changes nothing that build sees, and no row comes back
      after the run. Running it in expand clears the rows soon after the
      new platform starts; the new platform reads every row it finds.
    - The CHECK is validated by the platform migration on the
      ``contract`` branch, not here: ``ALTER TABLE`` needs the table's
      owner (the migrator), and ``catalog_rw`` holds row privileges only.
    - Platform data only (``reaches_tenant_valkeys=False``): the record is
      in Postgres and the due set in the platform Valkey.
    - Report rows: one per deleted schedule (``store`` ``catalog.schedules``,
      ``key`` the schedule id, with its tenant and type). A second run
      finds nothing.
"""

from __future__ import annotations

from typing import Any, Dict, List

import structlog

from motet.core.data_migrations.base import PHASE_EXPAND, DataMigration, MigrationContext, Report

logger = structlog.get_logger(__name__)

MIGRATION_ID = "0033_conditional_schedules"

TABLE = "catalog.schedules"
# The types ``schedules_supported_type`` allows.
SUPPORTED_TYPES = ("immediate", "delayed", "recurring")


def unsupported_rows(pool: Any, *, apply: bool) -> List[Report]:
    """Rows of ``catalog.schedules`` whose type is not supported; deleted when ``apply``."""
    supported = list(SUPPORTED_TYPES)

    def _fn(cur: Any) -> List[Report]:
        with cur.connection.transaction():
            cur.execute(f"SELECT schedule_id, tenant_id, schedule_type FROM {TABLE} "
                        "WHERE schedule_type <> ALL(%s) ORDER BY schedule_id", (supported,))
            found = [(str(sid), str(tenant), str(kind)) for sid, tenant, kind in cur.fetchall()]
            if apply and found:
                cur.execute(f"DELETE FROM {TABLE} WHERE schedule_id = ANY(%s) AND schedule_type <> ALL(%s)",
                            ([sid for sid, _, _ in found], supported))
        return [{"store": TABLE, "key": sid, "tenant_id": tenant, "schedule_type": kind,
                 "status": "deleted" if apply else "would_delete"} for sid, tenant, kind in found]

    reports: List[Report] = pool.run("data_migration_0033_schedules", _fn)
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Schedules of an unsupported type and their due-set members; deleted when ``apply``."""
    from motet.core.orchestration.scheduling.due import DUE_KEY
    from motet.core.records.catalog import catalog_pool

    extra: Dict[str, Any] = dict(ctx.extra or {})
    pool = extra.get("catalog_pool") or catalog_pool()
    reports = unsupported_rows(pool, apply=apply)
    if apply and reports:
        # After the rows are gone: a member left behind by a failure here reads as no schedule and leaves on the
        # due check that finds it.
        ctx.redis.zrem(DUE_KEY, *[r["key"] for r in reports])
    if reports:
        logger.warning("data_migration_unsupported_schedules", apply=apply,
                       schedule_ids=[r["key"] for r in reports])
    return reports


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Delete schedules of an unsupported type (conditional) and their due-set members",
    run=run,
    phase=PHASE_EXPAND,
    reaches_tenant_valkeys=False,
)
