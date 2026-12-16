"""
Motet - Schedule storage encryption tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    A schedule's sensitive fields (``metadata``, ``last_error``) are sealed in the record row under the tenant's key,
    read back decrypted, and sealed again when a run records its error.

Dependencies:
    - motet.core.orchestration.scheduling.storage: ScheduleStorage
    - tests.fixtures.memory_catalog.MemoryScheduleRecord, tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/integration/security/test_schedule_storage_encryption.py -q

Notes:
    - A dummy key service stands in for the vault's KEK wrap.
"""

import base64
from datetime import datetime, timezone
from typing import Any, Dict

from motet.core.orchestration.scheduling.models import ScheduleMetadata, ScheduleStatus, ScheduleType
from motet.core.orchestration.scheduling.storage import ScheduleStorage
from tests.fixtures.memory_catalog import MemoryScheduleRecord
from tests.fixtures.memory_redis import MemoryRedis


class DummyEncryptionService:
    """Lightweight encryption wrapper used to bypass Vault for tests."""

    def wrap_key(self, dek: bytes, tenant_id: str) -> Dict[str, Any]:
        return {
            "wrapped_key": base64.b64encode(dek).decode("utf-8"),
            "iv": base64.b64encode(b"0123456789ab").decode("utf-8"),
            "tenant_id": tenant_id,
            "encryption_version": "aes-256-gcm-v1",
        }

    def unwrap_key(self, wrapped_blob: Dict[str, Any]) -> bytes:
        return base64.b64decode(wrapped_blob["wrapped_key"])

    def get_tenant_key(self, tenant_id: str) -> bytes:
        """A stable tenant key (what a term index key derives from)."""
        import hashlib

        return hashlib.sha256(f"kek:{tenant_id}".encode("utf-8")).digest()

def _storage() -> ScheduleStorage:
    storage = ScheduleStorage.__new__(ScheduleStorage)
    storage._record = MemoryScheduleRecord()
    storage._redis = MemoryRedis()
    storage._encryption_service = DummyEncryptionService()
    return storage


def _build_schedule(**overrides: Any) -> ScheduleMetadata:
    defaults = dict(
        schedule_id="sch-123",
        command_id="cmd-123",
        command_type="agent_turn",
        schedule_type=ScheduleType.DELAYED,
        scheduled_at=datetime.now(timezone.utc),
        tenant_id="tenant-abc",
        created_by="principal-xyz",
        metadata={"original_command_data": {"foo": "bar"}},
        last_error="previous failure",
    )
    defaults.update(overrides)
    return ScheduleMetadata(**defaults)


def test_store_schedule_encrypts_sensitive_fields() -> None:
    storage = _storage()
    assert storage.store_schedule(_build_schedule()) is True

    fields = storage.record.rows["sch-123"].fields
    assert fields["metadata"] is None
    assert fields["last_error"] is None
    envelope = fields["_sensitive_envelope"]
    assert envelope["encrypted"] is True
    assert envelope["encryption_mode"] == "envelope-v1"
    assert "dek" in envelope
    assert "foo" not in str(fields) and "previous failure" not in str(fields)


def test_retrieve_schedule_decrypts_sensitive_fields() -> None:
    storage = _storage()
    storage.store_schedule(_build_schedule(
        metadata={"original_command_data": {"messages": ["hello"]}},
        last_error="timeout",
    ))

    loaded = storage.retrieve_schedule("sch-123")
    assert isinstance(loaded, ScheduleMetadata)
    assert loaded.metadata == {"original_command_data": {"messages": ["hello"]}}
    assert loaded.last_error == "timeout"
    assert loaded.status == ScheduleStatus.ACTIVE

    plain = storage.retrieve_schedule("sch-123", decrypt_sensitive=False)
    assert plain.metadata == {} and plain.last_error is None


def test_a_run_seals_its_error_again() -> None:
    storage = _storage()
    storage.store_schedule(_build_schedule(last_error=None))
    schedule = storage.retrieve_schedule("sch-123")
    schedule.record_failure("secret token leaked in an error")

    assert storage.record_run(schedule)

    fields = storage.record.rows["sch-123"].fields
    assert "secret token" not in str(fields)
    reloaded = storage.retrieve_schedule("sch-123")
    assert reloaded.last_error == "secret token leaked in an error"
    assert reloaded.metadata == {"original_command_data": {"foo": "bar"}}
    assert reloaded.consecutive_failures == 1
