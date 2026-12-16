"""
Motet - S3 Artifact Transport Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-04

Description:
    Unit tests for the obstore object transport and injected-fake adapter
    used by S3ArtifactStore. These tests use in-memory fakes and do not
    call AWS.
    They also check injected-fake hops go through run_blocking_io and
    obstore ``*_async`` goes through run_async_safe.

Dependencies:
    - pytest: test runner
    - motet.core.artifacts.s3_transport: system under test

Usage:
    pytest tests/unit/core/artifacts/test_s3_transport.py
"""

from __future__ import annotations

import asyncio
import io
from typing import Any, Dict, Optional
from unittest.mock import patch

from motet.core.artifacts.s3_transport import (
    InjectedS3Transport,
    ObstoreS3Transport,
    _obstore_base_kwargs,
    _obstore_credential_provider,
    make_s3_transport,
)


class FakeS3Client:
    def __init__(self) -> None:
        self.objects: Dict[tuple[str, str], bytes] = {}
        self.put_kwargs: Dict[str, Dict[str, Any]] = {}
        self.get_calls: list[Dict[str, Any]] = []
        self.deleted: list[str] = []

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, **kwargs: Any) -> None:
        self.objects[(Bucket, Key)] = Body
        self.put_kwargs[Key] = dict(kwargs)

    def get_object(self, *, Bucket: str, Key: str, Range: str | None = None, **kwargs: Any) -> Dict[str, Any]:
        self.get_calls.append({"Key": Key, "Range": Range})
        data = self.objects[(Bucket, Key)]
        if Range:
            spec = Range.replace("bytes=", "")
            start_str, end_str = spec.split("-", 1)
            start, end = int(start_str), int(end_str)
            data = data[start : end + 1]
        return {"Body": io.BytesIO(data)}

    def delete_object(self, *, Bucket: str, Key: str) -> None:
        self.deleted.append(Key)
        self.objects.pop((Bucket, Key), None)


class FakeObstoreResult:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def bytes(self) -> bytes:
        return self._data

    def bytes_async(self) -> bytes:
        return self._data


class FakeObstoreStore:
    def __init__(self, bucket: str, **kwargs: Any) -> None:
        self.bucket = bucket
        self.kwargs = dict(kwargs)
        self.objects: Dict[str, bytes] = {}
        self.put_attributes: Dict[str, Dict[str, str]] = {}

    def put(self, key: str, body: bytes, *, attributes: Optional[Dict[str, str]] = None) -> None:
        self.objects[key] = body
        self.put_attributes[key] = dict(attributes or {})

    def get(self, key: str) -> FakeObstoreResult:
        return FakeObstoreResult(self.objects[key])

    def get_range(self, key: str, *, start: int, end: int | None = None) -> bytes:
        data = self.objects[key]
        return data[start:end]

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)

    def list(self, prefix: str = "") -> Any:
        # obstore yields batches of object metadata dicts.
        keys = sorted(k for k in self.objects if k.startswith(prefix))
        return iter([[{"path": k} for k in keys[:2]], [{"path": k} for k in keys[2:]]])


class AsyncFakeObstoreStore(FakeObstoreStore):
    def __init__(self, bucket: str, **kwargs: Any) -> None:
        super().__init__(bucket, **kwargs)
        self.async_calls: list[str] = []

    async def put_async(self, key: str, body: bytes, *, attributes: Optional[Dict[str, str]] = None) -> None:
        self.async_calls.append("put_async")
        self.put(key, body, attributes=attributes)

    async def get_async(self, key: str) -> FakeObstoreResult:
        self.async_calls.append("get_async")
        return self.get(key)

    async def get_range_async(self, key: str, *, start: int, end: int | None = None) -> bytes:
        self.async_calls.append("get_range_async")
        return self.get_range(key, start=start, end=end)

    async def delete_async(self, key: str) -> None:
        self.async_calls.append("delete_async")
        self.delete(key)


