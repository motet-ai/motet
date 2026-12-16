"""
Motet - Redis Artifact Store Encryption Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    Unit tests for ToolArtifact storage when backed by Redis and protected by
    envelope encryption. These tests assert:
      - ToolArtifacts are stored with an `_envelope` field (no plaintext payload fallback)
      - Access control checks (tenant/principal/project) are enforced before decrypt
      - Byte payloads are supported via base64 encoding inside the encrypted wrapper
      - A payload that decrypts but is not UTF-8 JSON is unreadable, never absent

Dependencies:
    - pytest: test runner
    - pytest monkeypatch: keeps Redis, the KEK service and config patched for each test
    - tests.fixtures.memory_redis.MemoryRedis: in-memory Redis (no server needed)
    - unittest.mock: asserting decrypt is not reached and payload calls are offloaded
    - motet.core.artifacts.redis_artifact_store: system under test

Usage:
    pytest tests/unit/core/artifacts/test_redis_artifact_store_encryption.py
"""

from __future__ import annotations

import base64
from typing import Any, Dict
from unittest.mock import patch

import pytest
from types import SimpleNamespace

from tests.fixtures.memory_redis import MemoryRedis




class DummyEncryptionService:
    """Minimal KEK wrapper used by envelope_helper (wrap/unwrap only)."""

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


def test_put_stores_envelope_not_plaintext_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    store = _make_store(monkeypatch, redis)

    artifact_id = store.put(
        payload={"hello": "world"},
        content_type="application/json",
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
        ttl_seconds=123,
    )

    key = f"tenant-a:art:{artifact_id}"
    stored = redis.hgetall(key)

    assert "_envelope" in stored
    assert "tenant_id" in stored and stored["tenant_id"] == "tenant-a"
    assert redis.ttl(key) == 123
    # Plaintext payload should never be present as a top-level field.
    assert "payload" not in stored


