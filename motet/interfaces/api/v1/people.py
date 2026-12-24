"""
Motet - People API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    An organization's people, for its admin (Manage's Organization ›
    People).

    GET    /api/v1/people                               the organization's people, by name: their
                                                        email, roles, whether they are its admin,
                                                        when they were first and last seen, and
                                                        their approver and reviewer duties
    GET    /api/v1/people/services                      the services each person has connected in their
                                                        Lockbox, each connected or needing reconnect
    PUT    /api/v1/people/{principal_id}/roles/{role}   give a member a role
    DELETE /api/v1/people/{principal_id}/roles/{role}   take a role from a member
    DELETE /api/v1/people/{principal_id}                remove a person from the organization
    POST   /api/v1/people/{principal_id}/restore        undo a removal
    POST   /api/v1/people/invitations                   invite a person by email
    GET    /api/v1/people/invitations                   the invitations not yet accepted
    POST   /api/v1/people/invitations/{id}/resend       mail one again
    DELETE /api/v1/people/invitations/{id}              cancel one

    People come from two places. The principal directory
    (``catalog.principals``, written each time the API authenticates
    someone) holds everyone who has signed in. When the people service
    account is configured (``MOTET_KEYCLOAK_PEOPLE_CLIENT_SECRET``), the
    identity provider adds the organization's members who have not signed
    in yet and each person's roles as they are now (``roles_current``);
    without it, or when the identity provider cannot be read, roles are the
    ones a person's last sign-in carried. Service accounts, the API key and
    header principals are not people and are left out. A person who holds a
    duty but has never signed in is listed with the duty and no sign-in. The
    roles Keycloak gives every user (``offline_access``,
    ``uma_authorization``, ``default-roles-<realm>``) are left out of a
    person's roles. Duties are the open ``approver`` and ``reviewer`` grants
    (``catalog.access_grants``); they are assigned on Oversight › Tool
    policy and Oversight › Action record.

    A role is a group of the organization in the identity provider
    (``roles/<role>``). Giving or taking one writes an Audit row first
    (``people.role_granted`` / ``people.role_revoked``, the person as its
    subject), then changes the group. The person's requests carry the
    change once their sign-in refreshes.

    Removing a person (``people.removed``) stops their work here at once:
    they are disabled (no new command, no scheduled fire, no credential
    resolved for them, and the API refuses the tokens they hold in this
    organization within 5 seconds), marked removed in the identity
    provider with their roles taken, their approver and reviewer duties are
    closed and their devices revoked. A sign-in that refreshes after that
    no longer lists the organization. Their account, their other
    organizations and their data stay, and they stay listed, as removed.
    Restoring (``people.restored``) takes the mark off and enables them
    again; it gives back no role, duty or device.

    People join by invitation (``people.invited``). The identity provider
    mails a single-use link: a person with no account registers through it
    and sets their own password; someone who has one confirms. They are a
    member once they accept. An invitation may name roles: the identity
    provider's invitation carries none, so they are kept in
    ``catalog.people_invitations`` and the platform workers' people sweep
    gives them within minutes of the person joining. An
    invitation not yet accepted can be mailed again or cancelled
    (``people.invitation_cancelled``), which kills its link. Invitations
    need mail configured in the identity provider; without it inviting
    answers 503.

    The services list is what each person has connected in their Lockbox,
    service by service, with its state: ``connected``, or
    ``needs_reconnect`` when one of their entries for it stopped working.
    It is read from the vault's row ids and the reconnect index, never from
    an entry's row, so it cannot carry a value, a token's last characters,
    the account a person signed in as or an expiry. It also names the
    services the organization's installed servers and bundles ask for, so
    the page can say what a person has not connected. An admin can change
    nothing of a person's entry here.

Dependencies:
    - motet.core.security.principal_directory: the people who have signed in
    - motet.core.security.keycloak_organizations: members, current roles and role changes
    - motet.core.audit.events: the Audit row of a role change
    - motet.core.security.people_invitations: the roles an invited person is to be given
    - motet.core.privacy.grants: approver and reviewer grants
    - motet.core.security.platform_roles: which role makes someone the organization's admin
    - ..shared.principals: names of who assigned each duty
    - motet.core.security.lockbox: held_services, entry_services (the services list) and entry_askers (what
      installed servers and bundles ask for)

Usage:
    curl -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/v1/people?tenant_id=acme"
    curl -X PUT -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/v1/people/$PERSON/roles/approver"
    curl -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/v1/people/services?tenant_id=acme"

Notes:
    - A change (a role, a removal or restore, an invitation) runs as the
      work of the organization acted on, so its sleeping Valkey wakes for
      the Audit row a platform admin's request alone would not reach.
    - The organization's admin reads their own organization; a platform
      admin reads the organization in the request's scope. Organization-wide,
      so the route reads no project (``get_authenticated_principal``).
    - Only a member of the organization can hold a role; the identity
      provider refuses anyone else. ``tenant-admin`` or any plain name can
      be given; reserved names and the platform role cannot. An admin may
      give a role they do not hold.
    - The organization's last admin keeps ``tenant-admin``: taking it
      answers 409 for anyone but a platform admin.
    - A removed person's schedules stay listed; each fire is refused while
      they are disabled. Deleting their data is Privacy's act, not removal's.
    - The last admin cannot be removed (409) except by a platform admin.
    - Someone who is already a member, removed ones included, is not
      invited (409): a removed person is restored.
    - At most ``MAX_PEOPLE`` people are listed; ``truncated`` says when
      there are more.
"""

from __future__ import annotations

import asyncio
import functools
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

import structlog
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from ....core.types import Principal
from ..shared.auth import get_authenticated_principal, require_tenant_admin
from ..shared.models import PrincipalLabel
from ..shared.principals import resolve_principals
from ..shared.scope import ManageAppScope, get_manage_app_scope

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/people", tags=["people"])

# Roles Keycloak gives every user; they say nothing about the person.
EVERYONE_ROLES = frozenset({"offline_access", "uma_authorization"})
EVERYONE_ROLE_PREFIX = "default-roles-"

