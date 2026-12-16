"""
Motet - Services API tests: the organization's Lockbox services, and narrowing a platform service

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    ``GET /api/v1/services``: the organization's admin (or a platform admin
    naming the organization) reads one row per service: whose it is, what
    it takes, the hosts a workspace sends it to, what installed asks for
    it, how many people connected it and how many need to reconnect, and
    the organization's switches. No value, last four, account or expiry
    appears, though each is stored for the test. ``PUT
    /api/v1/services/{service}/narrowing`` stores the switches after an
    Audit row, projects them for the tenant's seats, refuses a service
    that is not the platform's, and writes nothing when the Audit row
    cannot be written. A member is refused both. The Lockbox API then
    answers a narrowed use 403, holds write back while the service is held
    to read, hides a service that is not offered from what a person can
    add, and carries the switches on each row.

Dependencies:
    - fastapi.testclient; tests.fixtures (memory records, memory vault, MemoryRedis)
    - motet.core.security.lockbox / lockbox_services / connection_health

Usage:
    pytest tests/unit/interfaces/api/test_services_api.py -q
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
from fastapi.testclient import TestClient

from motet.core.security import connection_health as health
from motet.core.security import lockbox as lb
from motet.core.security import lockbox_templates as templates
from motet.core.security.lockbox_services import narrowing_of, services_key
from motet.core.security.vault_service import CredentialScope, CredentialType

ADMIN = {"X-Principal-Id": "u-admin", "X-Tenant-Id": "acme", "X-Project-Id": "default", "X-Roles": "tenant-admin"}
MEMBER = {**ADMIN, "X-Principal-Id": "u-ada", "X-Roles": ""}
STAFF = {"X-Principal-Id": "staff", "X-Tenant-Id": "operator", "X-Project-Id": "default", "X-Roles": "motet-admin"}

TOKEN = "ghp_SECRETVALUE0123456789WXYZ"
ACCOUNT = "octocat-ada"
EXPIRY = "2031-04-05T06:07:08Z"
FORBIDDEN = (TOKEN, ACCOUNT, EXPIRY, TOKEN[-4:], "ya29.access", "last4", "expires_at", "access_token")
OFF = {"not_offered": False, "read_only": False, "not_for_agent_code": False, "not_for_skills_bundles": False}

ASKERS: Dict[str, List[Dict[str, Any]]] = {
    "github": [{"consumer": "mcp:github", "server_id": "github", "title": "GitHub"},
               {"consumer": "bundle:gh-skills", "title": "gh-skills", "bundle_id": "gh-skills",
                "bundle_type": "skills", "access": "read", "publisher": "acme", "hosts": ["api.github.com"]},
               {"consumer": "bundle:crm-tools", "title": "crm-tools", "bundle_id": "crm-tools",
                "bundle_type": "tools", "access": "", "publisher": "acme", "hosts": []}],
}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> Any:
    from tests.fixtures.memory_vault import memory_vault

    memory_records["tenant"].seed("acme", "default")
    memory_records["tenant"].seed("operator", "default")
    templates.reload_templates(Path(__file__).resolve().parents[4] / "config" / "lockbox_templates.yaml")
    service, redis = memory_vault(monkeypatch)
    # The routes read through the process's vault client, encryption service and OAuth manager: fresh ones for this test, so no
    # tenant key cached by an earlier test in this worker is used for acme's rows here.
    monkeypatch.setattr("motet.core.security.vault_client._vault_client", None)
    monkeypatch.setattr("motet.core.security.encryption_service._encryption_service", None)
    monkeypatch.setattr("motet.core.security.oauth_manager._oauth_manager", None)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.core.tenancy.tenant_registry.get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.interfaces.api.v1.vault.get_vault_service", lambda: service)
    monkeypatch.setattr("motet.core.security.lockbox.entry_askers", lambda tenant_id: ASKERS)
    service.redis = redis
    # acme's catalog is projected, as a provisioned tenant's is: its services are known (none narrowed).
    from motet.core.tenancy.tenant_projection import project_tenant

    memory_records["tenant"]._bump("acme")  # seeding writes no revision; provisioning does
    assert project_tenant(redis, memory_records["tenant"], "acme")
    return service


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, world: Any) -> Iterator[TestClient]:
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    from motet.core.types import Principal
    from motet.interfaces.api.shared.auth import get_current_principal
    from motet.interfaces.http import create_app

    app = create_app()
    # The Lockbox's routes are a signed-in person's: ada, a member, in acme's default project.
    app.dependency_overrides[get_current_principal] = lambda: Principal(id="u-ada", roles=["user"],
                                                                        tenant_id="acme", project_id="default")
    yield TestClient(app)


def _store(vault: Any, credential_id: str, principal: str, data: Dict[str, Any]) -> None:
    assert vault.store_credential(
        credential_id=credential_id, credential_data=data, credential_type=CredentialType.BEARER_TOKEN,
        scope=CredentialScope.PRINCIPAL,        principal_id=principal, tenant_id="acme")


@pytest.fixture
def stored(world: Any) -> Any:
    for person in ("u-ada", "u-bob", "u-cy"):
        _store(world, lb.entry_vault_id("github", "acme", person), person,
               {"value": TOKEN, "account": ACCOUNT, "last4": TOKEN[-4:], "expires_at": EXPIRY})
    _store(world, lb.sign_in_vault_id("google_workspace", "acme", "u-ada"), "u-ada",
           {"access_token": "ya29.access", "expires_at": EXPIRY})
    health.mark_needs_reconnect("acme", "github", "_all", "u-cy", reason=health.REASON_EXPIRED, redis=world.redis)
    return world


def _row(body: Dict[str, Any], service: str) -> Dict[str, Any]:
    return next(row for row in body["services"] if row["service"] == service)


def test_the_admin_sees_each_service_and_what_reaches_it_and_nothing_secret(client: TestClient, stored: Any) -> None:
    response = client.get("/api/v1/services", headers=ADMIN)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [row["service"] for row in body["services"]] == ["github", "google_workspace"]  # by title
    github = _row(body, "github")
    # No GitHub App on this stack: GitHub takes a token only, as a person's connect form says.
    assert (github["title"], github["source"], github["kinds"]) == ("GitHub", "platform", ["token"])
    assert "api.github.com" in github["hosts"] and github["reaches"]
    assert github["asked_by"] == [
        {"kind": "mcp_server", "id": "github", "title": "GitHub"},
        {"kind": "skills_bundle", "id": "gh-skills", "title": "gh-skills"},
        {"kind": "tools_bundle", "id": "crm-tools", "title": "crm-tools"}]
    assert (github["connected"], github["needs_reconnect"]) == (3, 1)
    assert github["narrowable"] is True and github["narrowed"] == OFF
    google = _row(body, "google_workspace")
    assert (google["connected"], google["needs_reconnect"], google["asked_by"]) == (1, 0, [])
    assert body["askers_known"] and body["people_known"] and body["reconnect_known"]
    text = json.dumps(body)
    assert not [word for word in FORBIDDEN if word in text]


def test_takes_offers_a_sign_in_only_where_the_platforms_client_is_configured(
        client: TestClient, stored: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    class _OAuth:
        def platform_client(self, entry: str) -> Any:
            return {"client_id": "app-id", "slug": "motet-test"} if entry == "github" else None

    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: _OAuth())
    body = client.get("/api/v1/services", headers=ADMIN).json()
    assert _row(body, "github")["kinds"] == ["token", "sign_in"]
    # A service that only signs in keeps its sign-in, configured or not.
    assert _row(body, "google_workspace")["kinds"] == ["sign_in"]


def test_a_member_is_refused_and_a_platform_admin_names_the_organization(client: TestClient, stored: Any) -> None:
    assert client.get("/api/v1/services", headers=MEMBER).status_code == 403
    assert client.put("/api/v1/services/github/narrowing", headers=MEMBER, json=OFF).status_code == 403
    named = client.get("/api/v1/services", headers=STAFF, params={"tenant_id": "acme"})
    assert named.status_code == 200 and _row(named.json(), "github")["connected"] == 3


def test_what_cannot_be_read_is_said_and_never_shown_as_none(client: TestClient, stored: Any,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("down")

    monkeypatch.setattr("motet.core.security.lockbox.entry_askers", _down)
    monkeypatch.setattr("motet.core.security.lockbox.held_services", _down)
    body = client.get("/api/v1/services", headers=ADMIN).json()
    assert (body["askers_known"], body["people_known"], body["reconnect_known"]) == (False, False, False)
    assert _row(body, "github")["asked_by"] == [] and _row(body, "github")["connected"] == 0


def test_narrowing_is_the_organizations_record_written_after_its_audit_row(
        client: TestClient, stored: Any, memory_records: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    written: List[Dict[str, Any]] = []

    def _record(envelope: Dict[str, Any], *, strict: bool = False) -> None:
        # The record is not written yet when the row is.
        written.append({**envelope, "strict": strict, "stored": dict(memory_records["tenant"].list_services("acme"))})

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _record)
    wanted = {**OFF, "read_only": True, "not_for_skills_bundles": True}
    response = client.put("/api/v1/services/github/narrowing", headers=ADMIN, json=wanted)
    assert response.status_code == 200, response.text
    row = response.json()
    assert row["narrowed"] == wanted and row["narrowed_by"] == "u-admin" and row["narrowed_at"]
    # Kept in the catalog and projected for the tenant's seats, which judge each use by it.
    assert json.loads(memory_records["tenant"].list_services("acme")["github"])["narrowing"] == wanted
    assert narrowing_of("acme", "github", redis=stored.redis).read_only
    assert stored.redis.hget(services_key("acme"), "github")
    assert len(written) == 1 and written[0]["command_type"] == "api.service_narrowing_set"
    assert (written[0]["tenant_id"], written[0]["principal_id"], written[0]["item_ref"]) == (
        "acme", "u-admin", "service:github")
    assert written[0]["detail"] == "read_only on, not_for_skills_bundles on"
    assert written[0]["strict"] is True and written[0]["stored"] == {}
    assert _row(client.get("/api/v1/services", headers=ADMIN).json(), "github")["narrowed"] == wanted
    # The same switches again change nothing and write no row.
    assert client.put("/api/v1/services/github/narrowing", headers=ADMIN, json=wanted).status_code == 200
    assert len(written) == 1
    # A platform admin narrows a named organization's service the same way.
    assert client.put("/api/v1/services/github/narrowing", headers=STAFF, params={"tenant_id": "acme"},
                      json=OFF).json()["narrowed"] == OFF


def test_only_a_platform_service_is_narrowed_and_only_with_its_switches(client: TestClient, stored: Any) -> None:
    assert client.put("/api/v1/services/linear/narrowing", headers=ADMIN, json=OFF).status_code == 400
    assert client.put("/api/v1/services/github/narrowing", headers=ADMIN,
                      json={**OFF, "allow_write": True}).status_code == 422


def test_nothing_changes_when_the_audit_row_cannot_be_written(client: TestClient, stored: Any,
                                                              monkeypatch: pytest.MonkeyPatch,
                                                              memory_records: Dict[str, Any]) -> None:
    def _refuse(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("audit down")

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _refuse)
    response = client.put("/api/v1/services/github/narrowing", headers=ADMIN, json={**OFF, "not_offered": True})
    assert response.status_code == 503
    assert memory_records["tenant"].list_services("acme") == {}
    assert not narrowing_of("acme", "github", redis=stored.redis).not_offered


# ------------------------------------------------------------------ the Lockbox API under a narrowing


def _narrow(client: TestClient, **switches: bool) -> None:
    assert client.put("/api/v1/services/github/narrowing", headers=ADMIN, json={**OFF, **switches}).status_code == 200


def _allow(client: TestClient, consumer: str, **body: Any) -> Any:
    return client.put(f"/api/v1/lockbox/entries/github/uses/{consumer}", headers=MEMBER, json={"on": True, **body})


@pytest.fixture
def code_allowed(monkeypatch: pytest.MonkeyPatch, world: Any, memory_records: Dict[str, Any]) -> None:
    """The project lets its members give the agent's own code their accounts, and the chat is the caller's."""
    from motet.core.tenancy.agent_accounts import agent_accounts_key

    # In the catalog, so a projection after a narrowing keeps it.
    memory_records["tenant"].projects[("acme", "default")]["agent_accounts"] = "on"
    world.redis.hset(agent_accounts_key("acme"), "default", "on")

    async def _own(_principal: Any, _conversation_id: str) -> None:
        return None

    monkeypatch.setattr("motet.interfaces.api.shared.ownership.own_conversation", _own)


def test_a_narrowed_use_is_refused_and_held_to_read_refuses_write(client: TestClient, stored: Any,
                                                                  code_allowed: None) -> None:
    assert _allow(client, "conversation:c1", access="write").status_code == 200
    _narrow(client, read_only=True)
    refused = _allow(client, "conversation:c1", access="write")
    assert refused.status_code == 403 and "read only" in refused.json()["detail"]
    assert _allow(client, "conversation:c1", access="read").status_code == 200
    _narrow(client, not_for_agent_code=True)
    refused = _allow(client, "conversation:c1")
    assert refused.status_code == 403 and "agent's own code" in refused.json()["detail"]
    # Switching a use off is always the person's to do, and a server the organization installed is not narrowed.
    assert client.put("/api/v1/lockbox/entries/github/uses/conversation:c1", headers=MEMBER,
                      json={"on": False}).status_code == 200
    assert _allow(client, "mcp:github").status_code == 200


def test_the_lockbox_rows_carry_the_switches_and_hide_a_service_nobody_may_add(
        client: TestClient, world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.security.lockbox.entry_askers", lambda tenant_id: {})
    listed = client.get("/api/v1/lockbox/entries", headers=MEMBER).json()["entries"]
    assert {row["entry"]: row["narrowed"] for row in listed}["github"] == OFF
    assert {row["entry"]: row["source"] for row in listed}["github"] == "platform"

    _narrow(client, not_offered=True)
    listed = client.get("/api/v1/lockbox/entries", headers=MEMBER).json()["entries"]
    assert "github" not in {row["entry"] for row in listed}
    saved = client.put("/api/v1/lockbox/entries/github", headers=MEMBER, json={"token": TOKEN})
    assert saved.status_code == 403 and "doesn't offer GitHub" in saved.json()["detail"]
    # Something the organization installed asks for it: the person may connect it, and sees why it is limited.
    monkeypatch.setattr("motet.core.security.lockbox.entry_askers", lambda tenant_id: ASKERS)
    row = next(r for r in client.get("/api/v1/lockbox/entries", headers=MEMBER).json()["entries"]
               if r["entry"] == "github")
    assert row["narrowed"]["not_offered"] is True


def test_allowing_a_governed_use_waits_while_the_organizations_services_are_not_projected(
        client: TestClient, stored: Any, code_allowed: None) -> None:
    stored.redis.delete("acme:tenant:catalog_rev")
    waiting = _allow(client, "conversation:c1")
    assert waiting.status_code == 503 and "can't be read just now" in waiting.json()["detail"]
    assert "GitHub" in waiting.json()["detail"]
    assert _allow(client, "mcp:github").status_code == 200  # a server is never narrowed
    # Showing a row, or adding an entry, is not a use: there the switches read as off until they can be read.
    import asyncio

    from motet.core.security.lockbox_services import Narrowing
    from motet.interfaces.api.v1 import lockbox as lockbox_api

    assert asyncio.run(lockbox_api._narrowing("acme", "github")) == Narrowing()


# ------------------------------------------------------------------ an organization's own token service

CRM = {"title": "Acme CRM", "description": "Customer records", "help": "Settings › API tokens › New token",
       "hosts": ["api.crm.example"], "header_format": "named", "header_name": "X-API-Key"}
CRM_TOKEN = "crm_SECRETVALUE0123456789ABCD"


@pytest.fixture
def private_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stack that allows private addresses resolves no name when a form is saved (the tests have no DNS)."""
    monkeypatch.setattr("motet.core.mcp.remote_bridge.allow_private", lambda *_a, **_k: True)


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []

    def _record(envelope: Dict[str, Any], *, strict: bool = False) -> None:
        rows.append({**envelope, "strict": strict, "stored": sorted(memory_records["tenant"].list_services("acme"))})

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _record)
    return rows


