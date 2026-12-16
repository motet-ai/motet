"""
Motet - The change log of tenants' live data: unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    A memory item's write is one transaction: its sealed hash, its index
    entries and one change in the tenant's stream naming the same value
    and indexes, its conversation (every memory and vector row of one) and
    a transcript row's sequence; a delete appends a tombstone. A stream
    entry becomes a ``records.kv`` row (bytes fields as base64, a vector
    row's vector in the ``embedding`` column); a batch keeps only the
    newest change per key.
    A rebuild writes back only keys Valkey has none of, with their index
    entries and binary fields, raises transcript counters to the highest
    stored sequence, and sets the tenant's marker; with the marker present
    nothing is rebuilt. A rebuilt memory vector row (a search index covers
    it) goes on its own plain pipeline, never the batch's MULTI/EXEC.

Dependencies:
    - motet.core.records.change_log, motet.core.memory.redis_store
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/core/test_change_log.py -q

Notes:
    - The SQL (the upsert's version guard, the server-side cursor) runs
      against Postgres in ``tests/integration/test_change_log_postgres.py``.
"""

from __future__ import annotations

import json
import random
import struct
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List

from motet.core.records import change_log
from tests.fixtures.memory_redis import MemoryRedis


class _Seal:
    """Stands in for the encrypted payload store: a readable 'envelope'."""

    def seal_json(self, *, key: str, payload: Any, isolation: Any, context: str) -> Dict[str, str]:
        return {"_envelope": json.dumps(payload, sort_keys=True), "tenant_id": isolation.tenant_id,
                "project_id": isolation.project_id or ""}

    def decrypt_json(self, *, key: str, data: Dict[Any, Any], isolation: Any, context: str) -> Any:
        return json.loads(data["_envelope"])


def _store(redis: MemoryRedis):
    from motet.core.memory.redis_store import RedisStore

    store = RedisStore(redis, project_id="default", tenant_id="acme", encryption_service=object())
    store._r = redis
    store._encrypted_store = _Seal()
    return store


def _changes(redis: MemoryRedis) -> List[Dict[str, str]]:
    return [fields for _id, fields in redis.xrange(change_log.stream_key("acme"))]


def test_a_memory_write_is_one_change_with_its_value_and_indexes() -> None:
    from motet.core.types import MemoryItem

    redis = MemoryRedis()
    store = _store(redis)
    item = MemoryItem(id="t:c1:3", content="turn", type="conversation_transcript", tenant_id="acme",
                      principal_id="u1", conversation_id="c1", metadata={"sequence": 3})
    store.upsert(item)

    (change,) = _changes(redis)
    assert change["key"] == "mem:default:t:c1:3" and change["family"] == "memory" and change["op"] == "put"
    assert json.loads(change["value"]) == redis.hgetall("acme:mem:default:t:c1:3")
    indexes = {zset for zset, _member, _score in json.loads(change["indexes"])}
    assert indexes == {"mem:default:idx:global", "mem:default:idx:conversation", "mem:default:principal:u1:idx",
                       "mem:default:conversation:c1:idx", "mem:default:conversation:c1:turns"}
    assert [score for zset, _member, score in json.loads(change["indexes"])
            if zset.endswith(":turns")] == [3.0]  # the turns index is scored by sequence
    assert change["conversation_id"] == "c1" and change["sequence"] == "3"

    store.delete("t:c1:3")
    tombstone = _changes(redis)[-1]
    assert tombstone["op"] == "delete" and tombstone["key"] == "mem:default:t:c1:3"
    assert not redis.exists("acme:mem:default:t:c1:3") and redis.zscore("acme:mem:default:idx:global", "t:c1:3") is None


def test_every_row_of_a_conversation_names_it_not_only_its_turns() -> None:
    from motet.core.types import MemoryItem

    redis = MemoryRedis()
    store = _store(redis)
    store.upsert(MemoryItem(id="tool-1", content="a tool call", type="tool_invocation", tenant_id="acme",
                            principal_id="u1", conversation_id="c1"))
    store.upsert(MemoryItem(id="note-1", content="a note", type="note", tenant_id="acme", principal_id="u1"))
    exchange, fact = _changes(redis)
    assert exchange["conversation_id"] == "c1" and exchange["sequence"] == ""
    assert fact["conversation_id"] == ""
    rows = [change_log.row_from_change(entry_id, fields)
            for entry_id, fields in redis.xrange(change_log.stream_key("acme"))]
    assert [r["conversation_id"] for r in rows] == ["c1", None]


