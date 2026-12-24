"""
Motet - Vault reads of a tenant KEK while that tenant's Valkey sleeps

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-19

Description:
    A tenant's KEK row is cached in that tenant's own Valkey. When that
    Valkey answers ASLEEP (a tenant Valkey's own start, which needs the KEK
    for its shelf key), the vault reads the row from the record alone: no
    fill, no access count, no write to the sleeping Valkey. The record is
    never older than the copy, so the read never returns an older key than
    the live cache would. Every other row of a sleeping tenant, and any
    other Valkey failure, still raises ``VaultUnavailable``. The same holds
    while the Valkey has no seat record or no map entry (a main host rebuilt
    from its backups starts with an empty map).

Dependencies:
    - tests.fixtures.memory_vault: the vault on a MemoryRedis and the in-memory record
    - tests.fixtures.asleep_valkey: the sleeping tenant's ASLEEP replies
    - motet.core.security: vault_service, encryption_service

Usage:
    pytest tests/unit/core/security/test_vault_kek_while_valkey_asleep.py -q

Notes:
    - The record is the unit conftest's per-test ``MemoryVaultRecord``.
"""

from __future__ import annotations

import base64
from typing import Any, Dict, List

import pytest

from motet.core.security.record_errors import VaultUnavailable
from motet.core.security.vault_service import (
    RECORD_ASLEEP_SOURCE,
    CredentialAccessRequest,
    CredentialScope,
    CredentialType,
    DistributedVaultService,
)
from tests.fixtures.asleep_valkey import AsleepValkey

KEK_ID = "encryption:tenant:acme"


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch) -> DistributedVaultService:
    from motet.core.workers import events as events_module
    from tests.fixtures.memory_vault import memory_vault

    monkeypatch.setattr(events_module.global_bus, "publish", lambda event: None)
    return memory_vault(monkeypatch)[0]


def _key(byte: int) -> Dict[str, str]:
    return {"key": base64.b64encode(bytes([byte]) * 32).decode()}


def _store(vault: DistributedVaultService, credential_id: str, data: Dict[str, Any], tenant_id: str = "acme") -> None:
    assert vault.store_credential(
        credential_id=credential_id, credential_data=data, credential_type=CredentialType.CUSTOM,
        scope=CredentialScope.GLOBAL, principal_id="system",
        tenant_id=tenant_id,
    )


def _read(vault: DistributedVaultService, credential_id: str, tenant_id: str = "acme") -> Any:
    return vault.retrieve_credential(CredentialAccessRequest(
        principal_id="system", tenant_id=tenant_id, credential_key=credential_id,
    ))


def _sleep(vault: DistributedVaultService, *tenants: str) -> AsleepValkey:
    asleep = AsleepValkey(vault.redis, tenants)
    vault.redis = asleep
    return asleep


@pytest.mark.parametrize("cached", [True, False], ids=["copy_in_valkey", "no_copy"])
def test_a_tenant_kek_is_read_from_the_record_while_its_valkey_sleeps(vault, _memory_vault_record, cached) -> None:
    _store(vault, KEK_ID, _key(7))
    if cached:
        assert _read(vault, KEK_ID).credential_data == _key(7)  # the copy is filled while it is awake
    gets = _memory_vault_record.calls["get"]
    asleep = _sleep(vault, "acme")
    before = dict(asleep.inner._data)

    answer = _read(vault, KEK_ID)

    assert answer.success and answer.credential_data == _key(7)
    assert answer.row_source == RECORD_ASLEEP_SOURCE
    assert _memory_vault_record.calls["get"] == gets + 1
    assert asleep.inner._data == before  # no fill and no access count: nothing reached the sleeping Valkey
    assert all("pipeline" in refused for refused in asleep.refused)  # only the one read was tried, and refused


def _down_with(error: Exception) -> type:
    class _Down:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def pipeline(self, *args: Any, **kwargs: Any) -> Any:
            raise error

        def __getattr__(self, name: str) -> Any:
            return getattr(self.inner, name)

    return _Down


def test_a_tenant_kek_is_read_from_the_record_while_its_valkey_is_unmapped(vault, _memory_vault_record) -> None:
    """A main host rebuilt from its backups has an empty map: each Valkey's start needs the KEK before it is mapped."""
    from motet.core.distributed.plane_router import TenantValkeyUnmapped

    _store(vault, KEK_ID, _key(9))
    _store(vault, "service:token", {"value": "x"})
    vault.redis = _down_with(TenantValkeyUnmapped("tenant 'acme' has no Valkey of its own (it is not provisioned)"))(vault.redis)
    answer = _read(vault, KEK_ID)
    assert answer.success and answer.credential_data == _key(9) and answer.row_source == RECORD_ASLEEP_SOURCE
    # Any other row of the tenant waits for its Valkey.
    with pytest.raises(Exception, match="not provisioned"):
        _read(vault, "service:token")


