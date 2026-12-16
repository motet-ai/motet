"""
Motet - S3 Artifact Object Transport

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    Thin object-storage transport used by S3ArtifactStore. The store keeps
    Redis indexes, envelope encryption, and ArtifactStoreProtocol. This module
    only puts, gets, ranges, deletes and lists object bytes (``list_keys``,
    for rebuilding a tenant's artifact listing from its sidecars). Live I/O uses obstore
    (``*_async`` via run_async_safe). Injected clients (unit-test fakes) use
    InjectedS3Transport and run_blocking_io. boto3 is not an object client;
    it is only used as the credential provider when Motet has no static keys.

Dependencies:
    - obstore: S3-compatible object client (AWS S3, SeaweedFS)
    - boto3: credential chain only (AWS_PROFILE / instance role)
    - motet.core.config: endpoint, credentials, SSE, path-style knobs
    - motet.core.artifacts.seat_credentials: a seat's lease-issued credentials
    - motet.core.utils.async_helpers: run_async_safe / run_blocking_io

Usage:
    from motet.core.artifacts.s3_transport import make_s3_transport

    transport = make_s3_transport(cfg, bucket=cfg.artifact_store_s3_bucket)
    transport.put("artifacts/demo.bin", b"bytes", content_type="video/mp4", sse="aws:kms")
    chunk = transport.get_range("artifacts/demo.bin", 0, 15)

Notes:
    - SSE (AES256 / aws:kms) applies only when the caller passes sse= on put.
      S3ArtifactStore does that for raw video objects and not for envelopes.
    - Obstore SSE is store-level, so the adapter keeps a plain store and a
      per-(algorithm, key) SSE store. Range end is inclusive, matching S3
      Range bytes=start-end; the adapter converts to exclusive end.
    - virtual_hosted_style_request is the inverse of force_path_style so AWS
      uses virtual-hosted URLs and SeaweedFS keeps path-style.
    - When Motet does not pass static access keys, obstore uses
      Boto3CredentialProvider so AWS_PROFILE and the EC2 instance role work.
      Static SeaweedFS keys stay on the store config.
    - A Firecracker seat whose wake set ``artifact_store_s3_credential_source``
      to ``seat_lease`` uses ``SeatLeaseCredentialProvider`` instead: its
      tenant's credentials from the API, fetched with the seat's vault lease.
    - Fakes without ``*_async`` fall back to the sync store methods.
"""

from __future__ import annotations

import importlib
from typing import Any, Dict, List, Optional, Protocol

from ..utils.async_helpers import run_async_safe, run_blocking_io


def is_not_found(exc: BaseException) -> bool:
    """True when ``exc`` says the object does not exist (obstore, botocore or a file store); False for an outage.

    A store answers None for a missing object and raises for anything else,
    so an S3 or sidecar outage is a visible failure, never "absent".
    """
    if isinstance(exc, FileNotFoundError):
        return True
    try:
        from obstore.exceptions import NotFoundError

        if isinstance(exc, NotFoundError):
            return True
    except ImportError:  # obstore is optional on images that use boto only
        pass
    try:
        from botocore.exceptions import ClientError
    except ImportError:
        return False
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code") or "")
        return code in ("NoSuchKey", "NotFound", "404")
    return False


class S3ObjectTransport(Protocol):
    """Put / get / ranged get / delete / list for one bucket."""

    def put(
        self,
        key: str,
        body: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: Optional[Dict[str, str]] = None,
        sse: Optional[str] = None,
        sse_kms_key_id: Optional[str] = None,
    ) -> None: ...

    def get(self, key: str) -> bytes: ...

    def get_range(self, key: str, start: int, end: int) -> bytes: ...

    def delete(self, key: str) -> None: ...

    def list_keys(self, prefix: str) -> List[str]: ...

    def list_objects(self, prefix: str) -> List[Dict[str, Any]]:
        """``{key, size, last_modified}`` (epoch seconds) for every object under ``prefix``."""
        ...


def make_s3_transport(
    cfg: Any,
    *,
    bucket: str,
    s3_client: Any = None,
) -> S3ObjectTransport:
    """
    Build a transport for ``bucket``.

    An injected ``s3_client`` wraps as :class:`InjectedS3Transport` (unit
    tests, fakes). Live I/O always uses obstore.
    """
    if s3_client is not None:
        return InjectedS3Transport(s3_client, bucket)
    return ObstoreS3Transport.from_config(cfg, bucket)


