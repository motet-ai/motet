"""
Motet - Keycloak Organizations Client Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    Unit tests for the client Motet reads and changes an organization's
    people with: it signs in as the people service account once and reuses
    the token, signs in again when Keycloak refuses the token, finds an
    organization by its exact alias, reads members and their roles from the
    organization's own ``roles/<role>`` groups, creates a role group the
    first time a role is given, and tells a non-member and an unknown
    organization apart from other failures. ``people_client`` is None
    without a secret.

Dependencies:
    - motet.core.security.keycloak_organizations: KeycloakOrganizations, people_client, keycloak_endpoint
    - httpx.MockTransport: a small stand-in for Keycloak's token endpoint and Admin REST API

Usage:
    pytest tests/unit/core/security/test_keycloak_organizations.py -q

Notes:
    - The stand-in keeps one organization (``acme``) and refuses a group
      member who is not in it, as Keycloak does.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs

import httpx
import pytest

from motet.core.security import keycloak_organizations as ko
from motet.core.security.keycloak_organizations import (
    KeycloakNotFound, KeycloakNotMember, KeycloakOrganizations, KeycloakPeopleError,
    keycloak_endpoint, role_from_group_path,
)


class Server:
    """Keycloak's token endpoint and the organization routes the client calls."""

    def __init__(self) -> None:
        self.members: Dict[str, Dict[str, Any]] = {
            "ada": {"id": "ada", "email": "ada@acme.test", "firstName": "Ada", "lastName": "Lovelace"},
            "bob": {"id": "bob", "email": "bob@acme.test", "membershipType": "MANAGED"},
        }
        self.groups: Dict[str, Dict[str, Any]] = {}  # id -> {"name", "parent", "members": set}
        # person -> {realm group id: path}
        self.realm_groups: Dict[str, Dict[str, str]] = {"bob": {"rg-1": "/orgs/acme", "rg-2": "/orgs/other"}}
        self.tokens_issued = 0
        self.valid_token = ""
        self.calls: List[str] = []
        self.fail_with: Optional[int] = None
        self.accounts = {"ada@acme.test": "ada", "eve@other.test": "eve"}   # every account of the realm
        self.invitations: List[Dict[str, Any]] = []
        self.mail_works = True
        self.clients = {"motet-welcome"}
        self.extra_orgs: Dict[str, Dict[str, Any]] = {}
        self.deleted: List[str] = []

    def _group(self, name: str, parent: Optional[str]) -> str:
        gid = f"g{len(self.groups) + 1}"
        self.groups[gid] = {"name": name, "parent": parent, "members": set()}
        return gid

    def _path(self, gid: str) -> str:
        group = self.groups[gid]
        return (self._path(group["parent"]) if group["parent"] else "") + "/" + group["name"]

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/protocol/openid-connect/token"):
            form = parse_qs(request.content.decode())
            if form.get("client_secret") != ["s3cret"]:
                return httpx.Response(401, json={"error": "unauthorized_client"})
            self.tokens_issued += 1
            self.valid_token = f"token-{self.tokens_issued}"
            return httpx.Response(200, json={"access_token": self.valid_token, "expires_in": 300})
        self.calls.append(f"{request.method} {path}")
        if request.headers.get("Authorization") != f"Bearer {self.valid_token}":
            return httpx.Response(401, json={"error": "HTTP 401 Unauthorized"})
        if self.fail_with:
            return httpx.Response(self.fail_with, json={"errorMessage": "boom"})
        parts = path.split("/admin/realms/motet/", 1)[1].split("/")
        if parts == ["logout-all"] and request.method == "POST":
            return httpx.Response(200, json={"successRequests": [], "failedRequests": []})
        if parts == ["organizations"] and request.method == "POST":
            body = __import__("json").loads(request.content)
            if body["alias"] in self.extra_orgs or body["alias"] == "acme":
                return httpx.Response(409, json={"errorMessage": "A organization with the same name already exists."})
            self.extra_orgs[body["alias"]] = {"id": f"org-{body['alias']}", "alias": body["alias"], **body}
            return httpx.Response(201)
        if len(parts) == 2 and parts[0] == "organizations" and request.method == "DELETE":
            self.deleted.append(parts[1])
            return httpx.Response(204)
        if parts == ["organizations"] and request.url.params.get("search") in self.extra_orgs:
            return httpx.Response(200, json=[self.extra_orgs[request.url.params["search"]]])
        if parts == ["organizations"]:
            wanted = request.url.params.get("search")
            if wanted is None:
                return httpx.Response(200, json=[{"id": "org-1", "alias": "acme"}][int(request.url.params.get("first", 0)):])
            return httpx.Response(200, json=[{"id": "org-1", "alias": a} for a in ("acme", "acme-labs") if wanted in a])
        if parts[0] == "users" and parts[2:3] == ["groups"]:
            if request.method == "DELETE":
                self.realm_groups[parts[1]].pop(parts[3], None)
                return httpx.Response(204)
            return httpx.Response(200, json=[{"id": gid, "path": path}
                                             for gid, path in sorted(self.realm_groups.get(parts[1], {}).items())])
        if parts == ["users"]:
            wanted = request.url.params.get("email", "").lower()
            return httpx.Response(200, json=[{"id": uid, "email": e} for e, uid in self.accounts.items() if e == wanted])
        if parts[:2] != ["organizations", "org-1"]:
            return httpx.Response(404, json={"error": "not found"})
        rest = parts[2:]
        first = int(request.url.params.get("first", 0))
        if rest[:2] == ["members", "invite-user"] or rest[:2] == ["members", "invite-existing-user"]:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            landing = request.url.params.get("client_id")
            if landing and landing not in self.clients:
                return httpx.Response(400, json={"errorMessage": "Invalid client_id"})
            if not self.mail_works:
                return httpx.Response(500, json={"errorMessage": "Failed to send invite email"})
            email = form.get("email") or next(e for e, uid in self.accounts.items() if uid == form["id"])
            self.invitations.append({"id": f"inv-{len(self.invitations) + 1}", "email": email,
                                     "firstName": form.get("firstName"), "lastName": form.get("lastName"),
                                     "sentDate": 1794440147 + len(self.invitations), "expiresAt": 1794483347,
                                     "status": "PENDING", "landing": landing})
            return httpx.Response(204)
        if rest[0] == "invitations":
            if len(rest) == 1:
                return httpx.Response(200, json=self.invitations[first:])
            found = next((i for i in self.invitations if i["id"] == rest[1]), None)
            if not found:
                return httpx.Response(404, json={"error": "not found"})
            if request.method == "DELETE":
                self.invitations.remove(found)
                return httpx.Response(204)
            if rest[2:] == ["resend"]:
                return httpx.Response(204) if self.mail_works else httpx.Response(500, json={"errorMessage": "mail"})
        if rest == ["members"]:
            return httpx.Response(200, json=list(self.members.values())[first:])
        if rest[0] == "members" and rest[2:] == ["membership-type"] and request.method == "PUT":
            assert __import__("json").loads(request.content) == "UNMANAGED"
            self.members[rest[1]].pop("membershipType", None)
            return httpx.Response(204)
        if rest[0] == "members" and len(rest) == 2:
            found = self.members.get(rest[1])
            if request.method == "DELETE":
                self.members.pop(rest[1], None)
                return httpx.Response(204)
            return httpx.Response(200, json=found) if found else httpx.Response(404, json={"error": "not found"})
        if rest[0] == "members" and rest[2:] == ["groups"]:
            held = [{"id": g, "path": self._path(g)} for g, v in self.groups.items() if rest[1] in v["members"]]
            return httpx.Response(200, json=held[first:])
        if rest[0] == "groups":
            parent = rest[1] if len(rest) == 3 and rest[2] == "children" else None
            if len(rest) == 1 or parent:
                if request.method == "POST":
                    self._group(__import__("json").loads(request.content)["name"], parent)
                    return httpx.Response(201)
                return httpx.Response(200, json=[{"id": g, "name": v["name"]} for g, v in self.groups.items()
                                                 if v["parent"] == parent][first:])
            group = self.groups[rest[1]]
            if rest[2] == "members" and len(rest) == 3:
                return httpx.Response(200, json=[{"id": m} for m in sorted(group["members"])][first:])
            if rest[2] == "members" and request.method == "PUT":
                if rest[3] not in self.members:
                    return httpx.Response(400, json={"errorMessage": "User is not member of the organization"})
                group["members"].add(rest[3])
                return httpx.Response(204)
            if rest[2] == "members" and request.method == "DELETE":
                group["members"].discard(rest[3])
                return httpx.Response(204)
        return httpx.Response(404, json={"error": "not found"})


