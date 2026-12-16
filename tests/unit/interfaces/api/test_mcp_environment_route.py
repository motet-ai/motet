"""
Motet - MCP Environment Route Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    ``POST /api/v1/vault/mcp/environment`` describes an MCP server's
    environment for the caller and returns no value to anyone: each
    variable's name, ``set`` or ``missing`` with the reason, and which
    credential fills it. A person's own lockbox entry is named with its
    scope, the last four characters the lockbox keeps for a token and the
    account it acts as; an organization's key and a platform credential are
    named by whose they are and nothing else. The route is a description,
    not a use: it writes no audit row and no use record, and it never
    decrypts an organization's or the platform's row. A variable only a
    platform credential fills is listed for a platform admin alone.

Dependencies:
    - motet.interfaces.api.v1.vault: get_mcp_environment_variables
    - motet.core.security.vault_mcp_integration: VaultMCPIntegration.describe_environment
    - motet.core.security.lockbox: a Lockbox on the same in-memory vault
    - tests.fixtures.memory_vault: a real vault service on a MemoryRedis

Usage:
    pytest tests/unit/interfaces/api/test_mcp_environment_route.py -q

Notes:
    - The endpoint function is called directly with a Principal. The
      servers an organization has installed are given by a stand-in for
      its installs projection; the provider's check is a mock transport.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest

from motet.core.security import connection_health as health
from motet.core.security import lockbox as lb
from motet.core.security import lockbox_templates as templates
from motet.core.security.oauth_manager import OAuthManager
from motet.core.security.vault_service import (
    CredentialAccessRequest,
    CredentialScope,
    CredentialType,
)
from motet.core.types import Principal
from motet.interfaces.api.v1 import vault as vault_api

TOKEN = "ghp_adas_own_token_value_4f2a"
ACCESS_TOKEN = "ya29.adas-google-access-token"
ORG_KEY = "lin_api_ORGANIZATION-KEY-9zzz"
PLATFORM_KEY = "ghp-PLATFORM-KEY-7yyy"
SECRETS = (TOKEN, ACCESS_TOKEN, ORG_KEY, PLATFORM_KEY, "client-secret-value")

INSTALLED: Dict[str, Dict[str, Any]] = {
    "github": {"config": {"auth": {"type": "api_key", "entry": "github", "from": "person",
                                   "env_var": "GITHUB_PERSONAL_ACCESS_TOKEN"}}},
    "google_workspace": {"config": {"auth": {"type": "oauth2", "env_var": "GOOGLE_ACCESS_TOKEN"}}},
    "linear": {"config": {"transport": "remote", "remote": {"url": "https://mcp.linear.example/mcp", "auth": "key"}}},
    "zoom": {"config": {"auth": {"type": "api_key", "env_var": "ZOOM_KEY"}}},
    "mixed": {"config": {"auth": {"type": "api_key", "env_var": "MIXED_TOKEN",
                                  "credential_keys": ["github_personal_token", "mixed_org_key"]}}},
    "platform_fed": {"config": {"auth": {"type": "api_key", "env_var": "PLATFORM_FED_TOKEN",
                                         "credential_keys": ["github_personal_token"]}}},
    "plain": {"config": {}},
}


class _Stack:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from motet.core.security import vault_mcp_integration as integration_module
        from motet.core.security.vault_client import VaultClient
        from tests.fixtures.memory_vault import memory_vault

        self.service, self.redis = memory_vault(monkeypatch)
        self.client = VaultClient(vault_service=self.service)
        self.decrypted: List[str] = []
        retrieve = self.service.retrieve_credential

        def recording(request: CredentialAccessRequest) -> Any:
            self.decrypted.append(request.credential_key)
            return retrieve(request)

        monkeypatch.setattr(self.service, "retrieve_credential", recording)
        self.oauth = OAuthManager.__new__(OAuthManager)
        self.oauth.vault_client = self.client  # type: ignore[assignment]
        self.lockbox = lb.Lockbox(
            vault=self.client, oauth=self.oauth, redis=self.redis,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"login": "ada-lovelace"})))
        integration = integration_module.VaultMCPIntegration(vault_client=self.client)
        monkeypatch.setattr(integration_module, "get_vault_mcp_integration", lambda: integration)
        monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: self.lockbox)
        monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_services",
                            lambda tenant_id: dict(INSTALLED) if tenant_id in ("acme", "operator") else {})

    def store(self, credential_id: str, secret: str, *, scope: CredentialScope = CredentialScope.TENANT,
              tenant_id: Optional[str] = "acme", principal_id: str = "acme-admin",
              data: Optional[Dict[str, Any]] = None) -> None:
        assert self.service.store_credential(
            credential_id=credential_id, credential_data=data or {"api_key": secret},
            credential_type=CredentialType.API_KEY, scope=scope,
            principal_id=principal_id, tenant_id=tenant_id)

    def audit_rows(self) -> int:
        from motet.core.audit.events import audit_stream_key

        return len(self.redis.xrange(audit_stream_key("acme")))

    def use_records(self) -> Dict[Any, Any]:
        return dict(self.redis.hgetall("acme:lockbox:uses"))


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch) -> Any:
    from motet.core.workers.events import global_bus

    templates.reload_templates(Path(__file__).resolve().parents[4] / "config" / "lockbox_templates.yaml")
    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "true")
    monkeypatch.setattr(global_bus, "publish", lambda event: None)
    monkeypatch.setattr("motet.core.security.vault_cache_observer.hears_vault_changes", lambda tenant_id: False)
    yield _Stack(monkeypatch)
    templates.reload_templates()


def _ada(project: str = "research") -> Principal:
    return Principal(id="ada", tenant_id="acme", roles=["user"], project_id=project)


def _bob() -> Principal:
    return Principal(id="bob", tenant_id="acme", roles=["user"], project_id="research")


def _platform_admin() -> Principal:
    return Principal(id="motet-admin", tenant_id="operator", roles=["motet-admin"])


async def _env(server: str, principal: Principal) -> Dict[str, Dict[str, Any]]:
    """The route's answer for ``server`` by variable name; fails when any secret appears anywhere in it."""
    response = await vault_api.get_mcp_environment_variables(
        vault_api.MCPEnvironmentRequest(mcp_server_id=server), principal=principal)
    assert response.success, response.error_message
    dumped = response.model_dump()
    text = json.dumps(dumped)
    assert not [secret for secret in SECRETS if secret in text], text
    assert "environment_variables" not in dumped and "value" not in text
    return {variable["name"]: variable for variable in dumped["variables"]}


