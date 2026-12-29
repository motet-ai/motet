"""
Motet - Identity providers API tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    An organization's admin adds, changes, disables and deletes its
    identity providers over ``/api/v1/identity-providers``: what is
    checked against the organization (the stack's own issuer, the
    project, the surfaces, readable keys), the Audit row each change
    writes first, and who is refused. And the list of a provider's
    people: its pages, its cursor, and who may read it.

Dependencies:
    - motet.interfaces.api.v1.identity_providers / motet.core.security.identity_provider_admin: the code under test
    - tests.fixtures.identity_providers: keys and the in-memory record

Usage:
    pytest tests/unit/interfaces/api/test_identity_providers_api.py -q
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.security import identity_provider_tokens as tokens
from motet.core.security.principal_directory import PrincipalDirectory, PrincipalEntry
from tests.fixtures.identity_providers import AUDIENCE, ISSUER, ORIGIN, signing_key
from tests.fixtures.memory_redis import MemoryRedis

URL = "/api/v1/identity-providers"
ADMIN = {"X-Principal-Id": "admin-1", "X-Tenant-Id": "acme", "X-Roles": "tenant-admin"}
MEMBER = {"X-Principal-Id": "ada", "X-Tenant-Id": "acme"}
STAFF = {"X-Principal-Id": "staff", "X-Tenant-Id": "operator", "X-Roles": "motet-admin"}
JWKS = "https://login.acme.example/jwks.json"
BODY: Dict[str, Any] = {
    "provider_id": "portal", "issuer": ISSUER, "audiences": [AUDIENCE], "jwks_url": JWKS, "project_id": "support",
    "surfaces": ["demo_chat"], "origins": [ORIGIN],
}


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    written: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: written.append({**envelope, "strict": strict}))
    return written


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """Key endpoints asked while saving; every one answers a key."""
    asked: List[str] = []
    _private, jwk = signing_key()

    def fetch(url: str) -> Any:
        asked.append(url)
        if "unreachable" in url:
            raise tokens.KeysUnavailable("the key endpoint answered 500")
        return (jwk,)

    monkeypatch.setattr(tokens, "fetch_keys", fetch)
    return asked


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any], rows: List[Dict[str, Any]],
           fetched: List[str]) -> Iterator[TestClient]:
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    monkeypatch.setenv("MOTET_JWT_ISSUER", "https://id.motet.test/realms/motet")
    memory_records["tenant"].seed("acme", "support", "research")
    memory_records["tenant"].seed("acme", "archived", status="archived")
    memory_records["tenant"].seed("operator")
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: MemoryRedis())
    from motet.interfaces.api.shared.errors import register_error_handlers
    from motet.interfaces.api.v1.identity_providers import router

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(router)
    yield TestClient(app)


def test_an_admin_adds_a_provider_and_reads_it_back(client: TestClient, rows: List[Dict[str, Any]],
                                                    fetched: List[str]) -> None:
    made = client.post(URL, json=BODY, headers=ADMIN)
    assert made.status_code == 201, made.text
    provider = made.json()
    assert (provider["tenant_id"], provider["provider_id"], provider["issuer"]) == ("acme", "portal", ISSUER)
    assert provider["created_by"] == "admin-1" and provider["disabled_at"] is None
    assert provider["max_token_seconds"] == 3600 and provider["audience_claim"] == "aud"
    assert fetched == [JWKS]  # the keys were read once before saving
    assert [(r["command_type"], r["task_id"], r["principal_id"], r["strict"]) for r in rows] == [
        ("api.identity_provider_created", "identity_providers:portal", "admin-1", True)]
    listed = client.get(URL, headers=ADMIN).json()
    assert listed["total"] == 1 and listed["tenant_id"] == "acme" and listed["providers"][0] == provider


def test_keys_are_discovered_from_the_issuer_when_none_are_named(client: TestClient, fetched: List[str],
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tokens, "discover_jwks_url", lambda issuer: f"{issuer}/discovered-keys")
    body = {name: value for name, value in BODY.items() if name != "jwks_url"}
    made = client.post(URL, json=body, headers=ADMIN)
    assert made.status_code == 201 and made.json()["jwks_url"] == f"{ISSUER}/discovered-keys"

    def none(issuer: str) -> str:
        raise tokens.KeysUnavailable("the issuer's OpenID configuration names no jwks_uri")

    monkeypatch.setattr(tokens, "discover_jwks_url", none)
    refused = client.post(URL, json={**body, "provider_id": "second", "issuer": "https://other.example"}, headers=ADMIN)
    assert refused.status_code == 400 and "jwks_url or public_keys" in refused.json()["detail"]


def test_stored_public_keys_need_no_endpoint(client: TestClient, fetched: List[str]) -> None:
    _private, jwk = signing_key()
    body = {**BODY, "jwks_url": None, "public_keys": [jwk]}
    made = client.post(URL, json=body, headers=ADMIN)
    assert made.status_code == 201 and made.json()["public_keys"] == [jwk] and made.json()["jwks_url"] == ""
    assert fetched == []
    private_jwk = {**jwk, "d": "c2VjcmV0"}
    refused = client.post(URL, json={**body, "provider_id": "leaky", "issuer": "https://leaky.example",
                                     "public_keys": [private_jwk]}, headers=ADMIN)
    assert refused.status_code == 400


@pytest.mark.parametrize("change,says", [
    ({"issuer": "https://id.motet.test/realms/motet/"}, "own sign-in"),
    ({"project_id": "nowhere"}, "not an active project"),
    ({"project_id": "archived"}, "not an active project"),
    ({"surfaces": ["no_such_surface"]}, "no surface"),
    ({"jwks_url": "https://unreachable.example/jwks.json"}, "jwks_url"),
    ({"origins": ["https://*.acme.example"]}, "origin"),
    ({"audiences": []}, "audiences"),
])
def test_what_does_not_fit_the_organization_is_refused_and_nothing_is_written(
        client: TestClient, rows: List[Dict[str, Any]], memory_records: Dict[str, Any], change: Dict[str, Any],
        says: str) -> None:
    refused = client.post(URL, json={**BODY, **change}, headers=ADMIN)
    assert refused.status_code == 400 and says in refused.json()["detail"], refused.text
    assert rows == [] and memory_records["identity_providers"].rows == {}


def test_a_second_provider_for_the_same_id_or_issuer_conflicts(client: TestClient) -> None:
    assert client.post(URL, json=BODY, headers=ADMIN).status_code == 201
    assert client.post(URL, json=BODY, headers=ADMIN).status_code == 409
    assert client.post(URL, json={**BODY, "provider_id": "second"}, headers=ADMIN).status_code == 409


def test_an_admin_changes_fields_and_the_audit_row_names_them(client: TestClient, rows: List[Dict[str, Any]],
                                                              fetched: List[str]) -> None:
    client.post(URL, json=BODY, headers=ADMIN)
    _private, jwk = signing_key()
    changed = client.patch(f"{URL}/portal", json={"project_id": "research", "daily_limit_usd": 25,
                                                  "public_keys": [jwk]}, headers=ADMIN)
    assert changed.status_code == 200, changed.text
    provider = changed.json()
    assert (provider["project_id"], provider["daily_limit_usd"]) == ("research", 25.0)
    assert provider["public_keys"] == [jwk] and provider["jwks_url"] == ""  # naming keys replaces the endpoint
    assert provider["created_by"] == "admin-1" and provider["issuer"] == ISSUER
    assert rows[-1]["command_type"] == "api.identity_provider_changed"
    assert rows[-1]["detail"] == "changed daily_limit_usd, project_id, public_keys"
    # A limit is cleared with null; an empty change writes nothing.
    cleared = client.patch(f"{URL}/portal", json={"daily_limit_usd": None}, headers=ADMIN).json()
    assert cleared["daily_limit_usd"] is None
    before = len(rows)
    assert client.patch(f"{URL}/portal", json={}, headers=ADMIN).status_code == 200
    assert len(rows) == before
    assert client.patch(f"{URL}/portal", json={"surfaces": ["no_such_surface"]}, headers=ADMIN).status_code == 400
    assert client.patch(f"{URL}/missing", json={"project_id": "research"}, headers=ADMIN).status_code == 404


def test_a_provider_is_disabled_before_it_is_deleted(client: TestClient, rows: List[Dict[str, Any]]) -> None:
    client.post(URL, json=BODY, headers=ADMIN)
    assert client.delete(f"{URL}/portal", headers=ADMIN).status_code == 400
    off = client.patch(f"{URL}/portal", json={"disabled": True}, headers=ADMIN)
    assert off.status_code == 200 and off.json()["disabled_at"]
    assert rows[-1]["detail"] == "changed disabled"
    on = client.patch(f"{URL}/portal", json={"disabled": False}, headers=ADMIN)
    assert on.json()["disabled_at"] is None and rows[-1]["detail"] == "changed enabled"
    client.patch(f"{URL}/portal", json={"disabled": True}, headers=ADMIN)
    assert client.delete(f"{URL}/portal", headers=ADMIN).status_code == 204
    assert rows[-1]["command_type"] == "api.identity_provider_deleted"
    assert client.get(URL, headers=ADMIN).json()["total"] == 0
    assert client.delete(f"{URL}/portal", headers=ADMIN).status_code == 404


def test_a_change_is_not_made_when_its_audit_row_cannot_be_written(
        client: TestClient, memory_records: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def down(envelope: Dict[str, Any], strict: bool = False) -> None:
        raise RuntimeError("audit database down")

    monkeypatch.setattr("motet.core.audit.events.record_api_action", down)
    assert client.post(URL, json=BODY, headers=ADMIN).status_code == 503
    assert memory_records["identity_providers"].rows == {}


def test_only_the_organizations_admins_manage_its_providers(client: TestClient) -> None:
    assert client.post(URL, json=BODY, headers=MEMBER).status_code == 403
    assert client.get(URL, headers=MEMBER).status_code == 403
    assert client.get(URL).status_code == 401
    assert client.post(URL, json=BODY, headers=ADMIN).status_code == 201
    # Another organization's admin sees none of acme's and cannot reach them by naming acme.
    other = {**ADMIN, "X-Tenant-Id": "demo-org"}
    assert client.get(f"{URL}?tenant_id=acme", headers=other).status_code == 403
    # Platform staff manage a named organization's.
    assert client.get(f"{URL}?tenant_id=acme", headers=STAFF).json()["total"] == 1


def test_a_record_that_cannot_be_read_is_503(client: TestClient, memory_records: Dict[str, Any]) -> None:
    memory_records["identity_providers"].fail = RuntimeError("catalog down")
    assert client.get(URL, headers=ADMIN).status_code == 503


class _People(PrincipalDirectory):
    """A provider's people in memory, newest first, as the catalog reads them."""

    def __init__(self, entries: List[PrincipalEntry], *, broken: bool = False) -> None:
        self.entries, self.broken = entries, broken

    def provider_people(self, tenant_id: str, provider: str, *, limit: int = 50,
                        before: Optional[Tuple[datetime, str]] = None) -> List[PrincipalEntry]:
        if self.broken:
            raise RuntimeError("catalog down")
        found = sorted((e for e in self.entries if e.tenant_id == tenant_id and e.provider == provider),
                       key=lambda e: (e.last_seen_at, e.principal_id), reverse=True)
        if before is not None:
            found = [e for e in found if (e.last_seen_at, e.principal_id) < before]
        return found[:limit]

    def provider_people_count(self, tenant_id: str, provider: str) -> int:
        return len([e for e in self.entries if e.tenant_id == tenant_id and e.provider == provider])