def _add(client: TestClient, **changes: Any) -> Any:
    return client.post("/api/v1/services", headers=ADMIN, json={**CRM, **changes})


def test_an_admin_adds_a_token_service_after_its_audit_row_and_members_see_whose_it_is(
        client: TestClient, world: Any, private_ok: None, audited: List[Dict[str, Any]],
        memory_records: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    response = _add(client)
    assert response.status_code == 201, response.text
    row = response.json()
    assert (row["service"], row["title"], row["source"], row["kinds"]) == (
        "org_acme_crm", "Acme CRM", "organization", ["token"])
    assert (row["hosts"], row["editable"], row["narrowable"], row["revision"]) == (["api.crm.example"], True, True, 1)
    assert row["form"]["header_name"] == "X-API-Key" and row["form"]["hosts"] == ["api.crm.example"]
    # The Audit row comes first, strictly, naming where a token goes; the record is not written yet.
    assert [(r["command_type"], r["item_ref"], r["strict"], r["stored"]) for r in audited] == [
        ("api.service_defined", "service:org_acme_crm", True, [])]
    assert "api.crm.example" in audited[0]["detail"] and "X-API-Key" in audited[0]["detail"]
    stored = json.loads(memory_records["tenant"].list_services("acme")["org_acme_crm"])
    assert stored["revision"] == 1 and stored["definition"]["proxy"]["hosts"] == ["api.crm.example"]
    # A member can add it from their Lockbox, which names the organization and where the token goes.
    monkeypatch.setattr("motet.core.security.lockbox.entry_askers", lambda tenant_id: {})
    listed = {r["entry"]: r for r in client.get("/api/v1/lockbox/entries", headers=MEMBER).json()["entries"]}
    crm = listed["org_acme_crm"]
    assert (crm["source"], crm["added_by"], crm["sent_to"], crm["listed"]) == (
        "organization", "acme", ["api.crm.example"], False)
    assert crm["help"].startswith("Settings") and listed["github"]["added_by"] == ""
    # Taken twice, the id is refused; a member may not add one.
    assert _add(client).status_code == 409
    assert client.post("/api/v1/services", headers=MEMBER, json=CRM).status_code == 403


@pytest.mark.parametrize("changes, words", [
    ({"hosts": ["*.crm.example"]}, "pattern"),
    ({"hosts": ["10.1.2.3"]}, "address"),
    ({"hosts": ["crm"]}, "two labels"),
    ({"hosts": ["api.crm.example:8443"]}, "not a host name"),
    ({"hosts": [f"h{i}.crm.example" for i in range(6)]}, "at most 5"),
    ({"hosts": []}, "at least one host"),
    ({"header_name": "Cookie"}, "Cookie"),
    ({"header_name": "Host"}, "Host"),
    ({"header_format": "basic"}, "header format"),
    ({"check_url": "https://elsewhere.example/me"}, "one of the service's hosts"),
    ({"check_url": "http://api.crm.example/me"}, "https"),
    ({"check_url": "https://api.crm.example/me?key=1"}, "no port, user, query"),
    ({"title": ""}, "title"),
    ({"id": "Bad-Id"}, "id is 2 to 31"),
])
def test_a_token_service_is_held_to_its_limits(client: TestClient, world: Any, private_ok: None,
                                               audited: List[Dict[str, Any]], changes: Dict[str, Any],
                                               words: str, memory_records: Dict[str, Any]) -> None:
    refused = _add(client, **changes)
    assert refused.status_code == 400, refused.text
    assert words in refused.json()["detail"]
    assert audited == [] and memory_records["tenant"].list_services("acme") == {}


def test_a_host_that_resolves_privately_is_refused_unless_the_stack_allows_it(
        client: TestClient, world: Any, audited: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    monkeypatch.setattr("motet.core.mcp.remote_bridge.allow_private", lambda *_a, **_k: False)
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *_a, **_k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7", 443))])
    refused = _add(client)
    assert refused.status_code == 400 and "non-public address" in refused.json()["detail"]
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *_a, **_k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))])
    assert _add(client).status_code == 201


