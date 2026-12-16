"""
Motet - Tests: a conversation's turns index and the history's block start

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    A transcript row is also in its conversation's turns index
    (``conversation:<id>:turns``, scored by ``metadata.sequence``), so a
    read of transcript rows alone counts turns however many tool rows the
    conversation holds; a delete takes it out. A turn's history starts from
    the newest 100 turns or more, at a start that moves in blocks of 20
    (``_rows_from_block_start``), so the history's start, a provider's
    cached prefix, stays put for 20 turns past turn 100.

Dependencies:
    - tests.fixtures.memory_redis: the Valkey stand-in
    - motet.core.memory.redis_store: the store under test
    - motet.core.conversations.transcript_replay: the block start

Usage:
    pytest tests/unit/core/memory/test_conversation_turns_index.py -q
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from motet.core.conversations.transcript_replay import (
    HISTORY_START_BLOCK, TURN_HISTORY_ENTRIES, TURN_HISTORY_READ, _rows_from_block_start,
)
from motet.core.memory.redis_store import TRANSCRIPT_TYPE, RedisStore
from motet.core.types import MemoryItem, MemoryScopeType
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

TENANT, PROJECT = "acme", "default"


class _Seal:
    def seal_json(self, *, key: str, payload: Any, isolation: Any, context: str) -> Dict[str, str]:
        return {"_envelope": json.dumps(payload, sort_keys=True), "tenant_id": isolation.tenant_id,
                "project_id": isolation.project_id or ""}

    def decrypt_json(self, *, key: str, data: Dict[Any, Any], isolation: Any, context: str) -> Any:
        return json.loads(data["_envelope"] if "_envelope" in data else data[b"_envelope"])


def _store() -> RedisStore:
    redis = MemoryRedis()
    store = RedisStore(redis, project_id=PROJECT, tenant_id=TENANT, encryption_service=KeyService())
    store._r = redis
    store._encrypted_store = _Seal()
    return store


def _row(store: RedisStore, item_id: str, kind: str, at: int, sequence: Optional[int] = None) -> None:
    created = datetime.fromtimestamp(1_800_000_000 + at, tz=timezone.utc)
    metadata: Dict[str, Any] = {} if sequence is None else {"sequence": sequence}
    store.upsert(MemoryItem(id=item_id, content="x", type=kind, tenant_id=TENANT, project_id=PROJECT,
                            principal_id="ada", conversation_id="c1",
                            scope_type=MemoryScopeType.CONVERSATION.value, created_at=created, metadata=metadata))


def _tool_heavy_conversation(store: RedisStore, turns: int, tools_a_turn: int) -> None:
    at = 0
    for n in range(1, turns + 1):
        for t in range(tools_a_turn):
            _row(store, f"tool-{n}-{t}", "tool_invocation", at)
            at += 1
        _row(store, f"turn-{n:03d}", TRANSCRIPT_TYPE, at, sequence=n)
        at += 1


def test_a_read_of_transcript_rows_counts_turns_whatever_else_the_conversation_holds() -> None:
    store = _store()
    _tool_heavy_conversation(store, turns=30, tools_a_turn=10)
    turns = store.by_conversation("c1", limit=25, types=[TRANSCRIPT_TYPE])
    assert [item.id for item in turns] == [f"turn-{n:03d}" for n in range(30, 5, -1)]  # newest first
    assert len(store.by_conversation("c1", limit=25)) == 25  # the read of every row is unchanged


def test_the_turns_index_is_ordered_by_sequence_and_holds_transcript_rows_only() -> None:
    store = _store()
    _row(store, "late-written", TRANSCRIPT_TYPE, at=50, sequence=1)  # written last, first in the conversation
    _row(store, "second", TRANSCRIPT_TYPE, at=10, sequence=2)
    _row(store, "no-sequence", TRANSCRIPT_TYPE, at=60)
    _row(store, "a-tool", "tool_invocation", at=70)
    assert [i.id for i in store.by_conversation("c1", limit=10, types=[TRANSCRIPT_TYPE])] == ["second",
                                                                                              "late-written"]


def test_a_deleted_turn_leaves_the_turns_index() -> None:
    store = _store()
    _tool_heavy_conversation(store, turns=3, tools_a_turn=1)
    store.delete("turn-002")
    assert [i.id for i in store.by_conversation("c1", limit=10, types=[TRANSCRIPT_TYPE])] == ["turn-003", "turn-001"]
    store.clear_conversation("c1")
    assert store.by_conversation("c1", limit=10, types=[TRANSCRIPT_TYPE]) == []


def _rows(newest: int) -> List[Any]:
    return [SimpleNamespace(metadata={"sequence": n}) for n in range(max(1, newest - TURN_HISTORY_READ + 1),
                                                                        newest + 1)]


def test_the_history_starts_at_the_first_turn_until_it_passes_a_hundred() -> None:
    for newest in (1, 50, 100, 118):
        kept = _rows_from_block_start(_rows(newest), TURN_HISTORY_ENTRIES, HISTORY_START_BLOCK)
        assert kept[0].metadata["sequence"] == 1 and len(kept) == newest


def test_past_a_hundred_turns_the_start_moves_in_blocks_of_twenty() -> None:
    starts = {}
    for newest in range(100, 400):
        kept = _rows_from_block_start(_rows(newest), TURN_HISTORY_ENTRIES, HISTORY_START_BLOCK)
        assert TURN_HISTORY_ENTRIES <= len(kept) < TURN_HISTORY_ENTRIES + HISTORY_START_BLOCK
        assert kept[-1].metadata["sequence"] == newest
        starts.setdefault(kept[0].metadata["sequence"], []).append(newest)
    assert all(len(turns) == HISTORY_START_BLOCK for start, turns in starts.items() if 1 < start < 280)
    assert sorted(starts)[:4] == [1, 20, 40, 60]
