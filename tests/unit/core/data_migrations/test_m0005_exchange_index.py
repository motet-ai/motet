"""
Motet - Stored-data migration 0005 (stored conversations indexed for search) tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    Unit tests for ``motet.core.data_migrations.m0005_exchange_index`` on
    the in-memory Valkey double with an injected ``embed_batch``:

    - a dry run counts each conversation's exchanges (one per root
      transcript row with text), names the vector rows that lack ``at``,
      embeds nothing and writes nothing;
    - an apply writes one exchange row per root turn with the conversation
      and turn's stable id, the transcript's time and both sides, sealed (no
      user or agent text in clear in any key or change-log entry), and a
      vector row with ``at``; a vector row without ``at`` gets it from its
      ``created_at``; a second run finds everything current;
    - a conversation marked "don't remember this chat", one whose agent has
      memory off, a sub-agent turn and a turn without text are skipped;
      ``ctx.tenants`` limits the run;
    - the migration is registered after 0004.

Dependencies:
    - pytest
    - tests.fixtures.memory_redis.MemoryRedis: Valkey double
    - tests.fixtures.plaintext_scan: memory text in clear
    - motet.core.data_migrations.m0005_exchange_index: system under test

Usage:
    pytest tests/unit/core/data_migrations/test_m0005_exchange_index.py -q

Notes:
    - The memory policy is replaced (``resolve_memory_policy``): memory is
      off for the agent ``quiet.agent`` only.
"""

from __future__ import annotations

import itertools

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.conversations.transcript_codec import serialize_transcript_items
from motet.core.data_migrations import m0005_exchange_index as exchange_migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.memory.conversation_search import EXCHANGE_TYPE, exchange_id, exchange_sides
from motet.core.memory.redis_store import RedisStore
from motet.core.records.change_log import stream_key
from motet.core.types import MemoryItem, Message
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.plaintext_scan import plaintext_hits
from tests.unit.core.artifacts.test_s3_artifact_store import DummyEncryptionService

SERVICE = DummyEncryptionService()
TENANT = "acme"
EMBEDDING = "\x00\x01\x02\x03"
SECRET_USER = "zebra-quokka-7731 should we buy the blue boat?"
SECRET_AGENT = "okapi-lynx-4410 the blue boat fits your budget."
T1 = 1790000000.0


def _store(redis: MemoryRedis, tenant: str = TENANT) -> RedisStore:
    store = RedisStore(redis, project_id="default", tenant_id=tenant, encryption_service=SERVICE)
    store._r = redis
    return store


def _transcript(redis: MemoryRedis, conversation_id: str, task_id: str, user: str, agent: str, *,
                root_turn: Optional[bool] = True, tenant: str = TENANT, at: float = T1) -> None:
    items: List[Dict[str, Any]] = serialize_transcript_items(
        [m for m in (Message(role="user", content=user) if user else None,
                     Message(role="assistant", content="Let me look.") if agent else None,
                     Message(role="assistant", content=agent) if agent else None) if m is not None])
    items.insert(1, {"_type": "tool_call_request", "tool_name": "core.web_search", "arguments": {"q": user}})
    meta: Dict[str, Any] = {"task_id": task_id, "conversation_id": conversation_id, "timestamp": at,
                            "status": "completed", "items": items, "principal_id": "ada",
                            "sequence": next(_SEQUENCES)}
    if root_turn is not None:
        meta["root_turn"] = root_turn
    _store(redis, tenant).upsert(MemoryItem(
        id=f"tr-{conversation_id}-{task_id}", type="conversation_transcript", content="Canonical transcript for replay.",
        scope_type="conversation", conversation_id=conversation_id, tenant_id=tenant, project_id="default",
        principal_id="ada", metadata=meta))


_SEQUENCES = itertools.count(1)  # every stored transcript row carries one


def _register(redis: MemoryRedis, conversation_id: str, *, tenant: str = TENANT, **fields: Any) -> None:
    redis.hset(f"{tenant}:conv:default:ada", conversation_id,
               json.dumps({"id": conversation_id, "title": "Chat", **fields}))


def _world(redis: MemoryRedis) -> None:
    _register(redis, "conv-boat", agent_id="core.default")
    _transcript(redis, "conv-boat", "turn-1", SECRET_USER, SECRET_AGENT)
    _transcript(redis, "conv-boat", "turn-2", "And the red one?", "The red one is too small.", at=T1 + 60)
    _transcript(redis, "conv-boat", "turn-sub", "sub-agent brief", "sub-agent answer", root_turn=False)
    _transcript(redis, "conv-boat", "turn-empty", "", "")
    _register(redis, "conv-off", agent_id="core.default", memory_extraction=False)
    _transcript(redis, "conv-off", "turn-1", "Do not keep this", "Understood.")
    _register(redis, "conv-quiet", agent_id="quiet.agent")
    _transcript(redis, "conv-quiet", "turn-1", "Quiet agent question", "Quiet answer.")
    redis.hset(f"{TENANT}:memvec:old-fact", mapping={
        "memory_id": "old-fact", "tenant_id": TENANT, "embedding": EMBEDDING, "fact_state": "current",
        "created_at": "2026-10-01T12:00:00+00:00"})


