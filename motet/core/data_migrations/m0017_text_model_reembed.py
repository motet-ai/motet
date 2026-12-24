"""
Motet - Stored-data migration 0017: every vector re-embedded with the stack's text model

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The stack's text model is EmbeddingGemma 2 (768 dimensions, query and
    document prompts). Vectors written by the earlier model are in another
    space and another dimension, so this migration brings every tenant's
    vectors to the text model:

    1. Each tenant's memory vector index and artifact chunk index is
       dropped (``FT.DROPINDEX`` without ``DD``: the rows stay) and created
       again at the text model's dimension, when its live dimension differs.
    2. Every memory vector row (``{T}:memvec:{id}``) whose vector is not
       the text model's length under the current transform version (``vt``)
       is re-embedded from its memory row's text (opened from the sealed
       store) as a document, in batches, stored through the project's keyed
       transform and rewritten in place with its change-log record.
    3. Artifact chunks are re-indexed by the platform's reindex pass, and
       each re-index writes vectors of the new dimension into the recreated
       index: migration 0016 queues the text strategy's artifacts (its
       version moved with the model), and migration 0019 queues every
       artifact whose chunks predate the vector transform, which covers the
       DOCX, office and JSON strategies' chunks.

    A vector row already at the text model's length is current, so a
    second run reports every tenant current. A memory row that does not
    open is reported unreadable and its vector row left as it is; a vector
    row with no memory row at all is removed (``removed``) with a change-log
    tombstone.

Dependencies:
    - motet.core.embedding: the stack's embedding service (``embed_batch``,
      kind ``document``)
    - motet.core.memory.redis_store / valkey_vector_store: the sealed rows
      and the vector row mapping
    - motet.core.rag.repository: the chunk index definition
    - motet.core.data_migrations.m0002_fact_record: the vector-row rewrite

Usage:
    python -m motet.core.data_migrations plan --only 0017_text_model_reembed
    python -m motet.core.data_migrations apply

Notes:
    - ``ctx.extra["embed_batch"]`` replaces the stack's embedding service
      in tests. The dimension is the text model's known dimension. The
      migration's own client waits ``EMBED_REQUEST_TIMEOUT_SECONDS`` for a
      batch, not the stack's turn-sized request timeout.
    - A vector row's rewrite that times out on the socket (the search module
      re-indexes the row as it lands) is tried again, ``WRITE_ATTEMPTS`` times.
    - Report rows: one per index (``search_index``) and one per tenant and
      project for memory vectors (``memory_vector``), plus unreadable rows.
    - Runs in the expand phase. Between the index recreate and the
      re-embed a tenant's recall sees fewer hits; both run in one pass.
    - Caught up by the scheduled pass only (``catch_up=BACKGROUND``):
      it re-embeds every memory vector, a per-tenant cost a first message
      would feel at a wake.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from motet.core.data_migrations.base import BACKGROUND, CURRENT, UNREADABLE, DataMigration, MigrationContext, Report
from motet.core.data_migrations.m0002_fact_record import _rewrite_vector_row, _vector_prefix
from motet.core.data_migrations.search_index_schema import live_dimension
import structlog

from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

logger = structlog.get_logger(__name__)

MIGRATION_ID = "0017_text_model_reembed"
EMBED_BATCH = 32
EMBED_REQUEST_TIMEOUT_SECONDS = 300.0
# A vector row's rewrite is re-indexed by the search module as it lands; on a loaded host one write can stall past
# the client's socket timeout. The write is idempotent, so it is tried again after a pause.
WRITE_ATTEMPTS = 4
WRITE_RETRY_SECONDS = (2.0, 5.0, 15.0)


def text_model() -> Tuple[str, int]:
    """The configured embedding model and its dimension."""
    from motet.core.config import get_config
    from motet.core.tenancy.search_indexes import model_dimension

    return get_config().embedding_model, model_dimension()


def _default_embedder() -> Callable[[List[str]], List[List[float]]]:
    from motet.core.config import get_config
    from motet.core.embedding import create_embedding_service

    cfg = get_config()
    # A batch job: a batch of EMBED_BATCH rows takes seconds on a loaded host, well past the turn-sized request
    # timeout the stack's services use, so the migration's client waits for it.
    service = create_embedding_service(
        default_model=cfg.embedding_model,
        topology=getattr(cfg, "embedding_topology", None), endpoint=getattr(cfg, "embedding_endpoint", None),
        request_timeout_seconds=EMBED_REQUEST_TIMEOUT_SECONDS,
    )
    return lambda texts: service.embed_batch(texts, kind="document")


def recreate_indexes(redis: Any, *, dim: int, tenants: Optional[Set[str]], apply: bool) -> List[Report]:
    """Each tenant's memory and chunk index recreated at ``dim`` when its live dimension differs."""
    from motet.core.memory.valkey_vector_store import ValkeyVectorStore
    from motet.core.rag.repository import ArtifactChunkRepository

    memory = ValkeyVectorStore(embedding_fn=lambda _text: [0.0] * dim, embedding_dim=dim)
    chunks = ArtifactChunkRepository(embedding_dim=dim)
    memory_base, chunk_base = memory._index_name, chunks.index_name("").rstrip(":")
    reports: List[Report] = []
    for raw in sorted(redis_text(n) for n in (redis.execute_command("FT._LIST") or [])):
        base, _, tenant_id = raw.partition(":")
        if base not in (memory_base, chunk_base) or not tenant_id or (tenants is not None and tenant_id not in tenants):
            continue
        live = live_dimension(redis, raw)
        if live == dim:
            reports.append({"store": "search_index", "key": raw, "status": CURRENT, "dim": dim})
            continue
        if apply:
            redis.execute_command("FT.DROPINDEX", raw)
            if base == memory_base:
                redis.execute_command(*memory.tenant_index_create_args(tenant_id))
            else:
                redis.execute_command(*chunks.create_index_args(tenant_id=tenant_id, index_name=raw))
        reports.append({"store": "search_index", "key": raw, "status": "recreated" if apply else "would_recreate",
                        "from_dim": live, "dim": dim})
    return reports