_ERRORS: Dict[int | str, Dict[str, str]] = {
    403: {"description": "Not the organization's admin"},
    503: {"description": "The catalog could not be read"},
}

ROLE_GRANTED = "people.role_granted"
ROLE_REVOKED = "people.role_revoked"
PERSON_REMOVED = "people.removed"
PERSON_RESTORED = "people.restored"
PERSON_INVITED = "people.invited"
INVITATION_CANCELLED = "people.invitation_cancelled"
# Enough to refuse what is plainly not an address; the identity provider checks the rest.
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,253}\.[^@\s.]{2,}$")

_ROLE_ERRORS: Dict[int | str, Dict[str, str]] = {
    400: {"description": "The role cannot be given: a reserved name, the platform role, or not a role name"},
    403: {"description": "Not the organization's admin"},
    404: {"description": "The person is not a member of the organization, or it has no organization in the identity provider"},
    409: {"description": "The organization's last admin keeps tenant-admin"},
    502: {"description": "The identity provider refused or could not be reached"},
    503: {"description": "People management is not configured, or the Audit row could not be written; nothing changed"},
}


class PersonDuty(BaseModel):
    """An approver or reviewer duty a person holds."""

    grant_id: str = Field(..., description="The assignment's id", json_schema_extra={"example": "5f0c…"})
    kind: str = Field(..., description="approver or reviewer", json_schema_extra={"example": "approver"})
    project_id: Optional[str] = Field(default=None, description="The project; null for every project",
                                      json_schema_extra={"example": "default"})
    agent_id: Optional[str] = Field(default=None, description="The agent; null for every agent",
                                    json_schema_extra={"example": None})
    assigned_by: str = Field(default="", description="Who assigned it", json_schema_extra={"example": "e40dde17-…"})
    assigned_at: datetime = Field(..., description="When it was assigned")


class Person(BaseModel):
    """One person in the organization."""

    principal_id: str = Field(..., description="The identity provider's id for them",
                              json_schema_extra={"example": "e40dde17-0343-4297-b769-4dfe7fc9278d"})
    display_name: str = Field(default="", description="Their name, as the identity provider last sent it",
                              json_schema_extra={"example": "Acme Admin"})
    email: str = Field(default="", description="Their email, as the identity provider last sent it",
                       json_schema_extra={"example": "admin@acme.localhost"})
    roles: List[str] = Field(default_factory=list,
                             description="Their roles: as they are now when the list's roles_current is true, "
                                         "else the ones their last sign-in carried",
                             json_schema_extra={"example": ["tenant-admin"]})
    admin: bool = Field(default=False, description="Whether they are the organization's admin (tenant-admin)",
                        json_schema_extra={"example": True})
    signed_in: bool = Field(default=True,
                            description="False for a member or a duty holder who has never signed in",
                            json_schema_extra={"example": True})
    removed: bool = Field(default=False,
                          description="True for someone an admin removed from the organization",
                          json_schema_extra={"example": False})
    member: bool = Field(default=True,
                         description="False when the identity provider does not list them as a member of the "
                                     "organization; always true when roles_current is false",
                         json_schema_extra={"example": True})
    first_seen_at: Optional[datetime] = Field(default=None, description="Their first sign-in")
    last_seen_at: Optional[datetime] = Field(default=None, description="When the API last saw them")
    duties: List[PersonDuty] = Field(default_factory=list, description="Their approver and reviewer duties")


class PersonRoles(BaseModel):
    """A person's roles in the organization after a change."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    principal_id: str = Field(..., description="The person",
                              json_schema_extra={"example": "e40dde17-0343-4297-b769-4dfe7fc9278d"})
    roles: List[str] = Field(default_factory=list, description="Their roles now, in name order",
                             json_schema_extra={"example": ["approver", "tenant-admin"]})
    admin: bool = Field(default=False, description="Whether they are the organization's admin (tenant-admin)",
                        json_schema_extra={"example": True})
    changed: bool = Field(default=True, description="False when they already held, or did not hold, the role",
                          json_schema_extra={"example": True})


class PersonRemoval(BaseModel):
    """What removing, or restoring, a person did."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    principal_id: str = Field(..., description="The person",
                              json_schema_extra={"example": "e40dde17-0343-4297-b769-4dfe7fc9278d"})
    removed: bool = Field(..., description="Whether they are removed from the organization now",
                          json_schema_extra={"example": True})
    changed: bool = Field(default=True, description="False when they were already removed, or not removed",
                          json_schema_extra={"example": True})
    roles_taken: List[str] = Field(default_factory=list, description="The roles they held, taken by the removal",
                                   json_schema_extra={"example": ["approver"]})
    duties_closed: int = Field(default=0, description="Approver and reviewer duties closed",
                               json_schema_extra={"example": 1})
    devices_revoked: int = Field(default=0, description="Their devices revoked", json_schema_extra={"example": 0})
    incomplete: List[str] = Field(default_factory=list,
                                  description="Clean-up steps that failed and need another try; the removal "
                                              "itself stands",
                                  json_schema_extra={"example": []})


class InvitationRequest(BaseModel):
    """A person to invite to the organization."""

    email: str = Field(..., min_length=3, max_length=320, description="Where the invitation is mailed",
                       json_schema_extra={"example": "ada@acme.example"})
    first_name: str = Field(default="", max_length=100, description="Their first name, for the invitation's greeting",
                            json_schema_extra={"example": "Ada"})
    last_name: str = Field(default="", max_length=100, description="Their last name",
                           json_schema_extra={"example": "Lovelace"})
    roles: List[str] = Field(default_factory=list, max_length=20,
                             description="Roles to give them once they have joined: tenant-admin, or names "
                                         "the organization's agents and tools check",
                             json_schema_extra={"example": ["approver"]})


class InvitationView(BaseModel):
    """An invitation that has not been accepted."""

    id: str = Field(..., description="The invitation's id", json_schema_extra={"example": "412c2185-9035-4de4-8368-3dc4ba547cbe"})
    email: str = Field(..., description="Who was invited", json_schema_extra={"example": "ada@acme.example"})
    display_name: str = Field(default="", description="Their name, when the invitation carried one",
                              json_schema_extra={"example": "Ada Lovelace"})
    status: str = Field(default="PENDING", description="PENDING, or EXPIRED once its link no longer works",
                        json_schema_extra={"example": "PENDING"})
    roles: List[str] = Field(default_factory=list, description="The roles they are given once they have joined",
                             json_schema_extra={"example": ["approver"]})
    sent_at: Optional[datetime] = Field(default=None, description="When it was last mailed")
    expires_at: Optional[datetime] = Field(default=None, description="When its link stops working")