def _seen(minute: int) -> datetime:
    return datetime(2026, 12, 28, 9, minute, tzinfo=timezone.utc)


@pytest.fixture
def people(monkeypatch: pytest.MonkeyPatch) -> _People:
    entries = [PrincipalEntry("acme", f"idp:portal:user-{n}", display_name=f"User {n}", last_seen_at=_seen(n),
                              first_seen_at=_seen(0), roles=("limited",), provider="portal") for n in range(1, 6)]
    entries.append(PrincipalEntry("acme", "idp:partners:zed", last_seen_at=_seen(30), provider="partners"))
    entries.append(PrincipalEntry("acme", "ada", email="ada@acme.example", last_seen_at=_seen(40)))
    entries.append(PrincipalEntry("globex", "idp:portal:other", last_seen_at=_seen(50), provider="portal"))
    fake = _People(entries)
    monkeypatch.setattr("motet.interfaces.api.v1.identity_providers.get_principal_directory", lambda: fake)
    return fake


def test_an_admin_pages_through_a_providers_people_newest_first(client: TestClient, people: _People) -> None:
    first = client.get(f"{URL}/portal/people?limit=2", headers=ADMIN)
    assert first.status_code == 200, first.text
    page = first.json()
    assert (page["tenant_id"], page["provider_id"], page["total"]) == ("acme", "portal", 5)
    assert [p["principal_id"] for p in page["people"]] == ["idp:portal:user-5", "idp:portal:user-4"]
    assert page["people"][0] == {"principal_id": "idp:portal:user-5", "display_name": "User 5",
                                 "first_seen_at": _seen(0).isoformat(), "last_seen_at": _seen(5).isoformat()}
    seen: List[str] = []
    cursor = page["next_cursor"]
    while cursor:
        page = client.get(f"{URL}/portal/people", params={"limit": 2, "cursor": cursor}, headers=ADMIN).json()
        seen += [p["principal_id"] for p in page["people"]]
        cursor = page["next_cursor"]
    # Every other person once, and neither another provider's, a member, nor another organization's.
    assert seen == ["idp:portal:user-3", "idp:portal:user-2", "idp:portal:user-1"]


