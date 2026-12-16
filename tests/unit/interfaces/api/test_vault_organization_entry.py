"""
Motet - The vault's resolve and an organization's lockbox entry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    ``POST /api/v1/vault/resolve`` gives an organization's entry
    (``lockbox:org:…``) to a worker seat of its tenant only, and only when
    the lockbox's own checks hold for the project the read is for: the
    key's project, or the request's for the row that serves every project.
    The organization's own read needs a grant that verifies for the tenant
    and a server acting as the organization switched on there; a service
    principal's needs its grant, whose ``runas`` names the bundle the share
    holds for. Every other seat, and a read the records do not cover, is
    refused; ``/store`` and ``/delete`` refuse it to every seat.
    ``/entry-state`` passes the verified ``runas`` to the lockbox.

Dependencies:
    - fastapi.testclient; tests.fixtures.memory_vault
    - motet.interfaces.api.v1.vault; motet.core.security.lockbox_org

Usage:
    pytest tests/unit/interfaces/api/test_vault_organization_entry.py -q
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import motet.interfaces.api.v1.vault as vault_api
from motet.core.security import lockbox_org as org
from motet.core.security.user_grant_token import USER_GRANT_HEADER
from motet.core.security.vault_service import CredentialScope, CredentialType
from motet.core.types import Principal

pytestmark = pytest.mark.unit

EVERY_PROJECT = org.org_entry_vault_id("github", "acme")
RESEARCHS = org.org_entry_vault_id("github", "acme", "research")
BOT = "triage/bot"


def _seat(role: str) -> Principal:
    return Principal(id=f"seat:core_{role}", tenant_id="acme", roles=["seat"],
                     claims={"auth_type": "seat_lease", "seat_role": role, "seat_id": f"core_{role}", "lease_hash": "h"})


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    from tests.fixtures.memory_vault import memory_vault

    service, _ = memory_vault(monkeypatch)
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: service)
    monkeypatch.setattr(vault_api, "lease_bundle_id", lambda principal: None)
    for key in (EVERY_PROJECT, RESEARCHS):
        service.store_credential(credential_id=key, credential_data={"value": "ghp_org_token_value_4f2a"},
                                 credential_type=CredentialType.BEARER_TOKEN, scope=CredentialScope.TENANT,
                                 tenant_id="acme",
                                 principal_id=org.ORGANIZATION_PRINCIPAL)
    state: Dict[str, Any] = {"refusal": "", "asked": [], "tenant_grant": None, "runas": "triage"}

    def _consent(self: Any, entry: str, tenant: str, project: str, principal: str, *,
                 run_as_bundle: Optional[str] = None, consumer: Optional[str] = None) -> str:
        state["asked"].append((entry, project, principal, run_as_bundle))
        state["consumer"] = consumer
        return state["refusal"]

    monkeypatch.setattr(org.OrganizationLockbox, "consent_refusal", _consent)
    monkeypatch.setattr("motet.core.security.user_grant_check.check_tenant_grant",
                        lambda grant, **kw: state["tenant_grant"] if grant else "user grant refused: missing")
    monkeypatch.setattr("motet.core.security.user_grant_check.check_resolve_grant",
                        lambda grant, **kw: None if grant == "grant-for-bot" else "no grant")
    monkeypatch.setattr("motet.core.security.user_grant_check.verified_run_as",
                        lambda grant, **kw: state["runas"] if grant == "grant-for-bot" else "")
    return state


def _resolve(role: str, key: str = EVERY_PROJECT, principal: str = org.ORGANIZATION_PRINCIPAL,
             grant: str = "a-grant", project: Optional[str] = "default", consumer: Optional[str] = None) -> Any:
    app = FastAPI()
    app.include_router(vault_api.router)
    app.dependency_overrides[vault_api._get_seat_lease_principal] = lambda: _seat(role)
    body = {"credential_key": key, "principal_id": principal, "project_id": project,
            **({"consumer": consumer} if consumer else {})}
    return TestClient(app).post("/api/v1/vault/resolve", headers={USER_GRANT_HEADER: grant} if grant else {},
                                json=body)


def test_the_organizations_read_runs_the_lockboxs_checks_for_the_project(world: Dict[str, Any]) -> None:
    got = _resolve("worker")
    assert got.status_code == 200, got.text
    assert got.json()["credential_data"]["value"] == "ghp_org_token_value_4f2a"
    assert world["asked"][-1] == ("github", "default", org.ORGANIZATION_PRINCIPAL, None)
    world["refusal"] = org.REASON_USE_OFF  # an admin switched the server off there
    refused = _resolve("worker")
    assert refused.status_code == 403 and "use_off" in refused.json()["detail"]
    world["refusal"] = ""
    # Another project's own row is never read for this one, and a read names its project.
    assert _resolve("worker", RESEARCHS).status_code == 403
    assert _resolve("worker", RESEARCHS, project="research").status_code == 200
    assert _resolve("worker", project=None).status_code == 403
    # Only a worker seat, and only inside a command whose grant verifies for the tenant.
    for role in ("bundle", "manager", "mcp_server", "device_broker"):
        assert _resolve(role).status_code == 403, role
    assert _resolve("worker", grant="").status_code == 403


def test_a_service_principals_read_needs_its_grant_and_the_bundle_it_marks(world: Dict[str, Any]) -> None:
    got = _resolve("worker", principal=BOT, grant="grant-for-bot", consumer="mcp:github")
    assert got.status_code == 200, got.text
    assert world["asked"][-1] == ("github", "default", BOT, "triage")
    # The lockbox judges the server the seat names: the read is for that one server's use.
    assert world["consumer"] == "mcp:github"
    assert _resolve("worker", principal=BOT, grant="someone-elses").status_code == 403
    world["refusal"] = org.REASON_NOT_SERVICE_WORK
    assert _resolve("worker", principal=BOT, grant="grant-for-bot").status_code == 403
    assert _resolve("bundle", principal=BOT, grant="grant-for-bot").status_code == 403


def test_no_seat_writes_or_deletes_it(world: Dict[str, Any]) -> None:
    app = FastAPI()
    app.include_router(vault_api.router)
    app.dependency_overrides[vault_api._get_seat_lease_principal] = lambda: _seat("worker")
    client = TestClient(app)
    stored = client.post("/api/v1/vault/store", json={"credential_key": EVERY_PROJECT,
                                                      "credential_data": {"value": "x"}})
    assert stored.status_code == 403
    deleted = client.post("/api/v1/vault/delete", json={"credential_key": EVERY_PROJECT})
    assert deleted.status_code in (403, 404, 405)


def test_entry_state_passes_only_the_verified_mark(world: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    asked: Dict[str, Any] = {}

    class _Box:
        async def state(self, entry: str, tenant: str, project: Optional[str], principal: str, consumer: str, *,
                        run_as_bundle: Optional[str] = None, maker: Optional[str] = None) -> Any:
            from motet.core.security.lockbox import EntryState

            asked["run_as"] = run_as_bundle
            return EntryState(state="connected", kind="token")

    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: _Box())
    monkeypatch.setattr(vault_api, "_seat_entry_request", lambda *a, **k: ("acme", {"lease_hash": "h"}))
    app = FastAPI()
    app.include_router(vault_api.router)
    app.dependency_overrides[vault_api._get_seat_lease_principal] = lambda: _seat("worker")
    client = TestClient(app)
    body = {"entry": "github", "principal_id": BOT, "project_id": "default", "consumer": "mcp:github"}
    assert client.post("/api/v1/vault/entry-state", headers={USER_GRANT_HEADER: "grant-for-bot"},
                       json=body).status_code == 200
    assert asked["run_as"] == "triage"
    client.post("/api/v1/vault/entry-state", headers={USER_GRANT_HEADER: "unverified"}, json=body)
    assert asked["run_as"] == ""


def test_no_seat_resolves_an_organizations_sign_in_client(world: Dict[str, Any]) -> None:
    """The client secret of a sign-in the organization's admin defined is read by the API's OAuth manager alone."""
    key = org.sign_in_client_vault_id("org_crm", "acme")
    for role in ("worker", "bundle", "manager", "mcp_server", "device_broker"):
        refused = _resolve(role, key)
        assert refused.status_code == 403, role
    assert "sign-in client" in _resolve("worker", key).json()["detail"]
    assert world["asked"] == []  # refused before any record is asked