def _credential(**fields: Any) -> Dict[str, Any]:
    return {"whose": "person", "kind": "token", "entry": None, "scope": None, "last4": None, "account": None, **fields}


# ------------------------------------------------------------ a person's token


async def test_a_persons_token_entry_is_named_by_scope_last_four_and_account_and_never_by_value(stack: _Stack) -> None:
    name = "GITHUB_PERSONAL_ACCESS_TOKEN"
    assert await _env("github", _ada()) == {name: {
        "name": name, "status": "missing", "reason": "not_connected", "credential": _credential(entry="github")}}

    await stack.lockbox.save_token("github", "acme", "ada", TOKEN)
    hers = _credential(entry="github", scope="organization", last4="4f2a", account="ada-lovelace")
    rows, uses = stack.audit_rows(), stack.use_records()
    assert (await _env("github", _ada()))[name] == {
        "name": name, "status": "missing", "reason": "not_allowed", "credential": hers}

    stack.lockbox.set_use("github", "acme", "research", "ada", "mcp:github")
    rows, uses = stack.audit_rows(), stack.use_records()
    assert (await _env("github", _ada()))[name] == {"name": name, "status": "set", "reason": None, "credential": hers}
    # A description, not a use: no audit row, and nothing allowed that she did not allow.
    assert stack.audit_rows() == rows and stack.use_records() == uses
    # Allowed in one project is not allowed in another.
    assert (await _env("github", _ada("billing")))[name]["reason"] == "not_allowed"
    # Another person in the same project sees nothing of hers.
    assert (await _env("github", _bob()))[name] == {
        "name": name, "status": "missing", "reason": "not_connected", "credential": _credential(entry="github")}


