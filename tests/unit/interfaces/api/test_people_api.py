"""
Motet - People API Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    ``GET /api/v1/people``: the organization's admin (or a platform admin
    naming the organization) reads its people from the principal
    directory, each with their roles, whether they are its admin, and
    their open approver and reviewer duties; a duty holder who never
    signed in is listed without a sign-in; anyone else is refused; a
    directory that cannot be read is a 503, not an empty list.

Dependencies:
    - fastapi.testclient; tests.fixtures (memory records)
    - motet.interfaces.api.v1.people; motet.core.security.principal_directory; motet.core.privacy.grants

Usage:
    pytest tests/unit/interfaces/api/test_people_api.py -q
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

import pytest
from fastapi.testclient import TestClient

from motet.core.audit import events as audit_events
from motet.core.privacy.grants import Grant, GrantKind
from motet.core.security.principal_cutoffs import REFUSAL_DISABLED, REFUSAL_REVOKED, token_refusal
from motet.core.security import keycloak_organizations as ko
from motet.core.security import principal_directory as directory
from motet.core.security.principal_directory import PrincipalDirectory, PrincipalEntry, PrincipalNote
from motet.interfaces.api.v1.people import people_list

T0 = datetime(2026, 10, 20, 9, 0, tzinfo=timezone.utc)
ADMIN = {"X-Principal-Id": "u-admin", "X-Tenant-Id": "acme", "X-Project-Id": "default", "X-Roles": "tenant-admin"}
MEMBER = {**ADMIN, "X-Principal-Id": "u-ada", "X-Roles": ""}
STAFF = {"X-Principal-Id": "staff", "X-Tenant-Id": "operator", "X-Project-Id": "default", "X-Roles": "motet-admin"}

ENTRIES = [
    PrincipalEntry("acme", "u-admin", "Acme Admin", "admin@acme.localhost", T0,
                   ("default-roles-motet", "offline_access", "tenant-admin", "uma_authorization"), "person", T0),
    PrincipalEntry("acme", "u-ada", "Ada Lovelace", "ada@acme.localhost", T0 + timedelta(days=1), (), "person", T0),
    PrincipalEntry("acme", "service-account:ci", "", "", T0, ("tenant-admin",), "service_account", T0),
    PrincipalEntry("globex", "g-1", "Globex User", "user@globex.localhost", T0, (), "person", T0),
]


class _Directory(PrincipalDirectory):
    def __init__(self, entries: Iterable[PrincipalEntry], *, broken: bool = False) -> None:
        self.entries = list(entries)
        self.broken = broken

    def note(self, note: PrincipalNote) -> None:
        pass

    def lookup(self, tenant_ids: Optional[Sequence[str]], principal_ids: Iterable[str]) -> Dict[str, PrincipalEntry]:
        ids = set(principal_ids)
        return {e.principal_id: e for e in self.entries
                if e.principal_id in ids and (tenant_ids is None or e.tenant_id in tenant_ids)}

    def search(self, tenant_ids: Optional[Sequence[str]], query: str, *, limit: int = 20) -> List[PrincipalEntry]:
        return []

    def people(self, tenant_id: str, *, limit: int = directory.MAX_PEOPLE) -> List[PrincipalEntry]:
        if self.broken:
            raise RuntimeError("catalog down")
        found = [e for e in self.entries if e.tenant_id == tenant_id and e.kind == directory.PERSON]
        return sorted(found, key=lambda e: e.display_name.lower())[:limit]


def _grant(grant_id: str, kind: GrantKind, holder: str, **scope: Any) -> Grant:
    return Grant(grant_id=grant_id, tenant_id="acme", kind=kind, holder_id=holder, granted_by="u-admin",
                 starts_at=T0, name=kind.value, **scope)


@pytest.fixture
def records(memory_records: Dict[str, Any]) -> Dict[str, Any]:
    memory_records["tenant"].seed("acme", "default")
    memory_records["tenant"].seed("operator", "default")
    grants = memory_records["access_grants"]
    grants.create(_grant("g-approve", GrantKind.APPROVER, "u-ada", project_id="default"))
    grants.create(_grant("g-review", GrantKind.REVIEWER, "u-ghost", agent_id="core.default"))
    grants.create(_grant("g-ended", GrantKind.APPROVER, "u-admin"))
    grants.end("acme", "g-ended", T0 + timedelta(hours=1))
    return memory_records


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, records: Dict[str, Any]) -> Iterator[TestClient]:
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    monkeypatch.setenv(directory.CATALOG_DATABASE_URL_ENV, "postgresql://catalog")
    directory.reset_recent()
    directory.set_principal_directory(_Directory(ENTRIES))
    from motet.interfaces.http import create_app

    yield TestClient(create_app())
    directory.set_principal_directory(None)


def test_the_admin_reads_its_people_with_their_roles_and_duties(client: TestClient) -> None:
    body = client.get("/api/v1/people", headers=ADMIN).json()
    assert body["tenant_id"] == "acme" and body["truncated"] is False
    people = {p["principal_id"]: p for p in body["people"]}
    assert list(people) == ["u-admin", "u-ada", "u-ghost"]
    assert people["u-admin"]["admin"] is True and people["u-admin"]["roles"] == ["tenant-admin"]
    assert people["u-admin"]["duties"] == []  # the ended assignment is not a duty
    assert people["u-ada"]["admin"] is False and people["u-ada"]["signed_in"] is True
    assert [(d["kind"], d["project_id"]) for d in people["u-ada"]["duties"]] == [("approver", "default")]
    ghost = people["u-ghost"]
    assert ghost["signed_in"] is False and ghost["last_seen_at"] is None
    assert [(d["kind"], d["agent_id"]) for d in ghost["duties"]] == [("reviewer", "core.default")]
    assert body["principals"]["u-admin"]["display_name"] == "Acme Admin"


def test_a_platform_admin_reads_the_organization_it_names(client: TestClient) -> None:
    body = client.get("/api/v1/people", headers=STAFF, params={"tenant_id": "acme"}).json()
    assert body["tenant_id"] == "acme" and "g-1" not in {p["principal_id"] for p in body["people"]}


def test_a_member_is_refused(client: TestClient) -> None:
    assert client.get("/api/v1/people", headers=MEMBER).status_code == 403


def test_an_unreadable_directory_is_a_503_not_an_empty_list(client: TestClient) -> None:
    directory.set_principal_directory(_Directory(ENTRIES, broken=True))
    assert client.get("/api/v1/people", headers=ADMIN).status_code == 503


def test_more_people_than_the_limit_says_so() -> None:
    entries = [PrincipalEntry("acme", f"u-{i}", f"Person {i}", "", T0) for i in range(3)]
    listing = people_list("acme", entries, [], limit=2)
    assert [p.principal_id for p in listing.people] == ["u-0", "u-1"] and listing.truncated is True


# --- roles: current ones on the list, and giving and taking one ----------------


class _Member:
    def __init__(self, id: str, display_name: str = "", email: str = "") -> None:
        self.id, self.display_name, self.email, self.roles = id, display_name, email, []


class _Keycloak:
    """The people client the API calls: acme's members and role groups, in memory."""

    def __init__(self) -> None:
        self.members_by_org = {"acme": {"u-admin": _Member("u-admin"), "u-ada": _Member("u-ada"),
                                        "u-new": _Member("u-new", "New Hire", "new@acme.localhost")}}
        self.roles: Dict[str, Dict[str, set]] = {"acme": {"tenant-admin": {"u-admin"}}}
        self.removed: Dict[str, set] = {"acme": set()}
        self.accounts = {"new@acme.localhost": "u-new", "ada@acme.localhost": "u-ada", "eve@other.example": "u-eve"}
        self.invited: Dict[str, List[Any]] = {"acme": []}
        self.mail_works = True
        self.down = False

    def _check(self) -> None:
        if self.down:
            raise ko.KeycloakPeopleError("connection refused")

    def organization_id(self, alias: str) -> str:
        self._check()
        if alias not in self.members_by_org:
            raise ko.KeycloakNotFound(f"no organization '{alias}'", status=404)
        return alias

    def members(self, org_id: str) -> List[Any]:
        return list(self.members_by_org[org_id].values())

    def roles_by_member(self, org_id: str) -> Dict[str, List[str]]:
        held: Dict[str, List[str]] = {}
        for role, people in self.roles[org_id].items():
            for person in people:
                held.setdefault(person, []).append(role)
        return {person: sorted(roles) for person, roles in held.items()}

    def member_roles(self, org_id: str, person_id: str) -> List[str]:
        return self.roles_by_member(org_id).get(person_id, [])

    def member(self, org_id: str, person_id: str) -> Any:
        self._check()
        if person_id not in self.members_by_org[org_id]:
            raise ko.KeycloakNotMember("not a member", status=404)
        found = _Member(person_id)
        found.roles = self.member_roles(org_id, person_id)
        return found

    def role_holders(self, org_id: str, role: str) -> List[str]:
        return sorted(self.roles[org_id].get(role, set()))

    def give_role(self, org_id: str, person_id: str, role: str) -> None:
        self.roles[org_id].setdefault(role, set()).add(person_id)

    def take_role(self, org_id: str, person_id: str, role: str) -> None:
        self.roles[org_id].get(role, set()).discard(person_id)

    def removed_members(self, org_id: str) -> List[str]:
        return sorted(self.removed[org_id])

    def is_removed(self, org_id: str, person_id: str) -> bool:
        return person_id in self.removed[org_id]

    def mark_removed(self, org_id: str, person_id: str) -> List[str]:
        self._check()
        if person_id not in self.members_by_org[org_id]:
            raise ko.KeycloakNotMember("not a member", status=404)
        self.removed[org_id].add(person_id)
        held = self.member_roles(org_id, person_id)
        for role in held:
            self.take_role(org_id, person_id, role)
        return held

    def restore(self, org_id: str, person_id: str) -> bool:
        self.removed[org_id].discard(person_id)
        return person_id in self.members_by_org[org_id]

    def account_id(self, email: str) -> Any:
        self._check()
        return self.accounts.get(email.lower())

    def invite(self, org_id: str, email: str, *, first_name: str = "", last_name: str = "",
               landing_client_id: Any = None) -> bool:
        if not self.mail_works:
            raise ko.KeycloakMailUnavailable("Failed to send invite email", status=500)
        self.invited[org_id].append(ko.Invitation(
            id=f"inv-{len(self.invited[org_id]) + 1}", email=email, display_name=f"{first_name} {last_name}".strip(),
            sent_at=1794440147.0, expires_at=1794483347.0))
        self.landing = landing_client_id
        return email.lower() in self.accounts

    def invitations(self, org_id: str) -> List[Any]:
        return list(reversed(self.invited[org_id]))

    def resend_invitation(self, org_id: str, invitation_id: str) -> None:
        if invitation_id not in {i.id for i in self.invited[org_id]}:
            raise ko.KeycloakNotFound("no such invitation", status=404)

    def cancel_invitation(self, org_id: str, invitation_id: str) -> None:
        self.invited[org_id] = [i for i in self.invited[org_id] if i.id != invitation_id]


