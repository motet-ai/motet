"""
Motet - Encrypted Redis Payload Store

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    Provides an explicit, opt-in API for storing and retrieving sensitive payloads in Redis
    using envelope encryption. This module intentionally avoids "invisible"
    encryption in the general Redis manager to preserve normal Redis semantics for
    indices/counters/locks and to make security-sensitive operations explicit at call sites.

    The API is designed around a single pattern:
    - Store minimal plaintext routing/isolation fields in a Redis hash
    - Store an encrypted `_envelope` field containing the payload bytes
    - Require tenant_id (fail closed) when encryption is enabled

    Sync put/get run envelope encrypt/decrypt via ``run_blocking_io`` and leave
    the Redis hash write/read to the injected client (portal facade or sync).

    A store that was not handed a client asks the Redis manager for one on
    every use, so it always speaks with the process's current credentials. A
    seat restored from a snapshot and then claimed has a new identity; a
    client captured at construction would keep presenting the old one. The
    per-service store caches are dropped at a snapshot as well.

Dependencies:
    - json: Serialize envelope structures for Redis hash storage
    - motet.core.security.envelope_helper: Envelope encryption primitives (DEK + wrapped DEK)
    - motet.core.security.encryption_service: KEK wrapping/unwrapping and tenant key management
    - motet.core.distributed.redis_manager: Redis client acquisition
    - motet.core.utils.async_helpers: run_blocking_io for envelope CPU on a portal

Usage:
    from motet.core.security.encrypted_payload_store import get_sync_encrypted_payload_store

    store = get_sync_encrypted_payload_store(service_name="artifact_store")
    store.put_bytes(
        key="art:123",
        payload=b"secret payload",
        tenant_id="tenant-1",
        project_id="default",
        principal_id="user-1",
        context="tool_artifact",
        ttl_seconds=3600,
        plaintext_fields={"content_type": "application/octet-stream"},
    )
    result = store.get_bytes(
        key="art:123",
        tenant_id="tenant-1",
        project_id="default",
        principal_id="user-1",
        context="tool_artifact",
    )

Notes:
    - No plaintext fallback: payloads are encrypted when encryption is enabled.
    - Access control checks are performed using plaintext isolation fields before decryption.
    - The AAD binds the key without its tenant prefix
      (``stable_aad_logical_key``: ``mem:{project}:{id}``, ``art:{id}``) plus
      the context and the stored tenant, project and principal; encrypt and
      decrypt use that one binding.
    - Sync ``put_bytes`` / ``get_bytes`` offload envelope CPU via
      ``run_blocking_io`` and leave hash I/O on the injected Redis client.
      ``get_json`` and ``decrypt_json`` parse a JSON payload strictly (UTF-8,
      nothing dropped); ``decrypt_json`` is CPU-only for callers that already
      hold the hash.
    - A missing hash is ``KeyError`` from ``get_bytes``; a scope mismatch is
      ``PermissionError``. A stored record that does not open (wrong key or
      AAD, missing or malformed ``_envelope``, and for ``get_json`` and
      ``decrypt_json`` a payload that is not UTF-8 JSON) raises
      ``RecordUnreadable`` and logs ``stored_record_unreadable``; it never
      reads as absent.
      ``open_envelope`` decrypts without the check or the log, for a data
      migration that tries more than one format.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional, Tuple, cast

import structlog

from pydantic import BaseModel, Field, ConfigDict

from .aad_helpers import compute_encrypted_payload_store_aad
from .record_errors import decrypt_failures, unreadable_record
from .encryption_contexts import EncryptionContext
from .envelope_helper import (
    EnvelopeDecryptResult,
    EnvelopeEncryptResult,
    envelope_decrypt_bytes,
    envelope_decrypt_json,
    envelope_encrypt_bytes,
)
from .json_helpers import json_dumps_compact, json_dumps_compact_bytes, json_loads
from ..utils.redis_decode import normalize_redis_str_mapping
from ..utils.async_helpers import run_blocking_io

logger = structlog.get_logger(__name__)


def _require_non_empty(value: Optional[str], field_name: str, *, context: str) -> str:
    if not value:
        raise ValueError(f"{field_name} is required for encrypted payload store (context={context})")
    return value


# The fields ``seal_json`` writes and a read needs: the envelope and the labels its AAD is rebuilt from.
SEALED_ROW_FIELDS = ("_envelope", "tenant_id", "principal_id", "project_id")


class IsolationContext(BaseModel):
    """Isolation context for encrypted payload operations."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: str = Field(..., description="Verified tenant identifier used for KEK lookup and access checks")
    principal_id: Optional[str] = Field(
        default=None,
        description="Optional principal identifier used for access checks (when enforced by the caller)",
    )
    project_id: Optional[str] = Field(
        default=None,
        description="Optional project (inside the organization) used for access checks (when enforced by the caller)",
    )


