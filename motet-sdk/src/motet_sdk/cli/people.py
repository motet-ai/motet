"""
Motet - People CLI: who is in an organization

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    ``motet people`` prints what Manage's Organization › People shows
    an organization's admin (``/api/v1/people``): its people, by name, with
    Admin and any other role, their approver and reviewer duties, and when
    they were last seen. ``--admins``, ``--approvers`` and ``--reviewers``
    narrow the list. ``motet people grant`` and ``motet people revoke`` give
    a member a role and take one away; ``motet people remove`` takes a
    person out of the organization and ``motet people restore`` undoes
    that. ``motet people invite`` mails someone a link to join,
    ``motet people invitations`` lists the ones not yet accepted, and
    ``resend`` and ``cancel`` act on one. ``motet people services`` prints
    the services each person connected in their Lockbox, each connected or
    needing reconnect, and the asked-for ones they have not connected
    (``/api/v1/people/services``, read only). A person is named by id or email.
    A tenant admin acts in their own organization; a platform admin names
    one with ``--tenant-id``.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet people [--tenant-id acme] [--admins | --approvers | --reviewers] [--json]
    motet people grant ada@acme.example approver [--tenant-id acme] [--json]
    motet people revoke ada@acme.example approver [--tenant-id acme] [--json]
    motet people remove ada@acme.example [--yes] [--tenant-id acme] [--json]
    motet people restore ada@acme.example [--tenant-id acme] [--json]
    motet people invite grace@acme.example [--role approver]... [--admin] [--first-name Grace --last-name Hopper]
                        [--tenant-id acme] [--json]
    motet people invitations [--tenant-id acme] [--json]
    motet people resend grace@acme.example [--tenant-id acme] [--json]
    motet people cancel grace@acme.example [--tenant-id acme] [--json]
    motet people services [--tenant-id acme] [--json]

Notes:
    - Roles are changed where the stack has people management configured;
      elsewhere the API says so and they are set in the identity provider.
    - An invited person joins when they accept. ``--role`` (repeat it) and
      ``--admin`` name roles they are given within minutes of joining.
      ``resend`` and ``cancel`` name an invitation by its id or its email.
    - Removing a person stops their work in the organization at once and
      takes their roles, duties and devices; their account, their other
      organizations and their data stay. ``remove`` asks first unless
      ``--yes`` or ``--json`` is given.
    - A role change reaches the person's requests when their sign-in
      refreshes.
    - ``services`` never shows a value, a token's last characters, the
      account a person signed in as or an expiry: the API does not carry
      them. Only the person changes their entries, in their own Lockbox.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import click

from urllib.parse import quote

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import CliError, emit_json, json_option

API_TIMEOUT = 60
TENANT_ADMIN_ROLE = "tenant-admin"


def duty_text(duty: Dict[str, Any]) -> str:
    """"approver in project default", "reviewer in every project, agent core.default"."""
    where = f"project {duty['project_id']}" if duty.get("project_id") else "every project"
    if duty.get("agent_id"):
        where += f", agent {duty['agent_id']}"
    return f"{duty.get('kind')} in {where}"


def person_line(person: Dict[str, Any]) -> str:
    """One person: name and email, roles, duties, last seen."""
    name = person.get("display_name") or person.get("email") or person["principal_id"]
    email = f" <{person['email']}>" if person.get("email") and person.get("display_name") else ""
    roles = ["admin"] if person.get("admin") else ["member"]
    roles += [r for r in person.get("roles") or [] if r != TENANT_ADMIN_ROLE]
    duties = [duty_text(d) for d in person.get("duties") or []]
    seen = f"last seen {person['last_seen_at']}" if person.get("signed_in") else "never signed in"
    return "; ".join([f"{name}{email}: {', '.join(roles)}", *duties, seen])


def keep(people: List[Dict[str, Any]], *, admins: bool, approvers: bool, reviewers: bool) -> List[Dict[str, Any]]:
    """The people the filter flags leave."""
    def kinds(p: Dict[str, Any]) -> set:
        return {d.get("kind") for d in p.get("duties") or []}

    return [p for p in people if (not admins or p.get("admin")) and (not approvers or "approver" in kinds(p))
            and (not reviewers or "reviewer" in kinds(p))]


def _list(tenant_id: Optional[str], api_url: str) -> Dict[str, Any]:
    params = {"tenant_id": tenant_id} if tenant_id else {}
    return api_request("GET", f"{normalize_base_url(api_url)}/api/v1/people", headers=get_api_headers(),
                       params=params, timeout=API_TIMEOUT).json()


def resolve_person(people: List[Dict[str, Any]], person: str) -> str:
    """The id of the person named by id or email; ``CliError`` when no one, or more than one, matches."""
    wanted = person.strip()
    if any(p.get("principal_id") == wanted for p in people):
        return wanted
    matches = [p["principal_id"] for p in people if (p.get("email") or "").lower() == wanted.lower()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise CliError(f"No one in the organization has the id or email '{wanted}'.", kind="not_found",
                       hint="Run `motet people` to see who is in it.")
    raise CliError(f"{len(matches)} people have the email '{wanted}'; name one by id.", kind="input")


def _change(method: str, person: str, role: str, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    person_id = resolve_person(_list(tenant_id, api_url).get("people") or [], person)
    params = {"tenant_id": tenant_id} if tenant_id else {}
    url = f"{normalize_base_url(api_url)}/api/v1/people/{quote(person_id, safe='')}/roles/{quote(role, safe='')}"
    if method == "PUT":
        payload = api_request("PUT", url, headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json()
    else:
        payload = api_request("DELETE", url, headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    gave = method == "PUT"
    if not payload.get("changed", True):
        click.echo(f"{person} {'already has' if gave else 'does not have'} {role} in {payload.get('tenant_id')}.")
    else:
        click.echo(f"{'Gave' if gave else 'Took'} {role} {'to' if gave else 'from'} {person} in {payload.get('tenant_id')}.")
    click.echo(f"Roles now: {', '.join(payload.get('roles') or []) or 'none'}")


@click.group("people", invoke_without_command=True)
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@click.option("--admins", is_flag=True, help="Only the organization's admins")
@click.option("--approvers", is_flag=True, help="Only people who approve")
@click.option("--reviewers", is_flag=True, help="Only people who review")
@json_option(help="Print the raw response")
@api_url_option()
@click.pass_context
def people_command(ctx: click.Context, tenant_id: Optional[str], admins: bool, approvers: bool, reviewers: bool,
                   as_json: bool, api_url: str) -> None:
    """People: an organization's people, with roles and duties; give and take roles (its admin)."""
    if ctx.invoked_subcommand is not None:
        return
    payload = _list(tenant_id, api_url)
    if as_json:
        emit_json(payload)
        return
    people = keep(payload.get("people") or [], admins=admins, approvers=approvers, reviewers=reviewers)
    if not people:
        click.echo(f"No one in {payload.get('tenant_id')} matches.")
        return
    for person in people:
        click.echo(person_line(person))
    if payload.get("truncated"):
        click.echo(f"(the first {len(payload.get('people') or [])} people by name)")
    if payload.get("can_change_roles") and not payload.get("roles_current"):
        click.echo("(the identity provider could not be read; roles are the ones each last sign-in carried)")