class InvitationList(BaseModel):
    """An organization's invitations that have not been accepted."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    invitations: List[InvitationView] = Field(default_factory=list, description="Newest first")


class InvitationSent(BaseModel):
    """An invitation that was mailed."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    email: str = Field(..., description="Who was invited", json_schema_extra={"example": "ada@acme.example"})
    existing_account: bool = Field(default=False,
                                   description="True when they already had an account: they confirm, with no "
                                               "registration",
                                   json_schema_extra={"example": False})
    roles: List[str] = Field(default_factory=list, description="The roles they are given once they have joined",
                             json_schema_extra={"example": ["approver"]})


class InvitationAction(BaseModel):
    """An invitation that was mailed again or cancelled."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    invitation_id: str = Field(..., description="The invitation",
                               json_schema_extra={"example": "412c2185-9035-4de4-8368-3dc4ba547cbe"})
    action: str = Field(..., description="resent or cancelled", json_schema_extra={"example": "resent"})


class PeopleList(BaseModel):
    """An organization's people."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    people: List[Person] = Field(default_factory=list, description="Its people, by name")
    truncated: bool = Field(default=False, description="More people signed in than are listed")
    roles_current: bool = Field(default=False,
                                description="True when roles and members were read from the identity provider "
                                            "just now; false when roles are the ones each last sign-in carried",
                                json_schema_extra={"example": True})
    invitations: List[InvitationView] = Field(default_factory=list,
                                              description="Invitations not yet accepted, newest first; empty when "
                                                          "roles_current is false")
    can_change_roles: bool = Field(default=False,
                                   description="Whether this API can give and take roles (the people service "
                                               "account is configured)",
                                   json_schema_extra={"example": True})
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict,
                                                  description="Names of who assigned the duties")


class PersonService(BaseModel):
    """A service a person has connected in their Lockbox, as the organization's admin sees it.

    Only the service and its state: never a value, a token's last
    characters, the account the person signed in as, or an expiry.
    """

    model_config = ConfigDict(extra="forbid")

    service: str = Field(..., description="The service's id", json_schema_extra={"example": "github"})
    title: str = Field(..., description="The service's name", json_schema_extra={"example": "GitHub"})
    state: str = Field(..., description="connected; needs_reconnect when one of the person's entries for it "
                                        "stopped working and only they can fix it; unknown when that could not be "
                                        "read just now",
                       json_schema_extra={"example": "connected"})


class PersonServices(BaseModel):
    """The services one person has connected."""

    model_config = ConfigDict(extra="forbid")

    principal_id: str = Field(..., description="The person",
                              json_schema_extra={"example": "e40dde17-0343-4297-b769-4dfe7fc9278d"})
    services: List[PersonService] = Field(default_factory=list, description="Their services, by name")


class AskedService(BaseModel):
    """A service something the organization installed asks its people to connect."""

    model_config = ConfigDict(extra="forbid")

    service: str = Field(..., description="The service's id", json_schema_extra={"example": "github"})
    title: str = Field(..., description="The service's name", json_schema_extra={"example": "GitHub"})


class PeopleServices(BaseModel):
    """What each person of the organization has connected in their Lockbox, without anything secret."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    people: List[PersonServices] = Field(default_factory=list,
                                         description="Everyone who has connected at least one service; a person "
                                                     "not listed has connected none")
    asked: List[AskedService] = Field(default_factory=list,
                                      description="The services the organization's installed MCP servers and "
                                                  "bundles ask people to connect, by name")
    asked_known: bool = Field(default=True,
                              description="False when what is installed could not be read, so asked is empty",
                              json_schema_extra={"example": True})


def people_services(tenant_id: str) -> PeopleServices:
    """Each person's services and their state, and the services something installed asks for.

    Reads the vault's row ids and the reconnect index (``held_services``)
    and the organization's installed servers and bundles; never a person's
    entry row. A service the organization no longer offers is left out.
    """
    from ....core.security.lockbox import entry_askers, entry_services, held_services
    from .vault import get_vault_service

    services = entry_services(tenant_id)
    held = held_services(tenant_id, vault_service=get_vault_service())
    people = []
    for person_id, entries in sorted(held.items()):
        rows = sorted((PersonService(service=h.entry, title=str(services[h.entry]["title"]), state=h.state)
                       for h in entries if h.entry in services), key=lambda s: (s.title.lower(), s.service))
        if rows:
            people.append(PersonServices(principal_id=person_id, services=rows))
    asked_known = True
    try:
        asked_ids = set(entry_askers(tenant_id))
    except Exception as exc:
        logger.warning("people_services_askers_unreadable", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__)
        asked_ids, asked_known = set(), False
    asked = sorted((AskedService(service=s, title=str(services[s]["title"])) for s in asked_ids if s in services),
                   key=lambda a: (a.title.lower(), a.service))
    return PeopleServices(tenant_id=tenant_id, people=people, asked=asked, asked_known=asked_known)


def _read(tenant_id: str) -> Tuple[List[Any], List[Any]]:
    """The tenant's people and its open approver and reviewer grants."""
    from ....core.privacy.grants import GrantKind, get_grant_record
    from ....core.security.principal_directory import MAX_PEOPLE, get_principal_directory

    entries = get_principal_directory().people(tenant_id, limit=MAX_PEOPLE + 1)
    now = datetime.now(timezone.utc)
    record = get_grant_record()
    grants = [g for kind in (GrantKind.APPROVER, GrantKind.REVIEWER)
              for g in record.list_kind(tenant_id, kind, ended_since=now) if g.active(now)]
    return entries, grants


def person_roles(roles: Any) -> List[str]:
    """The roles worth showing: what the token carried, less the ones every user holds."""
    return [r for r in roles if r not in EVERYONE_ROLES and not r.startswith(EVERYONE_ROLE_PREFIX)]