class InjectedS3Transport:
    """PutObject / GetObject / DeleteObject adapter for injected test fakes."""

    def __init__(self, client: Any, bucket: str) -> None:
        self.client = client
        self.bucket = bucket

    def put(
        self,
        key: str,
        body: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: Optional[Dict[str, str]] = None,
        sse: Optional[str] = None,
        sse_kms_key_id: Optional[str] = None,
    ) -> None:
        kwargs: Dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": key,
            "Body": body,
            "ContentType": content_type,
        }
        if metadata:
            kwargs["Metadata"] = dict(metadata)
        if sse:
            kwargs["ServerSideEncryption"] = sse
            if sse == "aws:kms" and sse_kms_key_id:
                kwargs["SSEKMSKeyId"] = sse_kms_key_id
        run_blocking_io(self.client.put_object, **kwargs)

    def get(self, key: str) -> bytes:
        return run_blocking_io(self._get_sync, key)

    def get_range(self, key: str, start: int, end: int) -> bytes:
        return run_blocking_io(self._get_range_sync, key, start, end)

    def delete(self, key: str) -> None:
        run_blocking_io(self.client.delete_object, Bucket=self.bucket, Key=key)

    def list_keys(self, prefix: str) -> List[str]:
        return run_blocking_io(self._list_sync, prefix)

    def list_objects(self, prefix: str) -> List[Dict[str, Any]]:
        return run_blocking_io(self._list_objects_sync, prefix)

    def _list_objects_sync(self, prefix: str) -> List[Dict[str, Any]]:
        found: List[Dict[str, Any]] = []
        kwargs: Dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix}
        while True:
            page = self.client.list_objects_v2(**kwargs)
            for item in page.get("Contents") or []:
                modified = item.get("LastModified")
                found.append({"key": str(item["Key"]), "size": int(item.get("Size") or 0),
                              "last_modified": modified.timestamp() if hasattr(modified, "timestamp") else 0.0})
            if not page.get("IsTruncated"):
                return found
            kwargs["ContinuationToken"] = page["NextContinuationToken"]

    def _list_sync(self, prefix: str) -> List[str]:
        keys: List[str] = []
        kwargs: Dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix}
        while True:
            page = self.client.list_objects_v2(**kwargs)
            keys.extend(str(item["Key"]) for item in page.get("Contents") or [])
            if not page.get("IsTruncated"):
                return keys
            kwargs["ContinuationToken"] = page["NextContinuationToken"]

    def _get_sync(self, key: str) -> bytes:
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        return response["Body"].read()

    def _get_range_sync(self, key: str, start: int, end: int) -> bytes:
        response = self.client.get_object(
            Bucket=self.bucket,
            Key=key,
            Range=f"bytes={start}-{end}",
        )
        return response["Body"].read()


def _obstore_base_kwargs(cfg: Any) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {}
    region = getattr(cfg, "artifact_store_s3_region", None)
    if region:
        kwargs["region"] = region
    endpoint = getattr(cfg, "artifact_store_s3_endpoint_url", None)
    if endpoint:
        kwargs["endpoint"] = endpoint
    access_key = getattr(cfg, "artifact_store_s3_access_key_id", None)
    secret_key = getattr(cfg, "artifact_store_s3_secret_access_key", None)
    session_token = getattr(cfg, "artifact_store_s3_session_token", None)
    if access_key:
        kwargs["access_key_id"] = access_key
    if secret_key:
        kwargs["secret_access_key"] = secret_key
    if session_token:
        kwargs["session_token"] = session_token
    force_path = bool(getattr(cfg, "artifact_store_s3_force_path_style", False))
    kwargs["virtual_hosted_style_request"] = not force_path
    if not bool(getattr(cfg, "artifact_store_s3_use_ssl", True)):
        kwargs["client_options"] = {"allow_http": True}
    return kwargs


def _obstore_attributes(
    content_type: str,
    metadata: Optional[Dict[str, str]],
) -> Dict[str, str]:
    attributes: Dict[str, str] = {"Content-Type": content_type}
    if metadata:
        for key, value in metadata.items():
            if key and value is not None:
                attributes[str(key)] = str(value)
    return attributes


def _obstore_credential_provider(cfg: Any) -> Any:
    """
    A seat with ``artifact_store_s3_credential_source=seat_lease`` asks the
    API for its tenant's credentials with its vault lease. Otherwise use
    boto3's chain (AWS_PROFILE, env keys, instance role) when Motet does
    not pass static artifact_store_s3_* keys. Obstore's native chain does not
    honor AWS_PROFILE and falls through to IMDS.
    """
    if getattr(cfg, "artifact_store_s3_credential_source", "default") == "seat_lease":
        from .seat_credentials import SeatLeaseCredentialProvider

        return SeatLeaseCredentialProvider()
    if getattr(cfg, "artifact_store_s3_access_key_id", None):
        return None
    try:
        boto3_session = importlib.import_module("boto3.session")
        auth_boto3 = importlib.import_module("obstore.auth.boto3")
    except ImportError:
        return None
    return auth_boto3.Boto3CredentialProvider(boto3_session.Session())


