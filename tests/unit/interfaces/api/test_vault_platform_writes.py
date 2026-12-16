"""
Motet - Vault API Platform Write Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    The JWT vault endpoints (``POST`` / ``DELETE /api/v1/vault/credentials``)
    write and delete platform-only credentials only for a platform caller.
    Platform-shared ids (``openai_api_key`` and the rest of
    ``PLATFORM_VAULT_CREDENTIAL_IDS``) have one row, ``motet:vault:…``, that
    every tenant reads, and ``platform:…`` ids are the platform's own rows;
    a tenant user may change neither. A platform admin (``motet-admin`` in
    ``operator``) writes them as the platform (no tenant). Tenant KEK ids (``encryption:tenant:…``)
    are refused to every JWT caller. The vault service keeps a no-tenant
    read of a ``platform:…`` id on ``motet:vault:…`` even when a tenant row
    and a locator for that id exist.

Dependencies:
    - motet.interfaces.api.v1.vault: store_credential, delete_credential
    - motet.core.security.vault_service: DistributedVaultService on a
      MemoryRedis, so rows are really encrypted, stored and read back
    - tests.fixtures.memory_redis: MemoryRedis, pin_redis_manager

Usage:
    pytest tests/unit/interfaces/api/test_vault_platform_writes.py -q

Notes:
    - The endpoint functions are called directly with a Principal; the
      vault API's get_vault_service is patched to the MemoryRedis service.
    - The Redis-level read cache is off (a cache write needs a tenant KEK).
"""

from __future__ import annotations

from typing import Optional

import pytest
from fastapi import HTTPException

from motet.core.security.vault_service import (
    CredentialAccessRequest,
    CredentialScope,
    CredentialType,
    DistributedVaultService,
)
from motet.core.types import Principal
from motet.interfaces.api.v1 import vault as vault_api



@pytest.fixture
def stored_vault(monkeypatch: pytest.MonkeyPatch) -> DistributedVaultService:
    """A vault service on an in-memory Redis, wired in as the API's vault."""
    from tests.fixtures.memory_vault import memory_vault

    service, _ = memory_vault(monkeypatch)
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: service)
    return service


def _platform_store(vault: DistributedVaultService, credential_id: str, secret: str) -> None:
    """The platform's own write: in-process, no tenant, empty principal (a global row)."""
    assert vault.store_credential(
        credential_id=credential_id, credential_data={"api_key": secret},
        credential_type=CredentialType.API_KEY, scope=CredentialScope.GLOBAL,
        principal_id="", tenant_id=None,
    )


def _read(vault: DistributedVaultService, credential_id: str, tenant_id: Optional[str]):
    response = vault.retrieve_credential(CredentialAccessRequest(
        principal_id="reader", tenant_id=tenant_id, credential_key=credential_id,
    ))
    return response.credential_data


def _store_request(credential_id: str, secret: str = "sk-attacker") -> vault_api.StoreCredentialRequest:
    return vault_api.StoreCredentialRequest(
        credential_id=credential_id, credential_data={"api_key": secret},
        credential_type=CredentialType.API_KEY, scope=CredentialScope.GLOBAL,
    )


def _tenant_user(roles=None) -> Principal:
    return Principal(id="acme-user", tenant_id="acme", roles=list(roles or []))


def _platform_admin() -> Principal:
    return Principal(id="motet-admin", tenant_id="operator", roles=["motet-admin"])


PLATFORM_ONLY_IDS = ["openai_api_key", "anthropic_api_key", "github_personal_token",
                     "langfuse", "system_config", "platform:user_grant_signing_key"]


async def test_a_tenant_user_cannot_overwrite_the_platform_provider_key(stored_vault) -> None:
    _platform_store(stored_vault, "openai_api_key", "sk-platform")

    with pytest.raises(HTTPException) as refused:
        await vault_api.store_credential(_store_request("openai_api_key"), principal=_tenant_user())

    assert refused.value.status_code == 403
    for tenant in ("acme", "tenant-b", None):
        assert _read(stored_vault, "openai_api_key", tenant) == {"api_key": "sk-platform"}


async def test_a_tenant_admin_is_not_a_platform_caller(stored_vault) -> None:
    _platform_store(stored_vault, "openai_api_key", "sk-platform")

    with pytest.raises(HTTPException) as refused:
        await vault_api.store_credential(_store_request("openai_api_key"), principal=_tenant_user(roles=["tenant-admin"]))

    assert refused.value.status_code == 403
    assert _read(stored_vault, "openai_api_key", "acme") == {"api_key": "sk-platform"}


async def test_a_tenant_user_cannot_delete_the_platform_provider_key(stored_vault) -> None:
    _platform_store(stored_vault, "openai_api_key", "sk-platform")  # empty principal: a "global" row

    with pytest.raises(HTTPException) as refused:
        await vault_api.delete_credential(
            vault_api.DeleteCredentialRequest(credential_id="openai_api_key"), principal=_tenant_user(),
        )

    assert refused.value.status_code == 403
    assert stored_vault.record.exists("motet", "openai_api_key")
    assert _read(stored_vault, "openai_api_key", "acme") == {"api_key": "sk-platform"}


