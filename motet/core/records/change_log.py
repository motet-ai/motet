"""
Motet - Records: the change log of a tenant's live data

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    Customer data that seats write constantly (memory items, transcripts,
    memory vectors, conversation records, bundle state, paused workflow and
    turn checkpoints, spawn waits) and the tenant data a lost Valkey must
    not forget (disabled principals and revoked grants, the device
    registry, workspace records and tombstones) lives in Valkey. Every write of it
    also appends a change to the tenant's stream ``{T}:changes:{T}`` on the
    same pipeline (``put_hash`` and friends queue both on one round trip;
    a MULTI/EXEC transaction except for a row a Valkey Search index covers,
    such as a memory vector, which goes on ``row_pipeline``).
    The platform worker's ingest drains the stream into ``records.kv``
    (``write_changes``: per key, the newest change wins; a delete is a
    tombstone), and when a tenant's marker ``{T}:kv:built`` is missing it
    writes the tenant's live rows back (``rebuild_if_lost``, once across
    the platform members; ``tenant_restore`` runs it at the tenant's wake
    and from the ingest).

    A change names its family, its key (logical, without the tenant
    prefix), a member for a hash field or set member, its kind, the value
    as Valkey holds it, the index entries of a hash or a string (a memory
    item's, a paused checkpoint's), its expiry, for every memory and
    vector row of a conversation its conversation, and for a transcript
    row its sequence.

    ``records.kv`` is hash-partitioned by tenant (32 partitions). The
    ingest stores a vector row's vector (its ``embedding`` field, the
    float32 bytes Valkey holds) in the ``embedding`` column, a pgvector
    ``vector``, not in ``value`` (``vector_literal``); a rebuild reads it
    back exactly (``vector_send``, ``vector_bytes``) and puts it in the row.

Dependencies:
    - motet.core.distributed.tenant_keys: ``tenant_key``
    - motet.core.records.rebuild: ``rebuild_once`` (one rebuild of a lost tenant)
    - motet.core.records.conversation_shelf: the rows of shelved conversations a rebuild leaves out
    - motet.core.distributed.valkey_search: ``row_pipeline`` for a rebuilt row a search index covers
    - psycopg (ingest and rebuild, through the caller's connection)
    - pgvector (the ``vector`` type of the ``embedding`` column)

Usage:
    from motet.core.records import change_log
    pipe = redis.pipeline()                      # MULTI/EXEC (valkey_search.row_pipeline for an indexed row)
    change_log.put_hash(pipe, "acme", "mem:default:m1", mapping, family="memory",
                        indexes=[("mem:default:idx:global", "m1", 1726400000.0)])
    pipe.execute()

Notes:
    - Values stay as Valkey holds them: a memory item's or a bundle state
      value's sealed envelope reaches Postgres sealed; bytes fields (a vector's embedding) are
      carried as base64 and named in ``b64``.
    - A rebuild leaves in the record the rows shelved conversations keep
      there (``conversation_shelf.shelved_keys``); ``restore_rows`` with a
      ``conversation_id`` writes one conversation's rows back.
    - A rebuild writes a key back only where Valkey has none of the
      expected type (a JSON-string registry key is left in place, not
      HSET onto); a live write made after the loss wins over the
      restored copy. It sets each conversation's transcript counter to
      at least its highest stored sequence. A row of an ``INDEXED_FAMILIES``
      family (a memory vector) is written on its own plain round trip, not
      in the batch's MULTI/EXEC, with the row's write last.
    - A rebuild restores transcript counters before rows and then moves the
      change stream's id past the record's newest change (``XSETID``), so a
      change written after it sorts after the record. A field, set member
      or sorted-set member row with an expiry gives its key that expiry
      (the latest of its rows).
    - The stream is capped at ``STREAM_MAXLEN`` entries; past that (the
      platform down for a long time) the oldest unread changes are lost.
    - A vector with a NaN or an infinity, or bytes that are not float32
      values, is stored with no ``embedding`` (pgvector refuses them); a
      rebuild writes that row back without its vector.
"""

