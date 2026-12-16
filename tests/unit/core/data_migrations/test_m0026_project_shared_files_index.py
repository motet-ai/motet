"""
Motet - Stored-data migration 0026 tests (a project's shared set)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Files shared before the project's shared set existed are put into it:
    a dry run counts and writes nothing, an apply makes ``list_shared``
    find the shared upload and the shared file from a chat (not the
    private one), a second run is current, and the migration is
    registered after 0025.

Dependencies:
    - motet.core.data_migrations.m0026_project_shared_files_index
    - the Redis artifact store builder of the source-index tests
    - tests.fixtures.memory_redis.MemoryRedis: Valkey double

Usage:
    pytest tests/unit/core/data_migrations/test_m0026_project_shared_files_index.py -q
"""

from __future__ import annotations

import pytest

from motet.core.artifacts.types import ArtifactKind
from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0026_project_shared_files_index as migration
from motet.core.data_migrations.base import MigrationContext
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.artifacts.test_redis_artifact_store_source_index import _make_store

T, P = "acme", "default"
SCOPE = {"tenant_id": T, "project_id": P}
SHARED_SET = f"{T}:idx:art:tenant:{T}:project:{P}:shared"


def test_files_shared_before_the_set_join_it_and_a_second_run_is_current(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    store = _make_store(monkeypatch, redis)
    upload = store.put(payload="x", content_type="application/pdf", kind=ArtifactKind.USER_UPLOAD,
                       principal_id="ada", **SCOPE)
    image = store.put(payload="png", content_type="image/png", kind=ArtifactKind.GENERATED_IMAGE,
                      metadata={"conversation_id": "c-1"}, principal_id="bob", **SCOPE)
    store.put(payload="png", content_type="image/png", kind=ArtifactKind.GENERATED_IMAGE,
              metadata={"conversation_id": "c-1"}, principal_id="bob", **SCOPE)
    for artifact_id in (upload, image):
        store.set_project_share(artifact_id, {"by": "ada", "at": 1}, **SCOPE)
    redis.delete(SHARED_SET)  # the state before 0026
    ctx = MigrationContext(redis=redis, encryption_service=None, artifact_store=store)

    assert migration.run(ctx, apply=False) == [
        {"store": "shared_files", "key": f"{T}/{P}", "status": "would_index", "files": 2}]
    assert store.list_shared(**SCOPE) == []

    migration.run(ctx, apply=True)

    assert {m.id for m in store.list_shared(**SCOPE)} == {upload, image}
    assert migration.run(ctx, apply=True) == [{"store": "shared_files", "key": f"{T}/{P}", "status": "current"}]


def test_it_is_registered_after_0025() -> None:
    ids = [m.id for m in REGISTRY]
    assert ids.index(migration.MIGRATION_ID) == ids.index("0025_organization_device_index") + 1
