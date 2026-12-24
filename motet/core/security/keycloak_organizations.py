"""
Motet - Keycloak Organizations Client

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    The one place Motet calls Keycloak's Admin REST API about an
    organization's people: who its members are, which roles each holds, and
    giving or taking a role. Everything else in Motet (the People API, the
    CLI, Manage) goes through this module, so the identity provider stays
    behind one seam.

    A person holds role ``R`` in organization ``O`` through ``O``'s own
    group ``roles/R``. Keycloak keeps an organization's groups to its
    members, so a role cannot be given to someone outside the organization.

    Removing a person takes them out of every role group and puts them in
    the organization's ``removed`` group, which this client's narrow
    credential allows. They stay a member of the organization in the
    identity provider: Motet refuses a membership marked removed, the group
    is the list of who was removed, and ``restore`` takes the mark off.
    Ending the membership itself needs the right to manage users, which
    the API's account does not have. The platform workers hold a second
    account that does (``platform_client``), for their people sweep
    (``motet.core.security.people_sweep``): it makes invited members
    unmanaged and, where a stack asks for it, ends removed memberships, and
    for a schedule's fire, which reads its owner's current roles
    (``member``, ``realm_roles``).

    People join by invitation. Keycloak mails a single-use link: someone
    with no account registers through it and sets their own password,
    someone who has one confirms. Motet never creates a user. Invitations
    need mail configured on the realm.

    The client signs in as a service account (``MOTET_KEYCLOAK_PEOPLE_CLIENT_ID``,
    default ``motet-people``, with ``MOTET_KEYCLOAK_PEOPLE_CLIENT_SECRET``)
    that holds ``manage-organizations`` and a fine-grained permission to
    see users and change their group membership. It cannot create, edit or
    delete a user or reset a password. Only the API process is given the
    secret; without one, ``people_client()`` returns None and callers answer
    that people management is not configured.

Dependencies:
    - httpx: the Admin REST API and the token endpoint
    - motet.core.config: ``get_config`` (JWKS URL and issuer name the server and realm)
    - motet.core.workers.concurrency_primitives: ``WorkerLock`` around the cached token and ids
    - motet.core.distributed.alarms: the alarm a truncated organization listing raises

Usage:
    from motet.core.security.keycloak_organizations import people_client

    client = people_client()
    if client is not None:
        org_id = client.organization_id("acme")
        client.give_role(org_id, person_id, "approver")
        client.member_roles(org_id, person_id)   # ["approver"]
        client.realm_roles(person_id)             # ["default-roles-motet", "motet-admin"]
        client.invite(org_id, "ada@acme.example", landing_client_id="motet-ai-stack")
        client.invitations(org_id)               # [Invitation(email="ada@acme.example", status="PENDING", ...)]
        client.ensure_organization("newco")       # (its id, True): a new tenant's organization

Notes:
    - Calls are synchronous; API routes run them with ``asyncio.to_thread``.
    - ``KeycloakPeopleError`` carries Keycloak's status and message; a
      member or organization Keycloak does not know is ``KeycloakNotFound``,
      a role for a non-member ``KeycloakNotMember``.
    - ``organizations`` reads at most ``MAX_ORGANIZATIONS``; with more in the
      realm it raises the ``people_sweep_truncated`` alarm and the rest go
      unswept.
    - The access token is cached until shortly before it expires, and an
      organization's id for the life of the process. No lock is held across
      a network call.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx
import structlog

from motet.core.config import get_config
from motet.core.security.platform_roles import REMOVED_GROUP, ROLE_GROUPS_PARENT
from motet.core.workers.concurrency_primitives import WorkerLock

logger = structlog.get_logger(__name__)

REQUEST_TIMEOUT_SECONDS = 15.0
TOKEN_EXPIRY_MARGIN_SECONDS = 30.0
PAGE_SIZE = 200
MAX_MEMBERS = 5000
# The most organizations the platform's sweep lists; past it the rest are skipped, loudly.
MAX_ORGANIZATIONS = 10000


class KeycloakPeopleError(RuntimeError):
    """Keycloak refused or failed a people call."""

    def __init__(self, message: str, *, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class KeycloakNotFound(KeycloakPeopleError):
    """Keycloak has no such organization, member or group."""


class KeycloakNotMember(KeycloakPeopleError):
    """The person is not a member of the organization."""


@dataclass(frozen=True)
class OrganizationMember:
    """One member of a Keycloak organization."""

    id: str
    email: str = ""
    display_name: str = ""
    enabled: bool = True
    managed: bool = False
    roles: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class Invitation:
    """One invitation to a Keycloak organization that has not been accepted."""

    id: str
    email: str
    display_name: str = ""
    status: str = "PENDING"            # PENDING or EXPIRED
    sent_at: Optional[float] = None    # epoch seconds
    expires_at: Optional[float] = None


class KeycloakAlreadyMember(KeycloakPeopleError):
    """The person invited is already a member of the organization."""


class KeycloakMailUnavailable(KeycloakPeopleError):
    """Keycloak could not send the invitation: the realm has no working mail settings."""


def _invitation(raw: Dict[str, Any]) -> Invitation:
    name = " ".join(part for part in (str(raw.get("firstName") or "").strip(), str(raw.get("lastName") or "").strip()) if part)

    def seconds(value: Any) -> Optional[float]:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number / 1000.0 if number > 1e11 else number  # Keycloak sends seconds; tolerate milliseconds

    return Invitation(id=str(raw.get("id") or ""), email=str(raw.get("email") or ""), display_name=name,
                      status=str(raw.get("status") or "PENDING").upper(), sent_at=seconds(raw.get("sentDate")),
                      expires_at=seconds(raw.get("expiresAt")))


def _member(raw: Dict[str, Any]) -> OrganizationMember:
    name = " ".join(part for part in (str(raw.get("firstName") or "").strip(), str(raw.get("lastName") or "").strip()) if part)
    return OrganizationMember(
        id=str(raw.get("id") or ""), email=str(raw.get("email") or ""), display_name=name,
        enabled=bool(raw.get("enabled", True)), managed=str(raw.get("membershipType") or "").upper() == "MANAGED",
    )


def role_from_group_path(path: Any) -> Optional[str]:
    """``/roles/approver`` gives ``approver``; any other organization group path gives None."""
    parts = [part for part in str(path or "").split("/") if part]
    return parts[1] if len(parts) == 2 and parts[0] == ROLE_GROUPS_PARENT else None


class KeycloakOrganizations:
    """Members and role groups of Keycloak organizations, as the people service account."""

    def __init__(self, *, base_url: str, realm: str, client_id: str, client_secret: str,
                 transport: Optional[httpx.BaseTransport] = None) -> None:
        self._base = base_url.rstrip("/")
        self._realm = realm
        self._client_id = client_id
        self._client_secret = client_secret
        self._http = httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS, transport=transport)
        self._lock = WorkerLock()
        self._token: Optional[str] = None
        self._token_expires_at = 0.0
        self._organization_ids: Dict[str, str] = {}

    # --- transport -------------------------------------------------------

    def _access_token(self) -> str:
        with self._lock:
            if self._token and time.monotonic() < self._token_expires_at:
                return self._token
        try:
            response = self._http.post(
                f"{self._base}/realms/{quote(self._realm, safe='')}/protocol/openid-connect/token",
                data={"grant_type": "client_credentials", "client_id": self._client_id,
                      "client_secret": self._client_secret},
            )
        except httpx.HTTPError as exc:
            logger.error("keycloak_people_token_failed", error=str(exc), error_type=type(exc).__name__, exc_info=True)
            raise KeycloakPeopleError(f"The identity provider could not be reached: {exc}") from exc
        if response.status_code != 200:
            logger.error("keycloak_people_token_refused", status=response.status_code, client_id=self._client_id)
            raise KeycloakPeopleError("The identity provider refused Motet's people service account",
                                      status=response.status_code)
        body = response.json()
        token = str(body["access_token"])
        with self._lock:
            self._token = token
            self._token_expires_at = time.monotonic() + max(
                0.0, float(body.get("expires_in") or 0) - TOKEN_EXPIRY_MARGIN_SECONDS)
        return token

    def _forget_token(self) -> None:
        with self._lock:
            self._token = None
            self._token_expires_at = 0.0

    def _request(self, method: str, path: str, *, params: Optional[Dict[str, Any]] = None,
                 json: Any = None, retried: bool = False) -> httpx.Response:
        url = f"{self._base}/admin/realms/{quote(self._realm, safe='')}{path}"
        try:
            response = self._http.request(
                method, url, params=params, json=json, headers={"Authorization": f"Bearer {self._access_token()}"},
            )
        except httpx.HTTPError as exc:
            logger.error("keycloak_people_request_failed", method=method, path=path, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
            raise KeycloakPeopleError(f"The identity provider could not be reached: {exc}") from exc
        if response.status_code == 401 and not retried:
            self._forget_token()
            return self._request(method, path, params=params, json=json, retried=True)
        if response.status_code < 400:
            return response
        message = _error_message(response)
        logger.warning("keycloak_people_request_refused", method=method, path=path, status=response.status_code,
                       message=message)
        if response.status_code == 404:
            raise KeycloakNotFound(message or "Not found in the identity provider", status=404)
        if response.status_code == 400 and "not member" in message.lower():
            raise KeycloakNotMember(message, status=400)
        raise KeycloakPeopleError(message or f"The identity provider answered {response.status_code}",
                                  status=response.status_code)

    def _pages(self, path: str, *, limit: int = MAX_MEMBERS, params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        while len(rows) < limit:
            page = self._request("GET", path, params={**(params or {}), "first": len(rows), "max": PAGE_SIZE}).json()
            if not isinstance(page, list) or not page:
                break
            rows.extend(row for row in page if isinstance(row, dict))
            if len(page) < PAGE_SIZE:
                break
        return rows[:limit]

    # --- organizations ---------------------------------------------------

    def organization_id(self, alias: str) -> str:
        """Keycloak's id for the organization with this alias. ``KeycloakNotFound`` when there is none."""
        with self._lock:
            known = self._organization_ids.get(alias)
        if known:
            return known
        rows = self._request("GET", "/organizations", params={"search": alias, "exact": "true"}).json()
        match = next((row for row in rows if isinstance(row, dict) and row.get("alias") == alias), None) \
            if isinstance(rows, list) else None
        if not match or not match.get("id"):
            raise KeycloakNotFound(f"The identity provider has no organization '{alias}'", status=404)
        with self._lock:
            self._organization_ids[alias] = str(match["id"])
        return str(match["id"])

    def ensure_organization(self, alias: str, description: str = "") -> tuple[str, bool]:
        """The organization with this alias, created when there is none: (its id, whether it was created).

        The alias is the tenant's id, and so is the organization's name:
        Keycloak wants both unique, and a tenant's display name need not be.
        """
        try:
            return self.organization_id(alias), False
        except KeycloakNotFound:
            pass
        body: Dict[str, Any] = {"name": alias, "alias": alias}
        if description:
            body["description"] = description[:255]
        try:
            self._request("POST", "/organizations", json=body)
        except KeycloakPeopleError as exc:
            if exc.status != 409:  # another request created it first
                raise
            return self.organization_id(alias), False
        return self.organization_id(alias), True

    def delete_organization(self, org_id: str) -> None:
        """Delete the organization with its groups and invitations; its members' accounts stay.

        Refused while any member is managed: Keycloak deletes a managed
        member's account with the organization. ``KeycloakPeopleError`` then
        names how many; make them unmanaged first (``make_unmanaged``).
        """
        managed = [m for m in self.members(org_id) if m.managed]
        if managed:
            raise KeycloakPeopleError(
                f"{len(managed)} member(s) are still managed; deleting the organization would delete their accounts",
                status=409)
        self._request("DELETE", f"/organizations/{org_id}")
        with self._lock:
            for alias, known in list(self._organization_ids.items()):
                if known == org_id:
                    del self._organization_ids[alias]

    def members(self, org_id: str, *, limit: int = MAX_MEMBERS) -> List[OrganizationMember]:
        """The organization's members, without their roles."""
        return [_member(row) for row in self._pages(f"/organizations/{org_id}/members", limit=limit) if row.get("id")]

    def member(self, org_id: str, person_id: str) -> OrganizationMember:
        """One member with their roles. ``KeycloakNotMember`` when the person is not in the organization."""
        try:
            raw = self._request("GET", f"/organizations/{org_id}/members/{quote(person_id, safe='')}").json()
        except KeycloakNotFound as exc:
            raise KeycloakNotMember("The person is not a member of the organization", status=404) from exc
        found = _member(raw if isinstance(raw, dict) else {})
        return OrganizationMember(id=found.id or person_id, email=found.email, display_name=found.display_name,
                                  enabled=found.enabled, managed=found.managed,
                                  roles=self.member_roles(org_id, person_id))

    # --- roles -----------------------------------------------------------

    def _child_groups(self, org_id: str, parent_id: Optional[str]) -> List[Dict[str, Any]]:
        path = f"/organizations/{org_id}/groups"
        if parent_id:
            path = f"{path}/{parent_id}/children"
        return self._pages(path, limit=1000)

    def _group_id(self, org_id: str, parent_id: Optional[str], name: str, *, create: bool) -> Optional[str]:
        def find() -> Optional[str]:
            return next((str(g["id"]) for g in self._child_groups(org_id, parent_id)
                         if g.get("name") == name and g.get("id")), None)

        group_id = find()
        if group_id or not create:
            return group_id
        path = f"/organizations/{org_id}/groups"
        if parent_id:
            path = f"{path}/{parent_id}/children"
        try:
            self._request("POST", path, json={"name": name})
        except KeycloakPeopleError as exc:
            if exc.status != 409:  # another request created it first
                raise
        group_id = find()
        if not group_id:
            raise KeycloakPeopleError(f"The identity provider did not create the group '{name}'")
        return group_id

    def _role_group_id(self, org_id: str, role: str, *, create: bool) -> Optional[str]:
        parent_id = self._group_id(org_id, None, ROLE_GROUPS_PARENT, create=create)
        return self._group_id(org_id, parent_id, role, create=create) if parent_id else None

    def member_roles(self, org_id: str, person_id: str) -> List[str]:
        """The roles the member holds in the organization, in name order."""
        groups = self._pages(f"/organizations/{org_id}/members/{quote(person_id, safe='')}/groups", limit=1000,
                             params={"briefRepresentation": "true"})
        return sorted({role for role in (role_from_group_path(g.get("path")) for g in groups) if role})

    def realm_roles(self, person_id: str) -> List[str]:
        """The realm roles the person holds, composite ones included, in name order (``KeycloakNotFound`` for no
        such person). Only ``motet-admin`` grants anything; the rest are Keycloak's own."""
        rows = self._request("GET", f"/users/{quote(person_id, safe='')}/role-mappings/realm/composite").json()
        return sorted({str(r["name"]) for r in rows if isinstance(r, dict) and r.get("name")}) \
            if isinstance(rows, list) else []

    def is_removed(self, org_id: str, person_id: str) -> bool:
        """Whether the member is marked removed."""
        groups = self._pages(f"/organizations/{org_id}/members/{quote(person_id, safe='')}/groups", limit=1000,
                             params={"briefRepresentation": "true"})
        return any([part for part in str(g.get("path") or "").split("/") if part] == [REMOVED_GROUP] for g in groups)

    def roles_by_member(self, org_id: str) -> Dict[str, List[str]]:
        """Every role holder of the organization: person id to roles, in name order."""
        parent_id = self._group_id(org_id, None, ROLE_GROUPS_PARENT, create=False)
        held: Dict[str, List[str]] = {}
        for group in self._child_groups(org_id, parent_id) if parent_id else []:
            role, group_id = str(group.get("name") or ""), group.get("id")
            if not role or not group_id:
                continue
            for row in self._pages(f"/organizations/{org_id}/groups/{group_id}/members"):
                if row.get("id"):
                    held.setdefault(str(row["id"]), []).append(role)
        return {person: sorted(roles) for person, roles in held.items()}

    def role_holders(self, org_id: str, role: str) -> List[str]:
        """The ids of the people who hold ``role`` in the organization."""
        group_id = self._role_group_id(org_id, role, create=False)
        if not group_id:
            return []
        return [str(row["id"]) for row in self._pages(f"/organizations/{org_id}/groups/{group_id}/members")
                if row.get("id")]

    def give_role(self, org_id: str, person_id: str, role: str) -> None:
        """Put the member in the organization's ``roles/<role>`` group. ``KeycloakNotMember`` for anyone else."""
        group_id = self._role_group_id(org_id, role, create=True)
        try:
            self._request("PUT", f"/organizations/{org_id}/groups/{group_id}/members/{quote(person_id, safe='')}")
        except KeycloakNotFound as exc:
            raise KeycloakNotMember("The person is not a member of the organization", status=404) from exc
        except KeycloakPeopleError as exc:
            if exc.status != 409:  # already in the group
                raise

    def take_role(self, org_id: str, person_id: str, role: str) -> None:
        """Take the member out of the organization's ``roles/<role>`` group; nothing to do when they are not in it."""
        group_id = self._role_group_id(org_id, role, create=False)
        if not group_id:
            return
        try:
            self._request("DELETE", f"/organizations/{org_id}/groups/{group_id}/members/{quote(person_id, safe='')}")
        except (KeycloakNotFound, KeycloakNotMember):
            return
        except KeycloakPeopleError as exc:
            if exc.status != 400:  # not in the group
                raise


    def end_every_session(self) -> None:
        """Sign out everyone in the realm: no refresh token given out before this works again."""
        self._request("POST", "/logout-all")
        logger.warning("keycloak_every_session_ended", realm=self._realm)

    # --- invitations -----------------------------------------------------

    def _form(self, path: str, form: Dict[str, str], params: Optional[Dict[str, Any]] = None) -> None:
        """POST a form to the Admin API (the invitation routes take forms, not JSON)."""
        url = f"{self._base}/admin/realms/{quote(self._realm, safe='')}{path}"
        for attempt in (1, 2):
            try:
                response = self._http.post(url, data=form, params=params,
                                           headers={"Authorization": f"Bearer {self._access_token()}"})
            except httpx.HTTPError as exc:
                logger.error("keycloak_people_request_failed", method="POST", path=path, error=str(exc),
                             error_type=type(exc).__name__, exc_info=True)
                raise KeycloakPeopleError(f"The identity provider could not be reached: {exc}") from exc
            if response.status_code == 401 and attempt == 1:
                self._forget_token()
                continue
            break
        if response.status_code < 400:
            return
        message = _error_message(response)
        logger.warning("keycloak_people_request_refused", method="POST", path=path, status=response.status_code,
                       message=message)
        lowered = message.lower()
        if response.status_code == 409 or "already a member" in lowered:
            raise KeycloakAlreadyMember(message or "Already a member", status=response.status_code)
        if response.status_code >= 500 or "email" in lowered and "send" in lowered:
            raise KeycloakMailUnavailable(message or "The identity provider could not send the invitation",
                                          status=response.status_code)
        if response.status_code == 404:
            raise KeycloakNotFound(message or "Not found in the identity provider", status=404)
        raise KeycloakPeopleError(message or f"The identity provider answered {response.status_code}",
                                  status=response.status_code)

    def account_id(self, email: str) -> Optional[str]:
        """The id of the realm's account with exactly this email, or None."""
        rows = self._request("GET", "/users", params={"email": email, "exact": "true", "max": 2}).json()
        match = next((row for row in rows if isinstance(row, dict)
                      and str(row.get("email") or "").lower() == email.lower()), None) if isinstance(rows, list) else None
        return str(match["id"]) if match and match.get("id") else None

    def invite(self, org_id: str, email: str, *, first_name: str = "", last_name: str = "",
               landing_client_id: Optional[str] = None) -> bool:
        """Mail an invitation to join the organization; True when the person already had an account.

        A new person registers through the link; someone with an account
        confirms. After either, the browser lands on ``landing_client_id``'s
        home page, or on Keycloak's account page when the realm has no such
        client. ``KeycloakAlreadyMember`` for a member,
        ``KeycloakMailUnavailable`` when the realm cannot send mail.
        """
        existing = self.account_id(email)
        if existing:
            # Keycloak mails an invitation to someone who is already a member; refuse it here.
            try:
                self._request("GET", f"/organizations/{org_id}/members/{quote(existing, safe='')}")
            except (KeycloakNotFound, KeycloakNotMember):
                pass
            else:
                raise KeycloakAlreadyMember(f"{email} is already a member of the organization", status=409)
            self._form(f"/organizations/{org_id}/members/invite-existing-user", {"id": existing})
            return True
        form = {"email": email}
        if first_name:
            form["firstName"] = first_name
        if last_name:
            form["lastName"] = last_name
        path = f"/organizations/{org_id}/members/invite-user"
        if landing_client_id:
            try:
                self._form(path, form, {"client_id": landing_client_id})
                return False
            except (KeycloakAlreadyMember, KeycloakMailUnavailable):
                raise
            except KeycloakPeopleError as exc:
                # A stack whose landing client was not set up: the person lands on Keycloak's account page.
                logger.warning("keycloak_invitation_landing_unavailable", client_id=landing_client_id,
                               status=exc.status, error=str(exc))
        self._form(path, form)
        return False

    def invitations(self, org_id: str) -> List[Invitation]:
        """The organization's invitations that have not been accepted, newest first."""
        rows = [_invitation(row) for row in self._pages(f"/organizations/{org_id}/invitations", limit=1000)
                if row.get("id")]
        return sorted(rows, key=lambda inv: inv.sent_at or 0.0, reverse=True)

    def resend_invitation(self, org_id: str, invitation_id: str) -> None:
        """Mail the invitation again. ``KeycloakNotFound`` when it is gone (accepted or cancelled)."""
        try:
            self._request("POST", f"/organizations/{org_id}/invitations/{quote(invitation_id, safe='')}/resend")
        except KeycloakPeopleError as exc:
            if exc.status >= 500:
                raise KeycloakMailUnavailable(str(exc), status=exc.status) from exc
            raise

    def cancel_invitation(self, org_id: str, invitation_id: str) -> None:
        """Cancel the invitation; its link stops working. ``KeycloakNotFound`` when it is gone."""
        self._request("DELETE", f"/organizations/{org_id}/invitations/{quote(invitation_id, safe='')}")

    # --- removal ---------------------------------------------------------

    def removed_members(self, org_id: str) -> List[str]:
        """The ids of the members marked removed and not yet dropped by the identity provider."""
        group_id = self._group_id(org_id, None, REMOVED_GROUP, create=False)
        if not group_id:
            return []
        return [str(row["id"]) for row in self._pages(f"/organizations/{org_id}/groups/{group_id}/members")
                if row.get("id")]

    def mark_removed(self, org_id: str, person_id: str) -> List[str]:
        """Take the member out of every role group and put them in ``removed``; the roles they held.

        The mark goes on first, so a failure part way leaves someone marked
        removed with a role still listed, never an unmarked person without
        their roles. ``KeycloakNotMember`` for anyone outside the organization.
        """
        group_id = self._group_id(org_id, None, REMOVED_GROUP, create=True)
        try:
            self._request("PUT", f"/organizations/{org_id}/groups/{group_id}/members/{quote(person_id, safe='')}")
        except KeycloakNotFound as exc:
            raise KeycloakNotMember("The person is not a member of the organization", status=404) from exc
        except KeycloakPeopleError as exc:
            if exc.status != 409:  # already marked
                raise
        held = self.member_roles(org_id, person_id)
        for role in held:
            self.take_role(org_id, person_id, role)
        return held

    def restore(self, org_id: str, person_id: str) -> bool:
        """Take the removed mark off a member; False when they are not a member any more."""
        group_id = self._group_id(org_id, None, REMOVED_GROUP, create=False)
        if not group_id:
            return True
        try:
            self._request("GET", f"/organizations/{org_id}/members/{quote(person_id, safe='')}")
        except (KeycloakNotFound, KeycloakNotMember):
            return False
        try:
            self._request("DELETE", f"/organizations/{org_id}/groups/{group_id}/members/{quote(person_id, safe='')}")
        except (KeycloakNotFound, KeycloakNotMember):
            return True
        except KeycloakPeopleError as exc:
            if exc.status != 400:  # not in the group
                raise
        return True


    # --- the platform's sweep (needs the right to manage users) ----------------

    def organizations(self) -> List[tuple[str, str]]:
        """Every organization of the realm, up to ``MAX_ORGANIZATIONS``: (id, alias), in alias order.

        One more is asked for, so a realm with more is told apart from one
        with exactly that many: it raises the ``people_sweep_truncated``
        alarm, and the organizations past the cap are not returned.
        """
        rows = self._pages("/organizations", limit=MAX_ORGANIZATIONS + 1)
        if len(rows) > MAX_ORGANIZATIONS:
            from motet.core.distributed.alarms import PEOPLE_SWEEP_TRUNCATED, raise_alarm

            raise_alarm(PEOPLE_SWEEP_TRUNCATED, limit=MAX_ORGANIZATIONS,
                        note="organizations past the limit are not swept")
            rows = rows[:MAX_ORGANIZATIONS]
        return sorted((str(row["id"]), str(row.get("alias") or row.get("name") or "")) for row in rows if row.get("id"))

    def make_unmanaged(self, org_id: str, person_id: str) -> None:
        """Make a managed member unmanaged, so ending their membership no longer deletes their account."""
        self._request("PUT", f"/organizations/{org_id}/members/{quote(person_id, safe='')}/membership-type",
                      json="UNMANAGED")

    def end_membership(self, org_id: str, alias: str, person_id: str) -> None:
        """Take a member out of the organization and its realm group ``/orgs/<alias>``; their account stays.

        Never called for a managed member: Keycloak deletes a managed
        member's account with the membership.
        """
        self._request("DELETE", f"/organizations/{org_id}/members/{quote(person_id, safe='')}")
        groups = self._request("GET", f"/users/{quote(person_id, safe='')}/groups",
                               params={"briefRepresentation": "true", "max": 1000}).json()
        for group in groups if isinstance(groups, list) else []:
            if str(group.get("path") or "") == f"/orgs/{alias}" and group.get("id"):
                self._request("DELETE", f"/users/{quote(person_id, safe='')}/groups/{group['id']}")


