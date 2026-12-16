"""
Motet - Stored-data migration 0035: released seat records say what they keep

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    A released seat's record is ``hibernated`` only when its memory is on a
    shelf; a seat that keeps only its named volume (a workspace, a tenant
    Valkey) is ``stopped``, and any other released seat is discarded. This
    rewrites the ``hibernated`` records that keep no memory:

    - On a backend that hibernates (Firecracker): a workspace or tenant
      Valkey whose record names no warm version of its volume (it names the
      golden it started from) becomes ``stopped``.
    - On a backend that does not (Docker): a workspace or tenant Valkey
      becomes ``stopped``, naming its stopped container in
      ``fields["container"]``; any other seat's container is removed and its
      record goes (``discard_seat``), which is what its next start, minting
      it under a fresh lease, would do anyway.

Dependencies:
    - motet.core.distributed.seats.registry: ``get_seat_registry``, ``mark_stopped``
    - motet.core.distributed.seats.backends: ``get_lifecycle_backend``, ``Capability``
    - motet.core.distributed.seats.roles: ``volume_for``, ``is_fresh_workspace``

Usage:
    python -m motet.core.data_migrations plan --only 0035_seat_released_records
    python -m motet.core.data_migrations apply

Notes:
    - Report rows are keyed ``{tenant}:{seat_id}`` and name the seat, its
      role and what was done (``stopped`` or ``discarded``). A second run
      finds nothing to rewrite.
    - Runs in the expand phase, before the roll. Migration 0036 runs the
      same rewrite in the contract phase, for records the previous build
      wrote while the roll ran.
    - Platform data only: seat records live in the platform's Valkey.
"""

from __future__ import annotations

from typing import Any, List

from motet.core.data_migrations.base import PHASE_EXPAND, DataMigration, MigrationContext, Report

MIGRATION_ID = "0035_seat_released_records"


def _keeps_memory(record: Any) -> bool:
    """A hibernated volume seat's record names a warm version of its volume (``{role}-{volume_id}-<ts>``), not a golden."""
    from motet.core.distributed.seats.roles import snapshot_alias, volume_for

    return bool(record.snapshot_id) and snapshot_alias(record.snapshot_id) == f"{record.role}-{volume_for(record)}"


def rewrite_released_records(ctx: MigrationContext, apply: bool) -> List[Report]:
    """One row per ``hibernated`` record that keeps no memory (only ``ctx.tenants`` when given); rewritten when ``apply``."""
    from motet.core.distributed.seats.backends import Capability, get_lifecycle_backend
    from motet.core.distributed.seats.registry import STATE_HIBERNATED, get_seat_registry
    from motet.core.distributed.seats.roles import is_fresh_workspace, volume_for

    registry = get_seat_registry()
    backend = get_lifecycle_backend()
    hibernates = Capability.HIBERNATE in backend.capabilities
    reports: List[Report] = []
    for record in sorted(registry.list(state=STATE_HIBERNATED), key=lambda r: r.seat_id):
        if ctx.tenants is not None and record.tenant_id not in ctx.tenants:
            continue
        keeps_volume = bool(volume_for(record)) and not is_fresh_workspace(record)
        if hibernates and (not keeps_volume or _keeps_memory(record)):
            continue  # a warm version on the shelf: hibernated is right
        action = "stopped" if keeps_volume else "discarded"
        report: Report = {"store": "seats", "key": f"{record.tenant_id}:{record.seat_id}", "seat_id": record.seat_id,
                          "role": record.role, "tenant_id": record.tenant_id, "snapshot_id": record.snapshot_id}
        if not apply:
            report["status"] = f"would_be_{action}"
            reports.append(report)
            continue
        if action == "stopped":
            fields = None if hibernates or not record.snapshot_id else {"container": record.snapshot_id}
            changed = registry.mark_stopped(record.seat_id, record.snapshot_id, fields=fields)
            report["status"] = "stopped" if changed is not None else "unchanged: it woke or moved on"
        else:
            answer = backend.discard_seat(record.seat_id)
            report["status"] = "discarded" if answer.get("success") else "error"
            if not answer.get("success"):
                report["error"] = str(answer.get("error") or "discard failed")
        reports.append(report)
    return reports


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Hibernated seat records that keep no memory become stopped (a volume seat) or are discarded",
    run=rewrite_released_records,
    phase=PHASE_EXPAND,
    reaches_tenant_valkeys=False,
)
