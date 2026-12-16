"""
Motet - Vault Tenant Boundary Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A caller that carries a tenant reads its own vault rows and the
    platform-shared credentials, never another tenant's and never a row the
    platform wrote without a tenant (``motet:vault:…``, such as the grant
    signing key), whatever its scope. ``_candidate_homes`` does not
    follow the credential-id locator for a tenant caller (a platform caller
    without a tenant still may, except for a ``platform:…`` id), ``PROJECT`` scope compares tenant_id as well
    as ``project_id``, and platform-provided credentials have one home,
    ``motet:vault:…``, for writers and readers alike. So a tenant-A device
    token plus a well-known credential id cannot read tenant B's row
    through ``/api/v1/vault/resolve``.

Dependencies:
    - motet.core.security.vault_service: DistributedVaultService
      (_candidate_homes, _home_for, _check_authorization),
      CredentialAccessRequest, CredentialScope
    - _Keys: a dict-backed stand-in for the Redis EXISTS / GET the resolver
      touches

Usage:
    pytest tests/unit/core/security/test_vault_tenant_boundary.py -q

Notes:
    - The vault fixture builds the service with MOTET_VAULT_MASTER_KEY set
      and the sync Redis client mocked; _with swaps in the rows per test.
    - The first tests run only key resolution and authorization; the
      stored_vault fixture stores and retrieves real encrypted rows on a
      MemoryRedis and the per-test in-memory vault record.
"""

from __future__ import annotations

import os
from typing import Dict
from unittest.mock import Mock, patch

import pytest

from motet.core.security.vault_service import (
    CredentialAccessRequest,
    CredentialScope,
    DistributedVaultService,
)


class _Keys:
    """The slice of Redis the resolver touches: EXISTS and GET."""

    def __init__(self, existing: Dict[str, str]) -> None:
        self.rows = dict(existing)

    def exists(self, key: str) -> int:
        return 1 if key in self.rows else 0

    def get(self, key: str):
        return self.rows.get(key)


@pytest.fixture
def vault() -> DistributedVaultService:
    with patch.dict(os.environ, {"MOTET_VAULT_MASTER_KEY": "test-master-key-for-unit-tests"}, clear=False):
        with patch("motet.core.security.vault_service.get_sync_redis_client") as redis:
            redis.return_value = Mock()
            service = DistributedVaultService()
    return service


GITHUB_META_B = "tenant-b:vault:metadata:github_personal_token"
LOCATOR = "motet:vault:locate:github_personal_token"


def _with(vault: DistributedVaultService, rows: Dict[str, str]) -> DistributedVaultService:
    vault.redis = _Keys(rows)
    return vault


def test_tenant_caller_never_resolves_another_tenants_row_via_locator(vault) -> None:
    # Tenant B stored a credential of its own; the locator points at B.
    _with(vault, {"tenant-b:vault:metadata:zoom_oauth": "1", "motet:vault:locate:zoom_oauth": "tenant-b"})

    assert vault._candidate_homes("zoom_oauth", tenant_id="tenant-a") == ["tenant-a"]  # A's own (absent) row


def test_platform_caller_without_tenant_may_still_use_the_locator(vault) -> None:
    _with(vault, {"tenant-b:vault:metadata:zoom_oauth": "1", "motet:vault:locate:zoom_oauth": "tenant-b"})

    assert vault._candidate_homes("zoom_oauth", tenant_id=None) == ["tenant-b", "motet"]


def test_platform_caller_never_follows_a_locator_for_a_platform_private_id(vault) -> None:
    # A tenant row and a locator for the grant signing key: the platform still reads only its own row.
    _with(vault, {
        "acme:vault:metadata:platform:user_grant_signing_key": "1",
        "motet:vault:locate:platform:user_grant_signing_key": "acme",
    })

    assert vault._candidate_homes("platform:user_grant_signing_key", tenant_id=None) == ["motet"]


def test_platform_credentials_have_one_home_for_every_tenant(vault) -> None:
    _with(vault, {"motet:vault:metadata:github_personal_token": "1"})

    for tenant in ("tenant-a", "tenant-b", None):
        assert vault._candidate_homes("github_personal_token", tenant_id=tenant) == ["motet"]
    # ...and the write home matches, whatever tenant the writer carries (vault-init).
    assert vault._home_for("github_personal_token", tenant_id="default_tenant") == "motet"
    # A tenant's own credential still lands under the tenant.
    assert vault._home_for("zoom_oauth", tenant_id="tenant-a") == "tenant-a"