def people_list(tenant_id: str, entries: List[Any], grants: List[Any], *, limit: int) -> PeopleList:
    """Merge the directory's people with their duties; a duty holder who never signed in gets a row."""
    from ....core.security.platform_roles import TENANT_ADMIN_ROLE

    duties: Dict[str, List[PersonDuty]] = {}
    for g in sorted(grants, key=lambda g: (g.kind.value, g.project_id or "", g.agent_id or "")):
        duties.setdefault(g.holder_id, []).append(PersonDuty(
            grant_id=g.grant_id, kind=g.kind.value, project_id=g.project_id, agent_id=g.agent_id,
            assigned_by=g.granted_by, assigned_at=g.starts_at))
    listed = entries[:limit]
    people = [Person(principal_id=e.principal_id, display_name=e.display_name, email=e.email, roles=person_roles(e.roles),
                     admin=TENANT_ADMIN_ROLE in e.roles, first_seen_at=e.first_seen_at, last_seen_at=e.last_seen_at,
                     duties=duties.get(e.principal_id, []))
              for e in listed]
    known = {e.principal_id for e in entries}
    people += [Person(principal_id=holder, signed_in=False, duties=held)
               for holder, held in sorted(duties.items()) if holder not in known]
    return PeopleList(tenant_id=tenant_id, people=people, truncated=len(entries) > limit)


def _current(tenant_id: str) -> Optional[Tuple[List[Any], Dict[str, List[str]], List[str], List[Any]]]:
    """The organization's members, their roles, who is marked removed and its open invitations.

    None when the people service account is not configured.
    """
    from ....core.security.keycloak_organizations import KeycloakNotFound, people_client

    client = people_client()
    if client is None:
        return None
    try:
        org_id = client.organization_id(tenant_id)
    except KeycloakNotFound:
        return [], {}, [], []
    return (client.members(org_id), client.roles_by_member(org_id), client.removed_members(org_id),
            client.invitations(org_id))


def add_current_roles(listing: PeopleList) -> None:
    """Replace last-sign-in roles with the identity provider's and add members who have not signed in.

    Leaves the listing as it is, with ``roles_current`` false, when the
    people service account is not configured or the identity provider
    cannot be read.
    """
    from ....core.security.keycloak_organizations import KeycloakPeopleError, people_client
    from ....core.security.platform_roles import PLATFORM_ADMIN_ROLE, TENANT_ADMIN_ROLE

    listing.can_change_roles = people_client() is not None
    try:
        current = _current(listing.tenant_id)
    except KeycloakPeopleError as exc:
        logger.warning("people_current_roles_unavailable", tenant_id=listing.tenant_id, error=str(exc),
                       status=exc.status)
        return
    if current is None:
        return
    members, held, removed, invited = current
    listing.invitations = invitation_views(listing.tenant_id, invited)
    gone = set(removed)
    by_id = {m.id: m for m in members}
    for person in listing.people:
        # The platform role is a realm role, not a group of the organization: keep what the sign-in carried.
        platform = [r for r in person.roles if r == PLATFORM_ADMIN_ROLE]
        person.member = person.principal_id in by_id
        person.removed = person.principal_id in gone
        person.roles = sorted(set(held.get(person.principal_id, [])) | set(platform))
        person.admin = TENANT_ADMIN_ROLE in person.roles
    listed = {p.principal_id for p in listing.people}
    listing.people += [
        Person(principal_id=m.id, display_name=m.display_name, email=m.email, roles=held.get(m.id, []),
               admin=TENANT_ADMIN_ROLE in held.get(m.id, []), signed_in=False, removed=m.id in gone)
        for m in sorted(members, key=lambda m: (m.display_name.lower(), m.email.lower(), m.id)) if m.id not in listed
    ]
    listing.roles_current = True


def grantable_role(role: str) -> str:
    """``role`` when an organization's admin may give it, else HTTP 400 saying why."""
    from ....core.security.platform_roles import role_problem

    problem = role_problem(role)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    return (role or "").strip()


_Change = TypeVar("_Change", bound=Callable[..., Any])


def _the_organizations_work(change: _Change) -> _Change:
    """Run a change to ``tenant_id``'s people as that organization's work, so its sleeping Valkey wakes for it.

    A request wakes its caller's organization only. A platform admin
    changing another organization's people, or creating a tenant with its
    first admin, acts on one that may be asleep, and the change's Audit row
    is written to that organization's own record first: without this the
    row cannot be written and the change is refused.
    """
    @functools.wraps(change)
    def run(principal: Principal, tenant_id: str, *args: Any, **kwargs: Any) -> Any:
        from ....core.distributed.tenant_valkey_sleep import waking

        with waking(tenant_id):
            return change(principal, tenant_id, *args, **kwargs)

    return run  # type: ignore[return-value]


def _record_role_change(principal: Principal, *, tenant_id: str, person_id: str, role: str, give: bool) -> None:
    """The change's Audit row, written strictly before the identity provider is changed."""
    from ....core.audit.events import record_api_action

    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": ROLE_GRANTED if give else ROLE_REVOKED,
        "tenant_id": tenant_id, "principal_id": principal.id,
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "subject_id": person_id, "item_ref": f"role:{role}",
        "detail": f"{'gave' if give else 'took'} role {role}",
    }, strict=True)