async def test_a_projects_own_token_says_so_and_a_marked_one_needs_reconnecting(stack: _Stack) -> None:
    name = "GITHUB_PERSONAL_ACCESS_TOKEN"
    await stack.lockbox.save_token("github", "acme", "ada", TOKEN, project="research")
    stack.lockbox.set_use("github", "acme", "research", "ada", "mcp:github")
    found = (await _env("github", _ada()))[name]
    assert found["status"] == "set" and found["credential"]["scope"] == "project"

    health.mark_needs_reconnect("acme", "github", "research", "ada", reason="check_failed", redis=stack.redis)
    found = (await _env("github", _ada()))[name]
    assert (found["status"], found["reason"]) == ("missing", "needs_reconnect")
    assert found["credential"] == _credential(entry="github", scope="project", last4="4f2a", account="ada-lovelace")


async def test_a_caller_that_is_not_a_person_has_no_entry(stack: _Stack) -> None:
    service_principal = Principal(id="service:nightly", tenant_id="acme", roles=[])
    assert lb.person_refusal("acme", service_principal.id)
    found = (await _env("github", service_principal))["GITHUB_PERSONAL_ACCESS_TOKEN"]
    assert (found["status"], found["reason"]) == ("missing", "not_a_person")


# ---------------------------------------------------------- a person's sign-in


async def test_a_sign_in_is_named_by_scope_and_account_with_no_characters(stack: _Stack) -> None:
    await stack.oauth.store_tokens(
        "google_workspace", {"access_token": ACCESS_TOKEN, "refresh_token": "1//refresh", "account": "ada@example.com",
                             "expires_at": "2999-01-01T00:00:00"},
        principal_id="ada", tenant_id="acme", project_id="research")
    found = await _env("google_workspace", _ada())
    assert found["GOOGLE_ACCESS_TOKEN"] == {
        "name": "GOOGLE_ACCESS_TOKEN", "status": "set", "reason": None,
        "credential": _credential(kind="sign_in", entry="google_workspace", scope="project", account="ada@example.com")}
    # The OAuth client is the organization's to store for its own copy of the server; none is stored here.
    for name in ("GOOGLE_WORKSPACE_OAUTH_CLIENT_ID", "GOOGLE_WORKSPACE_OAUTH_CLIENT_SECRET"):
        assert found[name] == {"name": name, "status": "missing", "reason": "not_set_up",
                               "credential": _credential(whose="organization", kind="oauth_client")}
    assert set(found) == {"GOOGLE_ACCESS_TOKEN", "GOOGLE_WORKSPACE_OAUTH_CLIENT_ID",
                          "GOOGLE_WORKSPACE_OAUTH_CLIENT_SECRET"}

    stack.store("oauth:client_credentials:google_workspace", "", scope=CredentialScope.TENANT,
                data={"client_id": "client-id", "client_secret": "client-secret-value"})
    found = await _env("google_workspace", _ada())
    assert found["GOOGLE_WORKSPACE_OAUTH_CLIENT_SECRET"] == {
        "name": "GOOGLE_WORKSPACE_OAUTH_CLIENT_SECRET", "status": "set", "reason": None,
        "credential": _credential(whose="organization", kind="oauth_client")}
    # Bob has not signed in: the variable his sign-in would fill is missing, and hers is not his.
    assert (await _env("google_workspace", _bob()))["GOOGLE_ACCESS_TOKEN"]["reason"] == "not_connected"


# ------------------------------------------------- the organization's own keys


async def test_an_organizations_server_key_is_named_only_as_the_organizations(stack: _Stack) -> None:
    name = "MOTET_REMOTE_MCP_CREDENTIAL"
    org = _credential(whose="organization", kind="key")
    assert await _env("linear", _ada()) == {name: {
        "name": name, "status": "missing", "reason": "not_set_up", "credential": org}}

    stack.store("mcp_server:linear:key", ORG_KEY)
    assert await _env("linear", _ada()) == {name: {"name": name, "status": "set", "reason": None, "credential": org}}
    # The row was never decrypted to answer.
    assert "mcp_server:linear:key" not in stack.decrypted


