"""
Motet - Stored-data migration 0005: conversations already stored are indexed for search

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    Conversation search (``core.conversation_search``) reads exchange rows:
    one per root turn, the person's message and the agent's reply, sealed,
    with an embedding in the tenant's vector index and the turn's time in
    the row's ``at`` field. New turns write theirs after the turn; this
    migration writes them for the turns stored before, and gives every
    memory vector row an ``at`` field (from its ``created_at``), so a date
    filter reaches summaries and older rows too.

    For every conversation in every tenant's registry (or ``ctx.tenants``)
    whose "don't remember this chat" switch is not set and whose memory
    policy (project and agent) has memory on, each root transcript row
    becomes an exchange row through ``MemoryManager.store_memory`` (the
    same row a turn writes: conversation scope, sealed, change logged) and
    its embedding is written to the vector row at once (embedded here, in
    batches). The row's id is derived from the conversation and the turn,
    so a second run finds every exchange current.

Dependencies:
    - motet.core.memory.manager, motet.core.memory.conversation_search: the exchange row
    - motet.core.memory.valkey_vector_store: the vector row's fields
    - motet.core.memory.policy: memory on for the project and agent
    - motet.core.embedding: the embedding service (the platform's endpoint)
    - motet.core.data_migrations.m0002_fact_record: the vector row write with its change-log entry

Usage:
    python -m motet.core.data_migrations plan --only 0005_exchange_index
    python -m motet.core.data_migrations apply

Notes:
    - Report rows name keys and counts, never text.
    - The dry run counts the exchanges it would write and the embedding
      calls (one per exchange, batched) without embedding anything.
    - A transcript row that does not decrypt is reported ``unreadable``
      and skipped; an outage (Valkey, the policy record, the embedding
      service) fails the run.
    - Caught up by the scheduled pass only (``catch_up=BACKGROUND``):
      it embeds every stored conversation's exchanges, a per-tenant cost a first message
      would feel at a wake.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from motet.core.data_migrations.base import BACKGROUND, CURRENT, UNREADABLE, DataMigration, MigrationContext, Report
from motet.core.data_migrations.m0002_fact_record import (
    _as_bytes_map,
    _rewrite_vector_row,
    _tenant_and_logical,
    _vector_prefix,
)
from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

MIGRATION_ID = "0005_exchange_index"
EMBED_BATCH = 32


def _message_text(raw: Dict[str, Any]) -> str:
    content = raw.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part.get("text") or "") for part in content
                        if isinstance(part, dict) and part.get("type") in (None, "text") and part.get("text"))
    return ""


def turn_sides(items: Iterable[Dict[str, Any]]) -> Tuple[str, str]:
    """``(the person's message, the agent's final reply)`` of one transcript row's items."""
    user: List[str] = []
    agent = ""
    for raw in items or []:
        if not isinstance(raw, dict) or raw.get("_type") not in (None, "message"):
            continue
        text = _message_text(raw).strip()
        if not text:
            continue
        if raw.get("role") == "user":
            user.append(text)
        elif raw.get("role") == "assistant":
            agent = text
    return "\n".join(user), agent


def _registry_keys(redis: Any, tenants: Optional[Iterable[str]]) -> List[Tuple[str, str, str, str]]:
    """``(key, tenant, project, principal)`` of every conversation registry hash."""
    wanted = set(tenants) if tenants else None
    out: List[Tuple[str, str, str, str]] = []
    for raw in scan_each_tenant(redis, "conv:*", platform=True, count=1000):
        key = redis_text(raw)
        parts = key.split(":")
        if len(parts) != 4 or parts[1] != "conv":
            continue
        tenant, _conv, project, principal = parts
        if (wanted is not None and tenant not in wanted) or redis_text(redis.type(key)) != "hash":
            continue
        out.append((key, tenant, project, principal))
    return sorted(out)


def _default_embedder() -> Tuple[Callable[[List[str]], List[List[float]]], int]:
    from motet.core.config import get_config
    from motet.core.embedding import create_embedding_service

    cfg = get_config()
    service = create_embedding_service(
        default_model=cfg.embedding_model,
        topology=getattr(cfg, "embedding_topology", None), endpoint=getattr(cfg, "embedding_endpoint", None),
    )
    return service.embed_batch, service.get_embedding_dimension()


def _memory_on(tenant: str, project: str, agent_id: Optional[str], cache: Dict[Tuple[str, str, str], bool]) -> bool:
    from motet.core.memory.policy import resolve_memory_policy

    key = (tenant, project, agent_id or "")
    if key not in cache:
        cache[key] = bool(resolve_memory_policy(tenant, project_id=project, agent_id=agent_id).memory)
    return cache[key]


class _Inline:
    """A vector store marker for the manager: the migration writes vector rows itself."""


