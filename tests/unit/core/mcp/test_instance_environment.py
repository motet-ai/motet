"""
Motet - An MCP instance's environment

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    ``instance_environment`` is the credential read a worker makes before
    it starts a server's seat: the caller's own
    lockbox entry for a server that acts as each caller, the scope's
    credentials for a shared one, and no start without a credential the
    server needs.

Dependencies:
    - pytest
    - motet.core.mcp.credentials

Usage:
    pytest tests/unit/core/mcp/test_instance_environment.py -q

Notes:
    - The lockbox and the vault are stand-ins; what they are asked is the
      test.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.mcp import credentials
from motet.core.mcp.server_config import MCPInstanceConfig
from motet.core.mcp.credentials import MCPCredentialUnavailable, credential_context, instance_environment
from motet.core.security.vault_mcp_integration import MCPCredentials


def _config(**overrides: Any) -> MCPInstanceConfig:
    base: Dict[str, Any] = {"service_id": "github", "command": "github-mcp", "env": {"MODE": "ro"},
                            "visibility": "user", "lifecycle_duration": "idle_timeout",
                            "auth": {"type": "api_key", "env_var": "GITHUB_TOKEN", "entry": "github", "from": "person"}}
    return MCPInstanceConfig(**{**base, **overrides})


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch):
    seen: Dict[str, List[Any]] = {"entry": [], "vault": []}
    state = {"use": SimpleNamespace(ok=True, value="ghp_person", kind="token", expires_at=None, state="connected",
                                    reason=""),
             "vault": MCPCredentials(env={}, missing={})}

    async def _use(service_id: str, entry: str, ctx: Any) -> Any:
        seen["entry"].append((service_id, entry, ctx.principal_id))
        return state["use"]

    def _vault(service_id: str, ctx: Any, person_entry_read: bool = False) -> MCPCredentials:
        seen["vault"].append((service_id, ctx.principal_id, person_entry_read))
        return state["vault"]

    monkeypatch.setattr(credentials, "use_person_entry", _use)
    monkeypatch.setattr("motet.core.security.vault_mcp_integration.get_mcp_credentials_from_vault", _vault)
    seen["state"] = state  # type: ignore[assignment]
    return seen


def _ctx(config: MCPInstanceConfig, person: str = "u1") -> Any:
    return credential_context(config.visibility, tenant_id="acme", principal_id=person, project_id="default")


@pytest.mark.asyncio
async def test_a_server_that_acts_as_each_caller_gets_that_persons_entry_set_last(stores) -> None:
    config = _config(env={"MODE": "ro", "GITHUB_TOKEN": "a-configured-value"})

    env, expires_at = await instance_environment("github", config, _ctx(config))

    assert env == {"MODE": "ro", "GITHUB_TOKEN": "ghp_person"} and expires_at is None
    assert stores["entry"] == [("github", "github", "u1")]
    assert stores["vault"] == [("github", "u1", True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("state, words", [
    ("needs_connection", "not connected"), ("needs_consent", "not allowed to use it"),
    ("needs_reconnect", "needs reconnecting"), ("not_a_person", "runs as no person"),
])
async def test_an_entry_that_cannot_be_used_stops_the_build_and_nothing_stands_in(stores, state: str, words: str) -> None:
    stores["state"]["use"] = SimpleNamespace(ok=False, value="", kind="token", expires_at=None, state=state, reason="")
    config = _config(env={"GITHUB_TOKEN": "a-configured-value"})

    with pytest.raises(MCPCredentialUnavailable, match=words) as refused:
        await instance_environment("github", config, _ctx(config))

    assert refused.value.state == state and stores["vault"] == []  # nothing else is read


@pytest.mark.asyncio
async def test_a_shared_server_reads_its_scopes_credentials_with_no_person(stores) -> None:
    config = _config(service_id="linear", visibility="tenant",
                     auth={"type": "api_key", "env_var": "LINEAR_KEY"})
    stores["state"]["vault"] = MCPCredentials(env={"LINEAR_KEY": "lin-123"}, missing={})

    env, _ = await instance_environment("linear", config, _ctx(config, person="u1"))

    assert env == {"MODE": "ro", "LINEAR_KEY": "lin-123"}
    assert stores["entry"] == [] and stores["vault"] == [("linear", "", False)]  # the caller's rows cannot match


@pytest.mark.asyncio
async def test_a_server_is_not_started_without_the_credential_it_needs(stores) -> None:
    config = _config(service_id="linear", visibility="tenant", env={},
                     auth={"type": "api_key", "env_var": "LINEAR_KEY"})
    stores["state"]["vault"] = MCPCredentials(env={}, missing={"mcp_server:linear:key": ""})

    with pytest.raises(MCPCredentialUnavailable):
        await instance_environment("linear", config, _ctx(config))


@pytest.mark.asyncio
async def test_a_sign_ins_expiry_is_answered_so_the_owner_knows_when_it_is_due(stores) -> None:
    stores["state"]["use"] = SimpleNamespace(ok=True, value="ya29.x", kind="sign_in",
                                             expires_at="2026-11-14T21:00:00+00:00", state="connected", reason="")
    config = _config(auth={"type": "oauth2", "env_var": "GITHUB_TOKEN"})

    env, expires_at = await instance_environment("github", config, _ctx(config))

    assert env["GITHUB_TOKEN"] == "ya29.x" and expires_at == "2026-11-14T21:00:00+00:00"
