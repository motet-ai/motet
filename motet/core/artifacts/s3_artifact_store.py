"""
Motet - S3-Compatible Artifact Store

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Implements the ArtifactStoreProtocol using S3-compatible object storage
    for encrypted artifact payloads and Redis/Valkey for lightweight metadata
    indexes. This keeps large payload bytes out of Redis while preserving the
    existing list and derived-artifact lookup behavior used by
    artifact flows. Object I/O is portal-safe in the transport (obstore
    ``*_async``). Redis indexes use the portal facade. Envelope
    encrypt/decrypt CPU uses run_blocking_io only.

Dependencies:
    - motet.core.artifacts.s3_transport: obstore object I/O
    - motet.core.distributed.redis_manager: Portal Redis facade for indexes
    - motet.core.security.encrypted_payload_store: Envelope encryption logic
    - motet.core.config: Backend configuration and retention policy
    - motet.core.utils.async_helpers: run_blocking_io for envelope CPU

Usage:
    Configure MOTET_ARTIFACT_STORE_BACKEND=s3 and set
    MOTET_ARTIFACT_STORE_S3_BUCKET plus optional endpoint credentials for
    S3-compatible deployments (SeaweedFS locally, AWS S3 on EC2).

Notes:
    - A put publishes ``core.artifact_created`` (ids and metadata, never the
      content) on the tenant's event channel.
    - Listing indexes follow ``motet.core.artifacts.indexes``: a listing
      reads the narrowest set its filters name (one person's files in a
      project, a project's kind, a conversation's, a source's derived). The
      sets never expire; only an artifact's metadata hash carries its TTL,
      and a listing drops the id of an artifact that is gone (no metadata
      and no live sidecar) from the set it reads.
    - Payload encryption remains application-level envelope encryption so the
      same ciphertext format works across AWS S3 and SeaweedFS.
    - Exception: streamable media (`video/*`) is stored as a raw,
      range-addressable object (`payload_format=raw`) so HTTP Range maps to
      native ranged GetObject; encryption at rest for these objects is S3 SSE
      (artifact_store_s3_sse / artifact_store_s3_sse_kms_key_id).
    - Metadata sidecar objects let a read restore one artifact's Valkey
      metadata and indexes that Valkey evicted while the tenant's other keys
      (and its rebuild marker) stand: the metadata hash carries the
      artifact's TTL, so ElastiCache's default ``volatile-lru`` (local
      compose: ``allkeys-lru``) may evict it alone. Recovery probes the
      envelope sidecar (``{id}.metadata.json``) then the raw-video sidecar
      (``{id}.bin.metadata.json``), and restores only a live artifact.
    - While a tenant's Valkey sleeps, a payload read (``get``, ``get_range``)
      on another's behalf takes the metadata from the sidecar and wakes no
      one; metadata, listings, updates and deletes raise the ``ASLEEP`` answer.
    - When Valkey lost a tenant's data, ``rebuild_tenant_indexes`` lists the
      tenant's prefix, reads every sidecar (16 at a time) and writes back the
      metadata and listing indexes of each live artifact Valkey has none of;
      the platform's ingest calls it through ``rebuild_artifact_indexes``
      before a tenant's change-log rebuild, and queues the restored
      artifacts that had been indexed for reindexing. ``purge_tenant_objects``
      deletes everything under a deleted tenant's prefix.
    - A delete removes the payload, its sidecar, the metadata, the index
      entries and the chunks indexed from the artifact.
    - A payload that is there but does not decrypt (wrong key or AAD, a
      malformed envelope) raises ``RecordUnreadable`` from ``get``,
      ``get_metadata``,
      ``get_range`` and ``update_metadata``; ``None`` means the artifact is
      absent or out of the caller's scope. Stored ``metadata`` that is not a
      JSON object raises ``RecordUnreadable`` from ``get_metadata`` too;
      ``list`` leaves that one artifact out of its page with a warning.
    - Store methods are not wrapped as a whole. Envelope prepare_put /
      process_get_json use run_blocking_io; object waits and Redis stay off
      the default to_thread pool.
    - A missing object or sidecar answers None (``s3_transport.is_not_found``);
      any other S3 failure (outage, auth) is logged and raised, so an outage
      never reads as "absent".
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple, Union, cast

import structlog

from .indexes import index_suffixes, read_index_page, read_suffix, shared_suffix
from .protocol import ArtifactStoreProtocol
from .s3_transport import S3ObjectTransport, is_not_found, make_s3_transport
from .types import PROJECT_SHARE_KEY, ArtifactKind, ArtifactMetadata, without_reserved_metadata
from ..config import Config, own_config
from ..distributed.redis_manager import PortalRedisClient, get_portal_redis_client, get_sync_redis_client
from ..distributed.tenant_keys import tenant_key
from ..security.encrypted_payload_store import IsolationContext, _EncryptedPayloadLogic
from ..security.encryption_contexts import EncryptionContext
from ..security.envelope_helper import parse_sealed_json
from ..security.record_errors import RecordUnreadable, decrypt_failures, unreadable_record
from ..utils.async_helpers import run_blocking_io
from ..utils.redis_decode import normalize_redis_mapping

logger = structlog.get_logger(__name__)

# Sidecars a rebuild reads at once (each is one GET, 10 to 50 ms on S3).
SIDECAR_READERS = 16


def _metadata_bag(mapping: Dict[str, Any]) -> Dict[str, Any]:
    """An artifact's metadata mapping's ``metadata`` field as a dict ({} when absent or unreadable)."""
    raw = mapping.get("metadata")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw else {}
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _conversation_of(mapping: Dict[str, Any]) -> Optional[str]:
    """The conversation an artifact's metadata mapping names, if any."""
    return str(_metadata_bag(mapping).get("conversation_id") or "") or None