class _EncryptedPayloadLogic:
    """Shared logic for encrypted payload storage (sync/async agnostic)."""

    def __init__(self, encryption_service: Any):
        self._encryption_service = encryption_service

    def prepare_put(
        self,
        *,
        key: str,
        payload: bytes,
        isolation: IsolationContext,
        context: str,
        plaintext_fields: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Dict[str, str], EnvelopeEncryptResult]:
        tenant_id = _require_non_empty(isolation.tenant_id, "tenant_id", context=context)

        from motet.core.distributed.tenant_keys import stable_aad_logical_key

        aad_key = stable_aad_logical_key(key, tenant_id)
        aad = compute_encrypted_payload_store_aad(
            key=aad_key,
            payload_context=context,
            tenant_id=tenant_id,
            project_id=str(isolation.project_id or ""),
            principal_id=str(isolation.principal_id or ""),
        )
        
        encrypt_result = envelope_encrypt_bytes(
            payload_bytes=payload,
            tenant_id=tenant_id,
            encryption_service=self._encryption_service,
            context=EncryptionContext.ENCRYPTED_PAYLOAD_STORE.value,
            aad=aad,
        )

        mapping: Dict[str, str] = {
            "_envelope": json_dumps_compact(encrypt_result.envelope),
            "tenant_id": tenant_id,
        }
        if isolation.principal_id:
            mapping["principal_id"] = str(isolation.principal_id)
        if isolation.project_id:
            mapping["project_id"] = str(isolation.project_id)

        if plaintext_fields:
            for k, v in plaintext_fields.items():
                mapping[str(k)] = json_dumps_compact(v) if isinstance(v, (dict, list)) else str(v)
                
        return mapping, encrypt_result

    def _checked(self, *, data: Dict[Any, Any], isolation: IsolationContext, context: str) -> Tuple[Dict[str, str], str]:
        """The stored mapping (normalized) and its tenant, once the isolation fields match."""
        tenant_id = _require_non_empty(isolation.tenant_id, "tenant_id", context=context)

        normalized = normalize_redis_str_mapping(data)

        stored_tenant = normalized.get("tenant_id")
        stored_principal = normalized.get("principal_id")
        stored_project = normalized.get("project_id")

        # Fail-closed: if caller supplies an isolation field, stored value must exist and match.
        if tenant_id and (not stored_tenant or stored_tenant != tenant_id):
            raise PermissionError("tenant_id mismatch")
        if isolation.principal_id and (not stored_principal or stored_principal != isolation.principal_id):
            raise PermissionError("principal_id mismatch")
        if isolation.project_id and (not stored_project or stored_project != isolation.project_id):
            raise PermissionError("project_id mismatch")
        return normalized, str(stored_tenant or tenant_id)

    def process_get(
        self,
        *,
        key: str,
        data: Dict[Any, Any],
        isolation: IsolationContext,
        context: str,
    ) -> EnvelopeDecryptResult:
        normalized, tenant_id = self._checked(data=data, isolation=isolation, context=context)
        try:
            return self.open_envelope(key=key, normalized=normalized, context=context)
        except decrypt_failures() as exc:
            # The record is there (the caller read it): one that does not open is never "absent".
            raise unreadable_record(_store_name(context), key, tenant_id, exc) from exc

    def process_get_json(
        self,
        *,
        key: str,
        data: Dict[Any, Any],
        isolation: IsolationContext,
        context: str,
    ) -> Any:
        """``process_get`` for a JSON payload: the parsed value, strict UTF-8.

        A payload that decrypts but is not UTF-8 JSON is unreadable too.
        """
        normalized, tenant_id = self._checked(data=data, isolation=isolation, context=context)
        return envelope_decrypt_json(
            normalized.get("_envelope"),
            self._encryption_service,
            context=EncryptionContext.ENCRYPTED_PAYLOAD_STORE.value,
            aad=self._aad(key=key, normalized=normalized, context=context),
            store=_store_name(context),
            key=key,
            tenant_id=tenant_id,
        )

    def open_envelope(self, *, key: str, normalized: Dict[str, str], context: str) -> EnvelopeDecryptResult:
        """Decrypt a stored mapping under the current AAD; raw errors, no isolation check, no log.

        ``process_get`` is the read path. This is for a caller that tries
        more than one format and reports failures itself (a data migration).
        """
        envelope_raw = normalized.get("_envelope")
        if not envelope_raw:
            raise ValueError(f"Encrypted payload missing _envelope (key={key}, context={context})")

        try:
            envelope = json_loads(envelope_raw)
        except Exception as e:
            # Catch json.JSONDecodeError and others
            raise ValueError(f"Invalid _envelope JSON (key={key}, context={context}): {e}") from e

        return envelope_decrypt_bytes(
            envelope=envelope,
            encryption_service=self._encryption_service,
            context=EncryptionContext.ENCRYPTED_PAYLOAD_STORE.value,
            aad=self._aad(key=key, normalized=normalized, context=context),
        )

    @staticmethod
    def _aad(*, key: str, normalized: Dict[str, str], context: str) -> bytes:
        """The AAD a record at ``key`` with these stored isolation fields is sealed under."""
        from motet.core.distributed.tenant_keys import stable_aad_logical_key

        stored_tenant = normalized.get("tenant_id")
        return compute_encrypted_payload_store_aad(
            key=stable_aad_logical_key(key, stored_tenant),
            payload_context=context,
            tenant_id=stored_tenant,
            project_id=str(normalized.get("project_id") or ""),
            principal_id=str(normalized.get("principal_id") or ""),
        )


