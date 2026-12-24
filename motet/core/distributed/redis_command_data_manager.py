"""
Motet - Redis Command Data Manager

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Stores and reads a command's sealed data (``cmd:data``), its outcome
    (``cmd:outcome``: the envelope its waiter reads, holding the result)
    and its metadata (``cmd:meta``) in the tenant's keyspace. Parent wait,
    unary ``motet.do`` and gather/map join load ``cmd:outcome`` via
    ``retrieve_command_wait_outcome`` / ``find_command_wait_outcome``.

Dependencies:
    - msgpack: the stored blob
    - motet.core.security.envelope_helper: envelope encrypt/decrypt under the tenant key
    - motet.core.security.record_errors: ``RecordUnreadable`` for a blob that does not open

Usage:
    from motet.core.distributed.redis_command_data_manager import get_redis_command_data_manager

    manager = get_redis_command_data_manager()
    envelope = manager.retrieve_command_wait_outcome(command_id, tenant_id=tid, project_id=pid)  # finished child
    maybe = manager.find_command_wait_outcome(command_id, tenant_id=tid, project_id=pid)  # None when not stored

Notes:
    - Three answers, never confused: absent (``find_*`` returns None;
      ``retrieve_*`` raises ``CommandResultMissing``, command data
      ``CommandDataMissing``), unreadable (a blob that is not MsgPack, an
      envelope that is malformed or fails its AES-GCM tag, a DEK no KEK of
      the tenant opens: ``RecordUnreadable``, logged
      ``stored_record_unreadable``), and an outage (Valkey, or a KEK that
      could not be fetched), which propagates as itself.
    - A read binds the AAD to the command id in the key it read
      (``cmd:{data|outcome}:{id}``), never to the id in the blob's
      plaintext metadata: another command's blob under this key is
      unreadable, not that command's answer.
    - A read binds the tenant and project the caller passes (the command's
      identity from its context, envelope or ``cmd:meta`` row), never the
      ``project_id`` in the blob's plaintext metadata or the tenant in its
      envelope. ``tenant_id`` and ``project_id`` are required keyword
      arguments on every read; a blank one with encryption on raises
      ``ValueError`` before anything is read. A blob sealed for another
      project is ``RecordUnreadable``.
    - cmd:meta updates resolve ``{tenant}:cmd:meta:{id}`` when tenant_id is
      omitted. A logical-only HGETALL leaves status at executing. An update
      over a ``cmd:meta`` envelope that does not open raises
      ``RecordUnreadable`` instead of writing a fresh one.
    - The outcome holds the command's result itself, whatever its size; it
      is kept two times the command's timeout and at least five minutes.
    - A command's own records are read and written through ``_io``, the
      binary client that awaits the Taskiq loop on a command portal, so
      one command's bookkeeping does not stall the others and parallel
      reads overlap.
"""


import json
import msgpack
import structlog
import time
from datetime import datetime
from typing import Any, Dict, Optional, Tuple, cast

from redis import Redis

from motet.core.commands.distributed_types import AGENTIC_LOOP_ITERATION_META_KEY
from motet.core.distributed.tenant_keys import normalize_tenant_id

from .redis_manager import (
    get_sync_binary_redis_client,
)
from .tenant_keys import command_id_from_cmd_key, command_key, tenant_or_platform_key
from ..security.encryption_service import get_encryption_service, EncryptionError
from ..security.aad_helpers import compute_command_data_aad, compute_command_result_aad
from ..security.envelope_helper import (
    envelope_encrypt_bytes,
    envelope_decrypt_bytes,
    envelope_decrypt_json,
)
from ..security.aad_helpers import compute_cmd_meta_aad
from ..security.encryption_contexts import EncryptionContext
from ..security.record_errors import RecordUnreadable, decrypt_failures, unreadable_record
from ..security.json_helpers import json_dumps_compact
from ..utils.redis_decode import normalize_redis_str_mapping


# Keep minimal routing/ops fields plaintext; encrypt the rest into `_envelope`.
_CMD_META_PLAINTEXT_KEYS = frozenset({
    "command_id",
    "command_type",
    "task_id",
    "conversation_id",
    "created_at",
    "parent_command_id",
    "triggered_by",
    "worker_id",
    "status",
    "duration_ms",
    "tenant_id",
    "project_id",
    "principal_id",
    AGENTIC_LOOP_ITERATION_META_KEY,
})
_CMD_META_PLAINTEXT_UPDATE_KEYS = _CMD_META_PLAINTEXT_KEYS | {
    "executed_at",
    "completed_at",
}

logger = structlog.get_logger(__name__)


class CommandResultMissing(ValueError):
    """Nothing is stored at the key: it was never written, or it expired."""


class CommandDataMissing(ValueError):
    """No command data is stored at the key: it was never written, or it expired."""


def _command_id_of(key: str, kinds: Tuple[str, ...]) -> str:
    """The command id in ``[{tenant}:]cmd:{kind}:{id}``: what the blob's AAD must name.

    Read from the key, never from the blob's own metadata, so a blob moved
    under another command's key does not open.
    """
    for kind in kinds:
        command_id = command_id_from_cmd_key(key, kind)
        if command_id:
            return command_id
    raise ValueError(f"not a command {'/'.join(kinds)} key: {key}")


def _unpack_storage(data_bytes: bytes, store: str, key: str, tenant_id: Optional[str]) -> Dict[str, Any]:
    """The stored MsgPack mapping; ``RecordUnreadable`` when the bytes are not one."""
    try:
        storage_data = msgpack.unpackb(data_bytes, raw=False)
    except (msgpack.exceptions.UnpackException, ValueError, TypeError) as exc:
        raise unreadable_record(store, key, tenant_id, exc) from exc
    if not isinstance(storage_data, dict):
        raise unreadable_record(store, key, tenant_id, ValueError("stored value is not a mapping"))
    return storage_data


