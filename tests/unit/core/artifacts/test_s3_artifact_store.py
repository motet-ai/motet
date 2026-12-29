"""
Motet - S3-Compatible Artifact Store Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Unit tests for the S3-compatible artifact store backend. These tests verify
    encrypted payload round-tripping, Redis-backed metadata indexes, portal
    Redis wrapping, envelope-only run_blocking_io, backend factory
    selection, the rebuild of a tenant's listing from its S3 sidecars, and
    chunk removal on delete, payload reads while the owner's Valkey sleeps, without requiring a live S3 or SeaweedFS
    service.

Dependencies:
    - pytest: test runner
    - unittest.mock: factory selection patching
    - motet.core.artifacts.s3_artifact_store: system under test

Usage:
    pytest tests/unit/core/artifacts/test_s3_artifact_store.py
"""

from __future__ import annotations

import base64
import io
import json
import time
from typing import Any, Dict

import pytest
from unittest.mock import patch


class FakeRedis:
    def __init__(self) -> None:
        self.hashes: Dict[str, Dict[str, str]] = {}
        self.ttls: Dict[str, int] = {}
        self.zsets: Dict[str, Dict[str, float]] = {}

    def hset(self, key: str, mapping: Dict[str, str]) -> None:
        self.hashes.setdefault(key, {}).update(mapping)

    def exists(self, key: str) -> int:
        return 1 if key in self.hashes or key in self.zsets else 0

    def hgetall(self, key: str) -> Dict[str, str]:
        return dict(self.hashes.get(key, {}))

    def expire(self, key: str, ttl_seconds: int) -> None:
        self.ttls[key] = int(ttl_seconds)

    def zadd(self, key: str, mapping: Dict[str, float]) -> None:
        zset = self.zsets.setdefault(key, {})
        for member, score in mapping.items():
            zset[str(member)] = float(score)

    def zrevrange(self, key: str, start: int, stop: int):
        zset = self.zsets.get(key, {})
        items = sorted(zset.items(), key=lambda item: item[1], reverse=True)
        members = [member for member, _ in items]
        return members[int(start) : int(stop) + 1]

    def zrem(self, key: str, member: str) -> None:
        self.zsets.get(key, {}).pop(str(member), None)

    def delete(self, key: str) -> int:
        existed = 1 if key in self.hashes else 0
        self.hashes.pop(key, None)
        self.ttls.pop(key, None)
        return existed