@pytest.fixture
def server() -> Server:
    return Server()


@pytest.fixture
def client(server: Server) -> KeycloakOrganizations:
    return KeycloakOrganizations(base_url="http://keycloak:8080", realm="motet", client_id="motet-people",
                                 client_secret="s3cret", transport=httpx.MockTransport(server.handle))


def test_every_session_of_the_realm_is_ended_or_it_is_an_error(server: Server, client: KeycloakOrganizations) -> None:
    client.end_every_session()
    assert server.calls[-1] == "POST /admin/realms/motet/logout-all"
    server.fail_with = 403
    with pytest.raises(KeycloakPeopleError):
        client.end_every_session()


def test_role_group_paths() -> None:
    assert role_from_group_path("/roles/approver") == "approver"
    assert [role_from_group_path(p) for p in ("/roles", "/roles/a/b", "/teams/roles", "/orgs/acme/roles/x", None)] == [None] * 5


def test_it_signs_in_once_and_again_when_the_token_is_refused(server: Server, client: KeycloakOrganizations) -> None:
    assert client.organization_id("acme") == "org-1"
    client.members("org-1")
    assert server.tokens_issued == 1
    server.valid_token = "rotated"  # Keycloak no longer accepts the cached token
    assert [m.id for m in client.members("org-1")] == ["ada", "bob"]
    assert server.tokens_issued == 2


