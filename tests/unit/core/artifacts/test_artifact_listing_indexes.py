"""
Motet - Artifact listing sets

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    The listing sets of ``motet.core.artifacts.indexes`` on both artifact
    stores (Redis, S3): one person's listing finds their file past any
    number of newer files of other people, a project listing leaves other
    projects out, a delete takes the artifact out of its person set, and no
    set carries an expiry even when an artifact does. ``read_index_page``
    drops an id whose artifact is gone from the set it reads and reads on,
    so the page stays full; an id out of the caller's scope stays.

Dependencies:
    - pytest; tests.fixtures.memory_redis.MemoryRedis
    - the store builders of the Redis source-index and S3 store tests
    - motet.core.artifacts.indexes: system under test

Usage:
    pytest tests/unit/core/artifacts/test_artifact_listing_indexes.py -q
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest

from motet.core.artifacts.indexes import read_index_page
from motet.core.artifacts.types import ArtifactKind
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.artifacts.test_redis_artifact_store_source_index import _make_store as _redis_store
from tests.unit.core.artifacts.test_s3_artifact_store import FakeS3Client
from tests.unit.core.artifacts.test_s3_artifact_store import _make_store as _s3_store

T = "tenant-a"


@pytest.fixture(params=["redis", "s3"])
def stack(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    monkeypatch.setattr("motet.core.rag.repository.drop_artifact_chunks", lambda *_a, **_k: None)
    redis = MemoryRedis()
    store = _redis_store(monkeypatch, redis) if request.param == "redis" else _s3_store(redis, FakeS3Client())
    return {"store": store, "redis": redis}


def _put(store: Any, owner: str, project: str = "default", ttl: Optional[int] = None) -> str:
    return store.put(payload="x", content_type="application/pdf", kind=ArtifactKind.USER_UPLOAD, tenant_id=T,
                     principal_id=owner, project_id=project, ttl_seconds=ttl)


def test_a_persons_file_is_listed_past_any_number_of_newer_files_of_others(stack: Dict[str, Any]) -> None:
    store = stack["store"]
    mine = _put(store, "ada")
    for _ in range(5):
        _put(store, "bob")

    listed = store.list(kind=ArtifactKind.USER_UPLOAD, limit=2, tenant_id=T, principal_id="ada", project_id="default")
    everything_of_ada = store.list(limit=2, tenant_id=T, principal_id="ada", project_id="default")

    assert [m.id for m in listed] == [mine] and [m.id for m in everything_of_ada] == [mine]
    assert store.delete(mine, tenant_id=T, principal_id="ada", project_id="default") is True
    assert store.list(limit=2, tenant_id=T, principal_id="ada", project_id="default") == []


def test_a_project_listing_leaves_other_projects_out(stack: Dict[str, Any]) -> None:
    store = stack["store"]
    here = _put(store, "ada", "default")
    _put(store, "ada", "research")

    listed = store.list(kind=ArtifactKind.USER_UPLOAD, limit=10, tenant_id=T, principal_id=None, project_id="default")

    assert [m.id for m in listed] == [here]


def test_no_listing_set_expires_with_an_artifact(stack: Dict[str, Any]) -> None:
    store, redis = stack["store"], stack["redis"]
    _put(store, "ada", ttl=60)
    sets = [k for k in redis.scan_iter(match="*idx:art:*")]
    assert sets and all(redis.ttl(k) == -1 for k in sets)


def test_a_page_drops_gone_ids_and_stays_full() -> None:
    redis = MemoryRedis()
    key = "t:idx:art:tenant:t"
    redis.zadd(key, {f"a{i}": float(i) for i in range(6)})  # newest first: a5 .. a0
    gone = {"a5", "a4"}

    def read(offset: int, limit: int, out_of_scope: frozenset = frozenset()) -> list:
        return read_index_page(redis, key, offset=offset, limit=limit,
                               load=lambda aid: None if aid in gone | out_of_scope else aid,
                               gone=lambda aid: aid in gone)

    assert read(0, 2) == ["a3", "a2"]
    assert redis.zscore(key, "a5") is None and redis.zscore(key, "a4") is None
    assert read(2, 2) == ["a1", "a0"]  # offsets count positions that still exist
    assert read(0, 2, frozenset({"a3"})) == ["a2"]  # out of scope: its position counts, its id stays
    assert redis.zscore(key, "a3") is not None