class FakeS3Client:
    def __init__(self) -> None:
        self.objects: Dict[tuple[str, str], bytes] = {}
        self.deleted: list[tuple[str, str]] = []
        self.put_kwargs: Dict[str, Dict[str, Any]] = {}
        self.get_calls: list[Dict[str, Any]] = []

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, **kwargs: Any) -> None:
        self.objects[(Bucket, Key)] = Body
        self.put_kwargs[Key] = dict(kwargs)

    def get_object(self, *, Bucket: str, Key: str, Range: str | None = None, **kwargs: Any) -> Dict[str, Any]:
        self.get_calls.append({"Key": Key, "Range": Range})
        if (Bucket, Key) not in self.objects:
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "The specified key does not exist."}}, "GetObject")
        data = self.objects[(Bucket, Key)]
        if Range:
            spec = Range.replace("bytes=", "")
            start_str, end_str = spec.split("-", 1)
            start, end = int(start_str), int(end_str)
            data = data[start : end + 1]
        return {"Body": io.BytesIO(data)}

    def delete_object(self, *, Bucket: str, Key: str) -> None:
        self.deleted.append((Bucket, Key))
        self.objects.pop((Bucket, Key), None)

    def list_objects_v2(self, *, Bucket: str, Prefix: str, ContinuationToken: str = "") -> Dict[str, Any]:
        # Two keys a page, so the transport's paging is exercised.
        keys = sorted(k for b, k in self.objects if b == Bucket and k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        page = keys[start:start + 2]
        more = start + 2 < len(keys)
        return {"Contents": [{"Key": k} for k in page], "IsTruncated": more,
                **({"NextContinuationToken": str(start + 2)} if more else {})}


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

    def derivation_key(self, tenant_id: str) -> tuple:
        """The key search keys derive from: version 1, the tenant key."""
        return 1, self.get_tenant_key(tenant_id)

class DummyS3Config:
    artifact_store_backend = "s3"
    artifact_store_encryption = True
    artifact_store_max_bytes = 25_000_000
    artifact_max_video_bytes = 536_870_912
    artifact_store_ttl_seconds = None
    artifact_store_s3_raw_video_payloads = True
    artifact_store_s3_sse = "aws:kms"
    artifact_store_s3_sse_kms_key_id = "kms-key-1"
    artifact_store_s3_bucket = "motet-artifacts"
    artifact_store_s3_prefix = "artifacts"
    artifact_store_s3_region = "us-east-1"
    artifact_store_s3_endpoint_url = "http://seaweedfs:8333"
    artifact_store_s3_access_key_id = "motet-dev"
    artifact_store_s3_secret_access_key = "motet-dev-secret"
    artifact_store_s3_session_token = None
    artifact_store_s3_force_path_style = True
    artifact_store_s3_use_ssl = False


def _make_store(redis: FakeRedis, s3: FakeS3Client):
    from motet.core.artifacts.s3_artifact_store import S3ArtifactStore

    return S3ArtifactStore(
        service_name="artifact_store_test",
        s3_client=s3,
        redis_client=redis,
        config=DummyS3Config(),
        encryption_service=DummyEncryptionService(),
    )


def test_s3_store_roundtrips_encrypted_bytes_payload() -> None:
    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)

    payload = b"\x00\x01artifact"
    artifact_id = store.put(
        payload=payload,
        content_type="application/octet-stream",
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    object_keys = {key for _, key in s3.objects}
    assert any(key.endswith(f"{artifact_id}.json") for key in object_keys)
    assert any(key.endswith(f"{artifact_id}.metadata.json") for key in object_keys)
    assert redis.hashes[f"tenant-a:meta:art:{artifact_id}"]["tenant_id"] == "tenant-a"
    assert redis.ttls == {}
    assert store.get(artifact_id, tenant_id="tenant-a", principal_id="principal-1", project_id="default") == payload


class SleepingRedis:
    """A tenant's Valkey that sleeps: every command is answered ``ASLEEP``."""

    def __getattr__(self, name: str) -> Any:
        def _asleep(*args: Any, **kwargs: Any) -> Any:
            raise ConnectionError("ASLEEP tenant 'tenant-a''s Valkey is asleep")

        return _asleep


@pytest.mark.parametrize("kind, content_type", [("tool_artifact", "application/gzip"), ("upload", "video/mp4")])
def test_a_payload_is_read_while_its_owners_valkey_sleeps(kind: str, content_type: str) -> None:
    """Sealed and raw payloads alike; an expired one, another person's and an absent one stay unread."""
    s3 = FakeS3Client()
    awake = _make_store(FakeRedis(), s3)
    owner = {"tenant_id": "tenant-a", "principal_id": "service:tenant-a"}
    kept = awake.put(payload=b"package", content_type=content_type, kind=kind, **owner)
    expired = awake.put(payload=b"old", content_type=content_type, kind=kind, ttl_seconds=60, **owner)
    asleep = _make_store(SleepingRedis(), s3)
    assert asleep.get(kept, **owner) == b"package"
    assert asleep.get_range(kept, 0, 3, **owner) == b"pack"
    assert asleep.get(kept, tenant_id="tenant-a", principal_id="someone-else") is None
    assert asleep.get("absent", **owner) is None
    with patch("motet.core.artifacts.s3_artifact_store.time.time", return_value=time.time() + 120):
        assert asleep.get(expired, **owner) is None
    # Changing it needs its Valkey: nothing is removed from S3 alone.
    assert asleep.delete(kept, **owner) is False
    assert awake.get(kept, **owner) == b"package"


def test_a_payload_read_still_raises_when_valkey_is_down() -> None:
    class Down(SleepingRedis):
        def __getattr__(self, name: str) -> Any:
            def _down(*args: Any, **kwargs: Any) -> Any:
                raise ConnectionError("Connection refused")

            return _down

    s3 = FakeS3Client()
    artifact_id = _make_store(FakeRedis(), s3).put(payload=b"x", content_type="text/plain", tenant_id="tenant-a",
                                                   principal_id="p")
    with pytest.raises(ConnectionError, match="refused"):
        _make_store(Down(), s3).get(artifact_id, tenant_id="tenant-a", principal_id="p")


def test_s3_store_applies_explicit_ttl_to_redis_metadata() -> None:
    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)

    artifact_id = store.put(
        payload="temporary",
        content_type="text/plain",
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
        ttl_seconds=123,
    )

    assert redis.ttls[f"tenant-a:meta:art:{artifact_id}"] == 123
    assert redis.hashes[f"tenant-a:meta:art:{artifact_id}"]["expires_at"]