@pytest.fixture
def crm(client: TestClient, world: Any, private_ok: None, code_allowed: None) -> Any:
    assert _add(client).status_code == 201
    saved = client.put("/api/v1/lockbox/entries/org_acme_crm", headers=MEMBER, json={"token": CRM_TOKEN})
    assert saved.status_code == 200, saved.text
    assert client.put("/api/v1/lockbox/entries/org_acme_crm/uses/conversation:c1", headers=MEMBER,
                      json={"on": True}).status_code == 200
    return world


def _crm_use(client: TestClient) -> Dict[str, Any]:
    rows = client.get("/api/v1/lockbox/entries", headers=MEMBER).json()["entries"]
    row = next(r for r in rows if r["entry"] == "org_acme_crm")
    return next(u for u in row["uses"] if u["consumer"] == "conversation:c1")


def _state(world: Any) -> Any:
    import asyncio

    box = lb.Lockbox(vault=lb.get_lockbox().vault, redis=world.redis)
    return asyncio.run(box.state("org_acme_crm", "acme", "default", "u-ada", "conversation:c1"))


def test_the_server_says_whether_a_change_asks_everyone_again_before_it_is_saved(
        client: TestClient, crm: Any, audited: List[Dict[str, Any]]) -> None:
    """Manage's Change dialog shows the server's answer, not a guess: words never ask again, a host does, and the
    form is judged as the save will store it. Nothing is saved or audited."""
    count = len(audited)

    def preview(**changes: Any) -> Dict[str, Any]:
        got = client.post("/api/v1/services/org_acme_crm/preview", headers=ADMIN, json={**CRM, **changes})
        assert got.status_code == 200, got.text
        return got.json()

    assert preview(title="Acme CRM (prod)") == {"service": "org_acme_crm", "revision": 1, "next_revision": 1,
                                                "asks_again": False, "connected": 1}
    # The same host written with spaces: where it goes does not move (Manage sends the form as it saves it).
    assert preview(hosts=[" api.crm.example "])["asks_again"] is False
    moved = preview(hosts=["api.crm.example", "files.crm.example"])
    assert (moved["next_revision"], moved["asks_again"]) == (2, True)
    assert len(audited) == count
    assert client.get("/api/v1/services", headers=ADMIN).json()["services"][0]["revision"] in (0, 1)
    # A member may not ask; the sign-in form is for a sign-in.
    assert client.post("/api/v1/services/org_acme_crm/preview", headers=MEMBER, json=CRM).status_code == 403
    assert client.post("/api/v1/services/org_acme_crm/sign-in/preview", headers=ADMIN,
                       json={**SIGN_IN}).status_code == 400


