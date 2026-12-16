"""
Motet - Stored-data migration 0002: memory rows become facts

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    Gives every memory row that is a fact a fact record. A fact is a row in
    principal or global scope that is not an episode (an agent reply,
    transcript row, tool invocation or raw user message); before this
    migration such rows had no ``fact``. Each one gets:

    - ``source``: ``inferred`` when code or consolidation wrote it (its
      metadata names a ``bundle``, it is consolidated, or its type is a
      bundle report, an insight or a summary) or it is a global-scope row
      (anyone could write one, and global facts now reach every person in
      the project); ``user_stated`` otherwise. Those rows came from
      ``core.memory_store``, whose contract was "use when the user says
      remember", or from a person's own ``POST /api/v1/memories/store``.
    - ``kind`` from the row's type (``user_preference`` is a preference,
      ``user_profile`` a profile), else knowledge; no subject or entities
      (nothing to supersede by); evidence from
      ``metadata.source_conversation_id``; ``valid_from`` its creation
      time; ``created_by`` ``data_migration:0002_fact_record``.

    Each row is written back through ``RedisStore.upsert``, so the change
    log follows and the row joins the fact indexes (``idx:facts``,
    ``idx:project_facts``). A fact's memory vector row, when there is one,
    gets its ``fact_state`` / ``fact_kind`` / ``fact_source`` fields in
    place (the embedding is kept; the row is logged). No memory text is
    written to a vector row: any ``text`` or ``content`` field on any of
    the tenant's memory vector rows is deleted and the row's change is
    logged without it, so the Postgres record (newest change wins) stops
    holding it too. The runner's search index check then rebuilds each
    tenant's memory index with the new fields, and Valkey re-indexes the
    rows.

Dependencies:
    - motet.core.memory.redis_store: memory items, indexes and change log
    - motet.core.memory.facts: the fact record's defaults
    - motet.core.records.change_log: the vector row's change
    - motet.core.security.record_errors: RecordUnreadable

Usage:
    python -m motet.core.data_migrations plan --only 0002_fact_record
    python -m motet.core.data_migrations apply

Notes:
    - A row that already has a fact record, and a vector row that already
      has its fact fields, report ``current``: a second run changes nothing.
    - Rows that are not facts (episodes, conversation and working rows)
      report ``current`` and are not written.
    - A row that does not decrypt is reported ``unreadable`` and left in
      place. An outage (a KEK fetch, Valkey) fails the run.
    - Report rows carry ``source``, ``scope`` and ``kind`` so a dry run
      shows how each row would be classified, and ``removed_text`` on a
      vector row that held text.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

from motet.core.data_migrations.base import CURRENT, UNREADABLE, DataMigration, MigrationContext, Report
from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

MIGRATION_ID = "0002_fact_record"
CREATED_BY = f"data_migration:{MIGRATION_ID}"

# Row types written by code (bundles, consolidation), not by a person.
_INFERRED_TYPES = frozenset({"research_report", "background_insight", "insight", "summary"})
_FACT_FIELDS = (b"fact_state", b"fact_kind", b"fact_source")
# Fields that would hold memory text in clear; a vector row never keeps them.
_TEXT_FIELDS = (b"text", b"content")


def _verb(apply: bool, done: str, would: str) -> str:
    return done if apply else would


def _tenant_and_logical(key: str) -> Tuple[str, str]:
    tenant, _, logical = redis_text(key).partition(":")
    return tenant, logical


def _is_memory_item(logical: str) -> bool:
    """``mem:{project}:{item id}``; an item id may hold colons (``tool_invocation:{conv}:{call}``)."""
    parts = logical.split(":")
    return len(parts) >= 3 and parts[0] == "mem" and parts[2] != "idx" and not logical.endswith(":idx")


def source_for(item: Any) -> str:
    """The source a stored row is given: ``inferred`` for code-written and global rows, else ``user_stated``."""
    from motet.core.types import FactSource

    metadata = item.metadata if isinstance(item.metadata, dict) else {}
    tags = set(item.tags or [])
    if (
        item.scope_type == "global"
        or metadata.get("bundle")
        or metadata.get("consolidated")
        or "consolidated" in tags
        or str(item.type or "").lower() in _INFERRED_TYPES
    ):
        return FactSource.INFERRED.value
    return FactSource.USER_STATED.value


def fact_record_for(item: Any) -> Any:
    """The fact record a stored row gets."""
    from motet.core.memory.facts import kind_for_type, new_fact_record
    from motet.core.types import FactEvidence

    metadata = item.metadata if isinstance(item.metadata, dict) else {}
    conversation = str(metadata.get("source_conversation_id") or "").strip() or None
    return new_fact_record(
        source=source_for(item),
        kind=kind_for_type(item.type),
        evidence=FactEvidence(conversation_id=conversation) if conversation else None,
        created_by=CREATED_BY,
        valid_from=item.created_at,
    )


def _is_fact_row(item: Any) -> bool:
    from motet.core.memory.constants import EPISODE_MEMORY_TYPES, FACT_SCOPE_TYPES

    return item.scope_type in FACT_SCOPE_TYPES and item.type not in EPISODE_MEMORY_TYPES


def _vector_fields(item: Any) -> Dict[bytes, bytes]:
    from motet.core.memory.facts import FACT_STATE_CURRENT, FACT_STATE_SUPERSEDED

    record = item.fact
    return {
        b"fact_state": (FACT_STATE_CURRENT if record.current else FACT_STATE_SUPERSEDED).encode("utf-8"),
        b"fact_kind": record.kind.value.encode("utf-8"),
        b"fact_source": record.source.value.encode("utf-8"),
    }


def _as_bytes_map(mapping: Dict[Any, Any]) -> Dict[bytes, Any]:
    return {k if isinstance(k, bytes) else str(k).encode("utf-8"): v for k, v in mapping.items()}


def _rewrite_vector_row(binary: Any, tenant_id: str, logical: str, stored: Dict[bytes, Any],
                        wanted: Dict[bytes, bytes], stray: List[bytes]) -> None:
    """Set ``wanted``, delete ``stray`` text fields, and log the row as it now stands (without them)."""
    from motet.core.distributed.valkey_search import row_pipeline
    from motet.core.records import change_log

    key = f"{tenant_id}:{logical}"
    merged = {k: v for k, v in {**stored, **wanted}.items() if k not in stray}
    # Each indexed write ends its round trip (``row_pipeline``): the stray fields' delete alone, then the log
    # entry and the row.
    if stray:
        binary.hdel(key, *[k.decode("utf-8") for k in stray])
    pipe = row_pipeline(binary)
    change_log.put_hash(pipe, tenant_id, logical, merged, family="vector")
    if wanted:
        pipe.hset(key, mapping={k.decode("utf-8"): v for k, v in wanted.items()})
    pipe.execute()


def update_vector_row(binary: Any, tenant_id: str, item: Any, *, vector_prefix: str, apply: bool) -> Optional[Report]:
    """Give a fact's vector row its fact fields and drop any text field; None when it has no row or is current."""
    logical = f"{vector_prefix}{item.id}"
    key = f"{tenant_id}:{logical}"
    mapping = binary.hgetall(key) or {}
    if not mapping:
        return None
    stored = _as_bytes_map(mapping)
    wanted = _vector_fields(item)
    have = {k: (v if isinstance(v, bytes) else str(v).encode("utf-8")) for k, v in stored.items() if k in _FACT_FIELDS}
    stray = [k for k in _TEXT_FIELDS if k in stored]
    if have == wanted and not stray:
        return None
    if apply:
        _rewrite_vector_row(binary, tenant_id, logical, stored, wanted, stray)
    report: Report = {"store": "memory_vector", "key": key, "status": _verb(apply, "updated", "would_update")}
    if stray:
        report["removed_text"] = True
    return report


