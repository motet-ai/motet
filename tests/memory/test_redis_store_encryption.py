"""
Motet - Redis Memory Store Encryption Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    Unit tests for envelope-encrypted Redis memory hashes, including decrypt
    AAD fallback after tenant-prefix RENAME, the portal Redis facade wrap,
    and batched list decrypt. A row that does not open (a malformed
    envelope, a wrong AAD) raises ``RecordUnreadable`` and logs
    ``stored_record_unreadable`` from ``get`` and list reads, keeps its
    ciphertext, and can still be deleted; an absent item is None.

Dependencies:
    - motet.core.memory.redis_store
    - motet.core.types.MemoryItem

Usage:
    pytest tests/memory/test_redis_store_encryption.py -q
"""

import json
from datetime import datetime, timezone
from typing import Any, Dict

import pytest
from structlog.testing import capture_logs

from motet.core.distributed.redis_manager import PortalRedisClient
from motet.core.memory.redis_store import RedisStore
from motet.core.security.record_errors import RecordUnreadable
from motet.core.types import MemoryItem


class DummyEncryptionService:
    """Simple wrap/unwrap implementation for testing."""

    def wrap_key(self, dek: bytes, tenant_id: str) -> Dict[str, Any]:
        return {
            "wrapped_key": dek.hex(),
            "tenant_id": tenant_id,
            "encryption_version": "aes-256-gcm-v1",
            "iv": "00" * 12,
        }

    def unwrap_key(self, wrapped_blob: Dict[str, Any]) -> bytes:
        return bytes.fromhex(wrapped_blob["wrapped_key"])

    def get_tenant_key(self, tenant_id: str) -> bytes:
        """A stable tenant key (what a term index key derives from)."""
        import hashlib

        return hashlib.sha256(f"kek:{tenant_id}".encode("utf-8")).digest()

class FakeRedis:
    def __init__(self) -> None:
        self.hashes: Dict[str, Dict[str, str]] = {}
        self.sorted_sets: Dict[str, Dict[str, float]] = {}
        self.streams: Dict[str, list] = {}

    def hset(self, key: str, mapping: Dict[str, str]) -> None:
        self.hashes[key] = mapping

    def hgetall(self, key: str) -> Dict[bytes, bytes]:
        data = self.hashes.get(key, {})
        return {
            k.encode("utf-8"): v.encode("utf-8") if isinstance(v, str) else v
            for k, v in data.items()
        }

    def zadd(self, key: str, mapping: Dict[str, float]) -> None:
        self.sorted_sets.setdefault(key, {}).update(mapping)

    def zrevrange(self, key: str, start: int, end: int):
        values = sorted(
            self.sorted_sets.get(key, {}).items(), key=lambda item: item[1], reverse=True
        )
        slice_values = values[start : end + 1 if end != -1 else None]
        return [member.encode("utf-8") for member, _ in slice_values]

    def delete(self, *keys: str) -> None:
        for key in keys:
            self.hashes.pop(key, None)

    def zrem(self, key: str, member: str) -> None:
        bucket = self.sorted_sets.get(key)
        if bucket is not None:
            bucket.pop(member, None)

    def xadd(self, key: str, fields: Dict[str, str], **_kwargs) -> str:
        self.streams.setdefault(key, []).append(dict(fields))
        return f"{len(self.streams[key])}-0"

    def pipeline(self, transaction: bool = True) -> "_Pipeline":
        return _Pipeline(self)


class _Pipeline:
    """Queues commands and applies them on ``execute`` (the store's one transaction per write)."""

    def __init__(self, redis: FakeRedis) -> None:
        self._redis, self._ops = redis, []

    def __getattr__(self, name: str):
        def _queue(*args, **kwargs):
            self._ops.append((name, args, kwargs))
            return self

        return _queue

    def execute(self):
        ops, self._ops = self._ops, []
        return [getattr(self._redis, name)(*args, **kwargs) for name, args, kwargs in ops]


def _memory_item() -> MemoryItem:
    return MemoryItem(
        id="mem-123",
        type="note",
        content="sensitive memory payload",
        tags=["wm", "stm"],
        metadata={"conversation_id": "conv-1"},
        tenant_id="tenant-a",
        project_id="prod",
        created_at=datetime.now(timezone.utc),
    )


def test_upsert_stores_envelope_payload():
    redis = FakeRedis()
    store = RedisStore(redis_client=redis, project_id="prod", tenant_id="tenant-a")
    store._encryption_service = DummyEncryptionService()

    item = _memory_item()
    store.upsert(item)

    stored = redis.hashes[store._key(item.id)]
    assert "_envelope" in stored
    envelope = json.loads(stored["_envelope"])
    assert envelope["encrypted"] is True
    assert envelope["encryption_mode"] == "envelope-v1"
    
    # Verify we can decrypt it back
    retrieved = store.get(item.id)
    assert retrieved is not None
    assert retrieved.id == item.id


