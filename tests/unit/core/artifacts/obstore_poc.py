"""
Motet - Obstore S3 Driver Live POC Helper

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    Shared live checks for the obstore S3 artifact transport. Writes a short-lived
    prefix in the qa-motet artifact bucket, verifies SSE-KMS headers with a
    boto3 HeadObject, ranged get, cross-client read, and a full S3ArtifactStore
    put/get/get_range/delete using in-process Redis and encryption fakes.

Dependencies:
    - boto3: HeadObject SSE assertion and optional boto3 write for cross-read
    - motet.core.artifacts.s3_transport: ObstoreS3Transport
    - motet.core.artifacts.s3_artifact_store: end-to-end store path

Usage:
    from tests.unit.core.artifacts.obstore_poc import run_qa_obstore_poc
    print(run_qa_obstore_poc())
"""

from __future__ import annotations

import base64
import os
import uuid
from typing import Any, Dict, Optional

from motet.core.artifacts.s3_transport import ObstoreS3Transport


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

DEFAULT_BUCKET = "qa-ec2-artifacts-498735610895"
DEFAULT_REGION = "us-east-1"
DEFAULT_PREFIX = "artifacts/_obstore_poc"
DEFAULT_KMS_KEY = "alias/aws/s3"


class LivePocConfig:
    artifact_store_backend = "s3"
    artifact_store_encryption = True
    artifact_store_max_bytes = 25_000_000
    artifact_max_video_bytes = 536_870_912
    artifact_store_ttl_seconds = None
    artifact_store_s3_raw_video_payloads = True
    artifact_store_s3_sse = "aws:kms"
    artifact_store_s3_sse_kms_key_id = DEFAULT_KMS_KEY
    artifact_store_s3_bucket = DEFAULT_BUCKET
    artifact_store_s3_prefix = DEFAULT_PREFIX
    artifact_store_s3_region = DEFAULT_REGION
    artifact_store_s3_endpoint_url = None
    artifact_store_s3_access_key_id = None
    artifact_store_s3_secret_access_key = None
    artifact_store_s3_session_token = None
    artifact_store_s3_force_path_style = False
    artifact_store_s3_use_ssl = True


def _live_config(*, prefix: str, kms_key: str) -> LivePocConfig:
    cfg = LivePocConfig()
    cfg.artifact_store_s3_bucket = os.environ.get("MOTET_ARTIFACT_STORE_S3_BUCKET", DEFAULT_BUCKET)
    cfg.artifact_store_s3_region = os.environ.get("MOTET_ARTIFACT_STORE_S3_REGION", DEFAULT_REGION)
    cfg.artifact_store_s3_prefix = prefix
    cfg.artifact_store_s3_sse_kms_key_id = os.environ.get(
        "MOTET_ARTIFACT_STORE_S3_SSE_KMS_KEY_ID", kms_key
    )
    return cfg


def _boto3_s3_client(cfg: LivePocConfig) -> Any:
    """Live-check helper only. Product object I/O is obstore."""
    import boto3

    kwargs: Dict[str, Any] = {
        "service_name": "s3",
        "region_name": cfg.artifact_store_s3_region,
        "use_ssl": bool(cfg.artifact_store_s3_use_ssl),
    }
    if cfg.artifact_store_s3_endpoint_url:
        kwargs["endpoint_url"] = cfg.artifact_store_s3_endpoint_url
    if cfg.artifact_store_s3_access_key_id:
        kwargs["aws_access_key_id"] = cfg.artifact_store_s3_access_key_id
    if cfg.artifact_store_s3_secret_access_key:
        kwargs["aws_secret_access_key"] = cfg.artifact_store_s3_secret_access_key
    if cfg.artifact_store_s3_session_token:
        kwargs["aws_session_token"] = cfg.artifact_store_s3_session_token
    return boto3.client(**{k: v for k, v in kwargs.items() if v is not None})


