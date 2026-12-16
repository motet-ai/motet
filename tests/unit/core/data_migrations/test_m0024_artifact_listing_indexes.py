"""
Motet - Stored-data migration 0024 tests (artifact listing sets)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Artifacts stored before the person, project and conversation sets
    existed are put into them: a dry run counts and writes nothing, an
    apply makes the person's listing find their file past newer files of
    other people, a second run is current, an S3-layout metadata hash
    (``{T}:meta:art:{id}``, conversation inside its metadata JSON) is
    indexed too, a listing set's expiry is cleared, a hash without a kind
    is unreadable, and the migration is registered after 0023.

Dependencies:
    - motet.core.data_migrations.m0024_artifact_listing_indexes
    - the Redis artifact store builder of the source-index tests
    - tests.fixtures.memory_redis.MemoryRedis: Valkey double

Usage:
    pytest tests/unit/core/data_migrations/test_m0024_artifact_listing_indexes.py -q
"""

from __future__ import annotations

import json

import pytest

from motet.core.artifacts.types import ArtifactKind
from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0024_artifact_listing_indexes as migration
from motet.core.data_migrations.base import MigrationContext
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.artifacts.test_redis_artifact_store_source_index import _make_store

T = "acme"
SCOPE = {"tenant_id": T, "project_id": "default"}


def _drop_new_sets(redis: MemoryRedis) -> None:
    """The state before 0024: only the tenant, kind and source sets."""
    for key in list(redis.scan_iter(match="*:idx:art:*")):
        if ":project:" in key or ":conversation:" in key:
            redis.delete(key)


def _ctx(redis: MemoryRedis) -> MigrationContext:
    return MigrationContext(redis=redis, encryption_service=None)


def test_older_artifacts_join_their_sets_and_a_second_run_is_current(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    store = _make_store(monkeypatch, redis)
    mine = store.put(payload="x", content_type="application/pdf", kind=ArtifactKind.USER_UPLOAD,
                     principal_id="ada", **SCOPE)
    for _ in range(3):
        store.put(payload="y", content_type="application/pdf", kind=ArtifactKind.USER_UPLOAD,
                  principal_id="bob", **SCOPE)
    _drop_new_sets(redis)
    redis.hset(f"{T}:meta:art:s3-1", mapping={  # an S3-store metadata hash
        "id": "s3-1", "kind": "tool_artifact", "created_at": "5.0", "principal_id": "ada", "project_id": "default",
        "source_artifact_id": "", "metadata": json.dumps({"conversation_id": "c-9"})})
    redis.zadd(f"{T}:idx:art:tenant:{T}:kind:tool_artifact", {"s3-1": 5.0})
    redis.expire(f"{T}:idx:art:tenant:{T}:kind:tool_artifact", 600)
    redis.hset(f"{T}:art:broken", mapping={"principal_id": "ada"})

    plan = migration.run(_ctx(redis), apply=False)
    assert {"store": "artifact_index", "key": T, "status": "would_index", "artifacts": 5, "entries": 17} in plan
    assert redis.zcard(f"{T}:idx:art:tenant:{T}:project:default:principal:ada") == 0

    reports = migration.run(_ctx(redis), apply=True)

    assert {"store": "artifact_index_expiry", "key": f"{T}:idx:art:tenant:{T}:kind:tool_artifact",
            "status": "persisted"} in reports
    assert any(r["status"] == "unreadable" and r["key"] == f"{T}:art:broken" for r in reports)
    assert redis.ttl(f"{T}:idx:art:tenant:{T}:kind:tool_artifact") == -1
    listed = store.list(kind=ArtifactKind.USER_UPLOAD, principal_id="ada", limit=1, **SCOPE)
    assert [m.id for m in listed] == [mine]
    assert redis.zscore(f"{T}:idx:art:tenant:{T}:conversation:c-9:kind:tool_artifact", "s3-1") == 5.0
    assert {"store": "artifact_index", "key": T, "status": "current"} in migration.run(_ctx(redis), apply=True)


def test_0024_is_registered_after_0023() -> None:
    ids = [m.id for m in REGISTRY]
    assert ids.index("0024_artifact_listing_indexes") == ids.index("0023_sealed_conversation_titles") + 1