def _rewrite_with_retries(binary: Any, tenant_id: str, logical: str, mapping: Dict[bytes, bytes]) -> None:
    """``_rewrite_vector_row`` tried ``WRITE_ATTEMPTS`` times over a stalled or dropped connection."""
    from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError

    from motet.core.workers.concurrency_primitives import worker_sleep

    for attempt in range(1, WRITE_ATTEMPTS + 1):
        try:
            _rewrite_vector_row(binary, tenant_id, logical, {}, mapping, [])
            return
        except (RedisTimeoutError, RedisConnectionError) as exc:
            if attempt == WRITE_ATTEMPTS:
                raise
            pause = WRITE_RETRY_SECONDS[min(attempt, len(WRITE_RETRY_SECONDS)) - 1]
            logger.warning("text_model_reembed_write_retry", tenant_id=tenant_id, key=logical, attempt=attempt,
                           pause_seconds=pause, error=str(exc), error_type=type(exc).__name__)
            worker_sleep(pause)


def reembed_memory_vectors(redis: Any, binary: Any, encryption_service: Any, *, dim: int,
                           embedder: Optional[Callable[[List[str]], List[List[float]]]], tenants: Optional[Set[str]],
                           apply: bool) -> List[Report]:
    """Every memory vector row not at ``dim`` under the current transform version is re-embedded from its row's
    text and stored through the project's keyed transform; one report row per tenant and project."""
    from motet.core.distributed.valkey_search import float32_bytes, row_pipeline
    from motet.core.memory.redis_store import RedisStore
    from motet.core.memory.valkey_vector_store import vector_row_mapping
    from motet.core.retrieval.vector_transform import SURFACE_MEMORY, VECTOR_TRANSFORM_VERSION, VT_FIELD, transform_for

    prefix = _vector_prefix()
    stores: Dict[Tuple[str, str], RedisStore] = {}
    counts: Dict[Tuple[str, str], Dict[str, int]] = {}
    unreadable: List[Report] = []
    pending: List[Tuple[RedisStore, Any, str, str]] = []  # (store, row, tenant, logical)

    def flush() -> None:
        nonlocal embedder
        if not pending:
            return
        if embedder is None:
            embedder = _default_embedder()
        vectors = embedder([row.content or "" for _s, row, _t, _l in pending])
        for (store, row, tenant_id, logical), vector in zip(pending, vectors):
            transform = transform_for(encryption_service, tenant_id, project_id=(row.project_id or "") or "none",
                                      surface=SURFACE_MEMORY, dim=dim)
            _rewrite_with_retries(binary, tenant_id, logical, vector_row_mapping(
                row, float32_bytes(transform.apply(vector)), derivation_version=transform.derivation_version))
        pending.clear()

    for raw in scan_each_tenant(redis, f"{prefix}*", platform=True, count=1000):
        key = redis_text(raw)
        tenant_id, _, logical = key.partition(":")
        if not logical.startswith(prefix) or (tenants is not None and tenant_id not in tenants):
            continue
        if redis_text(redis.type(key)) != "hash":
            continue
        fields = binary.hmget(key, "embedding", "project_id", "memory_id", VT_FIELD) or [None, None, None, None]
        vector, project_raw, memory_raw, vt_raw = fields[0], fields[1], fields[2], fields[3]
        project_id = redis_text(project_raw) if project_raw else "default"
        memory_id = redis_text(memory_raw) if memory_raw else logical[len(prefix):]
        tally = counts.setdefault((tenant_id, project_id), {"reembedded": 0, "current": 0})
        if (vector is not None and len(vector) == dim * 4
                and redis_text(vt_raw or b"") == str(VECTOR_TRANSFORM_VERSION)):
            tally["current"] += 1
            continue
        store = stores.get((tenant_id, project_id))
        if store is None:
            store = RedisStore(binary, project_id=project_id, tenant_id=tenant_id, encryption_service=encryption_service)
            stores[(tenant_id, project_id)] = store
        try:
            row = store.get(memory_id)
        except Exception as exc:  # the row's own failure is its report; the run goes on
            logger.warning("text_model_reembed_row_unreadable", key=key, tenant_id=tenant_id, error=str(exc),
                           error_type=type(exc).__name__)
            unreadable.append({"store": "memory_vector", "key": key, "status": UNREADABLE,
                               "reason": f"{type(exc).__name__}: {exc}"[:300]})
            continue
        if row is None:
            # A vector whose memory row is gone (the row deleted while its vector write was in flight, or a
            # forget that reached the row first): nothing to re-embed and nothing the index can serve.
            if apply:
                from motet.core.records import change_log

                pipe = row_pipeline(binary)
                change_log.delete(pipe, tenant_id, logical, family="vector")
                pipe.delete(key)
                pipe.execute()
            unreadable.append({"store": "memory_vector", "key": key, "status": "removed" if apply else "would_remove",
                               "reason": "no memory row for this vector"})
            continue
        tally["reembedded"] += 1
        if apply:
            pending.append((store, row, tenant_id, logical))
            if len(pending) >= EMBED_BATCH:
                flush()
    flush()
    reports: List[Report] = []
    for (tenant_id, project_id), tally in sorted(counts.items()):
        status = CURRENT if not tally["reembedded"] else ("reembedded" if apply else "would_reembed")
        reports.append({"store": "memory_vector", "key": f"{tenant_id}:{project_id}", "status": status, **tally})
    return reports + unreadable


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Indexes recreated at the text model's dimension, then memory vectors re-embedded (``ctx.tenants`` or all)."""
    binary = ctx.redis_binary if ctx.redis_binary is not None else ctx.redis
    wanted = set(ctx.tenants) if ctx.tenants else None
    _model, dim = text_model()
    return (recreate_indexes(ctx.redis, dim=dim, tenants=wanted, apply=apply)
            + reembed_memory_vectors(ctx.redis, binary, ctx.encryption_service, dim=dim,
                                     embedder=ctx.extra.get("embed_batch"), tenants=wanted, apply=apply))


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Recreate the vector indexes at the text model's dimension and re-embed every memory vector with it",
    run=run,
    catch_up=BACKGROUND,
)
