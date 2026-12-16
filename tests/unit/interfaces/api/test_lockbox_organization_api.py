"""
Motet - The organization's lockbox API: its admin saves, shares, switches and removes an organization entry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    ``/api/v1/lockbox/organization``: only the organization's admin (or a
    platform admin naming it) reads or changes it. A saved token is checked
    first and its row says the account and last four, never the token
    (OL8); the vault's raw routes refuse the row's id and leave it out of
    their listing. A share is refused for a name no installed bundle
    declares (OL5) and needs an entry; a made share allows the caller
    server in the same step and answers the refused call under "Needs
    you" (OL1, OL2). Every change writes its Audit row first, and nothing
    changes when it cannot.

Dependencies:
    - fastapi.testclient; tests.fixtures (memory records, memory vault)
    - motet.core.security.lockbox_org / lockbox_shares

Usage:
    pytest tests/unit/interfaces/api/test_lockbox_organization_api.py -q
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
from fastapi.testclient import TestClient

from motet.core.security import lockbox as lb
from motet.core.security import lockbox_org as org
from motet.core.security import lockbox_shares as shares
from motet.core.security import lockbox_templates as templates

ADMIN = {"X-Principal-Id": "u-admin", "X-Tenant-Id": "acme", "X-Project-Id": "default", "X-Roles": "tenant-admin"}
MEMBER = {**ADMIN, "X-Principal-Id": "u-ada", "X-Roles": ""}
STAFF = {"X-Principal-Id": "staff", "X-Tenant-Id": "operator", "X-Project-Id": "default", "X-Roles": "motet-admin"}

TOKEN = "ghp_ORGSECRETVALUE0123456789WXYZ"
BOT = "triage/bot"
USERS: Dict[str, List[Dict[str, str]]] = {
    "github": [{"server_id": "github", "title": "GitHub", "as": "caller"}],
}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> Any:
    from motet.core.bundles.run_as import DeclaredRunAs
    from tests.fixtures.memory_vault import memory_vault

    memory_records["tenant"].seed("acme", "default")
    memory_records["tenant"].seed("operator", "default")
    templates.reload_templates(Path(__file__).resolve().parents[4] / "config" / "lockbox_templates.yaml")
    service, redis = memory_vault(monkeypatch)
    monkeypatch.setattr("motet.core.security.vault_client._vault_client", None)
    monkeypatch.setattr("motet.core.security.encryption_service._encryption_service", None)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.core.tenancy.tenant_registry.get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.interfaces.api.v1.vault.get_vault_service", lambda: service)
    monkeypatch.setattr(org, "entry_users", lambda tenant_id: USERS)
    monkeypatch.setattr(org, "organization_entry_servers", lambda tenant_id: {})
    monkeypatch.setattr("motet.core.bundles.run_as.installed_run_as", lambda tenant_id, redis=None: {
        "triage": DeclaredRunAs(namespace="triage", entries=(BOT,))})
    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_services", lambda tenant: {})
    monkeypatch.setattr("motet.core.workers.events.global_bus.publish", lambda event: None)
    service.redis = redis
    from motet.core.tenancy.tenant_projection import project_tenant

    memory_records["tenant"]._bump("acme")
    assert project_tenant(redis, memory_records["tenant"], "acme")

    async def _check(template: Any, value: str, **_k: Any) -> lb.CheckResult:
        if value != TOKEN:
            return lb.CheckResult(outcome=lb.CHECK_REFUSED, status=401)
        return lb.CheckResult(outcome=lb.CHECK_OK, status=200, account="acme-bot", checked_at="2026-11-20T09:00:00Z")

    monkeypatch.setattr(org, "run_check", _check)
    return service


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    written: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: written.append({**envelope, "strict": strict}))
    return written


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, world: Any) -> Iterator[TestClient]:
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    from motet.interfaces.http import create_app

    yield TestClient(create_app())


def _save(client: TestClient, token: str = TOKEN, **body: Any) -> Any:
    return client.put("/api/v1/lockbox/organization/entries/github", headers=ADMIN, json={"token": token, **body})


def test_only_the_organizations_admin_reads_or_changes_it(client: TestClient, audit: List[Dict[str, Any]]) -> None:
    assert client.get("/api/v1/lockbox/organization", headers=MEMBER).status_code == 403
    assert _save(client).status_code == 200
    assert client.put("/api/v1/lockbox/organization/entries/github", headers=MEMBER,
                      json={"token": TOKEN}).status_code == 403
    assert client.put("/api/v1/lockbox/organization/entries/github/shares", headers=MEMBER,
                      json={"principal": BOT}).status_code == 403
    assert client.delete("/api/v1/lockbox/organization/entries/github", headers=MEMBER).status_code == 403
    # A platform admin names the organization.
    staff = client.get("/api/v1/lockbox/organization", headers=STAFF, params={"tenant_id": "acme"})
    assert staff.status_code == 200 and staff.json()["tenant_id"] == "acme"


def test_ol8_a_saved_token_is_described_and_never_returned(client: TestClient, world: Any,
                                                           audit: List[Dict[str, Any]]) -> None:
    saved = _save(client)
    assert saved.status_code == 200, saved.text
    row = saved.json()
    assert (row["account"], row["last4"], row["state"], row["scope"], row["made_by"]) == (
        "acme-bot", "WXYZ", "connected", "organization", "u-admin")
    assert [a["command_type"] for a in audit] == ["api.organization_entry_saved"] and audit[0]["strict"]
    listed = client.get("/api/v1/lockbox/organization", headers=ADMIN)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert [e["entry"] for e in body["entries"]] == ["github"]
    assert body["entries"][0]["used_by"][0]["consumer"] == "mcp:github"
    assert body["service_principals"] == [{"principal": BOT, "bundle": "triage"}]
    assert "google_workspace" not in {s["entry"] for s in body["services"]}  # a sign-in only service: no token
    for text in (saved.text, listed.text):
        assert TOKEN not in text
    # The vault's raw routes refuse its id and leave it out of their listing.
    vault_id = org.org_entry_vault_id("github", "acme")
    assert vault_id in world.tenant_credential_ids("acme", "lockbox:org:")
    assert client.post("/api/v1/vault/credentials/retrieve", headers=ADMIN,
                       json={"credential_key": vault_id}).status_code == 403
    assert client.request("DELETE", "/api/v1/vault/credentials", headers=ADMIN,
                          json={"credential_id": vault_id}).status_code == 403
    assert client.post("/api/v1/vault/credentials", headers=ADMIN, json={
        "credential_key": vault_id, "credential_data": {"value": "x"}, "credential_type": "bearer_token",
        "scope": "tenant"}).status_code in (403, 422)
    assert vault_id not in client.get("/api/v1/vault/credentials", headers=ADMIN).text


def test_a_token_the_service_refuses_is_not_stored(client: TestClient, world: Any,
                                                   audit: List[Dict[str, Any]]) -> None:
    assert _save(client, "ghp_wrong_token_value_0000").status_code == 400
    assert world.tenant_credential_ids("acme", "lockbox:org:") == []
    assert client.put("/api/v1/lockbox/organization/entries/google_workspace", headers=ADMIN,
                      json={"token": TOKEN}).status_code == 404


def test_nothing_changes_when_the_audit_row_cannot_be_written(client: TestClient, world: Any,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(envelope: Dict[str, Any], strict: bool = False) -> None:
        raise ConnectionError("audit down")

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _down)
    assert _save(client).status_code == 503
    assert world.tenant_credential_ids("acme", "lockbox:org:") == []


def test_ol1_ol2_ol5_sharing_with_a_declared_service_principal(client: TestClient, world: Any,
                                                              audit: List[Dict[str, Any]]) -> None:
    share = "/api/v1/lockbox/organization/entries/github/shares"
    assert client.put(share, headers=ADMIN, json={"principal": BOT}).status_code == 409  # no entry yet
    assert _save(client).status_code == 200
    # OL1: a run as the bot was refused; the admin is told.
    shares.record_refusal("acme", "github", "default", BOT, "mcp:github", bundle="triage", redis=world.redis)
    [needs] = client.get("/api/v1/lockbox/organization", headers=ADMIN).json()["needs_you"]
    assert (needs["what"], needs["principal"], needs["bundle"], needs["consumer"]) == (
        "share", BOT, "triage", "mcp:github")
    # OL5: a name no installed bundle declares.
    refused = client.put(share, headers=ADMIN, json={"principal": "triage/other"})
    assert refused.status_code == 400 and "run_as" in refused.json()["detail"]
    made = client.put(share, headers=ADMIN, json={"principal": BOT})
    assert made.status_code == 200, made.text
    assert made.json() == {"entry": "github", "principal": BOT, "shared": True}
    body = client.get("/api/v1/lockbox/organization", headers=ADMIN).json()
    assert body["needs_you"] == []
    [row] = body["entries"]
    # The share names the bot and switches on no server.
    assert [s["principal"] for s in row["shared_with"]] == [BOT]
    assert (row["used_by"][0]["on"], row["used_by"][0]["recorded"]) == (False, False)
    import asyncio

    used = org.OrganizationLockbox(vault_service=world)
    assert asyncio.run(used.use("github", "acme", "default", "mcp:github", principal=BOT, run_as_bundle="triage")).state == \
        lb.STATE_NEEDS_CONSENT
    switched = client.put("/api/v1/lockbox/organization/entries/github/uses/mcp:github", headers=ADMIN,
                          json={"on": True})
    assert switched.status_code == 200 and switched.json()["used_by"][0]["by"] == "u-admin"
    assert [a["command_type"] for a in audit] == ["api.organization_entry_saved", "api.organization_entry_shared",
                                                  "api.organization_entry_use_set"]
    # OL2's read as the bot.
    got = asyncio.run(used.use("github", "acme", "default", "mcp:github", principal=BOT, run_as_bundle="triage"))
    assert (got.state, got.account) == (lb.STATE_CONNECTED, "acme-bot")
    # Stop sharing.
    assert client.put(share, headers=ADMIN, json={"principal": BOT, "shared": False}).status_code == 200
    assert client.put(share, headers=ADMIN, json={"principal": BOT, "shared": False}).status_code == 404


def test_a_check_rewrites_the_row_only_after_its_audit_row(client: TestClient, world: Any,
                                                             audit: List[Dict[str, Any]],
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    assert _save(client).status_code == 200
    checked = client.post("/api/v1/lockbox/organization/entries/github/check", headers=ADMIN)
    assert checked.status_code == 200 and checked.json()["outcome"] == "ok"
    assert [a["command_type"] for a in audit][-1] == "api.organization_entry_checked"

    def _down(envelope: Dict[str, Any], strict: bool = False) -> None:
        raise ConnectionError("audit down")

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _down)
    assert client.post("/api/v1/lockbox/organization/entries/github/check", headers=ADMIN).status_code == 503


def test_a_use_is_switched_and_the_entry_removed(client: TestClient, world: Any,
                                                 audit: List[Dict[str, Any]]) -> None:
    assert _save(client).status_code == 200
    use = "/api/v1/lockbox/organization/entries/github/uses/mcp:github"
    switched = client.put(use, headers=ADMIN, json={"on": False})
    assert switched.status_code == 200 and switched.json()["used_by"][0]["on"] is False
    assert client.put("/api/v1/lockbox/organization/entries/github/uses/mcp:other", headers=ADMIN,
                      json={"on": True}).status_code == 400
    removed = client.delete("/api/v1/lockbox/organization/entries/github", headers=ADMIN)
    assert removed.status_code == 200 and removed.json()["scope"] == "organization"
    assert client.delete("/api/v1/lockbox/organization/entries/github", headers=ADMIN).status_code == 404
    assert world.tenant_credential_ids("acme", "lockbox:org:") == []
    assert [a["command_type"] for a in audit][-1] == "api.organization_entry_removed"


def test_a_person_sees_which_servers_act_as_the_organization_by_its_account(
        client: TestClient, world: Any, audit: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(org, "organization_entry_servers",
                        lambda tenant_id: {"github": [{"server_id": "gh-org", "title": "GitHub (organization)"}]})
    monkeypatch.setattr("motet.core.security.lockbox.entry_askers", lambda tenant_id: {})
    from motet.core.types import Principal
    from motet.interfaces.api.shared.auth import get_current_principal

    # The person's Lockbox is a signed-in person's: ada, a member, in acme's default project.
    overrides = client.app.dependency_overrides  # type: ignore[attr-defined]
    overrides[get_current_principal] = lambda: Principal(id="u-ada", roles=["user"], tenant_id="acme",
                                                         project_id="default")
    before = client.get("/api/v1/lockbox/entries", headers=MEMBER)
    assert before.status_code == 200, before.text
    assert before.json()["organization_servers"] == [{"server_id": "gh-org", "title": "GitHub (organization)",
                                                      "entry": "github", "service_title": "GitHub", "account": ""}]
    overrides.pop(get_current_principal)  # the admin saves the organization's token
    assert _save(client).status_code == 200
    overrides[get_current_principal] = lambda: Principal(id="u-ada", roles=["user"], tenant_id="acme",
                                                         project_id="default")
    after = client.get("/api/v1/lockbox/entries", headers=MEMBER)
    assert after.json()["organization_servers"][0]["account"] == "acme-bot"
    assert TOKEN not in after.text and TOKEN[-4:] not in str(after.json()["organization_servers"])
