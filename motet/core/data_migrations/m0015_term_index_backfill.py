"""
Motet - Stored-data migration 0015: sealed term index backfill

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Lexical retrieval over sealed text reads a sealed term index: a row's
    terms, hashed under the project's index key, in posting lists beside it
    (``motet.core.retrieval.term_index``). A chunk or transcript record
    written before the index existed has no postings, so this migration
    gives every such row its postings:

    - Artifact chunks (``{T}:artifact_chunk:{T}:…``): the row is opened
      under its own labels, its file name and text are indexed under the
      project's ``chunk`` surface, in one transaction with the row's expiry.
      Chunks live in Valkey only, so nothing is logged.
    - Transcript records (memory rows of type ``exchange``): every memory
      row of a project (``idx:global``) is loaded in batches and each
      exchange is written back through the store, which seals it again and
      logs it with its postings, so a tenant rebuilt from Postgres has them.

    A row already in its surface's ``docs`` set is current and skipped, so
    a second run reports every project current. A row that does not open
    is reported unreadable and left as it is.

Dependencies:
    - motet.core.rag.repository: the chunk rows and their sealed content
    - motet.core.memory.redis_store: the memory store (exchange rows)
    - motet.core.retrieval.term_index: the postings

Usage:
    python -m motet.core.data_migrations plan --only 0015_term_index_backfill
    python -m motet.core.data_migrations apply

Notes:
    - Report rows are per project and surface: ``{tenant}:{project}:chunk``
      and ``{tenant}:{project}:exchange`` with the rows indexed and skipped.
    - ``backfill_memory_surface`` is the memory half for any row type and
      surface; migration 0018 runs it for facts.
    - Runs in the expand phase, before the new build serves retrieval, so
      the first question after the deploy already reads a full index.
    - Caught up by the scheduled pass only (``catch_up=BACKGROUND``):
      it opens and indexes every chunk and transcript record, a per-tenant cost a first message
      would feel at a wake.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Set

import structlog

from motet.core.data_migrations.base import BACKGROUND, CURRENT, UNREADABLE, DataMigration, MigrationContext, Report
from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

logger = structlog.get_logger(__name__)

MIGRATION_ID = "0015_term_index_backfill"

BATCH = 200


def _tenant_of(key: str) -> str:
    return key.split(":", 1)[0]


def backfill_chunks(redis: Any, binary: Any, encryption_service: Any, *, tenants: Optional[Iterable[str]] = None,
                    apply: bool) -> List[Report]:
    """Every chunk row with no postings is indexed; one report row per tenant and project."""
    from motet.core.rag.repository import ArtifactChunkRepository
    from motet.core.security.encrypted_payload_store import IsolationContext

    wanted = set(tenants) if tenants else None
    repository = ArtifactChunkRepository(redis_client=binary, encryption_service=encryption_service)
    counts: Dict[tuple, Dict[str, int]] = {}
    unreadable: List[Report] = []
    for raw in scan_each_tenant(redis, "artifact_chunk:*", platform=True, count=1000):
        key = redis_text(raw)
        tenant_id = _tenant_of(key)
        if wanted is not None and tenant_id not in wanted:
            continue
        if redis_text(redis.type(key)) != "hash":
            continue
        stored = {redis_text(f): v for f, v in (binary.hgetall(key) or {}).items()}
        row = {name: redis_text(value) for name, value in stored.items() if name != "embedding"}
        project_id = row.get("project_id") or ""
        if not project_id:
            continue
        tally = counts.setdefault((tenant_id, project_id), {"indexed": 0, "current": 0})
        index = repository.term_index(tenant_id, project_id)
        doc_id = repository.doc_id(tenant_id, key)
        if redis.exists(index.key(f"d:{doc_id}")):
            tally["current"] += 1
            continue
        try:
            content = repository.open_content(key=key, row=row, isolation=IsolationContext(
                tenant_id=row.get("tenant_id") or tenant_id, project_id=project_id,
                principal_id=row.get("principal_id") or None))
        except Exception as exc:  # the row's own failure is its report; the run goes on
            logger.warning("term_index_backfill_chunk_unreadable", key=key, tenant_id=tenant_id,
                           error=str(exc), error_type=type(exc).__name__)
            unreadable.append({"store": "artifact_chunk", "key": key, "status": UNREADABLE,
                               "reason": f"{type(exc).__name__}: {exc}"[:300]})
            continue
        if apply:
            expires = float(row.get("expires_at") or 0) or None
            pipe = binary.pipeline(transaction=True)
            index.queue_add(pipe, doc_id, repository.indexed_text(row.get("filename"), content.get("content_text")),
                            expires_at=expires)
            pipe.execute()
        tally["indexed"] += 1
    reports: List[Report] = []
    for (tenant_id, project_id), tally in sorted(counts.items()):
        status = CURRENT if not tally["indexed"] else ("indexed" if apply else "would_index")
        reports.append({"store": "term_index", "key": f"{tenant_id}:{project_id}:chunk", "status": status, **tally})
    return reports + unreadable


def _projects(redis: Any, wanted: Optional[Set[str]]) -> List[tuple]:
    """(tenant, project) for every memory store with a global index."""
    found: Set[tuple] = set()
    for raw in scan_each_tenant(redis, "mem:*:idx:global", platform=True, count=1000):
        key = redis_text(raw)
        tenant_id, _, rest = key.partition(":mem:")
        project_id = rest[: -len(":idx:global")]
        if wanted is not None and tenant_id not in wanted:
            continue
        found.add((tenant_id, project_id))
    return sorted(found)


def backfill_memory_surface(redis: Any, encryption_service: Any, *, row_type: str, surface: str,
                            tenants: Optional[Iterable[str]] = None, apply: bool) -> List[Report]:
    """Every memory row of ``row_type`` with no postings on ``surface`` is written back through its store (sealed
    again and logged with its postings); one report row per project, keyed ``{tenant}:{project}:{surface}``."""
    from motet.core.memory.redis_store import RedisStore

    wanted = set(tenants) if tenants else None
    reports: List[Report] = []
    for tenant_id, project_id in _projects(redis, wanted):
        store = RedisStore(redis, project_id=project_id, tenant_id=tenant_id, encryption_service=encryption_service)
        index = store.term_index(surface)
        ids = [redis_text(m) for m in redis.zrange(f"{tenant_id}:mem:{project_id}:idx:global", 0, -1)]
        indexed = current = unreadable = 0
        for start in range(0, len(ids), BATCH):
            batch = ids[start:start + BATCH]
            try:
                items = store.get_many(batch)
            except Exception as batch_exc:  # a batch with a row that does not open: one at a time, so the rest are indexed
                logger.warning("term_index_backfill_batch_reread", tenant_id=tenant_id, project_id=project_id,
                               error=str(batch_exc), error_type=type(batch_exc).__name__)
                items = []
                for item_id in batch:
                    try:
                        found = store.get(item_id)
                    except Exception as exc:
                        logger.warning("term_index_backfill_row_unreadable", tenant_id=tenant_id, project_id=project_id,
                                       item_id=item_id, error=str(exc), error_type=type(exc).__name__)
                        unreadable += 1
                        reports.append({"store": "memory", "key": f"{tenant_id}:mem:{project_id}:{item_id}",
                                        "status": UNREADABLE, "reason": f"{type(exc).__name__}: {exc}"[:300]})
                        continue
                    if found is not None:
                        items.append(found)
            for item in items:
                if item.type != row_type:
                    continue
                if redis.zscore(index.key("docs"), item.id) is not None:
                    current += 1
                    continue
                if apply:
                    store.upsert(item)
                indexed += 1
        status = CURRENT if not indexed else ("indexed" if apply else "would_index")
        reports.append({"store": "term_index", "key": f"{tenant_id}:{project_id}:{surface}", "status": status,
                        "indexed": indexed, "current": current, "unreadable": unreadable})
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Chunks, then exchange rows, in every tenant (or ``ctx.tenants``); postings written when ``apply``."""
    binary = ctx.redis_binary if ctx.redis_binary is not None else ctx.redis
    from motet.core.memory.constants import EXCHANGE_TYPE
    from motet.core.retrieval.term_index import SURFACE_EXCHANGE

    return (backfill_chunks(ctx.redis, binary, ctx.encryption_service, tenants=ctx.tenants, apply=apply)
            + backfill_memory_surface(ctx.redis, ctx.encryption_service, row_type=EXCHANGE_TYPE,
                                      surface=SURFACE_EXCHANGE, tenants=ctx.tenants, apply=apply))


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Give every artifact chunk and transcript record its sealed term postings",
    run=run,
    catch_up=BACKGROUND,
)
