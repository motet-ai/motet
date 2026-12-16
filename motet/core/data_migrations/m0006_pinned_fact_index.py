"""
Motet - Stored-data migration 0006: pinned facts get their own index

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    Every turn injects its owner's pinned facts, which the turn reads from
    the pinned indexes: a principal's current pinned facts from a trusted
    source in ``principal:<id>:pinned:idx``, the project's in
    ``idx:project_pinned_facts`` (``RedisStore.pinned_facts``). A write
    files a fact there; this migration files the facts stored before the
    indexes existed. Each such fact is written back through
    ``RedisStore.upsert``, still sealed, so the index entry and the change
    log's index list follow (a rebuild after a loss restores the entry).

Dependencies:
    - motet.core.data_migrations.m0002_fact_record: the memory item key scan
    - motet.core.memory.redis_store: memory items, their indexes and change log
    - motet.core.security.record_errors: RecordUnreadable

Usage:
    python -m motet.core.data_migrations plan --only 0006_pinned_fact_index
    python -m motet.core.data_migrations apply

Notes:
    - A fact already in its owner's pinned index is ``current``, so a
      second run reports every row ``current``.
    - Report rows name the key, the fact's kind and source, never its text.
    - ``file_in_owner_index`` files a fact in any owner index
      (``PINNED_INDEX`` here, ``INSTRUCTION_INDEX`` for migration 0028).
    - A row that does not decrypt is reported ``unreadable`` and left in
      place; an outage fails the run.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from motet.core.data_migrations.base import CURRENT, UNREADABLE, DataMigration, MigrationContext, Report
from motet.core.data_migrations.m0002_fact_record import _tenant_and_logical, memory_item_keys
from motet.core.memory.facts import PINNED_INDEX, OwnerIndex

MIGRATION_ID = "0006_pinned_fact_index"


def file_in_owner_index(redis: Any, key: str, encryption_service: Any, *, apply: bool,
                        stores: Dict[Tuple[str, str], Any], owner: OwnerIndex) -> Report:
    """One memory item hash: a fact that belongs in its ``owner`` index and is missing there is filed there."""
    from motet.core.distributed.tenant_keys import tenant_key
    from motet.core.memory.redis_store import RedisStore
    from motet.core.security.record_errors import RecordUnreadable

    tenant_id, logical = _tenant_and_logical(key)
    project_id = logical.split(":")[1]
    item_id = logical.split(":", 2)[2]
    store = stores.get((tenant_id, project_id))
    if store is None:
        store = RedisStore(redis, project_id=project_id, tenant_id=tenant_id, encryption_service=encryption_service)
        stores[(tenant_id, project_id)] = store
    try:
        item = store.get(item_id)
    except RecordUnreadable as exc:
        return {"store": "memory", "key": key, "status": UNREADABLE, "reason": str(exc)}
    record = item.fact if item is not None else None
    index = owner.name(item) if item is not None else None
    if item is None or record is None or index is None or not owner.belongs(record):
        return {"store": "memory", "key": key, "status": CURRENT}
    if redis.zscore(tenant_key(tenant_id, store._logical(index)), item_id) is not None:
        return {"store": "memory", "key": key, "status": CURRENT}
    if apply:
        store.upsert(item)
    return {"store": "memory", "key": key, "status": "indexed" if apply else "would_index",
            "kind": record.kind.value, "source": record.source.value}


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every memory item in every tenant (or ``ctx.tenants``); one report row per item."""
    stores: Dict[Tuple[str, str], Any] = {}
    return [file_in_owner_index(ctx.redis, key, ctx.encryption_service, apply=apply, stores=stores,
                                owner=PINNED_INDEX)
            for key in memory_item_keys(ctx.redis, ctx.tenants)]


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="File current pinned facts from a trusted source in their owner's pinned index",
    run=run,
)
