"""
Motet - Vault API Platform Read Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    The JWT vault read (``POST /api/v1/vault/credentials/retrieve``) returns
    platform-only credentials only to a platform caller. Platform-shared ids (``openai_api_key`` and the
    rest of ``PLATFORM_VAULT_CREDENTIAL_IDS``) resolve to the one
    ``motet:vault:…`` row every tenant reads, and a row the platform stored
    with ``global`` scope passes the vault's scope check for anyone; a tenant
    user must not get the platform's provider keys in plaintext. Tenant KEKs
    (``encryption:tenant:…``) are stored with ``global`` scope in their
    tenant's rows and are refused to every JWT caller. A platform
    admin (``motet-admin`` in ``operator``) reads platform credentials as
    the platform (no tenant).

Dependencies:
    - motet.interfaces.api.v1.vault: retrieve_credential
    - motet.core.security.vault_service: DistributedVaultService on a
      MemoryRedis, so rows are really encrypted, stored and read back
    - tests.fixtures.memory_redis: MemoryRedis, pin_redis_manager

Usage:
    pytest tests/unit/interfaces/api/test_vault_platform_reads.py -q

Notes:
    - The endpoint function is called directly with a Principal; the
      vault API's get_vault_service is patched to the MemoryRedis service.
    - ``POST /api/v1/vault/mcp/environment`` returns no value to anyone;
      tests/unit/interfaces/api/test_mcp_environment_route.py holds it.
    - The Redis-level read cache is off (a cache write needs a tenant KEK).
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from motet.core.security.vault_service import (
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


def _store(vault: DistributedVaultService, credential_id: str, secret: str, *,
           tenant_id=None, principal_id: str = "") -> None:
    """A ``global`` row: the platform's own write (no tenant) unless ``tenant_id`` is given."""
    assert vault.store_credential(
        credential_id=credential_id, credential_data={"api_key": secret},
        credential_type=CredentialType.API_KEY, scope=CredentialScope.GLOBAL,
        principal_id=principal_id, tenant_id=tenant_id,
    )


def _store_tenant_kek(vault: DistributedVaultService, tenant_id: str) -> None:
    """A KEK row as the encryption service writes it: global scope, in the tenant's rows."""
    assert vault.store_credential(
        credential_id=f"encryption:tenant:{tenant_id}", credential_data={"key": "raw-kek-bytes"},
        credential_type=CredentialType.CUSTOM, scope=CredentialScope.GLOBAL,
        principal_id="system", tenant_id=tenant_id,
    )


def _retrieve(credential_key: str) -> vault_api.RetrieveCredentialRequest:
    return vault_api.RetrieveCredentialRequest(credential_key=credential_key)


def _tenant_user(roles=None) -> Principal:
    return Principal(id="acme-user", tenant_id="acme", roles=list(roles or []))


def _platform_admin() -> Principal:
    return Principal(id="motet-admin", tenant_id="operator", roles=["motet-admin"])


PLATFORM_ONLY_IDS = ["openai_api_key", "anthropic_api_key", "github_personal_token",
                     "langfuse", "system_config", "platform:user_grant_signing_key"]


@pytest.mark.parametrize("principal", [_tenant_user(), _tenant_user(roles=["tenant-admin"])],
                         ids=["tenant-user", "tenant-admin"])
async def test_a_tenant_caller_cannot_read_the_platform_provider_key(stored_vault, principal) -> None:
    _store(stored_vault, "openai_api_key", "sk-platform")

    with pytest.raises(HTTPException) as refused:
        await vault_api.retrieve_credential(_retrieve("openai_api_key"), principal=principal)

    assert refused.value.status_code == 403


@pytest.mark.parametrize("credential_id", PLATFORM_ONLY_IDS)
async def test_every_platform_only_id_is_refused_to_a_tenant_reader(stored_vault, credential_id) -> None:
    _store(stored_vault, credential_id, "platform-secret")

    with pytest.raises(HTTPException) as refused:
        await vault_api.retrieve_credential(_retrieve(credential_id), principal=_tenant_user())

    assert refused.value.status_code == 403


@pytest.mark.parametrize("credential_id", ["encryption:tenant:acme", "encryption:tenant:acme:previous",
                                           "encryption:tenant:tenant-b"])
@pytest.mark.parametrize("principal", [_tenant_user(), _tenant_user(roles=["tenant-admin"]), _platform_admin()],
                         ids=["tenant-user", "tenant-admin", "platform-admin"])
async def test_tenant_keks_are_refused_on_the_jwt_read_path(stored_vault, credential_id, principal) -> None:
    _store_tenant_kek(stored_vault, "acme")

    with pytest.raises(HTTPException) as refused:
        await vault_api.retrieve_credential(_retrieve(credential_id), principal=principal)

    assert refused.value.status_code == 403


async def test_a_platform_admin_reads_the_platform_rows(stored_vault) -> None:
    _store(stored_vault, "openai_api_key", "sk-platform")
    _store(stored_vault, "platform:user_grant_signing_key", "platform-pem")

    for credential_id, secret in (("openai_api_key", "sk-platform"), ("platform:user_grant_signing_key", "platform-pem")):
        response = await vault_api.retrieve_credential(_retrieve(credential_id), principal=_platform_admin())
        assert response.success
        assert response.credential_data == {"api_key": secret}


async def test_a_tenant_admin_reads_its_tenants_credentials_and_a_member_does_not(stored_vault) -> None:
    _store(stored_vault, "zoom_api_key", "acme-zoom", tenant_id="acme", principal_id="acme-user")

    with pytest.raises(HTTPException) as refused:
        await vault_api.retrieve_credential(_retrieve("zoom_api_key"), principal=_tenant_user())
    assert refused.value.status_code == 403
    response = await vault_api.retrieve_credential(_retrieve("zoom_api_key"),
                                                   principal=_tenant_user(roles=["tenant-admin"]))

    assert response.success
    assert response.credential_data == {"api_key": "acme-zoom"}