@pytest.fixture
def keycloak(monkeypatch: pytest.MonkeyPatch) -> _Keycloak:
    fake = _Keycloak()
    monkeypatch.setattr(ko, "people_client", lambda: fake)
    return fake


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []

    def record(envelope: Dict[str, Any], *, strict: bool = False) -> None:
        assert strict, "a role change is recorded strictly"
        rows.append(dict(envelope))

    monkeypatch.setattr(audit_events, "record_api_action", record)
    return rows


def test_without_the_service_account_roles_are_the_last_sign_ins_and_cannot_be_changed(client: TestClient) -> None:
    body = client.get("/api/v1/people", headers=ADMIN).json()
    assert (body["roles_current"], body["can_change_roles"]) == (False, False)
    refused = client.put("/api/v1/people/u-ada/roles/approver", headers=ADMIN)
    assert refused.status_code == 503 and "not configured" in refused.json()["detail"]


def test_the_list_shows_roles_as_they_are_now_and_members_who_never_signed_in(
    client: TestClient, keycloak: _Keycloak,
) -> None:
    keycloak.roles["acme"]["approver"] = {"u-ada", "u-new"}
    body = client.get("/api/v1/people", headers=ADMIN).json()
    assert (body["roles_current"], body["can_change_roles"]) == (True, True)
    people = {p["principal_id"]: p for p in body["people"]}
    assert people["u-ada"]["roles"] == ["approver"] and people["u-ada"]["member"] is True
    new = people["u-new"]
    assert (new["signed_in"], new["display_name"], new["email"], new["roles"]) == (
        False, "New Hire", "new@acme.localhost", ["approver"])
    # A duty holder the identity provider does not list is still shown, as not a member.
    assert people["u-ghost"]["member"] is False