class DummyCfg:
    artifact_store_s3_region = "us-east-1"
    artifact_store_s3_endpoint_url = None
    artifact_store_s3_access_key_id = None
    artifact_store_s3_secret_access_key = None
    artifact_store_s3_session_token = None
    artifact_store_s3_force_path_style = False
    artifact_store_s3_use_ssl = True


def test_injected_client_uses_injected_transport() -> None:
    cfg = DummyCfg()
    fake = FakeS3Client()
    transport = make_s3_transport(cfg, bucket="motet-artifacts", s3_client=fake)
    assert isinstance(transport, InjectedS3Transport)
    transport.put("k.bin", b"abc", content_type="video/mp4", sse="aws:kms", sse_kms_key_id="kms-1")
    assert fake.objects[("motet-artifacts", "k.bin")] == b"abc"
    assert fake.put_kwargs["k.bin"]["ServerSideEncryption"] == "aws:kms"
    assert fake.put_kwargs["k.bin"]["SSEKMSKeyId"] == "kms-1"
    assert transport.get_range("k.bin", 1, 2) == b"bc"
    assert fake.get_calls[-1]["Range"] == "bytes=1-2"


def test_injected_transport_roundtrip_and_delete() -> None:
    fake = FakeS3Client()
    transport = InjectedS3Transport(fake, "bucket")
    transport.put("a.json", b'{"x":1}', content_type="application/json", metadata={"artifact-id": "1"})
    assert transport.get("a.json") == b'{"x":1}'
    transport.delete("a.json")
    assert fake.deleted == ["a.json"]


def test_obstore_transport_uses_separate_sse_store() -> None:
    created: list[FakeObstoreStore] = []

    def factory(bucket: str, **kwargs: Any) -> FakeObstoreStore:
        store = FakeObstoreStore(bucket, **kwargs)
        created.append(store)
        return store

    transport = ObstoreS3Transport(
        "qa-bucket",
        {"region": "us-east-1", "virtual_hosted_style_request": True},
        factory,
    )
    transport.put("env.json", b"envelope", content_type="application/json")
    transport.put(
        "raw.bin",
        b"0123456789",
        content_type="video/mp4",
        metadata={"artifact-id": "vid"},
        sse="aws:kms",
        sse_kms_key_id="alias/aws/s3",
    )

    assert len(created) == 2
    plain, sse = created
    assert "server_side_encryption" not in plain.kwargs
    assert sse.kwargs["server_side_encryption"] == "aws:kms"
    assert sse.kwargs["sse_kms_key_id"] == "alias/aws/s3"
    assert plain.objects["env.json"] == b"envelope"
    assert sse.objects["raw.bin"] == b"0123456789"
    assert sse.put_attributes["raw.bin"]["Content-Type"] == "video/mp4"
    assert sse.put_attributes["raw.bin"]["artifact-id"] == "vid"

    # Reads go through the plain store; copy the raw object so range works.
    plain.objects["raw.bin"] = b"0123456789"
    assert transport.get("env.json") == b"envelope"
    assert transport.get_range("raw.bin", 2, 5) == b"2345"


def test_obstore_from_config_maps_path_style_and_http() -> None:
    class SeaweedCfg:
        artifact_store_s3_region = "us-east-1"
        artifact_store_s3_endpoint_url = "http://seaweedfs:8333"
        artifact_store_s3_access_key_id = "motet-dev"
        artifact_store_s3_secret_access_key = "motet-dev-secret"
        artifact_store_s3_session_token = None
        artifact_store_s3_force_path_style = True
        artifact_store_s3_use_ssl = False

    created: list[FakeObstoreStore] = []

    def factory(bucket: str, **kwargs: Any) -> FakeObstoreStore:
        store = FakeObstoreStore(bucket, **kwargs)
        created.append(store)
        return store

    transport = ObstoreS3Transport(
        "motet-artifacts",
        _obstore_base_kwargs(SeaweedCfg()),
        factory,
    )
    assert created[0].kwargs["endpoint"] == "http://seaweedfs:8333"
    assert created[0].kwargs["virtual_hosted_style_request"] is False
    assert created[0].kwargs["client_options"] == {"allow_http": True}
    assert created[0].kwargs["access_key_id"] == "motet-dev"
    assert transport.bucket == "motet-artifacts"
    assert _obstore_credential_provider(SeaweedCfg()) is None


