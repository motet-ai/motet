"""
Motet - Stored-data migration 0025: every live device in its organization's device index

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    An organization's admin lists its devices from
    ``{T}:device_registry:all``, which the registry keeps beside each
    person's index (``{T}:device_registry:index:{principal}``) when a
    device is registered or revoked. This migration puts every device a
    person's index holds, and whose record is not revoked, into its
    organization's set. A device already there is current; an index entry
    with no record is reported unreadable and left out.

Dependencies:
    - motet.core.devices.registry: the key names

Usage:
    python -m motet.core.data_migrations plan --only 0025_organization_device_index
    python -m motet.core.data_migrations apply

Notes:
    - One report row per organization with devices. A second run finds
      every organization current.
    - Runs in the expand phase: a device registered on the previous build
      before this runs is added by it; one registered after the deploy is
      added by the registry itself.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Set

from motet.core.data_migrations.base import CURRENT, UNREADABLE, DataMigration, MigrationContext, Report
from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

MIGRATION_ID = "0025_organization_device_index"
_INDEX = ":device_registry:index:"


def index_devices(redis: Any, *, tenants: Optional[Iterable[str]] = None, apply: bool) -> List[Report]:
    """Every live device of every person's index in its organization's set; one report row per organization."""
    from motet.core.devices.registry import DeviceRegistry

    wanted = set(tenants) if tenants else None
    found: Dict[str, Set[str]] = defaultdict(set)
    orphans: Dict[str, Set[str]] = defaultdict(set)
    for raw in scan_each_tenant(redis, f"{_INDEX.strip(':')}:*", platform=True, count=1000):
        key = redis_text(raw)
        tenant_id = key.split(_INDEX, 1)[0]
        if not tenant_id or (wanted is not None and tenant_id not in wanted):
            continue
        for member in redis.smembers(key) or set():
            device_id = redis_text(member)
            revoked = redis.hget(DeviceRegistry._key(tenant_id, "meta", device_id), "revoked")
            if revoked is None:
                orphans[tenant_id].add(device_id)
            elif redis_text(revoked) != "true":
                found[tenant_id].add(device_id)
    reports: List[Report] = []
    for tenant_id in sorted(set(found) | set(orphans)):
        if orphans[tenant_id]:
            reports.append({"store": "device_index", "key": tenant_id, "status": UNREADABLE,
                            "reason": f"index entries with no record: {len(orphans[tenant_id])}"})
        org_key = DeviceRegistry.organization_key(tenant_id)
        held = {redis_text(m) for m in (redis.smembers(org_key) or set())}
        absent = sorted(found[tenant_id] - held)
        if not absent:
            if found[tenant_id]:
                reports.append({"store": "device_index", "key": tenant_id, "status": CURRENT})
            continue
        if apply:
            redis.sadd(org_key, *absent)
        reports.append({"store": "device_index", "key": tenant_id, "status": "indexed" if apply else "would_index",
                        "devices": len(absent)})
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every organization (or ``ctx.tenants``); its live devices added to its device index when ``apply``."""
    return index_devices(ctx.redis, tenants=ctx.tenants, apply=apply)


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Put every live device in its organization's device index (the admin's device listing)",
    run=run,
)
