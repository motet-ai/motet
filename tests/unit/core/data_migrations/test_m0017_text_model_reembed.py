"""
Motet - Stored-data migration 0017 tests (vectors re-embedded with the text model)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    A memory vector row of the old length is re-embedded from its sealed
    row's text (as a document, in batches) and rewritten; one already at
    the text model's length is current; a vector with no memory row is
    reported unreadable; a dry run embeds nothing; a memory index at the
    old dimension is dropped and created again at the new one; the tenant
    filter holds; it is registered after 0016.

Dependencies:
    - motet.core.data_migrations.m0017_text_model_reembed
    - tests.fixtures.memory_redis.MemoryRedis, tests.fixtures.sealed_command_store.KeyService

Usage:
    pytest tests/unit/core/data_migrations/test_m0017_text_model_reembed.py -q
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import List

import pytest

from motet.core.data_migrations import m0017_text_model_reembed as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.distributed.valkey_search import float32_bytes
from motet.core.memory.redis_store import RedisStore
from motet.core.memory.valkey_vector_store import vector_row_mapping
from motet.core.types import MemoryItem
from motet.core.utils.redis_decode import redis_text
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

pytestmark = pytest.mark.unit

DIM = 4


def _item(item_id: str, text: str) -> MemoryItem:
    return MemoryItem(id=item_id, content=text, type="note", tenant_id="acme", principal_id="ada", scope_type="principal",
                      created_at=datetime.now(timezone.utc))


def _world(monkeypatch):
    redis = MemoryRedis(); keys = KeyService()
    store = RedisStore(redis, project_id="default", tenant_id="acme", encryption_service=keys)
    old, new = _item("old-1", "You are vegetarian"), _item("new-1", "You live in Lisbon")
    store.upsert(old); store.upsert(new)
    redis.hset("acme:memvec:old-1", mapping={k.decode(): v for k, v in vector_row_mapping(old, float32_bytes([0.1, 0.2])).items()})
    redis.hset("acme:memvec:new-1", mapping={k.decode(): v for k, v in vector_row_mapping(new, float32_bytes([0.1] * DIM)).items()})
    redis.hset("acme:memvec:orphan", mapping={"memory_id": "orphan", "project_id": "default", "embedding": float32_bytes([0.5, 0.5])})
    monkeypatch.setattr(migration, "text_model", lambda: ("google/embeddinggemma-2", DIM))
    monkeypatch.setattr(migration, "recreate_indexes", lambda redis, *, dim, tenants, apply: [{"store": "search_index", "key": "imf_memory_vectors_idx:acme", "status": "recreated" if apply else "would_recreate", "from_dim": 2, "dim": dim}])
    embedded: List[List[str]] = []

    def embed_batch(texts: List[str]) -> List[List[float]]:
        embedded.append(list(texts))
        return [[0.9] * DIM for _ in texts]

    ctx = MigrationContext(redis=redis, redis_binary=redis, encryption_service=keys, extra={"embed_batch": embed_batch})
    return redis, ctx, embedded


def test_a_dry_run_counts_and_embeds_nothing(monkeypatch) -> None:
    redis, ctx, embedded = _world(monkeypatch)
    reports = {r["key"]: r for r in migration.run(ctx, apply=False)}
    assert reports["acme:default"] == {"store": "memory_vector", "key": "acme:default", "status": "would_reembed", "reembedded": 1, "current": 1}
    assert reports["acme:memvec:orphan"]["status"] == "would_remove" and redis.exists("acme:memvec:orphan")
    assert embedded == [] and len(redis.hget("acme:memvec:old-1", "embedding")) == 2 * 4


def test_an_apply_reembeds_the_old_rows_as_documents_and_a_second_run_is_current(monkeypatch) -> None:
    redis, ctx, embedded = _world(monkeypatch)
    reports = {r["key"]: r for r in migration.run(ctx, apply=True)}
    assert reports["acme:default"]["status"] == "reembedded" and reports["imf_memory_vectors_idx:acme"]["status"] == "recreated"
    assert embedded == [["You are vegetarian"]]
    assert len(redis.hget("acme:memvec:old-1", "embedding")) == DIM * 4
    assert redis_text(redis.hget("acme:memvec:old-1", "memory_id")) == "old-1"
    assert reports["acme:memvec:orphan"]["status"] == "removed" and not redis.exists("acme:memvec:orphan")
    again = {r["key"]: r for r in migration.run(ctx, apply=True)}
    assert again["acme:default"]["status"] == "current" and again["acme:default"]["current"] == 2


def test_the_tenant_filter_holds_and_it_is_registered_after_0016(monkeypatch) -> None:
    from motet.core.data_migrations import REGISTRY

    _redis, ctx, embedded = _world(monkeypatch)
    ctx.tenants = ["globex"]
    assert [r for r in migration.run(ctx, apply=True) if r["store"] == "memory_vector"] == []
    assert embedded == []
    ids = [m.id for m in REGISTRY]
    assert ids.index("0017_text_model_reembed") == ids.index("0016_rechunk_for_embedding_window") + 1


def test_a_stalled_vector_write_is_tried_again_and_a_dead_one_raises(monkeypatch) -> None:
    from redis.exceptions import TimeoutError as RedisTimeoutError

    from motet.core.data_migrations import m0017_text_model_reembed as m

    monkeypatch.setattr(m, "worker_sleep", lambda _s: None, raising=False)
    monkeypatch.setattr("motet.core.workers.concurrency_primitives.worker_sleep", lambda _s: None)
    calls = []

    def flaky(binary, tenant_id, logical, stored, wanted, stray):
        calls.append(logical)
        if len(calls) < 3:
            raise RedisTimeoutError("Timeout reading from socket")

    monkeypatch.setattr(m, "_rewrite_vector_row", flaky)
    m._rewrite_with_retries(object(), "t", "memvec:1", {b"embedding": b""})
    assert len(calls) == 3

    def dead(*_a, **_k):
        raise RedisTimeoutError("Timeout reading from socket")

    monkeypatch.setattr(m, "_rewrite_vector_row", dead)
    with pytest.raises(RedisTimeoutError):
        m._rewrite_with_retries(object(), "t", "memvec:2", {b"embedding": b""})
