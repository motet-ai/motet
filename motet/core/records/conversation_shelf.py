"""
Motet - Records: shelving a conversation into Postgres, and putting it back

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    The platform's side of shelved conversations (the seat's side and the
    two keys are ``motet.core.conversations.shelf``). ``records.kv`` holds
    every row of a conversation with its ``conversation_id``; shelving
    removes the conversation's working rows from the tenant's Valkey and
    leaves them there.

    - ``shelving_keys``: the rows that leave. A memory row of the
      conversation in conversation scope (its own conversation index and
      ``idx:conversation``) that is not a fact and not the conversation's
      search summary, and the vector row of each. A conversation without a
      search summary keeps its exchanges (and their vectors), which search
      reaches directly. Everything else stays: the conversation's record,
      owner and lineage, its transcript counter, its search summary and that
      summary's vector, and every fact.
    - ``shelve_conversation``: under the conversation's lock, sets the
      shelved key and reads the active key in one transaction (a turn that
      holds it stops the shelving), then removes each leaving row whose
      Valkey copy is exactly the copy ``records.kv`` holds, with its index
      entries. A row that differs stays. Nothing is logged: the record
      keeps the rows.
    - ``restore_conversation``: under the same lock, writes the
      conversation's rows back where Valkey has none (the rebuild's
      restore, limited to one conversation) and removes the shelved key.
    - ``shelved_page``: a shelved conversation's transcript rows by
      sequence, sealed; ``shelved_exchanges``: the exchanges of shelved
      conversations nearest a query vector, sealed;
      ``older_exchanges``: the detailed search, every shelved exchange of
      one person in a project (the newest ``cap`` at most) compared with
      the query, sealed. Both rank in Postgres: pgvector's cosine distance
      over the ``embedding`` column (an exact scan, no index); only the
      best rows leave the database.
    - ``shelved_keys``: every leaving key of the tenant's shelved
      conversations, which a rebuild of a lost Valkey leaves in the record.
    - ``prune_shelved_exchanges``: exchanges of a shelved conversation past
      the project's search retention, deleted from ``records.kv`` (they are
      not in Valkey).
    - ``shelve_idle_conversations``: the platform job's pass.

Dependencies:
    - motet.core.records.change_log: ``records.kv``, the restore, the change of the shelved key
    - motet.core.conversations.shelf: the shelved and active keys, the period
    - motet.core.distributed.redis_manager: the conversation's lock (platform Valkey)
    - psycopg (through the caller's connection)
    - pgvector (``<=>``, ``vector_dims`` on ``records.kv.embedding``)

Usage:
    from motet.core.records import conversation_shelf
    counts = conversation_shelf.shelve_conversation(redis, conn, "acme", "default", conversation_id)
    conversation_shelf.restore_conversation(redis, conn, "acme", "default", conversation_id)

Notes:
    - ``redis`` is a client that returns bytes (a vector's embedding is
      compared byte for byte); the tenant's keys go through the platform's
      routing like every platform pass.
    - The lock is ``lock:platform:conversation_shelf:{tenant}:{conversation}``:
      shelving skips a held lock, a restore waits for it.
"""

from __future__ import annotations

import base64
import json
import math
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import structlog

from motet.core.conversations.shelf import active_logical, shelved_logical
from motet.core.distributed.tenant_keys import scoped_lock_key, tenant_key
from motet.core.records import change_log
from motet.core.records.change_log import TABLE, decode_mapping

logger = structlog.get_logger(__name__)

SHELVED_PREFIX = "conv:shelved:"
EXCHANGE_TYPE = "exchange"
LOCK_TTL_SECONDS = 300
# Conversations one pass shelves in one tenant, oldest first: a backlog drains over a few passes.
PER_TENANT_PER_PASS = 200


@dataclass(frozen=True)
class Head:
    """A hash row of a conversation in ``records.kv``, without its value: what decides whether it leaves."""

    conversation_id: str
    key: str
    family: str
    indexes: Tuple[str, ...]
    memory_type: str


# --- which rows leave ----------------------------------------------------------