from __future__ import annotations

import base64
import json
import math
import struct
import uuid
from array import array
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import structlog

from motet.core.distributed.tenant_keys import tenant_key, normalize_tenant_id
from motet.core.distributed.valkey_search import row_pipeline
from motet.core.records.rebuild import rebuild_lock_key, rebuild_once
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

TABLE = "records.kv"
STREAM_MAXLEN = 1_000_000
KIND_HASH, KIND_STRING, KIND_FIELD, KIND_MEMBER, KIND_ZMEMBER = "hash", "string", "field", "member", "zmember"
KINDS = (KIND_HASH, KIND_STRING, KIND_FIELD, KIND_MEMBER, KIND_ZMEMBER)
# Families whose rows a Valkey Search index covers: written outside MULTI/EXEC (``row_pipeline``).
INDEXED_FAMILIES = frozenset({"vector"})
# A vector row's vector: held in ``records.kv.embedding`` (pgvector ``vector``), not inside ``value``.
VECTOR_FAMILY, EMBEDDING_FIELD = "vector", "embedding"
# The ``embedding`` column as bytes: pgvector's binary form (``vector_bytes`` reads it as Valkey holds it).
EMBEDDING_SQL = "vector_send(embedding)"


def vector_literal(raw: Optional[bytes]) -> Optional[str]:
    """pgvector's text form of a vector as Valkey holds it (little-endian float32), exact: each value is written as
    the double it widens to, which pgvector reads back to the same float32. None for no vector, bytes that are not
    float32 values, or a NaN or an infinity (pgvector refuses them)."""
    if not raw or len(raw) % 4:
        return None
    values = struct.unpack(f"<{len(raw) // 4}f", raw)
    if not all(math.isfinite(v) for v in values):
        return None
    return "[" + ",".join(map(repr, values)) + "]"


def vector_bytes(sent: Optional[bytes]) -> Optional[bytes]:
    """A vector as Valkey holds it (little-endian float32) from ``vector_send(embedding)`` (a 16-bit length,
    16 unused bits, then big-endian float32 values); None for none."""
    if sent is None:
        return None
    sent = bytes(sent)
    (dim,) = struct.unpack_from(">H", sent)
    values = array("f")
    values.frombytes(sent[4:4 + 4 * dim])
    values.byteswap()  # big-endian bytes to little-endian bytes, on any host
    return values.tobytes()
OP_PUT, OP_DELETE = "put", "delete"


def stream_logical(tenant_id: str) -> str:
    """The logical key of ``tenant_id``'s change stream."""
    return f"changes:{tenant_id}"


def stream_key(tenant_id: str) -> str:
    return tenant_key(tenant_id, stream_logical(tenant_id))


def built_marker_key(tenant_id: str) -> str:
    """Present while the tenant's live data is whole: set when the tenant is created (it has no record yet)
    and after each rebuild; gone with everything else when Valkey loses it."""
    return tenant_key(tenant_id, "kv:built")


def mark_built(redis: Any, tenant_id: str) -> None:
    """A new tenant's live data is whole: it has nothing in the record to restore."""
    redis.set(built_marker_key(tenant_id), "1", nx=True)


# --- the write side: queue a change beside the live write ------------------


def _encode_mapping(mapping: Mapping[Any, Any]) -> Tuple[Dict[str, str], List[str]]:
    out: Dict[str, str] = {}
    b64: List[str] = []
    for field, value in mapping.items():
        name = redis_text(field)
        if isinstance(value, (bytes, bytearray)):
            out[name] = base64.b64encode(bytes(value)).decode("ascii")
            b64.append(name)
        else:
            out[name] = redis_text(value)
    return out, b64


def _append(pipe: Any, tenant_id: str, fields: Dict[str, Any]) -> None:
    entry = {"tenant_id": tenant_id, **{k: ("" if v is None else str(v)) for k, v in fields.items()}}
    pipe.xadd(stream_key(tenant_id), entry, maxlen=STREAM_MAXLEN, approximate=True)