def test_obstore_uses_boto3_credential_provider_without_static_keys() -> None:
    created: list[FakeObstoreStore] = []

    def factory(bucket: str, **kwargs: Any) -> FakeObstoreStore:
        store = FakeObstoreStore(bucket, **kwargs)
        created.append(store)
        return store

    provider = object()
    ObstoreS3Transport(
        "qa-bucket",
        {"region": "us-east-1"},
        factory,
        credential_provider=provider,
    )
    assert created[0].kwargs["credential_provider"] is provider


def test_injected_transport_uses_run_blocking_io() -> None:
    fake = FakeS3Client()
    transport = InjectedS3Transport(fake, "bucket")
    called: list[str] = []

    def _passthrough(fn: Any, *args: Any, **kwargs: Any) -> Any:
        called.append(getattr(fn, "__name__", ""))
        return fn(*args, **kwargs)

    with patch("motet.core.artifacts.s3_transport.run_blocking_io", side_effect=_passthrough):
        transport.put("a.bin", b"abc", content_type="application/octet-stream")
        assert transport.get("a.bin") == b"abc"
        assert transport.get_range("a.bin", 0, 1) == b"ab"
        transport.delete("a.bin")

    assert called == ["put_object", "_get_sync", "_get_range_sync", "delete_object"]


def test_obstore_transport_uses_run_async_safe_when_async_exists() -> None:
    created: list[AsyncFakeObstoreStore] = []

    def factory(bucket: str, **kwargs: Any) -> AsyncFakeObstoreStore:
        store = AsyncFakeObstoreStore(bucket, **kwargs)
        created.append(store)
        return store

    transport = ObstoreS3Transport(
        "qa-bucket",
        {"region": "us-east-1"},
        factory,
    )
    hops: list[str] = []

    def _passthrough(coro: Any) -> Any:
        hops.append(type(coro).__name__)
        return asyncio.run(coro)

    with patch("motet.core.artifacts.s3_transport.run_async_safe", side_effect=_passthrough):
        transport.put("env.json", b"envelope", content_type="application/json")
        assert transport.get("env.json") == b"envelope"
        assert transport.get_range("env.json", 0, 2) == b"env"
        transport.delete("env.json")

    assert hops == ["coroutine", "coroutine", "coroutine", "coroutine"]
    assert created[0].async_calls == ["put_async", "get_async", "get_range_async", "delete_async"]


def test_both_transports_list_a_prefix_across_pages() -> None:
    fake = FakeS3Client()
    injected = InjectedS3Transport(fake, "bucket")
    obstore_like = ObstoreS3Transport("bucket", {}, FakeObstoreStore)
    for transport in (injected, obstore_like):
        for key in ("t/a/1.json", "t/a/1.metadata.json", "t/a/2.json", "t/b/9.json"):
            transport.put(key, b"x")
    def _list_objects_v2(*, Bucket: str, Prefix: str, ContinuationToken: str = "") -> Dict[str, Any]:
        keys = sorted(k for b, k in fake.objects if b == Bucket and k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        more = start + 2 < len(keys)
        return {"Contents": [{"Key": k} for k in keys[start:start + 2]], "IsTruncated": more,
                **({"NextContinuationToken": str(start + 2)} if more else {})}
    fake.list_objects_v2 = _list_objects_v2  # type: ignore[attr-defined]

    expected = ["t/a/1.json", "t/a/1.metadata.json", "t/a/2.json"]
    assert sorted(injected.list_keys("t/a/")) == expected
    assert sorted(obstore_like.list_keys("t/a/")) == expected