def test_the_last_page_and_an_unknown_provider_carry_no_cursor(client: TestClient, people: _People) -> None:
    whole = client.get(f"{URL}/portal/people?limit=5", headers=ADMIN).json()
    assert len(whole["people"]) == 5 and whole["next_cursor"] is None
    none = client.get(f"{URL}/gone/people", headers=ADMIN)
    assert none.status_code == 200 and none.json() == {
        "tenant_id": "acme", "provider_id": "gone", "people": [], "total": 0, "next_cursor": None}


def test_a_providers_people_are_the_admins_to_read(client: TestClient, people: _People) -> None:
    assert client.get(f"{URL}/portal/people", headers=MEMBER).status_code == 403
    # Staff name the organization; an admin of one organization cannot name another.
    assert client.get(f"{URL}/portal/people?tenant_id=acme", headers=STAFF).json()["total"] == 5
    assert client.get(f"{URL}/portal/people?tenant_id=globex", headers=ADMIN).status_code == 403


def test_a_malformed_id_cursor_or_page_size_is_refused(client: TestClient, people: _People) -> None:
    assert client.get(f"{URL}/Not_An_Id/people", headers=ADMIN).status_code == 400
    assert client.get(f"{URL}/portal/people?cursor=not-a-cursor", headers=ADMIN).status_code == 400
    assert client.get(f"{URL}/portal/people?limit=0", headers=ADMIN).status_code == 422
    assert client.get(f"{URL}/portal/people?limit=201", headers=ADMIN).status_code == 422


def test_a_directory_that_cannot_be_read_answers_503(client: TestClient, people: _People) -> None:
    people.broken = True
    answer = client.get(f"{URL}/portal/people", headers=ADMIN)
    assert answer.status_code == 503 and "could not be read" in answer.json()["detail"]