def _memory_type(value: Any, b64: str) -> str:
    raw = (value or {}).get("memory_type") if isinstance(value, dict) else None
    if raw is None:
        return ""
    if "memory_type" in [n for n in (b64 or "").split(",") if n]:
        try:
            return base64.b64decode(raw).decode("utf-8", "replace")
        except (ValueError, TypeError):
            return ""
    return str(raw)


def _heads(cur: Any, tenant_id: str, conversation_ids: Sequence[str]) -> List[Head]:
    cur.execute(
        f"SELECT conversation_id, key, family, indexes, "
        f"CASE WHEN family = 'vector' THEN jsonb_build_object('memory_type', value->'memory_type') END, b64 "
        f"FROM {TABLE} WHERE tenant_id = %s AND conversation_id = ANY(%s) AND kind = 'hash' AND NOT deleted "
        "AND family IN ('memory', 'vector')",
        (tenant_id, list(conversation_ids)),
    )
    heads: List[Head] = []
    for conversation_id, key, family, indexes, vector_type, b64 in cur.fetchall():
        names = tuple(str(entry[0]) for entry in (indexes or []) if entry)
        heads.append(Head(str(conversation_id), str(key), str(family), names,
                          _memory_type(vector_type, b64) if family == "vector" else ""))
    return heads


def shelving_keys(heads: Iterable[Head], project_id: str, conversation_id: str) -> List[str]:
    """The logical keys of the conversation's rows that leave Valkey when it is shelved."""
    from motet.core.memory.constants import FACTS_INDEX
    from motet.core.memory.summaries import summary_id

    prefix = f"mem:{project_id}:"
    own_index = f"{prefix}conversation:{conversation_id}:idx"
    scope_index = f"{prefix}idx:conversation"
    facts_index = f"{prefix}{FACTS_INDEX}"
    summary = summary_id(conversation_id)
    memory: Dict[str, Head] = {}
    vectors: Dict[str, Head] = {}
    for head in heads:
        if head.conversation_id != conversation_id:
            continue
        if head.family == "memory" and head.key.startswith(prefix):
            memory[head.key[len(prefix):]] = head
        elif head.family == "vector" and head.key.startswith("memvec:"):
            vectors[head.key[len("memvec:"):]] = head
    keeps_exchanges = summary not in memory
    exchanges = {mid for mid, head in vectors.items() if head.memory_type == EXCHANGE_TYPE}
    leaving: List[str] = []
    for mid, head in memory.items():
        names = set(head.indexes)
        if own_index not in names or scope_index not in names or facts_index in names or mid == summary:
            continue
        if keeps_exchanges and mid in exchanges:
            continue
        leaving.append(head.key)
        if mid in vectors:
            leaving.append(vectors[mid].key)
    return leaving


def _marks(cur: Any, tenant_id: str) -> List[Tuple[str, str]]:
    """(project, conversation) of every shelved conversation of the tenant, from the record."""
    cur.execute(f"SELECT key FROM {TABLE} WHERE tenant_id = %s AND family = 'conversation' AND kind = 'string' "
                "AND NOT deleted AND starts_with(key, %s)", (tenant_id, SHELVED_PREFIX))
    out: List[Tuple[str, str]] = []
    for (key,) in cur.fetchall():
        project_id, _, conversation_id = str(key)[len(SHELVED_PREFIX):].partition(":")
        if project_id and conversation_id:
            out.append((project_id, conversation_id))
    return out


def shelved_keys(cur: Any, tenant_id: str) -> Set[str]:
    """Every row a rebuild of the tenant's Valkey leaves in the record: the leaving rows of its shelved
    conversations."""
    marks = _marks(cur, tenant_id)
    if not marks:
        return set()
    heads = _heads(cur, tenant_id, [cid for _project, cid in marks])
    keys: Set[str] = set()
    for project_id, conversation_id in marks:
        keys.update(shelving_keys(heads, project_id, conversation_id))
    return keys


# --- the lock and the marks ------------------------------------------------------


def _lock_key(tenant_id: str, conversation_id: str) -> str:
    return scoped_lock_key(None, f"conversation_shelf:{tenant_id}:{conversation_id}")


