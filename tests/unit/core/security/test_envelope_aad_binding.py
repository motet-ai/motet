"""
Motet - Envelope Encryption AAD Binding Tests

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    Unit tests for AES-GCM AAD binding in envelope encryption (ADR-0056 hardening).
    Ensures decryption fails if the AAD changes (prevents cut-and-paste attacks).

Dependencies:
    - pytest: test runner
    - cryptography: AESGCM is used by implementation

Usage:
    pytest tests/unit/core/security/test_envelope_aad_binding.py
"""

from __future__ import annotations

import base64
from typing import Any, Dict

import pytest

from motet.core.security.envelope_helper import envelope_encrypt_bytes, envelope_decrypt_bytes
from motet.core.security.aad_helpers import compute_command_data_aad, compute_command_result_aad


class DummyEncryptionService:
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

def test_envelope_decrypt_fails_when_aad_mismatch() -> None:
    svc = DummyEncryptionService()
    tenant_id = "tenant-a"
    plaintext = b"hello"

    aad1 = b"scope-1"
    aad2 = b"scope-2"

    enc = envelope_encrypt_bytes(
        payload_bytes=plaintext,
        tenant_id=tenant_id,
        encryption_service=svc,
        context="test",
        aad=aad1,
    )

    ok = envelope_decrypt_bytes(enc.envelope, encryption_service=svc, context="test", aad=aad1)
    assert ok.plaintext == plaintext

    with pytest.raises(Exception):
        envelope_decrypt_bytes(enc.envelope, encryption_service=svc, context="test", aad=aad2)


def test_command_data_aad_binding_prevents_cut_and_paste() -> None:
    svc = DummyEncryptionService()
    tenant_id = "tenant-a"
    plaintext = b"command-data-payload"

    aad_ok = compute_command_data_aad(command_id="cmd-1", tenant_id=tenant_id, project_id="test-project")
    aad_wrong_command = compute_command_data_aad(command_id="cmd-2", tenant_id=tenant_id, project_id="test-project")

    enc = envelope_encrypt_bytes(
        payload_bytes=plaintext,
        tenant_id=tenant_id,
        encryption_service=svc,
        context="command_data",
        aad=aad_ok,
    )

    ok = envelope_decrypt_bytes(enc.envelope, encryption_service=svc, context="command_data", aad=aad_ok)
    assert ok.plaintext == plaintext

    with pytest.raises(Exception):
        envelope_decrypt_bytes(enc.envelope, encryption_service=svc, context="command_data", aad=aad_wrong_command)


def test_command_result_aad_binding_prevents_cut_and_paste() -> None:
    svc = DummyEncryptionService()
    tenant_id = "tenant-a"
    plaintext = b"command-result-payload"

    aad_ok = compute_command_result_aad(command_id="cmd-1", tenant_id=tenant_id, project_id="test-project")
    aad_wrong_tenant = compute_command_result_aad(command_id="cmd-1", tenant_id="tenant-b", project_id="test-project")

    enc = envelope_encrypt_bytes(
        payload_bytes=plaintext,
        tenant_id=tenant_id,
        encryption_service=svc,
        context="command_result",
        aad=aad_ok,
    )

    ok = envelope_decrypt_bytes(enc.envelope, encryption_service=svc, context="command_result", aad=aad_ok)
    assert ok.plaintext == plaintext

    with pytest.raises(Exception):
        envelope_decrypt_bytes(enc.envelope, encryption_service=svc, context="command_result", aad=aad_wrong_tenant)
