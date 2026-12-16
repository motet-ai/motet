"""
Motet - Stored-data migration 0014: working memory retired

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    Memory has three layers: episodes, summaries and facts. The working
    tier (scope ``working``, tag ``wm``, one turn's scratch) is gone: no
    row is written to it and nothing reads it. This migration deletes the
    rows still filed under it and the ``idx:working`` index of every
    project, through the memory store (``RedisStore.delete``: the row, its
    index entries and the change-log tombstone), so the platform's record
    forgets them too. A project with no such index or rows is current.

Dependencies:
    - motet.core.memory.redis_store: ``RedisStore`` (delete with tombstone)

Usage:
    python -m motet.core.data_migrations plan --only 0014_working_memory_retired
    python -m motet.core.data_migrations apply

Notes:
    - Report rows are keyed by the index key (``{tenant}:mem:{project}:idx:working``)
      and count the rows the index named. A second run finds every project
      current.
    - Runs in the expand phase.
"""

from __future__ import annotations

from typing import Any, Iterable, List, Optional

from motet.core.data_migrations.base import CURRENT, DataMigration, MigrationContext, Report
from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

MIGRATION_ID = "0014_working_memory_retired"

INDEX_SUFFIX = ":idx:working"


def retire_working_rows(redis: Any, encryption_service: Any, *, tenants: Optional[Iterable[str]] = None,
                        apply: bool) -> List[Report]:
    """Every project's working index and the rows it names are deleted; one report row per project."""
    from motet.core.memory.redis_store import RedisStore

    wanted = set(tenants) if tenants else None
    reports: List[Report] = []
    for raw in scan_each_tenant(redis, f"mem:*{INDEX_SUFFIX}", platform=True, count=1000):
        key = redis_text(raw)
        tenant_id, _, rest = key.partition(":mem:")
        project_id = rest[: -len(INDEX_SUFFIX)]
        if wanted is not None and tenant_id not in wanted:
            continue
        ids = [redis_text(m) for m in redis.zrange(key, 0, -1)]
        if apply:
            store = RedisStore(redis, project_id=project_id, tenant_id=tenant_id, encryption_service=encryption_service)
            deleted = sum(1 for item_id in ids if store.delete(item_id))
            redis.delete(key)
            reports.append({"store": "memory", "key": key, "status": "retired", "rows": len(ids), "deleted": deleted})
        else:
            reports.append({"store": "memory", "key": key, "status": "would_retire", "rows": len(ids)})
    if not reports:
        reports.append({"store": "memory", "key": "*:mem:*" + INDEX_SUFFIX, "status": CURRENT, "rows": 0})
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every project's working index in every tenant (or ``ctx.tenants``); retired when ``apply``."""
    return retire_working_rows(ctx.redis, ctx.encryption_service, tenants=ctx.tenants, apply=apply)


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Delete the retired working-memory tier: each project's idx:working and the rows it names",
    run=run,
)