def test_get_decrypts_back_to_memory_item():
    redis = FakeRedis()
    store = RedisStore(redis_client=redis, project_id="prod", tenant_id="tenant-a")
    store._encryption_service = DummyEncryptionService()

    item = _memory_item()
    store.upsert(item)

    loaded = store.get(item.id)
    assert loaded is not None
    assert loaded.content == item.content
    assert loaded.metadata == item.metadata
    assert loaded.tenant_id == item.tenant_id


def test_get_raises_and_keeps_ciphertext_when_the_envelope_is_malformed() -> None:
    redis = FakeRedis()
    store = RedisStore(redis_client=redis, project_id="prod", tenant_id="tenant-a")
    store._encryption_service = DummyEncryptionService()

    item = _memory_item()
    store.upsert(item)
    key = store._key(item.id)
    redis.hashes[key]["_envelope"] = "{not-json"

    with capture_logs() as logs, pytest.raises(RecordUnreadable) as raised:
        store.get(item.id)
    assert raised.value.store == "memory" and raised.value.key == key
    assert any(e["event"] == "stored_record_unreadable" and e["log_level"] == "error" and e["reason"]
               for e in logs)
    assert key in redis.hashes
    assert "_envelope" in redis.hashes[key]


def _sealed_under_another_key(redis: "FakeRedis", store: RedisStore) -> str:
    """An item whose hash was sealed at another key: its AAD does not match where it is stored."""
    item = _memory_item()
    store.upsert(item)
    moved = MemoryItem(**{**item.model_dump(), "id": "mem-moved"})
    redis.hashes[store._key(moved.id)] = dict(redis.hashes[store._key(item.id)])
    return moved.id


def test_get_raises_on_a_wrong_aad_and_logs_a_reason() -> None:
    redis = FakeRedis()
    store = RedisStore(redis_client=redis, project_id="prod", tenant_id="tenant-a")
    store._encryption_service = DummyEncryptionService()
    moved = _sealed_under_another_key(redis, store)

    with capture_logs() as logs, pytest.raises(RecordUnreadable) as raised:
        store.get(moved)
    assert "wrong key or AAD" in raised.value.reason
    assert [e for e in logs if e["event"] == "stored_record_unreadable"][0]["reason"] == raised.value.reason


def test_list_reads_raise_instead_of_skipping_an_unreadable_row() -> None:
    redis = FakeRedis()
    store = RedisStore(redis_client=redis, project_id="prod", tenant_id="tenant-a")
    store._encryption_service = DummyEncryptionService()
    moved = _sealed_under_another_key(redis, store)

    with pytest.raises(RecordUnreadable):
        store.get_many(["mem-123", moved])


def test_get_is_none_for_an_absent_item_and_delete_removes_an_unreadable_one() -> None:
    redis = FakeRedis()
    store = RedisStore(redis_client=redis, project_id="prod", tenant_id="tenant-a")
    store._encryption_service = DummyEncryptionService()
    moved = _sealed_under_another_key(redis, store)

    assert store.get("never-stored") is None
    assert store.delete(moved) is True
    assert store._key(moved) not in redis.hashes


def test_redis_store_wraps_injected_client_in_portal_facade() -> None:
    redis = FakeRedis()
    store = RedisStore(redis_client=redis, project_id="prod", tenant_id="tenant-a")
    assert isinstance(store._r, PortalRedisClient)
    scoped = RedisStore(
        redis_client=store._r,
        project_id="prod",
        tenant_id="tenant-b",
        encryption_service=DummyEncryptionService(),
    )
    assert scoped._r is store._r


def test_list_decrypts_fetched_hashes_in_one_offload(monkeypatch) -> None:
    redis = FakeRedis()
    store = RedisStore(redis_client=redis, project_id="prod", tenant_id="tenant-a")
    store._encryption_service = DummyEncryptionService()

    now = datetime.now(timezone.utc)
    for index, name in enumerate(("one", "two", "three")):
        store.upsert(
            MemoryItem(
                id=f"mem-{name}",
                type="note",
                content=name,
                tags=["wm"],
                tenant_id="tenant-a",
                project_id="prod",
                conversation_id="conv-batch",
                created_at=now.replace(microsecond=index),
            )
        )

    hops: list[str] = []
    original = store._items_from_hash_rows

    def _spy(rows, *, types=None):
        hops.append("decrypt_batch")
        return original(rows, types=types)

    monkeypatch.setattr(store, "_items_from_hash_rows", _spy)

    loaded = store.by_conversation("conv-batch", limit=10)
    assert [item.content for item in loaded] == ["three", "two", "one"]
    assert hops == ["decrypt_batch"]