def _portal_artifact_redis(redis_client: Any, service_name: str) -> Any:
    """Wrap an injected sync client in the portal facade; reuse if already wrapped."""
    if isinstance(redis_client, PortalRedisClient):
        return redis_client
    return get_portal_redis_client(service_name, sync_client=redis_client)


class S3ArtifactStore(ArtifactStoreProtocol):
    """
    S3-compatible artifact store with Redis-backed metadata indexes.

    Object storage carries encrypted payload wrappers. Redis stores only routing,
    integrity, and list-index metadata so existing callers can continue using
    ArtifactStoreProtocol.list().
    """

    def __init__(
        self,
        service_name: str = "artifact_store",
        *,
        s3_client: Any = None,
        redis_client: Any = None,
        config: Optional[Config] = None,
        encryption_service: Any = None,
    ) -> None:
        self.service_name = service_name
        self._cfg = config or own_config()
        self._bucket = str(getattr(self._cfg, "artifact_store_s3_bucket", "") or "")
        if not self._bucket:
            raise ValueError("artifact_store_s3_bucket is required when artifact_store_backend=s3")

        raw_prefix = str(getattr(self._cfg, "artifact_store_s3_prefix", "artifacts") or "artifacts")
        self._prefix = raw_prefix.strip("/")
        self._meta_prefix = "meta:art:"
        self._index_prefix = "idx:art:"
        self._transport: S3ObjectTransport = make_s3_transport(
            self._cfg, bucket=self._bucket, s3_client=s3_client
        )
        self._redis = _portal_artifact_redis(
            redis_client or get_sync_redis_client(service_name),
            service_name,
        )

        if encryption_service is None:
            from ..security.encryption_service import get_encryption_service

            encryption_service = get_encryption_service()
        self._encryption = _EncryptedPayloadLogic(encryption_service)

    @staticmethod
    def _announce(artifact_id: str, kind: str, content_type: str, size_bytes: int, source_artifact_id: Optional[str],
                  metadata: Optional[Dict[str, Any]], tenant_id: Optional[str], principal_id: Optional[str],
                  project_id: Optional[str]) -> None:
        """``core.artifact_created`` for the artifact just put (never fails the put)."""
        from motet.core.workers.core_events import announce_artifact_created

        announce_artifact_created(
            artifact_id, kind=kind, content_type=content_type, size_bytes=size_bytes,
            source_artifact_id=source_artifact_id, metadata=metadata, tenant_id=tenant_id,
            principal_id=principal_id, project_id=project_id,
        )

    def put(
        self,
        payload: Union[Dict[str, Any], str, bytes],
        content_type: str = "application/json",
        metadata: Optional[Dict[str, Any]] = None,
        ttl_seconds: Optional[int] = None,
        kind: Union[ArtifactKind, str] = ArtifactKind.UNKNOWN,
        source_artifact_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> str:
        metadata = without_reserved_metadata(metadata)
        try:
            if not bool(getattr(self._cfg, "artifact_store_encryption", True)):
                raise ValueError("artifact_store_encryption is disabled; refusing plaintext artifact storage")
            if not tenant_id:
                raise ValueError("tenant_id is required for encrypted artifact storage")

            artifact_id = str(uuid.uuid4())
            kind_str = kind.value if isinstance(kind, ArtifactKind) else str(kind)
            raw_bytes = self._payload_bytes(payload)
            payload_bytes = len(raw_bytes)
            max_bytes = self._max_payload_bytes(content_type)
            if payload_bytes > max_bytes:
                raise ValueError(f"artifact payload too large: {payload_bytes} bytes > {max_bytes}")

            checksum_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            created_at = time.time()
            effective_ttl = int(ttl_seconds) if ttl_seconds and ttl_seconds > 0 else None
            expires_at = created_at + effective_ttl if effective_ttl is not None else None

            if self._is_raw_eligible(content_type) and isinstance(payload, (bytes, bytearray)):
                # ADR-0118: streamable media is stored as a raw, range-addressable
                # object (encryption via S3 SSE) so HTTP Range maps to native
                # ranged GetObject without full-payload decryption.
                object_key = self._raw_object_key(tenant_id, artifact_id)
                self._put_object(
                    object_key,
                    bytes(raw_bytes),
                    content_type=content_type,
                    metadata={
                        "artifact-id": artifact_id,
                        "tenant-id": tenant_id,
                        "kind": kind_str,
                        "checksum-sha256": checksum_sha256,
                    },
                    apply_sse=True,
                )
                metadata_mapping = self._metadata_mapping(
                    artifact_id=artifact_id,
                    object_key=object_key,
                    kind=kind_str,
                    content_type=content_type,
                    payload_bytes=payload_bytes,
                    checksum_sha256=checksum_sha256,
                    created_at=created_at,
                    expires_at=expires_at,
                    source_artifact_id=source_artifact_id,
                    metadata=metadata or {},
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    project_id=project_id,
                    payload_format="raw",
                )
                self._store_metadata_sidecar(metadata_mapping)
                self._store_metadata_mapping(metadata_mapping, ttl_seconds=effective_ttl)
                self._announce(artifact_id, kind_str, content_type, payload_bytes, source_artifact_id, metadata,
                               tenant_id, principal_id, project_id)
                return artifact_id

            object_key = self._object_key(tenant_id, artifact_id)
            wrapper_payload: Any = payload
            payload_is_base64 = False
            if isinstance(payload, bytes):
                wrapper_payload = base64.b64encode(payload).decode("ascii")
                payload_is_base64 = True

            wrapper = {
                "id": artifact_id,
                "payload": wrapper_payload,
                "payload_is_base64": payload_is_base64,
                "content_type": content_type,
                "bytes": payload_bytes,
                "checksum_sha256": checksum_sha256,
                "created_at": created_at,
                "expires_at": expires_at,
                "kind": kind_str,
                "source_artifact_id": source_artifact_id,
                "metadata": metadata or {},
                "tenant_id": tenant_id,
                "principal_id": principal_id,
                "project_id": project_id,
            }

            isolation = IsolationContext(
                tenant_id=tenant_id,
                principal_id=principal_id,
                project_id=project_id,
            )
            encrypted_mapping, _ = run_blocking_io(
                self._encryption.prepare_put,
                key=object_key,
                payload=json.dumps(wrapper, ensure_ascii=False, separators=(",", ":"), default=str).encode(
                    "utf-8", errors="ignore"
                ),
                isolation=isolation,
                context=EncryptionContext.TOOL_ARTIFACT.value,
                plaintext_fields={
                    "id": artifact_id,
                    "content_type": content_type,
                    "bytes": payload_bytes,
                    "checksum_sha256": checksum_sha256,
                    "created_at": created_at,
                    "kind": kind_str,
                    "source_artifact_id": source_artifact_id,
                },
            )

            self._put_object(
                object_key,
                json.dumps(encrypted_mapping, separators=(",", ":"), default=str).encode("utf-8"),
                content_type="application/json",
                metadata={
                    "artifact-id": artifact_id,
                    "tenant-id": tenant_id,
                    "kind": kind_str,
                    "checksum-sha256": checksum_sha256,
                },
            )
            metadata_mapping = self._metadata_mapping(
                artifact_id=artifact_id,
                object_key=object_key,
                kind=kind_str,
                content_type=content_type,
                payload_bytes=payload_bytes,
                checksum_sha256=checksum_sha256,
                created_at=created_at,
                expires_at=expires_at,
                source_artifact_id=source_artifact_id,
                metadata=metadata or {},
                tenant_id=tenant_id,
                principal_id=principal_id,
                project_id=project_id,
            )
            self._store_metadata_sidecar(metadata_mapping)
            self._store_metadata_mapping(metadata_mapping, ttl_seconds=effective_ttl)
            self._announce(artifact_id, kind_str, content_type, payload_bytes, source_artifact_id, metadata,
                           tenant_id, principal_id, project_id)
            return artifact_id
        except Exception as e:
            logger.error("s3_artifact_store_put_failed", error=str(e), error_type=type(e).__name__)
            raise

    def get(
        self,
        artifact_id: str,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Optional[Any]:
        try:
            raw_meta = self._raw_format_metadata(artifact_id, tenant_id, principal_id, project_id)
            if raw_meta is not None:
                object_key = str(raw_meta.get("object_key") or "")
                if not object_key:
                    return None
                return self._transport.get(object_key)

            wrapper = self._get_wrapper(artifact_id, tenant_id, principal_id, project_id)
            if not wrapper:
                return None
            payload_value = wrapper.get("payload")
            if wrapper.get("payload_is_base64") is True and isinstance(payload_value, str):
                return base64.b64decode(payload_value)
            return payload_value
        except RecordUnreadable:
            raise
        except Exception as e:
            if is_not_found(e):
                return None
            logger.error("s3_artifact_store_get_failed", artifact_id=artifact_id, error=str(e),
                         error_type=type(e).__name__, exc_info=True)
            raise

    def get_range(
        self,
        artifact_id: str,
        start: int,
        end: int,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Optional[bytes]:
        try:
            if start < 0 or end < start:
                return b""

            raw_meta = self._raw_format_metadata(artifact_id, tenant_id, principal_id, project_id)
            if raw_meta is not None:
                object_key = str(raw_meta.get("object_key") or "")
                if not object_key:
                    return None
                total = int(float(raw_meta.get("bytes") or 0))
                if total and start >= total:
                    return b""
                if total:
                    end = min(end, total - 1)
                # Native ranged GetObject — no full-object fetch (ADR-0118).
                return self._transport.get_range(object_key, start, end)

            payload = self.get(
                artifact_id,
                tenant_id=tenant_id,
                principal_id=principal_id,
                project_id=project_id,
            )
            if payload is None:
                return None
            from .range_utils import artifact_payload_to_bytes, slice_payload_bytes

            data = artifact_payload_to_bytes(payload)
            if start >= len(data):
                return b""
            end = min(end, len(data) - 1)
            return slice_payload_bytes(data, start, end)
        except RecordUnreadable:
            raise
        except Exception as e:
            if is_not_found(e):
                return None
            logger.error("s3_artifact_store_get_range_failed", artifact_id=artifact_id, error=str(e),
                         error_type=type(e).__name__, exc_info=True)
            raise

    def get_metadata(
        self,
        artifact_id: str,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Optional[ArtifactMetadata]:
        try:
            meta = self._load_or_recover_metadata(artifact_id, tenant_id, principal_id, project_id)
            if not meta:
                return None
            if not self._metadata_matches_context(meta, tenant_id, principal_id, project_id):
                return None
            return self._metadata_to_model(meta)
        except RecordUnreadable:
            raise
        except Exception as e:
            if is_not_found(e):
                return None
            logger.error("s3_artifact_store_get_metadata_failed", artifact_id=artifact_id, error=str(e),
                         error_type=type(e).__name__, exc_info=True)
            raise

    def update_metadata(
        self,
        artifact_id: str,
        metadata_patch: Dict[str, Any],
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Optional[ArtifactMetadata]:
        """Merge metadata_patch into Redis/S3 metadata and the encrypted wrapper (reserved keys dropped)."""
        if not isinstance(metadata_patch, dict):
            raise ValueError("metadata_patch must be a dict")
        return self._merge_metadata(artifact_id, without_reserved_metadata(metadata_patch), (),
                                    tenant_id, principal_id, project_id)

    def set_project_share(
        self,
        artifact_id: str,
        share: Optional[Dict[str, Any]],
        *,
        tenant_id: str,
        project_id: str,
    ) -> Optional[ArtifactMetadata]:
        """Write or clear the file's ``project_share`` mark at tenant and project scope (the metadata write keeps
        the project's shared set in step)."""
        patch: Dict[str, Any] = {PROJECT_SHARE_KEY: share} if share else {}
        removes = () if share else (PROJECT_SHARE_KEY,)
        return self._merge_metadata(artifact_id, patch, removes, tenant_id, None, project_id)

    def list_shared(
        self,
        *,
        tenant_id: str,
        project_id: str,
        limit: int = 200,
        offset: int = 0,
    ) -> List[ArtifactMetadata]:
        """The project's shared files, newest first, from its shared set."""
        from .project_files import share_of

        def _load(aid: str) -> Optional[ArtifactMetadata]:
            meta = self.get_metadata(aid, tenant_id, None, project_id)
            return meta if share_of(meta) is not None else None

        return read_index_page(
            self._redis, self._index_key(tenant_id, shared_suffix(project_id)), offset=offset, limit=limit,
            load=_load, gone=lambda aid: self._load_or_recover_metadata(aid, tenant_id, None, None) is None)

    def _merge_metadata(
        self,
        artifact_id: str,
        metadata_patch: Dict[str, Any],
        removes: Tuple[str, ...],
        tenant_id: Optional[str],
        principal_id: Optional[str],
        project_id: Optional[str],
    ) -> Optional[ArtifactMetadata]:
        try:
            meta = self._load_or_recover_metadata(artifact_id, tenant_id, principal_id, project_id)
            if not meta or not self._metadata_matches_context(meta, tenant_id, principal_id, project_id):
                return None

            if str(meta["payload_format"]) == "raw":
                # Raw payloads (ADR-0118) keep metadata only in Redis + sidecar;
                # there is no encrypted wrapper to rewrite. Stored metadata that
                # does not parse is never replaced by the patch alone.
                try:
                    md = json.loads(str(meta.get("metadata") or "{}"))
                except ValueError as exc:
                    raise unreadable_record("artifact_metadata", artifact_id, tenant_id, exc) from exc
                if not isinstance(md, dict):
                    raise unreadable_record(
                        "artifact_metadata", artifact_id, tenant_id,
                        TypeError(f"stored metadata is {type(md).__name__}, not an object"),
                    )
                md.update(metadata_patch)
                for key in removes:
                    md.pop(key, None)
                meta["metadata"] = json.dumps(md, ensure_ascii=False, separators=(",", ":"), default=str)
                ttl_seconds = self._remaining_ttl_seconds(meta)
                if ttl_seconds is None:
                    return None
                self._store_metadata_sidecar({str(k): str(v) for k, v in meta.items()})
                self._store_metadata_mapping({str(k): str(v) for k, v in meta.items()}, ttl_seconds=ttl_seconds)
                return self._metadata_to_model(meta)

            wrapper = self._get_wrapper(artifact_id, tenant_id, principal_id, project_id)
            if not wrapper:
                return None

            md = wrapper.get("metadata")
            if md is None:
                md = {}
            elif not isinstance(md, dict):
                raise unreadable_record(
                    "artifact_metadata", artifact_id, tenant_id,
                    TypeError(f"stored metadata is {type(md).__name__}, not an object"),
                )
            md.update(metadata_patch)
            for key in removes:
                md.pop(key, None)
            wrapper["metadata"] = md
            meta["metadata"] = json.dumps(md, ensure_ascii=False, separators=(",", ":"), default=str)

            object_key = str(meta["object_key"])
            isolation = IsolationContext(
                tenant_id=str(meta.get("tenant_id") or tenant_id or ""),
                principal_id=str(meta.get("principal_id") or principal_id or "") or None,
                project_id=str(meta.get("project_id") or project_id or "") or None,
            )
            encrypted_mapping, _ = run_blocking_io(
                self._encryption.prepare_put,
                key=object_key,
                payload=json.dumps(wrapper, ensure_ascii=False, separators=(",", ":"), default=str).encode(
                    "utf-8", errors="ignore"
                ),
                isolation=isolation,
                context=EncryptionContext.TOOL_ARTIFACT.value,
                plaintext_fields={
                    "id": wrapper.get("id"),
                    "content_type": wrapper.get("content_type"),
                    "bytes": wrapper.get("bytes"),
                    "checksum_sha256": wrapper.get("checksum_sha256"),
                    "created_at": wrapper.get("created_at"),
                    "kind": wrapper.get("kind"),
                    "source_artifact_id": wrapper.get("source_artifact_id"),
                },
            )
            self._put_object(
                object_key,
                json.dumps(encrypted_mapping, separators=(",", ":"), default=str).encode("utf-8"),
                content_type="application/json",
                metadata={
                    "artifact-id": artifact_id,
                    "tenant-id": str(meta.get("tenant_id") or ""),
                    "kind": str(meta.get("kind") or ""),
                    "checksum-sha256": str(meta.get("checksum_sha256") or ""),
                },
            )

            ttl_seconds = self._remaining_ttl_seconds(meta)
            if ttl_seconds is None:
                return None
            self._store_metadata_sidecar({str(k): str(v) for k, v in meta.items()})
            self._store_metadata_mapping({str(k): str(v) for k, v in meta.items()}, ttl_seconds=ttl_seconds)
            return self._metadata_to_model(meta)
        except RecordUnreadable:
            raise
        except Exception as e:
            logger.error("s3_artifact_store_update_metadata_failed", artifact_id=artifact_id, error=str(e), exc_info=True)
            return None

    def list(
        self,
        kind: Optional[Union[ArtifactKind, str]] = None,
        conversation_id: Optional[str] = None,
        source_artifact_id: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> List[ArtifactMetadata]:
        try:
            if not tenant_id:
                return []
            idx_key = self._index_key(tenant_id, read_suffix(
                kind=kind, source_artifact_id=source_artifact_id, conversation_id=conversation_id,
                principal_id=principal_id, project_id=project_id))

            def _load(aid: str) -> Optional[ArtifactMetadata]:
                try:
                    meta = self.get_metadata(aid, tenant_id, principal_id, project_id)
                except RecordUnreadable as exc:
                    # One artifact whose metadata does not read is left out of the
                    # page (logged), so it cannot hide every other artifact.
                    logger.warning("s3_artifact_store_list_entry_unreadable", artifact_id=aid,
                                   tenant_id=tenant_id, reason=exc.reason)
                    return None
                if not meta:
                    return None
                if conversation_id and meta.metadata.get("conversation_id") != conversation_id:
                    return None
                if source_artifact_id and meta.source_artifact_id != source_artifact_id:
                    return None
                return meta

            # Gone: no metadata in Valkey and no live sidecar on S3 (an S3 outage raises, never "gone").
            results = read_index_page(
                self._redis, idx_key, offset=offset, limit=limit, load=_load,
                gone=lambda aid: self._load_or_recover_metadata(aid, tenant_id, None, None) is None)
            return results
        except Exception as e:
            logger.error("s3_artifact_store_list_failed", error=str(e))
            return []

    def delete(
        self,
        artifact_id: str,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> bool:
        try:
            meta = self._load_or_recover_metadata(artifact_id, tenant_id, principal_id, project_id)
            if not meta or not self._metadata_matches_context(meta, tenant_id, principal_id, project_id):
                return False
            object_key = str(meta.get("object_key") or "")
            if object_key:
                self._transport.delete(object_key)
                self._transport.delete(self._metadata_object_key(object_key))
            stored_tenant = str(meta.get("tenant_id") or tenant_id or "")
            if stored_tenant:
                self._redis.delete(self._meta_key(artifact_id, stored_tenant))
            self._cleanup_indexes(artifact_id, meta)
            if stored_tenant:
                from ..rag.repository import drop_artifact_chunks

                drop_artifact_chunks(stored_tenant, artifact_id)
            return True
        except Exception as e:
            logger.error("s3_artifact_store_delete_failed", artifact_id=artifact_id, error=str(e))
            return False

    def rebuild_tenant_indexes(self, tenant_id: str, *, workers: int = SIDECAR_READERS,
                               restored: Optional[List[Dict[str, Any]]] = None) -> Dict[str, int]:
        """Write back the metadata and listing indexes of ``tenant_id``'s live artifacts from their S3 sidecars.

        An artifact whose metadata Valkey holds is left alone, an expired one
        is skipped. Sidecars are read ``workers`` at a time and applied
        oldest first, each into every listing set it belongs to.
        ``restored`` collects the sidecars of the artifacts written back.
        """
        from ..workers.concurrency_primitives import WorkerExecutor

        prefix = f"{self._prefix}/tenant/{str(tenant_id).strip('/')}/"
        sidecars = [key for key in self._transport.list_keys(prefix) if key.endswith(".metadata.json")]
        with WorkerExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self._read_metadata_sidecar, key) for key in sidecars]
            metas = [future.result() for future in futures]
        counts = {"sidecars": len(sidecars), "restored": 0, "present": 0, "expired": 0, "unreadable": 0}
        live: List[tuple] = []
        for meta in metas:
            if not meta or meta.get("tenant_id") != tenant_id or not meta.get("id"):
                counts["unreadable"] += 1
                continue
            ttl_seconds = self._remaining_ttl_seconds(meta)
            if ttl_seconds is None:
                counts["expired"] += 1
                continue
            live.append((meta, ttl_seconds))
        live.sort(key=lambda pair: float(pair[0].get("created_at") or 0.0))
        for meta, ttl_seconds in live:
            if self._redis.exists(self._meta_key(str(meta["id"]), tenant_id)):
                counts["present"] += 1
                continue
            self._store_metadata_mapping({str(k): str(v) for k, v in meta.items()}, ttl_seconds=ttl_seconds)
            counts["restored"] += 1
            if restored is not None:
                restored.append(meta)
        logger.info("artifact_indexes_rebuilt", tenant_id=tenant_id, **counts)
        return counts

    def purge_tenant_objects(self, tenant_id: str, *, workers: int = SIDECAR_READERS) -> int:
        """Delete every object under ``tenant_id``'s prefix (payloads, sidecars, raw video); how many."""
        from ..workers.concurrency_primitives import WorkerExecutor

        tenant_part = str(tenant_id or "").strip("/")
        if not tenant_part:
            raise ValueError("a tenant id is required to purge its artifacts")
        keys = self._transport.list_keys(f"{self._prefix}/tenant/{tenant_part}/")
        with WorkerExecutor(max_workers=workers) as pool:
            for future in [pool.submit(self._transport.delete, key) for key in keys]:
                future.result()
        logger.warning("artifact_objects_purged", tenant_id=tenant_id, objects=len(keys))
        return len(keys)

    def _put_object(
        self,
        key: str,
        body: bytes,
        *,
        content_type: str,
        metadata: Optional[Dict[str, str]] = None,
        apply_sse: bool = False,
    ) -> None:
        sse_kwargs = self._sse_put_kwargs() if apply_sse else {}
        self._transport.put(
            key,
            body,
            content_type=content_type,
            metadata=metadata,
            sse=sse_kwargs.get("ServerSideEncryption"),
            sse_kms_key_id=sse_kwargs.get("SSEKMSKeyId"),
        )

    def _object_key(self, tenant_id: str, artifact_id: str) -> str:
        tenant_part = str(tenant_id).strip("/") or "unknown-tenant"
        return f"{self._prefix}/tenant/{tenant_part}/{artifact_id}.json"

    def _raw_object_key(self, tenant_id: str, artifact_id: str) -> str:
        tenant_part = str(tenant_id).strip("/") or "unknown-tenant"
        return f"{self._prefix}/tenant/{tenant_part}/{artifact_id}.bin"

    def _is_raw_eligible(self, content_type: str) -> bool:
        if not bool(getattr(self._cfg, "artifact_store_s3_raw_video_payloads", True)):
            return False
        return str(content_type or "").startswith("video/")

    def _sse_put_kwargs(self) -> Dict[str, Any]:
        sse = str(getattr(self._cfg, "artifact_store_s3_sse", "") or "").strip()
        if not sse:
            return {}
        kwargs: Dict[str, Any] = {"ServerSideEncryption": sse}
        kms_key_id = str(getattr(self._cfg, "artifact_store_s3_sse_kms_key_id", "") or "").strip()
        if sse == "aws:kms" and kms_key_id:
            kwargs["SSEKMSKeyId"] = kms_key_id
        return kwargs

    def _raw_format_metadata(
        self,
        artifact_id: str,
        tenant_id: Optional[str],
        principal_id: Optional[str],
        project_id: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """Return the metadata mapping when the artifact uses raw payload format, else None."""

        meta = self._metadata_for_payload(artifact_id, tenant_id, principal_id, project_id)
        if not meta or not self._metadata_matches_context(meta, tenant_id, principal_id, project_id):
            return None
        if str(meta["payload_format"]) != "raw":
            return None
        return meta

    def _metadata_object_key(self, object_key: str) -> str:
        if object_key.endswith(".json"):
            return f"{object_key[:-5]}.metadata.json"
        return f"{object_key}.metadata.json"

    def _logical_meta_key(self, artifact_id: str) -> str:
        return f"{self._meta_prefix}{artifact_id}"

    def _meta_key(self, artifact_id: str, tenant_id: str) -> str:
        """``{tenant}:meta:art:{id}``; every artifact is a tenant's."""
        return tenant_key(tenant_id, self._logical_meta_key(artifact_id))

    def _index_logical(self, tenant_id: str, suffix: str = "") -> str:
        return f"{self._index_prefix}tenant:{tenant_id}{suffix}"

    def _index_key(self, tenant_id: str, suffix: str = "") -> str:
        return tenant_key(tenant_id, self._index_logical(tenant_id, suffix))


    def _payload_bytes(self, payload: Union[Dict[str, Any], str, bytes]) -> bytes:
        if isinstance(payload, bytes):
            return payload
        if isinstance(payload, str):
            return payload.encode("utf-8", errors="ignore")
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8", errors="ignore")

    def _metadata_mapping(
        self,
        *,
        artifact_id: str,
        object_key: str,
        kind: str,
        content_type: str,
        payload_bytes: int,
        checksum_sha256: str,
        created_at: float,
        expires_at: Optional[float],
        source_artifact_id: Optional[str],
        metadata: Dict[str, Any],
        tenant_id: str,
        principal_id: Optional[str],
        project_id: Optional[str],
        payload_format: str = "envelope",
    ) -> Dict[str, str]:
        return {
            "id": artifact_id,
            "object_key": object_key,
            "metadata_object_key": self._metadata_object_key(object_key),
            "payload_format": payload_format,
            "kind": kind,
            "content_type": content_type,
            "bytes": str(payload_bytes),
            "checksum_sha256": checksum_sha256,
            "created_at": str(created_at),
            "expires_at": "" if expires_at is None else str(expires_at),
            "source_artifact_id": source_artifact_id or "",
            "metadata": json.dumps(metadata, ensure_ascii=False, separators=(",", ":"), default=str),
            "tenant_id": tenant_id,
            "principal_id": principal_id or "",
            "project_id": project_id or "",
        }

    def _store_metadata_sidecar(self, mapping: Dict[str, str]) -> None:
        metadata_object_key = str(mapping.get("metadata_object_key") or "")
        if not metadata_object_key:
            raise ValueError("metadata object key is required")
        self._put_object(
            metadata_object_key,
            json.dumps(mapping, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"),
            content_type="application/json",
            metadata={
                "artifact-id": str(mapping.get("id") or ""),
                "tenant-id": str(mapping.get("tenant_id") or ""),
                "kind": str(mapping.get("kind") or ""),
            },
        )

    def _store_metadata_mapping(self, mapping: Dict[str, str], *, ttl_seconds: Optional[int]) -> None:
        artifact_id = str(mapping["id"])
        tenant_id = str(mapping["tenant_id"])
        kind = str(mapping["kind"])
        created_at = float(mapping.get("created_at") or 0.0)
        source_artifact_id = str(mapping.get("source_artifact_id") or "") or None

        meta_key = self._meta_key(artifact_id, tenant_id)
        self._redis.hset(meta_key, mapping=mapping)
        if ttl_seconds and ttl_seconds > 0:
            self._redis.expire(meta_key, int(ttl_seconds))

        # Listing indexes (motet.core.artifacts.indexes); they never expire, only the metadata hash does.
        for suffix in index_suffixes(kind=kind, source_artifact_id=source_artifact_id,
                                     conversation_id=_conversation_of(mapping),
                                     principal_id=str(mapping.get("principal_id") or "") or None,
                                     project_id=str(mapping.get("project_id") or "") or None):
            self._redis.zadd(self._index_key(tenant_id, suffix), {artifact_id: created_at})
        # The project's shared set follows the mark, so a share, an unshare and a rebuild all keep it right.
        project_id = str(mapping.get("project_id") or "")
        if project_id:
            shared_key = self._index_key(tenant_id, shared_suffix(project_id))
            if _metadata_bag(mapping).get(PROJECT_SHARE_KEY):
                self._redis.zadd(shared_key, {artifact_id: created_at})
            else:
                self._redis.zrem(shared_key, artifact_id)

    def _load_metadata(
        self, artifact_id: str, tenant_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        if not tenant_id:
            return None
        raw = cast(Any, self._redis.hgetall(self._meta_key(artifact_id, tenant_id))) or {}
        if not raw:
            return None
        return normalize_redis_mapping(raw)

    def _load_or_recover_metadata(
        self,
        artifact_id: str,
        tenant_id: Optional[str],
        principal_id: Optional[str],
        project_id: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        meta = self._load_metadata(artifact_id, tenant_id)
        if meta:
            return meta

        sidecar_meta = self._load_metadata_sidecar(artifact_id, tenant_id)
        if not sidecar_meta:
            return None
        if not self._metadata_matches_context(sidecar_meta, tenant_id, principal_id, project_id):
            return None

        ttl_seconds = self._remaining_ttl_seconds(sidecar_meta)
        if ttl_seconds is None:
            return None
        self._store_metadata_mapping({str(k): str(v) for k, v in sidecar_meta.items()}, ttl_seconds=ttl_seconds)
        return sidecar_meta

    def _metadata_for_payload(
        self,
        artifact_id: str,
        tenant_id: Optional[str],
        principal_id: Optional[str],
        project_id: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """The metadata a payload read needs: from the sidecar, writing nothing back, while the tenant's Valkey sleeps.

        Reading one artifact by its id on another tenant's behalf (an install
        fetching a publisher's package) does not wake its owner. A sidecar is
        written before Valkey and deleted with the payload, so it is current.
        """
        from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

        try:
            return self._load_or_recover_metadata(artifact_id, tenant_id, principal_id, project_id)
        except Exception as exc:
            if not is_asleep_error(exc):
                raise
        meta = self._load_metadata_sidecar(artifact_id, tenant_id)
        return meta if meta and self._remaining_ttl_seconds(meta) is not None else None

    def _load_metadata_sidecar(self, artifact_id: str, tenant_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not tenant_id:
            return None
        for object_key in (
            self._object_key(tenant_id, artifact_id),
            self._raw_object_key(tenant_id, artifact_id),
        ):
            meta = self._read_metadata_sidecar(self._metadata_object_key(object_key))
            if meta is not None:
                return meta
        return None

    def _read_metadata_sidecar(self, metadata_object_key: str) -> Optional[Dict[str, Any]]:
        """The sidecar's fields, None when there is no sidecar; an S3 outage raises (it is not "absent")."""
        try:
            body = self._transport.get(metadata_object_key)
        except Exception as e:
            if is_not_found(e):
                return None
            logger.error("s3_artifact_store_sidecar_read_failed", object_key=metadata_object_key, error=str(e),
                         error_type=type(e).__name__, exc_info=True)
            raise
        try:
            data = json.loads(body.decode("utf-8", errors="ignore"))
        except ValueError as e:
            logger.error("s3_artifact_store_sidecar_unreadable", object_key=metadata_object_key, error=str(e))
            return None
        if not isinstance(data, dict):
            return None
        return {str(k): v for k, v in data.items()}

    def _remaining_ttl_seconds(self, meta: Dict[str, Any]) -> Optional[int]:
        expires_raw = meta.get("expires_at")
        if not expires_raw:
            return 0
        try:
            remaining = int(float(expires_raw) - time.time())
        except (TypeError, ValueError):
            return None
        if remaining <= 0:
            return None
        return remaining

    def _metadata_matches_context(
        self,
        meta: Dict[str, Any],
        tenant_id: Optional[str],
        principal_id: Optional[str],
        project_id: Optional[str],
    ) -> bool:
        if tenant_id and meta.get("tenant_id") != tenant_id:
            return False
        if principal_id and meta.get("principal_id") not in (principal_id, None, ""):
            return False
        if project_id and meta.get("project_id") not in (project_id, None, ""):
            return False
        return True

    def _metadata_to_model(self, meta: Dict[str, Any]) -> ArtifactMetadata:
        """The stored metadata mapping as a model; ``RecordUnreadable`` when its ``metadata`` is not a JSON object.

        Never ``{}`` in its place: the artifact would lose its conversation,
        prep hints and owner fields without a trace.
        """
        try:
            kind = ArtifactKind(str(meta.get("kind") or ArtifactKind.UNKNOWN.value))
        except ValueError:
            kind = ArtifactKind.UNKNOWN
        expires_raw = meta.get("expires_at")
        metadata_raw = meta.get("metadata") or "{}"
        artifact_id = str(meta.get("id") or "")
        try:
            metadata = json.loads(metadata_raw)
        except (ValueError, TypeError) as exc:
            raise unreadable_record("artifact_metadata", artifact_id, str(meta.get("tenant_id") or ""), exc) from exc
        if not isinstance(metadata, dict):
            raise unreadable_record(
                "artifact_metadata", artifact_id, str(meta.get("tenant_id") or ""),
                TypeError(f"stored metadata is {type(metadata).__name__}, not an object"),
            )
        return ArtifactMetadata(
            id=str(meta.get("id") or ""),
            kind=kind,
            content_type=str(meta.get("content_type") or "application/octet-stream"),
            payload_format=str(meta["payload_format"]),
            bytes=int(float(meta.get("bytes") or 0)),
            checksum_sha256=str(meta.get("checksum_sha256") or ""),
            created_at=float(meta.get("created_at") or 0.0),
            expires_at=float(expires_raw) if expires_raw else None,
            source_artifact_id=str(meta.get("source_artifact_id") or "") or None,
            tenant_id=str(meta.get("tenant_id") or "") or None,
            principal_id=str(meta.get("principal_id") or "") or None,
            project_id=str(meta.get("project_id") or "") or None,
            metadata=metadata,
        )

    def _max_payload_bytes(self, content_type: str) -> int:
        if str(content_type or "").startswith("video/"):
            return int(getattr(self._cfg, "artifact_max_video_bytes", 536_870_912) or 536_870_912)
        return int(getattr(self._cfg, "artifact_store_max_bytes", 25_000_000) or 25_000_000)

    def _get_wrapper(
        self,
        artifact_id: str,
        tenant_id: Optional[str],
        principal_id: Optional[str],
        project_id: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        if not bool(getattr(self._cfg, "artifact_store_encryption", True)):
            raise ValueError("artifact_store_encryption is disabled; refusing plaintext artifact reads")
        if not tenant_id:
            raise ValueError("tenant_id is required for encrypted artifact retrieval")

        meta = self._metadata_for_payload(artifact_id, tenant_id, principal_id, project_id)
        if not meta or not self._metadata_matches_context(meta, tenant_id, principal_id, project_id):
            return None
        object_key = str(meta["object_key"])
        body = self._transport.get(object_key)
        try:
            encrypted_mapping = parse_sealed_json(body)
            if not isinstance(encrypted_mapping, dict):
                raise ValueError("artifact object is not a sealed mapping")
        except decrypt_failures() as exc:
            # The object is there: a body that is not a sealed mapping is never "not found".
            raise unreadable_record("artifact", object_key, tenant_id, exc) from exc
        # A payload that does not open (or is not UTF-8 JSON) raises RecordUnreadable from here.
        return run_blocking_io(
            self._encryption.process_get_json,
            key=object_key,
            data=encrypted_mapping,
            isolation=IsolationContext(tenant_id=tenant_id, principal_id=principal_id, project_id=project_id),
            context=EncryptionContext.TOOL_ARTIFACT.value,
        )

    def _cleanup_indexes(self, artifact_id: str, meta: Dict[str, Any]) -> None:
        """Take a deleted artifact out of every set its metadata put it in."""
        tenant_id = str(meta.get("tenant_id") or "")
        if not tenant_id:
            return
        for suffix in index_suffixes(kind=meta.get("kind"), source_artifact_id=meta.get("source_artifact_id"),
                                     conversation_id=_conversation_of(meta),
                                     principal_id=str(meta.get("principal_id") or "") or None,
                                     project_id=str(meta.get("project_id") or "") or None):
            self._redis.zrem(self._index_key(tenant_id, suffix), artifact_id)
        if meta.get("project_id"):
            self._redis.zrem(self._index_key(tenant_id, shared_suffix(str(meta["project_id"]))), artifact_id)

def rebuild_artifact_indexes(tenant_id: str) -> Optional[Dict[str, int]]:
    """Rebuild ``tenant_id``'s artifact metadata and listing from S3; None when artifacts are not on S3.

    With artifact RAG on, the restored artifacts that had been indexed are
    queued for reindexing (``motet.core.rag.reindex_queue``): their chunks
    lived only in Valkey. The Valkey artifact backend is the local one and
    holds its artifacts only in Valkey, so there is nothing to rebuild from.
    """
    from .redis_artifact_store import get_artifact_store

    store = get_artifact_store()
    if not isinstance(store, S3ArtifactStore):
        return None
    restored: List[Dict[str, Any]] = []
    counts = store.rebuild_tenant_indexes(tenant_id, restored=restored)
    from ..distributed.tenant_keys import is_platform_tenant_id

    # ``platform`` has no people and no seat to index on: its artifacts are restored, not reindexed.
    if bool(getattr(store._cfg, "artifact_rag_enabled", False)) and not is_platform_tenant_id(tenant_id):
        from ..rag.reindex_queue import queue_indexed

        counts["reindex_queued"] = queue_indexed(get_sync_redis_client("artifact_reindex"), tenant_id, restored)
    return counts


def purge_artifact_objects(tenant_id: str) -> Optional[int]:
    """Delete a deleted tenant's artifact objects from S3; None when artifacts are not on S3."""
    from .redis_artifact_store import get_artifact_store

    store = get_artifact_store()
    if not isinstance(store, S3ArtifactStore):
        return None
    return store.purge_tenant_objects(tenant_id)