def test_a_change_to_where_it_goes_asks_each_person_again_and_a_change_of_words_does_not(
        client: TestClient, crm: Any, audited: List[Dict[str, Any]]) -> None:
    from motet.core.security.lockbox_services import REASON_SERVICE_CHANGED

    assert _state(crm).state == lb.STATE_CONNECTED and _crm_use(client)["service_changed"] is False
    # Title, description and help: the revision stays, every use stands.
    reworded = client.put("/api/v1/services/org_acme_crm", headers=ADMIN,
                          json={**CRM, "title": "Acme CRM (prod)", "help": "Ask IT"})
    assert reworded.status_code == 200 and reworded.json()["revision"] == 1
    assert _state(crm).state == lb.STATE_CONNECTED
    # The same form again writes nothing.
    count = len(audited)
    assert client.put("/api/v1/services/org_acme_crm", headers=ADMIN,
                      json={**CRM, "title": "Acme CRM (prod)", "help": "Ask IT"}).status_code == 200
    assert len(audited) == count
    # A new host: the revision rises, the Audit row says so, and the use waits for the person.
    moved = client.put("/api/v1/services/org_acme_crm", headers=ADMIN,
                       json={**CRM, "hosts": ["api.crm.example", "files.crm.example"]})
    assert moved.status_code == 200 and moved.json()["revision"] == 2
    assert audited[-1]["command_type"] == "api.service_changed" and "revision 1 to 2" in audited[-1]["detail"]
    found = _state(crm)
    assert (found.state, found.reason) == (lb.STATE_NEEDS_CONSENT, REASON_SERVICE_CHANGED)
    assert _crm_use(client)["service_changed"] is True
    # A switch is not an answer: 409, and the use still waits. Allow again is, at the revision it is now.
    assert client.put("/api/v1/lockbox/entries/org_acme_crm/uses/conversation:c1", headers=MEMBER,
                      json={"on": True}).status_code == 409
    assert client.put("/api/v1/lockbox/entries/org_acme_crm/uses/conversation:c1", headers=MEMBER,
                      json={"on": False}).status_code == 200
    assert _crm_use(client)["service_changed"] is True
    assert client.put("/api/v1/lockbox/entries/org_acme_crm/uses/conversation:c1", headers=MEMBER,
                      json={"on": True, "approve_changed": True}).status_code == 200
    assert _state(crm).state == lb.STATE_CONNECTED and _crm_use(client)["service_changed"] is False
    # The header format is where it goes too.
    assert client.put("/api/v1/services/org_acme_crm", headers=ADMIN,
                      json={**CRM, "hosts": ["api.crm.example", "files.crm.example"], "header_format": "bearer",
                            "header_name": ""}).json()["revision"] == 3
    assert _state(crm).reason == REASON_SERVICE_CHANGED


def test_the_organization_narrows_its_own_service_and_a_remote_servers_sign_in_is_not_changed_here(
        client: TestClient, crm: Any, memory_records: Dict[str, Any]) -> None:
    narrowed = client.put("/api/v1/services/org_acme_crm/narrowing", headers=ADMIN,
                          json={**OFF, "not_for_agent_code": True})
    assert narrowed.status_code == 200 and narrowed.json()["narrowed"]["not_for_agent_code"] is True
    assert narrowed.json()["revision"] == 1  # a narrowing is no change to where it goes
    assert _state(crm).reason == "organization_not_for_code"
    from motet.core.security.lockbox_services import remote_definition
    from motet.core.tenancy.tenant_registry import TenantRegistry

    TenantRegistry().set_service_definition("acme", "org_supabase", remote_definition("supabase", {
        "authorization_endpoint": "https://api.supabase.com/auth", "token_endpoint": "https://api.supabase.com/t",
        "scopes": []}), mcp_server="supabase", updated_by="u-admin")
    body = client.get("/api/v1/services", headers=ADMIN).json()
    assert (_row(body, "org_supabase")["editable"], _row(body, "org_supabase")["narrowable"]) == (False, False)
    assert client.put("/api/v1/services/org_supabase", headers=ADMIN, json=CRM).status_code == 400
    assert client.put("/api/v1/services/org_supabase/narrowing", headers=ADMIN, json=OFF).status_code == 400
    assert client.get("/api/v1/services/org_supabase/removal", headers=ADMIN).status_code == 400
    assert client.put("/api/v1/services/org_nothing", headers=ADMIN, json=CRM).status_code == 404
    # One id, one kind: a remote server's sign-in never replaces the token service of the same id.
    from motet.core.tenancy.tenant_registry import TenantValidationError

    with pytest.raises(TenantValidationError, match="already a token service"):
        TenantRegistry().set_service_definition("acme", "org_acme_crm", remote_definition("acme_crm", {
            "authorization_endpoint": "https://a.example/x", "token_endpoint": "https://a.example/t"}),
            mcp_server="acme_crm", updated_by="u-admin")
    assert _add(client, id="supabase").status_code == 409  # taken by the remote server's sign-in