def test_an_unreachable_identity_provider_leaves_the_last_sign_ins_roles(client: TestClient, keycloak: _Keycloak) -> None:
    keycloak.down = True
    body = client.get("/api/v1/people", headers=ADMIN).json()
    assert body["roles_current"] is False and body["can_change_roles"] is True
    assert {p["principal_id"]: p["roles"] for p in body["people"]}["u-admin"] == ["tenant-admin"]


def test_an_admin_gives_and_takes_a_role_with_an_audit_row_each(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]],
) -> None:
    given = client.put("/api/v1/people/u-ada/roles/approver", headers=ADMIN)
    assert given.status_code == 200, given.text
    assert given.json() == {"tenant_id": "acme", "principal_id": "u-ada", "roles": ["approver"], "admin": False,
                            "changed": True}
    again = client.put("/api/v1/people/u-ada/roles/approver", headers=ADMIN).json()
    assert again["changed"] is False and len(audit) == 1

    taken = client.delete("/api/v1/people/u-ada/roles/approver", headers=ADMIN).json()
    assert (taken["roles"], taken["changed"]) == ([], True)
    assert client.delete("/api/v1/people/u-ada/roles/approver", headers=ADMIN).json()["changed"] is False

    assert [(r["command_type"], r["tenant_id"], r["principal_id"], r["subject_id"], r["item_ref"]) for r in audit] == [
        ("people.role_granted", "acme", "u-admin", "u-ada", "role:approver"),
        ("people.role_revoked", "acme", "u-admin", "u-ada", "role:approver"),
    ]


