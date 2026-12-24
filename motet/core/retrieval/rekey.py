"""
Motet - The re-key step: an organization's search moved to its new derivation version

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    An emergency rotation of a tenant's key moves its derivation version
    (``motet.core.security.tenant_key_rotation``) and records the version it
    left in the current key row (``rekey_from``). Until this step has run,
    the tenant's stored vectors and keyword postings are under the old
    version's keys and its search would not find them. The step runs at the
    tenant's wake, before any seat starts (the pending row ``REKEY_ID``,
    run by ``catch_up.run_tenant_pending`` like an ``at_wake`` migration),
    and moves everything with no model call. It first ingests the tenant's
    change stream into the record until it is empty (``ingest_backlog``), so
    a conversation shelved since the last ingest is read as shelved. Then:

    - **Vectors** (memory ``memvec:*``, artifact chunks, a person's MCP tool
      vectors): ``remap`` undoes the old key's transform and applies the new
      one, exactly (the map is orthogonal, ``BETA`` is 0). A row records the
      version its vector is under (``dv``); a row already at the new version
      is passed over. A row with no ``dv`` fails the step
      (``RowWithoutVersion``): the version its vector is under is not known.
    - **Keyword postings** (chunks, transcript exchanges, facts): a handle
      is a keyed hash of a word, so each document's text is opened, its old
      postings removed through its ``d:`` set and its new ones written. A
      memory row is written again through its store, so its change-log
      record carries the new postings; a document whose postings already
      match the new key is passed over.
    - **Shelved conversations** (rows only in ``records.kv``): each leaving
      vector row and each exchange row's postings are rewritten through the
      change log (never in Valkey, so they stay shelved).

    The change stream is then ingested until empty again, so the record a
    detailed search of older conversations reads holds every rewritten row
    before any seat starts, and the current key row loses ``rekey_from``.
    A step cut short leaves its pending row; the next wake or the catch-up
    pass runs it again and it carries on where the ``dv`` fields and the
    postings show it stopped.

Dependencies:
    - motet.core.retrieval.vector_transform: ``transform_under``, ``remap``, ``DV_FIELD``
    - motet.core.retrieval.term_index: ``TermIndex.under`` (the new key's postings)
    - motet.core.records.change_log: the change-log records of rewritten rows
    - motet.core.records.conversation_shelf: which rows of a shelved conversation left Valkey
    - motet.core.audit.ingest: the record's database and the stream drain
    - motet.core.security.tenant_key_rotation: ``finish_rekey``

Usage:
    from motet.core.retrieval.rekey import REKEY_ID, rekey_tenant

    reports = rekey_tenant(ctx, "acme")   # ctx: a data migration's MigrationContext

Notes:
    - Unreadable documents do not stop the step (an organization must be
      able to wake): a chunk or memory row that does not open
      (``RecordUnreadable``) loses its old postings and keeps its vector,
      and is reported ``postings_dropped``. Any other failure (the vault or
      Valkey not answering) fails the step, which runs again.
    - Chunks and a person's tool vectors live only in Valkey (no change log);
      memory vectors and memory rows are logged as every writer logs them.
    - Run only with the tenant's seats released and its migration lease
      held: the emergency rotation and the wake both do.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import structlog

from motet.core.data_migrations.base import CURRENT, MigrationContext, Report
from motet.core.data_migrations.runner import REKEY_ID
from motet.core.retrieval.vector_transform import (
    DV_FIELD,
    SURFACE_CHUNK,
    SURFACE_MEMORY,
    SURFACE_TOOL,
    VectorTransform,
    remap,
    transform_under,
)
from motet.core.security.record_errors import RecordUnreadable
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

BATCH = 200
# The change stream is ingested 5,000 entries a pass; 200 passes is a million entries behind.
MAX_BACKLOG_PASSES = 200
MOVED = "moved"
POSTINGS_DROPPED = "postings_dropped"


class RowWithoutVersion(RuntimeError):
    """A search row that records no derivation version (``dv``): the step cannot know which key its vector is under."""

    def __init__(self, tenant_id: str, key: str) -> None:
        super().__init__(f"{key} of tenant {tenant_id} records no derivation version (dv): every writer records one, "
                         "so it was written before key versions; reset the tenant's search data")
        self.tenant_id = tenant_id
        self.key = key


@dataclass
class RekeyPlan:
    """One tenant's move: the derivation version it left, the one it moves to, and their keys."""

    tenant_id: str
    source_version: int
    target_version: int
    encryption_service: Any
    _keys: Dict[int, bytes] = field(default_factory=dict)

    def key(self, version: int) -> bytes:
        if version not in self._keys:
            self._keys[version] = self.encryption_service.version_key(self.tenant_id, version)
        return self._keys[version]

    def transform(self, version: int, *, project_id: str, surface: str, dim: int) -> VectorTransform:
        return transform_under(self.key(version), project_id=project_id, surface=surface, dim=dim,
                               derivation_version=version)

    def source_of(self, recorded: Any, *, key: str) -> Optional[int]:
        """The version a row is under (its ``dv``); None when it is moved. ``RowWithoutVersion`` when it records none."""
        text = redis_text(recorded) if recorded is not None else ""
        if not text:
            raise RowWithoutVersion(self.tenant_id, key)
        version = int(text)
        return None if version == self.target_version else version

    def moved(self, vector: Sequence[float], source: int, *, project_id: str, surface: str) -> List[float]:
        dim = len(vector)
        return remap(vector, self.transform(source, project_id=project_id, surface=surface, dim=dim),
                     self.transform(self.target_version, project_id=project_id, surface=surface, dim=dim))

    def moved_bytes(self, raw: Any, source: int, *, project_id: str, surface: str, key: str) -> Optional[bytes]:
        """``moved`` for a vector as a row stores it (FLOAT32 bytes); None for bytes that are not a vector (the
        index never held that row, so it stays as it is)."""
        from motet.core.distributed.valkey_search import float32_bytes, float32_values

        try:
            vector = float32_values(bytes(raw))
        except ValueError as exc:
            logger.warning("tenant_rekey_vector_unreadable", tenant_id=self.tenant_id, key=key, error=str(exc))
            return None
        return float32_bytes(self.moved(vector, source, project_id=project_id, surface=surface))

    def term_index(self, *, project_id: str, surface: str) -> Any:
        from motet.core.retrieval.term_index import TermIndex

        return TermIndex.under(self.key(self.target_version), tenant_id=self.tenant_id, project_id=project_id,
                               surface=surface)