def stamp_vector_times(redis: Any, binary: Any, *, vector_prefix: str, tenants: Optional[Iterable[str]],
                       apply: bool) -> List[Report]:
    """Every memory vector row without ``at`` gets it from its ``created_at`` (change logged)."""
    from datetime import datetime, timezone

    wanted = set(tenants) if tenants else None
    reports: List[Report] = []
    for raw in scan_each_tenant(redis, f"{vector_prefix}*", platform=True, count=1000):
        key = redis_text(raw)
        tenant, logical = _tenant_and_logical(key)
        if (wanted is not None and tenant not in wanted) or redis_text(redis.type(key)) != "hash":
            continue
        stored = _as_bytes_map(binary.hgetall(key) or {})
        if b"at" in stored:
            continue
        created = redis_text(stored.get(b"created_at"))
        try:
            moment = datetime.fromisoformat(created.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            at = moment.timestamp()
        except ValueError:
            at = 0.0
        if apply:
            _rewrite_vector_row(binary, tenant, logical, stored, {b"at": f"{at:.3f}".encode("utf-8")}, [])
        reports.append({"store": "memory_vector", "key": key, "status": "updated" if apply else "would_update",
                        "added": "at"})
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Exchange rows for every stored root turn of every conversation memory may index; one report row per conversation."""
    from motet.core.memory.conversation_search import EXCHANGE_TYPE, exchange_id, write_exchange
    from motet.core.memory.manager import MemoryManager
    from motet.core.memory.redis_store import RedisStore
    from motet.core.memory.valkey_vector_store import vector_row_mapping
    from motet.core.distributed.valkey_search import float32_bytes
    from motet.core.security.record_errors import RecordUnreadable

    binary = ctx.redis_binary if ctx.redis_binary is not None else ctx.redis
    prefix = _vector_prefix()
    reports: List[Report] = stamp_vector_times(ctx.redis, binary, vector_prefix=prefix, tenants=ctx.tenants,
                                               apply=apply)
    embedder: Optional[Callable[[List[str]], List[List[float]]]] = ctx.extra.get("embed_batch")
    stack = SimpleNamespace(config=None, vector=_Inline(), vector_error=None,
                            memory=RedisStore(redis_client=binary, project_id="default", tenant_id="_stack",
                                              encryption_service=ctx.encryption_service))
    manager = MemoryManager(stack)
    policies: Dict[Tuple[str, str, str], bool] = {}
    pending: List[Tuple[Any, str]] = []  # (store, memory id) awaiting their embedding

    def flush() -> None:
        nonlocal embedder
        if not pending:
            return
        if embedder is None:
            embedder = _default_embedder()[0]
        rows = [(store, store.get(mid)) for store, mid in pending]
        vectors = embedder([row.content for _store, row in rows])
        for (store, row), vector in zip(rows, vectors):
            logical = f"{prefix}{row.id}"
            _rewrite_vector_row(binary, row.tenant_id, logical, {}, vector_row_mapping(row, float32_bytes(vector)), [])
        pending.clear()

    for key, tenant, project, principal in _registry_keys(ctx.redis, ctx.tenants):
        store = RedisStore(redis_client=binary, project_id=project, tenant_id=tenant,
                           encryption_service=ctx.encryption_service)
        for raw_entry in (ctx.redis.hgetall(key) or {}).values():
            try:
                entry = json.loads(redis_text(raw_entry))
            except ValueError:
                continue
            conversation_id = str(entry.get("id") or "")
            if not conversation_id:
                continue
            report: Report = {"store": "conversation", "key": f"{key}#{conversation_id}"}
            if entry.get("memory_extraction") is False:
                reports.append({**report, "status": CURRENT, "skipped": "conversation_off"})
                continue
            if not _memory_on(tenant, project, entry.get("agent_id"), policies):
                reports.append({**report, "status": CURRENT, "skipped": "memory_off"})
                continue
            try:
                rows = store.by_conversation(conversation_id, limit=100_000, types=["conversation_transcript"])
            except RecordUnreadable as exc:
                reports.append({**report, "status": UNREADABLE, "reason": str(exc)})
                continue
            to_write = 0
            for row in rows:
                meta = row.metadata or {}
                if row.principal_id not in (None, principal) or meta.get("root_turn") is False:
                    continue
                turn_id = str(meta.get("task_id") or row.id)
                ident = exchange_id(conversation_id, turn_id)
                if store.get(ident) is not None and binary.exists(f"{tenant}:{prefix}{ident}"):
                    continue
                user, agent = turn_sides(meta.get("items") or [])
                if not (user or agent):
                    continue
                to_write += 1
                if not apply:
                    continue
                at = float(meta.get("timestamp") or row.created_at.timestamp())
                identity = SimpleNamespace(tenant_id=tenant, project_id=project, principal_id=principal,
                                           conversation_id=conversation_id, agent_id=None, task_id=turn_id,
                                           metadata={}, dispatch=lambda pairs: [])
                written = write_exchange(manager, identity, conversation_id=conversation_id, turn_id=turn_id,
                                         user_text=user, agent_text=agent, at=at)
                if written:
                    pending.append((store, written))
                    if len(pending) >= EMBED_BATCH:
                        flush()
            if to_write:
                reports.append({**report, "status": "written" if apply else "would_write", "exchanges": to_write,
                                "type": EXCHANGE_TYPE})
            else:
                reports.append({**report, "status": CURRENT})
    if apply:
        flush()
    return reports


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Index stored conversations for conversation search (one exchange row per root turn) and "
                "give memory vector rows their time field",
    run=run,
    catch_up=BACKGROUND,
)