def test_s3_store_list_uses_redis_source_index() -> None:
    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)

    from motet.core.artifacts.types import ArtifactKind

    derived_a = store.put(
        payload="a",
        content_type="text/plain",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="source-a",
        metadata={"conversation_id": "conv-1"},
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )
    store.put(
        payload="b",
        content_type="text/plain",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="source-b",
        metadata={"conversation_id": "conv-1"},
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    results = store.list(
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="source-a",
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    assert [item.id for item in results] == [derived_a]


def test_s3_store_delete_removes_object_and_metadata() -> None:
    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)

    artifact_id = store.put(payload="data", tenant_id="tenant-a", principal_id="principal-1", project_id="default")
    object_key = redis.hashes[f"tenant-a:meta:art:{artifact_id}"]["object_key"]
    metadata_object_key = redis.hashes[f"tenant-a:meta:art:{artifact_id}"]["metadata_object_key"]

    assert store.delete(artifact_id, tenant_id="tenant-a", principal_id="principal-1", project_id="default") is True
    assert ("motet-artifacts", object_key) in s3.deleted
    assert ("motet-artifacts", metadata_object_key) in s3.deleted
    assert f"tenant-a:meta:art:{artifact_id}" not in redis.hashes


def test_s3_store_recovers_metadata_from_sidecar_and_rehydrates_indexes() -> None:
    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)

    from motet.core.artifacts.types import ArtifactKind

    artifact_id = store.put(
        payload="data",
        content_type="text/plain",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="source-a",
        metadata={"conversation_id": "conv-1"},
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    redis.hashes.clear()
    redis.zsets.clear()

    meta = store.get_metadata(
        artifact_id,
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    assert meta is not None
    assert meta.id == artifact_id
    assert meta.source_artifact_id == "source-a"
    assert redis.hashes[f"tenant-a:meta:art:{artifact_id}"]["tenant_id"] == "tenant-a"
    assert artifact_id in redis.zsets["tenant-a:idx:art:tenant:tenant-a"]
    assert artifact_id in redis.zsets["tenant-a:idx:art:tenant:tenant-a:kind:derived_text"]
    assert artifact_id in redis.zsets["tenant-a:idx:art:tenant:tenant-a:source:source-a:kind:derived_text"]


def test_s3_store_recovers_raw_video_metadata_from_sidecar() -> None:
    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)

    payload = b"\x00\x01" * 64
    artifact_id = store.put(
        payload=payload,
        content_type="video/mp4",
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )
    object_key = redis.hashes[f"tenant-a:meta:art:{artifact_id}"]["object_key"]
    sidecar_key = redis.hashes[f"tenant-a:meta:art:{artifact_id}"]["metadata_object_key"]
    assert object_key.endswith(f"{artifact_id}.bin")
    assert sidecar_key.endswith(f"{artifact_id}.bin.metadata.json")
    assert ("motet-artifacts", sidecar_key) in s3.objects

    redis.hashes.clear()
    redis.zsets.clear()

    meta = store.get_metadata(
        artifact_id,
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    assert meta is not None
    assert meta.id == artifact_id
    assert meta.payload_format == "raw"
    assert redis.hashes[f"tenant-a:meta:art:{artifact_id}"]["object_key"] == object_key
    assert artifact_id in redis.zsets["tenant-a:idx:art:tenant:tenant-a"]
    assert store.get(artifact_id, tenant_id="tenant-a", principal_id="principal-1", project_id="default") == payload


def test_s3_store_video_payload_stored_raw_with_sse() -> None:
    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)

    payload = b"\x00\x01" * 64
    artifact_id = store.put(
        payload=payload,
        content_type="video/mp4",
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    object_key = redis.hashes[f"tenant-a:meta:art:{artifact_id}"]["object_key"]
    assert object_key.endswith(f"{artifact_id}.bin")
    assert redis.hashes[f"tenant-a:meta:art:{artifact_id}"]["payload_format"] == "raw"
    # Raw object body is the plaintext bytes (encryption via S3 SSE, not envelope)
    assert s3.objects[("motet-artifacts", object_key)] == payload
    assert s3.put_kwargs[object_key]["ServerSideEncryption"] == "aws:kms"
    assert s3.put_kwargs[object_key]["SSEKMSKeyId"] == "kms-key-1"
    assert s3.put_kwargs[object_key]["ContentType"] == "video/mp4"

    meta = store.get_metadata(artifact_id, tenant_id="tenant-a", principal_id="principal-1", project_id="default")
    assert meta is not None and meta.payload_format == "raw"
    assert store.get(artifact_id, tenant_id="tenant-a", principal_id="principal-1", project_id="default") == payload


def test_s3_store_raw_get_range_uses_native_ranged_get() -> None:
    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)

    payload = bytes(range(256))
    artifact_id = store.put(
        payload=payload,
        content_type="video/mp4",
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    s3.get_calls.clear()
    chunk = store.get_range(
        artifact_id,
        start=10,
        end=19,
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    assert chunk == payload[10:20]
    ranged = [call for call in s3.get_calls if call["Range"]]
    assert ranged and ranged[0]["Range"] == "bytes=10-19"
    # No full-object fetch happened for the payload key
    assert all(call["Range"] for call in s3.get_calls if call["Key"].endswith(".bin"))


def test_s3_store_raw_get_range_clamps_to_payload_size() -> None:
    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)

    payload = b"0123456789"
    artifact_id = store.put(
        payload=payload,
        content_type="video/mp4",
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    assert (
        store.get_range(artifact_id, start=8, end=500, tenant_id="tenant-a", principal_id="principal-1", project_id="default")
        == b"89"
    )
    assert (
        store.get_range(artifact_id, start=50, end=60, tenant_id="tenant-a", principal_id="principal-1", project_id="default")
        == b""
    )


def test_s3_store_raw_update_metadata_skips_wrapper_rewrite() -> None:
    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)

    artifact_id = store.put(
        payload=b"video-bytes",
        content_type="video/mp4",
        metadata={"filename": "clip.mp4"},
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )
    object_key = redis.hashes[f"tenant-a:meta:art:{artifact_id}"]["object_key"]
    body_before = s3.objects[("motet-artifacts", object_key)]

    updated = store.update_metadata(
        artifact_id,
        {"memo_asset_id": "asset-1"},
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    assert updated is not None
    assert updated.metadata["memo_asset_id"] == "asset-1"
    assert updated.metadata["filename"] == "clip.mp4"
    # Payload object untouched — raw format has no wrapper to rewrite
    assert s3.objects[("motet-artifacts", object_key)] == body_before


def test_s3_store_raw_update_metadata_refuses_unparseable_stored_metadata() -> None:
    """Stored metadata that does not parse raises; the patch never overwrites it."""
    from motet.core.security.record_errors import RecordUnreadable

    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)
    artifact_id = store.put(
        payload=b"video-bytes",
        content_type="video/mp4",
        metadata={"filename": "clip.mp4"},
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )
    meta_key = f"tenant-a:meta:art:{artifact_id}"
    redis.hashes[meta_key]["metadata"] = "{not json"

    with pytest.raises(RecordUnreadable):
        store.update_metadata(
            artifact_id,
            {"memo_asset_id": "asset-1"},
            tenant_id="tenant-a",
            principal_id="principal-1",
            project_id="default",
        )
    assert redis.hashes[meta_key]["metadata"] == "{not json"


def test_s3_store_raw_disabled_falls_back_to_envelope() -> None:
    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)
    store._cfg.artifact_store_s3_raw_video_payloads = False

    payload = b"video-bytes"
    artifact_id = store.put(
        payload=payload,
        content_type="video/mp4",
        tenant_id="tenant-a",
        principal_id="principal-1",
        project_id="default",
    )

    object_key = redis.hashes[f"tenant-a:meta:art:{artifact_id}"]["object_key"]
    assert object_key.endswith(f"{artifact_id}.json")
    assert redis.hashes[f"tenant-a:meta:art:{artifact_id}"]["payload_format"] == "envelope"
    assert store.get(artifact_id, tenant_id="tenant-a", principal_id="principal-1", project_id="default") == payload
    assert (
        store.get_range(artifact_id, start=0, end=4, tenant_id="tenant-a", principal_id="principal-1", project_id="default")
        == payload[:5]
    )


def test_s3_envelope_methods_use_run_blocking_io_for_encrypt_only() -> None:
    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)
    called: list[str] = []

    def _passthrough(fn: Any, *args: Any, **kwargs: Any) -> Any:
        called.append(getattr(fn, "__name__", ""))
        return fn(*args, **kwargs)

    with patch(
        "motet.core.artifacts.s3_artifact_store.run_blocking_io",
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

    assert called == ["prepare_put", "process_get_json", "process_get_json"]


def test_s3_raw_video_put_skips_store_encrypt_offload() -> None:
    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)
    called: list[str] = []

    def _passthrough(fn: Any, *args: Any, **kwargs: Any) -> Any:
        called.append(getattr(fn, "__name__", ""))
        return fn(*args, **kwargs)

    with patch(
        "motet.core.artifacts.s3_artifact_store.run_blocking_io",
        side_effect=_passthrough,
    ):
        artifact_id = store.put(
            payload=b"0123456789",
            content_type="video/mp4",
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
            == b"0123456789"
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
            == b"0123"
        )

    assert called == []