def test_a_tenant_kek_is_read_from_the_record_while_its_valkey_has_no_seat_record(vault, _memory_vault_record) -> None:
    """The start that brings a lost Valkey back opens its volume under this KEK, so the read cannot need the Valkey."""
    from motet.core.distributed.tenant_valkeys import TenantValkeyNotRecorded

    _store(vault, KEK_ID, _key(7))
    _store(vault, "service:token", {"value": "x"})

    class _Down:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def pipeline(self, *args: Any, **kwargs: Any) -> Any:
            raise TenantValkeyNotRecorded("tenant 'acme''s Valkey seat valkey_1 has no record")

        def __getattr__(self, name: str) -> Any:
            return getattr(self.inner, name)

    vault.redis = _Down(vault.redis)
    answer = _read(vault, KEK_ID)
    assert answer.success and answer.credential_data == _key(7) and answer.row_source == RECORD_ASLEEP_SOURCE
    # Any other row of the tenant waits for its Valkey.
    with pytest.raises(Exception, match="has no record"):
        _read(vault, "service:token")


def test_a_kept_kek_version_is_read_the_same_way(vault) -> None:
    _store(vault, KEK_ID + ":v1", _key(3))
    _sleep(vault, "acme")
    assert _read(vault, KEK_ID + ":v1").credential_data == _key(3)


def test_the_encryption_service_gets_a_sleeping_tenants_kek_and_mints_none(vault, _memory_vault_record) -> None:
    from motet.core.security.encryption_service import EncryptionService

    first = EncryptionService(vault_service=vault).get_tenant_key("acme")  # minted while awake
    _sleep(vault, "acme")
    puts = _memory_vault_record.calls.get("put", 0)

    assert EncryptionService(vault_service=vault).get_tenant_key("acme") == first  # another process, cold cache
    assert _memory_vault_record.calls.get("put", 0) == puts  # no second KEK


def test_a_sleeping_tenants_other_rows_are_not_served_from_the_record(vault, _memory_vault_record) -> None:
    _store(vault, "zoom_oauth", {"token": "t1"})
    _sleep(vault, "acme")
    gets = _memory_vault_record.calls["get"]

    with pytest.raises(VaultUnavailable):
        _read(vault, "zoom_oauth")
    assert _memory_vault_record.calls["get"] == gets  # its work wakes the Valkey; this read does not go round it


def test_another_tenants_kek_row_is_still_its_own(vault) -> None:
    """The asleep read keeps the caller's home: a caller of one tenant never gets another's KEK."""
    _store(vault, "encryption:tenant:globex", _key(9), tenant_id="globex")
    _sleep(vault, "acme", "globex")
    assert not _read(vault, "encryption:tenant:globex", tenant_id="acme").success
    assert _read(vault, "encryption:tenant:globex", tenant_id="globex").credential_data == _key(9)


def test_a_valkey_failure_that_is_not_asleep_still_raises(vault, monkeypatch: pytest.MonkeyPatch) -> None:
    _store(vault, KEK_ID, _key(7))
    asleep = _sleep(vault, "acme")

    class _Down:
        def __getattr__(self, name: str) -> Any:
            def fail(*args: Any, **kwargs: Any) -> Any:
                raise ConnectionError("Connection refused")
            return fail

    asleep.pipeline = lambda transaction=True: _Down()  # type: ignore[method-assign]
    with pytest.raises(VaultUnavailable):
        _read(vault, KEK_ID)


def test_the_record_read_never_returns_an_older_kek_than_the_copy(vault) -> None:
    """Writes go to the record first and a fill copies only the record: after a rotation the record is the newest."""
    _store(vault, KEK_ID, _key(1))
    assert _read(vault, KEK_ID).credential_data == _key(1)  # the old KEK cached
    stale: Dict[str, Dict[str, Any]] = {
        k: dict(vault.redis.hgetall(k)) for k in ("acme:vault:credential:" + KEK_ID, "acme:vault:metadata:" + KEK_ID)
    }
    _store(vault, KEK_ID + ":v1", _key(1))
    _store(vault, KEK_ID, _key(2))  # the rotation: record first, then the copy goes
    assert not vault.redis.exists("acme:vault:credential:" + KEK_ID)
    assert _read(vault, KEK_ID).credential_data == _key(2)  # awake: the copy is filled from the record

    # Worst case, a copy left stale (its invalidation lost): the asleep read is the record's, the newer key.
    for key, fields in stale.items():
        vault.redis.delete(key)
        vault.redis.hset(key, mapping=fields)
    _sleep(vault, "acme")
    assert _read(vault, KEK_ID).credential_data == _key(2)


def test_a_kek_stored_while_its_valkey_sleeps_is_in_the_record_and_read_back(vault, _memory_vault_record) -> None:
    """A KEK minted while the Valkey sleeps reaches the record; the copy's invalidation is what fails."""
    from motet.core.security.encryption_service import EncryptionService

    _sleep(vault, "acme")
    key = EncryptionService(vault_service=vault).get_tenant_key("acme")
    assert vault.record.exists("acme", KEK_ID)
    assert EncryptionService(vault_service=vault).get_tenant_key("acme") == key
    refused: List[str] = vault.redis.refused
    assert refused  # the copy was never written while it slept