def test_a_refused_service_account_is_an_error_not_an_empty_answer(server: Server) -> None:
    bad = KeycloakOrganizations(base_url="http://keycloak:8080", realm="motet", client_id="motet-people",
                                client_secret="wrong", transport=httpx.MockTransport(server.handle))
    with pytest.raises(KeycloakPeopleError):
        bad.members("org-1")


def test_an_organization_is_found_by_its_exact_alias_and_remembered(server: Server, client: KeycloakOrganizations) -> None:
    assert client.organization_id("acme") == "org-1"
    lookups = len(server.calls)
    assert client.organization_id("acme") == "org-1" and len(server.calls) == lookups
    with pytest.raises(KeycloakNotFound):
        client.organization_id("acm")


def test_members_carry_name_email_and_whether_they_are_managed(client: KeycloakOrganizations) -> None:
    ada, bob = client.members("org-1")
    assert (ada.display_name, ada.email, ada.managed) == ("Ada Lovelace", "ada@acme.test", False)
    assert (bob.display_name, bob.managed) == ("", True)


def test_giving_a_role_creates_its_group_once_and_taking_it_leaves_the_group(
    server: Server, client: KeycloakOrganizations,
) -> None:
    client.give_role("org-1", "ada", "approver")
    client.give_role("org-1", "bob", "approver")
    client.give_role("org-1", "ada", "tenant-admin")
    assert sorted(v["name"] for v in server.groups.values()) == ["approver", "roles", "tenant-admin"]
    assert client.member_roles("org-1", "ada") == ["approver", "tenant-admin"]
    assert client.member("org-1", "ada").roles == ["approver", "tenant-admin"]
    assert client.roles_by_member("org-1") == {"ada": ["approver", "tenant-admin"], "bob": ["approver"]}
    assert client.role_holders("org-1", "tenant-admin") == ["ada"]

    client.take_role("org-1", "ada", "approver")
    client.take_role("org-1", "ada", "approver")
    client.take_role("org-1", "ada", "never-given")
    assert client.member_roles("org-1", "ada") == ["tenant-admin"]
    assert client.role_holders("org-1", "never-given") == []