def _logical(tenant_id: str, key: str) -> str:
    return key[len(tenant_id) + 1:] if key.startswith(f"{tenant_id}:") else key


def _scan(ctx: MigrationContext, tenant_id: str, match: str) -> Iterator[str]:
    from motet.core.tenancy.tenant_projection import scan_each_tenant

    for raw in scan_each_tenant(ctx.redis, match, tenant_ids=[tenant_id], count=1000):
        yield redis_text(raw)


def _tally(store: str, key: str, counts: Dict[str, int]) -> Report:
    moved = counts.get(MOVED, 0) + counts.get(POSTINGS_DROPPED, 0)
    return {"store": store, "key": key, "status": MOVED if moved else CURRENT, **counts}


# --- vectors -----------------------------------------------------------------


def memory_vectors(ctx: MigrationContext, plan: RekeyPlan) -> List[Report]:
    """Every memory vector row moved to the target version, logged as ``_write_row`` logs it."""
    from motet.core.data_migrations.m0002_fact_record import _vector_prefix
    from motet.core.distributed.valkey_search import row_pipeline
    from motet.core.records import change_log

    binary = ctx.redis_binary if ctx.redis_binary is not None else ctx.redis
    tid = plan.tenant_id
    counts = {MOVED: 0, CURRENT: 0}
    for key in _scan(ctx, tid, f"{_vector_prefix()}*"):
        held = binary.hgetall(key) or {}
        fields = {redis_text(k): v for k, v in held.items()}
        embedding = fields.get("embedding")
        source = plan.source_of(fields.get(DV_FIELD), key=key)
        project = redis_text(fields.get("project_id")) or "none"
        moved = (plan.moved_bytes(embedding, source, project_id=project, surface=SURFACE_MEMORY, key=key)
                 if source is not None and embedding else None)
        if moved is None:
            counts[CURRENT] += 1
            continue
        # The row as it was, but its vector and ``dv`` (the change log records it as the store would).
        mapping: Dict[str, Any] = dict(fields)
        mapping["embedding"] = moved
        mapping[DV_FIELD] = str(plan.target_version).encode("utf-8")
        conversation = redis_text(fields.get("conversation_id")) or ""
        pipe = row_pipeline(binary)
        change_log.put_hash(pipe, tid, _logical(tid, key), mapping, family="vector",
                            conversation_id="" if conversation == "none" else conversation)
        pipe.hset(key, mapping=mapping)
        pipe.execute()
        counts[MOVED] += 1
    return [_tally("memory_vector", tid, counts)]


