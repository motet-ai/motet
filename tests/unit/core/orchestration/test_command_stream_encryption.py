"""
Motet - Command Stream Encryption Tests

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    Unit tests for ADR-0056 command streaming encryption. Ensures that
    MotetContext.stream_event() writes encrypted-only payload fields into Redis Streams.

Dependencies:
    - pytest: test runner
    - unittest.mock: patching the encryption service
    - tests.fixtures.memory_redis: in-memory Valkey the stream is written to

Usage:
    pytest tests/unit/core/orchestration/test_command_stream_encryption.py
"""

from __future__ import annotations

import base64
import os
from typing import Any, Dict
from unittest.mock import patch

from motet.core.commands.decorator import MotetContext
from tests.fixtures.memory_redis import MemoryRedis


class DummyEncryptionService:
    """Minimal KEK wrapper used by envelope_helper (wrap/unwrap only)."""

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

def test_stream_event_writes_encrypted_envelope_not_plaintext():
    # MotetContext wraps the injected client in the portal-aware facade;
    # off-portal calls delegate to it, so read the stream back from it.
    redis = MemoryRedis()
    ctx = MotetContext(
        redis=redis,
        task_id="task-1",
        command_id="cmd-1",
        tenant_id="tenant-a",
        project_id="motet-a",
    )

    # Token events are buffered; force an immediate flush by shrinking the buffer size.
    os.environ["MOTET_STREAM_TOKEN_MAX_CHARS"] = "1"

    with patch("motet.core.security.encryption_service.get_encryption_service", return_value=DummyEncryptionService()):
        ctx.stream_event("token", data="secret-token")

    entries = redis.xrange(ctx.stream_key)
    assert len(entries) == 1
    fields = entries[0][1]

    assert fields["event"] == "token"
    assert "_envelope" in fields
    assert "data" not in fields  # no plaintext token


def test_stream_event_writes_parent_agent_id_plaintext():
    redis = MemoryRedis()
    ctx = MotetContext(
        redis=redis,
        task_id="task-1",
        command_id="cmd-1",
        tenant_id="tenant-a",
        project_id="motet-a",
        metadata={
            "agent_id": "core.default.spawn-1",
            "parent_agent_id": "core.default",
        },
    )
    os.environ["MOTET_STREAM_TOKEN_MAX_CHARS"] = "1"

    with patch(
        "motet.core.security.encryption_service.get_encryption_service",
        return_value=DummyEncryptionService(),
    ):
        ctx.stream_event("token", data="secret-token")

    fields = redis.xrange(ctx.stream_key)[0][1]
    assert fields["agent_id"] == "core.default.spawn-1"
    assert fields["parent_agent_id"] == "core.default"
    assert "data" not in fields


