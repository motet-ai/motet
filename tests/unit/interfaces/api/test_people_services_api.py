"""
Motet - People API services list tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    ``GET /api/v1/people/services``: the organization's admin (or a
    platform admin naming the organization) reads, for each person, the
    services they have connected in their Lockbox, each ``connected`` or
    ``needs_reconnect``, and the services something installed asks for.
    The answer carries a service's id, title and state and nothing else:
    no value, no last four, no account and no expiry can appear, though
    every one of them is in the rows stored for the test. A member is
    refused before anything is read, the route has no write, a reconnect
    index that cannot be read answers ``unknown``, and a vault that cannot
    be read is a 503.

Dependencies:
    - fastapi.testclient; tests.fixtures (memory records, memory vault, MemoryRedis)
    - motet.core.security.lockbox: held_services, the entry ids
    - motet.core.security.connection_health: the reconnect index

Usage:
    pytest tests/unit/interfaces/api/test_people_services_api.py -q
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
from fastapi.testclient import TestClient

from motet.core.security import connection_health as health
from motet.core.security import lockbox as lb
from motet.core.security import lockbox_templates as templates
from motet.core.security.vault_service import CredentialScope, CredentialType
from motet.interfaces.api.v1 import people as people_api

ADMIN = {"X-Principal-Id": "u-admin", "X-Tenant-Id": "acme", "X-Project-Id": "default", "X-Roles": "tenant-admin"}
MEMBER = {**ADMIN, "X-Principal-Id": "u-ada", "X-Roles": ""}
STAFF = {"X-Principal-Id": "staff", "X-Tenant-Id": "operator", "X-Project-Id": "default", "X-Roles": "motet-admin"}

TOKEN = "ghp_SECRETVALUE0123456789WXYZ"
ACCOUNT = "octocat-ada"
SIGN_IN_ACCOUNT = "ada.private@gmail.example"
EXPIRY = "2031-04-05T06:07:08Z"
LAST4 = TOKEN[-4:]
FORBIDDEN = (TOKEN, ACCOUNT, SIGN_IN_ACCOUNT, EXPIRY, "2031-04-05", LAST4, "ya29.access", "1//refresh",
             "account", "last4", "expires_at", "value", "access_token", "refresh_token")


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> Any:
    from tests.fixtures.memory_vault import memory_vault

    memory_records["tenant"].seed("acme", "default")
    memory_records["tenant"].seed("operator", "default")
    templates.reload_templates(Path(__file__).resolve().parents[4] / "config" / "lockbox_templates.yaml")
    service, redis = memory_vault(monkeypatch)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.interfaces.api.v1.vault.get_vault_service", lambda: service)
    monkeypatch.setattr("motet.core.security.lockbox.entry_askers",
                        lambda tenant_id: {"github": [{"consumer": "mcp:github"}], "retired": [{"consumer": "x"}]})
    service.redis = redis
    return service


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, vault: Any) -> Iterator[TestClient]:
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    from motet.interfaces.http import create_app

    yield TestClient(create_app())


def _store(vault: Any, credential_id: str, principal: str, data: Dict[str, Any], tenant: str = "acme") -> None:
    assert vault.store_credential(
        credential_id=credential_id, credential_data=data, credential_type=CredentialType.BEARER_TOKEN,
        scope=CredentialScope.PRINCIPAL,        principal_id=principal, tenant_id=tenant)


def _token(vault: Any, entry: str, principal: str, project: Any = None, tenant: str = "acme") -> None:
    _store(vault, lb.entry_vault_id(entry, tenant, principal, project), principal,
           {"value": TOKEN, "account": ACCOUNT, "last4": LAST4, "expires_at": EXPIRY, "checked_at": EXPIRY},
           tenant=tenant)


def _sign_in(vault: Any, entry: str, principal: str, project: Any = None) -> None:
    _store(vault, lb.sign_in_vault_id(entry, "acme", principal, project), principal,
           {"access_token": "ya29.access", "refresh_token": "1//refresh", "account": SIGN_IN_ACCOUNT,
            "expires_at": EXPIRY})


@pytest.fixture
def stored(vault: Any) -> Any:
    _token(vault, "github", "u-ada")                                     # every project
    _sign_in(vault, "google_workspace", "u-ada")                         # every project
    _sign_in(vault, "google_workspace", "u-ada", "research")             # research's own, dead
    _token(vault, "github", "u-admin", "default")                        # a project's own
    _token(vault, "retired", "u-admin")                                  # a service no longer offered
    _token(vault, "github", "g-1", tenant="globex")                      # another organization
    _store(vault, "bundle:sales:api_key", "u-admin", {"value": TOKEN})   # not an entry
    _store(vault, lb.entry_vault_id("github", "acme", "u-gone"), "u-gone",
           {"value": TOKEN, "account": ACCOUNT, "last4": LAST4})
    health.mark_needs_reconnect("acme", "google_workspace", "research", "u-ada", reason=health.REASON_EXPIRED,
                                redis=vault.redis)
    health.mark_needs_reconnect("acme", "github", "_all", "u-gone", reason=health.REASON_CHECK_FAILED,
                                redis=vault.redis)
    health.mark_needs_reconnect("acme", "github", "research", "u-admin", reason=health.REASON_EXPIRED,
                                redis=vault.redis)  # a mark for a place they hold no entry at
    return vault


def _people(body: Dict[str, Any]) -> Dict[str, List[Any]]:
    return {p["principal_id"]: [(s["service"], s["title"], s["state"]) for s in p["services"]] for p in body["people"]}


def test_the_admin_reads_each_persons_services_and_their_state(client: TestClient, stored: Any) -> None:
    response = client.get("/api/v1/people/services", headers=ADMIN)
    assert response.status_code == 200
    body = response.json()
    assert body["tenant_id"] == "acme"
    assert _people(body) == {
        "u-ada": [("github", "GitHub", "connected"), ("google_workspace", "Google Workspace", "needs_reconnect")],
        "u-admin": [("github", "GitHub", "connected")],
        "u-gone": [("github", "GitHub", "needs_reconnect")],
    }
    assert body["asked"] == [{"service": "github", "title": "GitHub"}]  # a service no longer offered is left out
    assert body["asked_known"] is True


def test_no_value_last_four_account_or_expiry_can_appear(client: TestClient, stored: Any) -> None:
    body = client.get("/api/v1/people/services", headers=ADMIN).json()
    text = json.dumps(body)
    for word in FORBIDDEN:
        assert word not in text, word
    assert set(body) == {"tenant_id", "people", "asked", "asked_known"}
    assert all(set(p) == {"principal_id", "services"} for p in body["people"])
    assert all(set(s) == {"service", "title", "state"} for p in body["people"] for s in p["services"])
    # The models refuse a field they do not declare, so a later change cannot slip one in by accident.
    with pytest.raises(Exception):
        people_api.PersonService(service="github", title="GitHub", state="connected", account=ACCOUNT)


def test_the_list_reads_no_entry_row(client: TestClient, stored: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("an entry row was read")

    for name in ("retrieve_credential", "read_tenant_row", "_read_decrypted", "_read_row", "_find_row"):
        monkeypatch.setattr(stored, name, refuse)
    assert client.get("/api/v1/people/services", headers=ADMIN).status_code == 200


def test_a_platform_admin_reads_the_organization_it_names(client: TestClient, stored: Any) -> None:
    body = client.get("/api/v1/people/services", headers=STAFF, params={"tenant_id": "acme"}).json()
    assert body["tenant_id"] == "acme" and "g-1" not in _people(body)


def test_a_member_is_refused_before_anything_is_read(client: TestClient, stored: Any,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    seen: List[str] = []
    monkeypatch.setattr(stored, "tenant_credential_ids", lambda *a, **k: seen.append("read") or [])
    assert client.get("/api/v1/people/services", headers=MEMBER).status_code == 403
    assert seen == []


def test_the_route_changes_nothing(client: TestClient, stored: Any) -> None:
    methods = {m for route in people_api.router.routes if getattr(route, "path", "") == "/api/v1/people/services"
               for m in getattr(route, "methods", ())}
    assert methods - {"HEAD"} == {"GET"}
    for method in ("put", "post", "patch"):
        assert getattr(client, method)("/api/v1/people/services", headers=ADMIN).status_code == 405, method
    # Nothing under the list reaches a person's entry: every People route that writes is about roles,
    # removal or invitations.
    writes = {route.path for route in people_api.router.routes
              if set(getattr(route, "methods", ())) - {"GET", "HEAD"}}
    assert not any("service" in path or "lockbox" in path or "entr" in path for path in writes), writes


def test_an_unreadable_reconnect_index_says_unknown_never_connected(client: TestClient, stored: Any,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey down")

    monkeypatch.setattr(health, "needs_reconnect", down)
    states = {s for services in _people(client.get("/api/v1/people/services", headers=ADMIN).json()).values()
              for _id, _title, s in services}
    assert states == {"unknown"}


def test_unreadable_installs_leave_asked_empty_and_say_so(client: TestClient, stored: Any,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    def down(tenant_id: str) -> Any:
        raise ConnectionError("registry down")

    monkeypatch.setattr("motet.core.security.lockbox.entry_askers", down)
    body = client.get("/api/v1/people/services", headers=ADMIN).json()
    assert body["asked"] == [] and body["asked_known"] is False and body["people"]


def test_an_unreadable_vault_is_a_503_not_an_empty_list(client: TestClient, stored: Any,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    def down(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("postgres down")

    monkeypatch.setattr(stored, "tenant_credential_ids", down)
    assert client.get("/api/v1/people/services", headers=ADMIN).status_code == 503


def test_held_services_answers_nothing_for_the_platform_or_an_empty_organization(vault: Any) -> None:
    assert lb.held_services("platform", vault_service=vault, redis=vault.redis) == {}
    assert lb.held_services("acme", vault_service=vault, redis=vault.redis) == {}


def test_an_id_from_another_organization_or_not_a_person_is_not_an_entry() -> None:
    assert lb._held_entry("lockbox:entry:github:acme:_all:u-ada", "acme") == ("github", "_all", "u-ada")
    assert lb._held_entry("oauth:tokens:google_workspace:acme:research:u-ada", "acme") == (
        "google_workspace", "research", "u-ada")
    assert lb._held_entry("lockbox:entry:github:globex:_all:u-ada", "acme") is None
    assert lb._held_entry("lockbox:entry:github:acme:_all:seat:abc", "acme") is None
    assert lb._held_entry("lockbox:entry:github:acme:_all", "acme") is None
    assert lb._held_entry("provider:openai", "acme") is None
