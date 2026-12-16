"""
Motet - Stored-data migration 0016 tests (re-chunk for the embedding window)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    An artifact with a chunk from an earlier text strategy version is
    queued for reindex as its owner; one on the current version is
    current; a dry run queues nothing; the tenant filter holds; it is
    registered after 0015.

Dependencies:
    - motet.core.data_migrations.m0016_rechunk_for_embedding_window
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/core/data_migrations/test_m0016_rechunk_for_embedding_window.py -q
"""

from __future__ import annotations

import json

import pytest

from motet.core.artifacts.preparation.strategies.text import TEXT_STRATEGY_VERSION
from motet.core.data_migrations import m0016_rechunk_for_embedding_window as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.rag.reindex_queue import queue_key
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _row(redis: MemoryRedis, tenant: str, source: str, index: int, version: str) -> None:
    redis.hset(f"{tenant}:artifact_chunk:{tenant}:{source}:text_default:{index}", mapping={
        "source_artifact_id": source, "principal_id": "ada", "project_id": "default", "prep_strategy_id": "text_default",
        "prep_strategy_version": version, "_envelope": "x", "tenant_id": tenant})


def _world() -> tuple[MemoryRedis, MigrationContext]:
    redis = MemoryRedis()
    _row(redis, "acme", "old-1", 0, "1.0.0")
    _row(redis, "acme", "old-1", 1, "1.0.0")
    _row(redis, "acme", "new-1", 0, TEXT_STRATEGY_VERSION)
    _row(redis, "globex", "old-2", 0, "1.0.0")
    return redis, MigrationContext(redis=redis, redis_binary=redis, encryption_service=object())


def test_a_dry_run_names_the_outdated_artifacts_and_queues_nothing() -> None:
    redis, ctx = _world()
    reports = {r["key"]: r for r in migration.run(ctx, apply=False)}
    assert reports["acme"] == {"store": "artifact_chunk", "key": "acme", "status": "would_queue", "outdated": 1,
                               "queued": 0, "current": 1}
    assert not redis.exists(queue_key("acme"))


def test_an_apply_queues_each_outdated_artifact_once_as_its_owner() -> None:
    redis, ctx = _world()
    reports = {r["key"]: r for r in migration.run(ctx, apply=True)}
    assert reports["acme"]["status"] == "queued" and reports["acme"]["queued"] == 1
    assert reports["globex"]["queued"] == 1
    entry = json.loads(redis.hget(queue_key("acme"), "old-1"))
    assert entry == {"principal_id": "ada", "project_id": "default", "attempts": 0}
    assert redis.hget(queue_key("acme"), "new-1") is None
    assert "acme" in redis.smembers("motet:artifacts:reindex_tenants")


def test_the_tenant_filter_holds_and_a_current_tenant_is_current() -> None:
    from motet.core.data_migrations import REGISTRY

    redis, ctx = _world()
    ctx.tenants = ["globex"]
    assert [r["key"] for r in migration.run(ctx, apply=True)] == ["globex"]
    redis.delete("acme:artifact_chunk:acme:old-1:text_default:0", "acme:artifact_chunk:acme:old-1:text_default:1")
    ctx.tenants = ["acme"]
    assert migration.run(ctx, apply=True)[0]["status"] == "current"
    ids = [m.id for m in REGISTRY]
    assert ids.index("0016_rechunk_for_embedding_window") == ids.index("0015_term_index_backfill") + 1