def test_a_vector_row_names_its_conversation() -> None:
    from datetime import datetime, timezone

    from motet.core.memory.valkey_vector_store import ValkeyVectorStore, vector_row_mapping
    from motet.core.types import MemoryItem

    redis = MemoryRedis()
    store = ValkeyVectorStore.__new__(ValkeyVectorStore)
    store._key_prefix = "memvec:"
    def _logged(build: Any) -> None:
        pipe = redis.pipeline(transaction=False)
        build(pipe)
        pipe.execute()

    store._logged = _logged  # type: ignore[method-assign]
    at = datetime(2026, 12, 5, tzinfo=timezone.utc)
    for item_id, conversation in (("m1", "c1"), ("m2", None)):
        item = MemoryItem(id=item_id, content="x", type="conversation_exchange", tenant_id="acme",
                          conversation_id=conversation, created_at=at)
        store._write_row("acme", item_id, vector_row_mapping(item, b"\x00\x00\x80\x3f"))
    rows = [change_log.row_from_change(entry_id, fields)
            for entry_id, fields in redis.xrange(change_log.stream_key("acme"))]
    assert [r["conversation_id"] for r in rows] == ["c1", None]
    assert [r["embedding"] for r in rows] == [b"\x00\x00\x80\x3f"] * 2
    assert "embedding" not in json.loads(rows[0]["value"]) and "embedding" not in rows[0]["b64"].split(",")


def test_a_stream_entry_is_a_row_and_a_batch_keeps_the_newest() -> None:
    redis = MemoryRedis()
    pipe = redis.pipeline()
    change_log.put_hash(pipe, "acme", "memvec:m1", {"embedding": b"\x00\x01", "tags": "a"}, family="vector")
    change_log.put_hash(pipe, "acme", "memvec:m1", {"embedding": b"\x02", "tags": "b"}, family="vector")
    pipe.execute()
    rows = [change_log.row_from_change(entry_id, fields)
            for entry_id, fields in redis.xrange(change_log.stream_key("acme"))]
    # A vector row's vector goes to its own column, the bytes Valkey holds; the rest stays in ``value``.
    assert rows[0]["b64"] == "" and rows[0]["embedding"] == b"\x00\x01" and rows[0]["deleted"] is False
    (newest,) = change_log.collapse(rows)
    assert json.loads(newest["value"]) == {"tags": "b"} and newest["embedding"] == b"\x02"
    assert change_log.row_from_change("1-0", {"tenant_id": "acme", "key": "k", "kind": "nope", "op": "put"}) is None


def _sent(*values: float) -> bytes:
    """``vector_send``'s form of a vector: a 16-bit length, 16 unused bits, big-endian float32 values."""
    return struct.pack(f">HH{len(values)}f", len(values), 0, *values)


def test_a_vector_goes_to_pgvector_and_comes_back_byte_for_byte() -> None:
    """Every float32 survives the text form pgvector reads (each value written as the double it widens to) and
    ``vector_send``'s form read back: zero, negative zero, the smallest subnormal, the largest float32, and
    random values."""
    rng = random.Random(7)
    special = [0.0, -0.0, 1.0, -1.0, 1e-45, -1e-45, 1.17549435e-38, 3.4028234663852886e38, 0.1, 1 / 3]
    raw = struct.pack(f"<{len(special)}f", *special) + struct.pack("<768I", *(rng.getrandbits(32) & 0xBF7FFFFF
                                                                             for _ in range(768)))
    literal = change_log.vector_literal(raw)
    assert literal is not None and literal.startswith("[") and literal.endswith("]")
    values = [float(v) for v in literal.strip("[]").split(",")]
    # What pgvector holds: each text value read to the nearest float32 (strtof); sent back big-endian.
    sent = struct.pack(f">HH{len(values)}f", len(values), 0, *values)
    assert change_log.vector_bytes(sent) == raw
    assert change_log.vector_bytes(None) is None


