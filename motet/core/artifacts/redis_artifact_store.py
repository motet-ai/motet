"""
Motet - Redis Artifact Store

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    Redis-backed implementation of the Artifact Store.
    Uses a dedicated encrypted payload store for encryption-at-rest
    and serves as the default ArtifactStore backend for ToolArtifacts
    and User Uploads. Payload put/get/get_range run through
    run_blocking_io so a command portal does not stall the Taskiq loop
    on Redis payload I/O or envelope CPU.

Dependencies:
    - uuid: ID generation
    - json: Serialization
    - motet.core.distributed.redis_manager: Unified Redis access
    - motet.core.security.encrypted_payload_store: Envelope-encrypted payload storage
    - motet.core.config: Artifact store policy (encryption required, max size, TTL)
    - motet.core.utils.async_helpers: run_blocking_io for portal-safe payload I/O

Usage:
    store = RedisArtifactStore()
    id = store.put({"data": "big payload"}, ttl_seconds=3600)
    data = store.get(id)

Notes:
    - A put publishes ``core.artifact_created`` (ids and metadata, never the
      content) on the tenant's event channel.
    - Listing indexes follow ``motet.core.artifacts.indexes``: a listing
      reads the narrowest set its filters name (one person's files in a
      project, a project's kind, a conversation's, a source's derived), the
      sets never expire, and a listing drops the id of an artifact that is
      gone from the set it reads.
    - All store operations (put / get / get_range / get_metadata /
      update_metadata / list / delete) wrap their blocking bodies in
      run_blocking_io (asyncio.to_thread on a command portal; inline
      off-portal).
    - An artifact hash that is there but does not decrypt (or holds a
      payload that is not UTF-8 JSON) raises
      ``RecordUnreadable`` from get / get_range / get_metadata /
      update_metadata, and from ``list``; ``None`` means absent or out of
      the caller's scope.
"""

import base64
import hashlib
import json
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple, Union, cast
import structlog

from .indexes import index_suffixes, read_index_page, read_suffix, shared_suffix
from .protocol import ArtifactStoreProtocol
from .types import PROJECT_SHARE_KEY, ArtifactKind, ArtifactMetadata, without_reserved_metadata
from ..config import own_config
from ..distributed.redis_manager import get_sync_redis_client
from ..distributed.tenant_keys import tenant_key
from ..security.encrypted_payload_store import IsolationContext, get_sync_encrypted_payload_store
from ..security.record_errors import RecordUnreadable
from ..utils.async_helpers import run_blocking_io

logger = structlog.get_logger(__name__)