def run_qa_obstore_poc(
    *,
    run_id: Optional[str] = None,
    kms_key: str = DEFAULT_KMS_KEY,
) -> Dict[str, Any]:
    """
    Exercise obstore against the qa-motet artifact bucket.

    Returns a report dict. Always attempts cleanup of keys written in this run.
    """
    from motet.core.artifacts.s3_artifact_store import S3ArtifactStore

    run_id = run_id or uuid.uuid4().hex[:12]
    prefix = f"{DEFAULT_PREFIX}/{run_id}"
    cfg = _live_config(prefix=prefix, kms_key=kms_key)
    bucket = cfg.artifact_store_s3_bucket
    raw_key = f"{prefix}/sse-kms.bin"
    envelope_key = f"{prefix}/envelope.json"
    boto_key = f"{prefix}/from-boto3.bin"
    payload = b"0123456789abcdefghij" * 64  # 1280 bytes, enough for a range
    report: Dict[str, Any] = {}
    keys = [raw_key, envelope_key, boto_key]

    obstore = ObstoreS3Transport.from_config(cfg, bucket)
    boto3_client = _boto3_s3_client(cfg)

    try:
        obstore.put(
            raw_key,
            payload,
            content_type="video/mp4",
            metadata={"artifact-id": run_id, "poc": "obstore"},
            sse="aws:kms",
            sse_kms_key_id=cfg.artifact_store_s3_sse_kms_key_id,
        )
        head = boto3_client.head_object(Bucket=bucket, Key=raw_key)
        sse_algorithm = head.get("ServerSideEncryption")
        sse_kms_key = head.get("SSEKMSKeyId") or ""
        ranged = obstore.get_range(raw_key, 10, 19)
        full = obstore.get(raw_key)
        boto3_read = boto3_client.get_object(Bucket=bucket, Key=raw_key)["Body"].read()

        boto3_client.put_object(
            Bucket=bucket,
            Key=boto_key,
            Body=payload,
            ContentType="application/octet-stream",
        )
        cross = obstore.get(boto_key)

        obstore.put(envelope_key, b'{"poc":true}', content_type="application/json")
        envelope_head = boto3_client.head_object(Bucket=bucket, Key=envelope_key)

        store = S3ArtifactStore(
            service_name="artifact_store_obstore_poc",
            redis_client=FakeRedis(),
            config=cfg,
            encryption_service=DummyEncryptionService(),
        )
        video_id = store.put(
            payload=payload,
            content_type="video/mp4",
            metadata={"filename": "poc.mp4"},
            kind="user_upload",
            tenant_id="poc-tenant",
            principal_id="poc-user",
            project_id="default",
        )
        json_id = store.put(
            payload={"hello": "obstore"},
            content_type="application/json",
            tenant_id="poc-tenant",
            principal_id="poc-user",
            project_id="default",
        )
        got_video = store.get(
            video_id, tenant_id="poc-tenant", principal_id="poc-user", project_id="default"
        )
        got_range = store.get_range(
            video_id, 0, 15, tenant_id="poc-tenant", principal_id="poc-user", project_id="default"
        )
        got_json = store.get(
            json_id, tenant_id="poc-tenant", principal_id="poc-user", project_id="default"
        )
        video_meta = store.get_metadata(
            video_id, tenant_id="poc-tenant", principal_id="poc-user", project_id="default"
        )
        store_object_key = None
        if video_meta is not None:
            # Recover the raw key from Redis so cleanup can delete store objects.
            redis_meta = store._load_metadata(video_id, "poc-tenant") or {}
            store_object_key = str(redis_meta.get("object_key") or "")
            if store_object_key:
                keys.append(store_object_key)
                keys.append(store._metadata_object_key(store_object_key))
        json_meta = store._load_metadata(json_id, "poc-tenant") or {}
        json_object_key = str(json_meta.get("object_key") or "")
        if json_object_key:
            keys.append(json_object_key)
            keys.append(store._metadata_object_key(json_object_key))
        store.delete(video_id, tenant_id="poc-tenant", principal_id="poc-user", project_id="default")
        store.delete(json_id, tenant_id="poc-tenant", principal_id="poc-user", project_id="default")

        report.update(
            {
                "bucket": bucket,
                "prefix": prefix,
                "sse_algorithm": sse_algorithm,
                "sse_kms_key_id": sse_kms_key,
                "envelope_sse_algorithm": envelope_head.get("ServerSideEncryption"),
                "range_ok": ranged == payload[10:20],
                "full_ok": full == payload,
                "boto3_read_ok": boto3_read == payload,
                "cross_read_ok": cross == payload,
                "store_roundtrip_ok": (
                    got_video == payload
                    and got_range == payload[0:16]
                    and got_json == {"hello": "obstore"}
                ),
                "store_video_id": video_id,
                "store_json_id": json_id,
            }
        )
        return report
    finally:
        for key in keys:
            try:
                boto3_client.delete_object(Bucket=bucket, Key=key)
            except Exception:
                try:
                    obstore.delete(key)
                except Exception:
                    pass
        if report:
            report["cleaned"] = True