def _lock(tenant_id: str, conversation_id: str, *, wait_seconds: float) -> Any:
    """The conversation's lock, waiting up to ``wait_seconds``; None when another holds it after that."""
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync
    from motet.core.workers.concurrency_primitives import worker_sleep

    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        lock = acquire_distributed_lock_sync("conversation_shelf", _lock_key(tenant_id, conversation_id),
                                             ttl_seconds=LOCK_TTL_SECONDS)
        if lock is not None or time.monotonic() >= deadline:
            return lock
        worker_sleep(0.1)


def _mark(redis: Any, tenant_id: str, project_id: str, conversation_id: str) -> bool:
    """Set the shelved key unless a turn holds the active key; True when it is set."""
    logical = shelved_logical(project_id, conversation_id)
    value = json.dumps({"shelved_at": time.time()})
    pipe = redis.pipeline()
    pipe.set(tenant_key(tenant_id, logical), value)
    change_log.put_string(pipe, tenant_id, logical, value, family="conversation")
    pipe.exists(tenant_key(tenant_id, active_logical(project_id, conversation_id)))
    if not pipe.execute()[-1]:
        return True
    _unmark(redis, tenant_id, project_id, conversation_id)
    return False


def _unmark(redis: Any, tenant_id: str, project_id: str, conversation_id: str) -> None:
    logical = shelved_logical(project_id, conversation_id)
    pipe = redis.pipeline()
    pipe.delete(tenant_key(tenant_id, logical))
    change_log.delete(pipe, tenant_id, logical, family="conversation", kind=change_log.KIND_STRING)
    pipe.execute()


# --- shelving and putting back ---------------------------------------------------------