def test_a_vector_pgvector_would_refuse_is_stored_without_one() -> None:
    assert change_log.vector_literal(struct.pack("<2f", 1.0, float("nan"))) is None
    assert change_log.vector_literal(struct.pack("<2f", float("inf"), 1.0)) is None
    assert change_log.vector_literal(b"\x01\x02\x03") is None
    assert change_log.vector_literal(b"") is None and change_log.vector_literal(None) is None


class _Conn:
    """A psycopg connection over in-memory rows for the rebuild's queries (counters, rows, the newest version)."""

    def __init__(self, rows: List[tuple], counters: List[tuple], newest: Any = None) -> None:
        self.rows, self.counters, self.newest = rows, counters, newest

    @contextmanager
    def transaction(self):
        yield

    @contextmanager
    def cursor(self, name: str = ""):
        conn = self

        class _Cur:
            def execute(self, sql: str, params: Any = None) -> None:
                if "starts_with(key" in sql:
                    self._pending = []  # no shelved conversations
                elif "version_ms DESC" in sql:
                    self._pending = [conn.newest] if conn.newest else []
                else:
                    self._pending = list(conn.counters if "max(sequence)" in sql else conn.rows)

            def fetchone(self) -> Any:
                return self._pending[0] if self._pending else None

            def fetchmany(self, n: int) -> List[tuple]:
                out, self._pending = self._pending[:n], self._pending[n:]
                return out

            def fetchall(self) -> List[tuple]:
                return self._pending

        yield _Cur()


def test_a_rebuild_restores_what_is_missing_and_never_overwrites(monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda **kw: SimpleNamespace(release_sync=lambda: True))

    redis = MemoryRedis()
    redis.hset("acme:mem:default:kept", mapping={"_envelope": "live"})
    redis.set("acme:conversation:c1:transcript_seq", "2")
    rows = [
        ("mem:default:kept", "", "hash", {"_envelope": "old"}, "", [], None, "memory", None),
        ("mem:default:m1", "", "hash", {"_envelope": "sealed"}, "",
         [["mem:default:idx:global", "m1", 5.0]], None, "memory", None),
        ("memvec:m1", "", "hash", {"tags": "a"}, "", [], None, "vector", _sent(1.0, -2.5)),
        ("conv:default:u1", "c1", "field", '{"id": "c1"}', "", None, None, "conversation", None),
        ("conv:children:c1", "c2", "member", "", "", None, None, "conversation", None),
    ]
    conn = _Conn(rows, counters=[("c1", 7)])

    assert change_log.rebuild_if_lost(redis, conn, "acme", before=lambda: None)["restored"] == 4
    assert redis.hgetall("acme:mem:default:kept") == {"_envelope": "live"}  # a live key wins
    assert redis.hgetall("acme:mem:default:m1") == {"_envelope": "sealed"}
    assert redis.zscore("acme:mem:default:idx:global", "m1") == 5.0
    assert redis._data["acme:memvec:m1"]["embedding"] == struct.pack("<2f", 1.0, -2.5)  # from its column
    assert redis.hget("acme:memvec:m1", "tags") == "a"
    assert redis.hget("acme:conv:default:u1", "c1") == '{"id": "c1"}'
    assert redis.sismember("acme:conv:children:c1", "c2")
    assert redis.get("acme:conversation:c1:transcript_seq") == "7"
    assert redis.exists(change_log.built_marker_key("acme"))
    assert change_log.rebuild_if_lost(redis, conn, "acme") is None


class _PipelineLog(MemoryRedis):
    """A MemoryRedis that records each pipeline's ``transaction`` flag and the commands queued on it."""

    def __init__(self) -> None:
        super().__init__()
        self.pipelines: List[tuple] = []

    def pipeline(self, transaction: bool = True):
        pipe, ops = super().pipeline(transaction), []
        self.pipelines.append((transaction, ops))

        class _Logged:
            def __getattr__(self, name: str):
                def _queue(*args: Any, **kwargs: Any) -> "_Logged":
                    ops.append((name, args[0] if args else None))
                    getattr(pipe, name)(*args, **kwargs)
                    return self

                return _queue

            def execute(self) -> List[Any]:
                return pipe.execute()

        return _Logged()


