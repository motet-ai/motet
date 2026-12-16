"""
Motet - Stored-data migration 0031: tenant Valkey map entries hold only the class and the sealed password

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    A tenant's map entry (``motet:tenant:valkey:{T}``) holds what its
    Valkey seat's record does not: the size class the tenant needs and the
    password sealed under the stack's tenant Valkey key. Where the Valkey
    serves (its host, its service address and its host's gateway) is read
    from the seat record (``tenant_valkeys.read_entry``). This migration
    rewrites each entry that still carries the seat, host and addresses to
    those two fields.

Dependencies:
    - motet.core.distributed.tenant_valkeys: the map key, ``ENTRY_FIELDS``, ``TenantValkey.resolve``
    - motet.core.distributed.seats.registry: the seat record key

Usage:
    python -m motet.core.data_migrations plan --only 0031_tenant_valkey_map_slim
    python -m motet.core.data_migrations apply --phase contract

Notes:
    - Runs in the contract phase: the previous build reads the address
      from the entry, so the entry keeps it until no seat runs that build.
      ``0030`` (expand) has put the entry's gateway on each seat's record.
    - An entry is rewritten only when its seat's record says where the
      Valkey serves, with a gateway wherever the entry had one; otherwise
      its row is ``unreadable`` (the record would not replace what the entry
      held) and the run fails, so nothing a fleet process needs is dropped.
    - Report rows: one per mapped tenant, ``slimmed`` (``would_slim``) or
      ``current``. A second run finds each ``current``.
"""

from __future__ import annotations

import json
from typing import Any, List, Optional

from motet.core.data_migrations.base import CURRENT, PHASE_CONTRACT, UNREADABLE, DataMigration, MigrationContext, Report

MIGRATION_ID = "0031_tenant_valkey_map_slim"
_STORE = "tenant_valkey_map"


def _text(raw: Any) -> Optional[str]:
    return raw.decode() if isinstance(raw, bytes) else raw


def slim(redis: Any, *, apply: bool, tenants: Optional[List[str]] = None) -> List[Report]:
    """Rewrite each full map entry to its class and sealed password (``apply``), once its seat's record holds the rest."""
    from motet.core.distributed.seats.registry import record_key
    from motet.core.distributed.seats.roles import valkey_seat_id
    from motet.core.distributed.tenant_keys import product_key
    from motet.core.distributed.tenant_valkeys import ENTRY_FIELDS, TenantValkey, TenantValkeyMapUnreadable, map_key

    prefix = product_key("tenant:valkey:")
    mapped = sorted(str(_text(k))[len(prefix):] for k in redis.scan_iter(match=f"{prefix}*", count=500))
    reports: List[Report] = []
    for tid in mapped:
        if tenants and tid not in tenants:
            continue
        key = map_key(tid)
        raw_entry, raw_record = (_text(v) for v in redis.mget([key, record_key(valkey_seat_id(tid))]))
        row: Report = {"store": _STORE, "key": key, "status": CURRENT}
        try:
            stored = json.loads(raw_entry or "{}")
            if set(stored) == set(ENTRY_FIELDS):
                reports.append(row)
                continue
            entry = TenantValkey.resolve(tid, raw_entry, raw_record)
        except (ValueError, TenantValkeyMapUnreadable) as exc:
            reports.append({**row, "status": UNREADABLE, "reason": str(exc)})
            continue
        if not entry.recorded:
            reports.append({**row, "status": UNREADABLE, "reason": f"seat {entry.seat_id} has no record naming its address"})
            continue
        if stored.get("gateway_host") and not entry.gateway_host:
            reports.append({**row, "status": UNREADABLE, "reason": f"seat {entry.seat_id}'s record names no gateway"})
            continue
        row.update(status="slimmed" if apply else "would_slim", host_id=entry.host_id)
        if apply:
            redis.set(key, entry.entry_json())
        reports.append(row)
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every full tenant Valkey map entry slimmed, when ``apply``."""
    return slim(ctx.redis, apply=apply, tenants=ctx.tenants)


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Tenant Valkey map entries keep only the size class and the sealed password; the seat record says "
                "where the Valkey serves",
    run=run,
    phase=PHASE_CONTRACT,
)