def _bytes(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    return str(value).encode("utf-8")


def _same(held: Any, logged: Dict[str, Any]) -> bool:
    """Whether Valkey's hash is exactly the row the record holds."""
    if not held:
        return False
    return ({_bytes(k): _bytes(v) for k, v in dict(held).items()}
            == {_bytes(k): _bytes(v) for k, v in logged.items()})


def _full_rows(cur: Any, tenant_id: str, keys: Sequence[str]) -> List[Tuple[str, Any, str, Any, Optional[bytes]]]:
    """(key, value, b64, indexes, embedding) of each live row named."""
    if not keys:
        return []
    cur.execute(f"SELECT key, value, b64, indexes, {change_log.EMBEDDING_SQL} FROM {TABLE} WHERE tenant_id = %s "
                "AND key = ANY(%s) AND member = '' AND NOT deleted", (tenant_id, list(keys)))
    return [(str(key), value, b64 or "", indexes, change_log.vector_bytes(sent))
            for key, value, b64, indexes, sent in cur.fetchall()]


def shelve_conversation(redis: Any, conn: Any, tenant_id: str, project_id: str, conversation_id: str,
                        *, batch: int = 200) -> Dict[str, Any]:
    """Shelve one conversation; counts of the rows removed and of those left because Valkey differs.

    ``skipped`` says why nothing was done: ``locked`` (a restore or another
    pass holds it) or ``active`` (a turn ran in it within the period).
    """
    lock = _lock(tenant_id, conversation_id, wait_seconds=0)
    if lock is None:
        return {"skipped": "locked"}
    try:
        if not _mark(redis, tenant_id, project_id, conversation_id):
            return {"skipped": "active"}
        with conn.cursor() as cur:
            keys = shelving_keys(_heads(cur, tenant_id, [conversation_id]), project_id, conversation_id)
        counts = {"removed": 0, "differs": 0}
        for start in range(0, len(keys), batch):
            with conn.cursor() as cur:
                rows = _full_rows(cur, tenant_id, keys[start:start + batch])
            probe = redis.pipeline(transaction=False)
            for key, *_rest in rows:
                probe.hgetall(tenant_key(tenant_id, key))
            held = probe.execute() if rows else []
            remove = redis.pipeline(transaction=False)
            for (key, value, b64, indexes, embedding), current in zip(rows, held):
                if not _same(current, decode_mapping(value, b64, embedding)):
                    counts["differs"] += 1
                    continue
                remove.delete(tenant_key(tenant_id, key))
                for zset, member, *_score in indexes or []:
                    remove.zrem(tenant_key(tenant_id, str(zset)), str(member))
                counts["removed"] += 1
            remove.execute()
        logger.info("conversation_shelved", tenant_id=tenant_id, project_id=project_id,
                    conversation_id=conversation_id, **counts)
        return counts
    finally:
        lock.release_sync()


def restore_conversation(redis: Any, conn: Any, tenant_id: str, project_id: str, conversation_id: str,
                         *, wait_seconds: float = 45.0, batch: int = 500) -> Dict[str, Any]:
    """Put a shelved conversation's rows back into Valkey and clear its shelved key; ``restored`` 0 when it was not
    shelved. Raises when the lock is not had within ``wait_seconds``."""
    lock = _lock(tenant_id, conversation_id, wait_seconds=wait_seconds)
    if lock is None:
        raise TimeoutError(f"conversation {conversation_id!r}: another restore or shelving still holds it")
    try:
        if not redis.exists(tenant_key(tenant_id, shelved_logical(project_id, conversation_id))):
            return {"restored": 0, "present": 0}
        started = time.monotonic()
        with conn.transaction(), conn.cursor(name=f"conversation_restore_{uuid.uuid4().hex}") as cur:
            counts = change_log.restore_rows(redis, cur, tenant_id, batch, conversation_id=conversation_id)
        _unmark(redis, tenant_id, project_id, conversation_id)
        logger.info("conversation_unshelved", tenant_id=tenant_id, project_id=project_id,
                    conversation_id=conversation_id, seconds=round(time.monotonic() - started, 3), **counts)
        return counts
    finally:
        lock.release_sync()


# --- reading a shelved conversation ------------------------------------------------


def _sealed(key: str, value: Any, b64: str, embedding: Optional[bytes] = None) -> Dict[str, Any]:
    """A row as the seat opens it: the logged value, bytes fields base64 and named in ``b64``."""
    mapping = dict(value or {})
    names = [n for n in (b64 or "").split(",") if n]
    if embedding is not None:
        mapping[change_log.EMBEDDING_FIELD] = base64.b64encode(embedding).decode("ascii")
        names.append(change_log.EMBEDDING_FIELD)
    return {"key": key, "value": mapping, "b64": ",".join(names)}


def shelved_page(conn: Any, tenant_id: str, project_id: str, conversation_id: str, *, before: Optional[int],
                 count: int) -> Dict[str, Any]:
    """The newest ``count`` transcript rows below sequence ``before`` (all when None), sealed, oldest first, and
    ``more`` when older rows remain."""
    if count <= 0:
        return {"rows": [], "more": False}
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT key, value, b64 FROM {TABLE} WHERE tenant_id = %s AND conversation_id = %s "
            "AND family = 'memory' AND kind = 'hash' AND NOT deleted AND sequence IS NOT NULL "
            "AND starts_with(key, %s) AND (%s::bigint IS NULL OR sequence < %s::bigint) "
            "ORDER BY sequence DESC LIMIT %s",
            (tenant_id, conversation_id, f"mem:{project_id}:", before, before, count + 1),
        )
        rows = cur.fetchall()
    more = len(rows) > count
    return {"rows": [_sealed(str(k), v, b) for k, v, b in reversed(rows[:count])], "more": more}


def _similarity(value: Any) -> float:
    """1 - pgvector's cosine distance; -1 where it has none (a zero vector)."""
    similarity = float(value) if value is not None else -1.0
    return similarity if math.isfinite(similarity) else -1.0