def test_s3_store_wraps_injected_redis_in_portal_facade() -> None:
    from motet.core.artifacts.s3_artifact_store import S3ArtifactStore
    from motet.core.distributed.redis_manager import PortalRedisClient

    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)
    assert isinstance(store._redis, PortalRedisClient)
    scoped = S3ArtifactStore(
        service_name="artifact_store_test",
        s3_client=s3,
        redis_client=store._redis,
        config=DummyS3Config(),
        encryption_service=DummyEncryptionService(),
    )
    assert scoped._redis is store._redis


def test_get_artifact_store_selects_s3_backend() -> None:
    from motet.core.artifacts import redis_artifact_store

    sentinel = object()
    redis_artifact_store._global_store = None
    try:
        with patch("motet.core.artifacts.redis_artifact_store.own_config", return_value=DummyS3Config()), patch(
            "motet.core.artifacts.s3_artifact_store.S3ArtifactStore", return_value=sentinel
        ):
            assert redis_artifact_store.get_artifact_store() is sentinel
    finally:
        redis_artifact_store._global_store = None


def test_s3_store_delete_drops_the_artifacts_chunks() -> None:
    redis = FakeRedis()
    store = _make_store(redis, FakeS3Client())
    artifact_id = store.put(payload="data", tenant_id="tenant-a", principal_id="principal-1", project_id="default")

    with patch("motet.core.rag.repository.drop_artifact_chunks") as dropped:
        assert store.delete(artifact_id, tenant_id="tenant-a", principal_id="principal-1", project_id="default")
    dropped.assert_called_once_with("tenant-a", artifact_id)