@_the_organizations_work
def change_role(principal: Principal, tenant_id: str, person_id: str, role: str, *, give: bool,
                platform_admin: bool) -> PersonRoles:
    """Give or take ``role`` for a member of ``tenant_id``; the Audit row first, then the identity provider."""
    from ....core.distributed.tenant_keys import is_platform_tenant_id
    from ....core.security.keycloak_organizations import (
        KeycloakNotFound, KeycloakNotMember, KeycloakPeopleError, people_client,
    )
    from ....core.security.platform_roles import TENANT_ADMIN_ROLE

    role = grantable_role(role)
    if is_platform_tenant_id(tenant_id):
        raise HTTPException(status_code=400, detail=f"'{tenant_id}' holds the platform's own state and has no people")
    client = people_client()
    if client is None:
        raise HTTPException(status_code=503, detail="People management is not configured on this stack; roles are "
                                                    "changed in the identity provider")
    try:
        org_id = client.organization_id(tenant_id)
        roles = client.member(org_id, person_id).roles
        if give and client.is_removed(org_id, person_id):
            raise HTTPException(status_code=409, detail=f"They were removed from '{tenant_id}'; restore them first")
        held = role in roles
        if held == give:
            return PersonRoles(tenant_id=tenant_id, principal_id=person_id, roles=roles,
                               admin=TENANT_ADMIN_ROLE in roles, changed=False)
        if not give and role == TENANT_ADMIN_ROLE and not platform_admin \
                and client.role_holders(org_id, TENANT_ADMIN_ROLE) == [person_id]:
            raise HTTPException(status_code=409, detail=f"They are the only admin of '{tenant_id}'; make someone "
                                                        f"else an admin first")
        try:
            _record_role_change(principal, tenant_id=tenant_id, person_id=person_id, role=role, give=give)
        except Exception as exc:
            logger.error("people_role_change_unrecorded", tenant_id=tenant_id, person_id=person_id, role=role,
                         give=give, error=str(exc), error_type=type(exc).__name__, exc_info=True)
            raise HTTPException(status_code=503,
                                detail="The Audit record cannot be written; nothing was changed") from exc
        if give:
            client.give_role(org_id, person_id, role)
        else:
            client.take_role(org_id, person_id, role)
        roles = client.member_roles(org_id, person_id)
    except KeycloakNotMember as exc:
        raise HTTPException(status_code=404, detail=f"No member '{person_id}' in '{tenant_id}'") from exc
    except KeycloakNotFound as exc:
        raise HTTPException(status_code=404,
                            detail=f"'{tenant_id}' has no organization in the identity provider") from exc
    except KeycloakPeopleError as exc:
        logger.error("people_role_change_failed", tenant_id=tenant_id, person_id=person_id, role=role, give=give,
                     status=exc.status, error=str(exc), exc_info=True)
        raise HTTPException(status_code=502, detail=f"The identity provider did not make the change: {exc}") from exc
    logger.info("people_role_changed", tenant_id=tenant_id, person_id=person_id, role=role, give=give,
                by=principal.id)
    return PersonRoles(tenant_id=tenant_id, principal_id=person_id, roles=roles, admin=TENANT_ADMIN_ROLE in roles)


_INVITE_ERRORS: Dict[int | str, Dict[str, str]] = {
    400: {"description": "Not an email address, or the organization has no people"},
    403: {"description": "Not the organization's admin"},
    404: {"description": "No such invitation, or the organization has no organization in the identity provider"},
    409: {"description": "They are already a member of the organization"},
    502: {"description": "The identity provider refused or could not be reached"},
    503: {"description": "People management or the identity provider's mail is not configured, or the Audit row "
                         "could not be written; nothing was sent"},
}


def _timestamp(seconds: Optional[float]) -> Optional[datetime]:
    return datetime.fromtimestamp(seconds, tz=timezone.utc) if seconds else None


def invitation_view(invitation: Any, roles: Any = ()) -> InvitationView:
    """An identity-provider invitation as the API shows it, with the roles kept for it."""
    return InvitationView(id=invitation.id, email=invitation.email, display_name=invitation.display_name,
                          status=invitation.status, roles=list(roles), sent_at=_timestamp(invitation.sent_at),
                          expires_at=_timestamp(invitation.expires_at))


def invitation_views(tenant_id: str, invitations: List[Any]) -> List[InvitationView]:
    """The invitations with the roles each person is to be given; without roles when the record cannot be read."""
    from ....core.security.people_invitations import get_invitation_record

    if not invitations:
        return []
    try:
        kept = {row.email: row.roles for row in get_invitation_record().pending(tenant_id)}
    except Exception as exc:
        logger.warning("people_invited_roles_unreadable", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__)
        kept = {}
    return [invitation_view(i, kept.get(i.email.lower(), ())) for i in invitations]


def _invitations_client(tenant_id: str) -> Tuple[Any, str]:
    """(people client, organization id) for an invitation call, or the HTTP error that says why not."""
    from ....core.distributed.tenant_keys import is_platform_tenant_id
    from ....core.security.keycloak_organizations import KeycloakNotFound, people_client

    if is_platform_tenant_id(tenant_id):
        raise HTTPException(status_code=400, detail=f"'{tenant_id}' holds the platform's own state and has no people")
    client = people_client()
    if client is None:
        raise HTTPException(status_code=503, detail="People management is not configured on this stack; people are "
                                                    "added in the identity provider")
    try:
        return client, client.organization_id(tenant_id)
    except KeycloakNotFound as exc:
        raise HTTPException(status_code=404,
                            detail=f"'{tenant_id}' has no organization in the identity provider") from exc


