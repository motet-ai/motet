"""
Motet - Tests: stored-data migration 0019 (every stored vector under the keyed transform)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    A memory vector row without ``vt`` is re-embedded and stored as the
    project's transform of the model's vector, with ``vt`` set; a row
    already under the transform is current; an artifact with a chunk row
    lacking ``vt`` is queued for reindex and one with it is current; a dry
    run writes nothing; the migration is registered after 0018.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis, tests.fixtures.sealed_command_store.KeyService

Usage:
    pytest tests/unit/core/data_migrations/test_m0019_vector_transform.py -q

Notes:
    - The expected stored bytes come from the same transform the store
      uses (``transform_for`` under the test key service).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import List

import pytest

from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0017_text_model_reembed as reembed
from motet.core.data_migrations import m0019_vector_transform as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.distributed.valkey_search import float32_bytes
from motet.core.memory.redis_store import RedisStore
from motet.core.memory.valkey_vector_store import vector_row_mapping
from motet.core.rag.reindex_queue import queue_key
from motet.core.retrieval.vector_transform import SURFACE_MEMORY, VT_FIELD, transform_for
from motet.core.types import FactSource, MemoryItem
from motet.core.memory.facts import FactRecord
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

pytestmark = pytest.mark.unit

DIM = 4


def _item(item_id: str, text: str) -> MemoryItem:
    return MemoryItem(id=item_id, content=text, type="fact", tenant_id="acme", principal_id="ada",
                      scope_type="principal", fact=FactRecord(source=FactSource.USER_STATED),
                      created_at=datetime.now(timezone.utc))


def _world(monkeypatch):
    redis, keys = MemoryRedis(), KeyService()
    store = RedisStore(redis, project_id="default", tenant_id="acme", encryption_service=keys)
    old, done = _item("old-1", "You are vegetarian"), _item("done-1", "You live in Lisbon")
    store.upsert(old); store.upsert(done)
    # A pre-transform row: the model's vector, no ``vt``.
    mapping = {k.decode(): v for k, v in vector_row_mapping(old, float32_bytes([0.1] * DIM)).items()}
    mapping.pop(VT_FIELD)
    redis.hset("acme:memvec:old-1", mapping=mapping)
    redis.hset("acme:memvec:done-1", mapping={k.decode(): v for k, v in
                                               vector_row_mapping(done, float32_bytes([0.2] * DIM)).items()})
    redis.hset("acme:artifact_chunk:acme:art-old:text_default:0",
               mapping={"source_artifact_id": "art-old", "principal_id": "ada", "project_id": "default"})
    redis.hset("acme:artifact_chunk:acme:art-new:text_default:0",
               mapping={"source_artifact_id": "art-new", "principal_id": "ada", "project_id": "default", VT_FIELD: "1"})
    monkeypatch.setattr(reembed, "text_model", lambda: ("google/embeddinggemma-2", DIM))
    embedded: List[List[str]] = []

    def embed_batch(texts: List[str]) -> List[List[float]]:
        embedded.append(list(texts))
        return [[0.9, 0.1, 0.0, 0.0] for _ in texts]

    ctx = MigrationContext(redis=redis, redis_binary=redis, encryption_service=keys, extra={"embed_batch": embed_batch})
    return redis, keys, ctx, embedded


def test_a_dry_run_counts_and_writes_nothing(monkeypatch) -> None:
    redis, _keys, ctx, embedded = _world(monkeypatch)
    reports = {r["key"]: r for r in migration.run(ctx, apply=False)}
    assert reports["acme:default"] == {"store": "memory_vector", "key": "acme:default", "status": "would_reembed",
                                       "reembedded": 1, "current": 1}
    assert reports["acme"]["status"] == "would_queue" and reports["acme"]["outdated"] == 1 and reports["acme"]["current"] == 1
    assert embedded == [] and redis.hget("acme:memvec:old-1", VT_FIELD) is None and not redis.exists(queue_key("acme"))


def test_an_apply_stores_the_transform_of_the_models_vector_and_queues_the_artifact(monkeypatch) -> None:
    redis, keys, ctx, embedded = _world(monkeypatch)
    reports = {r["key"]: r for r in migration.run(ctx, apply=True)}
    assert reports["acme:default"]["status"] == "reembedded" and embedded == [["You are vegetarian"]]
    expected = transform_for(keys, "acme", project_id="default", surface=SURFACE_MEMORY, dim=DIM).apply([0.9, 0.1, 0.0, 0.0])
    assert redis.hget("acme:memvec:old-1", "embedding") == float32_bytes(expected)
    assert redis.hget("acme:memvec:old-1", VT_FIELD) == b"1"
    assert redis.hget("acme:memvec:done-1", "embedding") == float32_bytes([0.2] * DIM)
    assert {k.decode() if isinstance(k, bytes) else k for k in redis.hkeys(queue_key("acme"))} == {"art-old"}
    again = {r["key"]: r for r in migration.run(ctx, apply=True)}
    assert again["acme:default"]["status"] == "current" and again["acme:default"]["current"] == 2


def test_it_is_registered_after_0018() -> None:
    ids = [m.id for m in REGISTRY]
    assert ids.index("0019_vector_transform") == ids.index("0018_fact_term_backfill") + 1