def test_an_admin_may_give_a_role_they_do_not_hold_and_make_another_admin(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]],
) -> None:
    assert client.put("/api/v1/people/u-ada/roles/finance", headers=ADMIN).json()["roles"] == ["finance"]
    made = client.put("/api/v1/people/u-ada/roles/tenant-admin", headers=ADMIN).json()
    assert made["admin"] is True and made["roles"] == ["finance", "tenant-admin"]


@pytest.mark.parametrize("role", ["motet-admin", "admin", "operator", "motet_admin", "has space", "-leading", "x" * 65])
def test_reserved_and_platform_roles_and_bad_names_are_refused(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]], role: str,
) -> None:
    assert client.put(f"/api/v1/people/u-ada/roles/{role}", headers=ADMIN).status_code == 400
    assert audit == [] and keycloak.member_roles("acme", "u-ada") == []


def test_the_last_admin_keeps_the_role_unless_a_platform_admin_takes_it(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]],
) -> None:
    refused = client.delete("/api/v1/people/u-admin/roles/tenant-admin", headers=ADMIN)
    assert refused.status_code == 409 and "only admin" in refused.json()["detail"]
    assert audit == [] and keycloak.role_holders("acme", "tenant-admin") == ["u-admin"]

    keycloak.give_role("acme", "u-ada", "tenant-admin")
    assert client.delete("/api/v1/people/u-admin/roles/tenant-admin", headers=ADMIN).status_code == 200
    assert keycloak.role_holders("acme", "tenant-admin") == ["u-ada"]

    by_staff = client.delete("/api/v1/people/u-ada/roles/tenant-admin", headers=STAFF, params={"tenant_id": "acme"})
    assert by_staff.status_code == 200 and keycloak.role_holders("acme", "tenant-admin") == []


def test_only_the_organizations_admin_changes_roles_and_only_for_its_members(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]],
) -> None:
    assert client.put("/api/v1/people/u-ada/roles/approver", headers=MEMBER).status_code == 403
    other = {**ADMIN, "X-Tenant-Id": "globex"}
    assert client.put("/api/v1/people/u-ada/roles/approver", headers=other, params={"tenant_id": "acme"}).status_code == 403
    assert client.put("/api/v1/people/g-1/roles/approver", headers=ADMIN).status_code == 404
    assert client.put("/api/v1/people/u-ada/roles/approver", headers=STAFF, params={"tenant_id": "operator"}).status_code == 404
    assert audit == []


def test_nothing_changes_when_the_audit_row_cannot_be_written(
    client: TestClient, keycloak: _Keycloak, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(envelope: Dict[str, Any], *, strict: bool = False) -> None:
        raise RuntimeError("audit stream down")

    monkeypatch.setattr(audit_events, "record_api_action", broken)
    assert client.put("/api/v1/people/u-ada/roles/approver", headers=ADMIN).status_code == 503
    assert keycloak.member_roles("acme", "u-ada") == []


def test_an_identity_provider_failure_is_a_502(client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]]) -> None:
    keycloak.down = True
    assert client.put("/api/v1/people/u-ada/roles/approver", headers=ADMIN).status_code == 502
    assert audit == []