def test_s3_store_rebuilds_a_tenants_listing_from_its_sidecars() -> None:
    import time

    from motet.core.artifacts.types import ArtifactKind

    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)
    ids = [
        store.put(payload=f"doc {n}", kind=ArtifactKind.DERIVED_TEXT, source_artifact_id="src", tenant_id="tenant-a",
                  principal_id="p1", project_id="default")
        for n in range(3)
    ]
    other = store.put(payload="theirs", tenant_id="tenant-b", principal_id="p2", project_id="default")
    # One artifact past its expiry: its sidecar says so.
    expired_key = redis.hashes[f"tenant-a:meta:art:{ids[2]}"]["metadata_object_key"]
    stale = dict(redis.hashes[f"tenant-a:meta:art:{ids[2]}"], expires_at=str(time.time() - 10))
    s3.objects[("motet-artifacts", expired_key)] = json.dumps(stale).encode()
    kept = dict(redis.hashes[f"tenant-a:meta:art:{ids[1]}"])

    redis.hashes.clear()
    redis.zsets.clear()
    redis.hashes[f"tenant-a:meta:art:{ids[1]}"] = kept  # written again since the loss: left alone

    counts = store.rebuild_tenant_indexes("tenant-a")

    assert counts == {"sidecars": 3, "restored": 1, "present": 1, "expired": 1, "unreadable": 0}
    assert set(redis.zsets["tenant-a:idx:art:tenant:tenant-a"]) == {ids[0]}
    assert ids[0] in redis.zsets["tenant-a:idx:art:tenant:tenant-a:source:src:kind:derived_text"]
    assert f"tenant-b:meta:art:{other}" not in redis.hashes  # another tenant's prefix is not read
    listed = store.list(tenant_id="tenant-a", principal_id="p1", project_id="default")
    assert [m.id for m in listed] == [ids[0]]


def test_rebuild_artifact_indexes_is_none_off_s3() -> None:
    from motet.core.artifacts.s3_artifact_store import rebuild_artifact_indexes

    with patch("motet.core.artifacts.redis_artifact_store.get_artifact_store", return_value=object()):
        assert rebuild_artifact_indexes("tenant-a") is None


