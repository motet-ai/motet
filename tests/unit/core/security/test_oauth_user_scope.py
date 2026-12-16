"""
Motet - MCP OAuth token user-scope unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-14

Description:
    Pins that an MCP OAuth token is one user's: OAuthManager stores, reads
    and deletes it only at
    ``oauth:tokens:{server}:{tenant}:{project}:{principal}``, and the MCP
    manager's vault env injection reads only that key. A token one
    principal stored is never returned for another principal in the same
    tenant and project, and a row at a broader key (project, tenant,
    global) is never read.

Dependencies:
    - pytest / asyncio
    - motet.core.security.oauth_manager: OAuthManager, _make_oauth_tokens_key
    - motet.core.security.vault_mcp_integration: VaultMCPIntegration

Usage:
    pytest tests/unit/core/security/test_oauth_user_scope.py -q

Notes:
    - The vault is an in-memory dict keyed by credential key that records
      every key it is asked for; OAuthManager is built with __new__ so no
      Valkey or vault client is created.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

import pytest

from motet.core.commands.base import CommandContext
from motet.core.security.oauth_manager import OAuthManager, _make_oauth_tokens_key
from motet.core.security.vault_mcp_integration import VaultMCPIntegration

TENANT = "acme"
PROJECT = "default"


class _Vault:
    """The vault client surface OAuthManager and VaultMCPIntegration use, keyed by credential key."""

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.reads: List[str] = []

    def store_credential(self, *, credential_key: str, credential_data: Dict[str, Any], **_kw: Any) -> None:
        self.rows[credential_key] = dict(credential_data)

    def get_credential(self, *, credential_key: str, **_kw: Any) -> Optional[Dict[str, Any]]:
        self.reads.append(credential_key)
        return self.rows.get(credential_key)

    def delete_credential(self, *, credential_key: str, **_kw: Any) -> bool:
        return self.rows.pop(credential_key, None) is not None


def _manager() -> OAuthManager:
    manager = OAuthManager.__new__(OAuthManager)
    manager.vault_client = _Vault()  # type: ignore[assignment]
    return manager


def test_the_token_key_is_the_user_key_and_needs_tenant_and_principal() -> None:
    assert _make_oauth_tokens_key("zoom", TENANT, "", "alice") == f"oauth:tokens:zoom:{TENANT}:default:alice"
    assert _make_oauth_tokens_key("zoom", TENANT, "alpha", "alice") == f"oauth:tokens:zoom:{TENANT}:alpha:alice"
    with pytest.raises(ValueError):
        _make_oauth_tokens_key("zoom", TENANT, PROJECT, "")
    with pytest.raises(ValueError):
        _make_oauth_tokens_key("zoom", "", PROJECT, "alice")


def test_a_token_stored_for_one_principal_is_not_returned_for_another_in_the_same_tenant() -> None:
    manager = _manager()

    async def _run() -> None:
        await manager.store_tokens("zoom", {"access_token": "alice-token"}, principal_id="alice",
                                   tenant_id=TENANT, project_id=PROJECT)
        stored = await manager.get_tokens("zoom", principal_id="alice", tenant_id=TENANT, project_id=PROJECT)
        assert stored is not None and stored.pop("_revision")  # the sign-in's revision, written with the tokens
        assert stored == {"access_token": "alice-token"}
        assert await manager.get_tokens("zoom", principal_id="bob", tenant_id=TENANT, project_id=PROJECT) is None
        status = await manager.get_oauth_status("zoom", principal_id="bob", tenant_id=TENANT, project_id=PROJECT)
        assert status["configured"] is False

    asyncio.run(_run())
    assert list(manager.vault_client.rows) == [f"oauth:tokens:zoom:{TENANT}:{PROJECT}:alice"]  # type: ignore[attr-defined]


def test_rows_at_broader_keys_are_never_read() -> None:
    manager = _manager()
    vault: _Vault = manager.vault_client  # type: ignore[assignment]
    for key in (f"oauth:tokens:zoom:{TENANT}:{PROJECT}", f"oauth:tokens:zoom:{TENANT}", "oauth:tokens:zoom:global"):
        vault.rows[key] = {"access_token": "someone-elses-token"}

    async def _run() -> None:
        assert await manager.get_tokens("zoom", principal_id="bob", tenant_id=TENANT, project_id=PROJECT) is None
        assert await manager.get_tokens("zoom", principal_id=None, tenant_id=TENANT, project_id=PROJECT) is None
        assert await manager.get_tokens("zoom", principal_id="bob", tenant_id=None, project_id=PROJECT) is None

    asyncio.run(_run())
    assert vault.reads == [f"oauth:tokens:zoom:{TENANT}:{PROJECT}:bob"]


def test_revoke_deletes_only_the_callers_user_key() -> None:
    manager = _manager()
    vault: _Vault = manager.vault_client  # type: ignore[assignment]

    async def _run() -> None:
        for who in ("alice", "bob"):
            await manager.store_tokens("zoom", {"access_token": f"{who}-token"}, principal_id=who,
                                       tenant_id=TENANT, project_id=PROJECT)
        assert await manager.delete_tokens("zoom", principal_id=None, tenant_id=TENANT, project_id=PROJECT) is False
        result = await manager.revoke_credentials("zoom", principal_id="bob", tenant_id=TENANT, project_id=PROJECT)
        assert result["success"] is True

    asyncio.run(_run())
    assert list(vault.rows) == [f"oauth:tokens:zoom:{TENANT}:{PROJECT}:alice"]


def _context(principal_id: str) -> CommandContext:
    return CommandContext(task_id="t", principal_id=principal_id, tenant_id=TENANT, project_id=PROJECT)


def test_mcp_env_injection_reads_only_the_calling_users_token_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "motet.core.security.vault_mcp_integration.get_service_auth_config",
        lambda _sid, _tenant=None: {"type": "oauth2", "env_var": "ZOOM_ACCESS_TOKEN", "token_field": "access_token"},
    )
    vault = _Vault()
    vault.rows[f"oauth:tokens:zoom:{TENANT}:{PROJECT}:alice"] = {"access_token": "alice-token"}
    vault.rows[f"oauth:tokens:zoom:{TENANT}"] = {"access_token": "tenant-token"}
    vault.rows["oauth:tokens:zoom:global"] = {"access_token": "global-token"}
    integration = VaultMCPIntegration(vault_client=vault)  # type: ignore[arg-type]

    assert integration.get_mcp_environment_variables("zoom", _context("alice")).get("ZOOM_ACCESS_TOKEN") == "alice-token"
    assert "ZOOM_ACCESS_TOKEN" not in integration.get_mcp_environment_variables("zoom", _context("bob"))
    assert "ZOOM_ACCESS_TOKEN" not in integration.get_mcp_environment_variables("zoom", _context(""))

    token_reads = [key for key in vault.reads if key.startswith("oauth:tokens:")]
    assert token_reads == [f"oauth:tokens:zoom:{TENANT}:{PROJECT}:alice", f"oauth:tokens:zoom:{TENANT}:{PROJECT}:bob"]
