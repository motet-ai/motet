"""
Motet - Remote MCP server keys in the vault tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A remote MCP server's key (``mcp_server:{server}:key``): on
    ``/resolve`` only a worker seat's lease reads it (the worker that
    starts the server's seat sends it in the link's ``spawn``), and an
    OAuth server's sign-in record (``mcp_server:{server}:client``) no seat
    reads; no seat writes or deletes either; the JWT vault API neither
    returns, writes nor lists it; ``motet.vault`` in bundle code refuses
    it; and the vault integration maps it into the server's bridge as
    ``MOTET_REMOTE_MCP_CREDENTIAL``.

Dependencies:
    - tests.fixtures.memory_vault: the vault service on a MemoryRedis
    - motet.interfaces.api.v1.vault: the router on a bare FastAPI app
    - motet.core.security.vault_mcp_integration: the mapping into the server's environment

Usage:
    pytest tests/unit/interfaces/api/test_vault_mcp_server_key.py -q

Notes:
    - The seat principals carry the claims a lease resolves to; the seat
      registry is not what these tests exercise.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import motet.interfaces.api.v1.vault as vault_api
from motet.core.security.vault_service import CredentialScope, CredentialType
from motet.core.types import Principal
from motet_sdk.vault_ids import mcp_server_key_id, vault_platform_refusal

pytestmark = pytest.mark.unit

KEY_ID = mcp_server_key_id("linear")


def _seat(role: str) -> Principal:
    return Principal(id=f"seat:core_{role}", tenant_id="acme", roles=["seat"],
                     claims={"auth_type": "seat_lease", "seat_role": role, "seat_id": f"core_{role}", "lease_hash": "h"})


ADMIN = Principal(id="acme-admin", tenant_id="acme", roles=["tenant-admin"])


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch):
    from tests.fixtures.memory_vault import memory_vault

    service, _ = memory_vault(monkeypatch)
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: service)
    monkeypatch.setattr(vault_api, "lease_bundle_id", lambda principal: None)
    service.store_credential(credential_id=KEY_ID, credential_data={"api_key": "lin-123"},
                             credential_type=CredentialType.API_KEY, scope=CredentialScope.TENANT,
                             tenant_id="acme",
                             principal_id="acme-admin")
    return service


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(vault_api.router)
    app.dependency_overrides[vault_api._get_seat_lease_principal] = lambda: principal
    return TestClient(app)


def test_only_a_worker_seat_resolves_the_key(vault: Any) -> None:
    got = _client(_seat("worker")).post("/api/v1/vault/resolve", json={"credential_key": KEY_ID})
    assert got.status_code == 200 and got.json()["credential_data"]["api_key"] == "lin-123"
    for role in ("manager", "bundle", "mcp_server", "device_broker"):
        refused = _client(_seat(role)).post("/api/v1/vault/resolve", json={"credential_key": KEY_ID})
        assert refused.status_code == 403, role
        assert refused.json()["detail"] == "Only a worker seat resolves a remote MCP server's key"


def test_no_seat_resolves_a_sign_in_record(vault: Any) -> None:
    record_id = "mcp_server:linear:client"
    vault.store_credential(credential_id=record_id, credential_data={"client": {"client_secret": "s"}},
                           credential_type=CredentialType.OAUTH_TOKEN, scope=CredentialScope.TENANT,
                           tenant_id="acme", principal_id="acme-admin")
    for role in ("manager", "worker", "bundle", "mcp_server"):
        refused = _client(_seat(role)).post("/api/v1/vault/resolve", json={"credential_key": record_id})
        assert refused.status_code == 403 and "sign-in" in refused.json()["detail"], role
        stored = _client(_seat(role)).post("/api/v1/vault/store", json={
            "credential_key": record_id, "credential_data": {"x": 1}, "scope": "tenant"})
        assert stored.status_code == 403, role


@pytest.mark.parametrize("role", ["worker", "bundle"])
def test_no_seat_writes_or_deletes_the_key(vault: Any, role: str) -> None:
    stored = _client(_seat(role)).post("/api/v1/vault/store", json={
        "credential_key": KEY_ID, "credential_data": {"api_key": "x"}, "scope": "tenant"})
    assert stored.status_code == 403
    deleted = _client(_seat(role)).post("/api/v1/vault/delete", json={"credential_key": KEY_ID})
    assert deleted.status_code == 403


async def test_the_jwt_vault_api_neither_returns_nor_writes_the_key(vault: Any) -> None:
    store = vault_api.StoreCredentialRequest(
        credential_id=KEY_ID, credential_data={"api_key": "x"}, credential_type=CredentialType.API_KEY,
        scope=CredentialScope.TENANT)
    for call in (
        lambda: vault_api.store_credential(store, principal=ADMIN),
        lambda: vault_api.retrieve_credential(vault_api.RetrieveCredentialRequest(credential_key=KEY_ID),
                                              principal=ADMIN),
        lambda: vault_api.delete_credential(vault_api.DeleteCredentialRequest(credential_id=KEY_ID),
                                            principal=ADMIN),
    ):
        with pytest.raises(HTTPException) as refused:
            await call()
        assert refused.value.status_code == 403
    assert not vault_api._jwt_listed(KEY_ID, platform_admin=True)


def test_bundle_code_cannot_reach_the_key() -> None:
    assert "remote MCP server" in (vault_platform_refusal("get_credential", KEY_ID) or "")


def test_a_tenants_remote_key_is_mapped_into_its_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import mcp_installs
    from motet.core.commands.base import CommandContext
    from motet.core.security.vault_mcp_integration import VaultMCPIntegration

    server = {"transport": "remote", "remote": {"url": "https://mcp.linear.app/mcp", "auth": "key"},
              "visibility": "tenant", "tools": []}
    monkeypatch.setattr(mcp_installs, "server_definitions", lambda: {})
    monkeypatch.setattr(mcp_installs, "installed_mcp_services",
                        lambda tenant, fresh=False: {"linear": {"config": server}} if tenant == "acme" else {})

    class _Vault:
        last_failure = ""

        def get_credential(self, credential_key: str, **_: Any) -> Optional[Dict[str, Any]]:
            return {"api_key": "lin-123"} if credential_key == KEY_ID else None

    found = VaultMCPIntegration(vault_client=_Vault()).mcp_credentials(  # type: ignore[arg-type]
        "linear", CommandContext(task_id="t", tenant_id="acme", principal_id="p1", project_id="default"))
    assert found.env == {"MOTET_REMOTE_MCP_CREDENTIAL": "lin-123"}
    other = VaultMCPIntegration(vault_client=_Vault()).mcp_credentials(  # type: ignore[arg-type]
        "linear", CommandContext(task_id="t", tenant_id="globex", principal_id="p2", project_id="default"))
    assert other.env == {}


# --- the worker that starts a server's seat reads its credentials ---

@pytest.mark.parametrize("role, reads", [
    ("worker", True),
    ("manager", False),
    ("bundle", False),
    ("mcp_server", False),
    ("device_broker", False),
    (None, False),
])
def test_who_reads_an_mcp_servers_credentials(role: Any, reads: bool) -> None:
    assert vault_api._reads_mcp_credentials({"seat_role": role}) is reads


def test_the_entry_check_route_takes_a_worker_seat_only() -> None:
    guard = vault_api._ENTRY_CHECK_GUARD
    assert guard.seat_role == "worker" and guard.role_first is True
    # Asking an entry's state stays open to any seat.
    assert vault_api._ENTRY_STATE_GUARD.seat_role is None