# --- removing a person, and undoing it ------------------------------------------


def test_a_request_wakes_its_callers_organization_and_the_one_a_platform_admins_change_names(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request's own scope, before any route narrows it: what every route that names a tenant runs in."""
    from motet.core.distributed.tenant_valkey_sleep import waking_scope
    from motet.interfaces.api.v1 import people as people_api

    scopes: List[frozenset] = []
    checked = people_api.require_tenant_admin

    def seen(principal: Any, tenant_id: Any) -> str:
        scopes.append(waking_scope())
        return checked(principal, tenant_id)

    monkeypatch.setattr(people_api, "require_tenant_admin", seen)
    acme = {"tenant_id": "acme"}
    assert client.put("/api/v1/people/u-ada/roles/approver", headers=STAFF, params=acme).status_code == 200
    assert client.get("/api/v1/people", headers=STAFF, params=acme).status_code == 200
    assert client.put("/api/v1/people/u-ada/roles/reader", headers=ADMIN).status_code == 200
    assert client.put("/api/v1/people/g-1/roles/reader", headers=ADMIN, params={"tenant_id": "globex"}).status_code == 403
    assert scopes == [frozenset({"operator", "acme"}), frozenset({"operator"}), frozenset({"acme"}),
                      frozenset({"acme"})]


def test_a_platform_admins_change_wakes_the_organization_it_acts_on(
    client: TestClient, keycloak: _Keycloak, cutoff: Dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Audit row goes to the organization's own record, which sleeps when it is quiet; staff's request alone
    wakes only staff's organization."""
    from motet.core.distributed.tenant_valkey_sleep import waking_scope

    woken: List[Tuple[str, frozenset]] = []
    monkeypatch.setattr(audit_events, "record_api_action",
                        lambda envelope, *, strict=False: woken.append((envelope["command_type"], waking_scope())))
    acme = {"tenant_id": "acme"}
    assert client.put("/api/v1/people/u-ada/roles/approver", headers=STAFF, params=acme).status_code == 200
    assert client.delete("/api/v1/people/u-ada", headers=STAFF, params=acme).status_code == 200
    assert client.post("/api/v1/people/u-ada/restore", headers=STAFF, params=acme).status_code == 200
    sent = client.post("/api/v1/people/invitations", headers=STAFF, params=acme, json={"email": "new@acme.example"})
    assert sent.status_code == 201, sent.text
    invitation = keycloak.invited["acme"][0].id
    assert client.delete(f"/api/v1/people/invitations/{invitation}", headers=STAFF, params=acme).status_code == 200
    changes = [(kind, scope) for kind, scope in woken if kind.startswith("people.")]  # not staff's own action rows
    assert [kind for kind, _scope in changes] == ["people.role_granted", "people.removed", "people.restored",
                                                  "people.invited", "people.invitation_cancelled"]
    assert all(scope == frozenset({"acme"}) for _kind, scope in changes)


class _Device:
    def __init__(self, device_id: str) -> None:
        self.device_id = device_id


@pytest.fixture
def cutoff(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """The user-grant disable switch and the device registry, in memory."""
    from motet.core.devices import registry as device_registry
    from motet.core.security import user_grant_revocations as revocations

    state: Dict[str, Any] = {"disabled": set(), "devices": {"u-ada": ["dev_1", "dev_2"]}, "order": []}

    def disable(tenant_id: str, principal_id: str) -> None:
        state["disabled"].add((tenant_id, principal_id))
        state["order"].append("disabled")

    monkeypatch.setattr(revocations, "disable_principal", disable)
    monkeypatch.setattr(revocations, "enable_principal", lambda t, p: state["disabled"].discard((t, p)))
    monkeypatch.setattr(revocations, "disabled_principals", lambda t: sorted(p for tid, p in state["disabled"] if tid == t))

    class _Registry:
        def list_devices(self, tenant_id: str, principal_id: str) -> List[_Device]:
            return [_Device(d) for d in state["devices"].get(principal_id, [])]

        def revoke(self, tenant_id: str, principal_id: str, device_id: str) -> bool:
            state["devices"][principal_id].remove(device_id)
            return True

    monkeypatch.setattr(device_registry, "DeviceRegistry", _Registry)
    return state


def test_removing_a_person_cuts_them_off_takes_their_roles_and_closes_what_they_leave(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]], cutoff: Dict[str, Any],
    records: Dict[str, Any],
) -> None:
    keycloak.give_role("acme", "u-ada", "approver")
    gone = client.delete("/api/v1/people/u-ada", headers=ADMIN)
    assert gone.status_code == 200, gone.text
    assert gone.json() == {"tenant_id": "acme", "principal_id": "u-ada", "removed": True, "changed": True,
                           "roles_taken": ["approver"], "duties_closed": 1, "devices_revoked": 2, "incomplete": []}
    assert ("acme", "u-ada") in cutoff["disabled"] and cutoff["devices"]["u-ada"] == []
    # The API refuses the tokens they hold from now, not only their commands.
    assert token_refusal("acme", "u-ada", issued_at=time.time()) == REFUSAL_DISABLED
    assert keycloak.is_removed("acme", "u-ada") and keycloak.member_roles("acme", "u-ada") == []
    assert [(r["command_type"], r["subject_id"], r["item_ref"]) for r in audit] == [
        ("people.removed", "u-ada", "person:u-ada")]

    listed = {p["principal_id"]: p for p in client.get("/api/v1/people", headers=ADMIN).json()["people"]}
    assert listed["u-ada"]["removed"] is True and listed["u-ada"]["duties"] == []
    assert listed["u-admin"]["removed"] is False

    again = client.delete("/api/v1/people/u-ada", headers=ADMIN).json()
    assert (again["removed"], again["changed"]) == (True, False) and len(audit) == 1
    refused = client.put("/api/v1/people/u-ada/roles/approver", headers=ADMIN)
    assert refused.status_code == 409 and "restore" in refused.json()["detail"]


def test_a_removal_is_undone_without_giving_anything_back(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]], cutoff: Dict[str, Any],
) -> None:
    keycloak.give_role("acme", "u-ada", "approver")
    client.delete("/api/v1/people/u-ada", headers=ADMIN)
    back = client.post("/api/v1/people/u-ada/restore", headers=ADMIN).json()
    assert (back["removed"], back["changed"], back["incomplete"]) == (False, True, [])
    assert cutoff["disabled"] == set() and not keycloak.is_removed("acme", "u-ada")
    assert token_refusal("acme", "u-ada", issued_at=time.time() - 60) == REFUSAL_REVOKED  # what they held
    assert token_refusal("acme", "u-ada", issued_at=time.time() + 1) is None             # a new sign-in
    assert keycloak.member_roles("acme", "u-ada") == []
    assert [r["command_type"] for r in audit] == ["people.removed", "people.restored"]
    assert client.post("/api/v1/people/u-ada/restore", headers=ADMIN).json()["changed"] is False

    # Once the identity provider has dropped the membership, a restore enables them and says the membership is gone.
    client.delete("/api/v1/people/u-ada", headers=ADMIN)
    del keycloak.members_by_org["acme"]["u-ada"]
    late = client.post("/api/v1/people/u-ada/restore", headers=ADMIN).json()
    assert (late["removed"], late["incomplete"]) == (False, ["membership"]) and cutoff["disabled"] == set()