def chunks(ctx: MigrationContext, plan: RekeyPlan) -> List[Report]:
    """Every artifact chunk: its postings indexed again from its opened text and its vector moved, ``dv`` last."""
    from motet.core.distributed.valkey_search import row_pipeline
    from motet.core.rag.repository import ArtifactChunkRepository
    from motet.core.security.encrypted_payload_store import IsolationContext

    binary = ctx.redis_binary if ctx.redis_binary is not None else ctx.redis
    tid = plan.tenant_id
    repository = ArtifactChunkRepository(redis_client=binary, encryption_service=plan.encryption_service)
    counts = {MOVED: 0, CURRENT: 0, POSTINGS_DROPPED: 0}
    for key in _scan(ctx, tid, "artifact_chunk:*"):
        if redis_text(ctx.redis.type(key)) != "hash":
            continue
        stored = {redis_text(f): v for f, v in (binary.hgetall(key) or {}).items()}
        source = plan.source_of(stored.get(DV_FIELD), key=key)
        if source is None:
            counts[CURRENT] += 1
            continue
        row = {name: redis_text(value) for name, value in stored.items() if name != "embedding"}
        project = row.get("project_id") or ""
        # A chunk with no project has no postings (its index needs a project); only its vector moves.
        index = plan.term_index(project_id=project, surface="chunk") if project else None
        doc_id = repository.doc_id(tid, key)
        text: Optional[str] = None
        if index is not None:
            try:
                content = repository.open_content(key=key, row=row, isolation=IsolationContext(
                    tenant_id=row.get("tenant_id") or tid, project_id=project,
                    principal_id=row.get("principal_id") or None))
                text = repository.indexed_text(row.get("filename"), content.get("content_text"))
            except RecordUnreadable as exc:  # its old postings go; the organization still wakes
                logger.warning("tenant_rekey_chunk_unreadable", tenant_id=tid, key=key, error=str(exc))
        pipe = row_pipeline(binary)
        if index is not None:
            index.queue_remove(pipe, doc_id, binary)
            if text is not None:
                expires = float(row.get("expires_at") or 0) or None
                index.queue_add(pipe, doc_id, text, expires_at=expires)
        update: Dict[str, Any] = {DV_FIELD: str(plan.target_version)}
        embedding = stored.get("embedding")
        moved = (plan.moved_bytes(embedding, source, project_id=project or "none", surface=SURFACE_CHUNK, key=key)
                 if embedding else None)
        if moved is not None:
            update["embedding"] = moved
        pipe.hset(key, mapping=update)
        pipe.execute()
        counts[MOVED if index is None or text is not None else POSTINGS_DROPPED] += 1
    return [_tally("artifact_chunk", tid, counts)]