def put_hash(pipe: Any, tenant_id: str, key: str, mapping: Mapping[Any, Any], *, family: str,
             indexes: Sequence[Tuple[str, str, float]] = (), expires_at: Optional[float] = None,
             conversation_id: str = "", sequence: Optional[int] = None) -> None:
    """Queue the change for a whole hash written at ``key`` (logical), with its index entries (zset, member, score).

    ``conversation_id`` names the conversation a row belongs to (every memory and vector row of one);
    ``sequence`` a transcript row's turn.
    """
    value, b64 = _encode_mapping(mapping)
    _append(pipe, tenant_id, {
        "family": family, "key": key, "member": "", "kind": KIND_HASH, "op": OP_PUT,
        "value": json.dumps(value, separators=(",", ":")), "b64": ",".join(b64),
        "indexes": json.dumps([[z, m, float(s)] for z, m, s in indexes], separators=(",", ":")),
        "expires_at": expires_at, "conversation_id": conversation_id,
        "sequence": "" if sequence is None else int(sequence),
    })


def put_string(pipe: Any, tenant_id: str, key: str, value: str, *, family: str,
               expires_at: Optional[float] = None, indexes: Sequence[Tuple[str, str, float]] = ()) -> None:
    """Queue the change for a string written at ``key`` (logical), with its index entries (zset, member, score)."""
    _append(pipe, tenant_id, {"family": family, "key": key, "member": "", "kind": KIND_STRING, "op": OP_PUT,
                              "value": json.dumps(value),
                              "indexes": json.dumps([[z, m, float(s)] for z, m, s in indexes], separators=(",", ":")),
                              "expires_at": expires_at})


def put_field(pipe: Any, tenant_id: str, key: str, field: str, value: str, *, family: str,
              expires_at: Optional[float] = None) -> None:
    """One field of a hash whose fields change one at a time (the conversation registry); ``expires_at`` is the hash's."""
    _append(pipe, tenant_id, {"family": family, "key": key, "member": field, "kind": KIND_FIELD, "op": OP_PUT,
                              "value": json.dumps(value), "expires_at": expires_at})


def add_member(pipe: Any, tenant_id: str, key: str, member: str, *, family: str,
               expires_at: Optional[float] = None) -> None:
    """One member of a set; ``expires_at`` drops its row with the value it names (a key set's entry)."""
    _append(pipe, tenant_id, {"family": family, "key": key, "member": member, "kind": KIND_MEMBER, "op": OP_PUT,
                              "value": "", "expires_at": expires_at})


def add_zmember(pipe: Any, tenant_id: str, key: str, member: str, score: float, *, family: str,
                expires_at: Optional[float] = None) -> None:
    """One member of a sorted set with its score; ``expires_at`` drops its row (a tombstone's retire date)."""
    _append(pipe, tenant_id, {"family": family, "key": key, "member": member, "kind": KIND_ZMEMBER, "op": OP_PUT,
                              "value": json.dumps(float(score)), "expires_at": expires_at})


def delete(pipe: Any, tenant_id: str, key: str, *, family: str, member: str = "", kind: str = KIND_HASH) -> None:
    """Queue a tombstone: for a whole key (``member`` empty) or one field or set member."""
    _append(pipe, tenant_id, {"family": family, "key": key, "member": member, "kind": kind, "op": OP_DELETE,
                              "value": ""})


# --- the ingest side ----------------------------------------------------------


def _version(entry_id: str) -> Tuple[int, int]:
    ms, _, seq = entry_id.partition("-")
    return int(ms), int(seq or 0)