def _error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(body, dict):
        return str(body.get("errorMessage") or body.get("error_description") or body.get("error") or "")[:200]
    return ""


def keycloak_endpoint(cfg: Any) -> Optional[tuple[str, str]]:
    """(server base URL, realm) for service-to-service calls, from the JWKS URL and the issuer; None when unset."""
    issuer = (getattr(cfg, "jwt_issuer", None) or "").rstrip("/")
    jwks_url = getattr(cfg, "jwt_jwks_url", None) or ""
    source = jwks_url if "/realms/" in jwks_url else issuer
    if "/realms/" not in source or "/realms/" not in (issuer or jwks_url):
        return None
    base = source.split("/realms/", 1)[0].rstrip("/")
    realm = (issuer or jwks_url).split("/realms/", 1)[1].split("/")[0].strip()
    return (base, realm) if base and realm else None


_client_lock = WorkerLock()
# One cached client per service account: (client, the settings it was built from).
_clients: Dict[str, tuple[KeycloakOrganizations, tuple[str, str, str, str]]] = {}


def _account_client(id_setting: str, secret_setting: str, default_id: str) -> Optional[KeycloakOrganizations]:
    cfg = get_config()
    secret = (getattr(cfg, secret_setting, None) or "").strip()
    endpoint = keycloak_endpoint(cfg)
    if not secret or endpoint is None:
        return None
    client_id = (getattr(cfg, id_setting, None) or default_id).strip()
    key = (endpoint[0], endpoint[1], client_id, secret)
    with _client_lock:
        held = _clients.get(secret_setting)
        if held is None or held[1] != key:
            held = (KeycloakOrganizations(base_url=endpoint[0], realm=endpoint[1], client_id=client_id,
                                          client_secret=secret), key)
            _clients[secret_setting] = held
        return held[0]


def people_client() -> Optional[KeycloakOrganizations]:
    """The API's client, or None when no service-account secret or Keycloak address is configured."""
    return _account_client("keycloak_people_client_id", "keycloak_people_client_secret", "motet-people")


def platform_client() -> Optional[KeycloakOrganizations]:
    """The platform workers' client, which may manage users; None when its secret or the address is not set."""
    return _account_client("keycloak_platform_client_id", "keycloak_platform_client_secret", "motet-platform")


__all__ = [
    "Invitation",
    "KeycloakAlreadyMember",
    "KeycloakMailUnavailable",
    "KeycloakNotFound",
    "KeycloakNotMember",
    "KeycloakOrganizations",
    "KeycloakPeopleError",
    "OrganizationMember",
    "keycloak_endpoint",
    "people_client",
    "platform_client",
    "role_from_group_path",
]