async def test_a_stored_key_is_the_organizations_or_the_callers_own(stack: _Stack) -> None:
    stack.store("zoom_api_key", ORG_KEY)
    assert (await _env("zoom", _ada()))["ZOOM_KEY"]["credential"] == _credential(whose="organization", kind="key")

    stack.store("zoom_api_key", ORG_KEY, scope=CredentialScope.PRINCIPAL, principal_id="ada")
    assert (await _env("zoom", _ada()))["ZOOM_KEY"] == {
        "name": "ZOOM_KEY", "status": "set", "reason": None, "credential": _credential(kind="key")}
    # A key another person stored for themselves fills nothing for Bob.
    assert (await _env("zoom", _bob()))["ZOOM_KEY"]["status"] == "missing"
    assert "zoom_api_key" not in stack.decrypted


# ------------------------------------------------------ platform credentials


async def test_a_platform_variable_is_listed_for_a_platform_admin_only_and_its_value_for_no_one(stack: _Stack) -> None:
    stack.store("github_personal_token", PLATFORM_KEY, scope=CredentialScope.GLOBAL, tenant_id=None, principal_id="")

    assert await _env("platform_fed", _ada()) == {}
    assert await _env("platform_fed", _platform_admin()) == {"PLATFORM_FED_TOKEN": {
        "name": "PLATFORM_FED_TOKEN", "status": "set", "reason": None,
        "credential": _credential(whose="platform", kind="key")}}
    # A variable an organization's key can also fill is described to a member by that key alone.
    assert (await _env("mixed", _ada()))["MIXED_TOKEN"] == {
        "name": "MIXED_TOKEN", "status": "missing", "reason": "not_set_up",
        "credential": _credential(whose="organization", kind="key")}
    assert (await _env("mixed", _platform_admin()))["MIXED_TOKEN"]["credential"]["whose"] == "platform"
    assert "github_personal_token" not in stack.decrypted


# ------------------------------------------------------------------ the rest


async def test_a_server_with_no_credentials_or_not_installed_has_no_variables(stack: _Stack) -> None:
    assert await _env("plain", _ada()) == {}
    assert await _env("nope", _ada()) == {}


async def test_a_vault_that_cannot_be_read_is_a_failure_not_an_empty_environment(
        stack: _Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.record_errors import VaultUnavailable

    def down(request: CredentialAccessRequest) -> None:
        raise VaultUnavailable(request.credential_key, request.tenant_id, "the record could not be read")

    monkeypatch.setattr(stack.service, "readable_row", down)
    response = await vault_api.get_mcp_environment_variables(
        vault_api.MCPEnvironmentRequest(mcp_server_id="linear"), principal=_ada())
    assert not response.success and response.variables == [] and "could not be read" in (response.error_message or "")


def test_readable_row_reads_metadata_only_and_obeys_scope_and_expiry(stack: _Stack) -> None:
    from datetime import datetime, timedelta

    stack.store("zoom_api_key", ORG_KEY)
    ask = CredentialAccessRequest(principal_id="ada", tenant_id="acme", credential_key="zoom_api_key")
    assert stack.service.readable_row(ask) == {"home": "acme", "scope": "tenant"}
    assert stack.service.readable_row(ask.model_copy(update={"credential_key": "nope"})) is None
    assert stack.service.readable_row(ask.model_copy(update={"tenant_id": "other"})) is None

    stack.store("zoom_api_key", ORG_KEY, scope=CredentialScope.PRINCIPAL, principal_id="bob")
    assert stack.service.readable_row(ask) is None
    assert stack.service.readable_row(ask.model_copy(update={"principal_id": "bob"})) == {
        "home": "acme", "scope": "principal"}

    assert stack.service.store_credential(
        credential_id="old_key", credential_data={"api_key": ORG_KEY}, credential_type=CredentialType.API_KEY,
        scope=CredentialScope.TENANT, principal_id="acme-admin",
        tenant_id="acme", expires_at=datetime.utcnow() - timedelta(days=1))
    assert stack.service.readable_row(ask.model_copy(update={"credential_key": "old_key"})) is None
    assert stack.decrypted == []