def row_from_change(entry_id: str, fields: Mapping[str, str]) -> Optional[Dict[str, Any]]:
    """A ``records.kv`` row from one stream entry; None for an entry that is not a change."""
    key = (fields.get("key") or "").strip()
    tenant = normalize_tenant_id(fields.get("tenant_id"))
    kind = fields.get("kind") or ""
    op = fields.get("op") or ""
    if not key or not tenant or kind not in KINDS or op not in (OP_PUT, OP_DELETE):
        return None
    version_ms, version_seq = _version(entry_id)
    expires = fields.get("expires_at") or ""
    sequence = fields.get("sequence") or ""
    deleted = op == OP_DELETE
    family = fields.get("family") or ""
    value: Optional[str] = None if deleted else (fields.get("value") or "null")
    b64 = fields.get("b64") or ""
    embedding: Optional[bytes] = None
    if value is not None and family == VECTOR_FAMILY and kind == KIND_HASH:
        value, b64, embedding = _split_embedding(value, b64)
    return {
        "tenant_id": tenant, "key": key, "member": fields.get("member") or "", "family": family,
        "kind": kind, "deleted": deleted, "value": value, "b64": b64, "embedding": embedding,
        "indexes": None if deleted else (fields.get("indexes") or "[]"),
        "expires_at": datetime.fromtimestamp(float(expires), tz=timezone.utc) if expires else None,
        "conversation_id": fields.get("conversation_id") or None,
        "sequence": int(sequence) if sequence else None,
        "version_ms": version_ms, "version_seq": version_seq,
    }


def _split_embedding(value: str, b64: str) -> Tuple[str, str, Optional[bytes]]:
    """A vector row's logged value without its ``embedding`` field, the ``b64`` list without it, and its bytes."""
    names = [n for n in b64.split(",") if n]
    mapping = json.loads(value)
    if EMBEDDING_FIELD not in names or not isinstance(mapping, dict) or EMBEDDING_FIELD not in mapping:
        return value, b64, None
    embedding = base64.b64decode(mapping.pop(EMBEDDING_FIELD))
    names.remove(EMBEDDING_FIELD)
    return json.dumps(mapping, separators=(",", ":")), ",".join(names), embedding


UPSERT_SQL = f"""
INSERT INTO {TABLE} (tenant_id, key, member, family, kind, deleted, value, b64, embedding, indexes, expires_at,
                     conversation_id, sequence, version_ms, version_seq, updated_at)
VALUES (%(tenant_id)s, %(key)s, %(member)s, %(family)s, %(kind)s, %(deleted)s, %(value)s::jsonb, %(b64)s,
        %(embedding)s::vector, %(indexes)s::jsonb, %(expires_at)s, %(conversation_id)s, %(sequence)s, %(version_ms)s,
        %(version_seq)s, now())
ON CONFLICT (tenant_id, key, member) DO UPDATE SET
    family = EXCLUDED.family, kind = EXCLUDED.kind, deleted = EXCLUDED.deleted, value = EXCLUDED.value,
    b64 = EXCLUDED.b64, embedding = EXCLUDED.embedding, indexes = EXCLUDED.indexes, expires_at = EXCLUDED.expires_at,
    conversation_id = EXCLUDED.conversation_id, sequence = EXCLUDED.sequence,
    version_ms = EXCLUDED.version_ms, version_seq = EXCLUDED.version_seq, updated_at = now()
WHERE ({TABLE}.version_ms, {TABLE}.version_seq) < (EXCLUDED.version_ms, EXCLUDED.version_seq)
"""