def test_get_enforces_tenant_before_decrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    store = _make_store(monkeypatch, redis)

    artifact_id = store.put(
        payload={"secret": "data"},
        content_type="application/json",
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    # If decryption were attempted, this mock would raise.
    with patch("motet.core.security.envelope_helper.envelope_decrypt_bytes") as mock_decrypt:
        mock_decrypt.side_effect = AssertionError("decrypt should not be called on tenant mismatch")
        result = store.get(artifact_id, tenant_id="tenant-b", principal_id="principal-1", project_id="default")
        assert result is None


def test_bytes_payload_roundtrip_returns_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    store = _make_store(monkeypatch, redis)

    payload = b"\x00\x01binary"
    artifact_id = store.put(
        payload=payload,
        content_type="application/octet-stream",
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    loaded = store.get(artifact_id, tenant_id="tenant-a", principal_id="principal-1", project_id="default")
    assert loaded == payload
    assert redis.ttl(f"art:{artifact_id}") == -2  # only the tenant-prefixed key exists
    assert redis.ttl(f"tenant-a:art:{artifact_id}") == -1  # stored without a TTL


def test_update_metadata_merges_without_changing_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    store = _make_store(monkeypatch, redis)

    artifact_id = store.put(
        payload={"hello": "world"},
        content_type="application/json",
        metadata={"filename": "sample.json"},
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    updated = store.update_metadata(
        artifact_id,
        {"artifact_indexing_enabled": False},
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    assert updated is not None
    assert updated.metadata["filename"] == "sample.json"
    assert updated.metadata["artifact_indexing_enabled"] is False
    assert store.get(artifact_id, tenant_id="tenant-a", principal_id="principal-1", project_id="default") == {
        "hello": "world"
    }


def test_update_metadata_keeps_the_ttl_without_reading_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A metadata rewrite keeps the record's expiry (HSET leaves the TTL) and never reads TTL first."""
    redis = MemoryRedis()
    store = _make_store(monkeypatch, redis)
    artifact_id = store.put(
        payload={"hello": "world"},
        content_type="application/json",
        metadata={"filename": "sample.json"},
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
        ttl_seconds=300,
    )
    key = f"tenant-a:art:{artifact_id}"
    scope = {"tenant_id": "tenant-a", "principal_id": "principal-1", "project_id": "default"}
    real_ttl = redis.ttl

    def _no_ttl_read(_key: str) -> int:
        raise AssertionError("the rewrite must not read the TTL")

    monkeypatch.setattr(redis, "ttl", _no_ttl_read)
    updated = store.update_metadata(artifact_id, {"step": 1}, **scope)
    assert updated is not None and updated.metadata["step"] == 1
    assert 0 < real_ttl(key) <= 300


def test_update_metadata_does_not_rewrite_an_expired_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """A record past its expires_at is not written back (no TTL-less resurrection)."""
    from motet.core.artifacts import redis_artifact_store as ras

    redis = MemoryRedis()
    store = _make_store(monkeypatch, redis)
    artifact_id = store.put(
        payload={"hello": "world"},
        content_type="application/json",
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
        ttl_seconds=300,
    )
    key = f"tenant-a:art:{artifact_id}"
    before = redis.hgetall(key)
    later = ras.time.time() + 301
    # Only the store's clock moves; the fake Valkey still holds the key.
    monkeypatch.setattr(ras, "time", SimpleNamespace(time=lambda: later))
    assert store.update_metadata(
        artifact_id, {"step": 1}, tenant_id="tenant-a", principal_id="principal-1", project_id="default"
    ) is None
    assert redis.hgetall(key) == before


def test_redis_payload_methods_use_run_blocking_io(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    store = _make_store(monkeypatch, redis)
    called: list[str] = []

    def _passthrough(fn, *args, **kwargs):
        called.append(getattr(fn, "__name__", ""))
        return fn(*args, **kwargs)

    with patch(
        "motet.core.artifacts.redis_artifact_store.run_blocking_io",
        side_effect=_passthrough,
    ):
        artifact_id = store.put(
            payload=b"loop-offload",
            content_type="application/octet-stream",
            tenant_id="tenant-a",
            principal_id="principal-1",
            project_id="default",
        )
        assert (
            store.get(
                artifact_id,
                tenant_id="tenant-a",
                principal_id="principal-1",
                project_id="default",
            )
            == b"loop-offload"
        )
        assert (
            store.get_range(
                artifact_id,
                start=0,
                end=3,
                tenant_id="tenant-a",
                principal_id="principal-1",
                project_id="default",
            )
            == b"loop"
        )

    assert called == ["_put_blocking", "_get_blocking", "_get_range_blocking"]




def test_a_payload_that_is_not_utf8_json_is_unreadable_not_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.encrypted_payload_store import IsolationContext
    from motet.core.security.encryption_contexts import EncryptionContext
    from motet.core.security.record_errors import RecordUnreadable

    redis = MemoryRedis()
    store = _make_store(monkeypatch, redis)
    artifact_id = store.put(
        payload={"hello": "world"},
        content_type="application/json",
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )
    key = f"tenant-a:art:{artifact_id}"
    plaintext_fields = {k: v for k, v in redis.hgetall(key).items()
                        if k not in ("_envelope", "tenant_id", "principal_id", "project_id")}
    # Reseal the same key with bytes that decrypt but are not UTF-8 JSON.
    store._payload_store.put_bytes(
        key=key,
        payload=b'{"payload": "caf\xe9"}',
        isolation=IsolationContext(tenant_id="tenant-a", principal_id="principal-1", project_id="default"),
        context=EncryptionContext.TOOL_ARTIFACT.value,
        plaintext_fields=plaintext_fields,
    )

    with pytest.raises(RecordUnreadable):
        store.get(artifact_id, tenant_id="tenant-a", principal_id="principal-1", project_id="default")
    assert store.get("never-stored", tenant_id="tenant-a", principal_id="principal-1", project_id="default") is None
