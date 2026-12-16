"""
Motet - Sealed JSON Read Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    ``envelope_decrypt_json`` is the read path for a sealed JSON record. A
    record that opens returns its value (from the envelope dict or its JSON
    text). A record that is there but does not open (wrong AAD, a missing or
    malformed envelope, plaintext that is not UTF-8 or not JSON) raises
    ``RecordUnreadable`` and logs ``stored_record_unreadable`` once. An
    outage (a KEK that could not be fetched) propagates as the plain
    ``EncryptionError`` it is. The encrypted payload store's ``decrypt_json``
    follows the same rule for a payload that is not JSON.

Dependencies:
    - pytest, structlog.testing.capture_logs
    - motet.core.security.envelope_helper: helper under test
    - tests.unit.core.artifacts.test_s3_artifact_store: key-wrapping double

Usage:
    pytest tests/unit/core/security/test_envelope_decrypt_json.py -q
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from structlog.testing import capture_logs

from motet.core.security.encryption_service import EncryptionError
from motet.core.security.envelope_helper import envelope_decrypt_json, envelope_encrypt_bytes
from motet.core.security.record_errors import RecordUnreadable
from tests.unit.core.artifacts.test_s3_artifact_store import DummyEncryptionService

pytestmark = pytest.mark.unit

SERVICE = DummyEncryptionService()
AAD = b"record-aad"


class _KekUnavailable(DummyEncryptionService):
    """Wraps like the double; unwrapping fails the way a KEK fetch outage does."""

    def unwrap_key(self, wrapped_blob: Dict[str, Any]) -> bytes:
        raise EncryptionError("KEK fetch failed: vault unreachable")


def _sealed(payload: bytes) -> Dict[str, Any]:
    return envelope_encrypt_bytes(payload_bytes=payload, tenant_id="acme", encryption_service=SERVICE,
                                  context="t", aad=AAD).envelope


def _read(envelope: Any, *, service: Any = SERVICE, aad: bytes = AAD) -> Any:
    return envelope_decrypt_json(envelope, service, context="t", aad=aad, store="unit", key="rec:1", tenant_id="acme")


def _unreadable_lines(logs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [e for e in logs if e["event"] == "stored_record_unreadable"]


def test_a_sealed_json_record_opens_from_the_dict_or_its_json_text() -> None:
    envelope = _sealed(json.dumps({"name": "café", "n": 1}).encode("utf-8"))
    assert _read(envelope) == {"name": "café", "n": 1}
    assert _read(json.dumps(envelope)) == {"name": "café", "n": 1}


def test_a_wrong_aad_is_unreadable_and_logged_once() -> None:
    envelope = _sealed(b'{"a": 1}')
    with capture_logs() as logs, pytest.raises(RecordUnreadable) as raised:
        _read(envelope, aad=b"other-aad")
    assert (raised.value.store, raised.value.key, raised.value.tenant_id) == ("unit", "rec:1", "acme")
    assert "wrong key or AAD" in raised.value.reason
    (line,) = _unreadable_lines(logs)
    assert line["log_level"] == "error" and line["key"] == "rec:1"


def test_a_kek_outage_propagates_as_itself() -> None:
    envelope = _sealed(b'{"a": 1}')
    with capture_logs() as logs, pytest.raises(EncryptionError) as raised:
        _read(envelope, service=_KekUnavailable())
    assert not isinstance(raised.value, RecordUnreadable)
    assert "KEK fetch failed" in str(raised.value)
    assert _unreadable_lines(logs) == []


@pytest.mark.parametrize(
    "plaintext",
    [b"not json", b'{"a": 1', b'{"name": "caf\xe9"}'],
    ids=["not-json", "truncated-json", "not-utf8"],
)
def test_plaintext_that_is_not_utf8_json_is_unreadable(plaintext: bytes) -> None:
    with pytest.raises(RecordUnreadable):
        _read(_sealed(plaintext))


@pytest.mark.parametrize("envelope", [None, "", "{not json", "[1, 2]", {}], ids=["none", "empty", "bad-json",
                                                                               "not-object", "empty-dict"])
def test_a_missing_or_malformed_envelope_is_unreadable(envelope: Any) -> None:
    with pytest.raises(RecordUnreadable):
        _read(envelope)


def test_the_payload_store_decrypt_json_treats_a_non_json_payload_as_unreadable() -> None:
    from motet.core.security.encrypted_payload_store import IsolationContext, SyncEncryptedPayloadStore
    from tests.fixtures.memory_redis import MemoryRedis

    redis = MemoryRedis()
    store = SyncEncryptedPayloadStore("unit", redis_client=redis, encryption_service=SERVICE)
    isolation = IsolationContext(tenant_id="acme", project_id="default")
    store.put_bytes(key="acme:art:1", payload=b"\xff\xfe not text", isolation=isolation, context="tool_artifact")
    store.put_bytes(key="acme:art:2", payload=b'{"ok": true}', isolation=isolation, context="tool_artifact")

    assert store.decrypt_json(key="acme:art:2", data=redis.hgetall("acme:art:2"), isolation=isolation,
                              context="tool_artifact") == {"ok": True}
    with pytest.raises(RecordUnreadable) as raised:
        store.decrypt_json(key="acme:art:1", data=redis.hgetall("acme:art:1"), isolation=isolation,
                           context="tool_artifact")
    assert raised.value.store == "artifact" and raised.value.key == "acme:art:1"
