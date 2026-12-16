"""
Motet - Stored-data migration 0015 tests (sealed term index backfill)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    A chunk row and an exchange row written with no postings get them on
    apply (the chunk under the project's ``chunk`` surface, the exchange
    through the store, with its change-log entry carrying the postings);
    a dry run counts and writes nothing; a second run finds every project
    current; a chunk that does not open is reported unreadable and the
    rest are indexed; the tenant filter holds; it is registered after 0014.

Dependencies:
    - motet.core.data_migrations.m0015_term_index_backfill
    - tests.fixtures.memory_redis.MemoryRedis, tests.fixtures.sealed_command_store.KeyService

Usage:
    pytest tests/unit/core/data_migrations/test_m0015_term_index_backfill.py -q
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from motet.core.data_migrations import m0015_term_index_backfill as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.memory.constants import EXCHANGE_TYPE
from motet.core.memory.redis_store import RedisStore
from motet.core.rag.repository import ArtifactChunkRepository
from motet.core.records.change_log import stream_key
from motet.core.types import MemoryItem
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

pytestmark = pytest.mark.unit

CHUNK_KEY = "acme:artifact_chunk:acme:src-1:text_default:0"


def _chunk_row(repo: ArtifactChunkRepository, redis: MemoryRedis, *, key: str = CHUNK_KEY, text: str = "Asset AST-30417") -> None:
    mapping = {"source_artifact_id": "src-1", "tenant_id": "acme", "project_id": "default", "principal_id": "ada",
               "role": "user", "conversation_id": "", "filename": "assets.md", "chunk_index": "0",
               "prep_strategy_id": "text_default", "expires_at": "0", "embedding": b"\x00\x00\x80?"}
    mapping.update(repo.seal_content(key=key, content_text=text, structured_payload=None, tenant_id="acme",
                                     project_id="default", principal_id="ada"))
    redis.hset(key, mapping=mapping)


def _exchange_row(store: RedisStore, item_id: str = "ex-1", text: str = "You: raise a ticket. Agent: ticket SUP-88213 is open.") -> None:
    store.upsert(MemoryItem(id=item_id, content=text, type=EXCHANGE_TYPE, tenant_id="acme", principal_id="ada",
                            conversation_id="c1", scope_type="conversation", created_at=datetime.now(timezone.utc)))


def _world():
    redis = MemoryRedis()
    keys = KeyService()
    repo = ArtifactChunkRepository(redis_client=redis, embedding_dim=1, encryption_service=keys)
    _chunk_row(repo, redis)
    store = RedisStore(redis, project_id="default", tenant_id="acme", encryption_service=keys)
    # An exchange row written before the index: its postings removed, as a pre-index write would have left it.
    _exchange_row(store)
    for key in list(redis.scan_iter(match="acme:tidx:*")):
        redis.delete(key)
    ctx = MigrationContext(redis=redis, redis_binary=redis, encryption_service=keys)
    return redis, repo, store, ctx


def test_a_dry_run_counts_and_writes_nothing() -> None:
    redis, _repo, _store, ctx = _world()
    reports = {r["key"]: r for r in migration.run(ctx, apply=False)}
    assert reports["acme:default:chunk"] == {"store": "term_index", "key": "acme:default:chunk", "status": "would_index",
                                              "indexed": 1, "current": 0}
    assert reports["acme:default:exchange"]["status"] == "would_index" and reports["acme:default:exchange"]["indexed"] == 1
    assert not list(redis.scan_iter(match="acme:tidx:*"))


def test_an_apply_indexes_both_surfaces_and_a_second_run_is_current() -> None:
    redis, repo, store, ctx = _world()
    reports = {r["key"]: r for r in migration.run(ctx, apply=True)}
    assert reports["acme:default:chunk"]["status"] == "indexed" and reports["acme:default:exchange"]["status"] == "indexed"
    assert redis.zcard("acme:tidx:default:chunk:docs") == 1 and redis.zcard("acme:tidx:default:exchange:docs") == 1
    # The chunk is found by its identifier; the exchange by its ticket number, from the store's own index.
    chunk_index = repo.term_index("acme", "default")
    assert [d for d, _ in chunk_index.candidates(redis, "AST-30417")] == ["src-1:text_default:0"]
    assert [d for d, _ in store.term_candidates("SUP-88213", surface="exchange", limit=5)] == ["ex-1"]
    # The exchange's change-log entry carries its postings, so a rebuild restores them.
    entries = [f for _id, f in redis.xrange(stream_key("acme")) if f.get("key") == "mem:default:ex-1"]
    assert entries and any(z.startswith("tidx:default:exchange:") for z, _m, _s in json.loads(entries[-1]["indexes"]))
    again = {r["key"]: r for r in migration.run(ctx, apply=True)}
    assert again["acme:default:chunk"]["status"] == "current" and again["acme:default:exchange"]["status"] == "current"


def test_a_chunk_that_does_not_open_is_reported_and_the_rest_indexed() -> None:
    redis, repo, _store, ctx = _world()
    bad = "acme:artifact_chunk:acme:src-2:text_default:0"
    _chunk_row(repo, redis, key=bad, text="fine")
    redis.hset(bad, "_envelope", "not-an-envelope")
    reports = {r["key"]: r for r in migration.run(ctx, apply=True)}
    assert reports[bad]["status"] == "unreadable"
    assert reports["acme:default:chunk"]["indexed"] == 1


def test_the_tenant_filter_holds_and_it_is_registered_after_0014() -> None:
    from motet.core.data_migrations import REGISTRY

    redis, _repo, _store, ctx = _world()
    ctx.tenants = ["globex"]
    assert migration.run(ctx, apply=True) == []
    ids = [m.id for m in REGISTRY]
    assert ids.index("0015_term_index_backfill") == ids.index("0014_working_memory_retired") + 1
    assert migration.MIGRATION.phase == "expand"