def test_a_rebuilt_vector_row_goes_on_its_own_plain_pipeline_never_the_batch_multi(monkeypatch) -> None:
    """A memory vector row is indexed: Valkey Search would hold it in MULTI until the next search, and an AOF
    load of that queue aborts the next save. The rest of the batch stays one MULTI/EXEC."""
    from types import SimpleNamespace

    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda **kw: SimpleNamespace(release_sync=lambda: True))
    redis = _PipelineLog()
    rows = [
        ("mem:default:m1", "", "hash", {"_envelope": "sealed"}, "", [["mem:default:idx:global", "m1", 5.0]], None,
         "memory", None),
        ("memvec:m1", "", "hash", {}, "", [], None, "vector", _sent(1.0)),
        ("memvec:m2", "", "hash", {}, "", [], None, "vector", _sent(2.0)),
    ]

    assert change_log.rebuild_if_lost(redis, _Conn(rows, counters=[]), "acme", before=lambda: None)["restored"] == 3

    writes = [(transaction, ops) for transaction, ops in redis.pipelines if any(op == "hset" for op, _ in ops)]
    assert [(t, [key for op, key in ops if op == "hset"]) for t, ops in writes] == [
        (True, ["acme:mem:default:m1"]),
        (False, ["acme:memvec:m1"]),
        (False, ["acme:memvec:m2"]),
    ]
    assert all(ops[-1][0] == "hset" for transaction, ops in writes if transaction is False), "the row goes last"
    assert redis.exists("acme:memvec:m1") and redis.exists("acme:memvec:m2")
    assert change_log.INDEXED_FAMILIES == frozenset({"vector"})


def test_a_string_row_carries_its_index_entries_and_the_rebuild_restores_them(monkeypatch) -> None:
    """A paused workflow checkpoint: a string whose change names its paused-set entry."""
    from types import SimpleNamespace

    redis = MemoryRedis()
    pipe = redis.pipeline()
    change_log.put_string(pipe, "acme", "workflow_checkpoint:acme:default:wfrun-1", '{"status": "paused"}',
                          family="workflow", expires_at=2_000_000_000.0,
                          indexes=[("workflow_checkpoint:paused:default", "wfrun-1", 1726400000.0)])
    pipe.execute()
    (entry,) = _changes(redis)
    assert json.loads(entry["indexes"]) == [["workflow_checkpoint:paused:default", "wfrun-1", 1726400000.0]]
    row = change_log.row_from_change("1-0", entry)
    assert row is not None and row["kind"] == "string"

    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda **kw: SimpleNamespace(release_sync=lambda: True))
    lost = MemoryRedis()
    rows = [("workflow_checkpoint:acme:default:wfrun-1", "", "string", '{"status": "paused"}', "",
             [["workflow_checkpoint:paused:default", "wfrun-1", 1726400000.0]], None, "workflow", None)]
    assert change_log.rebuild_if_lost(lost, _Conn(rows, counters=[]), "acme", before=lambda: None)["restored"] == 1
    assert lost.get("acme:workflow_checkpoint:acme:default:wfrun-1") == '{"status": "paused"}'
    assert lost.zscore("acme:workflow_checkpoint:paused:default", "wfrun-1") == 1726400000.0


def test_rebuild_skips_a_field_when_the_key_is_a_string(monkeypatch) -> None:
    """A leftover JSON-string registry key is left in place; HSET is not attempted."""
    from types import SimpleNamespace

    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda **kw: SimpleNamespace(release_sync=lambda: True))

    redis = MemoryRedis()
    redis.set("acme:conv:default:u1", '{"conversations":[{"id":"old"}]}')
    conn = _Conn([("conv:default:u1", "c1", "field", '{"id": "c1"}', "", None, None, "conversation", None)], counters=[])

    counts = change_log.rebuild_if_lost(redis, conn, "acme", before=lambda: None)
    assert counts["restored"] == 0 and counts["present"] == 1
    assert redis.get("acme:conv:default:u1") == '{"conversations":[{"id":"old"}]}'
    assert redis.type("acme:conv:default:u1") == "string"


def test_an_expiry_rides_the_change() -> None:
    redis = MemoryRedis()
    pipe = redis.pipeline()
    when = datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp()
    change_log.put_string(pipe, "acme", "bundle_state:b:c:c1:k", '{"v": 1}', family="bundle_state", expires_at=when)
    pipe.execute()
    ((entry_id, fields),) = redis.xrange(change_log.stream_key("acme"))
    assert change_log.row_from_change(entry_id, fields)["expires_at"].year == 2030