def _store_name(payload_context: str) -> str:
    """The store a payload context belongs to, for ``stored_record_unreadable``."""
    if payload_context == EncryptionContext.TOOL_ARTIFACT.value:
        return "artifact"
    return str(payload_context or "sealed_kv")


class _PayloadStoreBase:
    """What the sync and async stores share: the envelope logic and the client binding."""

    #: Name of the ``redis_manager`` function this store's client comes from.
    _manager_getter = ""

    def __init__(self, service_name: str, *, redis_client: Any = None, encryption_service: Any = None):
        self.service_name = service_name
        if encryption_service is None:
            # Local import to avoid circular import during core module initialization.
            from .encryption_service import get_encryption_service

            encryption_service = get_encryption_service()
        self._encryption_service = encryption_service
        self._logic = _EncryptedPayloadLogic(encryption_service)
        # None: resolve through the Redis manager on every use (see ``_redis``).
        self._injected_redis = redis_client

    @property
    def _redis(self) -> Any:
        """The injected client, or the Redis manager's current client for this service.

        Resolved per use, never captured: after a snapshot restore the manager
        is rebuilt with the seat's new credentials, and a client held from
        before would authenticate as the identity the snapshot was cut with.
        """
        if self._injected_redis is not None:
            return self._injected_redis
        # Local import to avoid circular import during core module initialization.
        from ..distributed import redis_manager

        return getattr(redis_manager, self._manager_getter)(self.service_name)

    @_redis.setter
    def _redis(self, client: Any) -> None:
        self._injected_redis = client


