"""
Motet - Vault credential routes: a tenant admin's only, each with its Audit row

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    ``POST /api/v1/vault/credentials`` (store), ``POST
    /api/v1/vault/credentials/retrieve`` (a value) and ``DELETE
    /api/v1/vault/credentials`` are the tenant admin's only. Each writes its
    Audit row (``api.vault_credential_stored``, ``_read``, ``_deleted``)
    strictly before it acts, naming the credential and never its value;
    when the row cannot be written nothing is stored, read or deleted (503).
    A member is refused all three before anything is recorded or touched.
    A request's ``security_level`` is ignored and no row stores one.

Dependencies:
    - motet.interfaces.api.v1.vault: the routes
    - tests.fixtures.memory_vault: a vault service on an in-memory Valkey

Usage:
    pytest tests/unit/interfaces/api/test_vault_credential_audit.py -q

Notes:
    - ``record_api_action`` is replaced by a recorder that notes, for each
      row, whether the vault already held the credential when it was
      written; the unit conftest turns the real audit stream off.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.api.v1 import vault as vault_api

ADMIN = Principal(id="acme-admin", roles=["tenant-admin"], tenant_id="acme")
MEMBER = Principal(id="acme-user", roles=["user"], tenant_id="acme")
PLATFORM_ADMIN = Principal(id="motet-admin", roles=["motet-admin"], tenant_id="operator")
SECRET = "sk-zoom-not-in-any-row"


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch) -> Any:
    from tests.fixtures.memory_vault import memory_vault

    service, _ = memory_vault(monkeypatch)
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: service)
    return service


@pytest.fixture
def audit_rows(monkeypatch: pytest.MonkeyPatch, vault: Any) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []

    def record(envelope: Dict[str, Any], *, strict: bool = False) -> None:
        tenant = envelope["tenant_id"] if envelope["tenant_id"] != "operator" else None
        held = vault.credential_exists(envelope["item_ref"].split(":", 1)[1], tenant)
        rows.append({**envelope, "strict": strict, "held_then": held})

    monkeypatch.setattr("motet.core.audit.events.record_api_action", record)
    return rows


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(vault_api.router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


def _store(client: TestClient, credential_id: str = "zoom_api_key", **extra: Any) -> Any:
    return client.post("/api/v1/vault/credentials", json={
        "credential_id": credential_id, "credential_data": {"api_key": SECRET}, "credential_type": "api_key",
        "scope": "tenant", **extra})


def test_a_store_read_and_delete_each_write_their_row_first(vault: Any, audit_rows: List[Dict[str, Any]]) -> None:
    client = _client(ADMIN)
    assert _store(client).json()["success"] is True
    read = client.post("/api/v1/vault/credentials/retrieve", json={"credential_key": "zoom_api_key"})
    assert read.json()["credential_data"] == {"api_key": SECRET}
    assert client.request("DELETE", "/api/v1/vault/credentials",
                          json={"credential_id": "zoom_api_key"}).json()["success"] is True

    assert [(r["command_type"], r["held_then"]) for r in audit_rows] == [
        ("api.vault_credential_stored", False),  # written before the store
        ("api.vault_credential_read", True),
        ("api.vault_credential_deleted", True),  # written before the delete
    ]
    for row in audit_rows:
        assert row["strict"] is True
        assert (row["tenant_id"], row["principal_id"], row["item_ref"]) == ("acme", "acme-admin", "vault:zoom_api_key")
        assert SECRET not in repr(row)


@pytest.mark.parametrize("call", ["store", "read", "delete"])
def test_a_member_is_refused_before_anything_is_recorded_or_touched(
        vault: Any, audit_rows: List[Dict[str, Any]], call: str) -> None:
    assert _store(_client(ADMIN)).json()["success"] is True
    audit_rows.clear()
    client = _client(MEMBER)
    if call == "store":
        answer = _store(client, "member_key")
    elif call == "read":
        answer = client.post("/api/v1/vault/credentials/retrieve", json={"credential_key": "zoom_api_key"})
    else:
        answer = client.request("DELETE", "/api/v1/vault/credentials", json={"credential_id": "zoom_api_key"})
    assert answer.status_code == 403
    assert "tenant-admin" in answer.json()["detail"]
    assert audit_rows == []
    assert vault.credential_exists("zoom_api_key", "acme") and not vault.credential_exists("member_key", "acme")


@pytest.mark.parametrize("call", ["store", "read", "delete"])
def test_nothing_is_done_when_the_row_cannot_be_written(
        monkeypatch: pytest.MonkeyPatch, vault: Any, audit_rows: List[Dict[str, Any]], call: str) -> None:
    assert _store(_client(ADMIN)).json()["success"] is True

    def refuse(envelope: Dict[str, Any], *, strict: bool = False) -> None:
        raise ConnectionError("audit stream down")

    monkeypatch.setattr("motet.core.audit.events.record_api_action", refuse)
    client = _client(ADMIN)
    if call == "store":
        answer = _store(client, "new_key")
    elif call == "read":
        answer = client.post("/api/v1/vault/credentials/retrieve", json={"credential_key": "zoom_api_key"})
    else:
        answer = client.request("DELETE", "/api/v1/vault/credentials", json={"credential_id": "zoom_api_key"})
    assert answer.status_code == 503
    assert SECRET not in answer.text
    assert vault.credential_exists("zoom_api_key", "acme") and not vault.credential_exists("new_key", "acme")


def test_a_platform_row_is_recorded_in_the_platform_admins_organization(
        vault: Any, audit_rows: List[Dict[str, Any]]) -> None:
    assert _store(_client(PLATFORM_ADMIN), "langfuse").json()["success"] is True
    assert [(r["command_type"], r["tenant_id"]) for r in audit_rows] == [("api.vault_credential_stored", "operator")]


def test_a_security_level_in_the_request_is_ignored_and_never_stored(
        vault: Any, audit_rows: List[Dict[str, Any]]) -> None:
    from motet.core.security.vault_record import get_vault_record

    assert _store(_client(ADMIN), security_level="top_secret").json()["success"] is True
    row = get_vault_record().get("acme", "zoom_api_key")
    assert row is not None and "security_level" not in row.metadata
    listed = _client(ADMIN).get("/api/v1/vault/credentials").json()["credentials"]
    assert [sorted(c) for c in listed if c["credential_id"] == "zoom_api_key"][0] == sorted(
        ["credential_id", "credential_type", "scope", "principal_id", "tenant_id", "project_id", "description",
         "created_at", "expires_at", "tags"])
