"""
Motet - Stored-data migration 0030: each tenant Valkey seat's record names its host's gateway

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    Where a tenant's Valkey serves is read from its seat's record: its host,
    its service address and its host's gateway (``gateway_host``,
    ``gateway_port``, ``gateway_db``), where every platform process reaches
    it. A seat started before its host had a fleet gateway carries no
    gateway on its record; the tenant's map entry does. This migration puts
    the entry's gateway on each such record, so ``tenant_valkeys.read_entry``
    finds it there.

Dependencies:
    - motet.core.distributed.seats.registry: ``add_missing_fields`` (compare-and-swap on the record)
    - motet.core.distributed.tenant_valkeys: the map key
    - motet.core.distributed.seats.roles: ``valkey_seat_id``

Usage:
    python -m motet.core.data_migrations plan --only 0030_tenant_valkey_gateway_on_seat_records
    python -m motet.core.data_migrations apply --phase expand

Notes:
    - Runs in the expand phase: the previous build reads the gateway from
      the map entry and ignores the record's, and the new build reads the
      record's before ``0031`` slims the entries.
    - A record that names a gateway keeps it (a seat's start writes the one
      its host answered); a record on another host than the entry names is
      ``unreadable``, since the entry's gateway is not its host's.
    - Report rows: one per mapped tenant whose entry names a gateway,
      ``recorded`` (``would_record``) or ``current``. A second run finds each
      ``current``.
"""

from __future__ import annotations

import json
from typing import Any, List, Optional

from motet.core.data_migrations.base import CURRENT, PHASE_EXPAND, UNREADABLE, DataMigration, MigrationContext, Report

MIGRATION_ID = "0030_tenant_valkey_gateway_on_seat_records"
_STORE = "seat_records"
_GATEWAY_FIELDS = ("gateway_host", "gateway_port", "gateway_db")


def _text(raw: Any) -> Optional[str]:
    return raw.decode() if isinstance(raw, bytes) else raw


def record_gateways(redis: Any, *, apply: bool, tenants: Optional[List[str]] = None, registry: Any = None) -> List[Report]:
    """Put each map entry's gateway on its Valkey seat's record where the record names none (``apply``)."""
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.seats.roles import valkey_seat_id
    from motet.core.distributed.tenant_keys import product_key
    from motet.core.distributed.tenant_valkeys import map_key

    registry = registry or get_seat_registry()
    prefix = product_key("tenant:valkey:")
    mapped = sorted(str(_text(k))[len(prefix):] for k in redis.scan_iter(match=f"{prefix}*", count=500))
    reports: List[Report] = []
    for tid in mapped:
        if tenants and tid not in tenants:
            continue
        try:
            entry = json.loads(_text(redis.get(map_key(tid))) or "{}")
        except ValueError as exc:
            reports.append({"store": _STORE, "key": map_key(tid), "status": UNREADABLE, "reason": str(exc)})
            continue
        if not entry.get("gateway_host"):
            continue
        seat_id = valkey_seat_id(tid)
        row: Report = {"store": _STORE, "key": seat_id, "status": CURRENT}
        record = registry.get(seat_id)
        if record is None or (record.fields or {}).get("gateway_host"):
            reports.append(row)
            continue
        if record.host_id != entry.get("host_id"):
            reports.append({**row, "status": UNREADABLE,
                            "reason": f"the record is on {record.host_id}, the entry names {entry.get('host_id')}"})
            continue
        gateway = {k: str(entry.get(k) if entry.get(k) is not None else "") for k in _GATEWAY_FIELDS}
        row.update(status="recorded" if apply else "would_record", gateway=f"{gateway['gateway_host']}:{gateway['gateway_port']}")
        if apply:
            registry.add_missing_fields(seat_id, gateway)
        reports.append(row)
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Each Valkey seat record without a gateway given its map entry's, when ``apply``."""
    return record_gateways(ctx.redis, apply=apply, tenants=ctx.tenants, registry=(ctx.extra or {}).get("registry"))


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Each tenant Valkey seat's record names its host's gateway, from the tenant's map entry",
    run=run,
    phase=PHASE_EXPAND,
)