def strip_vector_text(redis: Any, binary: Any, *, vector_prefix: str, tenants: Optional[Iterable[str]] = None,
                      apply: bool, seen: Optional[set] = None) -> List[Report]:
    """Every memory vector row (``{T}:memvec:*``) still holding a text field loses it, change logged without it.

    Covers rows the memory pass did not reach (a vector whose row is gone, a
    non-fact row). ``seen`` are keys already handled.
    """
    wanted_tenants = set(tenants) if tenants else None
    reports: List[Report] = []
    for raw in scan_each_tenant(redis, f"{vector_prefix}*", platform=True, count=1000):
        key = redis_text(raw)
        tenant_id, logical = _tenant_and_logical(key)
        if (wanted_tenants is not None and tenant_id not in wanted_tenants) or (seen and key in seen):
            continue
        if redis_text(redis.type(key)) != "hash":
            continue
        stored = _as_bytes_map(binary.hgetall(key) or {})
        stray = [k for k in _TEXT_FIELDS if k in stored]
        if not stray:
            continue
        if apply:
            _rewrite_vector_row(binary, tenant_id, logical, stored, {}, stray)
        reports.append({"store": "memory_vector", "key": key, "status": _verb(apply, "updated", "would_update"),
                        "removed_text": True})
    return reports


