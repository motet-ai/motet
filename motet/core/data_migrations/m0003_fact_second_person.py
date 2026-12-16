"""
Motet - Stored-data migration 0003: a person's facts are written to them

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    A person reads their facts in their memory panel, so a fact is written
    to them: "You live in Lisbon", not "The user lives in Lisbon". Writers
    write that way (``core.memory_store``, background extraction); this
    migration turns the person's stored facts around the same way
    (``motet.core.memory.facts.as_person_reads``): "The user's …" becomes
    "Your …", a leading "The user <verb>s" becomes "You <verb>", and "the
    user" elsewhere becomes "you". Facts in principal scope only: project
    facts are the organization's own words.

    Each changed row is written back through ``RedisStore.upsert``, still
    sealed, so the change log follows. The row's vector keeps its
    embedding: it holds no text, and the sentence means the same.

Dependencies:
    - motet.core.data_migrations.m0002_fact_record: the memory item key scan
    - motet.core.memory.redis_store: memory items and their change log
    - motet.core.memory.facts: ``as_person_reads``
    - motet.core.security.record_errors: RecordUnreadable

Usage:
    python -m motet.core.data_migrations plan --only 0003_fact_second_person
    python -m motet.core.data_migrations apply

Notes:
    - ``as_person_reads`` changes nothing it has already turned around, so
      a second run reports every row ``current``.
    - Report rows name the key, the fact's kind and source, never its text
      (no memory text in clear, logs and the migration record included).
    - A row that does not decrypt is reported ``unreadable`` and left in
      place; an outage fails the run.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from motet.core.data_migrations.base import CURRENT, UNREADABLE, DataMigration, MigrationContext, Report
from motet.core.data_migrations.m0002_fact_record import _tenant_and_logical, memory_item_keys

MIGRATION_ID = "0003_fact_second_person"


def rewritten(content: str) -> str:
    """The fact as the person reads it; unchanged when it already is."""
    from motet.core.memory.facts import as_person_reads

    turned = as_person_reads(content)
    return content if " ".join(str(content or "").split()) == turned else turned


def migrate_memory_item(redis: Any, key: str, encryption_service: Any, *, apply: bool,
                        stores: Dict[Tuple[str, str], Any]) -> Report:
    """One memory item hash: a person's fact written in the third person is turned around."""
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
    if item is None or item.fact is None or item.scope_type != "principal":
        return {"store": "memory", "key": key, "status": CURRENT}
    new = rewritten(item.content)
    if new == item.content:
        return {"store": "memory", "key": key, "status": CURRENT}
    if apply:
        item.content = new
        store.upsert(item)
    return {"store": "memory", "key": key, "status": "rewritten" if apply else "would_rewrite",
            "kind": item.fact.kind.value, "source": item.fact.source.value}


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every memory item in every tenant (or ``ctx.tenants``); one report row per item."""
    stores: Dict[Tuple[str, str], Any] = {}
    return [migrate_memory_item(ctx.redis, key, ctx.encryption_service, apply=apply, stores=stores)
            for key in memory_item_keys(ctx.redis, ctx.tenants)]


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Write a person's stored facts to them (\"You live in Lisbon\", not \"The user lives in Lisbon\")",
    run=run,
)
