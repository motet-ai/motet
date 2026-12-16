"""
Motet - Redis Artifact Store Source Index Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    Unit tests for derived artifact lookup by `source_artifact_id`.

    The key behavior validated here is that looking up a derived artifact by
    (tenant_id, kind, source_artifact_id) is correct even when the most recent
    derived artifact of that kind belongs to a different source. This is enforced
    by a dedicated Redis ZSET index:

        idx:art:tenant:{tenant_id}:source:{source_id}:kind:{kind}

Dependencies:
    - pytest: test runner
    - pytest monkeypatch: keeps Redis, the KEK service and config patched for the test
    - tests.fixtures.memory_redis.MemoryRedis: in-memory Redis with sorted sets (no server needed)
    - motet.core.artifacts.redis_artifact_store: system under test

Usage:
    pytest tests/unit/core/artifacts/test_redis_artifact_store_source_index.py
"""

from __future__ import annotations

import base64
from typing import Any, Dict
import pytest

from tests.fixtures.memory_redis import MemoryRedis




class DummyEncryptionService:
    def wrap_key(self, dek: bytes, tenant_id: str) -> Dict[str, Any]:
        return {
            "wrapped_key": base64.b64encode(dek).decode("ascii"),
            "iv": base64.b64encode(b"0123456789ab").decode("ascii"),
            "tenant_id": tenant_id,
            "encryption_version": "aes-256-gcm-v1",
        }

    def unwrap_key(self, wrapped_blob: Dict[str, Any]) -> bytes:
        return base64.b64decode(wrapped_blob["wrapped_key"])

    def get_tenant_key(self, tenant_id: str) -> bytes:
        """A stable tenant key (what a term index key derives from)."""
        import hashlib

        return hashlib.sha256(f"kek:{tenant_id}".encode("utf-8")).digest()

class DummyConfig:
    artifact_store_encryption: bool = True
    artifact_store_max_bytes: int = 25_000_000
    artifact_store_ttl_seconds: int | None = None


def _make_store(monkeypatch: pytest.MonkeyPatch, redis: MemoryRedis):
    """Build a store whose Redis, KEK service and config stay patched for the whole test.

    ``put``/``get`` fetch the client on every call, so the patches must outlive
    construction; ``monkeypatch`` undoes them at teardown.
    """
    from motet.core.artifacts import redis_artifact_store as ras
    from motet.core.security import encrypted_payload_store as eps

    # A fresh process-global cache so no other test's client is reused or left behind.
    monkeypatch.setattr(eps, "_sync_stores", {})
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr(ras, "get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr(
        "motet.core.security.encryption_service.get_encryption_service", lambda *_a, **_k: DummyEncryptionService()
    )
    monkeypatch.setattr(ras, "own_config", lambda *_a, **_k: DummyConfig())
    return ras.RedisArtifactStore(service_name="artifact_store_test")


def test_list_by_source_artifact_id_is_correct_when_other_sources_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Ensure list(kind=DERIVED_TEXT, source_artifact_id=..., limit=1) returns the correct artifact
    even if a newer DERIVED_TEXT exists for a different source.
    """
    redis = MemoryRedis()
    store = _make_store(monkeypatch, redis)

    from motet.core.artifacts.types import ArtifactKind

    tenant_id = "tenant-a"
    principal_id = "principal-1"
    project_id = "default"

    # Create older derived text for source A
    source_a = "source-a"
    derived_a = store.put(
        payload="a",
        content_type="text/plain",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id=source_a,
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
    )

    # Create newer derived text for source B (should not affect query for source A)
    source_b = "source-b"
    store.put(
        payload="b",
        content_type="text/plain",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id=source_b,
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
    )

    results = store.list(
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id=source_a,
        limit=1,
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
    )

    assert len(results) == 1
    assert results[0].id == derived_a
    assert results[0].source_artifact_id == source_a