@people_command.command("grant")
@click.argument("person")
@click.argument("role")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def grant_command(person: str, role: str, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Give PERSON (an id or email) ROLE in the organization: tenant-admin, or a name agents and tools check."""
    _change("PUT", person, role, tenant_id, as_json, api_url)


@people_command.command("revoke")
@click.argument("person")
@click.argument("role")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def revoke_command(person: str, role: str, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Take ROLE from PERSON (an id or email). The organization's last admin keeps tenant-admin."""
    _change("DELETE", person, role, tenant_id, as_json, api_url)


def _person_url(api_url: str, person_id: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/people/{quote(person_id, safe='')}{suffix}"


@people_command.command("remove")
@click.argument("person")
@click.option("--yes", is_flag=True, help="Do not ask first")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def remove_command(person: str, yes: bool, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Remove PERSON (an id or email) from the organization: their work here stops at once; their data stays."""
    person_id = resolve_person(_list(tenant_id, api_url).get("people") or [], person)
    if not yes and not as_json:
        click.confirm(f"Remove {person} from the organization? Their roles, duties and devices go; their data stays",
                      abort=True)
    params = {"tenant_id": tenant_id} if tenant_id else {}
    payload = api_request("DELETE", _person_url(api_url, person_id), headers=get_api_headers(), params=params,
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    if not payload.get("changed", True):
        click.echo(f"{person} was already removed from {payload.get('tenant_id')}.")
    else:
        click.echo(f"Removed {person} from {payload.get('tenant_id')}.")
    took = payload.get("roles_taken") or []
    click.echo(f"Roles taken: {', '.join(took) or 'none'}; duties closed: {payload.get('duties_closed', 0)}; "
               f"devices revoked: {payload.get('devices_revoked', 0)}")
    if payload.get("incomplete"):
        click.echo(f"Not finished, run it again: {', '.join(payload['incomplete'])}")


@people_command.command("restore")
@click.argument("person")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def restore_command(person: str, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Undo PERSON's removal. Roles, duties and devices are not given back."""
    person_id = resolve_person(_list(tenant_id, api_url).get("people") or [], person)
    params = {"tenant_id": tenant_id} if tenant_id else {}
    payload = api_request("POST", _person_url(api_url, person_id, "/restore"), headers=get_api_headers(),
                          params=params, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    if not payload.get("changed", True):
        click.echo(f"{person} is not removed from {payload.get('tenant_id')}.")
    elif "membership" in (payload.get("incomplete") or []):
        click.echo(f"{person} can work in {payload.get('tenant_id')} again once they are added back: the identity "
                   f"provider no longer lists them as a member.")
    else:
        click.echo(f"Restored {person} in {payload.get('tenant_id')}. Give back any role they need.")


def _invitations_url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/people/invitations{suffix}"


def _open_invitations(tenant_id: Optional[str], api_url: str) -> Dict[str, Any]:
    params = {"tenant_id": tenant_id} if tenant_id else {}
    return api_request("GET", _invitations_url(api_url), headers=get_api_headers(), params=params,
                       timeout=API_TIMEOUT).json()


def resolve_invitation(invitations: List[Dict[str, Any]], named: str) -> Dict[str, Any]:
    """The invitation named by id or email; ``CliError`` when none, or more than one, matches."""
    wanted = named.strip()
    matches = [i for i in invitations if i.get("id") == wanted] or \
        [i for i in invitations if (i.get("email") or "").lower() == wanted.lower()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise CliError(f"No open invitation has the id or email '{wanted}'.", kind="not_found",
                       hint="Run `motet people invitations` to see them.")
    raise CliError(f"{len(matches)} invitations are for '{wanted}'; name one by id.", kind="input")


def invitation_line(invitation: Dict[str, Any]) -> str:
    """One invitation: who, its state, when it was sent and when its link stops working."""
    name = f"{invitation['display_name']} <{invitation['email']}>" if invitation.get("display_name") else invitation["email"]
    state = "expired" if invitation.get("status") == "EXPIRED" else "pending"
    roles = f"; roles on joining: {', '.join(invitation['roles'])}" if invitation.get("roles") else ""
    return (f"{name}: {state}{roles}; sent {invitation.get('sent_at') or 'unknown'}; "
            f"link ends {invitation.get('expires_at') or 'unknown'}; id {invitation.get('id')}")


@people_command.command("invite")
@click.argument("email")
@click.option("--first-name", default="", help="Their first name, for the invitation's greeting")
@click.option("--last-name", default="", help="Their last name")
@click.option("--role", "roles", multiple=True, help="A role to give them once they have joined (repeat for several)")
@click.option("--admin", is_flag=True, help="Make them the organization's admin once they have joined")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def invite_command(email: str, first_name: str, last_name: str, roles: tuple, admin: bool,
                   tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Mail EMAIL a link to join the organization, with the roles they are given once they have joined."""
    params = {"tenant_id": tenant_id} if tenant_id else {}
    wanted = sorted({*roles, *([TENANT_ADMIN_ROLE] if admin else [])})
    payload = api_request("POST", _invitations_url(api_url), headers=get_api_headers(), params=params,
                          json={"email": email, "first_name": first_name, "last_name": last_name, "roles": wanted},
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    how = "they already have an account and only confirm" if payload.get("existing_account") \
        else "they register through the link"
    click.echo(f"Invited {payload.get('email')} to {payload.get('tenant_id')}; {how}.")
    if payload.get("roles"):
        click.echo(f"Roles on joining: {', '.join(payload['roles'])}")


@people_command.command("invitations")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def invitations_command(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Invitations that have not been accepted, newest first."""
    payload = _open_invitations(tenant_id, api_url)
    if as_json:
        emit_json(payload)
        return
    if not payload.get("invitations"):
        click.echo(f"No open invitations in {payload.get('tenant_id')}.")
        return
    for invitation in payload["invitations"]:
        click.echo(invitation_line(invitation))


@people_command.command("resend")
@click.argument("invitation")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def resend_command(invitation: str, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Mail INVITATION (its id or email) again."""
    found = resolve_invitation(_open_invitations(tenant_id, api_url).get("invitations") or [], invitation)
    params = {"tenant_id": tenant_id} if tenant_id else {}
    payload = api_request("POST", _invitations_url(api_url, f"/{quote(found['id'], safe='')}/resend"),
                          headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(f"Mailed the invitation to {found['email']} again.")


@people_command.command("cancel")
@click.argument("invitation")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def cancel_command(invitation: str, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Cancel INVITATION (its id or email); its link stops working."""
    found = resolve_invitation(_open_invitations(tenant_id, api_url).get("invitations") or [], invitation)
    params = {"tenant_id": tenant_id} if tenant_id else {}
    payload = api_request("DELETE", _invitations_url(api_url, f"/{quote(found['id'], safe='')}"),
                          headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(f"Cancelled the invitation to {found['email']}.")


SERVICE_STATE_WORDS = {"connected": "connected", "needs_reconnect": "needs reconnect"}


def services_line(person: Dict[str, Any], services: List[Dict[str, Any]], asked: List[Dict[str, Any]]) -> str:
    """One person's connected services with their state, and the asked-for ones they have not connected."""
    name = person.get("display_name") or person.get("email") or person["principal_id"]
    held = [f"{s['title']} ({SERVICE_STATE_WORDS.get(s['state'], 'state unknown')})" for s in services]
    have = {s["service"] for s in services}
    missing = [a["title"] for a in asked if a["service"] not in have]
    parts = [f"{name}: {', '.join(held) if held else 'none'}"]
    if missing:
        parts.append(f"not connected: {', '.join(missing)}")
    return "; ".join(parts)


@people_command.command("services")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def services_command(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """The services each person connected in their Lockbox and their state (read only)."""
    params = {"tenant_id": tenant_id} if tenant_id else {}
    payload = api_request("GET", f"{normalize_base_url(api_url)}/api/v1/people/services",
                          headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    held = {p["principal_id"]: p.get("services") or [] for p in payload.get("people") or []}
    asked = payload.get("asked") or []
    people = [p for p in _list(tenant_id, api_url).get("people") or [] if not p.get("removed")]
    for person in people:
        click.echo(services_line(person, held.get(person["principal_id"], []), asked))
    listed = {p["principal_id"] for p in people}
    for person_id in sorted(set(held) - listed):
        click.echo(services_line({"principal_id": person_id}, held[person_id], asked))
    if not people and not held:
        click.echo(f"No one in {payload.get('tenant_id')} has connected a service.")
    if not payload.get("asked_known", True):
        click.echo("(what the organization installed could not be read; services asked for are not shown)")