def shelved_exchanges(conn: Any, tenant_id: str, project_id: str, conversation_ids: Sequence[str],
                      query_vector: bytes, *, per_conversation: int) -> Dict[str, Any]:
    """The ``per_conversation`` exchanges of each conversation nearest ``query_vector`` (float32, the stored form),
    ranked in Postgres by cosine distance, sealed, with their similarities; a vector of another length (another
    embedding model) is not compared."""
    query = change_log.vector_literal(query_vector)
    if query is None or not conversation_ids or per_conversation <= 0:
        return {"rows": [], "similarities": []}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT key, similarity FROM (SELECT key, 1 - (embedding <=> %(query)s::vector) AS similarity, "
            "row_number() OVER (PARTITION BY conversation_id ORDER BY embedding <=> %(query)s::vector, key) AS rank "
            f"FROM {TABLE} WHERE tenant_id = %(tenant)s AND conversation_id = ANY(%(conversations)s) "
            "AND family = 'vector' AND kind = 'hash' AND NOT deleted AND embedding IS NOT NULL "
            f"AND vector_dims(embedding) = %(dims)s AND {_text_field('memory_type')} = %(type)s "
            f"AND {_text_field('project_id')} = %(project)s) ranked WHERE rank <= %(per)s",
            {"query": query, "tenant": tenant_id, "conversations": list(conversation_ids),
             "dims": len(query_vector) // 4, "type": EXCHANGE_TYPE, "project": project_id,
             "per": int(per_conversation)},
        )
        chosen = cur.fetchall()
    keys = {f"mem:{project_id}:{str(key)[len('memvec:'):]}": _similarity(similarity) for key, similarity in chosen}
    with conn.cursor() as cur:
        rows = _full_rows(cur, tenant_id, list(keys))
    rows.sort(key=lambda row: -keys[row[0]])
    return {"rows": [_sealed(key, value, b64) for key, value, b64, _i, _e in rows],
            "similarities": [keys[row[0]] for row in rows]}


def _text_field(name: str) -> str:
    """SQL: a logged hash field as text, whether it was logged as text or as base64 (named in ``b64``)."""
    return (f"(CASE WHEN '{name}' = ANY(string_to_array(b64, ',')) "
            f"THEN convert_from(decode(value->>'{name}', 'base64'), 'UTF8') ELSE value->>'{name}' END)")


def older_exchanges(conn: Any, tenant_id: str, project_id: str, principal_id: str, query_vector: bytes, *,
                    limit: int, cap: int, at_from: Optional[float] = None,
                    at_to: Optional[float] = None) -> Dict[str, Any]:
    """The detailed search: the ``limit`` exchanges of the person's shelved conversations in the project nearest
    ``query_vector`` (float32, the stored form), ranked in Postgres by cosine distance over every one of them (an
    exact scan), sealed, with their similarities.

    At most the newest ``cap`` exchange vectors (by the exchange's time) are compared; ``capped`` says older ones
    were left. ``at_from`` / ``at_to`` (epoch seconds) bound the exchange's time. A vector of another length or
    vector transform (another embedding model) is counted in ``skipped``, not compared. Nothing is written.
    """
    from motet.core.retrieval.vector_transform import VECTOR_TRANSFORM_VERSION, VT_FIELD

    with conn.cursor() as cur:
        conversations = [cid for project, cid in _marks(cur, tenant_id) if project == project_id]
    out: Dict[str, Any] = {"rows": [], "similarities": [], "conversations": len(conversations), "scanned": 0,
                           "skipped": 0, "capped": False}
    query = change_log.vector_literal(query_vector)
    if not conversations or query is None:
        return out
    at = f"({_text_field('at')})::float8"
    comparable = (f"COALESCE(embedding IS NOT NULL AND vector_dims(embedding) = %(dims)s "
                  f"AND {_text_field('project_id')} = %(project)s AND {_text_field(VT_FIELD)} = %(vt)s, false)")
    with conn.cursor() as cur:
        cur.execute(
            f"WITH newest AS (SELECT key, embedding, ok, row_number() OVER (ORDER BY at DESC, key) AS n FROM ("
            f"SELECT key, embedding, {comparable} AS ok, {at} AS at FROM {TABLE} "
            "WHERE tenant_id = %(tenant)s AND conversation_id = ANY(%(conversations)s) AND family = 'vector' "
            f"AND kind = 'hash' AND NOT deleted AND {_text_field('principal_id')} = %(principal)s "
            f"AND {_text_field('memory_type')} = %(type)s "
            f"AND (%(at_from)s::float8 IS NULL OR {at} >= %(at_from)s::float8) "
            f"AND (%(at_to)s::float8 IS NULL OR {at} < %(at_to)s::float8)) found "
            "ORDER BY at DESC, key LIMIT %(cap)s + 1), "
            "counts AS (SELECT count(*) FILTER (WHERE n <= %(cap)s AND ok) AS scanned, "
            "count(*) FILTER (WHERE n <= %(cap)s AND NOT ok) AS skipped, count(*) > %(cap)s AS capped FROM newest) "
            "SELECT counts.scanned, counts.skipped, counts.capped, best.key, best.similarity FROM counts "
            "LEFT JOIN LATERAL (SELECT key, 1 - (embedding <=> %(query)s::vector) AS similarity FROM newest "
            "WHERE ok AND n <= %(cap)s ORDER BY embedding <=> %(query)s::vector, key LIMIT %(limit)s) best ON true",
            {"tenant": tenant_id, "conversations": conversations, "principal": principal_id, "type": EXCHANGE_TYPE,
             "project": project_id, "vt": str(VECTOR_TRANSFORM_VERSION), "dims": len(query_vector) // 4,
             "at_from": at_from, "at_to": at_to, "cap": int(cap), "query": query, "limit": max(1, int(limit))},
        )
        found = cur.fetchall()
    if found:
        out["scanned"], out["skipped"], out["capped"] = int(found[0][0]), int(found[0][1]), bool(found[0][2])
    keys = {f"mem:{project_id}:{str(key)[len('memvec:'):]}": _similarity(similarity)
            for _s, _k, _c, key, similarity in found if key is not None}
    if keys:
        with conn.cursor() as cur:
            rows = _full_rows(cur, tenant_id, list(keys))
        rows.sort(key=lambda row: -keys[row[0]])
        out["rows"] = [_sealed(key, value, b64) for key, value, b64, _i, _e in rows]
        out["similarities"] = [keys[row[0]] for row in rows]
    return out