def _record_invitation(principal: Principal, *, tenant_id: str, command_type: str, item_ref: str, detail: str) -> None:
    """An invitation's Audit row, written strictly before the identity provider is asked."""
    from ....core.audit.events import record_api_action

    try:
        record_api_action({
            "command_id": str(uuid.uuid4()), "command_type": command_type, "tenant_id": tenant_id,
            "principal_id": principal.id, "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            "item_ref": item_ref, "detail": detail,
        }, strict=True)
    except Exception as exc:
        logger.error("people_invitation_unrecorded", tenant_id=tenant_id, command_type=command_type,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The Audit record cannot be written; nothing was changed") from exc


def _identity_provider_error(exc: Exception, tenant_id: str) -> HTTPException:
    """The HTTP error for an identity-provider failure on an invitation call."""
    from ....core.security.keycloak_organizations import KeycloakMailUnavailable, KeycloakNotFound

    if isinstance(exc, KeycloakMailUnavailable):
        return HTTPException(status_code=503, detail="The identity provider could not send the invitation; its "
                                                     "mail is not set up or not working")
    if isinstance(exc, KeycloakNotFound):
        return HTTPException(status_code=404, detail="No such invitation; it was accepted or cancelled")
    logger.error("people_invitation_failed", tenant_id=tenant_id, error=str(exc), exc_info=True)
    return HTTPException(status_code=502, detail=f"The identity provider did not make the change: {exc}")


@_the_organizations_work
def invite_person(principal: Principal, tenant_id: str, request: InvitationRequest) -> InvitationSent:
    """Mail an invitation to join ``tenant_id``; the Audit row first."""
    from ....core.config import get_config
    from ....core.security.keycloak_organizations import KeycloakAlreadyMember, KeycloakPeopleError

    from ....core.security.people_invitations import InvitedRoles, get_invitation_record

    email = request.email.strip()
    if not EMAIL.fullmatch(email):
        raise HTTPException(status_code=400, detail=f"'{email}' is not an email address")
    roles = sorted({grantable_role(role) for role in request.roles})
    client, org_id = _invitations_client(tenant_id)
    landing = (getattr(get_config(), "keycloak_landing_client_id", None) or "").strip() or None
    try:
        account = client.account_id(email)
        if account and account in {m.id for m in client.members(org_id)}:
            raise KeycloakAlreadyMember(email, status=409)
        _record_invitation(principal, tenant_id=tenant_id, command_type=PERSON_INVITED,
                           item_ref=f"email:{email.lower()}",
                           detail="invited to the organization"
                                  + (f" with roles {', '.join(roles)}" if roles else ""))
        # The roles are kept before the invitation goes out, so someone who accepts at once still gets them;
        # an invitation with none clears what an earlier one asked for.
        record = get_invitation_record()
        if roles:
            record.put(InvitedRoles(tenant_id=tenant_id, email=email.lower(), roles=tuple(roles),
                                    invited_by=principal.id, invited_at=datetime.now(timezone.utc)))
        else:
            record.remove(tenant_id, email)
        try:
            existing = client.invite(org_id, email, first_name=request.first_name.strip(),
                                     last_name=request.last_name.strip(), landing_client_id=landing)
        except Exception:
            if roles:
                record.remove(tenant_id, email)  # nothing was sent: no one is to be given these roles
            raise
    except KeycloakAlreadyMember as exc:
        removed = bool(account) and account in set(client.removed_members(org_id))
        raise HTTPException(
            status_code=409,
            detail=(f"{email} was removed from '{tenant_id}'; restore them instead" if removed
                    else f"{email} is already a member of '{tenant_id}'"),
        ) from exc
    except KeycloakPeopleError as exc:
        raise _identity_provider_error(exc, tenant_id) from exc
    logger.info("people_person_invited", tenant_id=tenant_id, by=principal.id, existing_account=existing)
    return InvitationSent(tenant_id=tenant_id, email=email, existing_account=existing, roles=roles)


def list_invitations(tenant_id: str) -> InvitationList:
    """The organization's invitations that have not been accepted."""
    from ....core.security.keycloak_organizations import KeycloakPeopleError

    client, org_id = _invitations_client(tenant_id)
    try:
        return InvitationList(tenant_id=tenant_id, invitations=invitation_views(tenant_id, client.invitations(org_id)))
    except KeycloakPeopleError as exc:
        raise _identity_provider_error(exc, tenant_id) from exc


@_the_organizations_work
def act_on_invitation(principal: Principal, tenant_id: str, invitation_id: str, *, cancel: bool) -> InvitationAction:
    """Mail an invitation again, or cancel it (recorded)."""
    from ....core.security.keycloak_organizations import KeycloakPeopleError
    from ....core.security.people_invitations import get_invitation_record

    client, org_id = _invitations_client(tenant_id)
    try:
        if cancel:
            known = {i.id: i for i in client.invitations(org_id)}
            if invitation_id not in known:
                raise HTTPException(status_code=404, detail="No such invitation; it was accepted or cancelled")
            _record_invitation(principal, tenant_id=tenant_id, command_type=INVITATION_CANCELLED,
                               item_ref=f"email:{known[invitation_id].email.lower()}", detail="invitation cancelled")
            client.cancel_invitation(org_id, invitation_id)
            get_invitation_record().remove(tenant_id, known[invitation_id].email)
        else:
            client.resend_invitation(org_id, invitation_id)
    except KeycloakPeopleError as exc:
        raise _identity_provider_error(exc, tenant_id) from exc
    return InvitationAction(tenant_id=tenant_id, invitation_id=invitation_id,
                            action="cancelled" if cancel else "resent")


_REMOVE_ERRORS: Dict[int | str, Dict[str, str]] = {
    400: {"description": "The organization has no people"},
    403: {"description": "Not the organization's admin"},
    404: {"description": "The person is not a member of the organization, or it has no organization in the identity provider"},
    409: {"description": "The organization's last admin cannot be removed"},
    502: {"description": "The identity provider refused or could not be reached"},
    503: {"description": "People management is not configured, or the Audit row could not be written; nothing changed"},
}


def _record_person_change(principal: Principal, *, tenant_id: str, person_id: str, command_type: str,
                          detail: str) -> None:
    """A removal's or a restore's Audit row, written strictly before anything is changed."""
    from ....core.audit.events import record_api_action

    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": command_type, "tenant_id": tenant_id,
        "principal_id": principal.id, "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "subject_id": person_id, "item_ref": f"person:{person_id}", "detail": detail,
    }, strict=True)