def collapse(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Per (tenant, key, member), only the newest change of a batch."""
    latest: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for row in rows:
        ident = (row["tenant_id"], row["key"], row["member"])
        held = latest.get(ident)
        if held is None or (held["version_ms"], held["version_seq"]) < (row["version_ms"], row["version_seq"]):
            latest[ident] = row
    return list(latest.values())


def write_changes(conn: Any, rows: Sequence[Dict[str, Any]]) -> int:
    """Apply a batch in one transaction (newest change per key; an older one never overwrites); the changes read."""
    if not rows:
        return 0
    with conn.transaction():
        with conn.cursor() as cur:
            cur.executemany(UPSERT_SQL, [_with_vector(row) for row in collapse(rows)])
    return len(rows)


def _with_vector(row: Dict[str, Any]) -> Dict[str, Any]:
    """The row's parameters with its vector in pgvector's text form (``vector_literal``)."""
    if row.get("embedding") is None:
        return row
    literal = vector_literal(row["embedding"])
    if literal is None:
        logger.warning("change_log_vector_not_stored", tenant_id=row.get("tenant_id"), key=row.get("key"),
                       length=len(row["embedding"]), reason="not finite float32 values")
    return {**row, "embedding": literal}


# --- the rebuild --------------------------------------------------------------


def decode_mapping(value: Any, b64: str, embedding: Optional[bytes] = None) -> Dict[str, Any]:
    """A logged hash as Valkey holds it: bytes fields decoded, a vector row's ``embedding`` from its column."""
    mapping = dict(value or {})
    for name in [n for n in (b64 or "").split(",") if n]:
        if name in mapping:
            mapping[name] = base64.b64decode(mapping[name])
    if embedding is not None:
        mapping[EMBEDDING_FIELD] = bytes(embedding)
    return mapping


def rebuild_tenant(redis: Any, conn: Any, tenant_id: str, *, batch: int = 500) -> Dict[str, int]:
    """Restore transcript counters, then write the live rows back where Valkey has no key (all but the rows of
    shelved conversations, which stay in the record), then move the change stream's id past the record.

    Counters come first so no transcript sequence number is handed out
    twice; the stream id moves to the record's newest change so a change
    written after the rebuild always sorts after what the record holds.
    Rows stream through a server-side cursor, ``batch`` at a time. The
    marker is ``rebuild_if_lost``'s to set.
    """
    from motet.core.records.conversation_shelf import shelved_keys

    with conn.cursor() as cur:
        counters = _restore_counters(redis, cur, tenant_id)
        shelved = shelved_keys(cur, tenant_id)
    with conn.transaction(), conn.cursor(name=f"kv_rebuild_{uuid.uuid4().hex}") as cur:
        counts = restore_rows(redis, cur, tenant_id, batch, skip_keys=shelved)
    counts["shelved"] = len(shelved)
    counts["counters"] = counters
    with conn.cursor() as cur:
        counts["stream_id_moved"] = int(_advance_stream_id(redis, cur, tenant_id))
    logger.info("kv_tenant_rebuilt", tenant_id=tenant_id, **counts)
    return counts


def _advance_stream_id(redis: Any, cur: Any, tenant_id: str) -> bool:
    """``XSETID`` the change stream to the record's newest change when the stream is behind it; True when moved."""
    cur.execute(f"SELECT version_ms, version_seq FROM {TABLE} WHERE tenant_id = %s "
                "ORDER BY version_ms DESC, version_seq DESC LIMIT 1", (tenant_id,))
    newest = cur.fetchone()
    if not newest:
        return False
    from motet.core.audit.ingest import GROUP

    key = stream_key(tenant_id)
    record_top = (int(newest[0]), int(newest[1]))
    # XSETID needs the stream. Create it the way the ingest does (its group, MKSTREAM), never by an
    # entry written and trimmed, which a seat's XADD landing in between would lose.
    try:
        redis.xgroup_create(key, GROUP, id="0", mkstream=True)
    except Exception as exc:
        if "BUSYGROUP" not in str(exc):
            raise
    info = redis.xinfo_stream(key)
    stream_top = _version(redis_text((info or {}).get("last-generated-id") or "0-0"))
    if stream_top >= record_top:
        return False
    try:
        redis.execute_command("XSETID", key, f"{record_top[0]}-{record_top[1]}")
    except Exception as exc:
        if "smaller" not in str(exc).lower():
            raise
        return False  # a live writer moved the stream past the record first: its ids already sort after it
    return True


def _restorable(tenant_id: str, key: str, retired: Dict[str, int]) -> bool:
    """Whether ``key``'s row has a family to go back to; otherwise counted in ``retired`` by its first two segments."""
    from motet.core.valkey_gateway.planes import UnclassifiedKey, plane_of

    try:
        plane_of(tenant_key(tenant_id, key))
        return True
    except UnclassifiedKey:
        shape = ":".join(key.split(":")[:2])
        retired[shape] = retired.get(shape, 0) + 1
        return False


def restore_rows(redis: Any, cur: Any, tenant_id: str, batch: int, *, conversation_id: Optional[str] = None,
                 skip_keys: Optional[Set[str]] = None) -> Dict[str, int]:
    """Write the tenant's live rows back where Valkey has none: every row, or with ``conversation_id`` that
    conversation's; rows keyed in ``skip_keys`` stay in the record."""
    scope = "" if conversation_id is None else "AND conversation_id = %s "
    cur.execute(
        f"SELECT key, member, kind, value, b64, indexes, expires_at, family, {EMBEDDING_SQL} FROM {TABLE} "
        f"WHERE tenant_id = %s {scope}AND NOT deleted AND (expires_at IS NULL OR expires_at > now()) "
        "ORDER BY key, member",
        (tenant_id,) if conversation_id is None else (tenant_id, conversation_id),
    )
    counts = {"restored": 0, "present": 0, "retired": 0}
    retired: Dict[str, int] = {}
    while True:
        rows = cur.fetchmany(batch)
        if not rows:
            break
        # A row of a family the runtime no longer has (a key no inventory family covers) is not
        # written back: its key would be refused, and nothing reads it.
        rows = [row for row in rows if (not skip_keys or row[0] not in skip_keys)
                and _restorable(tenant_id, row[0], retired)]
        if not rows:
            continue
        probe = redis.pipeline()
        for key, *_rest in rows:
            probe.type(tenant_key(tenant_id, key))
        present = [redis_text(kind) for kind in probe.execute()]
        pipe = redis.pipeline()
        indexed: List[Any] = []
        for (key, member, kind, value, b64, indexes, expires_at, family, sent), held in zip(rows, present):
            full = tenant_key(tenant_id, key)
            embedding = vector_bytes(sent)
            if kind == KIND_HASH:
                if held == "hash":
                    # A live write on the emptied Valkey left part of the hash: fill the fields it lacks,
                    # never over a field written since. A search index's row keeps its own plain round trip.
                    merge = row_pipeline(redis) if family in INDEXED_FAMILIES else pipe
                    for field, field_value in decode_mapping(value, b64, embedding).items():
                        merge.hsetnx(full, field, field_value)
                    for zset, index_member, score in indexes or []:
                        merge.zadd(tenant_key(tenant_id, zset), {index_member: float(score)}, nx=True)
                    if merge is not pipe:
                        indexed.append((merge, full, None))
                    counts["present"] += 1
                    continue
                if held not in ("none",):
                    counts["present"] += 1
                    continue
                expires = int(expires_at.timestamp()) if expires_at is not None else None
                if family in INDEXED_FAMILIES:
                    # A row a search index covers: its own plain round trip (row_pipeline), the row last.
                    row_pipe = row_pipeline(redis)
                    for zset, index_member, score in indexes or []:
                        row_pipe.zadd(tenant_key(tenant_id, zset), {index_member: float(score)}, nx=True)
                    row_pipe.hset(full, mapping=decode_mapping(value, b64, embedding))
                    indexed.append((row_pipe, full, expires))
                else:
                    pipe.hset(full, mapping=decode_mapping(value, b64, embedding))
                    if expires is not None:
                        pipe.expireat(full, expires)
                    for zset, index_member, score in indexes or []:
                        pipe.zadd(tenant_key(tenant_id, zset), {index_member: float(score)}, nx=True)
            elif kind == KIND_STRING:
                if held == "string":
                    counts["present"] += 1
                    continue
                if held not in ("none",):
                    counts["present"] += 1
                    continue
                pipe.set(full, value, exat=int(expires_at.timestamp()) if expires_at else None)
                for zset, index_member, score in indexes or []:
                    pipe.zadd(tenant_key(tenant_id, zset), {index_member: float(score)}, nx=True)
            elif kind == KIND_FIELD:
                if held not in ("none", "hash"):
                    counts["present"] += 1
                    continue
                pipe.hsetnx(full, member, value)
                _expire_key(pipe, full, expires_at)
            elif kind == KIND_MEMBER:
                if held not in ("none", "set"):
                    counts["present"] += 1
                    continue
                pipe.sadd(full, member)
                _expire_key(pipe, full, expires_at)
            elif kind == KIND_ZMEMBER:
                if held not in ("none", "zset"):
                    counts["present"] += 1
                    continue
                pipe.zadd(full, {member: float(value)}, nx=True)
                _expire_key(pipe, full, expires_at)
            counts["restored"] += 1
        pipe.execute()
        for row_pipe, full, expires in indexed:
            row_pipe.execute()
            if expires is not None:
                redis.expireat(full, expires)
    if retired:
        counts["retired"] = sum(retired.values())
        logger.warning("change_log_rows_of_retired_families_skipped", tenant_id=tenant_id, shapes=retired)
    return counts


def _expire_key(pipe: Any, full: str, expires_at: Optional[datetime]) -> None:
    """A field's or member's key lives until the latest expiry of the rows restored into it."""
    if expires_at is None:
        return
    when = int(expires_at.timestamp())
    pipe.expireat(full, when, nx=True)  # the key's first restored row gives it an expiry
    pipe.expireat(full, when, gt=True)  # a later row only lengthens it


def _restore_counters(redis: Any, cur: Any, tenant_id: str) -> int:
    cur.execute(
        f"SELECT conversation_id, max(sequence) FROM {TABLE} WHERE tenant_id = %s AND NOT deleted "
        "AND conversation_id IS NOT NULL AND sequence IS NOT NULL GROUP BY conversation_id",
        (tenant_id,),
    )
    counters = 0
    for conversation_id, highest in cur.fetchall():
        counter = tenant_key(tenant_id, f"conversation:{conversation_id}:transcript_seq")
        held = redis.get(counter)
        if held is None or int(redis_text(held) or 0) < int(highest):
            redis.set(counter, int(highest))
            counters += 1
    return counters


def rebuild_if_lost(redis: Any, conn: Any, tenant_id: str,
                    before: Optional[Callable[[], None]] = None) -> Optional[Dict[str, int]]:
    """Rebuild when the tenant's marker is gone (a flush or restore); None when it is present.

    One caller rebuilds a tenant (``rebuild_once``, lease
    ``lock:platform:kv_rebuild:{tenant}``); the others get None. ``before``
    runs first (the platform recreates the search indexes, which index the
    restored vector rows as they land, and the artifact listing).
    """
    def _rebuild() -> Dict[str, int]:
        if before is not None:
            before()
        return rebuild_tenant(redis, conn, tenant_id)

    return rebuild_once(redis, built_marker_key(tenant_id), rebuild_lock_key(tenant_id), _rebuild, label="kv")


def purge_tenant(conn: Any, tenant_id: str) -> int:
    """Delete every change-log row of a deleted tenant."""
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(f"DELETE FROM {TABLE} WHERE tenant_id = %s", (tenant_id,))
        return max(cur.rowcount, 0)


__all__ = [
    "EMBEDDING_FIELD", "EMBEDDING_SQL", "KINDS", "KIND_FIELD", "KIND_HASH", "KIND_MEMBER", "KIND_STRING", "KIND_ZMEMBER", "OP_DELETE", "OP_PUT", "STREAM_MAXLEN",
    "TABLE", "add_zmember",
    "add_member", "built_marker_key", "mark_built", "collapse", "delete", "purge_tenant", "put_field", "put_hash", "put_string",
    "decode_mapping", "rebuild_if_lost", "rebuild_tenant", "restore_rows", "row_from_change", "stream_key", "stream_logical", "vector_bytes", "vector_literal", "write_changes",
]
