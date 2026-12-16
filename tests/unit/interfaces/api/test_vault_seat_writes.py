"""
Motet - Vault Store / Delete for Seats Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    POST /api/v1/vault/store and /delete let a seat (vault lease) write its
    own tenant's vault. The tenant is the lease's; a lease writes for
    another of its tenant's principals only with a grant the check
    accepts.
    Tenant keys, platform-private and platform-shared credentials and the
    global and motet scopes are refused.

Dependencies:
    - motet.interfaces.api.v1.vault: the router on a bare FastAPI app
    - fastapi.testclient.TestClient

Usage:
    pytest tests/unit/interfaces/api/test_vault_seat_writes.py -q

Notes:
    - The lease dependency is overridden with a principal; the vault
      service and the grant check are replaced with recorders.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import motet.interfaces.api.v1.vault as vault_api
from motet.core.types import Principal

SEAT = Principal(id="core_seat1", tenant_id="globex", roles=["seat"],
                 claims={"auth_type": "seat_lease", "seat_role": "worker", "seat_id": "core_seat1", "lease_hash": "h"})


class _Vault:
    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.calls: List[tuple] = []

    def store_credential(self, **kw: Any) -> bool:
        self.calls.append(("store", kw))
        return self.answer

    def delete_credential(self, **kw: Any) -> bool:
        self.calls.append(("delete", kw))
        return self.answer


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch) -> _Vault:
    fake = _Vault()
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: fake)
    return fake


@pytest.fixture
def grants(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    state: Dict[str, Any] = {"refusal": None, "calls": []}

    def _check(grant: Optional[str], **kw: Any) -> Optional[str]:
        state["calls"].append({"grant": grant, **kw})
        return state["refusal"]

    monkeypatch.setattr("motet.core.security.user_grant_check.check_resolve_grant", _check)
    return state


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(vault_api.router)
    app.dependency_overrides[vault_api._get_seat_lease_principal] = lambda: principal
    return TestClient(app)


def _store(principal: Principal, **body: Any):
    payload = {"credential_key": "audit-test-key", "credential_data": {"api_key": "v"}, **body}
    return _client(principal).post("/api/v1/vault/store", json=payload, headers={"X-Motet-User-Grant": "g"})


def test_a_seat_stores_and_deletes_as_itself_in_its_tenant(vault: _Vault, grants: Dict[str, Any]) -> None:
    assert _store(SEAT).json() == {"ok": True, "error_message": None}
    op, kw = vault.calls[-1]
    assert op == "store" and kw["tenant_id"] == "globex" and kw["principal_id"] == "core_seat1"
    assert kw["credential_id"] == "audit-test-key" and kw["scope"].value == "principal"
    response = _client(SEAT).post("/api/v1/vault/delete", json={"credential_key": "audit-test-key"})
    assert response.json()["ok"] is True
    assert vault.calls[-1] == ("delete", {"credential_id": "audit-test-key", "principal_id": "core_seat1",
                                          "tenant_id": "globex"})
    assert grants["calls"] == []  # as itself: no grant needed


def test_a_seat_writes_for_one_of_its_tenants_users_under_the_grant_check(vault: _Vault, grants: Dict[str, Any]) -> None:
    from motet.core.security.user_grant_token import USER_GRANT_HEADER

    response = _client(SEAT).post("/api/v1/vault/store", headers={USER_GRANT_HEADER: "grant-1"}, json={
        "credential_key": "audit-test-key", "credential_data": {"api_key": "v"}, "principal_id": "globex-user"})
    assert response.json()["ok"] is True
    assert vault.calls[-1][1]["principal_id"] == "globex-user" and vault.calls[-1][1]["tenant_id"] == "globex"
    check = grants["calls"][-1]
    assert check["grant"] == "grant-1" and check["tenant_id"] == "globex" and check["principal_id"] == "globex-user"
    assert check["lease_hash"] == "h" and check["credential_key"] == "audit-test-key"

    grants["refusal"] = "grant missing"
    calls = len(vault.calls)
    response = _client(SEAT).post("/api/v1/vault/delete", json={"credential_key": "k", "principal_id": "globex-user"})
    assert response.status_code == 403 and "grant missing" in response.text
    assert len(vault.calls) == calls


@pytest.mark.parametrize("key", [
    "encryption:tenant:globex", "encryption:tenant:acme:previous",  # tenant keys, own or not
    "platform:user_grant_signing_key",                               # platform-private
    "openai_api_key", "langfuse:public", "system_config",            # platform-shared rows
    "xai_api_key", "provider:openai",                                # the platform's and a tenant's provider keys
])
def test_keys_and_platform_credentials_are_never_written(vault: _Vault, grants: Dict[str, Any], key: str) -> None:
    assert _store(SEAT, credential_key=key).status_code == 403
    assert _client(SEAT).post("/api/v1/vault/delete", json={"credential_key": key}).status_code == 403
    assert vault.calls == []


def test_only_principal_and_tenant_scopes_are_stored(vault: _Vault, grants: Dict[str, Any]) -> None:
    assert _store(SEAT, scope="tenant").json()["ok"] is True
    assert vault.calls[-1][1]["scope"].value == "tenant"
    for scope in ("global", "project"):
        assert _store(SEAT, scope=scope).status_code == 400
    assert len(vault.calls) == 1


def test_a_vault_that_did_not_write_answers_not_ok(monkeypatch: pytest.MonkeyPatch, grants: Dict[str, Any]) -> None:
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: _Vault(answer=False))
    assert _store(SEAT).json() == {"ok": False, "error_message": "The vault did not store it"}
    response = _client(SEAT).post("/api/v1/vault/delete", json={"credential_key": "missing"})
    assert response.json() == {"ok": False, "error_message": "Nothing deleted"}