def tool_vectors(ctx: MigrationContext, plan: RekeyPlan) -> List[Report]:
    """Every project's vectors of a person's added MCP tools moved, value by value."""
    from motet.core.mcp.person_tool_vectors import decode_value, encode_value

    tid = plan.tenant_id
    marker = "mcp:tool_vectors:"
    counts = {MOVED: 0, CURRENT: 0}
    for key in _scan(ctx, tid, f"{marker}*"):
        project = _logical(tid, key)[len(marker):]
        changed: Dict[str, str] = {}
        for digest, raw in (ctx.redis.hgetall(key) or {}).items():
            found = decode_value(raw)
            if found is None or found[0] == plan.target_version:
                counts[CURRENT] += 1
                continue
            version, vector = found
            changed[redis_text(digest)] = encode_value(
                plan.moved(vector, version, project_id=project, surface=SURFACE_TOOL), plan.target_version)
        if changed:
            ctx.redis.hset(key, mapping=changed)
            counts[MOVED] += len(changed)
    return [_tally("tool_vector", tid, counts)]


# --- memory postings -------------------------------------------------------------


def _memory_projects(ctx: MigrationContext, tenant_id: str) -> List[str]:
    suffix = ":idx:global"
    found = set()
    for key in _scan(ctx, tenant_id, f"mem:*{suffix}"):
        logical = _logical(tenant_id, key)
        found.add(logical[len("mem:"): -len(suffix)])
    return sorted(found)


def _handles(entries: Sequence[Tuple[str, str, float]], doc_key: str) -> set:
    return {member for zset, member, _score in entries if zset == doc_key}


def memory_postings(ctx: MigrationContext, plan: RekeyPlan) -> List[Report]:
    """Every transcript exchange and fact indexed again under the target version, written back through its store."""
    from motet.core.memory.redis_store import RedisStore

    tid = plan.tenant_id
    reports: List[Report] = []
    for project in _memory_projects(ctx, tid):
        store = RedisStore(ctx.redis, project_id=project, tenant_id=tid, encryption_service=plan.encryption_service)
        indexes = {surface: plan.term_index(project_id=project, surface=surface)
                   for surface in set(RedisStore.TERM_SURFACES.values())}
        counts = {MOVED: 0, CURRENT: 0, POSTINGS_DROPPED: 0}
        ids = [redis_text(m) for m in ctx.redis.zrange(f"{tid}:mem:{project}:idx:global", 0, -1)]
        for start in range(0, len(ids), BATCH):
            for item_id, item in _open_each(store, ids[start:start + BATCH]):
                if item is None:
                    pipe = ctx.redis.pipeline()
                    dropped = sum(index.queue_remove(pipe, item_id, ctx.redis) for index in indexes.values())
                    pipe.execute()
                    if dropped:
                        counts[POSTINGS_DROPPED] += 1
                    continue
                surface = RedisStore.TERM_SURFACES.get(item.type or "")
                if not surface:
                    continue
                index = indexes[surface]
                wanted = _handles(index.entries(item.id, item.content or ""), index.doc_key(item.id))
                if wanted == set(index.handles_of(ctx.redis, item.id)):
                    counts[CURRENT] += 1
                    continue
                pipe = ctx.redis.pipeline()
                index.queue_remove(pipe, item.id, ctx.redis)
                pipe.execute()
                store.upsert(item)
                counts[MOVED] += 1
        reports.append(_tally("term_index", f"{tid}:{project}", counts))
    return reports


def _open_each(store: Any, ids: Sequence[str]) -> Iterator[Tuple[str, Any]]:
    """``(id, item)`` for each id; ``item`` None for a row that does not open (it is logged). Anything but an
    unreadable row (the vault or Valkey not answering) raises: the step fails and runs again."""
    try:
        by_id = {item.id: item for item in store.get_many(ids)}
        for item_id in ids:
            if item_id in by_id:
                yield item_id, by_id[item_id]
        return
    except RecordUnreadable as batch_exc:  # one row of the batch: read them one by one to find which
        logger.warning("tenant_rekey_memory_batch_reread", error=str(batch_exc))
    for item_id in ids:
        try:
            item = store.get(item_id)
        except RecordUnreadable as exc:
            logger.warning("tenant_rekey_memory_row_unreadable", item_id=item_id, error=str(exc))
            yield item_id, None
            continue
        if item is not None:
            yield item_id, item


