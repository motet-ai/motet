"""
Motet - An MCP service that needs a credential fails at once without it (G147)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A user-scoped MCP call whose credential cannot be read fails at once
    with the reason, and no server is started without it. Pins each link:
    the seat's vault client keeps a refusal's reason (``last_failure``);
    the vault lookup says why each credential was not read
    (``MCPCredentials.missing``); ``required_credential_error`` words the
    failure (refused, or not connected); and ``instance_environment``, the
    read a worker makes before it starts a server's seat, raises it.

Dependencies:
    - motet.core.security.seat_vault_client, motet.core.security.vault_mcp_integration
    - motet.core.mcp.credentials, motet.core.mcp.server_config

Usage:
    pytest tests/unit/core/mcp/test_required_credentials.py -q
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, List, Optional

import pytest

from motet.core.mcp.server_config import ServiceAuthConfig
from motet.core.mcp.credentials import MCPCredentialUnavailable, required_credential_error
from motet.core.mcp.protocol import Visibility

pytestmark = pytest.mark.unit

GITHUB_AUTH = ServiceAuthConfig(type="api_key", vault_credential_key="github_personal_token",
                                env_var="GITHUB_PERSONAL_ACCESS_TOKEN", display_name="GitHub")
REFUSAL = "A seat cannot resolve a platform credential on behalf of another principal"


def _service(visibility: Visibility = Visibility.USER, auth: Optional[ServiceAuthConfig] = GITHUB_AUTH) -> Any:
    return SimpleNamespace(auth=auth, visibility=visibility)


def test_a_seats_vault_client_keeps_the_refusals_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security import seat_vault_client as hv

    hv.reset_http_vault_cache()
    answers: List[Any] = [SimpleNamespace(status_code=403, text=json.dumps({"detail": REFUSAL}), headers={}),
                          SimpleNamespace(status_code=200, text=json.dumps({"ok": True, "found": False}), headers={})]
    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", lambda *a, **k: answers.pop(0))
    seat = hv.HttpVaultClient(resolve_url="http://10.0.0.1:8000/api/v1/vault/resolve", auth_token="sl_lease")
    context = SimpleNamespace(project_id="default", principal_id="u1")
    assert seat.get_credential("github_personal_token", context) is None
    assert seat.last_failure == f"refused by the vault (HTTP 403): {REFUSAL}"
    assert seat.get_credential("github_oauth_token", context) is None
    assert seat.last_failure == ""  # not there: no failure


def test_the_lookup_says_why_each_credential_was_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.base import CommandContext
    from motet.core.security.vault_mcp_integration import VaultMCPIntegration

    class _Vault:
        last_failure = ""

        def get_credential(self, credential_key: str, **_kwargs: Any) -> Any:
            self.last_failure = f"refused by the vault (HTTP 403): {REFUSAL}" \
                if credential_key == "github_personal_token" else ""
            return None

    monkeypatch.setattr("motet.core.security.vault_mcp_integration.get_service_auth_config",
                        lambda _sid, _tenant=None: {"type": "api_key", "vault_credential_key": "github_personal_token",
                                      "credential_keys": ["github_personal_token", "github_oauth_token"],
                                      "env_var": "GITHUB_PERSONAL_ACCESS_TOKEN"})
    integration = VaultMCPIntegration(vault_client=_Vault())  # type: ignore[arg-type]
    found = integration.mcp_credentials(
        "github", CommandContext(task_id="t", principal_id="u1", tenant_id="acme", project_id="default"))
    assert found.env == {}
    assert found.missing == {"github_personal_token": f"refused by the vault (HTTP 403): {REFUSAL}",
                             "github_oauth_token": ""}


def test_a_service_without_its_credential_is_named_with_the_reason() -> None:
    refused = required_credential_error("github", _service(), {}, {
        "github_personal_token": f"refused by the vault (HTTP 403): {REFUSAL}", "github_oauth_token": ""})
    assert isinstance(refused, MCPCredentialUnavailable)
    assert str(refused) == (f"GitHub credentials could not be read for this user (github_oauth_token: not found; "
                            f"github_personal_token: refused by the vault (HTTP 403): {REFUSAL})")
    absent = required_credential_error("github", _service(), {}, {"github_personal_token": "",
                                                                   "github_oauth_token": ""})
    assert str(absent) == ("GitHub is not connected for this user: connect it, then call again "
                           "(no github_oauth_token, github_personal_token in the vault)")
    shared = required_credential_error("github", _service(Visibility.TENANT), {}, {"github_personal_token": ""})
    assert "not connected for this tenant: it has not been set up" in str(shared)


def test_a_set_credential_or_a_service_without_auth_starts() -> None:
    assert required_credential_error("github", _service(), {"GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_x"}, {}) is None
    assert required_credential_error("search", _service(auth=None), {}, {"x": "refused"}) is None
    # An unresolved ${VAR} from the catalog env is no credential.
    unresolved = required_credential_error("github", _service(), {"GITHUB_PERSONAL_ACCESS_TOKEN": "${GH}"}, {})
    assert isinstance(unresolved, MCPCredentialUnavailable)


def _github_config() -> Any:
    """A per-user GitHub server, read against a vault that holds no GitHub credential for anyone."""
    from motet.core.mcp.protocol import CredentialScope, LifecycleDuration, StateModel
    from motet.core.mcp.server_config import MCPInstanceConfig

    return MCPInstanceConfig(
        service_id="github", command="true", transport="stdio", env={"GITHUB_TOOLSETS": "issues"},
        state_model=StateModel.STATELESS, credential_scope=CredentialScope.USER, visibility=Visibility.USER,
        lifecycle_duration=LifecycleDuration.PERMANENT, auth=GITHUB_AUTH,
    )


def _empty_vault(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.vault_mcp_integration import MCPCredentials

    monkeypatch.setattr("motet.core.security.vault_mcp_integration.get_mcp_credentials_from_vault",
                        lambda _sid, _ctx, person_entry_read=False: MCPCredentials(
                            missing={"github_personal_token": "", "github_oauth_token": ""}))


def _context(config: Any) -> Any:
    from motet.core.mcp.credentials import credential_context

    return credential_context(config.visibility, tenant_id="acme", principal_id="u1", project_id="default")


@pytest.mark.asyncio
async def test_an_operators_passthrough_counts_as_the_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    """A token the operator passes from the process's environment reaches the server, so its environment is built."""
    from motet.core.mcp.credentials import instance_environment

    config = _github_config()
    _empty_vault(monkeypatch)
    monkeypatch.setenv("MOTET_MCP_CHILD_ENV_PASSTHROUGH", "GITHUB_PERSONAL_ACCESS_TOKEN")
    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", "ghp_operator")
    env, expires_at = await instance_environment("github", config, _context(config))
    assert env["GITHUB_TOOLSETS"] == "issues" and expires_at is None


@pytest.mark.asyncio
async def test_no_environment_is_built_without_the_credential_and_the_error_says_why(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.mcp.credentials import instance_environment

    config = _github_config()
    _empty_vault(monkeypatch)
    monkeypatch.delenv("MOTET_MCP_CHILD_ENV_PASSTHROUGH", raising=False)
    with pytest.raises(MCPCredentialUnavailable, match="GitHub is not connected for this user"):
        await instance_environment("github", config, _context(config))