def test_removing_marks_the_member_and_takes_their_roles_and_restoring_takes_the_mark_off(
    server: Server, client: KeycloakOrganizations,
) -> None:
    client.give_role("org-1", "ada", "approver")
    client.give_role("org-1", "ada", "tenant-admin")
    assert client.removed_members("org-1") == [] and client.is_removed("org-1", "ada") is False

    assert client.mark_removed("org-1", "ada") == ["approver", "tenant-admin"]
    assert client.removed_members("org-1") == ["ada"] and client.is_removed("org-1", "ada") is True
    assert client.member_roles("org-1", "ada") == [] and client.roles_by_member("org-1") == {}
    assert client.mark_removed("org-1", "ada") == []  # again: nothing left to take

    assert client.restore("org-1", "ada") is True
    assert client.removed_members("org-1") == [] and client.member_roles("org-1", "ada") == []
    assert client.restore("org-1", "ada") is True
    assert client.restore("org-1", "mallory") is False  # not a member any more: invite them again
    with pytest.raises(KeycloakNotMember):
        client.mark_removed("org-1", "mallory")


def test_the_platforms_calls_unmanage_a_member_and_end_a_membership_with_its_realm_group(
    server: Server, client: KeycloakOrganizations,
) -> None:
    assert client.organizations() == [("org-1", "acme")]
    assert [m.managed for m in client.members("org-1")] == [False, True]
    client.make_unmanaged("org-1", "bob")
    assert [m.managed for m in client.members("org-1")] == [False, False]

    client.end_membership("org-1", "acme", "bob")
    assert [m.id for m in client.members("org-1")] == ["ada"]
    assert server.realm_groups["bob"] == {"rg-2": "/orgs/other"}  # only this organization's realm group


def test_inviting_registers_a_new_person_and_confirms_one_who_has_an_account(
    server: Server, client: KeycloakOrganizations,
) -> None:
    assert client.invite("org-1", "grace@acme.test", first_name="Grace", last_name="Hopper",
                         landing_client_id="motet-welcome") is False
    assert client.invite("org-1", "eve@other.test", landing_client_id="motet-welcome") is True
    newest, older = client.invitations("org-1")
    assert (newest.email, older.email, older.display_name, older.status) == (
        "eve@other.test", "grace@acme.test", "Grace Hopper", "PENDING")
    assert older.expires_at and older.sent_at and older.expires_at > older.sent_at
    assert server.invitations[0]["landing"] == "motet-welcome"

    client.resend_invitation("org-1", older.id)
    client.cancel_invitation("org-1", older.id)
    assert [i.email for i in client.invitations("org-1")] == ["eve@other.test"]
    with pytest.raises(KeycloakNotFound):
        client.resend_invitation("org-1", older.id)
    with pytest.raises(KeycloakNotFound):
        client.cancel_invitation("org-1", older.id)


def test_a_member_is_not_invited_though_keycloak_would_mail_them(server: Server, client: KeycloakOrganizations) -> None:
    with pytest.raises(ko.KeycloakAlreadyMember):
        client.invite("org-1", "ada@acme.test")
    assert server.invitations == []


def test_a_realm_without_the_landing_client_still_invites(server: Server, client: KeycloakOrganizations) -> None:
    server.clients = set()
    assert client.invite("org-1", "grace@acme.test", landing_client_id="motet-welcome") is False
    assert server.invitations[0]["landing"] is None


def test_mail_that_cannot_be_sent_is_its_own_error(server: Server, client: KeycloakOrganizations) -> None:
    server.mail_works = False
    with pytest.raises(ko.KeycloakMailUnavailable):
        client.invite("org-1", "grace@acme.test", landing_client_id="motet-welcome")
    server.mail_works = True
    client.invite("org-1", "grace@acme.test")
    server.mail_works = False
    with pytest.raises(ko.KeycloakMailUnavailable):
        client.resend_invitation("org-1", "inv-1")


