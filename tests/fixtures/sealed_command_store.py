"""
Motet - Sealed command store fixture: real command envelopes that do not open

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    A ``RedisCommandDataManager`` over an in-memory binary key store, with
    real AES-GCM envelopes under a stand-in key service, so a reader of a
    command's sealed data, result, outcome or metadata can be handed each
    case it must tell apart:

    - absent: nothing at the key;
    - wrong AAD: another command's sealed blob moved under this command's
      key (``misplace``), so the AAD names the other command;
    - wrong key: the tenant's key changed under the stored DEK
      (``rekey``), so the AES-GCM tag fails;
    - malformed: bytes that are not MsgPack (``corrupt``);
    - outage: the tenant's key cannot be fetched (``outage``), which must
      propagate as ``EncryptionError``, never as unreadable.

Dependencies:
    - motet.core.distributed.redis_command_data_manager: the reader under test
    - motet.core.security.encryption_service: ``EncryptionError`` for the outage

Usage:
    from tests.fixtures.sealed_command_store import SealedCommandStore

    store = SealedCommandStore()
    store.put_outcome("cmd-1", {"status": "completed", "result": {}})
    store.misplace("outcome", "cmd-1", "cmd-2")       # cmd-2 now holds cmd-1's blob
    store.manager.find_command_wait_outcome("cmd-2", tenant_id="acme", project_id="default")  # RecordUnreadable
    monkeypatch.setattr(
        "motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
        lambda: store.manager,
    )

Notes:
    - ``BinaryKV`` keeps bytes as bytes (``MemoryRedis`` is a decoded,
      string-only client, which would mangle MsgPack).
    - The key service wraps a DEK as itself (base64); ``rekey`` makes every
      unwrap return another 32-byte key, as a rotated KEK that still
      "opens" would, so the failure is the envelope's tag.
"""

from __future__ import annotations

import base64
import hashlib
import os
from typing import Any, Dict, Optional, Tuple

from motet.core.distributed.redis_command_data_manager import RedisCommandDataManager
from motet.core.distributed.tenant_keys import tenant_key
from motet.core.security.encryption_service import EncryptionError

TENANT = "acme"
PROJECT = "default"


class BinaryKV:
    """The few binary-safe Redis calls the command data manager makes."""

    def __init__(self) -> None:
        self.data: Dict[str, Any] = {}
        self.ttls: Dict[str, int] = {}

    def setex(self, key: str, seconds: int, value: Any) -> bool:
        self.data[key] = value
        self.ttls[key] = int(seconds)
        return True

    def get(self, key: str) -> Optional[bytes]:
        value = self.data.get(key)
        return value if isinstance(value, (bytes, str)) else None

    def hset(self, key: str, mapping: Dict[str, Any]) -> int:
        self.data.setdefault(key, {}).update({k: str(v) for k, v in mapping.items()})
        return len(mapping)

    def hgetall(self, key: str) -> Dict[str, str]:
        value = self.data.get(key)
        return dict(value) if isinstance(value, dict) else {}

    def ttl(self, key: str) -> int:
        return self.ttls.get(key, -1)

    def expire(self, key: str, seconds: int) -> bool:
        self.ttls[key] = int(seconds)
        return True


class KeyService:
    """Wraps a DEK as itself; ``rekeyed`` or ``down`` change what unwrap does."""

    def __init__(self) -> None:
        self.rekeyed = False
        self.down = False

    def wrap_key(self, dek: bytes, tenant_id: str) -> Dict[str, Any]:
        return {"wrapped_key": base64.b64encode(dek).decode("ascii"), "iv": base64.b64encode(b"0" * 12).decode(),
                "tenant_id": tenant_id, "encryption_version": "aes-256-gcm-v1"}

    def unwrap_key(self, wrapped_blob: Dict[str, Any]) -> bytes:
        if self.down:
            raise EncryptionError(f"Failed to fetch KEK for tenant {wrapped_blob.get('tenant_id')}: connection refused")
        if self.rekeyed:
            return os.urandom(32)
        return base64.b64decode(wrapped_blob["wrapped_key"])

    def get_tenant_key(self, tenant_id: str) -> bytes:
        """A stable 32-byte tenant key (what a term index key derives from); ``down`` is an outage."""
        if self.down:
            raise EncryptionError(f"Failed to fetch KEK for tenant {tenant_id}: connection refused")
        return hashlib.sha256(f"kek:{tenant_id}".encode("utf-8")).digest()

    def derivation_key(self, tenant_id: str) -> Tuple[int, bytes]:
        """``(1, the tenant key)``: search keys derive from it."""
        return 1, self.get_tenant_key(tenant_id)


class SealedCommandStore:
    """A command data manager whose stored blobs a test can misplace, rekey or corrupt."""

    def __init__(self) -> None:
        self.kv = BinaryKV()
        self.keys = KeyService()
        manager = object.__new__(RedisCommandDataManager)
        manager.redis = self.kv  # type: ignore[assignment]
        manager.default_ttl = 3600
        manager._enable_encryption = True
        manager._encryption_service = self.keys  # type: ignore[assignment]

        def _get_bytes(key: str, tenant_id: Optional[str] = None) -> Tuple[Optional[bytes], str]:
            tid = (tenant_id or "").strip()
            if tid:
                key = tenant_key(tid, key)
            return self.kv.get(key), key

        manager._get_bytes = _get_bytes  # type: ignore[method-assign]
        self.manager = manager

    # --- writing real blobs ---

    def put_outcome(self, command_id: str, envelope: Dict[str, Any], *, tenant: str = TENANT,
                    project: str = PROJECT) -> str:
        return self.manager.store_command_wait_outcome(command_id, envelope, tenant_id=tenant, project_id=project)

    def put_result(self, command_id: str, result: Any, *, tenant: str = TENANT, project: str = PROJECT) -> str:
        return self.manager.store_command_result(command_id, result, tenant_id=tenant, project_id=project)

    def put_data(self, command_id: str, data: Dict[str, Any], *, tenant: str = TENANT,
                 project: str = PROJECT) -> str:
        return self.manager.store_command_data(command_id, data, tenant_id=tenant, project_id=project)

    # --- making them not open ---

    def key(self, kind: str, command_id: str, tenant: str = TENANT) -> str:
        return tenant_key(tenant, f"cmd:{kind}:{command_id}")

    def misplace(self, kind: str, from_id: str, to_id: str, tenant: str = TENANT) -> None:
        """Put ``from_id``'s sealed blob under ``to_id``'s key: its AAD names ``from_id``."""
        self.kv.data[self.key(kind, to_id, tenant)] = self.kv.data[self.key(kind, from_id, tenant)]

    def corrupt(self, kind: str, command_id: str, tenant: str = TENANT) -> None:
        self.kv.data[self.key(kind, command_id, tenant)] = b"\xff not msgpack \xff"

    def rekey(self) -> None:
        """Every stored DEK now unwraps to another key (the tag fails)."""
        self.keys.rekeyed = True

    def outage(self) -> None:
        """The tenant's key cannot be fetched."""
        self.keys.down = True


__all__ = ["BinaryKV", "KeyService", "PROJECT", "SealedCommandStore", "TENANT"]