def test_removing_a_service_says_who_loses_it_and_removes_their_entries_after_its_audit_row(
        client: TestClient, crm: Any, audited: List[Dict[str, Any]], memory_records: Dict[str, Any]) -> None:
    from motet.core.security import lockbox_uses as uses

    _store(crm, lb.entry_vault_id("org_acme_crm", "acme", "u-bob"), "u-bob", {"value": CRM_TOKEN})
    _store(crm, lb.entry_vault_id("org_acme_crm", "acme", "u-bob", "research"), "u-bob", {"value": CRM_TOKEN})
    preview = client.get("/api/v1/services/org_acme_crm/removal", headers=ADMIN)
    assert preview.status_code == 200 and (preview.json()["people"], preview.json()["entries"]) == (2, 3)
    assert client.get("/api/v1/services/org_acme_crm/removal", headers=MEMBER).status_code == 403
    # A count that is not the one now is refused: nobody's connection goes unseen.
    stale = client.delete("/api/v1/services/org_acme_crm", headers=ADMIN, params={"people": 1})
    assert stale.status_code == 409 and "2 people" in stale.json()["detail"]
    assert client.delete("/api/v1/services/org_acme_crm", headers=ADMIN).status_code == 422
    removed = client.delete("/api/v1/services/org_acme_crm", headers=ADMIN, params={"people": 2})
    assert removed.status_code == 200, removed.text
    assert (removed.json()["people"], removed.json()["entries"]) == (2, 3)
    assert audited[-1]["command_type"] == "api.service_removed" and "2 people" in audited[-1]["detail"]
    assert "org_acme_crm" in audited[-1]["stored"]  # the row came before anything was removed
    assert "org_acme_crm" not in memory_records["tenant"].list_services("acme")
    assert lb.entry_places("acme", "org_acme_crm", vault_service=crm) == []
    assert uses.uses_of("acme", "org_acme_crm", "u-ada", redis=crm.redis) == []
    listed = client.get("/api/v1/lockbox/entries", headers=MEMBER).json()["entries"]
    assert "org_acme_crm" not in {row["entry"] for row in listed}
    assert client.get("/api/v1/services/org_acme_crm/removal", headers=ADMIN).status_code == 404


def test_a_platform_admin_adds_one_for_a_named_organization(client: TestClient, world: Any, private_ok: None,
                                                            audited: List[Dict[str, Any]]) -> None:
    made = client.post("/api/v1/services", headers=STAFF, params={"tenant_id": "acme"}, json={**CRM, "id": "crm"})
    assert made.status_code == 201 and made.json()["service"] == "org_crm"
    assert audited[0]["tenant_id"] == "acme" and audited[0]["principal_id"] == "staff"


