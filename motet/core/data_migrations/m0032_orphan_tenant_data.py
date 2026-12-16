"""
Motet - Stored-data migration 0032: the platform keys and tenant Valkeys of owners that are not tenants removed

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    A tenant is one with a row in ``catalog.tenants`` (and the platform).
    Platform keys and tenant Valkeys that name any other owner are
    leftovers of tenants deleted before the delete cleared everything, or
    of registry writes for owners that were never tenants. This migration
    removes them:

    - the platform keys that name such an owner: its member in the
      install, publisher and image-owner sets and its field in every
      install index, with the rest ``purge_platform_keys`` clears;
    - a tenant Valkey the map still holds for one: the Valkey, its map
      entry, password row and sleep markers (``discard_tenant_valkey``).

    The catalog's own rows for such owners (the bundle registry and the
    bundle revision) are platform migration ``0044_bundle_owner_fk``'s,
    which deletes them and adds the foreign keys that keep them out.

Dependencies:
    - motet.core.records.catalog: the catalog pool (the tenant list)
    - motet.core.bundles.bundle_registry: the install, publisher and image-owner sets
    - motet.core.distributed.tenant_valkeys: the tenant Valkey map
    - motet.core.tenancy.tenant_purge: purge_platform_keys, discard_tenant_valkey

Usage:
    python -m motet.core.data_migrations plan --only 0032_orphan_tenant_data
    python -m motet.core.data_migrations apply --phase contract

Notes:
    - Contract phase: ``finish-deploy`` runs it once no seat runs the
      previous build, after the contract platform migrations.
    - Platform data only (``reaches_tenant_valkeys=False``): a sleeping
      tenant does not hold it back.
    - Report rows: one per orphan owner's platform keys and per orphan
      tenant Valkey. A second run finds nothing.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Set

import structlog

from motet.core.data_migrations.base import PHASE_CONTRACT, DataMigration, MigrationContext, Report
from motet.core.distributed.tenant_keys import PLATFORM_OWN_TENANTS

logger = structlog.get_logger(__name__)

MIGRATION_ID = "0032_orphan_tenant_data"


def _set_members(redis: Any) -> Set[str]:
    from motet.core.bundles.bundle_registry import (
        IMAGE_OWNERS_INDEX, INSTALL_INDEX, INSTALL_INDEX_TENANTS, PUBLISHERS_INDEX,
    )
    from motet.core.distributed.tenant_keys import product_key
    from motet.core.utils.redis_decode import redis_text

    owners: Set[str] = set()
    for index in (INSTALL_INDEX_TENANTS, PUBLISHERS_INDEX, IMAGE_OWNERS_INDEX):
        owners |= {redis_text(o) for o in (redis.smembers(product_key(index)) or set())}
    for key in redis.scan_iter(match=product_key(f"{INSTALL_INDEX}*"), count=500):
        name = redis_text(key)
        if redis_text(redis.type(name)) == "hash":
            owners |= {redis_text(f) for f in (redis.hkeys(name) or [])}
    return owners


def platform_orphans(redis: Any, tenants: Set[str], *, apply: bool,
                     mapped: Optional[List[str]] = None,
                     purge: Optional[Callable[[Any, str], Any]] = None,
                     discard: Optional[Callable[[str], Any]] = None) -> List[Report]:
    """Platform keys and tenant Valkeys naming owners that are not tenants; removed when ``apply``."""
    from motet.core.distributed.plane_router import test_instance_url
    from motet.core.tenancy import tenant_purge

    purge = purge or tenant_purge.purge_platform_keys
    discard = discard or tenant_purge.discard_tenant_valkey
    known = tenants | PLATFORM_OWN_TENANTS
    if mapped is None:
        from motet.core.distributed.tenant_valkeys import mapped_tenants

        mapped = [] if test_instance_url() else mapped_tenants()
    reports: List[Report] = []
    for owner in sorted(_set_members(redis) - known):
        reports.append({"store": "platform_keys", "key": owner, "status": "purged" if apply else "would_purge"})
        if apply:
            purge(redis, owner)
    for tenant in sorted(set(mapped) - known):
        reports.append({"store": "tenant_valkey", "key": tenant, "status": "discarded" if apply else "would_discard"})
        if apply:
            discard(tenant)
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Platform keys and tenant Valkeys of owners that are not tenants; removed when ``apply``."""
    from motet.core.records.catalog import catalog_pool

    extra: Dict[str, Any] = dict(ctx.extra or {})
    pool = extra.get("catalog_pool") or catalog_pool()

    def _tenants(cur: Any) -> Set[str]:
        cur.execute("SELECT tenant_id FROM catalog.tenants")
        return {str(t) for (t,) in cur.fetchall()}

    tenants = pool.run("data_migration_0032_tenants", _tenants)
    reports = platform_orphans(ctx.redis, tenants, apply=apply, mapped=extra.get("mapped"),
                                purge=extra.get("purge"), discard=extra.get("discard"))
    if reports:
        logger.warning("data_migration_orphan_tenant_data", apply=apply, owners=sorted({r["key"] for r in reports}))
    return reports


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Remove the platform keys and tenant Valkeys of owners that are not tenants",
    run=run,
    phase=PHASE_CONTRACT,
    reaches_tenant_valkeys=False,
)