class _Embedder:
    def __init__(self) -> None:
        self.calls: List[List[str]] = []

    def __call__(self, texts: List[str]) -> List[List[float]]:
        self.calls.append(list(texts))
        return [[0.25, 0.5, 0.75, 1.0] for _ in texts]


@pytest.fixture(autouse=True)
def _policy(monkeypatch: pytest.MonkeyPatch) -> None:
    def resolve(tenant_id: str, *, project_id: Optional[str] = None, agent_id: Optional[str] = None) -> Any:
        return SimpleNamespace(memory=agent_id != "quiet.agent", extraction=True, summaries=False)

    monkeypatch.setattr("motet.core.memory.policy.resolve_memory_policy", resolve)


def _ctx(redis: MemoryRedis, embedder: _Embedder, **kw: Any) -> MigrationContext:
    return MigrationContext(redis=redis, redis_binary=redis, encryption_service=SERVICE,
                            extra={"embed_batch": embedder}, **kw)


def _row(redis: MemoryRedis, key: str) -> Dict[str, str]:
    """A hash with text values (fields written as bytes read back as text; the embedding left as is)."""
    from motet.core.utils.redis_decode import redis_text

    return {redis_text(k): (v if redis_text(k) == "embedding" else redis_text(v))
            for k, v in (redis.hgetall(key) or {}).items()}