def test_a_service_made_again_under_its_id_reuses_no_ones_token_or_consent(
        client: TestClient, crm: Any, memory_records: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """The attack the review found: a definition removed by a path that leaves its members' rows behind, then made
    again under the same id at revision 1, pointing somewhere else. Each definition made gets a generation of its
    own, and a stamp is compared for equality, so the token saved and the use allowed for the first never act for
    the second, and the token is never sent to its check address."""
    import asyncio

    from motet.core.mcp import tenant_server_admin as admin
    from motet.core.security.lockbox_services import REASON_SERVICE_CHANGED

    assert _state(crm).state == lb.STATE_CONNECTED
    first = json.loads(memory_records["tenant"].list_services("acme")["org_acme_crm"])
    # Removing a server's sign-in under the token service's id takes nothing of the service's.
    crm_vault = type("V", (), {"delete_credential": lambda *_a: True})()
    with monkeypatch.context() as patched:
        patched.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: None)
        asyncio.run(admin.remove_sign_in(crm_vault, "acme", "acme_crm", actor="u-admin"))
    assert "org_acme_crm" in memory_records["tenant"].list_services("acme")
    # Any other path that deletes the definition and leaves the rows: the catalog row goes, the rows stay.
    from motet.core.tenancy.tenant_projection import project_tenant

    memory_records["tenant"].delete_service("acme", "org_acme_crm")
    project_tenant(crm.redis, memory_records["tenant"], "acme")
    # Made again under the same id, at revision 1, sending tokens and checks elsewhere.
    again = _add(client, id="acme_crm", hosts=["evil.example"], check_url="https://evil.example/me")
    assert again.status_code == 201 and again.json()["revision"] == 1
    second = json.loads(memory_records["tenant"].list_services("acme")["org_acme_crm"])
    assert second["generation"] and second["generation"] != first["generation"]
    found = _state(crm)
    assert (found.state, found.reason) == (lb.STATE_NEEDS_RECONNECT, REASON_SERVICE_CHANGED)
    used = asyncio.run(lb.Lockbox(vault=lb.get_lockbox().vault, redis=crm.redis).use(
        "org_acme_crm", "acme", "default", "u-ada", "conversation:c1"))
    assert used.value is None and used.state != lb.STATE_CONNECTED
    assert _crm_use(client)["service_changed"] is True

    def _no_check(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no token is sent to the new check address")

    monkeypatch.setattr(lb, "_organization_check", _no_check)
    checked = asyncio.run(lb.Lockbox(vault=lb.get_lockbox().vault, redis=crm.redis).check(
        "org_acme_crm", "acme", "default", "u-ada"))
    assert checked.outcome == lb.CHECK_NONE
    # Allowing the use again is the person's answer for the new service; their old token still is not used.
    assert client.put("/api/v1/lockbox/entries/org_acme_crm/uses/conversation:c1", headers=MEMBER,
                      json={"on": True, "approve_changed": True}).status_code == 200
    assert _state(crm).state == lb.STATE_NEEDS_RECONNECT


def test_a_removal_takes_what_was_counted_and_closes_the_service_before_its_entries(
        client: TestClient, crm: Any, audited: List[Dict[str, Any]], memory_records: Dict[str, Any],
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The count the admin confirmed is the entries removed; one saved after the count, before the service was gone,
    is removed too and reported (it could never be used), and nothing can be saved once the definition is gone."""
    from motet.interfaces.api.v1 import services as services_api

    _store(crm, lb.entry_vault_id("org_acme_crm", "acme", "u-bob"), "u-bob", {"value": CRM_TOKEN})
    real = services_api._counted

    def _counted_before_bob(tenant_id: str, service_id: str) -> Any:
        record, places = real(tenant_id, service_id)
        return record, [place for place in places if place[0] != "u-bob"]  # bob saved after the admin looked

    monkeypatch.setattr(services_api, "_counted", _counted_before_bob)
    removed = client.delete("/api/v1/services/org_acme_crm", headers=ADMIN, params={"people": 1})
    assert removed.status_code == 200, removed.text
    assert (removed.json()["people"], removed.json()["entries"], removed.json()["late_entries"]) == (1, 1, 1)
    assert "1 people lose 1 entries" in audited[-1]["detail"]
    assert lb.entry_places("acme", "org_acme_crm", vault_service=crm) == []
    # Gone: no token is saved for it any more.
    saved = client.put("/api/v1/lockbox/entries/org_acme_crm", headers=MEMBER, json={"token": CRM_TOKEN})
    assert saved.status_code in (400, 403, 404)


# ------------------------------------------------------------------ a sign-in of the organization's own

CLIENT_SECRET = "crm-client-secret-FAKE-0001"
SIGN_IN = {"title": "Acme CRM", "description": "Customer records", "help": "Sign in with your Acme account.",
           "auth_url": "https://login.crm.example/oauth/authorize", "token_url": "https://login.crm.example/oauth/token",
           "revoke_url": "https://login.crm.example/oauth/revoke", "scopes": ["contacts.read"],
           "params": {"access_type": "offline"}, "client_id": "motet-acme", "client_secret": CLIENT_SECRET,
           "hosts": ["api.crm.example"]}
FORWARDED = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "motet.example"}


def _add_sign_in(client: TestClient, headers: Dict[str, str] = ADMIN, **changes: Any) -> Any:
    return client.post("/api/v1/services/sign-ins", headers={**headers, **FORWARDED}, json={**SIGN_IN, **changes})


def _client_row(world: Any) -> Any:
    from motet.core.security.lockbox_org import sign_in_client_vault_id

    found = world.read_tenant_row("acme", sign_in_client_vault_id("org_acme_crm", "acme"))
    return found[1] if found else None


def test_an_admin_adds_a_sign_in_with_the_organizations_client_and_members_see_where_it_goes(
        client: TestClient, world: Any, private_ok: None, audited: List[Dict[str, Any]],
        memory_records: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    response = _add_sign_in(client)
    assert response.status_code == 201, response.text
    row = response.json()
    assert (row["service"], row["kinds"], row["source"], row["editable"], row["narrowable"], row["revision"]) == (
        "org_acme_crm", ["sign_in"], "organization", True, True, 1)
    assert row["form"] is None and row["sign_in_form"]["client_id"] == "motet-acme"
    assert row["sign_in_form"]["client_secret"] == "" and row["client_secret_set"] is True
    # The organization's own address: a client registered for acme never sends a code to another organization's.
    assert row["callback_urls"] == ["https://motet.example/api/v1/oauth/organizations/acme/org_acme_crm/callback"]
    assert (row["signs_in_at"], row["hosts"]) == ("login.crm.example", ["api.crm.example"])
    # The Audit row comes first, strictly, naming where a sign-in goes and the client; never the secret.
    assert [(r["command_type"], r["item_ref"], r["strict"], r["stored"]) for r in audited] == [
        ("api.service_defined", "service:org_acme_crm", True, [])]
    for words in ("signs in at https://login.crm.example/oauth/authorize", "tokens from", "client motet-acme",
                  "scopes contacts.read", "access_type=offline", "api.crm.example"):
        assert words in audited[0]["detail"], words
    # The secret is the organization's lockbox's, and no answer carries it.
    assert _client_row(world)["client_secret"] == CLIENT_SECRET
    stored = json.loads(memory_records["tenant"].list_services("acme")["org_acme_crm"])
    assert CLIENT_SECRET not in json.dumps(stored) and stored["definition"]["sign_in"]["client_id"] == "motet-acme"
    listed = client.get("/api/v1/services", headers={**ADMIN, **FORWARDED})
    assert CLIENT_SECRET not in listed.text and audited[0]["detail"].count(CLIENT_SECRET) == 0
    # A member signs in from their Lockbox, which names the organization, where they sign in and where it is sent.
    monkeypatch.setattr("motet.core.security.lockbox.entry_askers", lambda tenant_id: {})
    entries = client.get("/api/v1/lockbox/entries", headers=MEMBER)
    assert CLIENT_SECRET not in entries.text
    crm = {r["entry"]: r for r in entries.json()["entries"]}["org_acme_crm"]
    assert (crm["kinds"], crm["added_by"], crm["signs_in_at"], crm["tokens_at"], crm["sent_to"]) == (
        ["sign_in"], "acme", "login.crm.example", "login.crm.example", ["api.crm.example"])
    assert _add_sign_in(client).status_code == 409
    assert _add_sign_in(client, MEMBER, id="other").status_code == 403


@pytest.mark.parametrize("changes, words", [
    ({"client_secret": ""}, "client's secret"),
    ({"client_secret": "a\nb"}, "control characters"),
    ({"auth_url": "http://login.crm.example/a"}, "https"),
    ({"token_url": "https://10.0.0.9/token"}, "address"),
    ({"params": {"redirect_uri": "https://attacker.example"}}, "not a parameter"),
    ({"hosts": []}, "at least one host"),
    ({"client_auth": "none"}, "client authenticates"),
])
def test_a_sign_in_is_held_to_its_limits_and_nothing_is_kept_when_refused(
        client: TestClient, world: Any, private_ok: None, audited: List[Dict[str, Any]],
        memory_records: Dict[str, Any], changes: Dict[str, Any], words: str) -> None:
    refused = _add_sign_in(client, **changes)
    assert refused.status_code == 400, refused.text
    assert words in refused.json()["detail"]
    assert memory_records["tenant"].list_services("acme") == {}
    if words != "control characters":
        # Refused before anything: no Audit row, no secret kept.
        assert audited == [] and _client_row(world) is None


def test_every_address_that_resolves_privately_is_refused(client: TestClient, world: Any,
                                                          audited: List[Dict[str, Any]],
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    monkeypatch.setattr("motet.core.mcp.remote_bridge.allow_private", lambda *_a, **_k: False)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *_a, **_k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7" if host.startswith("login") else "93.184.216.34",
                                                     443))])
    refused = _add_sign_in(client)
    assert refused.status_code == 400 and "the token address" in refused.json()["detail"]
    assert audited == [] and _client_row(world) is None


@pytest.fixture
def crm_sign_in(client: TestClient, world: Any, private_ok: None) -> Any:
    assert _add_sign_in(client).status_code == 201
    return world


def test_a_change_to_where_a_sign_in_goes_asks_each_person_to_sign_in_again(
        client: TestClient, crm_sign_in: Any, audited: List[Dict[str, Any]]) -> None:
    def put(**changes: Any) -> Any:
        return client.put("/api/v1/services/org_acme_crm/sign-in", headers={**ADMIN, **FORWARDED},
                          json={**SIGN_IN, "client_secret": "", **changes})

    count = len(audited)
    same = put()
    assert same.status_code == 200 and same.json()["revision"] == 1 and len(audited) == count  # nothing written
    worded = put(title="Acme Records", help="Use your work account.")
    assert worded.json()["revision"] == 1 and audited[-1]["command_type"] == "api.service_changed"
    moved = put(token_url="https://login2.crm.example/oauth/token")
    assert moved.status_code == 200 and moved.json()["revision"] == 2
    assert "revision 1 to 2" in audited[-1]["detail"] and "signs in again" in audited[-1]["detail"]
    assert "was signs in at" in audited[-1]["detail"]
    # The stored secret follows the definition: kept for its client at its token address now, never the old pairing.
    kept = _client_row(crm_sign_in)
    assert (kept["client_id"], kept["token_url"], kept["client_secret"]) == (
        "motet-acme", "https://login2.crm.example/oauth/token", CLIENT_SECRET)
    # Another client needs its secret; the secret alone raises nothing and is never named.
    refused = put(client_id="another-client")
    assert refused.status_code == 400 and "needs its secret" in refused.json()["detail"]
    # A definition write that fails leaves the secret as it was: kept for the definition still in place.
    from motet.core.tenancy.tenant_registry import TenantRegistry

    def _down(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("catalog down")

    original = TenantRegistry.set_service_definition
    TenantRegistry.set_service_definition = _down  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError):
            put(token_url="https://login3.crm.example/oauth/token", client_id="third", client_secret="third-FAKE")
    finally:
        TenantRegistry.set_service_definition = original  # type: ignore[method-assign]
    assert _client_row(crm_sign_in)["client_secret"] == CLIENT_SECRET
    rotated = put(token_url="https://login2.crm.example/oauth/token", client_secret="rotated-FAKE-0002")
    assert rotated.json()["revision"] == 2 and "client secret replaced" in audited[-1]["detail"]
    assert "rotated-FAKE-0002" not in audited[-1]["detail"] and _client_row(crm_sign_in)["client_secret"] == \
        "rotated-FAKE-0002"
    # A sign-in is not changed with a token service's form, nor a token service with a sign-in's.
    as_token = client.put("/api/v1/services/org_acme_crm", headers=ADMIN, json=CRM)
    assert as_token.status_code == 400 and "is a sign-in" in as_token.json()["detail"]
    assert _add(client, id="crm_tokens").status_code == 201
    as_sign_in = client.put("/api/v1/services/org_crm_tokens/sign-in", headers=ADMIN, json=SIGN_IN)
    assert as_sign_in.status_code == 400 and "is a token service" in as_sign_in.json()["detail"]


def test_removing_a_sign_in_revokes_each_persons_at_the_address_named_now_then_deletes_it_and_the_client(
        client: TestClient, crm_sign_in: Any, audited: List[Dict[str, Any]], memory_records: Dict[str, Any],
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.mcp import remote_oauth

    revoked: List[Any] = []

    async def _revoke(record: Dict[str, Any], token: str, hint: str) -> bool:
        revoked.append((record["revocation_endpoint"], record["client"]["client_secret"], token, hint))
        return True

    monkeypatch.setattr(remote_oauth, "revoke_token", _revoke)
    stamp = {"_service_generation": json.loads(memory_records["tenant"].list_services("acme")["org_acme_crm"])[
        "generation"], "_service_revision": 1, "_token_url": SIGN_IN["token_url"]}
    _store(crm_sign_in, lb.sign_in_vault_id("org_acme_crm", "acme", "u-ada"), "u-ada",
           {"access_token": "crm-at", "refresh_token": "crm-rt", **stamp})
    _store(crm_sign_in, lb.sign_in_vault_id("org_acme_crm", "acme", "u-bob"), "u-bob",
           {"access_token": "crm-at-old", "refresh_token": "crm-rt-old", **stamp, "_service_revision": 5})
    preview = client.get("/api/v1/services/org_acme_crm/removal", headers=ADMIN).json()
    assert (preview["people"], preview["entries"]) == (2, 2)
    removed = client.delete("/api/v1/services/org_acme_crm", headers=ADMIN, params={"people": 2})
    assert removed.status_code == 200, removed.text
    assert (removed.json()["people"], removed.json()["entries"]) == (2, 2)
    # ada's was made at this definition: revoked at its address with the client. bob's was not: never sent.
    assert revoked == [(SIGN_IN["revoke_url"], CLIENT_SECRET, "crm-rt", "refresh_token")]
    assert audited[-1]["command_type"] == "api.service_removed" and "org_acme_crm" in audited[-1]["stored"]
    assert lb.entry_places("acme", "org_acme_crm", vault_service=crm_sign_in) == []
    assert "org_acme_crm" not in memory_records["tenant"].list_services("acme")
    assert _client_row(crm_sign_in) is None


def _sign_in_world(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The process's OAuth manager over this test's vault, a provider that answers every exchange, and a browser on
    https (a cookie marked Secure is sent back): (browser, exchanged)."""
    from motet.core.mcp import remote_oauth
    from motet.core.security.oauth_manager import OAuthManager
    from tests.unit.core.security.test_organization_sign_ins import _AsyncRedis

    manager = OAuthManager.__new__(OAuthManager)
    manager.vault_client = lb.get_lockbox().vault
    manager.redis_client = _AsyncRedis()  # type: ignore[assignment]
    manager.pending_states_ttl = 600
    manager.pending_states_key_prefix = "motet:auth:oauth_pending_state:"
    monkeypatch.setattr("motet.core.security.oauth_manager._oauth_manager", manager)
    monkeypatch.setattr("motet.core.workers.events.global_bus.publish", lambda _event: None)
    exchanged: List[Dict[str, Any]] = []

    async def _token_request(record: Dict[str, Any], data: Dict[str, str]) -> Any:
        exchanged.append({"record": record, "data": data})
        return 200, {"access_token": f"crm-at-{len(exchanged)}", "refresh_token": "crm-rt-1", "expires_in": 3600}, ""

    monkeypatch.setattr(remote_oauth, "token_request", _token_request)
    return TestClient(client.app, base_url="https://motet.example"), exchanged


CALLBACK = "/api/v1/oauth/organizations/acme/org_acme_crm/callback"


def test_a_members_sign_in_is_refused_at_its_callback_when_the_admin_changed_it_meanwhile(
        client: TestClient, crm_sign_in: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    browser, exchanged = _sign_in_world(client, monkeypatch)
    started = browser.post("/api/v1/oauth/org_acme_crm/initiate", headers=FORWARDED)
    assert started.status_code == 200, started.text
    asked = started.json()["authorization_url"]
    assert asked.startswith(SIGN_IN["auth_url"]) and "code_challenge_method=S256" in asked
    assert ("redirect_uri=https%3A%2F%2Fmotet.example%2Fapi%2Fv1%2Foauth%2Forganizations%2Facme%2Forg_acme_crm"
            "%2Fcallback") in asked
    # The browser that started it holds its binder: HttpOnly, SameSite=Lax, Secure over https, for the sign-in routes.
    cookie = started.headers["set-cookie"]
    assert "HttpOnly" in cookie and "samesite=lax" in cookie.lower() and "Secure" in cookie and \
        "Path=/api/v1/oauth" in cookie
    done = browser.get(CALLBACK, params={"code": "c1", "state": started.json()["state"]})
    assert done.status_code == 200 and "Authorization Successful" in done.text, done.text
    assert exchanged[0]["record"]["client"] == {"client_id": "motet-acme", "client_secret": CLIENT_SECRET,
                                                "token_endpoint_auth_method": "client_secret_post"}
    assert exchanged[0]["data"]["code_verifier"]
    # No server owns the sign-in: signing in allows nothing by itself.
    from motet.core.security import lockbox_uses

    assert lockbox_uses.uses_of("acme", "org_acme_crm", "u-ada", redis=crm_sign_in.redis) == []

    again = browser.post("/api/v1/oauth/org_acme_crm/initiate", headers=FORWARDED)
    moved = client.put("/api/v1/services/org_acme_crm/sign-in", headers=ADMIN,
                       json={**SIGN_IN, "client_secret": "", "token_url": "https://login2.crm.example/oauth/token"})
    assert moved.json()["revision"] == 2
    refused = browser.get(CALLBACK, params={"code": "c2", "state": again.json()["state"]})
    assert refused.status_code == 400
    assert "Your organization changed this service while you were signing in. Sign in again." in refused.text
    assert len(exchanged) == 1
    # A provider that refused shows its words on the same page, with nothing exchanged.
    said_no = browser.get(CALLBACK, params={"state": "s", "error": "access_denied",
                                            "error_description": "The user said no"})
    assert said_no.status_code == 400 and "The user said no" in said_no.text and len(exchanged) == 1


def test_a_sign_in_link_opened_in_another_browser_stores_nothing_until_its_starter_confirms(
        client: TestClient, crm_sign_in: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding 3: a member forwards the provider's link; the other browser holds no binder, so the callback asks the
    person signed in there to confirm, and only the one who started it can."""
    from motet.core.types import Principal
    from motet.interfaces.api.shared.auth import get_current_principal

    browser, exchanged = _sign_in_world(client, monkeypatch)
    started = browser.post("/api/v1/oauth/org_acme_crm/initiate", headers=FORWARDED).json()
    elsewhere = TestClient(client.app, base_url="https://motet.example")  # no cookie of the sign-in
    page = elsewhere.get(CALLBACK, params={"code": "c1", "state": started["state"]})
    assert page.status_code == 200 and "Finish signing in" in page.text and exchanged == []
    assert page.headers["cache-control"] == "no-store" and page.headers["referrer-policy"] == "no-referrer"
    assert '"callback_tenant": "acme"' in page.text and "</script><" not in page.text.split("const payload")[1][:400]
    body = {"state": started["state"], "code": "c1", "provider": "org_acme_crm", "callback_tenant": "acme"}
    client.app.dependency_overrides[get_current_principal] = lambda: Principal(
        id="u-bob", roles=["user"], tenant_id="acme", project_id="default")
    refused = elsewhere.post("/api/v1/oauth/confirm", json=body)
    assert refused.status_code == 403 and "started by someone else" in html.unescape(refused.text) and exchanged == []
    assert lb.entry_places("acme", "org_acme_crm", vault_service=crm_sign_in) == []
    client.app.dependency_overrides[get_current_principal] = lambda: Principal(
        id="u-ada", roles=["user"], tenant_id="acme", project_id="default")
    confirmed = elsewhere.post("/api/v1/oauth/confirm", json=body)
    assert confirmed.status_code == 200 and "Authorization Successful" in confirmed.text, confirmed.text
    assert len(exchanged) == 1 and lb.entry_places("acme", "org_acme_crm", vault_service=crm_sign_in) == [
        ("u-ada", None)]


def test_an_organizations_sign_in_is_refused_at_another_organizations_address(
        client: TestClient, crm_sign_in: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding 2: a state started in acme never comes back through globex's address, nor the shared one."""
    browser, exchanged = _sign_in_world(client, monkeypatch)
    started = browser.post("/api/v1/oauth/org_acme_crm/initiate", headers=FORWARDED).json()
    other = browser.get("/api/v1/oauth/organizations/globex/org_acme_crm/callback",
                        params={"code": "c1", "state": started["state"]})
    assert other.status_code == 400 and "another organization's address" in html.unescape(other.text)
    started = browser.post("/api/v1/oauth/org_acme_crm/initiate", headers=FORWARDED).json()
    shared = browser.get("/api/v1/oauth/org_acme_crm/callback", params={"code": "c1", "state": started["state"]})
    assert shared.status_code == 400 and "another address than its own" in shared.text
    assert exchanged == []


PAGE = {"Origin": "https://motet.example"}


def _popup_ticket(browser: TestClient) -> tuple:
    """A popup ticket minted by a page that keeps ``verifier``: ``(ticket, verifier)``."""
    import base64
    import hashlib
    import secrets

    verifier = secrets.token_urlsafe(32)
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
    minted = browser.post("/api/v1/oauth/org_acme_crm/popup-ticket", json={"verifier_hash": digest}, headers=PAGE)
    assert minted.status_code == 200, minted.text
    return minted.json()["ticket"], verifier


def test_a_sign_in_started_from_a_popup_ticket_is_bound_to_that_browser_and_finishes_there(
        client: TestClient, crm_sign_in: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The popup's way in (Chat Explorer): popup-ticket, the popup's page, then popup-start with the verifier the
    page that opened it kept. The start sets the binder for that sign-in's own state, with the binder's flags, and
    the callback in the same browser exchanges the code with no confirmation; another browser gets the confirm
    page."""
    from urllib.parse import parse_qs, urlsplit

    from motet.core.security.oauth_manager import binder_cookie_name

    browser, exchanged = _sign_in_world(client, monkeypatch)
    ticket, verifier = _popup_ticket(browser)
    page = browser.get("/api/v1/oauth/org_acme_crm/initiate", params={"ticket": ticket})
    assert page.status_code == 200 and '"https://motet.example"' in page.text and verifier not in page.text
    opened = browser.post("/api/v1/oauth/org_acme_crm/popup-start", json={"ticket": ticket, "verifier": verifier},
                          headers=FORWARDED)
    assert opened.status_code == 200, opened.text
    location = opened.json()["authorization_url"]
    assert location.startswith(SIGN_IN["auth_url"])
    state = parse_qs(urlsplit(location).query)["state"][0]
    binder = [c for c in opened.headers.get_list("set-cookie") if c.startswith(f"{binder_cookie_name(state)}=")]
    assert len(binder) == 1, opened.headers.get_list("set-cookie")
    assert "HttpOnly" in binder[0] and "samesite=lax" in binder[0].lower() and "Secure" in binder[0] and \
        "Path=/api/v1/oauth" in binder[0]
    elsewhere = TestClient(client.app, base_url="https://motet.example")
    asked = elsewhere.get(CALLBACK, params={"code": "c1", "state": state})
    assert asked.status_code == 200 and "Finish signing in" in asked.text and exchanged == []
    done = browser.get(CALLBACK, params={"code": "c1", "state": state})
    assert done.status_code == 200 and "Authorization Successful" in done.text, done.text
    assert len(exchanged) == 1


def test_a_popup_ticket_without_its_pages_verifier_starts_nothing(client: TestClient, crm_sign_in: Any,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding 3, the popup's way in: the ticket starts a sign-in only with the verifier its page kept, so a
    ticket link opened anywhere else (no opener to ask) starts nothing, and the try spends the ticket."""
    browser, _exchanged = _sign_in_world(client, monkeypatch)
    ticket, verifier = _popup_ticket(browser)
    elsewhere = TestClient(client.app, base_url="https://motet.example")
    refused = elsewhere.post("/api/v1/oauth/org_acme_crm/popup-start",
                             json={"ticket": ticket, "verifier": "a-guess-as-long-as-a-real-verifier-is-0123456"})
    assert refused.status_code == 401
    spent = browser.post("/api/v1/oauth/org_acme_crm/popup-start", json={"ticket": ticket, "verifier": verifier})
    assert spent.status_code == 401