class SyncEncryptedPayloadStore(_PayloadStoreBase):
    """
    Synchronous encrypted payload store (worker-task-friendly).
    Stores payloads in Redis hashes under `_envelope` and plaintext routing fields.
    """

    _manager_getter = "get_sync_redis_client"

    def put_bytes(
        self,
        *,
        key: str,
        payload: bytes,
        isolation: IsolationContext,
        context: str,
        ttl_seconds: Optional[int] = None,
        plaintext_fields: Optional[Dict[str, Any]] = None,
    ) -> None:
        started = time.time()

        def _encrypt() -> Tuple[Dict[str, str], EnvelopeEncryptResult]:
            return self._logic.prepare_put(
                key=key,
                payload=payload,
                isolation=isolation,
                context=context,
                plaintext_fields=plaintext_fields,
            )

        mapping, encrypt_result = run_blocking_io(_encrypt)

        self._redis.hset(key, mapping=mapping)
        if ttl_seconds is not None:
            self._redis.expire(key, int(ttl_seconds))

        logger.debug(
            "encrypted_payload_put_bytes",
            key=key,
            context=context,
            tenant_id=isolation.tenant_id,
            bytes=len(payload),
            encryption_time_ms=round(encrypt_result.encryption_time_ms, 2),
            dek_wrap_time_ms=round(encrypt_result.dek_wrap_time_ms, 2),
            total_ms=round((time.time() - started) * 1000, 2),
        )

    def get_bytes(
        self,
        *,
        key: str,
        isolation: IsolationContext,
        context: str,
    ) -> bytes:
        data = cast(Any, self._redis.hgetall(key)) or {}
        if not data:
            raise KeyError(key)

        def _decrypt() -> EnvelopeDecryptResult:
            return self._logic.process_get(
                key=key,
                data=data,
                isolation=isolation,
                context=context,
            )

        decrypt_result = run_blocking_io(_decrypt)

        logger.debug(
            "encrypted_payload_get_bytes",
            key=key,
            context=context,
            tenant_id=decrypt_result.tenant_id,
            bytes=len(decrypt_result.plaintext),
            dek_unwrap_time_ms=round(decrypt_result.dek_unwrap_time_ms, 2),
            decryption_time_ms=round(decrypt_result.decryption_time_ms, 2),
        )

        return decrypt_result.plaintext

    def get_json(
        self,
        *,
        key: str,
        isolation: IsolationContext,
        context: str,
    ) -> Any:
        """``get_bytes`` for a JSON payload: the parsed value, strict UTF-8.

        A missing hash is ``KeyError``; a payload that decrypts but is not
        UTF-8 JSON raises ``RecordUnreadable`` like one that does not decrypt.
        """
        data = cast(Any, self._redis.hgetall(key)) or {}
        if not data:
            raise KeyError(key)
        return run_blocking_io(lambda: self._logic.process_get_json(
            key=key, data=data, isolation=isolation, context=context,
        ))

    def seal_json(self, *, key: str, payload: Any, isolation: IsolationContext, context: str) -> Dict[str, str]:
        """The hash fields ``put_bytes`` would write for ``payload`` (as JSON) at ``key``, without writing them.

        For a caller that writes the hash in a transaction with other keys.
        """
        mapping, _result = run_blocking_io(lambda: self._logic.prepare_put(
            key=key, payload=json_dumps_compact_bytes(payload), isolation=isolation, context=context,
        ))
        return mapping

    def decrypt_json(
        self,
        *,
        key: str,
        data: Dict[Any, Any],
        isolation: IsolationContext,
        context: str,
    ) -> Any:
        """Decrypt a hash already read from Redis and parse its JSON payload. CPU only — no Redis I/O."""
        return self._logic.process_get_json(
            key=key,
            data=data,
            isolation=isolation,
            context=context,
        )


_sync_stores: Dict[str, SyncEncryptedPayloadStore] = {}


def get_sync_encrypted_payload_store(service_name: str) -> SyncEncryptedPayloadStore:
    store = _sync_stores.get(service_name)
    if store is None:
        store = SyncEncryptedPayloadStore(service_name=service_name)
        _sync_stores[service_name] = store
    return store


# --- snapshot hygiene: a warm snapshot holds no store built for another identity ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


def _drop_for_snapshot() -> bool:
    """Forget the per-service stores; the next use builds them for the current identity."""
    dropped = bool(_sync_stores)
    _sync_stores.clear()
    return dropped


register_snapshot_unsafe("encrypted_payload_stores", _drop_for_snapshot)


__all__ = [
    "IsolationContext",
    "SEALED_ROW_FIELDS",
    "SyncEncryptedPayloadStore",
    "get_sync_encrypted_payload_store",
]