def migrate_memory_item(
    redis: Any, binary: Any, key: str, encryption_service: Any, *, apply: bool, vector_prefix: str,
    stores: Dict[Tuple[str, str], Any],
) -> List[Report]:
    """One memory item hash: a fact row without a record gets one; its vector row gets its fields."""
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
        return [{"store": "memory", "key": key, "status": UNREADABLE, "reason": str(exc)}]
    if item is None or not _is_fact_row(item):
        return [{"store": "memory", "key": key, "status": CURRENT}]
    reports: List[Report] = []
    if item.fact is None:
        item.fact = fact_record_for(item)
        if apply:
            store.upsert(item)
        reports.append({"store": "memory", "key": key, "status": _verb(apply, "converted", "would_convert"),
                        "source": item.fact.source.value, "scope": item.scope_type, "kind": item.fact.kind.value})
    else:
        reports.append({"store": "memory", "key": key, "status": CURRENT})
    vector = update_vector_row(binary, tenant_id, item, vector_prefix=vector_prefix, apply=apply)
    if vector is not None:
        reports.append(vector)
    return reports


def memory_item_keys(redis: Any, tenants: Optional[Iterable[str]] = None) -> List[str]:
    """Every memory item hash key (``{T}:mem:{project}:{id}``) holding a sealed row, sorted."""
    wanted = set(tenants) if tenants else None
    keys: List[str] = []
    for raw in scan_each_tenant(redis, "mem:*", platform=True, count=1000):
        key = redis_text(raw)
        tenant_id, logical = _tenant_and_logical(key)
        if wanted is not None and tenant_id not in wanted:
            continue
        if not _is_memory_item(logical):
            continue
        if redis_text(redis.type(key)) != "hash" or not redis.hexists(key, "_envelope"):
            continue
        keys.append(key)
    return sorted(keys)


def _vector_prefix() -> str:
    """The memory vector row prefix without the tenant (``memvec:``)."""
    import os

    return os.getenv("MOTET_MEMORY_VECTOR_VALKEY_PREFIX", "memvec:")


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every memory item in every tenant (or ``ctx.tenants``); one or two report rows per item."""
    binary = ctx.redis_binary if ctx.redis_binary is not None else ctx.redis
    prefix = _vector_prefix()
    stores: Dict[Tuple[str, str], Any] = {}
    reports: List[Report] = []
    for key in memory_item_keys(ctx.redis, ctx.tenants):
        reports.extend(migrate_memory_item(ctx.redis, binary, key, ctx.encryption_service, apply=apply,
                                           vector_prefix=prefix, stores=stores))
    handled = {r["key"] for r in reports if r["store"] == "memory_vector"}
    reports.extend(strip_vector_text(ctx.redis, binary, vector_prefix=prefix, tenants=ctx.tenants, apply=apply,
                                     seen=handled))
    return reports


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Give memory rows in principal or global scope a fact record (source, kind, validity)",
    run=run,
)