def test_the_last_admin_is_not_removed_and_others_are_guarded_like_a_role_change(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]], cutoff: Dict[str, Any],
) -> None:
    last = client.delete("/api/v1/people/u-admin", headers=ADMIN)
    assert last.status_code == 409 and "only admin" in last.json()["detail"]
    assert client.delete("/api/v1/people/u-ada", headers=MEMBER).status_code == 403
    assert client.delete("/api/v1/people/g-1", headers=ADMIN).status_code == 404
    assert audit == [] and cutoff["disabled"] == set()

    keycloak.give_role("acme", "u-ada", "tenant-admin")
    assert client.delete("/api/v1/people/u-admin", headers=ADMIN).status_code == 200  # an admin removes themselves
    assert client.delete("/api/v1/people/u-ada", headers=STAFF, params={"tenant_id": "acme"}).status_code == 200


def test_nobody_is_cut_off_when_the_audit_row_cannot_be_written(
    client: TestClient, keycloak: _Keycloak, cutoff: Dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(envelope: Dict[str, Any], *, strict: bool = False) -> None:
        raise RuntimeError("audit stream down")

    monkeypatch.setattr(audit_events, "record_api_action", broken)
    assert client.delete("/api/v1/people/u-ada", headers=ADMIN).status_code == 503
    assert cutoff["disabled"] == set() and not keycloak.is_removed("acme", "u-ada")


def test_a_failed_clean_up_is_reported_and_the_removal_stands(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]], cutoff: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.devices import registry as device_registry

    class _Broken:
        def list_devices(self, tenant_id: str, principal_id: str) -> List[_Device]:
            raise RuntimeError("valkey down")

    monkeypatch.setattr(device_registry, "DeviceRegistry", _Broken)
    body = client.delete("/api/v1/people/u-ada", headers=ADMIN).json()
    assert body["removed"] is True and body["incomplete"] == ["devices"] and body["duties_closed"] == 1
    assert keycloak.is_removed("acme", "u-ada")


