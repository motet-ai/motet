"""
Motet - vault-init OAuth Client Seeding Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    ``docker/vault/vault_init.py`` stores the platform's Google OAuth client
    (``oauth:client_credentials:google_workspace``) from
    GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET. These tests pin
    where it lands (global, empty principal, the platform tenant: the row
    the OAuth manager's system context reads), that a second run with the
    same values writes nothing, that new values replace the stored ones and
    keep other fields, that a row the vault cannot read is never written
    over, that half a configuration stores nothing, and that neither value
    is printed.

Dependencies:
    - docker/vault/vault_init.py: VaultInitializer, loaded by path
    - tests.fixtures.memory_vault: a vault service on an in-memory Valkey and
      the per-test in-memory vault record
    - motet.core.security.oauth_manager: the key helper and system context
      the OAuth start and callback read with

Usage:
    pytest tests/unit/core/security/test_vault_init_oauth_client.py -q

Notes:
    - The end-to-end tests store through a real ``DistributedVaultService``
      and read back with the OAuth manager's own context, so a change to
      either side's placement fails here.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, List, Optional

import pytest

from motet.core.security.record_errors import VaultUnavailable
from motet.core.security.vault_service import (
    CredentialAccessRequest,
    CredentialAccessResponse,
    CredentialScope,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
KEY = "oauth:client_credentials:google_workspace"
CLIENT_ID = "1234-test.apps.googleusercontent.com"
CLIENT_SECRET = "GOCSPX-test-secret-value"


def _load_vault_init() -> ModuleType:
    path = REPO_ROOT / "docker" / "vault" / "vault_init.py"
    spec = importlib.util.spec_from_file_location("motet_vault_init_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


vault_init = _load_vault_init()


class _FakeVault:
    """Records stores; answers reads from ``rows`` (or the given response / exception)."""

    def __init__(self, response: Optional[CredentialAccessResponse] = None,
                 raises: Optional[Exception] = None) -> None:
        self.response = response or CredentialAccessResponse(success=False, error_message=f"Credential not found: {KEY}")
        self.raises = raises
        self.reads: List[CredentialAccessRequest] = []
        self.stores: List[Dict[str, Any]] = []

    def retrieve_credential(self, request: CredentialAccessRequest) -> CredentialAccessResponse:
        self.reads.append(request)
        if self.raises is not None:
            raise self.raises
        return self.response

    def store_credential(self, **kwargs: Any) -> bool:
        self.stores.append(kwargs)
        return True


@pytest.fixture(autouse=True)
def _no_github_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """The GitHub App is configured only where a test says so."""
    for name in ("GITHUB_APP_CLIENT_ID", "GITHUB_APP_CLIENT_SECRET", "GITHUB_APP_SLUG"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def google_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", CLIENT_SECRET)


def _initializer(vault: Any) -> Any:
    return vault_init.VaultInitializer(vault=vault)


def test_the_key_is_the_one_the_oauth_manager_reads() -> None:
    from motet.core.security.oauth_manager import _make_oauth_client_credentials_key

    assert vault_init.oauth_client_credentials_key("google_workspace") == _make_oauth_client_credentials_key(
        "google_workspace") == KEY


def test_stores_the_client_global_in_the_platform_tenant(google_env: None) -> None:
    from motet.core.security.system_principals import SYSTEM_PROJECT_ID, SYSTEM_TENANT_ID

    vault = _FakeVault()
    assert _initializer(vault)._initialize_oauth_clients() == {"google_workspace": "stored", "github": "skipped"}

    (stored,) = vault.stores
    assert stored["credential_id"] == KEY
    assert stored["credential_data"] == {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}
    assert stored["scope"] == CredentialScope.GLOBAL
    assert stored["principal_id"] == ""
    assert stored["tenant_id"] == SYSTEM_TENANT_ID
    assert stored["project_id"] == SYSTEM_PROJECT_ID
    (read,) = vault.reads
    assert (read.tenant_id, read.principal_id, read.credential_key) == (SYSTEM_TENANT_ID, "", KEY)


@pytest.mark.parametrize("unset", [("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"),
                                   ("GOOGLE_OAUTH_CLIENT_ID",), ("GOOGLE_OAUTH_CLIENT_SECRET",)])
def test_stores_nothing_without_both_values(google_env: None, monkeypatch: pytest.MonkeyPatch,
                                            unset: tuple) -> None:
    for name in unset:
        monkeypatch.setenv(name, "  ")
    vault = _FakeVault()
    assert _initializer(vault)._initialize_oauth_clients() == {"google_workspace": "skipped", "github": "skipped"}
    assert vault.stores == [] and vault.reads == []


def test_the_same_values_are_left_alone(google_env: None) -> None:
    vault = _FakeVault(CredentialAccessResponse(
        success=True, credential_data={"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}))
    assert _initializer(vault)._initialize_oauth_clients() == {"google_workspace": "unchanged", "github": "skipped"}
    assert vault.stores == []


def test_new_values_replace_the_stored_ones_and_keep_other_fields(google_env: None) -> None:
    vault = _FakeVault(CredentialAccessResponse(
        success=True, credential_data={"client_id": "old-id", "client_secret": "old-secret", "project": "motet-dev"}))
    assert _initializer(vault)._initialize_oauth_clients() == {"google_workspace": "updated", "github": "skipped"}
    (stored,) = vault.stores
    assert stored["credential_data"] == {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
                                         "project": "motet-dev"}


def test_a_row_the_oauth_manager_cannot_use_is_replaced(google_env: None) -> None:
    vault = _FakeVault(CredentialAccessResponse(success=False, error_message="Access denied: insufficient permissions"))
    assert _initializer(vault)._initialize_oauth_clients() == {"google_workspace": "updated", "github": "skipped"}
    assert len(vault.stores) == 1


@pytest.mark.parametrize("vault", [
    _FakeVault(raises=RuntimeError("vault record unreadable")),
    _FakeVault(raises=VaultUnavailable(KEY, None, "ConnectionError: connection refused")),
], ids=["unreadable-row", "read-failed"])
def test_a_row_that_cannot_be_read_is_never_written_over(google_env: None, vault: _FakeVault) -> None:
    assert _initializer(vault)._initialize_oauth_clients() == {"google_workspace": "failed", "github": "skipped"}
    assert vault.stores == []


def test_neither_value_is_printed(google_env: None, capsys: pytest.CaptureFixture[str]) -> None:
    for vault in (_FakeVault(), _FakeVault(CredentialAccessResponse(
            success=True, credential_data={"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}))):
        _initializer(vault)._initialize_oauth_clients()
    out = capsys.readouterr().out
    assert KEY in out
    assert CLIENT_ID not in out and CLIENT_SECRET not in out


def _oauth_manager_read(service: Any) -> CredentialAccessResponse:
    """Read the client the way ``OAuthManager.platform_client`` does: its system context."""
    from motet.core.security.oauth_manager import OAuthManager

    context = OAuthManager._get_system_context(OAuthManager.__new__(OAuthManager))
    return service.retrieve_credential(CredentialAccessRequest(
        principal_id=context.principal_id, tenant_id=context.tenant_id,
        project_id=context.project_id, credential_key=KEY,
    ))


def test_the_oauth_manager_reads_the_seeded_client(google_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.fixtures.memory_vault import memory_vault

    service, _ = memory_vault(monkeypatch)
    assert _oauth_manager_read(service).success is False

    assert _initializer(service)._initialize_oauth_clients() == {"google_workspace": "stored", "github": "skipped"}
    response = _oauth_manager_read(service)
    assert response.success, response.error_message
    assert response.credential_data == {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}

    # A second run (every stack start) writes nothing.
    assert _initializer(service)._initialize_oauth_clients() == {"google_workspace": "unchanged", "github": "skipped"}

    # A tenant's own read never reaches the platform's client.
    tenant_read = service.retrieve_credential(CredentialAccessRequest(
        principal_id="acme-user", tenant_id="acme", project_id="default", credential_key=KEY))
    assert tenant_read.success is False


def test_a_rotated_secret_reaches_the_oauth_manager(google_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.fixtures.memory_vault import memory_vault

    service, _ = memory_vault(monkeypatch)
    _initializer(service)._initialize_oauth_clients()
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "GOCSPX-rotated")
    assert _initializer(service)._initialize_oauth_clients() == {"google_workspace": "updated", "github": "skipped"}
    assert _oauth_manager_read(service).credential_data == {"client_id": CLIENT_ID, "client_secret": "GOCSPX-rotated"}


# ------------------------------------------------------------------ the GitHub App


GITHUB_KEY = "oauth:client_credentials:github"


@pytest.fixture
def github_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_APP_CLIENT_ID", "Iv23liTestClientId")
    monkeypatch.setenv("GITHUB_APP_CLIENT_SECRET", "test-github-app-secret")
    monkeypatch.setenv("GITHUB_APP_SLUG", "motet-test")


def test_the_github_app_is_stored_with_its_slug_where_the_oauth_manager_reads_it(
        github_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.oauth_manager import OAuthManager
    from tests.fixtures.memory_vault import memory_vault

    service, _ = memory_vault(monkeypatch)
    assert _initializer(service)._initialize_oauth_clients() == {"google_workspace": "skipped", "github": "stored"}
    manager = OAuthManager.__new__(OAuthManager)
    manager.vault_client = type("_Client", (), {"get_credential": lambda self, **kw: service.retrieve_credential(
        CredentialAccessRequest(principal_id=kw["context"].principal_id, tenant_id=kw["context"].tenant_id,
                                project_id=kw["context"].project_id,
                                credential_key=kw["credential_key"])).credential_data})()
    assert manager.platform_client("github") == {"client_id": "Iv23liTestClientId",
                                                 "client_secret": "test-github-app-secret", "slug": "motet-test"}
    assert manager.platform_client("google_workspace") is None
    assert _initializer(service)._initialize_oauth_clients()["github"] == "unchanged"
    # A new slug alone is a change: the Lockbox's install link follows it.
    monkeypatch.setenv("GITHUB_APP_SLUG", "motet-renamed")
    assert _initializer(service)._initialize_oauth_clients()["github"] == "updated"
    assert manager.platform_client("github")["slug"] == "motet-renamed"
    assert _initializer(service).verify_initialization()


def test_a_github_app_without_its_secret_stores_nothing(github_env: None, monkeypatch: pytest.MonkeyPatch,
                                                        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("GITHUB_APP_CLIENT_SECRET")
    vault = _FakeVault()
    assert _initializer(vault)._initialize_oauth_clients()["github"] == "skipped"
    assert vault.stores == []
    assert "Iv23liTestClientId" not in capsys.readouterr().out
