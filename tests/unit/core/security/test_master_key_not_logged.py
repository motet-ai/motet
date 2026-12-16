"""
Motet - Vault master key log exposure tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-05

Description:
    Checks that building an ``EncryptionService`` logs nothing derived from
    ``MOTET_VAULT_MASTER_KEY``. The master key is a passphrase stretched by
    PBKDF2 in the vault service; a plain SHA-256 of it in a log line would
    let anyone holding the logs test guesses at SHA-256 speed.

Dependencies:
    - structlog.testing: captures structured log events
    - motet.core.security.encryption_service: service under test

Usage:
    pytest tests/unit/core/security/test_master_key_not_logged.py -q

Notes:
    - Uses a mock vault so no vault backend or Valkey is needed.
"""

import hashlib
from unittest.mock import Mock

import structlog

from motet.core.security import encryption_service as enc_mod
from motet.core.security.vault_service import DistributedVaultService


def test_encryption_service_logs_nothing_derived_from_master_key(monkeypatch) -> None:
    key = "correct horse battery staple"
    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", key)
    monkeypatch.delenv("MOTET_VAULT_RESOLVE_URL", raising=False)

    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    with structlog.testing.capture_logs() as logs:
        enc_mod.EncryptionService(vault_service=Mock(spec=DistributedVaultService))

    rendered = repr(logs)
    assert digest not in rendered
    assert digest[:16] not in rendered
    assert key not in rendered
    assert not any("fingerprint" in str(entry.get("event", "")) for entry in logs)