# --- shelved conversations ---------------------------------------------------------


def _record_rows(cur: Any, tenant_id: str, keys: Sequence[str]) -> List[Tuple[Any, ...]]:
    from motet.core.records import change_log

    if not keys:
        return []
    cur.execute(f"SELECT key, family, value, b64, indexes, {change_log.EMBEDDING_SQL}, conversation_id, sequence "
                f"FROM {change_log.TABLE} WHERE tenant_id = %s AND key = ANY(%s) AND member = '' AND NOT deleted",
                (tenant_id, list(keys)))
    return list(cur.fetchall())


def _audit_connect() -> Callable[[], Any]:
    """A connection to this worker's audit database (the record); raises when it has none."""
    from motet.core.audit.ingest import audit_database_url

    url = audit_database_url()
    if not url:
        raise RuntimeError("no audit database on this worker: shelved conversations cannot be re-keyed")
    import psycopg

    def connect() -> Any:
        return psycopg.connect(url, autocommit=True)

    return connect


def ingest_backlog(ctx: MigrationContext, tenant_id: str, connect: Callable[[], Any]) -> int:
    """The tenant's change stream into the record until it is empty; returns the entries written.

    Run before any surface moves, so a conversation shelved since the last
    ingest is read as shelved (its mark is in the stream only), and after
    the last one, so the record holds every rewritten row: the rewrites of
    shelved rows are the stream's last entries, behind every live row's.
    """
    from motet.core.audit.ingest import CHANGES, drain_tenant
    from motet.core.workers.worker_utils import get_worker_id

    written = 0
    with connect() as conn:
        for _ in range(MAX_BACKLOG_PASSES):
            out = drain_tenant(ctx.redis, conn, tenant_id, consumer=get_worker_id(), spec=CHANGES)
            if not int(out.get("written") or 0):
                return written
            written += int(out["written"])
    raise RuntimeError(f"tenant {tenant_id}: the change stream was not empty after {MAX_BACKLOG_PASSES} passes")


