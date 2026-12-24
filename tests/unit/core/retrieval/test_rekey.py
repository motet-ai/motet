"""
Motet - Re-key step tests (an organization's search moved to a new derivation version)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The keyed transform inverts exactly, so a stored vector moves from one
    key to another with no model call. Over an in-memory Valkey with one of
    each kind of row written under version 1 of a tenant's key, an
    emergency rotation's re-key step (``rekey_tenant``) moves:

    - a memory vector row (``dv`` stamped, the change log written);
    - an artifact chunk (its vector, and its postings found under the new
      key only);
    - a person's tool vector;
    - an exchange's postings (written again through its store);
    - a shelved conversation's vector and exchange rows in the record
      (rewritten through the change log, never into Valkey);

    then clears ``rekey_from``. A step cut short after the memory vectors
    carries on without moving them twice. The catch-up runs the step first
    and clears its pending row; a wake runs it first too.

Dependencies:
    - motet.core.retrieval.rekey, motet.core.retrieval.vector_transform
    - tests.fixtures.memory_redis.MemoryRedis, tests.fixtures.sealed_command_store.KeyService

Usage:
    pytest tests/unit/core/retrieval/test_rekey.py -q
"""

from __future__ import annotations

import base64
import json
import math
import random
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

from motet.core.data_migrations.base import MigrationContext
from motet.core.distributed.valkey_search import float32_bytes
from motet.core.memory.constants import EXCHANGE_TYPE
from motet.core.memory.redis_store import RedisStore
from motet.core.rag.repository import ArtifactChunkRepository
from motet.core.records.change_log import stream_key
from motet.core.retrieval import rekey
from motet.core.retrieval.vector_transform import DV_FIELD, remap, transform_under
from motet.core.security.tenant_key_versions import KeyRow
from motet.core.types import MemoryItem
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

pytestmark = pytest.mark.unit

DIM = 16
OLD, NEW = bytes(range(32)), bytes(range(100, 132))
CHUNK_KEY = "acme:artifact_chunk:acme:src-1:text_default:0"


def _vector(seed: int) -> List[float]:
    rng = random.Random(seed)
    return [rng.uniform(-1, 1) for _ in range(DIM)]


def _floats(raw: Any) -> List[float]:
    import struct

    data = raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode("latin-1")
    return list(struct.unpack(f"<{len(data) // 4}f", data))


def _sent(values: List[float]) -> bytes:
    """A vector as Postgres's ``vector_send`` gives it: a 16-bit length, 16 unused bits, big-endian float32."""
    import struct

    return struct.pack(">HH", len(values), 0) + struct.pack(f">{len(values)}f", *values)


def _close(a: List[float], b: List[float]) -> bool:
    return all(math.isclose(x, y, abs_tol=1e-4) for x, y in zip(a, b)) and len(a) == len(b)


class VersionedKeys(KeyService):
    """A tenant key service with versions: ``row`` is the current row, ``keys`` every version's key."""

    def __init__(self) -> None:
        super().__init__()
        self.keys = {1: OLD}
        self.row = KeyRow(key=OLD)
        self.vault = object()
        self._lease_mode = False

    def tenant_key_row(self, tenant_id: str, *, fresh: bool = False) -> KeyRow:
        return self.row

    def get_tenant_key(self, tenant_id: str) -> bytes:
        return self.row.key

    def version_key(self, tenant_id: str, version: int) -> bytes:
        return self.keys[version]

    def derivation_key(self, tenant_id: str) -> Tuple[int, bytes]:
        return self.row.derivation_version, self.keys[self.row.derivation_version]

    def rotate_emergency(self) -> None:
        self.keys[2] = NEW
        self.row = KeyRow(key=NEW, version=2, derivation_version=2, versions={1: "f1"}, rekey_from=1)


def _transform(version: int, project: str, surface: str):
    return transform_under({1: OLD, 2: NEW}[version], project_id=project, surface=surface, dim=DIM,
                           derivation_version=version)


# --- the transform ---------------------------------------------------------------