class RedisArtifactStore(ArtifactStoreProtocol):
    """
    Redis-backed artifact store (MVP).
    
    Features:
    - JSON serialization for structured data
    - Redis TTL support for retention
    - Encryption-at-rest (ADR-0056) using envelope encryption (no plaintext fallback)
    - Metadata indexing via Redis Sets/Lists (MVP implementation for list())
    """
    
    def __init__(self, service_name: str = "artifact_store"):
        self.service_name = service_name
        self._prefix = "art:"
        self._index_prefix = "idx:art:"
        self._payload_store = get_sync_encrypted_payload_store(service_name)
        self._cfg = own_config()

    def _logical_key(self, artifact_id: str) -> str:
        return f"{self._prefix}{artifact_id}"

    def _make_key(self, artifact_id: str, tenant_id: Optional[str]) -> str:
        """``{tenant}:art:{id}``; every artifact is a tenant's."""
        if not tenant_id:
            raise ValueError("tenant_id is required for an artifact key")
        return tenant_key(tenant_id, self._logical_key(artifact_id))

    def _index_logical(self, tenant_id: str, suffix: str = "") -> str:
        return f"{self._index_prefix}tenant:{tenant_id}{suffix}"

    def _index_key(self, tenant_id: str, suffix: str = "") -> str:
        return tenant_key(tenant_id, self._index_logical(tenant_id, suffix))


    def put(
        self,
        payload: Union[Dict[str, Any], str, bytes],
        content_type: str = "application/json",
        metadata: Optional[Dict[str, Any]] = None,
        ttl_seconds: Optional[int] = None,
        # Classification
        kind: Union[ArtifactKind, str] = ArtifactKind.UNKNOWN,
        source_artifact_id: Optional[str] = None,
        # Isolation
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> str:
        return run_blocking_io(
            self._put_blocking,
            payload,
            content_type,
            without_reserved_metadata(metadata),
            ttl_seconds,
            kind,
            source_artifact_id,
            tenant_id,
            principal_id,
            project_id,
        )

    def _put_blocking(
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
        try:
            if not bool(getattr(self._cfg, "artifact_store_encryption", True)):
                raise ValueError("artifact_store_encryption is disabled; refusing plaintext artifact storage")

            if not tenant_id:
                raise ValueError("tenant_id is required for encrypted artifact storage")

            artifact_id = str(uuid.uuid4())
            key = self._make_key(artifact_id, tenant_id)
            
            # Normalize kind
            kind_str = kind.value if isinstance(kind, ArtifactKind) else str(kind)

            # Compute bytes + checksum for integrity and observability (ADR-0061).
            raw_bytes: bytes
            if isinstance(payload, bytes):
                raw_bytes = payload
            elif isinstance(payload, str):
                raw_bytes = payload.encode("utf-8", errors="ignore")
            else:
                # Dict payload: compute stable-ish bytes for checksum.
                raw_bytes = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode(
                    "utf-8", errors="ignore"
                )
            payload_bytes = len(raw_bytes)
            max_bytes = self._max_payload_bytes(content_type)
            if payload_bytes > max_bytes:
                raise ValueError(f"artifact payload too large: {payload_bytes} bytes > {max_bytes}")

            checksum_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            created_at = time.time()
            
            effective_ttl = int(ttl_seconds) if ttl_seconds and ttl_seconds > 0 else None
            expires_at = created_at + effective_ttl if effective_ttl is not None else None

            # Encode payload into JSON-safe representation for encrypted envelope.
            wrapper_payload: Any = payload
            payload_is_base64 = False
            if isinstance(payload, bytes):
                wrapper_payload = base64.b64encode(payload).decode("ascii")
                payload_is_base64 = True

            # Wrap payload with metadata (stored inside encrypted envelope)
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

            payload_bytes_json = json.dumps(wrapper, ensure_ascii=False, separators=(",", ":"), default=str).encode(
                "utf-8", errors="ignore"
            )

            from ..security.encryption_contexts import EncryptionContext

            conversation_id = str((metadata or {}).get("conversation_id") or "") or None

            # Store payload
            self._payload_store.put_bytes(
                key=key,
                payload=payload_bytes_json,
                isolation=isolation,
                context=EncryptionContext.TOOL_ARTIFACT.value,
                ttl_seconds=effective_ttl,
                plaintext_fields={
                    "id": artifact_id,
                    "content_type": content_type,
                    "bytes": payload_bytes,
                    "checksum_sha256": checksum_sha256,
                    "created_at": created_at,
                    "kind": kind_str,
                    "source_artifact_id": source_artifact_id or "",
                    "conversation_id": conversation_id or "",
                },
            )
            
            # Listing indexes (motet.core.artifacts.indexes): sorted sets of ids by time; they never expire.
            sync_client = get_sync_redis_client(self.service_name)
            for suffix in index_suffixes(kind=kind_str, source_artifact_id=source_artifact_id,
                                         conversation_id=conversation_id, principal_id=principal_id,
                                         project_id=project_id):
                sync_client.zadd(self._index_key(tenant_id, suffix), {artifact_id: created_at})

            from motet.core.workers.core_events import announce_artifact_created

            announce_artifact_created(
                artifact_id, kind=kind_str, content_type=content_type, size_bytes=payload_bytes,
                source_artifact_id=source_artifact_id, metadata=metadata, tenant_id=tenant_id,
                principal_id=principal_id, project_id=project_id,
            )
            return artifact_id
            
        except Exception as e:
            logger.error("artifact_store_put_failed", error=str(e))
            raise

    def get(
        self,
        artifact_id: str,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Optional[Any]:
        return run_blocking_io(
            self._get_blocking,
            artifact_id,
            tenant_id,
            principal_id,
            project_id,
        )

    def _get_blocking(
        self,
        artifact_id: str,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Optional[Any]:
        try:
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
            logger.error("artifact_store_get_failed", artifact_id=artifact_id, error=str(e))
            return None

    def get_range(
        self,
        artifact_id: str,
        start: int,
        end: int,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Optional[bytes]:
        return run_blocking_io(
            self._get_range_blocking,
            artifact_id,
            start,
            end,
            tenant_id,
            principal_id,
            project_id,
        )

    def _get_range_blocking(
        self,
        artifact_id: str,
        start: int,
        end: int,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Optional[bytes]:
        try:
            payload = self._get_blocking(
                artifact_id,
                tenant_id=tenant_id,
                principal_id=principal_id,
                project_id=project_id,
            )
            if payload is None:
                return None
            from .range_utils import artifact_payload_to_bytes, slice_payload_bytes

            data = artifact_payload_to_bytes(payload)
            if start < 0 or end < start or start >= len(data):
                return b""
            end = min(end, len(data) - 1)
            return slice_payload_bytes(data, start, end)
        except RecordUnreadable:
            raise
        except Exception as e:
            logger.error("artifact_store_get_range_failed", artifact_id=artifact_id, error=str(e))
            return None

    def get_metadata(
        self,
        artifact_id: str,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Optional[ArtifactMetadata]:
        return run_blocking_io(
            self._get_metadata_blocking, artifact_id, tenant_id, principal_id, project_id
        )

    def _get_metadata_blocking(
        self,
        artifact_id: str,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Optional[ArtifactMetadata]:
        try:
            wrapper = self._get_wrapper(artifact_id, tenant_id, principal_id, project_id)
            if not wrapper:
                return None
                
            return self._wrapper_to_metadata(wrapper)
        except RecordUnreadable:
            raise
        except Exception as e:
            logger.error("artifact_store_get_metadata_failed", artifact_id=artifact_id, error=str(e))
            return None

    def update_metadata(
        self,
        artifact_id: str,
        metadata_patch: Dict[str, Any],
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Optional[ArtifactMetadata]:
        """Merge metadata_patch into an artifact wrapper without changing payload bytes (reserved keys dropped)."""
        if not isinstance(metadata_patch, dict):
            raise ValueError("metadata_patch must be a dict")
        return run_blocking_io(
            self._update_metadata_blocking,
            artifact_id,
            without_reserved_metadata(metadata_patch),
            tenant_id,
            principal_id,
            project_id,
        )

    def set_project_share(
        self,
        artifact_id: str,
        share: Optional[Dict[str, Any]],
        *,
        tenant_id: str,
        project_id: str,
    ) -> Optional[ArtifactMetadata]:
        """Write or clear the file's ``project_share`` mark at tenant and project scope, and its entry in the
        project's shared set."""
        patch: Dict[str, Any] = {PROJECT_SHARE_KEY: share} if share else {}
        removes = () if share else (PROJECT_SHARE_KEY,)
        updated = run_blocking_io(
            self._update_metadata_blocking, artifact_id, patch, tenant_id, None, project_id, removes,
        )
        if updated is not None:
            sync_client = get_sync_redis_client(self.service_name)
            shared_key = self._index_key(tenant_id, shared_suffix(project_id))
            if share:
                sync_client.zadd(shared_key, {artifact_id: float(updated.created_at or 0)})
            else:
                sync_client.zrem(shared_key, artifact_id)
        return updated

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

        sync_client = get_sync_redis_client(self.service_name)

        def _load(aid: str) -> Optional[ArtifactMetadata]:
            meta = self._get_metadata_blocking(aid, tenant_id, None, project_id)
            return meta if share_of(meta) is not None else None

        return read_index_page(sync_client, self._index_key(tenant_id, shared_suffix(project_id)), offset=offset,
                               limit=limit, load=_load,
                               gone=lambda aid: not sync_client.exists(self._make_key(aid, tenant_id)))

    def _update_metadata_blocking(
        self,
        artifact_id: str,
        metadata_patch: Dict[str, Any],
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
        removes: Tuple[str, ...] = (),
    ) -> Optional[ArtifactMetadata]:
        try:
            wrapper = self._get_wrapper(artifact_id, tenant_id, principal_id, project_id)
            if not wrapper:
                return None
            md = wrapper.get("metadata")
            if not isinstance(md, dict):
                md = {}
            md.update(metadata_patch)
            for key in removes:
                md.pop(key, None)
            wrapper["metadata"] = md

            key = self._make_key(artifact_id, str(wrapper.get("tenant_id") or tenant_id or "") or None)
            # The rewrite keeps the record's expiry without reading it: put_bytes
            # with no ttl_seconds is a bare HSET, which leaves the key's TTL as
            # it is (the hash form of SET ... KEEPTTL). A record past its
            # expires_at is not written back, so a rewrite cannot recreate an
            # expired artifact with no TTL.
            expires_at = wrapper.get("expires_at")
            if expires_at is not None and float(expires_at) <= time.time():
                return None

            isolation = IsolationContext(
                tenant_id=str(wrapper.get("tenant_id") or tenant_id or ""),
                principal_id=wrapper.get("principal_id") or principal_id,
                project_id=wrapper.get("project_id") or project_id,
            )
            from ..security.encryption_contexts import EncryptionContext

            payload_bytes_json = json.dumps(wrapper, ensure_ascii=False, separators=(",", ":"), default=str).encode(
                "utf-8", errors="ignore"
            )
            self._payload_store.put_bytes(
                key=key,
                payload=payload_bytes_json,
                isolation=isolation,
                context=EncryptionContext.TOOL_ARTIFACT.value,
                ttl_seconds=None,  # keep the key's TTL
                plaintext_fields={
                    "id": wrapper.get("id"),
                    "content_type": wrapper.get("content_type"),
                    "bytes": wrapper.get("bytes"),
                    "checksum_sha256": wrapper.get("checksum_sha256"),
                    "created_at": wrapper.get("created_at"),
                    "kind": wrapper.get("kind"),
                    "source_artifact_id": wrapper.get("source_artifact_id") or "",
                    "conversation_id": str((wrapper.get("metadata") or {}).get("conversation_id") or ""),
                },
            )
            return self._wrapper_to_metadata(wrapper)
        except RecordUnreadable:
            raise
        except Exception as e:
            logger.error("artifact_store_update_metadata_failed", artifact_id=artifact_id, error=str(e), exc_info=True)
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
        return run_blocking_io(
            self._list_blocking,
            kind,
            conversation_id,
            source_artifact_id,
            limit,
            offset,
            tenant_id,
            principal_id,
            project_id,
        )

    def _list_blocking(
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
                # Listing requires at least tenant context
                return []
                
            sync_client = get_sync_redis_client(self.service_name)
            
            idx_key = self._index_key(tenant_id, read_suffix(
                kind=kind, source_artifact_id=source_artifact_id, conversation_id=conversation_id,
                principal_id=principal_id, project_id=project_id))

            def _load(aid: str) -> Optional[ArtifactMetadata]:
                meta = self._get_metadata_blocking(aid, tenant_id, principal_id, project_id)
                if meta is None:
                    return None
                if conversation_id and meta.metadata.get("conversation_id") != conversation_id:
                    return None
                if source_artifact_id and meta.source_artifact_id != source_artifact_id:
                    return None
                if principal_id and meta.principal_id and meta.principal_id != principal_id:
                    return None
                return meta

            results = read_index_page(sync_client, idx_key, offset=offset, limit=limit, load=_load,
                                      gone=lambda aid: not sync_client.exists(self._make_key(aid, tenant_id)))
            return results
            
        except Exception as e:
            logger.error("artifact_store_list_failed", error=str(e))
            return []

    def delete(
        self,
        artifact_id: str,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> bool:
        return run_blocking_io(
            self._delete_blocking, artifact_id, tenant_id, principal_id, project_id
        )

    def _delete_blocking(
        self,
        artifact_id: str,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> bool:
        try:
            # Verify access before deletion using plaintext isolation fields
            sync_client = get_sync_redis_client(self.service_name)
            from ..utils.redis_decode import normalize_redis_str_mapping

            if not tenant_id:
                logger.warning("artifact_delete_without_tenant", artifact_id=artifact_id)
                return False
            key = self._make_key(artifact_id, tenant_id)
            data = normalize_redis_str_mapping(cast(Any, sync_client.hgetall(key)) or {})
            if not data:
                # Gone already: listings drop its id from a set when they read it.
                return False

            stored_tenant = data.get("tenant_id")
            stored_principal = data.get("principal_id")
            stored_project = data.get("project_id")
            
            if tenant_id and (not stored_tenant or tenant_id != stored_tenant):
                logger.warning("artifact_delete_denied_tenant_mismatch", artifact_id=artifact_id)
                return False
            if principal_id and (not stored_principal or principal_id != stored_principal):
                logger.warning("artifact_delete_denied_principal_mismatch", artifact_id=artifact_id)
                return False
            if project_id and (not stored_project or project_id != stored_project):
                logger.warning("artifact_delete_denied_project_mismatch", artifact_id=artifact_id)
                return False
            
            deleted = bool(sync_client.delete(key))
            
            # Cleanup indexes
            if deleted and stored_tenant:
                self._cleanup_indexes(artifact_id, stored_tenant, data)
                from ..rag.repository import drop_artifact_chunks

                drop_artifact_chunks(stored_tenant, artifact_id)

            return deleted
        except Exception as e:
            logger.error("artifact_store_delete_failed", artifact_id=artifact_id, error=str(e))
            return False

    def _max_payload_bytes(self, content_type: str) -> int:
        if str(content_type or "").startswith("video/"):
            return int(getattr(self._cfg, "artifact_max_video_bytes", 536_870_912) or 536_870_912)
        return int(getattr(self._cfg, "artifact_store_max_bytes", 25_000_000) or 25_000_000)

    def _get_wrapper(
        self,
        artifact_id: str,
        tenant_id: Optional[str],
        principal_id: Optional[str],
        project_id: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        if not bool(getattr(self._cfg, "artifact_store_encryption", True)):
            raise ValueError("artifact_store_encryption is disabled; refusing plaintext artifact reads")

        if not tenant_id:
            raise ValueError("tenant_id is required for encrypted artifact retrieval")

        isolation = IsolationContext(
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
        )

        from ..security.encryption_contexts import EncryptionContext

        # A missing hash is KeyError; a payload that does not open or is not
        # UTF-8 JSON raises RecordUnreadable.
        return self._payload_store.get_json(
            key=self._make_key(artifact_id, tenant_id),
            isolation=isolation,
            context=EncryptionContext.TOOL_ARTIFACT.value,
        )

    def _wrapper_to_metadata(self, wrapper: Dict[str, Any]) -> ArtifactMetadata:
        # Convert string kind back to enum if possible
        kind_val = wrapper.get("kind", ArtifactKind.UNKNOWN)
        try:
            kind = ArtifactKind(kind_val)
        except ValueError:
            kind = ArtifactKind.UNKNOWN

        return ArtifactMetadata(
            id=wrapper["id"],
            kind=kind,
            content_type=wrapper.get("content_type", "application/octet-stream"),
            bytes=wrapper.get("bytes", 0),
            checksum_sha256=wrapper.get("checksum_sha256", ""),
            created_at=wrapper.get("created_at", 0.0),
            expires_at=wrapper.get("expires_at"),
            source_artifact_id=wrapper.get("source_artifact_id"),
            tenant_id=wrapper.get("tenant_id"),
            principal_id=wrapper.get("principal_id"),
            project_id=wrapper.get("project_id"),
            metadata=wrapper.get("metadata", {}),
        )

    def _cleanup_indexes(self, artifact_id: str, tenant_id: str, fields: Dict[str, Any]) -> None:
        """Take a deleted artifact out of every set it was in (its plaintext fields, read before the delete)."""
        sync_client = get_sync_redis_client(self.service_name)
        for suffix in index_suffixes(kind=fields.get("kind"), source_artifact_id=fields.get("source_artifact_id"),
                                     conversation_id=fields.get("conversation_id"),
                                     principal_id=fields.get("principal_id"), project_id=fields.get("project_id")):
            sync_client.zrem(self._index_key(tenant_id, suffix), artifact_id)
        if fields.get("project_id"):
            sync_client.zrem(self._index_key(tenant_id, shared_suffix(str(fields["project_id"]))), artifact_id)


_global_store: Optional[ArtifactStoreProtocol] = None


def get_artifact_store() -> ArtifactStoreProtocol:
    """
    Get the singleton artifact store instance.

    Notes:
        - Kept as a simple singleton to match existing tool-artifact usage patterns.
        - Backends can be swapped (e.g., S3/SeaweedFS) behind the protocol.
    """
    global _global_store
    if _global_store is None:
        cfg = own_config()
        backend = str(getattr(cfg, "artifact_store_backend", "redis") or "redis").lower()
        if backend == "redis":
            _global_store = RedisArtifactStore()
        elif backend == "s3":
            from .s3_artifact_store import S3ArtifactStore

            _global_store = S3ArtifactStore(config=cfg)
        else:
            raise ValueError(f"Unsupported artifact_store_backend: {backend}")
    return _global_store


# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


def _drop_for_snapshot() -> bool:
    global _global_store
    store, _global_store = _global_store, None
    return store is not None


register_snapshot_unsafe("artifact_store", _drop_for_snapshot)