# --- retention ---------------------------------------------------------------------


def _created(names_scores: Any, scope_index: str) -> Optional[float]:
    for entry in names_scores or []:
        if entry and str(entry[0]) == scope_index and len(entry) > 2:
            return float(entry[2])
    return None


def prune_shelved_exchanges(conn: Any, tenant_id: str, project_id: str, *, days: int, now: float,
                            is_exchange: Callable[[str, Dict[str, Any]], bool],
                            limit: int = PER_TENANT_PER_PASS) -> Dict[str, int]:
    """Delete from ``records.kv`` the exchanges (and their vectors) of the project's shelved conversations stored
    more than ``days`` ago. ``is_exchange(key, mapping)`` opens a sealed row and says whether it is one."""
    cutoff = now - float(days) * 86400.0
    scope_index = f"mem:{project_id}:idx:conversation"
    counts = {"candidates": 0, "deleted": 0, "skipped_locked": 0}
    with conn.cursor() as cur:
        marks = [cid for project, cid in _marks(cur, tenant_id) if project == project_id]
    for conversation_id in marks:
        if counts["deleted"] >= limit:
            break
        lock = _lock(tenant_id, conversation_id, wait_seconds=0)
        if lock is None:
            counts["skipped_locked"] += 1
            continue
        try:
            with conn.cursor() as cur:
                # Still shelved: a restore since the marks were read put its rows back, and the pass in Valkey
                # deletes them there.
                cur.execute(f"SELECT 1 FROM {TABLE} WHERE tenant_id = %s AND key = %s AND NOT deleted",
                            (tenant_id, shelved_logical(project_id, conversation_id)))
                if cur.fetchone() is None:
                    continue
                keys = [k for k in shelving_keys(_heads(cur, tenant_id, [conversation_id]), project_id,
                                                 conversation_id) if k.startswith("mem:")]
                rows = _full_rows(cur, tenant_id, keys)
            doomed: List[str] = []
            for key, value, b64, indexes, _embedding in rows:
                created = _created(indexes, scope_index)
                if created is None or created >= cutoff:
                    continue
                counts["candidates"] += 1
                if is_exchange(key, decode_mapping(value, b64)):
                    doomed.extend([key, f"memvec:{key.rsplit(':', 1)[-1]}"])
            doomed = doomed[: 2 * max(0, limit - counts["deleted"])]
            if doomed:
                with conn.transaction(), conn.cursor() as cur:
                    cur.execute(f"DELETE FROM {TABLE} WHERE tenant_id = %s AND key = ANY(%s)", (tenant_id, doomed))
                counts["deleted"] += len(doomed) // 2
        finally:
            lock.release_sync()
    if counts["deleted"]:
        logger.info("shelved_exchanges_pruned", tenant_id=tenant_id, project_id=project_id, days=days, **counts)
    return counts


