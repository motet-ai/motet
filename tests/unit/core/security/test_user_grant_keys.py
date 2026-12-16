"""
Motet - User grant keys: custody in the platform vault

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Pins the signing key's custody: only a whole-fleet (platform) process
    loads it; the first key is created only when asked; a missing key with
    create=False raises; the ring is cached and re-read after its TTL; a
    rotation keeps the replaced key verifying; the row is a platform row
    (no tenant), under a platform-private id.

Dependencies:
    - motet.core.security.user_grant_keys, motet.core.security.user_grants

Usage:
    pytest tests/unit/core/security/test_user_grant_keys.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest

from motet.core.distributed.tenant_keys import is_platform_private_credential
from motet.core.security import user_grant_keys as keys
from motet.core.security.user_grants import UserGrantError, mint_user_grant, verify_user_grant

pytestmark = pytest.mark.unit


class _Vault:
    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.stores: list = []
        self.reads = 0

    def retrieve_credential(self, request: Any) -> Any:
        self.reads += 1
        data: Optional[Dict[str, Any]] = self.rows.get(request.credential_key)
        return SimpleNamespace(success=data is not None, credential_data=data,
                               error_message=None if data is not None else f"Credential not found: {request.credential_key}")

    def store_credential(self, **kwargs: Any) -> bool:
        self.stores.append(kwargs)
        self.rows[kwargs["credential_id"]] = dict(kwargs["credential_data"])
        return True


@pytest.fixture(autouse=True)
def _platform(monkeypatch: pytest.MonkeyPatch) -> None:
    keys.reset_grant_key_cache()
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
    yield
    keys.reset_grant_key_cache()


def test_the_key_is_a_platform_private_row_created_only_when_asked() -> None:
    vault = _Vault()
    with pytest.raises(UserGrantError) as err:
        keys.grant_key_ring(vault=vault)
    assert err.value.reason == "no_signing_key" and vault.stores == []
    ring = keys.grant_key_ring(vault=vault, create=True)
    (stored,) = vault.stores
    assert stored["credential_id"] == keys.USER_GRANT_KEY_CREDENTIAL_ID and stored["tenant_id"] is None
    assert is_platform_private_credential(stored["credential_id"])
    assert "BEGIN PRIVATE KEY" in stored["credential_data"]["active_pem"] and stored["credential_data"]["previous"] == []
    grant = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r1")
    verify_user_grant(grant, keys.grant_jwks(vault=vault), tenant_id="acme")


def test_a_seat_never_loads_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)
    vault = _Vault()
    with pytest.raises(UserGrantError) as err:
        keys.grant_key_ring(vault=vault, create=True)
    assert err.value.reason == "not_platform" and vault.reads == 0


def test_the_ring_is_cached_then_re_read() -> None:
    vault = _Vault()
    first = keys.grant_key_ring(vault=vault, create=True, now=0.0)
    reads = vault.reads
    assert keys.grant_key_ring(vault=vault, now=30.0) is first and vault.reads == reads
    assert keys.grant_key_ring(vault=vault, now=61.0).kid == first.kid and vault.reads == reads + 1


def test_a_rotation_keeps_grants_signed_before_it_verifying() -> None:
    vault = _Vault()
    old = keys.grant_key_ring(vault=vault, create=True)
    before = mint_user_grant(old, tenant_id="acme", principal_id="u1", root="r1")
    new = keys.rotate_grant_signing_key(vault=vault)
    assert new.kid != old.kid
    jwks = keys.grant_jwks(vault=vault)
    assert sorted(k["kid"] for k in jwks["keys"]) == sorted([old.kid, new.kid])
    verify_user_grant(before, jwks)
    verify_user_grant(mint_user_grant(new, tenant_id="acme", principal_id="u1", root="r2"), jwks)


def test_the_default_vault_is_the_platform_vault_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """dev-ec2 2026-09-26: the default path imported a name the vault module does not have."""
    from motet.core.security import vault_service

    built = []

    class _Service(_Vault):
        def __init__(self) -> None:
            super().__init__()
            built.append(self)

    monkeypatch.setattr(vault_service, "DistributedVaultService", _Service)
    monkeypatch.setattr(keys, "_vault_service", None)
    ring = keys.grant_key_ring(create=True)  # no vault passed: the real accessor
    assert len(built) == 1 and keys.grant_key_ring().kid == ring.kid and len(built) == 1