# --- invitations ----------------------------------------------------------------


def test_an_admin_invites_a_person_and_sees_the_invitation_until_it_is_accepted_or_cancelled(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]],
) -> None:
    sent = client.post("/api/v1/people/invitations", headers=ADMIN,
                       json={"email": " Grace@Acme.Example ", "first_name": "Grace", "last_name": "Hopper"})
    assert sent.status_code == 201, sent.text
    assert sent.json() == {"tenant_id": "acme", "email": "Grace@Acme.Example", "existing_account": False, "roles": []}
    assert keycloak.landing == "motet-welcome"

    listed = client.get("/api/v1/people/invitations", headers=ADMIN).json()
    assert listed["tenant_id"] == "acme"
    [invitation] = listed["invitations"]
    assert (invitation["email"], invitation["display_name"], invitation["status"]) == (
        "Grace@Acme.Example", "Grace Hopper", "PENDING")
    assert invitation["sent_at"].startswith("2026-11-11") and invitation["expires_at"] > invitation["sent_at"]
    # The people list carries them too, so Manage needs one call.
    assert [i["email"] for i in client.get("/api/v1/people", headers=ADMIN).json()["invitations"]] == ["Grace@Acme.Example"]

    again = client.post(f"/api/v1/people/invitations/{invitation['id']}/resend", headers=ADMIN)
    assert again.status_code == 200 and again.json()["action"] == "resent"
    gone = client.delete(f"/api/v1/people/invitations/{invitation['id']}", headers=ADMIN)
    assert gone.status_code == 200 and gone.json()["action"] == "cancelled"
    assert client.get("/api/v1/people/invitations", headers=ADMIN).json()["invitations"] == []
    assert client.delete(f"/api/v1/people/invitations/{invitation['id']}", headers=ADMIN).status_code == 404
    assert client.post(f"/api/v1/people/invitations/{invitation['id']}/resend", headers=ADMIN).status_code == 404

    assert [(r["command_type"], r["item_ref"]) for r in audit] == [
        ("people.invited", "email:grace@acme.example"), ("people.invitation_cancelled", "email:grace@acme.example")]


def test_someone_with_an_account_elsewhere_is_invited_without_registering(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]],
) -> None:
    sent = client.post("/api/v1/people/invitations", headers=ADMIN, json={"email": "eve@other.example"})
    assert sent.status_code == 201 and sent.json()["existing_account"] is True


def test_a_member_is_not_invited_and_a_removed_one_is_pointed_at_restore(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]], cutoff: Dict[str, Any],
) -> None:
    member = client.post("/api/v1/people/invitations", headers=ADMIN, json={"email": "ada@acme.localhost"})
    assert member.status_code == 409 and "already a member" in member.json()["detail"]
    client.delete("/api/v1/people/u-ada", headers=ADMIN)
    removed = client.post("/api/v1/people/invitations", headers=ADMIN, json={"email": "ada@acme.localhost"})
    assert removed.status_code == 409 and "restore" in removed.json()["detail"]
    assert keycloak.invited["acme"] == [] and [r["command_type"] for r in audit] == ["people.removed"]


@pytest.mark.parametrize("email", ["not-an-address", "two@@acme.example", "spaces in@acme.example", "nodot@acme"])
def test_what_is_not_an_address_is_refused_before_anything_is_recorded(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]], email: str,
) -> None:
    assert client.post("/api/v1/people/invitations", headers=ADMIN, json={"email": email}).status_code == 400
    assert audit == [] and keycloak.invited["acme"] == []