def shelved(ctx: MigrationContext, plan: RekeyPlan, *, connect: Optional[Callable[[], Any]] = None) -> List[Report]:
    """The rows of shelved conversations, in the record only: vectors moved and exchange postings recomputed, each
    rewritten through the change log (``rekey_tenant`` ingests the stream after)."""
    from motet.core.distributed.tenant_keys import tenant_key
    from motet.core.memory.redis_store import RedisStore
    from motet.core.records import change_log
    from motet.core.records.conversation_shelf import _heads, _marks, shelving_keys

    tid = plan.tenant_id
    connect = connect or _audit_connect()
    counts = {MOVED: 0, CURRENT: 0, POSTINGS_DROPPED: 0}
    with connect() as conn:
        with conn.cursor() as cur:
            marks = _marks(cur, tid)
            heads = _heads(cur, tid, [cid for _project, cid in marks]) if marks else []
        leaving: List[Tuple[str, str]] = []  # (project, key)
        for project, conversation in marks:
            leaving.extend((project, key) for key in shelving_keys(heads, project, conversation))
        for start in range(0, len(leaving), BATCH):
            part = leaving[start:start + BATCH]
            project_of = dict((key, project) for project, key in part)
            with conn.cursor() as cur:
                rows = _record_rows(cur, tid, [key for _project, key in part])
            pipe = ctx.redis.pipeline(transaction=False)
            queued = 0
            for key, family, value, b64, indexes, sent, conversation, sequence in rows:
                key = str(key)
                mapping = change_log.decode_mapping(value, b64 or "", change_log.vector_bytes(sent))
                project = project_of.get(key, "")
                if family == change_log.VECTOR_FAMILY:
                    source = plan.source_of(mapping.get(DV_FIELD), key=key)
                    embedding = mapping.get(change_log.EMBEDDING_FIELD)
                    row_project = redis_text(mapping.get("project_id")) or "none"
                    moved = (plan.moved_bytes(embedding, source, project_id=row_project, surface=SURFACE_MEMORY,
                                              key=key) if source is not None and embedding else None)
                    if moved is None:
                        counts[CURRENT] += 1
                        continue
                    mapping[change_log.EMBEDDING_FIELD] = moved
                    mapping[DV_FIELD] = str(plan.target_version).encode("utf-8")
                    change_log.put_hash(pipe, tid, key, mapping, family=family,
                                        conversation_id=str(conversation or ""))
                    queued += 1
                    counts[MOVED] += 1
                    continue
                entries = [tuple(e) for e in (indexes or []) if e]
                if not any(str(e[0]).startswith("tidx:") for e in entries):
                    continue
                kept = [(str(z), str(m), float(s)) for z, m, s in entries if not str(z).startswith("tidx:")]
                item_id = key[len(f"mem:{project}:"):] if key.startswith(f"mem:{project}:") else key
                store = RedisStore(ctx.redis, project_id=project, tenant_id=tid,
                                   encryption_service=plan.encryption_service)
                try:
                    opened = store._items_from_hash_rows([(item_id, tenant_key(tid, key), mapping)])
                except RecordUnreadable as exc:
                    logger.warning("tenant_rekey_shelved_row_unreadable", tenant_id=tid, key=key, error=str(exc))
                    opened = []
                surface = RedisStore.TERM_SURFACES.get(opened[0].type or "") if opened else None
                fresh: List[Tuple[str, str, float]] = []
                if surface:
                    fresh = plan.term_index(project_id=project, surface=surface).entries(item_id,
                                                                                         opened[0].content or "")
                old_terms = sorted((str(z), str(m), float(s)) for z, m, s in entries if str(z).startswith("tidx:"))
                if opened and sorted(fresh) == old_terms:
                    counts[CURRENT] += 1
                    continue
                change_log.put_hash(pipe, tid, key, mapping, family=family, indexes=kept + fresh,
                                    conversation_id=str(conversation or ""),
                                    sequence=int(sequence) if sequence is not None else None)
                queued += 1
                counts[MOVED if opened else POSTINGS_DROPPED] += 1
            if queued:
                pipe.execute()
    return [_tally("shelved_conversation", tid, counts)]


# --- the step ------------------------------------------------------------------------


def rekey_tenant(ctx: MigrationContext, tenant_id: str, *,
                 connect: Optional[Callable[[], Any]] = None) -> List[Report]:
    """Move the tenant's search to its derivation version when an emergency rotation left ``rekey_from``; one
    report row per surface. Clears ``rekey_from`` when every surface is done; raises on any failure (the pending
    row stays and the step runs again)."""
    from motet.core.security.tenant_key_rotation import finish_rekey

    service = ctx.encryption_service
    row = service.tenant_key_row(tenant_id, fresh=True)
    if row.rekey_from is None:
        return [{"store": "tenant_key", "key": tenant_id, "status": CURRENT}]
    plan = RekeyPlan(tenant_id=tenant_id, source_version=row.rekey_from, target_version=row.derivation_version,
                     encryption_service=service)
    logger.info("tenant_rekey_started", tenant_id=tenant_id, source_version=plan.source_version,
                target_version=plan.target_version)
    connect = connect or _audit_connect()
    backlog = ingest_backlog(ctx, tenant_id, connect)
    reports = (memory_vectors(ctx, plan) + chunks(ctx, plan) + tool_vectors(ctx, plan)
               + memory_postings(ctx, plan) + shelved(ctx, plan, connect=connect))
    rewritten = ingest_backlog(ctx, tenant_id, connect)
    finish_rekey(tenant_id, plan.target_version, encryption_service=service)
    logger.info("tenant_rekey_finished", tenant_id=tenant_id, target_version=plan.target_version, backlog=backlog,
                rewritten=rewritten,
                reports=[{k: r[k] for k in r if k != "store"} for r in reports])
    return reports


__all__ = ["REKEY_ID", "RekeyPlan", "RowWithoutVersion", "chunks", "ingest_backlog", "memory_postings", "memory_vectors", "rekey_tenant", "shelved",
           "tool_vectors"]