class RedisCommandDataManager:
    """Manages command data storage in Redis with TTL and cleanup."""
    
    def __init__(self, redis_client: Optional[Redis] = None, ttl_seconds: int = 3600, enable_encryption: bool = True):
        """
        Initialize Redis command data manager.
        
        Args:
            redis_client: Redis client instance (optional, will create if not provided)
            ttl_seconds: Default TTL for stored data in seconds
            enable_encryption: Whether to enable encryption at rest (default: True)
        """
        if redis_client is None:
            # Use the sync binary Redis client for MsgPack binary data
            self.redis: Redis = get_sync_binary_redis_client("command_data_manager")
        else:
            self.redis = redis_client
        self.default_ttl = ttl_seconds
        self._enable_encryption = enable_encryption
        self._encryption_service = None
        if self._enable_encryption:
            try:
                self._encryption_service = get_encryption_service()
            except Exception as e:
                # ADR-0056 development policy: fail-closed. If encryption is enabled, do not
                # silently disable it, as that would allow plaintext writes to Redis.
                logger.error(
                    "Failed to initialize encryption service (encryption required)",
                    error=str(e),
                    exc_info=True,
                )
                raise RuntimeError("Encryption is enabled but encryption service is unavailable") from e

    @property
    def _io(self) -> Any:
        """This manager's client for a command's own records, portal-aware.

        Inside a command (a worker's loop) each operation awaits the loop, so
        one command's bookkeeping does not stall every other command for the
        length of a Valkey round trip. Off a portal it is ``self.redis``.
        """
        from motet.core.distributed.redis_manager import get_portal_redis_client

        return get_portal_redis_client("command_data_manager", binary=True, sync_client=self.redis)

    def _command_key(self, kind: str, command_id: str, tenant_id: Optional[str] = None) -> str:
        return command_key(tenant_id, kind, command_id)

    def _resolve_cmd_meta_key(
        self, command_id: str, tenant_id: Optional[str] = None
    ) -> tuple[str, Dict[Any, Any]]:
        """
        Find the ``{tenant}:cmd:meta:{id}`` hash for *command_id*.

        With a tenant, only that key is read: a miss means the meta is gone,
        and searching further could update another tenant's row. Without one,
        a fleet process (the platform worker, the API) reads each tenant's
        ``{tenant}:cmd:meta:{id}`` in turn so the status does not stay
        ``executing``; a tenant or blank worker (a seat) never looks past its
        own tenant.
        """
        tid = normalize_tenant_id(tenant_id)
        if tid:
            key = command_key(tid, "meta", command_id)
            return key, cast(Dict[Any, Any], self._io.hgetall(key) or {})
        from motet.core.workers.worker_assignment import serves_whole_fleet

        if not serves_whole_fleet():
            logger.warning("cmd_meta_update_without_tenant", command_id=command_id,
                           note="seats do not scan for another tenant's command")
            return "", {}
        from motet.core.distributed.plane_router import pipelined_by_valkey
        from motet.core.distributed.tenant_valkey_sleep import sweeping
        from motet.core.tenancy.tenant_projection import for_each_tenant

        # A fleet process with no tenant reads each tenant's key (one pipeline per Valkey), never a scan; a sweep,
        # so a tenant whose Valkey sleeps (it runs no command) or does not answer is passed over.
        with sweeping():
            keys = [command_key(owner, "meta", command_id) for owner in for_each_tenant(self.redis, platform=True)]
            found = pipelined_by_valkey(self.redis, keys, lambda pipe, key: pipe.hgetall(key),
                                        what="command_meta_lookup")
        for key, existing in zip(keys, found):
            if existing and not isinstance(existing, Exception):
                return key, cast(Dict[Any, Any], existing)
        return "", {}

    def _get_bytes(self, key: str, tenant_id: Optional[str] = None) -> tuple[Optional[bytes], str]:
        """GET *key*, moved under ``{tenant_id}:`` (a logical ``cmd:`` key, the platform tenant's without one); (data, key read)."""
        if normalize_tenant_id(tenant_id) or key.startswith("cmd:"):
            key = tenant_or_platform_key(tenant_id, key)

        data = self._io.get(key)
        return (cast(bytes, data) if data else None), key
    
    def _serialize_for_msgpack(self, obj):
        """
        Recursively convert datetime objects and other non-serializable types to JSON-compatible formats.
        
        This ensures MsgPack can serialize the data without errors.
        
        Args:
            obj: Object to serialize (dict, list, datetime, etc.)
            
        Returns:
            Serialized object with datetime objects converted to ISO strings
        """
        # Handle None and simple types
        if obj is None or isinstance(obj, (bool, int, float, str, bytes)):
            return obj
        elif isinstance(obj, datetime):
            return obj.isoformat()
        elif isinstance(obj, dict):
            # Check if this is a message dict (has 'role' and 'content')
            # Filter out null/empty fields from message dicts to keep API calls clean
            if 'role' in obj and 'content' in obj:
                # This is a message dict - filter out None, empty dicts, and empty lists
                filtered = {}
                for key, value in obj.items():
                    serialized_value = self._serialize_for_msgpack(value)
                    # Always include role and content
                    if key in ('role', 'content'):
                        filtered[key] = serialized_value
                    # Include other fields only if they have meaningful values
                    elif serialized_value not in (None, {}, []):
                        filtered[key] = serialized_value
                return filtered
            else:
                # Regular dict - recursively serialize without filtering
                return {key: self._serialize_for_msgpack(value) for key, value in obj.items()}
        elif isinstance(obj, (list, tuple)):
            return [self._serialize_for_msgpack(item) for item in obj]
        elif isinstance(obj, set):
            return [self._serialize_for_msgpack(item) for item in obj]
        elif hasattr(obj, 'model_dump'):
            # Handle Pydantic models - exclude None values
            # Message filtering happens at the dict level above
            return self._serialize_for_msgpack(obj.model_dump(mode='json', exclude_none=True))
        else:
            # For any other non-serializable object, convert to string
            try:
                import json
                json.dumps(obj)
                return obj  # Already JSON-serializable
            except (TypeError, ValueError):
                # Not JSON-serializable - convert to string
                return str(obj)
    
    def calculate_redis_ttl(self, command_timeout_seconds: Optional[int] = None) -> int:
        """
        Calculate Redis TTL based on command timeout with safety margin.
        
        Args:
            command_timeout_seconds: Command timeout in seconds
            
        Returns:
            TTL in seconds (2x command timeout + 5 minutes minimum)
        """
        if command_timeout_seconds is not None:
            # TTL = 2x command timeout + 5 minutes minimum
            return max(command_timeout_seconds * 2, 300)
        return self.default_ttl
    
    def _encrypt_storage_payload(
        self,
        payload: Dict[str, Any],
        tenant_id: Optional[str],
        command_id: str,
        context: str,
        project_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Encrypt a payload using envelope encryption, returning the storage blob and metrics.

        Args:
            payload: Dict containing the data/result plus metadata.
            tenant_id: Tenant identifier (required for encryption).
            command_id: Command identifier (for logging).
            context: Textual context for logging (e.g., "command_data", "command_result").
            project_id: Project identifier (required for encryption, used in AAD).

        Returns:
            Dict with keys:
                - storage: Storage payload ready for MsgPack serialization
                - encryption_time_ms: float
                - dek_wrap_time_ms: float
                - encryption_mode: str
        """
        encryption_time = 0.0
        dek_wrap_time = 0.0
        encryption_mode = "none"

        # ADR-0056: fail-closed. If encryption is enabled, tenant_id is required and
        # encryption failures must not fall back to plaintext storage.
        if not self._enable_encryption:
            payload["encrypted"] = False
            return {
                "storage": payload,
                "encryption_time_ms": encryption_time,
                "dek_wrap_time_ms": dek_wrap_time,
                "encryption_mode": encryption_mode,
            }

        tenant_id_s = normalize_tenant_id(tenant_id)
        if not tenant_id_s:
            raise ValueError(f"tenant_id is required for {context} encryption")
        if not self._encryption_service:
            raise RuntimeError(f"Encryption is enabled but encryption service is unavailable for {context}")

        # ADR-0056 hardening: Bind ciphertext to (tenant_id, project_id, command_id, payload context)
        # to prevent cut-and-paste substitution across commands within the same tenant and across projects.
        project_id_s = (project_id or "").strip()
        if not project_id_s:
            raise ValueError(f"project_id is required for {context} encryption")
        if context == EncryptionContext.COMMAND_DATA.value:
            aad = compute_command_data_aad(command_id=command_id, tenant_id=tenant_id_s, project_id=project_id_s)
        elif context == EncryptionContext.COMMAND_RESULT.value:
            aad = compute_command_result_aad(command_id=command_id, tenant_id=tenant_id_s, project_id=project_id_s)
        else:
            aad = None

        metadata = payload.get("metadata", {})
        encryption_start = time.time()
        try:
            payload_bytes = cast(bytes, msgpack.packb(payload, use_bin_type=True))
            encrypt_result = envelope_encrypt_bytes(
                payload_bytes,
                tenant_id_s,
                self._encryption_service,
                context=context,
                aad=aad,
            )

            storage_blob = {
                **encrypt_result.envelope,
                "metadata": metadata,
                "encrypted": True,
            }

            encryption_mode = storage_blob.get("encryption_mode", "envelope-v1")
            encryption_time = encrypt_result.encryption_time_ms
            dek_wrap_time = encrypt_result.dek_wrap_time_ms

            logger.debug(
                "Payload encrypted via envelope",
                context=context,
                command_id=command_id,
                tenant_id=tenant_id_s,
                encryption_time_ms=round(encryption_time, 2),
                dek_wrap_time_ms=round(dek_wrap_time, 2),
            )

            return {
                "storage": storage_blob,
                "encryption_time_ms": encryption_time,
                "dek_wrap_time_ms": dek_wrap_time,
                "encryption_mode": encryption_mode,
            }
        except (EncryptionError, ValueError) as e:
            encryption_time = (time.time() - encryption_start) * 1000
            logger.error(
                "Failed to encrypt payload (fail-closed)",
                context=context,
                command_id=command_id,
                tenant_id=tenant_id_s,
                error=str(e),
                encryption_time_ms=round(encryption_time, 2),
                exc_info=True,
            )
            raise RuntimeError(f"Failed to encrypt {context}: {e}") from e

    def _aad_scope(
        self, tenant_id: Optional[str], project_id: Optional[str], context: str
    ) -> Tuple[str, str]:
        """The (tenant, project) a read binds into the AAD: the caller's, never the blob's.

        The blob's ``metadata`` and envelope sit in plaintext beside the
        ciphertext, so a binding taken from them would protect nothing. With
        encryption on, a read without both raises ``ValueError`` before
        anything is read: a caller that does not know the command's identity
        has a bug, and the record is never guessed open.
        """
        tenant_s = normalize_tenant_id(tenant_id)
        project_s = (project_id or "").strip()
        if self._enable_encryption:
            if not tenant_s:
                raise ValueError(f"tenant_id is required to read {context}: pass the command's tenant")
            if not project_s:
                raise ValueError(f"project_id is required to read {context}: pass the command's project")
        return tenant_s, project_s

    def _decrypt_storage_payload(
        self,
        storage_data: Dict[str, Any],
        tenant_id: str,
        command_id: str,
        context: str,
        payload_field: str,
        project_id: str,
        key: str = "",
    ) -> Dict[str, Any]:
        """
        Decrypt a storage payload produced by _encrypt_storage_payload.

        The AAD binds ``tenant_id``, ``project_id`` and ``command_id`` as the
        caller passed them (``_aad_scope``); nothing is read from the blob's
        plaintext metadata or envelope. A payload that is there but does not
        open (wrong key or AAD, a DEK no KEK opens, a malformed envelope)
        raises ``RecordUnreadable``. An outage (a KEK that could not be
        fetched) propagates as itself.

        Args:
            storage_data: Raw dict retrieved from Redis.
            tenant_id: The command's tenant, bound into the AAD.
            command_id: The command id in the key read, bound into the AAD.
            context: Logging context ("command_data" / "command_result").
            payload_field: Field containing the payload ("data" or "result").
            project_id: The command's project, bound into the AAD.
            key: The Redis key the payload was read from (for the unreadable log line).

        Returns:
            Dict with keys:
                - payload: decrypted payload value (e.g., command data/result)
                - metadata: associated metadata dict
                - decryption_time_ms: float
                - encrypted: bool
                - tenant_id: resolved tenant id
        """
        is_encrypted = storage_data.get("encrypted", False)
        metadata = storage_data.get("metadata", {}) or {}
        resolved_tenant_id = tenant_id
        decryption_time = 0.0

        if not is_encrypted:
            return {
                "payload": storage_data.get(payload_field, {}),
                "grant": storage_data.get("grant"),
                "metadata": metadata,
                "decryption_time_ms": decryption_time,
                "encrypted": False,
                "tenant_id": resolved_tenant_id
            }

        if not self._enable_encryption:
            raise RuntimeError("Encrypted payload found but encryption service not available")
        enc = self._encryption_service
        if enc is None:
            raise RuntimeError("Encrypted payload found but encryption service not available")

        resolved_tenant_id_s, project_id_s = self._aad_scope(tenant_id, project_id, context)
        decrypt_start = time.time()
        try:
            if context == EncryptionContext.COMMAND_DATA.value:
                aad = compute_command_data_aad(command_id=command_id, tenant_id=resolved_tenant_id_s, project_id=project_id_s)
            elif context == EncryptionContext.COMMAND_RESULT.value:
                aad = compute_command_result_aad(command_id=command_id, tenant_id=resolved_tenant_id_s, project_id=project_id_s)
            else:
                aad = None

            decrypt_result = envelope_decrypt_bytes(
                storage_data,
                enc,
                context=context,
                aad=aad,
            )
            resolved_tenant_id = decrypt_result.tenant_id or resolved_tenant_id
            decrypted_storage_data = msgpack.unpackb(decrypt_result.plaintext, raw=False)
            payload = decrypted_storage_data.get(payload_field, {})
            decryption_time = decrypt_result.decryption_time_ms

            logger.debug(
                "Payload decrypted via envelope",
                context=context,
                command_id=command_id,
                tenant_id=resolved_tenant_id,
                decryption_time_ms=round(decryption_time, 2),
                dek_unwrap_time_ms=round(decrypt_result.dek_unwrap_time_ms, 2),
            )

            return {
                "payload": payload,
                "grant": decrypted_storage_data.get("grant"),
                "metadata": metadata,
                "decryption_time_ms": decryption_time,
                "encrypted": True,
                "tenant_id": resolved_tenant_id,
                "dek_unwrap_time_ms": decrypt_result.dek_unwrap_time_ms,
            }
        except decrypt_failures() as e:
            # The record is there: one that does not open is never "absent".
            raise unreadable_record(context, key or command_id, resolved_tenant_id, e) from e
        except EncryptionError as e:
            # A KEK that could not be fetched: an outage, not a fact about the record.
            logger.error(
                "command_payload_decrypt_unavailable",
                context=context,
                command_id=command_id,
                tenant_id=resolved_tenant_id,
                error=str(e),
                error_type=type(e).__name__,
                decryption_time_ms=round((time.time() - decrypt_start) * 1000, 2),
            )
            raise
    
    def store_command_data(
        self, 
        command_id: str, 
        data: Dict[str, Any],
        command_timeout_seconds: Optional[int] = None,
        command_type: str = "unknown",
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None,
        user_grant: Optional[str] = None,
    ) -> str:
        """
        Store command data and return Redis key.
        
        Args:
            command_id: Unique command identifier
            data: Command data to store
            command_timeout_seconds: Command timeout for TTL calculation
            command_type: Type of command for debug categorization
            tenant_id: Optional tenant ID for encryption (required if encryption enabled)
            project_id: Optional project ID for encryption (required if encryption enabled)
            user_grant: The command's user grant (compact JWT); stored beside the
                data inside the encrypted blob, and dropped when encryption is off
            
        Returns:
            Redis key where data was stored
        """
        if self._enable_encryption:
            if not tenant_id:
                raise ValueError("tenant_id is required for command data encryption")
            if not project_id:
                raise ValueError("project_id is required for command data encryption")
        
        start_time = time.time()
        try:
            # Calculate TTL based on command timeout
            ttl_start = time.time()
            ttl_seconds = self.calculate_redis_ttl(command_timeout_seconds)
            ttl_time = (time.time() - ttl_start) * 1000  # Convert to ms
            
            # Store with metadata
            key = self._command_key("data", command_id, tenant_id)
            
            # Prepare storage data
            prep_start = time.time()
            storage_data: Dict[str, Any] = {
                "data": data,
                "metadata": {
                    "command_type": command_type,
                    "stored_at": datetime.utcnow().isoformat(),
                    "ttl_seconds": ttl_seconds,
                    "command_id": command_id,
                    "project_id": project_id  # informational: a read binds the caller's project, never this
                }
            }
            if user_grant:
                if self._enable_encryption and tenant_id:
                    storage_data["grant"] = user_grant
                else:
                    # A grant is a bearer credential: never at rest in plaintext.
                    logger.warning("command_user_grant_dropped_unencrypted", command_id=command_id)
            
            # Serialize datetime objects and Pydantic models before MsgPack serialization
            # This prevents "can not serialize 'datetime.datetime' object" errors
            storage_data = cast(
                Dict[str, Any],
                self._serialize_for_msgpack(storage_data),
            )
            prep_time = (time.time() - prep_start) * 1000  # Convert to ms
            
            encryption_meta = self._encrypt_storage_payload(
                storage_data,
                tenant_id,
                command_id,
                context=EncryptionContext.COMMAND_DATA.value,
                project_id=project_id,
            )
            storage_data = encryption_meta["storage"]
            encryption_time = encryption_meta["encryption_time_ms"]
            dek_wrap_time = encryption_meta["dek_wrap_time_ms"]
            encryption_mode = encryption_meta["encryption_mode"]
            
            # Serialize data with MsgPack
            serialize_start = time.time()
            serialized_data = cast(bytes, msgpack.packb(storage_data, use_bin_type=True))
            serialize_time = (time.time() - serialize_start) * 1000  # Convert to ms
            
            # Store in Redis
            redis_start = time.time()
            ttl_int = int(ttl_seconds)
            self._io.setex(key, ttl_int, serialized_data)
            redis_time = (time.time() - redis_start) * 1000  # Convert to ms
            
            total_time = (time.time() - start_time) * 1000  # Convert to ms
            
            logger.info(
                "Stored command data in Redis",
                command_id=command_id,
                command_type=command_type,
                tenant_id=tenant_id,
                encrypted=self._enable_encryption and tenant_id is not None,
                ttl_seconds=ttl_seconds,
                data_size_bytes=len(serialized_data),
                timing_ms={
                    "total": round(total_time, 2),
                    "ttl_calculation": round(ttl_time, 2),
                    "data_preparation": round(prep_time, 2),
                    "encryption": round(encryption_time, 2),
                    "dek_wrap": round(dek_wrap_time, 2),
                    "serialization": round(serialize_time, 2),
                    "redis_operation": round(redis_time, 2)
                },
                encryption_mode=encryption_mode
            )
            
            return key
            
        except Exception as e:
            logger.error(
                "Failed to store command data in Redis",
                command_id=command_id,
                error=str(e),
                exc_info=True
            )
            raise RuntimeError(f"Failed to store command data: {e}") from e
    
    
    def retrieve_command_data(
        self, key: str, *, tenant_id: Optional[str], project_id: Optional[str]
    ) -> Dict[str, Any]:
        """Retrieve command data from Redis (never the user grant stored with it)."""
        return self.retrieve_command_data_and_grant(key, tenant_id=tenant_id, project_id=project_id)[0]

    def retrieve_command_data_and_grant(
        self, key: str, *, tenant_id: Optional[str], project_id: Optional[str]
    ) -> Tuple[Dict[str, Any], Optional[str]]:
        """
        Retrieve command data and the user grant stored with it (None when there is none).
        
        Args:
            key: Redis key to retrieve data from
            tenant_id: The command's tenant (bound into the AAD; required with encryption on)
            project_id: The command's project (bound into the AAD; required with encryption on)
            
        Returns:
            Command data dictionary
            
        Raises:
            ValueError: Encryption is on and tenant_id or project_id is blank (nothing is read)
            CommandDataMissing: Nothing is stored at the key (never written, or expired)
            RecordUnreadable: Data is stored but does not decode or decrypt
            EncryptionError: The tenant's key could not be fetched (an outage)
        """
        tenant_id, project_id = self._aad_scope(tenant_id, project_id, EncryptionContext.COMMAND_DATA.value)
        start_time = time.time()
        # Retrieve from Redis
        redis_start = time.time()
        data, key = self._get_bytes(key, tenant_id)
        redis_time = (time.time() - redis_start) * 1000  # Convert to ms

        if not data:
            logger.error("Command data not found or expired", key=key)
            raise CommandDataMissing(f"Command data not found or expired: {key}")
        data_bytes = cast(bytes, data)

        # Deserialize MsgPack data
        deserialize_start = time.time()
        storage_data = _unpack_storage(data_bytes, EncryptionContext.COMMAND_DATA.value, key, tenant_id)
        deserialize_time = (time.time() - deserialize_start) * 1000  # Convert to ms

        metadata = storage_data.get("metadata", {}) or {}

        extract_start = time.time()
        decrypt_result = self._decrypt_storage_payload(
            storage_data,
            tenant_id,
            _command_id_of(key, ("data",)),
            context=EncryptionContext.COMMAND_DATA.value,
            payload_field="data",
            project_id=project_id,
            key=key,
        )
        command_data = decrypt_result["payload"] or {}
        grant = decrypt_result.get("grant") if decrypt_result.get("encrypted") else None
        metadata = decrypt_result["metadata"] or metadata
        decryption_time = decrypt_result["decryption_time_ms"]
        is_encrypted = decrypt_result["encrypted"]
        tenant_id = decrypt_result["tenant_id"]
        extract_time = 0 if is_encrypted else (time.time() - extract_start) * 1000

        total_time = (time.time() - start_time) * 1000  # Convert to ms

        # Note: Avoid noisy prints; log structured metadata only.
        if "messages" in command_data and isinstance(command_data.get("messages"), list):
            logger.debug(
                "retrieve_command_data_messages_summary",
                key=key,
                command_id=metadata.get("command_id", key),
                message_count=len(command_data.get("messages", [])),
            )

        logger.info(
            "Retrieved command data from Redis",
            key=key,
            tenant_id=tenant_id,
            encrypted=is_encrypted,
            command_type=metadata.get("command_type"),
            stored_at=metadata.get("stored_at"),
            data_size_bytes=len(data_bytes),
            timing_ms={
                "total": round(total_time, 2),
                "redis_operation": round(redis_time, 2),
                "deserialization": round(deserialize_time, 2),
                "decryption": round(decryption_time, 2),
                "data_extraction": round(extract_time, 2)
            }
        )

        return command_data, grant
    
    def store_command_result(
        self, 
        command_id: str, 
        result: Any,
        command_timeout_seconds: Optional[int] = None,
        command_type: str = "unknown",
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None,
        kind: str = "result",
    ) -> str:
        """
        Store command result and return Redis key.
        
        Args:
            command_id: Unique command identifier
            result: Command result to store
            command_timeout_seconds: Command timeout for TTL calculation (optional)
            command_type: Type of command for debug categorization
            tenant_id: Optional tenant ID used for encryption (required if encryption enabled)
            project_id: Optional project ID used for encryption (required if encryption enabled)
            kind: ``result`` (domain / large-payload / debug) or ``outcome``
                (parent wait envelope, issue #229). Do not overwrite ``result``
                with the wait envelope — large results already live there.
            
        Returns:
            Redis key where result was stored
            
        Raises:
            ValueError: If tenant_id or project_id is required but not provided
        """
        if self._enable_encryption:
            if not tenant_id:
                raise ValueError("tenant_id is required for command result encryption")
            if not project_id:
                raise ValueError("project_id is required for command result encryption")
        
        start_time = time.time()
        try:
            # Calculate TTL for result
            ttl_start = time.time()
            if command_timeout_seconds is not None:
                # Use the original TTL calculation for large results
                ttl = self.calculate_redis_ttl(command_timeout_seconds)
            else:
                ttl = self.default_ttl
            ttl_time = (time.time() - ttl_start) * 1000  # Convert to ms
            
            # Store result with metadata
            prep_start = time.time()
            key_kind = (kind or "result").strip() or "result"
            key = self._command_key(key_kind, command_id, tenant_id)
            storage_data = {
                "result": result,
                "metadata": {
                    "command_id": command_id,
                    "command_type": command_type,
                    "stored_at": datetime.utcnow().isoformat(),
                    "ttl_seconds": ttl,
                    "result_type": type(result).__name__,
                    "project_id": project_id  # informational: a read binds the caller's project, never this
                }
            }
            
            # Serialize non-serializable objects (like Request objects)
            # This prevents "can not serialize 'Request' object" errors
            storage_data = cast(
                Dict[str, Any],
                self._serialize_for_msgpack(storage_data),
            )
            prep_time = (time.time() - prep_start) * 1000  # Convert to ms
            
            encryption_meta = self._encrypt_storage_payload(
                storage_data,
                tenant_id,
                command_id,
                context=EncryptionContext.COMMAND_RESULT.value,
                project_id=project_id,
            )
            storage_data = encryption_meta["storage"]
            encryption_time = encryption_meta["encryption_time_ms"]
            dek_wrap_time = encryption_meta["dek_wrap_time_ms"]
            encryption_mode = encryption_meta["encryption_mode"]

            # Use MsgPack for storage
            serialize_start = time.time()
            serialized_data = cast(bytes, msgpack.packb(storage_data, use_bin_type=True))
            serialize_time = (time.time() - serialize_start) * 1000  # Convert to ms
            
            # Store in Redis
            redis_start = time.time()
            self._io.setex(key, ttl, serialized_data)
            redis_time = (time.time() - redis_start) * 1000  # Convert to ms
            
            total_time = (time.time() - start_time) * 1000  # Convert to ms
            
            logger.info(
                "Stored command result in Redis",
                command_id=command_id,
                command_type=command_type,
                tenant_id=tenant_id,
                ttl_seconds=ttl,
                result_size_bytes=len(serialized_data),
                timing_ms={
                    "total": round(total_time, 2),
                    "ttl_calculation": round(ttl_time, 2),
                    "data_preparation": round(prep_time, 2),
                    "dek_wrap": round(dek_wrap_time, 2),
                    "serialization": round(serialize_time, 2),
                    "redis_operation": round(redis_time, 2),
                    "encryption": round(encryption_time, 2)
                },
                encrypted=self._enable_encryption and tenant_id is not None,
                encryption_mode=encryption_mode
            )
            
            return key
            
        except Exception as e:
            logger.error(
                "Failed to store command result in Redis",
                command_id=command_id,
                error=str(e),
                exc_info=True
            )
            raise RuntimeError(f"Failed to store command result: {e}") from e

    def store_command_wait_outcome(
        self,
        command_id: str,
        envelope: Dict[str, Any],
        *,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None,
        command_timeout_seconds: Optional[int] = None,
    ) -> str:
        """Persist the parent-wait envelope at ``cmd:outcome:{command_id}`` (#229).

        The envelope holds the command's result itself, whatever its size.
        It is kept two times the command's timeout and at least five minutes
        (``calculate_redis_ttl``), the default TTL when no timeout is given.
        """
        return self.store_command_result(
            command_id=command_id,
            result=envelope,
            command_timeout_seconds=command_timeout_seconds,
            command_type=str(envelope.get("command_type") or "unknown"),
            tenant_id=tenant_id,
            project_id=project_id,
            kind="outcome",
        )

    def has_command_wait_outcome(
        self,
        command_id: str,
        *,
        tenant_id: Optional[str] = None,
    ) -> bool:
        """True when ``cmd:outcome:{command_id}`` has a stored body.

        An outage raises: a caller that read it as "nothing stored" would
        write a synthesized failure over a real outcome.
        """
        key = self._command_key("outcome", command_id, tenant_id)
        if normalize_tenant_id(tenant_id) or key.startswith("cmd:"):
            key = tenant_or_platform_key(tenant_id, key)
        return bool(self._io.exists(key))  # EXISTS: whether it is stored, without reading the result in it

    def find_command_wait_outcome(
        self,
        command_id: str,
        *,
        tenant_id: Optional[str],
        project_id: Optional[str],
    ) -> Any:
        """The parent-wait envelope (the result inside it), or ``None`` when the child has stored none.

        For a caller that may be asking before the child finished (the join's
        look before and after its wait): absence is an answer, not an error.
        Raises ``RecordUnreadable`` when an outcome is stored but does not
        open; an outage propagates as itself.
        """
        key = self._command_key("outcome", command_id, tenant_id)
        return self.find_command_result(key, tenant_id=tenant_id, project_id=project_id)

    def retrieve_command_wait_outcome(
        self,
        command_id: str,
        *,
        tenant_id: Optional[str],
        project_id: Optional[str],
    ) -> Any:
        """Load the parent-wait envelope, the command's result inside it.

        For a caller that knows the child finished (after the result wake):
        raises ``CommandResultMissing`` when nothing is stored.
        """
        key = self._command_key("outcome", command_id, tenant_id)
        return self.retrieve_command_result(key, tenant_id=tenant_id, project_id=project_id)

    def _read_command_result(
        self, key: str, tenant_id: Optional[str], project_id: Optional[str]
    ) -> Tuple[bool, Any, str]:
        """Read and decode the result at ``key``: ``(found, result, resolved_key)``.

        ``found`` is False when the key holds nothing. Data that is stored but
        does not decode or decrypt raises ``RecordUnreadable``; an outage (the
        read or the tenant's key) propagates as itself. A blank tenant or
        project with encryption on raises ``ValueError`` before the read.
        """
        tenant_id, project_id = self._aad_scope(tenant_id, project_id, EncryptionContext.COMMAND_RESULT.value)
        start_time = time.time()
        redis_start = time.time()
        data, key = self._get_bytes(key, tenant_id)
        redis_time = (time.time() - redis_start) * 1000  # Convert to ms
        if not data:
            return False, None, key
        data_bytes = cast(bytes, data)
        # Deserialize MsgPack data
        deserialize_start = time.time()
        storage_data = _unpack_storage(data_bytes, EncryptionContext.COMMAND_RESULT.value, key, tenant_id)
        deserialize_time = (time.time() - deserialize_start) * 1000  # Convert to ms

        metadata = storage_data.get("metadata", {}) or {}

        extract_start = time.time()
        decrypt_result = self._decrypt_storage_payload(
            storage_data,
            tenant_id,
            _command_id_of(key, ("outcome", "result")),
            context=EncryptionContext.COMMAND_RESULT.value,
            payload_field="result",
            project_id=project_id,
            key=key,
        )
        result = decrypt_result["payload"]
        metadata = decrypt_result["metadata"] or metadata
        decrypt_time = decrypt_result["decryption_time_ms"]
        is_encrypted = decrypt_result["encrypted"]
        extract_time = 0 if is_encrypted else (time.time() - extract_start) * 1000

        logger.info(
            "Retrieved command result from Redis",
            key=key,
            command_id=metadata.get("command_id"),
            result_type=metadata.get("result_type"),
            data_size_bytes=len(data_bytes),
            timing_ms={
                "total": round((time.time() - start_time) * 1000, 2),
                "redis_operation": round(redis_time, 2),
                "deserialization": round(deserialize_time, 2),
                "data_extraction": round(extract_time, 2),
                "decryption": round(decrypt_time, 2)
            },
            encrypted=is_encrypted,
            tenant_id=decrypt_result["tenant_id"]
        )
        return True, result, key

    def find_command_result(
        self, key: str, *, tenant_id: Optional[str], project_id: Optional[str]
    ) -> Any:
        """The result stored at ``key``, or ``None`` when nothing is stored there.

        Args:
            key: Redis key to read
            tenant_id: The command's tenant (bound into the AAD; required with encryption on)
            project_id: The command's project (bound into the AAD; required with encryption on)

        Raises:
            RecordUnreadable: The key holds data that does not decode or decrypt
        """
        _found, result, _key = self._read_command_result(key, tenant_id, project_id)
        return result

    def retrieve_command_result(
        self, key: str, *, tenant_id: Optional[str], project_id: Optional[str]
    ) -> Any:
        """The result stored at ``key``; the caller knows it was written.

        Args:
            key: Redis key to read
            tenant_id: The command's tenant (bound into the AAD; required with encryption on)
            project_id: The command's project (bound into the AAD; required with encryption on)

        Raises:
            CommandResultMissing: Nothing is stored at the key (never written, or expired)
            RecordUnreadable: The key holds data that does not decode or decrypt
        """
        found, result, resolved_key = self._read_command_result(key, tenant_id, project_id)
        if not found:
            logger.error("Command result not found or expired", key=resolved_key)
            raise CommandResultMissing(f"Command result not found or expired: {resolved_key}")
        return result

    def store_command_metadata(
        self, 
        command_id: str,
        command_type: str,
        task_id: str,
        tenant_id: str,
        project_id: str,
        principal_id: str = "",
        conversation_id: str = "",
        parent_command_id: Optional[str] = None,
        triggered_by: Optional[str] = None,
        worker_id: Optional[str] = None,
        status: str = "created",
        duration_ms: Optional[int] = None,
        **additional_metadata
    ) -> str:
        """
        Store command metadata for debugging and flow tracking.
        
        Args:
            command_id: Unique command identifier
            command_type: Type of command
            task_id: Task ID this command belongs to
            conversation_id: Conversation ID
            parent_command_id: Parent command that triggered this one
            triggered_by: What triggered this command
            worker_id: Worker that executed this command
            status: Command status
            duration_ms: Command execution duration in milliseconds
            **additional_metadata: Additional metadata to store
            
        Returns:
            Redis key where metadata was stored
        """
        try:
            metadata = {
                "command_id": command_id,
                "command_type": command_type,
                "task_id": task_id,
                "conversation_id": conversation_id,
                "created_at": datetime.utcnow().isoformat(),
                "parent_command_id": parent_command_id,
                "triggered_by": triggered_by,
                "worker_id": worker_id,
                "status": status,
                "duration_ms": duration_ms,
                "tenant_id": tenant_id,
                "project_id": project_id,
                "principal_id": principal_id,
                **additional_metadata
            }
            
            key = self._command_key("meta", command_id, tenant_id)
            
            ttl = self.default_ttl
            
            tenant_id_s = normalize_tenant_id(tenant_id)
            project_id_s = (project_id or "").strip()
            if not tenant_id_s:
                raise ValueError("tenant_id is required for cmd:meta encryption")
            if not project_id_s:
                raise ValueError("project_id is required for cmd:meta encryption")
            if not self._enable_encryption or not self._encryption_service:
                raise RuntimeError("Encryption is required for cmd:meta storage but encryption service is not available")

            # Keep minimal routing/ops fields plaintext; encrypt the rest into `_envelope`.
            plaintext: Dict[str, Any] = {
                k: v for k, v in metadata.items() if k in _CMD_META_PLAINTEXT_KEYS and v is not None
            }
            sensitive: Dict[str, Any] = {
                k: v for k, v in metadata.items() if k not in _CMD_META_PLAINTEXT_KEYS and v is not None
            }

            envelope = envelope_encrypt_bytes(
                payload_bytes=json.dumps(sensitive, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8", errors="ignore"),
                tenant_id=tenant_id_s,
                encryption_service=self._encryption_service,
                context=EncryptionContext.CMD_META.value,
                aad=compute_cmd_meta_aad(command_id=command_id, tenant_id=tenant_id_s, project_id=project_id_s),
            ).envelope

            mapping: Dict[str, Any] = {k: str(v) for k, v in plaintext.items() if v is not None}
            mapping["_envelope"] = json_dumps_compact(envelope)

            # One round trip for the row and its lifetime.
            pipe = self._io.pipeline(transaction=False)
            pipe.hset(key, mapping=mapping)
            pipe.expire(key, ttl)
            pipe.execute()
            
            logger.info(
                "Stored command metadata",
                command_id=command_id,
                command_type=command_type,
                task_id=task_id,
                ttl_seconds=ttl
            )
            
            return key
            
        except Exception as e:
            logger.error(
                "Failed to store command metadata",
                command_id=command_id,
                error=str(e),
                exc_info=True
            )
            raise RuntimeError(f"Failed to store command metadata: {e}") from e
    
    def update_command_metadata(
        self,
        command_id: str,
        **updates
    ) -> None:
        """
        Update existing command metadata.
        
        Args:
            command_id: Command ID to update
            **updates: Fields to update
        """
        try:
            tenant_hint = normalize_tenant_id(updates.get("tenant_id"))
            key, existing = self._resolve_cmd_meta_key(command_id, tenant_hint)
            if not existing:
                logger.warning("Command metadata not found for update", command_id=command_id)
                return
            
            normalized = normalize_redis_str_mapping(cast(Dict[Any, Any], existing))

            envelope_json = normalized.get("_envelope") or ""
            if not envelope_json:
                raise RuntimeError("cmd:meta missing _envelope field")
            if not self._enable_encryption or not self._encryption_service:
                raise RuntimeError("Encryption is required for cmd:meta updates but encryption service is not available")

            # Decrypt current sensitive payload: one that does not open raises
            # RecordUnreadable and is never replaced by a fresh one (that would
            # hide it); a KEK outage propagates.
            sensitive_current = envelope_decrypt_json(
                str(envelope_json),
                self._encryption_service,
                context=EncryptionContext.CMD_META.value,
                aad=compute_cmd_meta_aad(
                    command_id=command_id,
                    tenant_id=normalize_tenant_id(normalized.get("tenant_id")),
                    project_id=(normalized.get("project_id") or "").strip(),
                ),
                store=EncryptionContext.CMD_META.value,
                key=key,
                tenant_id=normalized.get("tenant_id"),
            )
            if not isinstance(sensitive_current, dict):
                sensitive_current = {}

            # Apply updates: safe keys stay plaintext; everything else goes to encrypted payload.
            plaintext_updates: Dict[str, Any] = {}
            sensitive_updates: Dict[str, Any] = {}
            for k, v in updates.items():
                if v is None:
                    continue
                if k in _CMD_META_PLAINTEXT_UPDATE_KEYS:
                    plaintext_updates[k] = v
                else:
                    sensitive_updates[k] = v

            sensitive_current.update(sensitive_updates)
            tenant_id = normalize_tenant_id(plaintext_updates.get("tenant_id") or normalized.get("tenant_id"))
            if not tenant_id:
                raise ValueError("tenant_id is required for cmd:meta encryption (update)")

            new_envelope = envelope_encrypt_bytes(
                payload_bytes=json.dumps(sensitive_current, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8", errors="ignore"),
                tenant_id=tenant_id,
                encryption_service=self._encryption_service,
                context=EncryptionContext.CMD_META.value,
                aad=compute_cmd_meta_aad(
                    command_id=command_id,
                    tenant_id=tenant_id,
                    project_id=(plaintext_updates.get("project_id") or normalized.get("project_id") or "").strip(),
                ),
            ).envelope

            mapping: Dict[str, Any] = {k: str(v) for k, v in plaintext_updates.items()}
            mapping["_envelope"] = json_dumps_compact(new_envelope)

            # HSET keeps the row's lifetime, so one round trip writes the fields and reads what is left of it;
            # only a row that had none gets the default.
            pipe = self._io.pipeline(transaction=False)
            pipe.ttl(key)
            pipe.hset(key, mapping=mapping)
            ttl = cast(int, pipe.execute()[0])
            if not ttl or int(ttl) <= 0:
                ttl = self.default_ttl
                self._io.expire(key, ttl)
            
            logger.info(
                "Updated command metadata",
                command_id=command_id,
                updates=list(updates.keys())
            )
            
        except RecordUnreadable:
            raise
        except Exception as e:
            logger.error(
                "Failed to update command metadata",
                command_id=command_id,
                error=str(e),
                exc_info=True
            )
            raise RuntimeError(f"Failed to update command metadata: {e}") from e



# Global instance for easy access
_redis_command_data_manager = None


def get_redis_command_data_manager() -> RedisCommandDataManager:
    """Get global Redis command data manager instance."""
    global _redis_command_data_manager
    if _redis_command_data_manager is None:
        _redis_command_data_manager = RedisCommandDataManager()
    return _redis_command_data_manager


# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


def _drop_for_snapshot() -> bool:
    """It caches the Redis manager it was built with; a restored seat stalled its first dispatch on that."""
    global _redis_command_data_manager
    manager, _redis_command_data_manager = _redis_command_data_manager, None
    return manager is not None


register_snapshot_unsafe("command_data_manager", _drop_for_snapshot)