def test_project_scope_is_bounded_by_tenant(vault) -> None:
    row_b = {"scope": CredentialScope.PROJECT.value, "tenant_id": "tenant-b", "project_id": "default"}

    same_project_other_tenant = CredentialAccessRequest(
        principal_id="u", tenant_id="tenant-a", project_id="default", credential_key="x"
    )
    assert vault._check_authorization(same_project_other_tenant, row_b) is False

    same_tenant = CredentialAccessRequest(principal_id="u", tenant_id="tenant-b", project_id="default", credential_key="x")
    assert vault._check_authorization(same_tenant, row_b) is True

    same_tenant_other_project = CredentialAccessRequest(
        principal_id="u", tenant_id="tenant-b", project_id="prod", credential_key="x"
    )
    assert vault._check_authorization(same_tenant_other_project, row_b) is False

    # A platform caller with no tenant keeps today's motet-only rule.
    platform_caller = CredentialAccessRequest(principal_id="system", tenant_id=None, project_id="default", credential_key="x")
    assert vault._check_authorization(platform_caller, row_b) is True


def test_global_scope_rows_are_shared_by_rule(vault) -> None:
    shared = {"scope": CredentialScope.GLOBAL.value, "tenant_id": "default_tenant", "project_id": "default"}
    any_tenant = CredentialAccessRequest(principal_id="u", tenant_id="tenant-a", project_id="default", credential_key="x")
    assert vault._check_authorization(any_tenant, shared) is True


@pytest.fixture
def stored_vault(monkeypatch: pytest.MonkeyPatch) -> DistributedVaultService:
    """A vault service on an in-memory Redis that really stores and retrieves (encrypted) rows."""
    from tests.fixtures.memory_vault import memory_vault

    return memory_vault(monkeypatch)[0]


def _store(vault: DistributedVaultService, credential_id: str, tenant_id, principal_id: str = "system") -> None:
    from motet.core.security.vault_service import CredentialType

    assert vault.store_credential(
        credential_id=credential_id, credential_data={"secret": f"{tenant_id}:{credential_id}"},
        credential_type=CredentialType.CUSTOM, scope=CredentialScope.GLOBAL,
        principal_id=principal_id, tenant_id=tenant_id,
    )


def _read(vault: DistributedVaultService, credential_id: str, tenant_id):
    return vault.retrieve_credential(CredentialAccessRequest(
        principal_id="acme-user", tenant_id=tenant_id, credential_key=credential_id,
    ))


def test_a_tenant_cannot_read_a_platform_row_through_the_tenant_path(stored_vault) -> None:
    """A row the platform wrote without a tenant (the grant signing key) is not a tenant's to read, GLOBAL scope or not."""
    _store(stored_vault, "platform:user_grant_signing_key", None)
    _store(stored_vault, "encryption:tenant:acme", None)  # a KEK row outside the tenant's namespace

    for credential_id in ("platform:user_grant_signing_key", "encryption:tenant:acme"):
        response = _read(stored_vault, credential_id, "acme")
        assert not response.success and response.credential_data is None, credential_id

    # The platform still reads its own row, without a tenant.
    platform = _read(stored_vault, "platform:user_grant_signing_key", None)
    assert platform.success and platform.credential_data == {"secret": "None:platform:user_grant_signing_key"}


def test_a_tenant_reads_its_own_row_and_the_platform_shared_credentials(stored_vault) -> None:
    _store(stored_vault, "zoom_oauth", "acme")
    _store(stored_vault, "openai_api_key", None)  # platform-shared: one home, read by every tenant

    assert _read(stored_vault, "zoom_oauth", "acme").credential_data == {"secret": "acme:zoom_oauth"}
    assert _read(stored_vault, "zoom_oauth", "tenant-b").credential_data is None
    assert _read(stored_vault, "openai_api_key", "acme").credential_data == {"secret": "None:openai_api_key"}
    assert _read(stored_vault, "openai_api_key", "tenant-b").credential_data == {"secret": "None:openai_api_key"}