# --- the job's pass ------------------------------------------------------------------


def idle_conversations(cur: Any, tenant_id: str, *, cutoff: float) -> List[Tuple[float, str, str]]:
    """(last turn, project, conversation) of the tenant's conversations with no turn since ``cutoff`` that are not
    shelved, oldest first, from the record's conversation rows."""
    shelved = set(_marks(cur, tenant_id))
    cur.execute(f"SELECT key, member, value FROM {TABLE} WHERE tenant_id = %s AND family = 'conversation' "
                "AND kind = 'field' AND NOT deleted AND starts_with(key, 'conv:')", (tenant_id,))
    idle: List[Tuple[float, str, str]] = []
    for key, member, value in cur.fetchall():
        try:
            entry = json.loads(value) if isinstance(value, str) else value
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("id") != member:
            continue
        project_id = str(key).split(":", 2)[1] if str(key).count(":") >= 2 else ""
        try:
            last = float(entry.get("updated_at") or entry.get("created_at") or 0)
        except (TypeError, ValueError):
            continue
        if project_id and last and last < cutoff and (project_id, str(member)) not in shelved:
            idle.append((last, project_id, str(member)))
    idle.sort()
    return idle


def shelve_idle_conversations(redis: Any, connect: Callable[[], Any], tenants: Sequence[str], *, days: int,
                              now: Optional[float] = None, drain: Optional[Callable[[Any, Any, str], Any]] = None,
                              limit: int = PER_TENANT_PER_PASS) -> Dict[str, Any]:
    """One pass: in each awake tenant, shelve up to ``limit`` conversations with no turn for ``days`` days.

    ``drain(redis, conn, tenant)`` brings the record up to date first, so a
    row's newest change is compared. A tenant whose Valkey sleeps is left
    for the first pass after it wakes.
    """
    from motet.core.distributed.tenant_valkey_sleep import awake_only, skipped_tenant
    from motet.core.tenancy.tenant_status import tenant_disabled

    report: Dict[str, Any] = {"status": "success", "conversations": 0, "removed": 0, "differs": 0, "skipped": 0,
                              "failed": {}}
    if days <= 0:
        report["status"] = "off"
        return report
    cutoff = (time.time() if now is None else float(now)) - days * 86400.0
    for tenant_id in awake_only(tenants):
        if tenant_disabled(tenant_id):
            continue
        try:
            with connect() as conn:
                if drain is not None:
                    drain(redis, conn, tenant_id)
                with conn.cursor() as cur:
                    idle = idle_conversations(cur, tenant_id, cutoff=cutoff)[:limit]
                for _last, project_id, conversation_id in idle:
                    counts = shelve_conversation(redis, conn, tenant_id, project_id, conversation_id)
                    if counts.get("skipped"):
                        report["skipped"] += 1
                        continue
                    report["conversations"] += 1
                    report["removed"] += counts["removed"]
                    report["differs"] += counts["differs"]
        except Exception as exc:
            if skipped_tenant(exc, what="conversation_shelving", tenant_id=tenant_id):
                continue
            logger.error("conversation_shelving_failed", tenant_id=tenant_id, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
            report["failed"][tenant_id] = str(exc)[:200]
    if report["failed"]:
        report["status"] = "partial"
    report["at"] = datetime.now(timezone.utc).isoformat()
    return report


__all__ = [
    "Head", "PER_TENANT_PER_PASS", "idle_conversations", "prune_shelved_exchanges", "restore_conversation",
    "shelve_conversation", "shelve_idle_conversations", "shelved_exchanges", "shelved_keys", "shelved_page",
    "shelving_keys",
]