def test_s3_store_purges_only_the_tenants_prefix() -> None:
    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)
    for n in range(3):
        store.put(payload=f"doc {n}", tenant_id="tenant-a", principal_id="p1", project_id="default")
    store.put(payload="theirs", tenant_id="tenant-b", principal_id="p2", project_id="default")

    assert store.purge_tenant_objects("tenant-a") == 6  # three payloads and their sidecars
    assert [k for _b, k in s3.objects] and all("/tenant/tenant-b/" in k for _b, k in s3.objects)


def test_rebuild_queues_the_restored_artifacts_that_were_indexed() -> None:
    from motet.core.artifacts.s3_artifact_store import rebuild_artifact_indexes
    from motet.core.rag import reindex_queue
    from tests.fixtures.memory_redis import MemoryRedis

    redis = FakeRedis()
    store = _make_store(redis, FakeS3Client())
    store._cfg.artifact_rag_enabled = True
    indexed = store.put(payload="doc", metadata={"prep_state_by_strategy": {"text": "prep_complete"}},
                        tenant_id="tenant-a", principal_id="p1", project_id="default")
    store.put(payload="never indexed", tenant_id="tenant-a", principal_id="p1", project_id="default")
    redis.hashes.clear()
    redis.zsets.clear()
    queue = MemoryRedis()

    with patch("motet.core.artifacts.redis_artifact_store.get_artifact_store", return_value=store), \
            patch("motet.core.artifacts.s3_artifact_store.get_sync_redis_client", return_value=queue):
        counts = rebuild_artifact_indexes("tenant-a")

    assert counts["restored"] == 2 and counts["reindex_queued"] == 1
    assert list(queue.hgetall(reindex_queue.queue_key("tenant-a"))) == [indexed]


def test_a_missing_object_is_absent_but_an_s3_outage_raises() -> None:
    """Not found answers None; any other S3 failure (outage, auth) is raised, never read as absent."""
    from botocore.exceptions import ClientError

    redis = FakeRedis()
    s3 = FakeS3Client()
    store = _make_store(redis, s3)
    missing = ClientError({"Error": {"Code": "NoSuchKey", "Message": "no"}}, "GetObject")

    def _get_missing(**kwargs):
        raise missing

    s3.get_object = _get_missing  # type: ignore[method-assign]
    assert store._read_metadata_sidecar("acme/artifacts/x.meta.json") is None

    def _get_down(**kwargs):
        raise ConnectionError("s3 unreachable")

    s3.get_object = _get_down  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        store._read_metadata_sidecar("acme/artifacts/x.meta.json")


def test_is_not_found_knows_each_transport() -> None:
    from botocore.exceptions import ClientError
    from obstore.exceptions import NotFoundError

    from motet.core.artifacts.s3_transport import is_not_found

    assert is_not_found(FileNotFoundError("x")) is True
    assert is_not_found(ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")) is True
    assert is_not_found(ClientError({"Error": {"Code": "404"}}, "HeadObject")) is True
    assert is_not_found(ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")) is False
    assert is_not_found(NotFoundError("x")) is True
    assert is_not_found(ConnectionError("down")) is False


@pytest.mark.parametrize("stored", ["{not json", "[1, 2]"], ids=["not-json", "not-an-object"])
def test_s3_store_metadata_that_does_not_parse_raises_and_the_listing_skips_only_it(stored: str) -> None:
    """Never ``{}`` in its place: get_metadata raises, list leaves that one out (warned) and keeps its index entry."""
    from structlog.testing import capture_logs

    from motet.core.security.record_errors import RecordUnreadable

    redis = FakeRedis()
    store = _make_store(redis, FakeS3Client())
    scope = {"tenant_id": "tenant-a", "principal_id": "principal-1", "project_id": "default"}
    good = store.put(payload="a", content_type="text/plain", metadata={"conversation_id": "conv-1"}, **scope)
    bad = store.put(payload="b", content_type="text/plain", metadata={"conversation_id": "conv-1"}, **scope)
    redis.hashes[f"tenant-a:meta:art:{bad}"]["metadata"] = stored

    with pytest.raises(RecordUnreadable):
        store.get_metadata(bad, **scope)
    assert store.get_metadata(good, **scope).metadata == {"conversation_id": "conv-1"}

    with capture_logs() as logs:
        listed = store.list(**scope)
    assert [item.id for item in listed] == [good]
    skipped = [e for e in logs if e["event"] == "s3_artifact_store_list_entry_unreadable"]
    assert skipped and skipped[0]["artifact_id"] == bad and skipped[0]["log_level"] == "warning"
    assert any(bad in members for members in redis.zsets.values())