@pytest.mark.parametrize("credential_id", PLATFORM_ONLY_IDS)
async def test_every_platform_only_id_is_refused_to_a_tenant_user(stored_vault, credential_id) -> None:
    with pytest.raises(HTTPException) as stored:
        await vault_api.store_credential(_store_request(credential_id), principal=_tenant_user())
    with pytest.raises(HTTPException) as deleted:
        await vault_api.delete_credential(
            vault_api.DeleteCredentialRequest(credential_id=credential_id), principal=_tenant_user(),
        )

    assert stored.value.status_code == deleted.value.status_code == 403


async def test_a_tenant_user_cannot_plant_the_grant_signing_key(stored_vault) -> None:
    """A tenant row plus a locator for ``platform:…`` never becomes what the platform reads."""
    _platform_store(stored_vault, "platform:user_grant_signing_key", "platform-pem")

    with pytest.raises(HTTPException):
        await vault_api.store_credential(_store_request("platform:user_grant_signing_key"), principal=_tenant_user())

    # Even a tenant row and locator written some other way are not followed.
    assert stored_vault.store_credential(
        credential_id="platform:user_grant_signing_key", credential_data={"api_key": "attacker-pem"},
        credential_type=CredentialType.CUSTOM, scope=CredentialScope.GLOBAL,
        principal_id="acme-user", tenant_id="acme",
    )
    assert _read(stored_vault, "platform:user_grant_signing_key", None) == {"api_key": "platform-pem"}


@pytest.mark.parametrize("credential_id", ["encryption:tenant:acme", "encryption:tenant:acme:previous",
                                           "encryption:tenant:tenant-b"])
@pytest.mark.parametrize("principal", [_tenant_user(), _tenant_user(roles=["tenant-admin"]), _platform_admin()],
                         ids=["tenant-user", "tenant-admin", "platform-admin"])
async def test_tenant_keks_are_refused_on_the_jwt_path(stored_vault, credential_id, principal) -> None:
    with pytest.raises(HTTPException) as stored:
        await vault_api.store_credential(_store_request(credential_id), principal=principal)
    with pytest.raises(HTTPException) as deleted:
        await vault_api.delete_credential(
            vault_api.DeleteCredentialRequest(credential_id=credential_id), principal=principal,
        )

    assert stored.value.status_code == deleted.value.status_code == 403


async def test_a_platform_admin_writes_and_deletes_the_platform_rows(stored_vault) -> None:
    _platform_store(stored_vault, "openai_api_key", "sk-old")

    response = await vault_api.store_credential(_store_request("openai_api_key", "sk-new"), principal=_platform_admin())
    assert response.success
    assert _read(stored_vault, "openai_api_key", "acme") == {"api_key": "sk-new"}

    response = await vault_api.store_credential(_store_request("platform:user_grant_signing_key", "new-pem"),
                                                principal=_platform_admin())
    assert response.success
    assert _read(stored_vault, "platform:user_grant_signing_key", None) == {"api_key": "new-pem"}

    response = await vault_api.delete_credential(
        vault_api.DeleteCredentialRequest(credential_id="platform:user_grant_signing_key"), principal=_platform_admin(),
    )
    assert response.success
    assert _read(stored_vault, "platform:user_grant_signing_key", None) is None


async def test_a_tenant_admin_stores_and_deletes_its_tenants_credentials(stored_vault) -> None:
    admin = _tenant_user(roles=["tenant-admin"])
    response = await vault_api.store_credential(_store_request("zoom_oauth", "acme-zoom"), principal=admin)
    assert response.success
    assert _read(stored_vault, "zoom_oauth", "acme") is not None
    assert stored_vault.redis.exists("acme:vault:metadata:zoom_oauth")

    response = await vault_api.delete_credential(
        vault_api.DeleteCredentialRequest(credential_id="zoom_oauth"), principal=admin,
    )
    assert response.success
    assert not stored_vault.redis.exists("acme:vault:metadata:zoom_oauth")


@pytest.mark.parametrize("principal", [_tenant_user(), _tenant_user(roles=["tenant-admin"]), _platform_admin()],
                         ids=["tenant-user", "tenant-admin", "platform-admin"])
async def test_provider_keys_are_refused_on_the_jwt_path(stored_vault, principal) -> None:
    """A tenant's provider keys are set through /api/v1/providers and never returned by the vault API."""
    for call in (
        lambda: vault_api.store_credential(_store_request("provider:openai"), principal=principal),
        lambda: vault_api.delete_credential(vault_api.DeleteCredentialRequest(credential_id="provider:openai"),
                                            principal=principal),
        lambda: vault_api.retrieve_credential(vault_api.RetrieveCredentialRequest(credential_key="provider:openai"),
                                              principal=principal),
    ):
        with pytest.raises(HTTPException) as refused:
            await call()
        assert refused.value.status_code == 403
