"""
Motet - Bundle Credential Spaces in the Vault Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A bundle's credential space (``bundle:{bundle}:…``) in the vault: the
    vault service places a tenant-scope row with no owner and a user-scope
    row under the principal its id names; the generic JWT vault API refuses
    ``bundle:`` ids and lists the spaces read-only, grouped by bundle; on
    ``/resolve`` a bundle seat reads only its own space, and on ``/store``
    and ``/delete`` a bundle seat writes only its own space and no other
    seat writes one; ``credential_space`` reports each declared
    secret's status (never the value), sets and clears secrets with audit
    rows, and deletes a bundle's space on uninstall.

Dependencies:
    - tests.fixtures.memory_vault: the vault service on a MemoryRedis and the
      unit conftest's in-memory record
    - motet.interfaces.api.v1.vault: the router on a bare FastAPI app
    - motet.core.bundles.credential_space

Usage:
    pytest tests/unit/interfaces/api/test_vault_bundle_spaces.py -q

Notes:
    - ``lease_bundle_id`` is patched on the vault API module: the seat
      registry is not what these tests exercise.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import motet.interfaces.api.v1.vault as vault_api
from motet.core.bundles import credential_space as spaces
from motet.core.security.vault_service import (
    CredentialAccessRequest,
    CredentialScope,
    CredentialType,
)
from motet.core.types import Principal

pytestmark = pytest.mark.unit

BUNDLE_SEAT = Principal(id="seat:core_b1", tenant_id="acme", roles=["seat"],
                        claims={"auth_type": "seat_lease", "seat_role": "bundle", "seat_id": "core_b1",
                                "lease_hash": "h"})
WORKER_SEAT = Principal(id="seat:core_w1", tenant_id="acme", roles=["seat"],
                        claims={"auth_type": "seat_lease", "seat_role": "worker", "seat_id": "core_w1",
                                "lease_hash": "h"})
ADMIN = Principal(id="acme-admin", tenant_id="acme", roles=["tenant-admin"])


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch):
    from tests.fixtures.memory_vault import memory_vault

    service, _ = memory_vault(monkeypatch)
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: service)
    monkeypatch.setattr(vault_api, "lease_bundle_id",
                        lambda principal: "sales" if principal is BUNDLE_SEAT else None)
    return service


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda envelope: seen.append(dict(envelope)))
    return seen


def _store(vault: Any, credential_id: str, principal_id: str, data: Optional[Dict[str, Any]] = None,
           scope: CredentialScope = CredentialScope.PRINCIPAL, tenant_id: Optional[str] = "acme") -> bool:
    return vault.store_credential(
        credential_id=credential_id, credential_data=data or {"value": "v-12345678"},
        credential_type=CredentialType.CUSTOM, scope=scope,        principal_id=principal_id, tenant_id=tenant_id,
    )


def _read(vault: Any, credential_id: str, principal_id: str, tenant_id: str = "acme") -> Optional[Dict[str, Any]]:
    return vault.retrieve_credential(CredentialAccessRequest(
        principal_id=principal_id, tenant_id=tenant_id, credential_key=credential_id)).credential_data


# --- the vault service places a bundle's rows by their id ---


def test_a_tenant_scope_row_belongs_to_the_bundle_not_its_writer(vault: Any) -> None:
    assert _store(vault, "bundle:sales:cursor", "ada")  # asked for principal scope: placed as tenant scope
    assert _read(vault, "bundle:sales:cursor", "bob") == {"value": "v-12345678"}
    assert _read(vault, "bundle:sales:cursor", "bob", tenant_id="globex") is None
    metadata, _ = vault.read_tenant_row("acme", "bundle:sales:cursor")
    assert metadata["principal_id"] in ("", None) and metadata["created_by"] == "ada"
    assert vault.delete_credential(credential_id="bundle:sales:cursor", principal_id="bob", tenant_id="acme")


def test_a_user_scope_row_is_its_principals_alone(vault: Any) -> None:
    assert not _store(vault, "bundle:sales:user:ada:token", "bob")  # bob cannot write ada's value
    assert _store(vault, "bundle:sales:user:ada:token", "ada")
    assert _read(vault, "bundle:sales:user:ada:token", "ada") == {"value": "v-12345678"}
    assert _read(vault, "bundle:sales:user:ada:token", "bob") is None
    assert not vault.delete_credential(credential_id="bundle:sales:user:ada:token", principal_id="bob",
                                       tenant_id="acme")


def test_a_bundle_row_needs_a_tenant_and_a_well_formed_id(vault: Any) -> None:
    assert not _store(vault, "bundle:sales:cursor", "ada", tenant_id=None)
    assert not _store(vault, "bundle:Sales!:cursor", "ada")
    assert not _store(vault, "bundle:sales", "ada")


# --- the JWT vault API ---


@pytest.mark.parametrize("credential_id", ["bundle:sales:api_key", "bundle:sales:user:ada:token"])
async def test_the_jwt_vault_api_refuses_a_bundle_space(vault: Any, credential_id: str) -> None:
    store = vault_api.StoreCredentialRequest(
        credential_id=credential_id, credential_data={"value": "x"}, credential_type=CredentialType.CUSTOM,
        scope=CredentialScope.TENANT)
    for call in (
        lambda: vault_api.store_credential(store, principal=ADMIN),
        lambda: vault_api.retrieve_credential(vault_api.RetrieveCredentialRequest(credential_key=credential_id),
                                              principal=ADMIN),
        lambda: vault_api.delete_credential(vault_api.DeleteCredentialRequest(credential_id=credential_id),
                                            principal=ADMIN),
    ):
        with pytest.raises(HTTPException) as refused:
            await call()
        assert refused.value.status_code == 403 and "/api/v1/bundles/sales/secrets" in refused.value.detail
    assert vault.tenant_credential_ids("acme") == []


async def test_the_listing_shows_bundle_spaces_read_only_grouped_by_bundle(vault: Any) -> None:
    _store(vault, "github_oauth_tokens", "acme-admin", scope=CredentialScope.TENANT)
    _store(vault, "bundle:sales:api_key", "acme-admin")
    _store(vault, "bundle:sales:user:ada:token", "ada")
    _store(vault, "bundle:crm:cursor", "ada")

    listed = await vault_api.list_credentials(tenant_id=None, project_id=None, credential_type=None, principal=ADMIN)

    assert [c["credential_id"] for c in listed["credentials"]] == ["github_oauth_tokens"]
    groups = {g["bundle_id"]: g["credentials"] for g in listed["bundle_spaces"]}
    assert list(groups) == ["crm", "sales"]
    assert [(r["name"], r["scope"], r["principal_id"]) for r in groups["sales"]] == [
        ("api_key", "tenant", None), ("token", "user", "ada")]
    assert all("value" not in r and "credential_data" not in r for rows in groups.values() for r in rows)


# --- seats ---


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(vault_api.router)
    app.dependency_overrides[vault_api._get_seat_lease_principal] = lambda: principal
    return TestClient(app)


def _seat_store(principal: Principal, key: str, scope: str = "tenant"):
    return _client(principal).post("/api/v1/vault/store", json={
        "credential_key": key, "credential_data": {"value": "x-12345678"}, "scope": scope})


def test_a_bundle_seat_writes_its_own_space_and_nothing_else(vault: Any) -> None:
    assert _seat_store(BUNDLE_SEAT, "bundle:sales:cursor").json()["ok"] is True
    assert _client(BUNDLE_SEAT).post("/api/v1/vault/delete", json={"credential_key": "bundle:sales:cursor"}).json()["ok"]
    for key in ("bundle:crm:cursor", "github_oauth_tokens"):
        assert _seat_store(BUNDLE_SEAT, key).status_code == 403, key
        assert _client(BUNDLE_SEAT).post("/api/v1/vault/delete", json={"credential_key": key}).status_code == 403
    assert vault.tenant_credential_ids("acme") == []


def test_a_bundle_seat_neither_reads_writes_nor_deletes_a_persons_sign_in(vault: Any) -> None:
    sign_in = "oauth:tokens:google_workspace:acme:default:ada"
    _store(vault, sign_in, "ada", data={"access_token": "ya29.hers", "refresh_token": "1//hers"})
    body = {"credential_key": sign_in, "principal_id": "ada"}
    read = _client(BUNDLE_SEAT).post("/api/v1/vault/resolve", json=body)
    assert read.status_code == 403 and "a person's sign-in" in read.json()["detail"] and "ya29" not in read.text
    stored = _client(BUNDLE_SEAT).post("/api/v1/vault/store", json={
        **body, "credential_data": {"access_token": "theirs"}, "scope": "principal"})
    assert stored.status_code == 403
    assert _client(BUNDLE_SEAT).post("/api/v1/vault/delete", json=body).status_code == 403
    assert _read(vault, sign_in, "ada") == {"access_token": "ya29.hers", "refresh_token": "1//hers"}  # untouched


@pytest.mark.parametrize("principal", [WORKER_SEAT], ids=["worker-seat"])
def test_no_other_seat_writes_a_bundle_space(vault: Any, principal: Principal) -> None:
    assert _seat_store(principal, "bundle:sales:cursor").status_code == 403
    assert _client(principal).post("/api/v1/vault/delete",
                                   json={"credential_key": "bundle:sales:cursor"}).status_code == 403
    assert _seat_store(principal, "github_oauth_tokens").json()["ok"] is True  # its tenant's own rows still write


def test_a_bundle_seat_resolves_only_its_own_space(vault: Any) -> None:
    _store(vault, "bundle:sales:api_key", "acme-admin")
    _store(vault, "bundle:crm:api_key", "acme-admin")
    own = _client(BUNDLE_SEAT).post("/api/v1/vault/resolve", json={"credential_key": "bundle:sales:api_key"})
    assert own.json()["found"] is True and own.json()["credential_data"] == {"value": "v-12345678"}
    other = _client(BUNDLE_SEAT).post("/api/v1/vault/resolve", json={"credential_key": "bundle:crm:api_key"})
    assert other.status_code == 403
    # A worker seat runs platform bundles in-process: it reads a space of its tenant.
    assert _client(WORKER_SEAT).post("/api/v1/vault/resolve",
                                     json={"credential_key": "bundle:crm:api_key"}).json()["found"] is True


# --- credential_space: secret status, set / clear, the uninstall delete ---

DECLARED = [{"name": "api_key", "description": "The CRM key", "required": True},
            {"name": "region", "description": "", "required": False}]


def test_secret_status_says_set_when_by_whom_and_the_last_four_never_the_value(vault: Any, audits) -> None:
    assert spaces.missing_required(vault, "acme", "sales", DECLARED) == ["api_key"]
    assert spaces.set_secret(vault, "acme", "sales", "api_key", "sk-crm-abcdefgh9876", actor="acme-admin")
    status = {s["name"]: s for s in spaces.secret_status(vault, "acme", "sales", DECLARED)}
    assert status["api_key"]["set"] is True and status["api_key"]["last_four"] == "9876"
    assert status["api_key"]["set_by"] == "acme-admin" and status["api_key"]["set_at"]
    assert status["region"] == {"name": "region", "description": "", "required": False, "set": False,
                                "set_at": None, "set_by": None, "last_four": None}
    assert "sk-crm-abcdefgh9876" not in repr(status)
    assert spaces.missing_required(vault, "acme", "sales", DECLARED) == []
    assert spaces.missing_required(vault, "globex", "sales", DECLARED) == ["api_key"]
    # The bundle's code reads it as {"value": ...}.
    assert _read(vault, "bundle:sales:api_key", "any-user") == {"value": "sk-crm-abcdefgh9876"}

    assert spaces.clear_secret(vault, "acme", "sales", "api_key", actor="acme-admin")
    assert spaces.missing_required(vault, "acme", "sales", DECLARED) == ["api_key"]
    assert [(a["command_type"], a["task_id"], a["tenant_id"], a["principal_id"]) for a in audits] == [
        ("api.bundle_secret_set", "bundle:sales:api_key", "acme", "acme-admin"),
        ("api.bundle_secret_cleared", "bundle:sales:api_key", "acme", "acme-admin")]
    assert all("sk-crm" not in repr(a) for a in audits)


def test_a_short_value_shows_no_last_four(vault: Any, audits) -> None:
    spaces.set_secret(vault, "acme", "sales", "api_key", "short", actor="acme-admin")
    assert spaces.secret_status(vault, "acme", "sales", DECLARED)[0]["last_four"] is None


def test_uninstall_deletes_every_row_of_the_space_in_that_tenant_only(vault: Any) -> None:
    _store(vault, "bundle:sales:api_key", "acme-admin")
    _store(vault, "bundle:sales:user:ada:token", "ada")
    _store(vault, "bundle:salesforce:api_key", "acme-admin")  # another bundle whose name starts the same
    _store(vault, "bundle:sales:api_key", "globex-admin", tenant_id="globex")
    _store(vault, "github_oauth_tokens", "acme-admin", scope=CredentialScope.TENANT)

    out = spaces.delete_bundle_space(vault, "acme", "sales")

    assert sorted(out["deleted"]) == ["bundle:sales:api_key", "bundle:sales:user:ada:token"] and out["failed"] == []
    assert vault.tenant_credential_ids("acme") == ["bundle:salesforce:api_key", "github_oauth_tokens"]
    assert vault.tenant_credential_ids("globex") == ["bundle:sales:api_key"]


def test_remove_row_reaches_only_the_named_bundles_space(vault: Any, audits) -> None:
    _store(vault, "bundle:sales:user:ada:token", "ada")
    assert not spaces.remove_row(vault, "acme", "crm", "bundle:sales:user:ada:token", actor="acme-admin")
    assert spaces.remove_row(vault, "acme", "sales", "bundle:sales:user:ada:token", actor="acme-admin")
    assert vault.tenant_credential_ids("acme") == []
    assert audits[-1]["command_type"] == "api.bundle_credential_removed"