def test_a_tenants_organization_is_created_once_under_its_id(server: Server, client: KeycloakOrganizations) -> None:
    assert client.ensure_organization("acme") == ("org-1", False)
    assert client.ensure_organization("newco", "New Co") == ("org-newco", True)
    assert server.extra_orgs["newco"]["name"] == "newco" and server.extra_orgs["newco"]["description"] == "New Co"
    assert client.ensure_organization("newco") == ("org-newco", False)


def test_an_organization_is_not_deleted_while_a_member_is_managed(server: Server, client: KeycloakOrganizations) -> None:
    with pytest.raises(KeycloakPeopleError) as refused:
        client.delete_organization("org-1")  # bob is managed: his account would go with it
    assert refused.value.status == 409 and server.deleted == []
    client.make_unmanaged("org-1", "bob")
    client.delete_organization("org-1")
    assert server.deleted == ["org-1"]


def test_a_role_is_refused_for_someone_outside_the_organization(client: KeycloakOrganizations) -> None:
    with pytest.raises(KeycloakNotMember):
        client.give_role("org-1", "mallory", "approver")
    with pytest.raises(KeycloakNotMember):
        client.member("org-1", "mallory")


def test_any_other_refusal_keeps_its_status(server: Server, client: KeycloakOrganizations) -> None:
    client.organization_id("acme")
    server.fail_with = 403
    with pytest.raises(KeycloakPeopleError) as refused:
        client.members("org-1")
    assert refused.value.status == 403 and not isinstance(refused.value, (KeycloakNotFound, KeycloakNotMember))


def test_the_endpoint_comes_from_the_jwks_url_and_the_issuer() -> None:
    class Cfg:
        jwt_issuer = "https://id.example.test/realms/motet"
        jwt_jwks_url = "http://keycloak:8080/realms/motet/protocol/openid-connect/certs"

    assert keycloak_endpoint(Cfg()) == ("http://keycloak:8080", "motet")
    Cfg.jwt_jwks_url = None
    assert keycloak_endpoint(Cfg()) == ("https://id.example.test", "motet")
    Cfg.jwt_issuer = None
    assert keycloak_endpoint(Cfg()) is None


def test_there_is_no_client_without_a_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    class Cfg:
        jwt_issuer = "http://keycloak:8080/realms/motet"
        jwt_jwks_url = None
        keycloak_people_client_id = "motet-people"
        keycloak_people_client_secret: Optional[str] = None

        keycloak_platform_client_id = "motet-platform"
        keycloak_platform_client_secret: Optional[str] = None

    monkeypatch.setattr(ko, "get_config", lambda: Cfg())
    monkeypatch.setattr(ko, "_clients", {})
    assert ko.people_client() is None and ko.platform_client() is None
    Cfg.keycloak_people_client_secret = "s3cret"
    first = ko.people_client()
    assert first is not None and ko.people_client() is first
    # The platform's account is its own: the API's secret gives no platform client.
    assert ko.platform_client() is None
    Cfg.keycloak_platform_client_secret = "other"
    platform = ko.platform_client()
    assert platform is not None and platform is not first and ko.platform_client() is platform


@pytest.mark.parametrize(("in_realm", "alarmed"), [(3, False), (4, True)])
def test_an_organization_listing_past_its_cap_raises_the_alarm(
    client: KeycloakOrganizations, monkeypatch: pytest.MonkeyPatch, in_realm: int, alarmed: bool
) -> None:
    """The sweep's listing stops at MAX_ORGANIZATIONS; a realm with more raises people_sweep_truncated."""
    monkeypatch.setattr(ko, "MAX_ORGANIZATIONS", 3)
    asked: list = []

    def _pages(path, *, limit, params=None):
        asked.append(limit)
        return [{"id": f"o{i}", "alias": f"org-{i}"} for i in range(min(in_realm, limit))]

    raised: list = []
    monkeypatch.setattr(client, "_pages", _pages)
    monkeypatch.setattr("motet.core.distributed.alarms.raise_alarm", lambda name, label="", **facts: raised.append(name))
    listed = client.organizations()
    assert asked == [4]  # one past the cap, to tell "exactly the cap" from "more"
    assert len(listed) == 3
    assert raised == (["people_sweep_truncated"] if alarmed else [])