def test_the_transform_inverts_exactly_and_a_remap_is_the_new_keys_transform() -> None:
    old, new = _transform(1, "default", "memory"), _transform(2, "default", "memory")
    x = _vector(1)
    assert _close(old.invert(old.apply(x)), x)
    assert _close(remap(old.apply(x), old, new), new.apply(x))
    assert old.derivation_version == 1 and new.derivation_version == 2


# --- the world ---------------------------------------------------------------------


class Shelf:
    """The record's rows of one shelved conversation, served to ``rekey.shelved`` (its SQL helpers patched)."""

    def __init__(self) -> None:
        self.rows: Dict[str, Tuple[Any, ...]] = {}

    def connect(self) -> Any:
        @contextmanager
        def _conn() -> Iterator[Any]:
            @contextmanager
            def cursor() -> Iterator[Any]:
                yield None

            yield SimpleNamespace(cursor=cursor)

        return _conn()


def _world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    redis = MemoryRedis()
    keys = VersionedKeys()
    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service", lambda: keys)
    # A memory vector row under version 1.
    redis.hset("acme:memvec:m1", mapping={"embedding": float32_bytes(_transform(1, "default", "memory").apply(_vector(1))),
                                          "project_id": "default", "conversation_id": "c1", "memory_id": "m1",
                                          "vt": "1", DV_FIELD: "1"})
    # A chunk, its postings under version 1.
    repo = ArtifactChunkRepository(redis_client=redis, embedding_dim=DIM, encryption_service=keys)
    mapping = {"source_artifact_id": "src-1", "tenant_id": "acme", "project_id": "default", "principal_id": "ada",
               "role": "user", "conversation_id": "", "filename": "assets.md", "chunk_index": "0",
               "prep_strategy_id": "text_default", "expires_at": "0", "vt": "1", DV_FIELD: "1",
               "embedding": float32_bytes(_transform(1, "default", "chunk").apply(_vector(2)))}
    mapping.update(repo.seal_content(key=CHUNK_KEY, content_text="Asset AST-30417 sits in rack 9", structured_payload=None,
                                     tenant_id="acme", project_id="default", principal_id="ada"))
    redis.hset(CHUNK_KEY, mapping=mapping)
    pipe = redis.pipeline()
    repo.term_index("acme", "default").queue_add(pipe, repo.doc_id("acme", CHUNK_KEY),
                                                 repo.indexed_text("assets.md", "Asset AST-30417 sits in rack 9"))
    pipe.execute()
    # A person's tool vector.
    from motet.core.mcp.person_tool_vectors import encode_value, tool_vectors_key

    redis.hset(tool_vectors_key("acme", "sales"), mapping={
        "h1": encode_value(_transform(1, "sales", "tool").apply(_vector(3)), 1)})
    # An exchange, its postings under version 1.
    store = RedisStore(redis, project_id="default", tenant_id="acme", encryption_service=keys)
    store.upsert(MemoryItem(id="ex-1", content="You: raise a ticket. Agent: ticket SUP-88213 is open.",
                            type=EXCHANGE_TYPE, tenant_id="acme", principal_id="ada", project_id="default",
                            conversation_id="c1", scope_type="conversation", created_at=datetime.now(timezone.utc)))
    # A shelved conversation's vector row and exchange row, in the record only.
    shelf = Shelf()
    old_exchange_terms = RedisStore(redis, project_id="default", tenant_id="acme",
                                    encryption_service=keys).term_index("exchange").entries(
        "ex-9", "You: shelved words. Agent: invoice INV-55012 settled.")
    shelf.rows["memvec:ex-9"] = ("memvec:ex-9", "vector", {"project_id": "default", "conversation_id": "c9",
                                                           "memory_type": "exchange", DV_FIELD: "1"}, "",
                                 [], _sent(_transform(1, "default", "memory").apply(_vector(9))), "c9", None)
    exchange = MemoryItem(id="ex-9", content="You: shelved words. Agent: invoice INV-55012 settled.",
                          type=EXCHANGE_TYPE, tenant_id="acme", principal_id="ada", project_id="default",
                          conversation_id="c9", scope_type="conversation", created_at=datetime.now(timezone.utc))
    sealed = _sealed_row(store, exchange)
    value = {k: (base64.b64encode(v).decode() if isinstance(v, bytes) else v) for k, v in sealed.items()}
    b64 = ",".join(k for k, v in sealed.items() if isinstance(v, bytes))
    kept = [["mem:default:idx:global", "ex-9", 1.0], ["mem:default:conversation:c9:idx", "ex-9", 1.0]]
    shelf.rows["mem:default:ex-9"] = ("mem:default:ex-9", "memory", value, b64,
                                      kept + [list(e) for e in old_exchange_terms], None, "c9", 4)
    for key in list(redis.scan_iter(match="acme:mem:default:*")):
        if "ex-9" in key:
            redis.delete(key)
    from motet.core.records import conversation_shelf

    monkeypatch.setattr(conversation_shelf, "_marks", lambda cur, tid: [("default", "c9")])
    monkeypatch.setattr(conversation_shelf, "_heads", lambda cur, tid, cids: [])
    monkeypatch.setattr(conversation_shelf, "shelving_keys", lambda heads, project, conv: list(shelf.rows))
    monkeypatch.setattr(rekey, "_record_rows", lambda cur, tid, keys: [shelf.rows[k] for k in keys])
    drained: List[str] = []
    monkeypatch.setattr("motet.core.audit.ingest.drain_tenant",
                        lambda *a, **kw: drained.append(a[2]) or {"written": 0})
    finished: List[int] = []

    def finish(tid: str, target: int, *, encryption_service: Any) -> bool:
        finished.append(target)
        keys.row = KeyRow(key=keys.row.key, version=2, derivation_version=2, versions=dict(keys.row.versions))
        return True

    monkeypatch.setattr("motet.core.security.tenant_key_rotation.finish_rekey", finish)
    keys.rotate_emergency()
    ctx = MigrationContext(redis=redis, redis_binary=redis, encryption_service=keys, tenants=["acme"])
    return SimpleNamespace(redis=redis, keys=keys, repo=repo, ctx=ctx, shelf=shelf, drained=drained,
                           finished=finished)