def _by_key(reports: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {str(r["key"]): r for r in reports}


def _snapshot(redis: MemoryRedis) -> Dict[str, Any]:
    from motet.core.utils.redis_decode import redis_text

    out: Dict[str, Any] = {}
    for raw in redis.scan_iter(match="*", count=1000):
        key = redis_text(raw)
        kind = redis_text(redis.type(raw))
        out[key] = redis.hgetall(key) if kind == "hash" else (redis.xlen(key) if kind == "stream" else kind)
    return out


def test_a_dry_run_counts_exchanges_and_writes_nothing() -> None:
    redis = MemoryRedis()
    _world(redis)
    before = _snapshot(redis)
    embedder = _Embedder()

    reports = _by_key(exchange_migration.run(_ctx(redis, embedder), apply=False))

    assert reports[f"{TENANT}:conv:default:ada#conv-boat"] == {
        "store": "conversation", "key": f"{TENANT}:conv:default:ada#conv-boat", "status": "would_write",
        "exchanges": 2, "type": EXCHANGE_TYPE}
    assert reports[f"{TENANT}:conv:default:ada#conv-off"]["skipped"] == "conversation_off"
    assert reports[f"{TENANT}:conv:default:ada#conv-quiet"]["skipped"] == "memory_off"
    assert reports[f"{TENANT}:memvec:old-fact"]["status"] == "would_update"
    assert "zebra" not in json.dumps(list(reports.values())) and "okapi" not in json.dumps(list(reports.values()))
    assert embedder.calls == []
    assert _snapshot(redis) == before


def test_an_apply_writes_sealed_exchange_rows_with_vectors_and_a_second_run_is_current() -> None:
    redis = MemoryRedis()
    _world(redis)
    embedder = _Embedder()

    reports = _by_key(exchange_migration.run(_ctx(redis, embedder), apply=True))

    assert reports[f"{TENANT}:conv:default:ada#conv-boat"]["status"] == "written"
    assert reports[f"{TENANT}:conv:default:ada#conv-boat"]["exchanges"] == 2
    store = _store(redis)
    first, second = exchange_id("conv-boat", "turn-1"), exchange_id("conv-boat", "turn-2")
    rows = store.by_conversation("conv-boat", types=[EXCHANGE_TYPE])
    assert sorted(r.id for r in rows) == sorted([first, second])
    row = store.get(first)
    assert exchange_sides(row) == (SECRET_USER, SECRET_AGENT)  # the final reply, not "Let me look."
    assert row.metadata["at"] == T1 and row.metadata["turn_id"] == "turn-1"
    assert row.principal_id == "ada" and row.scope_type == "conversation" and row.fact is None
    assert [len(batch) for batch in embedder.calls] == [2]

    for ident, at in ((first, T1), (second, T1 + 60)):
        vector = _row(redis, f"{TENANT}:memvec:{ident}")
        assert vector["memory_type"] == EXCHANGE_TYPE and vector["principal_id"] == "ada"
        assert float(vector["at"]) == at and vector["conversation_id"] == "conv-boat"
    assert float(_row(redis, f"{TENANT}:memvec:old-fact")["at"]) == 1790856000.0  # 2026-10-01T12:00Z
    assert redis.hgetall(f"{TENANT}:memvec:old-fact")["embedding"] == EMBEDDING

    # Sealed: no text of either side in clear, in any key or change-log entry.
    for needle in ("zebra-quokka-7731", "okapi-lynx-4410", "The red one is too small"):
        assert plaintext_hits(redis, TENANT, needle) == [], needle
    logged = [f for _i, f in redis.xrange(stream_key(TENANT)) if f"memvec:{first}" in str(f.get("key", ""))]
    assert logged

    # Skipped: the "don't remember" conversation, the quiet agent, a sub-agent turn, an empty turn.
    for conversation_id in ("conv-off", "conv-quiet"):
        assert store.by_conversation(conversation_id, types=[EXCHANGE_TYPE]) == []
    assert store.get(exchange_id("conv-boat", "turn-sub")) is None
    assert store.get(exchange_id("conv-boat", "turn-empty")) is None

    changes = redis.xlen(stream_key(TENANT))
    again = exchange_migration.run(_ctx(redis, embedder), apply=True)
    assert {r["status"] for r in again} == {"current"}
    assert all(r["store"] == "conversation" for r in again)
    assert redis.xlen(stream_key(TENANT)) == changes and len(embedder.calls) == 1


def test_a_missing_vector_row_is_written_again() -> None:
    redis = MemoryRedis()
    _world(redis)
    embedder = _Embedder()
    exchange_migration.run(_ctx(redis, embedder), apply=True)
    redis.delete(f"{TENANT}:memvec:{exchange_id('conv-boat', 'turn-2')}")

    reports = _by_key(exchange_migration.run(_ctx(redis, embedder), apply=False))

    assert reports[f"{TENANT}:conv:default:ada#conv-boat"]["exchanges"] == 1


def test_tenants_limit_the_run() -> None:
    redis = MemoryRedis()
    _world(redis)
    _register(redis, "conv-g", tenant="globex", agent_id="core.default")
    _transcript(redis, "conv-g", "turn-1", "Globex question", "Globex answer.", tenant="globex")

    keys = [r["key"] for r in exchange_migration.run(_ctx(redis, _Embedder(), tenants=["globex"]), apply=True)]

    assert keys == ["globex:conv:default:ada#conv-g"]
    assert _store(redis, "globex").get(exchange_id("conv-g", "turn-1")) is not None
    assert _store(redis).get(exchange_id("conv-boat", "turn-1")) is None


def test_stamp_vector_times_adds_at_from_created_at() -> None:
    redis = MemoryRedis()
    redis.hset(f"{TENANT}:memvec:a", mapping={"memory_id": "a", "embedding": EMBEDDING,
                                             "created_at": "2026-10-01T12:00:00"})  # naive: UTC
    redis.hset(f"{TENANT}:memvec:b", mapping={"memory_id": "b", "embedding": EMBEDDING, "created_at": "garbage"})
    redis.hset(f"{TENANT}:memvec:c", mapping={"memory_id": "c", "embedding": EMBEDDING, "at": "5.000"})

    dry = exchange_migration.stamp_vector_times(redis, redis, vector_prefix="memvec:", tenants=None, apply=False)
    assert sorted((r["key"], r["status"]) for r in dry) == [(f"{TENANT}:memvec:a", "would_update"),
                                                             (f"{TENANT}:memvec:b", "would_update")]
    assert "at" not in redis.hgetall(f"{TENANT}:memvec:a")

    exchange_migration.stamp_vector_times(redis, redis, vector_prefix="memvec:", tenants=[TENANT], apply=True)
    assert _row(redis, f"{TENANT}:memvec:a")["at"] == "1790856000.000"
    assert _row(redis, f"{TENANT}:memvec:b")["at"] == "0.000"
    assert _row(redis, f"{TENANT}:memvec:c")["at"] == "5.000"
    assert exchange_migration.stamp_vector_times(redis, redis, vector_prefix="memvec:", tenants=None,
                                                 apply=True) == []


def test_turn_sides_takes_the_persons_messages_and_the_final_reply() -> None:
    items = serialize_transcript_items([Message(role="user", content="First."), Message(role="assistant", content="One."),
                                        Message(role="user", content="Second."),
                                        Message(role="assistant", content="Final.")])
    items.append({"_type": "message", "role": "assistant", "content": [{"type": "text", "text": "Parts"},
                                                                        {"type": "image", "url": "x"}]})
    assert exchange_migration.turn_sides(items) == ("First.\nSecond.", "Parts")
    assert exchange_migration.turn_sides([{"_type": "tool_call_request"}, "junk"]) == ("", "")


def test_it_is_registered_after_0004() -> None:
    from motet.core.data_migrations import REGISTRY

    assert [m.id for m in REGISTRY][:5] == ["0001_project_label", "0002_fact_record", "0003_fact_second_person",
                                           "0004_vector_user_tags", "0005_exchange_index"]