class ObstoreS3Transport:
    """obstore adapter. SSE uses a second store so envelopes stay unsse'd."""

    def __init__(
        self,
        bucket: str,
        base_kwargs: Dict[str, Any],
        store_factory: Any,
        credential_provider: Any = None,
    ) -> None:
        self.bucket = bucket
        self._base_kwargs = dict(base_kwargs)
        self._store_factory = store_factory
        self._credential_provider = credential_provider
        self._plain = self._make_store()
        self._sse_stores: Dict[tuple[str, str], Any] = {}

    @classmethod
    def from_config(cls, cfg: Any, bucket: str) -> "ObstoreS3Transport":
        try:
            store_mod = importlib.import_module("obstore.store")
        except ImportError as e:
            raise RuntimeError("obstore is required for the S3 artifact transport") from e
        return cls(
            bucket,
            _obstore_base_kwargs(cfg),
            store_mod.S3Store,
            credential_provider=_obstore_credential_provider(cfg),
        )

    def _make_store(self, **extra: Any) -> Any:
        kwargs = dict(self._base_kwargs)
        kwargs.update(extra)
        if self._credential_provider is not None:
            return self._store_factory(
                self.bucket,
                credential_provider=self._credential_provider,
                **kwargs,
            )
        return self._store_factory(self.bucket, **kwargs)

    def _store_for(self, sse: Optional[str], sse_kms_key_id: Optional[str]) -> Any:
        if not sse:
            return self._plain
        cache_key = (sse, str(sse_kms_key_id or ""))
        cached = self._sse_stores.get(cache_key)
        if cached is not None:
            return cached
        extra: Dict[str, Any] = {"server_side_encryption": sse}
        if sse in ("aws:kms", "aws:kms:dsse") and sse_kms_key_id:
            extra["sse_kms_key_id"] = sse_kms_key_id
        store = self._make_store(**extra)
        self._sse_stores[cache_key] = store
        return store

    def put(
        self,
        key: str,
        body: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: Optional[Dict[str, str]] = None,
        sse: Optional[str] = None,
        sse_kms_key_id: Optional[str] = None,
    ) -> None:
        store = self._store_for(sse, sse_kms_key_id)
        attrs = _obstore_attributes(content_type, metadata)
        put_async = getattr(store, "put_async", None)
        if put_async is not None:
            run_async_safe(put_async(key, body, attributes=attrs))
            return
        store.put(key, body, attributes=attrs)

    def get(self, key: str) -> bytes:
        get_async = getattr(self._plain, "get_async", None)
        if get_async is not None:
            return run_async_safe(self._aget(key))
        result = self._plain.get(key)
        return bytes(result.bytes())

    def get_range(self, key: str, start: int, end: int) -> bytes:
        # Motet / S3 Range is inclusive; obstore end is exclusive.
        get_range_async = getattr(self._plain, "get_range_async", None)
        if get_range_async is not None:
            return bytes(run_async_safe(get_range_async(key, start=start, end=end + 1)))
        data = self._plain.get_range(key, start=start, end=end + 1)
        return bytes(data)

    def delete(self, key: str) -> None:
        delete_async = getattr(self._plain, "delete_async", None)
        if delete_async is not None:
            run_async_safe(delete_async(key))
            return
        self._plain.delete(key)

    def list_keys(self, prefix: str) -> List[str]:
        # The listing pages through the bucket; a blocking call on a worker thread.
        return run_blocking_io(
            lambda: [str(obj["path"]) for batch in self._plain.list(prefix=prefix) for obj in batch]
        )

    def list_objects(self, prefix: str) -> List[Dict[str, Any]]:
        def _list() -> List[Dict[str, Any]]:
            found: List[Dict[str, Any]] = []
            for batch in self._plain.list(prefix=prefix):
                for obj in batch:
                    modified = obj.get("last_modified")
                    found.append({"key": str(obj["path"]), "size": int(obj.get("size") or 0),
                                  "last_modified": modified.timestamp() if hasattr(modified, "timestamp") else 0.0})
            return found

        return run_blocking_io(_list)

    async def _aget(self, key: str) -> bytes:
        result = await self._plain.get_async(key)
        buf = result.bytes_async()
        if hasattr(buf, "__await__"):
            buf = await buf
        return bytes(buf)