def _clean_up(tenant_id: str, person_id: str) -> Tuple[int, int, List[str]]:
    """Close the person's duties and revoke their devices: (duties closed, devices revoked, steps that failed)."""
    from ....core.devices.registry import DeviceRegistry
    from ....core.privacy.grants import GrantKind, get_grant_record

    now = datetime.now(timezone.utc)
    incomplete: List[str] = []
    duties = devices = 0
    try:
        record = get_grant_record()
        for kind in (GrantKind.APPROVER, GrantKind.REVIEWER):
            for grant in record.list_kind(tenant_id, kind, ended_since=now):
                if grant.holder_id == person_id and grant.active(now) and record.end(tenant_id, grant.grant_id, now):
                    duties += 1
    except Exception as exc:
        logger.error("people_removal_duties_not_closed", tenant_id=tenant_id, person_id=person_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        incomplete.append("duties")
    try:
        registry = DeviceRegistry()
        for device in registry.list_devices(tenant_id, person_id):
            if registry.revoke(tenant_id, person_id, device.device_id):
                devices += 1
    except Exception as exc:
        logger.error("people_removal_devices_not_revoked", tenant_id=tenant_id, person_id=person_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        incomplete.append("devices")
    return duties, devices, incomplete


@_the_organizations_work
def remove_person(principal: Principal, tenant_id: str, person_id: str, *, platform_admin: bool) -> PersonRemoval:
    """Remove a member from ``tenant_id``: the Audit row, the cut-off, the identity provider's mark, the clean-up."""
    from ....core.distributed.tenant_keys import is_platform_tenant_id
    from ....core.security.keycloak_organizations import (
        KeycloakNotFound, KeycloakNotMember, KeycloakPeopleError, people_client,
    )
    from ....core.records.postgres import RecordError
    from ....core.security.platform_roles import TENANT_ADMIN_ROLE
    from ....core.security.principal_cutoffs import disable_person

    if is_platform_tenant_id(tenant_id):
        raise HTTPException(status_code=400, detail=f"'{tenant_id}' holds the platform's own state and has no people")
    client = people_client()
    if client is None:
        raise HTTPException(status_code=503, detail="People management is not configured on this stack; people are "
                                                    "removed in the identity provider")
    try:
        org_id = client.organization_id(tenant_id)
        roles = client.member(org_id, person_id).roles
        already = client.is_removed(org_id, person_id)
        if not already and not platform_admin and client.role_holders(org_id, TENANT_ADMIN_ROLE) == [person_id]:
            raise HTTPException(status_code=409, detail=f"They are the only admin of '{tenant_id}'; make someone "
                                                        f"else an admin first")
        if not already:
            try:
                _record_person_change(principal, tenant_id=tenant_id, person_id=person_id,
                                      command_type=PERSON_REMOVED, detail="removed from the organization")
            except Exception as exc:
                logger.error("people_removal_unrecorded", tenant_id=tenant_id, person_id=person_id, error=str(exc),
                             error_type=type(exc).__name__, exc_info=True)
                raise HTTPException(status_code=503,
                                    detail="The Audit record cannot be written; nothing was changed") from exc
        # The cut-off first: from here no command, scheduled fire or credential resolve runs for them,
        # and the API refuses the tokens they hold.
        disable_person(tenant_id, person_id, actor=str(principal.id))
        taken = client.mark_removed(org_id, person_id)
    except KeycloakNotMember as exc:
        raise HTTPException(status_code=404, detail=f"No member '{person_id}' in '{tenant_id}'") from exc
    except KeycloakNotFound as exc:
        raise HTTPException(status_code=404,
                            detail=f"'{tenant_id}' has no organization in the identity provider") from exc
    except KeycloakPeopleError as exc:
        logger.error("people_removal_failed", tenant_id=tenant_id, person_id=person_id, status=exc.status,
                     error=str(exc), exc_info=True)
        raise HTTPException(status_code=502, detail=f"The identity provider did not make the change: {exc}") from exc
    except RecordError as exc:
        logger.error("people_removal_unrecorded_cut_off", tenant_id=tenant_id, person_id=person_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The removal could not be recorded; send it again. Their "
                                                    "commands have stopped") from exc
    duties, devices, incomplete = _clean_up(tenant_id, person_id)
    logger.info("people_person_removed", tenant_id=tenant_id, person_id=person_id, by=principal.id,
                roles_taken=taken or roles, duties_closed=duties, devices_revoked=devices, incomplete=incomplete)
    return PersonRemoval(tenant_id=tenant_id, principal_id=person_id, removed=True, changed=not already,
                         roles_taken=taken if not already else [], duties_closed=duties, devices_revoked=devices,
                         incomplete=incomplete)


@_the_organizations_work
def restore_person(principal: Principal, tenant_id: str, person_id: str) -> PersonRemoval:
    """Undo a removal: enable the person again and take the identity provider's mark off."""
    from ....core.security.keycloak_organizations import KeycloakNotFound, KeycloakPeopleError, people_client
    from ....core.records.postgres import RecordError
    from ....core.security.principal_cutoffs import enable_person
    from ....core.security.user_grant_revocations import disabled_principals

    client = people_client()
    if client is None:
        raise HTTPException(status_code=503, detail="People management is not configured on this stack")
    try:
        org_id = client.organization_id(tenant_id)
        marked = person_id in client.removed_members(org_id)
        disabled = person_id in disabled_principals(tenant_id)
        if not marked and not disabled:
            return PersonRemoval(tenant_id=tenant_id, principal_id=person_id, removed=False, changed=False)
        try:
            _record_person_change(principal, tenant_id=tenant_id, person_id=person_id,
                                  command_type=PERSON_RESTORED, detail="removal undone")
        except Exception as exc:
            logger.error("people_restore_unrecorded", tenant_id=tenant_id, person_id=person_id, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
            raise HTTPException(status_code=503,
                                detail="The Audit record cannot be written; nothing was changed") from exc
        still_member = client.restore(org_id, person_id)
        enable_person(tenant_id, person_id, actor=str(principal.id))
    except KeycloakNotFound as exc:
        raise HTTPException(status_code=404,
                            detail=f"'{tenant_id}' has no organization in the identity provider") from exc
    except KeycloakPeopleError as exc:
        logger.error("people_restore_failed", tenant_id=tenant_id, person_id=person_id, status=exc.status,
                     error=str(exc), exc_info=True)
        raise HTTPException(status_code=502, detail=f"The identity provider did not make the change: {exc}") from exc
    except RecordError as exc:
        logger.error("people_restore_unrecorded_cut_off", tenant_id=tenant_id, person_id=person_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The restore could not be recorded; send it again") from exc
    logger.info("people_person_restored", tenant_id=tenant_id, person_id=person_id, by=principal.id,
                still_member=still_member)
    return PersonRemoval(tenant_id=tenant_id, principal_id=person_id, removed=False, changed=True,
                         incomplete=[] if still_member else ["membership"])


@router.get("", response_model=PeopleList, summary="List the organization's people",
            responses={200: {"description": "The people"}, **_ERRORS})
async def list_people(scope: ManageAppScope = Depends(get_manage_app_scope),
                      principal: Principal = Depends(get_authenticated_principal)) -> PeopleList:
    """Everyone who has signed in to the organization, with their roles, last sign-in and duties."""
    from ....core.security.principal_directory import MAX_PEOPLE

    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    try:
        entries, grants = await asyncio.to_thread(_read, tenant_id)
    except Exception as exc:
        logger.error("people_read_failed", tenant_id=tenant_id, error=str(exc), error_type=type(exc).__name__,
                     exc_info=True)
        raise HTTPException(status_code=503, detail="The organization's people could not be read") from exc
    listing = people_list(tenant_id, entries, grants, limit=MAX_PEOPLE)
    await asyncio.to_thread(add_current_roles, listing)
    assigners = {d.assigned_by for p in listing.people for d in p.duties if d.assigned_by}
    listing.principals = await resolve_principals([tenant_id], assigners)
    return listing


@router.get("/services", response_model=PeopleServices, summary="List each person's connected services",
            responses={200: {"description": "Each person's services and their state"},
                       403: {"description": "Not the organization's admin"},
                       503: {"description": "The organization's credentials could not be read"}})
async def list_people_services(scope: ManageAppScope = Depends(get_manage_app_scope),
                               principal: Principal = Depends(get_authenticated_principal)) -> PeopleServices:
    """
    For each person of the organization, the services they have connected in their Lockbox, each with its
    state: connected, or needs reconnect. Never a value, a token's last characters, the account a person
    signed in as or an expiry; nothing here connects, allows or removes an entry. Also the services the
    organization's installed servers and bundles ask people to connect.
    """
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    try:
        return await asyncio.to_thread(people_services, tenant_id)
    except Exception as exc:
        logger.error("people_services_read_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The organization's credentials could not be read") from exc


@router.put("/{principal_id}/roles/{role}", response_model=PersonRoles, summary="Give a person a role",
            responses={200: {"description": "Their roles now"}, **_ROLE_ERRORS})
async def give_role(principal_id: str, role: str, scope: ManageAppScope = Depends(get_manage_app_scope),
                    principal: Principal = Depends(get_authenticated_principal)) -> PersonRoles:
    """Give a member of the organization a role: tenant-admin, or any name its agents and tools check."""
    from ..shared.auth import is_platform_admin

    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(change_role, principal, tenant_id, principal_id, role, give=True,
                                   platform_admin=is_platform_admin(principal))


@router.delete("/{principal_id}/roles/{role}", response_model=PersonRoles, summary="Take a role from a person",
               responses={200: {"description": "Their roles now"}, **_ROLE_ERRORS})
async def take_role(principal_id: str, role: str, scope: ManageAppScope = Depends(get_manage_app_scope),
                    principal: Principal = Depends(get_authenticated_principal)) -> PersonRoles:
    """Take a role from a member of the organization. Its last admin keeps tenant-admin."""
    from ..shared.auth import is_platform_admin

    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(change_role, principal, tenant_id, principal_id, role, give=False,
                                   platform_admin=is_platform_admin(principal))


@router.delete("/{principal_id}", response_model=PersonRemoval, summary="Remove a person from the organization",
               responses={200: {"description": "What the removal did"}, **_REMOVE_ERRORS})
async def remove(principal_id: str, scope: ManageAppScope = Depends(get_manage_app_scope),
                 principal: Principal = Depends(get_authenticated_principal)) -> PersonRemoval:
    """Remove a member: their work here stops at once, their roles, duties and devices go, their data stays."""
    from ..shared.auth import is_platform_admin

    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(remove_person, principal, tenant_id, principal_id,
                                   platform_admin=is_platform_admin(principal))


@router.post("/{principal_id}/restore", response_model=PersonRemoval, summary="Undo a person's removal",
             responses={200: {"description": "They can work in the organization again"}, **_REMOVE_ERRORS})
async def restore(principal_id: str, scope: ManageAppScope = Depends(get_manage_app_scope),
                  principal: Principal = Depends(get_authenticated_principal)) -> PersonRemoval:
    """Undo a removal. Roles, duties and devices are not given back."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(restore_person, principal, tenant_id, principal_id)


@router.post("/invitations", response_model=InvitationSent, status_code=201, summary="Invite a person",
             responses={201: {"description": "The invitation was mailed"}, **_INVITE_ERRORS})
async def invite(request: InvitationRequest, scope: ManageAppScope = Depends(get_manage_app_scope),
                 principal: Principal = Depends(get_authenticated_principal)) -> InvitationSent:
    """Mail a person a link to join the organization. They join with no role; give roles once they accept."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(invite_person, principal, tenant_id, request)


@router.get("/invitations", response_model=InvitationList, summary="List invitations not yet accepted",
            responses={200: {"description": "The invitations"}, **_INVITE_ERRORS})
async def invitations(scope: ManageAppScope = Depends(get_manage_app_scope),
                      principal: Principal = Depends(get_authenticated_principal)) -> InvitationList:
    """The organization's invitations that have not been accepted, newest first."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(list_invitations, tenant_id)


@router.post("/invitations/{invitation_id}/resend", response_model=InvitationAction,
             summary="Mail an invitation again", responses={200: {"description": "Mailed again"}, **_INVITE_ERRORS})
async def resend_invitation(invitation_id: str, scope: ManageAppScope = Depends(get_manage_app_scope),
                            principal: Principal = Depends(get_authenticated_principal)) -> InvitationAction:
    """Mail an invitation that has not been accepted again."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(act_on_invitation, principal, tenant_id, invitation_id, cancel=False)


@router.delete("/invitations/{invitation_id}", response_model=InvitationAction, summary="Cancel an invitation",
               responses={200: {"description": "Cancelled; its link no longer works"}, **_INVITE_ERRORS})
async def cancel_invitation(invitation_id: str, scope: ManageAppScope = Depends(get_manage_app_scope),
                            principal: Principal = Depends(get_authenticated_principal)) -> InvitationAction:
    """Cancel an invitation that has not been accepted; its link stops working."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(act_on_invitation, principal, tenant_id, invitation_id, cancel=True)
