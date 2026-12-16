"""
Motet - MotetMCPClient list_tools Encryption Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Unit tests ensuring MCP tools/list requests are published to Redis Streams using
    encrypted-only payloads. This prevents regressions where list_tools()
    accidentally publishes plaintext `message_data` while consumers expect `_envelope`.

Dependencies:
    - pytest: test runner
    - unittest.mock: patching dependencies
    - motet.core.mcp.client: class under test

Usage:
    pytest tests/unit/core/mcp/client/test_client_list_tools_encrypted.py

Notes:
    - FakeRedisClient records the last XADD; DummyEncryptionService is a
      base64 wrap / unwrap stand-in for the KEK service, patched in through
      get_encryption_service.
    - _wait_for_response_sync is patched to return at once and the seat's
      link is a stand-in (``_seat_link``); only the published fields are
      asserted (request_id present for AAD binding, _envelope present, no
      message_data), the stream's routing prefix (the seat's id) and the
      XADD trim arguments.
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any, Dict, Optional
from unittest.mock import patch

import pytest

from motet.core.mcp.client import MotetMCPClient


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

class FakeRedisClient:
    def __init__(self) -> None:
        self.last_xadd_stream: Optional[str] = None
        self.last_xadd_fields: Optional[Dict[str, Any]] = None
        self.last_xadd_kwargs: Dict[str, Any] = {}

    def xadd(self, stream: str, fields: Dict[str, Any], **kwargs: Any) -> str:
        self.last_xadd_stream = stream
        self.last_xadd_fields = fields
        self.last_xadd_kwargs = kwargs
        return "0-1"


def _seat_link(*args: Any, **kwargs: Any) -> Any:
    """The link of the seat that serves the instance: its id is the streams' routing prefix."""
    return SimpleNamespace(routing_prefix="mcp_seat1", reads=lambda: True)


def test_list_tools_publishes_encrypted_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_redis = FakeRedisClient()
    client = MotetMCPClient(client_id="mcp-client-test")
    monkeypatch.setattr(MotetMCPClient, "_seat_link", staticmethod(_seat_link))

    with patch("motet.core.distributed.redis_manager.get_sync_redis_client", return_value=fake_redis), patch(
        "motet.core.security.encryption_service.get_encryption_service", return_value=DummyEncryptionService()
    ), patch.object(MotetMCPClient, "_wait_for_response_sync", return_value={"tools": []}):
        result = client.list_tools(
            service_id="weather",
            tenant_id="discovery-tenant",
            visibility=None,  # allow heuristic scope
            timeout_seconds=1,
        )

    assert isinstance(result, dict)
    assert fake_redis.last_xadd_fields is not None

    fields = fake_redis.last_xadd_fields
    assert fields.get("message_type") == "requests"
    assert fields.get("service_id") == "weather"
    assert fields.get("request_id")  # included for AAD binding
    assert "_envelope" in fields
    assert "message_data" not in fields  # no plaintext message body
    assert ":mcp_seat1:" in str(fake_redis.last_xadd_stream)  # keyed on the seat that serves the instance


def test_request_xadd_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Request writes trim to the request cap; acknowledged entries are not kept forever."""
    from motet.core.mcp.protocol import STREAM_MAXLEN, StreamType

    fake_redis = FakeRedisClient()
    client = MotetMCPClient(client_id="mcp-client-test")
    monkeypatch.setattr(MotetMCPClient, "_seat_link", staticmethod(_seat_link))

    with patch("motet.core.distributed.redis_manager.get_sync_redis_client", return_value=fake_redis), patch(
        "motet.core.security.encryption_service.get_encryption_service", return_value=DummyEncryptionService()
    ), patch.object(MotetMCPClient, "_wait_for_response_sync", return_value={"tools": []}):
        client.list_tools(service_id="weather", tenant_id="discovery-tenant", timeout_seconds=1)

    assert fake_redis.last_xadd_kwargs == {
        "maxlen": STREAM_MAXLEN[StreamType.REQUESTS],
        "approximate": True,
    }


def test_list_tools_reports_a_seat_that_cannot_be_ensured(monkeypatch: pytest.MonkeyPatch) -> None:
    """A listing whose seat cannot be ensured sends nothing and says why in its result."""
    fake_redis = FakeRedisClient()
    client = MotetMCPClient(client_id="mcp-client-test")

    def _no_seat(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("weather is not installed for discovery-tenant")

    monkeypatch.setattr(MotetMCPClient, "_seat_link", staticmethod(_no_seat))
    with patch("motet.core.distributed.redis_manager.get_sync_redis_client", return_value=fake_redis):
        result = client.list_tools(service_id="weather", tenant_id="discovery-tenant", timeout_seconds=1)
    # list_tools reports failures in the result so discovery can move on.
    assert result["tools"] == []
    assert result["error_type"] == "RuntimeError"
    assert "not installed" in result["error"]
    assert fake_redis.last_xadd_stream is None
