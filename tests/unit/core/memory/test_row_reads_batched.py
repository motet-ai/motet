"""
Motet - Tests: a memory store reads its rows a batch at a time

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-04

Description:
    A conversation's history, its tail and a person's facts are read from
    the memory store row by row. ``RedisStore._fetch_hash_rows`` reads them
    in pipelines of ``ROW_READ_BATCH``, so a conversation of 100 turns costs
    one round trip, not 100. These tests hold the round trips, the order of
    the rows, and that a missing row is skipped as before; and that inside a
    turn (``conversation_reads_once``) a read of no more entries than one
    already made is served from it, exactly as Valkey would answer, until
    the conversation is written to.

Dependencies:
    - tests.fixtures.memory_redis: the Valkey stand-in, counted by round trip

Usage:
    pytest tests/unit/core/memory/test_row_reads_batched.py -q

Notes:
    - A pipeline's ``execute`` is one round trip, however many commands it
      carries; a direct command is one.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List

from motet.core.memory import redis_store
from motet.core.memory.redis_store import RedisStore
from motet.core.types import MemoryItem, MemoryScopeType
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

TENANT, PROJECT = "acme", "default"


class _Counted(MemoryRedis):
    """A stand-in that counts round trips: one per direct command, one per pipeline executed."""

    def __init__(self) -> None:
        super().__init__()
        self.trips: List[str] = []
        self._batched = False

    def pipeline(self, transaction: bool = True) -> Any:
        pipe = super().pipeline(transaction=transaction)
        execute = pipe.execute
        trips = self.trips

        def _execute(*args: Any, **kwargs: Any) -> Any:
            trips.append("pipeline")
            self._batched = True
            try:
                return execute(*args, **kwargs)
            finally:
                self._batched = False

        pipe.execute = _execute  # type: ignore[method-assign]
        return pipe

    def hgetall(self, *args: Any, **kwargs: Any) -> Any:
        if not self._batched:  # the stand-in's pipeline runs its commands through these methods
            self.trips.append("hgetall")
        return super().hgetall(*args, **kwargs)


class _Seal:
    def seal_json(self, *, key: str, payload: Any, isolation: Any, context: str) -> Dict[str, str]:
        return {"_envelope": json.dumps(payload, sort_keys=True), "tenant_id": isolation.tenant_id,
                "project_id": isolation.project_id or ""}

    def decrypt_json(self, *, key: str, data: Dict[Any, Any], isolation: Any, context: str) -> Any:
        return json.loads(data["_envelope"] if "_envelope" in data else data[b"_envelope"])


def _store(redis: MemoryRedis) -> RedisStore:
    store = RedisStore(redis, project_id=PROJECT, tenant_id=TENANT, encryption_service=KeyService())
    store._r = redis
    store._encrypted_store = _Seal()
    return store


def _turns(store: RedisStore, count: int) -> List[str]:
    ids = []
    for n in range(count):
        item_id = f"turn-{n:03d}"
        created = datetime.fromtimestamp(1_800_000_000 + n, tz=timezone.utc)
        store.upsert(MemoryItem(id=item_id, content=f"You: {n}\nAgent: ok", type="transcript", tenant_id=TENANT,
                                project_id=PROJECT, principal_id="ada", conversation_id="c1",
                                scope_type=MemoryScopeType.CONVERSATION.value, created_at=created,
                                metadata={"at": created.timestamp()}))
        ids.append(item_id)
    return ids


def test_a_conversation_of_a_hundred_turns_is_read_in_one_round_trip() -> None:
    redis = _Counted()
    store = _store(redis)
    ids = _turns(store, 100)
    redis.trips.clear()
    rows = store._fetch_hash_rows(ids)
    assert redis.trips == ["pipeline"]
    assert [mid for mid, _key, _data in rows] == ids  # the order asked for


def test_rows_past_a_batch_take_one_round_trip_a_batch(monkeypatch: Any) -> None:
    monkeypatch.setattr(redis_store, "ROW_READ_BATCH", 40)
    redis = _Counted()
    store = _store(redis)
    ids = _turns(store, 100)
    redis.trips.clear()
    rows = store._fetch_hash_rows(ids, batch=redis_store.ROW_READ_BATCH)
    assert redis.trips == ["pipeline"] * 3 and len(rows) == 100


def test_a_missing_row_is_skipped_and_no_ids_cost_nothing() -> None:
    redis = _Counted()
    store = _store(redis)
    ids = _turns(store, 3)
    redis.trips.clear()
    rows = store._fetch_hash_rows([ids[0], "gone", ids[2]])
    assert [mid for mid, _key, _data in rows] == [ids[0], ids[2]] and redis.trips == ["pipeline"]
    redis.trips.clear()
    assert store._fetch_hash_rows([]) == [] and redis.trips == []


def test_the_conversation_reads_back_whole_through_the_batch() -> None:
    redis = _Counted()
    store = _store(redis)
    _turns(store, 30)
    redis.trips.clear()
    items = store.by_conversation("c1", limit=25)
    assert len(items) == 25 and "hgetall" not in redis.trips


# --- a turn's reads of its conversation, shared ---


def _tool_row(store: RedisStore, n: int) -> None:
    created = datetime.fromtimestamp(1_800_000_500 + n, tz=timezone.utc)
    store.upsert(MemoryItem(id=f"tool-{n:03d}", content="ran a tool", type="tool_invocation", tenant_id=TENANT,
                            project_id=PROJECT, principal_id="ada", conversation_id="c1",
                            scope_type=MemoryScopeType.CONVERSATION.value, created_at=created,
                            metadata={"at": created.timestamp()}))


def test_inside_a_turn_the_tail_is_served_from_the_history_read() -> None:
    from motet.core.memory.redis_store import conversation_reads_once

    redis = _Counted()
    store = _store(redis)
    _turns(store, 60)
    for n in range(5):
        _tool_row(store, n)
    fresh_tail = store.by_conversation("c1", limit=25, types=["transcript"])
    fresh_tools = store.by_conversation("c1", limit=25, types=["tool_invocation"])
    with conversation_reads_once():
        redis.trips.clear()
        history = store.by_conversation("c1", limit=100, types=["transcript"])
        first = list(redis.trips)
        tail = store.by_conversation("c1", limit=25, types=["transcript"])
        tools = store.by_conversation("c1", limit=25, types=["tool_invocation"])
        assert redis.trips == first  # nothing more read
    assert len(history) == 60
    assert [i.id for i in tail] == [i.id for i in fresh_tail] and [i.id for i in tools] == [i.id for i in fresh_tools]
    redis.trips.clear()
    store.by_conversation("c1", limit=25)  # outside the turn every read goes to Valkey
    assert redis.trips


def test_a_write_to_the_conversation_is_read_back_inside_the_turn() -> None:
    from motet.core.memory.redis_store import conversation_reads_once

    redis = _Counted()
    store = _store(redis)
    _turns(store, 3)
    with conversation_reads_once():
        assert len(store.by_conversation("c1", limit=100)) == 3
        _tool_row(store, 1)  # the turn writes to its conversation
        assert len(store.by_conversation("c1", limit=25)) == 4
        store.delete("tool-001")
        assert len(store.by_conversation("c1", limit=25)) == 3


def test_a_larger_read_than_the_one_held_goes_to_valkey() -> None:
    from motet.core.memory.redis_store import conversation_reads_once

    redis = _Counted()
    store = _store(redis)
    _turns(store, 30)
    with conversation_reads_once():
        store.by_conversation("c1", limit=10)
        redis.trips.clear()
        assert len(store.by_conversation("c1", limit=25)) == 25 and redis.trips