def test_inviting_needs_the_admin_the_service_account_and_working_mail(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = {"email": "grace@acme.example"}
    assert client.post("/api/v1/people/invitations", headers=MEMBER, json=body).status_code == 403
    assert client.get("/api/v1/people/invitations", headers=MEMBER).status_code == 403
    assert client.post("/api/v1/people/invitations", headers=STAFF, params={"tenant_id": "platform"}, json=body).status_code == 400

    keycloak.mail_works = False
    no_mail = client.post("/api/v1/people/invitations", headers=ADMIN, json=body)
    assert no_mail.status_code == 503 and "mail" in no_mail.json()["detail"]

    monkeypatch.setattr(ko, "people_client", lambda: None)
    unset = client.post("/api/v1/people/invitations", headers=ADMIN, json=body)
    assert unset.status_code == 503 and "not configured" in unset.json()["detail"]


def test_nobody_is_invited_when_the_audit_row_cannot_be_written(
    client: TestClient, keycloak: _Keycloak, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(envelope: Dict[str, Any], *, strict: bool = False) -> None:
        raise RuntimeError("audit stream down")

    monkeypatch.setattr(audit_events, "record_api_action", broken)
    assert client.post("/api/v1/people/invitations", headers=ADMIN, json={"email": "grace@acme.example"}).status_code == 503
    assert keycloak.invited["acme"] == []


# --- inviting with roles ----------------------------------------------------------


def test_an_invitation_may_name_roles_which_wait_until_the_person_joins(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]], records: Dict[str, Any],
) -> None:
    sent = client.post("/api/v1/people/invitations", headers=ADMIN,
                       json={"email": "Grace@Acme.Example", "roles": ["tenant-admin", "approver", "approver"]})
    assert sent.status_code == 201, sent.text
    assert sent.json()["roles"] == ["approver", "tenant-admin"]
    kept = records["people_invitations"].get("acme", "grace@acme.example")
    assert kept.roles == ("approver", "tenant-admin") and kept.invited_by == "u-admin" and kept.invited_at is not None
    assert audit[0]["detail"] == "invited to the organization with roles approver, tenant-admin"

    [listed] = client.get("/api/v1/people/invitations", headers=ADMIN).json()["invitations"]
    assert listed["roles"] == ["approver", "tenant-admin"]
    [on_page] = client.get("/api/v1/people", headers=ADMIN).json()["invitations"]
    assert on_page["roles"] == ["approver", "tenant-admin"]
    # Nobody holds the roles yet: the identity provider has only the invitation.
    assert keycloak.roles["acme"] == {"tenant-admin": {"u-admin"}}

    client.delete(f"/api/v1/people/invitations/{listed['id']}", headers=ADMIN)
    assert records["people_invitations"].pending("acme") == []


def test_inviting_again_without_roles_clears_what_the_earlier_invitation_asked_for(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]], records: Dict[str, Any],
) -> None:
    client.post("/api/v1/people/invitations", headers=ADMIN, json={"email": "grace@acme.example", "roles": ["approver"]})
    client.post("/api/v1/people/invitations", headers=ADMIN, json={"email": "grace@acme.example"})
    assert records["people_invitations"].pending("acme") == []


@pytest.mark.parametrize("role", ["motet-admin", "admin", "has space"])
def test_a_role_that_cannot_be_given_refuses_the_invitation(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]], records: Dict[str, Any], role: str,
) -> None:
    refused = client.post("/api/v1/people/invitations", headers=ADMIN,
                          json={"email": "grace@acme.example", "roles": ["approver", role]})
    assert refused.status_code == 400
    assert audit == [] and keycloak.invited["acme"] == [] and records["people_invitations"].pending("acme") == []


def test_roles_are_not_kept_for_an_invitation_that_was_never_sent(
    client: TestClient, keycloak: _Keycloak, audit: List[Dict[str, Any]], records: Dict[str, Any],
) -> None:
    keycloak.mail_works = False
    failed = client.post("/api/v1/people/invitations", headers=ADMIN,
                         json={"email": "grace@acme.example", "roles": ["approver"]})
    assert failed.status_code == 503
    assert records["people_invitations"].pending("acme") == []