def _sealed_row(store: RedisStore, item: MemoryItem) -> Dict[str, Any]:
    """The hash ``store`` writes for ``item`` (read back from a scratch Valkey)."""
    scratch = MemoryRedis()
    RedisStore(scratch, project_id="default", tenant_id="acme", encryption_service=store._encryption_service
               if hasattr(store, "_encryption_service") else None).upsert(item)
    return dict(scratch.hgetall("acme:mem:default:ex-9"))


def _logged(redis: MemoryRedis, key: str) -> List[Dict[str, Any]]:
    return [f for _id, f in redis.xrange(stream_key("acme")) if f.get("key") == key]


# --- the step -------------------------------------------------------------------------


def test_the_rekey_step_moves_every_surface_and_clears_rekey_from(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _world(monkeypatch)
    reports = {r["store"]: r for r in rekey.rekey_tenant(w.ctx, "acme", connect=w.shelf.connect)}

    assert reports["memory_vector"]["moved"] == 1 and reports["artifact_chunk"]["moved"] == 1
    assert reports["tool_vector"]["moved"] == 1 and reports["term_index"]["moved"] == 1
    assert reports["shelved_conversation"]["moved"] == 2
    assert w.finished == [2] and w.drained == ["acme", "acme"]  # the backlog first, the rewrites last

    # Memory vector: under the new key, stamped, and logged with its conversation.
    row = w.redis.hgetall("acme:memvec:m1")
    assert _close(_floats(row["embedding"]), _transform(2, "default", "memory").apply(_vector(1)))
    assert row[DV_FIELD] in ("2", b"2")
    assert _logged(w.redis, "memvec:m1")[-1]["conversation_id"] == "c1"

    # Chunk: its vector moved, and its postings answer only under the new key.
    chunk = w.redis.hgetall(CHUNK_KEY)
    assert _close(_floats(chunk["embedding"]), _transform(2, "default", "chunk").apply(_vector(2)))
    new_index = ArtifactChunkRepository(redis_client=w.redis, embedding_dim=DIM,
                                        encryption_service=w.keys).term_index("acme", "default")
    assert [d for d, _ in new_index.candidates(w.redis, "AST-30417")] == ["src-1:text_default:0"]
    from motet.core.retrieval.term_index import TermIndex

    old_index = TermIndex.under(OLD, tenant_id="acme", project_id="default", surface="chunk")
    assert old_index.candidates(w.redis, "AST-30417") == []

    # Tool vector.
    from motet.core.mcp.person_tool_vectors import decode_value, tool_vectors_key

    version, vector = decode_value(w.redis.hget(tool_vectors_key("acme", "sales"), "h1"))
    assert version == 2 and _close(vector, _transform(2, "sales", "tool").apply(_vector(3)))

    # Exchange postings: found by a store under the new key, and logged with them.
    store = RedisStore(w.redis, project_id="default", tenant_id="acme", encryption_service=w.keys)
    assert [d for d, _ in store.term_candidates("SUP-88213", surface="exchange", limit=5)] == ["ex-1"]
    assert TermIndex.under(OLD, tenant_id="acme", project_id="default", surface="exchange").candidates(
        w.redis, "SUP-88213") == []

    # Shelved rows: rewritten through the change log only.
    assert not w.redis.exists("acme:memvec:ex-9") and not w.redis.exists("acme:mem:default:ex-9")
    vector_entry = _logged(w.redis, "memvec:ex-9")[-1]
    logged = base64.b64decode(json.loads(vector_entry["value"])["embedding"])
    assert _close(_floats(logged), _transform(2, "default", "memory").apply(_vector(9)))
    assert vector_entry["conversation_id"] == "c9"
    exchange_entry = _logged(w.redis, "mem:default:ex-9")[-1]
    indexes = json.loads(exchange_entry["indexes"])
    assert ["mem:default:conversation:c9:idx", "ex-9", 1.0] in indexes and exchange_entry["sequence"] == "4"
    fresh = store.term_index("exchange").entries("ex-9", "You: shelved words. Agent: invoice INV-55012 settled.")
    assert sorted(tuple(e) for e in indexes if e[0].startswith("tidx:")) == sorted(fresh)


def test_a_conversation_shelved_since_the_last_ingest_is_moved_too(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _world(monkeypatch)
    from motet.core.records import conversation_shelf

    # Its shelved mark is still in the change stream: the record names it only once the backlog is ingested.
    monkeypatch.setattr(conversation_shelf, "_marks", lambda cur, tid: [("default", "c9")] if w.drained else [])
    reports = {r["store"]: r for r in rekey.rekey_tenant(w.ctx, "acme", connect=w.shelf.connect)}
    assert reports["shelved_conversation"]["moved"] == 2


def test_a_row_that_does_not_open_loses_its_postings_and_the_step_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.record_errors import RecordUnreadable

    w = _world(monkeypatch)

    def unreadable(*_a: Any, **_kw: Any) -> Any:
        raise RecordUnreadable("store", "key", "acme", "does not decrypt")

    monkeypatch.setattr(ArtifactChunkRepository, "open_content", unreadable)
    monkeypatch.setattr(RedisStore, "get_many", unreadable)
    monkeypatch.setattr(RedisStore, "get", unreadable)
    monkeypatch.setattr(RedisStore, "_items_from_hash_rows", unreadable)
    reports = {r["store"]: r for r in rekey.rekey_tenant(w.ctx, "acme", connect=w.shelf.connect)}

    assert reports["artifact_chunk"]["postings_dropped"] == 1 and reports["term_index"]["postings_dropped"] == 1
    assert reports["shelved_conversation"]["postings_dropped"] == 1 and w.finished == [2]
    chunk = w.redis.hgetall(CHUNK_KEY)  # its vector moved all the same; its old postings are gone
    assert chunk[DV_FIELD] == "2"
    assert _close(_floats(chunk["embedding"]), _transform(2, "default", "chunk").apply(_vector(2)))
    assert not w.repo.term_index("acme", "default").handles_of(w.redis, w.repo.doc_id("acme", CHUNK_KEY))


@pytest.mark.parametrize("target", ["open_content", "get_many"])
def test_an_outage_while_a_row_is_opened_fails_the_step_and_drops_nothing(
    monkeypatch: pytest.MonkeyPatch, target: str,
) -> None:
    w = _world(monkeypatch)
    index = w.repo.term_index("acme", "default")
    before = set(index.handles_of(w.redis, w.repo.doc_id("acme", CHUNK_KEY)))

    def down(*_a: Any, **_kw: Any) -> Any:
        raise ConnectionError("the vault did not answer")

    monkeypatch.setattr(ArtifactChunkRepository if target == "open_content" else RedisStore, target, down)
    with pytest.raises(ConnectionError):
        rekey.rekey_tenant(w.ctx, "acme", connect=w.shelf.connect)
    assert w.finished == [] and w.keys.row.rekey_from == 1
    if target == "open_content":  # the chunk is untouched: the next run moves it
        assert w.redis.hgetall(CHUNK_KEY)[DV_FIELD] == "1"
        assert set(index.handles_of(w.redis, w.repo.doc_id("acme", CHUNK_KEY))) == before


def test_a_row_that_records_no_version_fails_the_step_and_moves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _world(monkeypatch)
    w.redis.hset("acme:memvec:old", mapping={"embedding": float32_bytes(_vector(3)), "project_id": "default",
                                             "memory_id": "old", "vt": "1"})
    before = dict(w.redis.hgetall("acme:memvec:old"))
    # Which key its vector is under is not known, so it is not guessed: the step fails with that row as it was,
    # and nothing clears rekey_from (rows it moved first are passed over when it runs again).
    with pytest.raises(rekey.RowWithoutVersion, match="acme:memvec:old"):
        rekey.rekey_tenant(w.ctx, "acme", connect=w.shelf.connect)
    assert not w.finished and w.keys.row.rekey_from == 1
    assert w.redis.hgetall("acme:memvec:old") == before


def test_bytes_that_are_not_a_vector_are_left_as_they_are(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _world(monkeypatch)
    w.redis.hset("acme:memvec:bad", mapping={"embedding": b"\x00" * 7, "project_id": "default", "memory_id": "bad",
                                             DV_FIELD: "1"})
    reports = {r["store"]: r for r in rekey.rekey_tenant(w.ctx, "acme", connect=w.shelf.connect)}
    assert reports["memory_vector"]["moved"] == 1 and reports["memory_vector"]["current"] == 1
    assert w.redis.hgetall("acme:memvec:bad")["embedding"] in (b"\x00" * 7, "\x00" * 7)


def test_the_rewrites_are_all_in_the_record_before_the_rekey_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _world(monkeypatch)
    # Nothing behind at the start; the rewrites then take three passes (the shelved rows' are the stream's last).
    passes = iter([0, 5000, 3, 0])
    order: List[str] = []
    monkeypatch.setattr("motet.core.audit.ingest.drain_tenant",
                        lambda *a, **kw: order.append("ingest") or {"written": next(passes)})
    monkeypatch.setattr("motet.core.security.tenant_key_rotation.finish_rekey",
                        lambda tid, target, *, encryption_service: order.append("finish") or True)
    rekey.rekey_tenant(w.ctx, "acme", connect=w.shelf.connect)
    assert order == ["ingest"] * 4 + ["finish"]


def test_the_backlog_is_ingested_until_the_stream_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    passes = iter([5000, 5000, 12, 0])
    calls: List[str] = []
    monkeypatch.setattr("motet.core.audit.ingest.drain_tenant",
                        lambda *a, **kw: calls.append(a[2]) or {"written": next(passes)})

    @contextmanager
    def connect() -> Iterator[Any]:
        yield object()

    ctx = MigrationContext(redis=MemoryRedis(), encryption_service=VersionedKeys())
    assert rekey.ingest_backlog(ctx, "acme", connect) == 10012 and calls == ["acme"] * 4
    monkeypatch.setattr("motet.core.audit.ingest.drain_tenant", lambda *a, **kw: {"written": 1})
    with pytest.raises(RuntimeError, match="not empty"):
        rekey.ingest_backlog(ctx, "acme", connect)


def test_a_step_cut_short_carries_on_without_moving_a_row_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _world(monkeypatch)
    monkeypatch.setattr(rekey, "tool_vectors", lambda ctx, plan: (_ for _ in ()).throw(ConnectionError("down")))
    with pytest.raises(ConnectionError):
        rekey.rekey_tenant(w.ctx, "acme", connect=w.shelf.connect)
    assert w.finished == [] and w.keys.row.rekey_from == 1  # still pending
    moved_once = w.redis.hgetall("acme:memvec:m1")["embedding"]
    monkeypatch.undo()
    w2 = w  # the same world, the step run again
    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service", lambda: w2.keys)
    from motet.core.records import conversation_shelf

    monkeypatch.setattr(conversation_shelf, "_marks", lambda cur, tid: [])
    monkeypatch.setattr("motet.core.audit.ingest.drain_tenant", lambda *a, **kw: {"written": 0})
    monkeypatch.setattr("motet.core.security.tenant_key_rotation.finish_rekey",
                        lambda tid, target, *, encryption_service: w2.finished.append(target) or True)
    reports = {r["store"]: r for r in rekey.rekey_tenant(w2.ctx, "acme", connect=w2.shelf.connect)}
    assert reports["memory_vector"] == {"store": "memory_vector", "key": "acme", "status": "current", "moved": 0,
                                        "current": 1}
    assert reports["artifact_chunk"]["current"] == 1
    assert reports["tool_vector"]["moved"] == 1 and reports["term_index"]["moved"] == 1  # the surfaces not reached
    assert w2.redis.hgetall("acme:memvec:m1")["embedding"] == moved_once
    assert w2.finished == [2]


def test_a_tenant_with_no_rekey_pending_is_current() -> None:
    keys = VersionedKeys()
    ctx = MigrationContext(redis=MemoryRedis(), encryption_service=keys)
    assert rekey.rekey_tenant(ctx, "acme") == [{"store": "tenant_key", "key": "acme", "status": "current"}]


# --- the catch-up -----------------------------------------------------------------------


def test_the_catch_up_runs_the_rekey_first_and_clears_its_row(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.data_migrations import catch_up
    from motet.core.data_migrations.at_wake import split_pending
    from motet.core.data_migrations.runner import INDEX_CHECK_ID, REKEY_ID

    order: List[str] = []
    monkeypatch.setattr(rekey, "rekey_tenant", lambda ctx, tid: order.append(f"rekey {tid}") or [])
    cleared: List[str] = []
    record = SimpleNamespace(clear_pending=lambda tid, ids: cleared.extend(ids))
    result = catch_up.CatchUpResult(tenant_id="acme")
    catch_up.run_tenant_pending(MigrationContext(redis=MemoryRedis(), encryption_service=None), record, "acme",
                                [REKEY_ID], registry=[], check=None, accept=frozenset(), result=result)
    assert order == ["rekey acme"] and cleared == [REKEY_ID] and result.ran == [REKEY_ID]

    wake, left = split_pending([INDEX_CHECK_ID, "0099_other", REKEY_ID], [])
    assert wake == [REKEY_ID, INDEX_CHECK_ID] and left == ["0099_other"]


def test_a_failed_rekey_is_the_steps_failure_and_its_row_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.data_migrations import catch_up
    from motet.core.data_migrations.runner import REKEY_ID, MigrationFailed

    def boom(ctx: Any, tid: str) -> Optional[list]:
        raise ValueError("a row did not open")

    monkeypatch.setattr(rekey, "rekey_tenant", boom)
    cleared: List[str] = []
    record = SimpleNamespace(clear_pending=lambda tid, ids: cleared.extend(ids))
    with pytest.raises(MigrationFailed) as failed:
        catch_up.run_tenant_pending(MigrationContext(redis=MemoryRedis(), encryption_service=None), record, "acme",
                                    [REKEY_ID], registry=[], check=None, accept=frozenset(),
                                    result=catch_up.CatchUpResult(tenant_id="acme"))
    assert failed.value.migration_id == REKEY_ID and cleared == []
