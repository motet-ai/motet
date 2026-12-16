"""
Motet - Services CLI: the services an organization's people connect in their Lockbox

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    ``motet services`` prints what Manage's Credentials › Services shows an
    organization's admin (``GET /api/v1/services``): each service its
    people can connect, whose it is, what it takes, the hosts a
    workspace sends it to, what asks for it, how many people connected it
    and how many need to reconnect, and what the organization does not
    allow with it. ``motet services narrow`` sets the organization's four
    switches for a platform service (``PUT
    /api/v1/services/{service}/narrowing``): ``--not-offered``,
    ``--read-only``, ``--not-for-agent-code``, ``--not-for-skills``. A
    switch left out is turned off, so the command states the whole
    narrowing; ``narrow SERVICE`` with none clears it. A tenant admin acts
    in their own organization; a platform admin names one with
    ``--tenant-id``.

    ``motet services add`` adds a token service of the organization's own
    (``POST /api/v1/services``, id ``org_<id>``): ``--title``, ``--host``
    (repeat it, at most five exact hosts), ``--header NAME`` for a header
    of the service's own with the raw token (left out: ``Authorization:
    Bearer``), ``--help-text``, ``--description``, ``--check-url`` and
    ``--account-field``. ``motet services change SERVICE`` sends the whole
    form again (``PUT /api/v1/services/{service}``): a change to the hosts,
    the header or the check address asks each person to allow each use
    again. ``motet services remove SERVICE`` says how many people lose
    their connection and removes it only with ``--yes`` (``GET
    .../removal``, then ``DELETE /api/v1/services/{service}?people=N``).

    ``motet services add-sign-in`` adds a sign-in of the organization's
    own with its OAuth client (``POST /api/v1/services/sign-ins``):
    ``--auth-url``, ``--token-url``, ``--revoke-url``, ``--scope`` and
    ``--param KEY=VALUE`` (repeat them), ``--client-id``,
    ``--client-auth``, and the same ``--host`` and ``--header`` as a token
    service. The client secret is asked for with the input hidden, or read
    from stdin with ``--client-secret-stdin``; it is never an argument. It
    prints the callback to register with the provider. ``motet services
    change-sign-in SERVICE`` sends the whole form again (``PUT
    /api/v1/services/{service}/sign-in``), keeping the stored secret
    unless ``--new-client-secret`` or ``--client-secret-stdin`` is given;
    a change to an address, the scopes, the parameters, the client id or
    the hosts asks each person to sign in again. ``remove`` removes either
    kind.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet services [--tenant-id acme] [--json]
    motet services narrow github --read-only --not-for-skills [--tenant-id acme] [--json]
    motet services narrow github            # every switch off again
    motet services add --title "Acme CRM" --host api.crm.example --header X-API-Key \
        --help-text "Settings › API tokens" --check-url https://api.crm.example/me --account-field email
    motet services change org_acme_crm --title "Acme CRM" --host api.crm.example --host files.crm.example
    motet services remove org_acme_crm      # says who loses it; add --yes to remove it
    motet services add-sign-in --title "Acme CRM" --auth-url https://login.crm.example/oauth/authorize \
        --token-url https://login.crm.example/oauth/token --scope contacts.read --param access_type=offline \
        --client-id motet-acme --host api.crm.example     # asks for the client secret, hidden
    printf '%s' "$SECRET" | motet services add-sign-in ... --client-secret-stdin

Notes:
    - Nothing printed is a person's value, account or token characters:
      the API carries none.
    - A switch only narrows what the platform defines, and an MCP server
      or tools bundle the organization installed is never narrowed by it.
      Each change is an Audit row.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 60

SWITCH_WORDS = {
    "not_offered": "not offered here",
    "not_for_agent_code": "not for agent code",
    "not_for_skills_bundles": "not for skills",
    "read_only": "read only",
}


def takes_text(kinds: List[str]) -> str:
    """What a person connects a service with."""
    have = set(kinds or [])
    if {"sign_in", "token"} <= have:
        return "a sign-in or a token"
    return "a sign-in" if "sign_in" in have else "a token" if "token" in have else "nothing"


def narrowing_text(narrowed: Dict[str, Any]) -> str:
    """The switches that are on, in words; "as the platform allows" with none."""
    on = [words for key, words in SWITCH_WORDS.items() if narrowed.get(key)]
    return ", ".join(on) if on else "as the platform allows"


def service_line(row: Dict[str, Any]) -> str:
    """One service: name and whose, what it takes, hosts, what asks, people, and the organization's switches."""
    whose = row.get("source", "platform")
    if row.get("revision"):
        whose = f"{whose}, revision {row['revision']}"
    parts = [f"{row['title']} ({row['service']}, {whose}): takes {takes_text(row['kinds'])}"]
    if row.get("signs_in_at"):
        parts.append(f"signs in at {row['signs_in_at']}")
    parts.append(f"sent to {', '.join(row['hosts'])}" if row.get("hosts") else "not used from workspaces")
    askers = [f"{a['title']} ({a['kind'].replace('_', ' ')})" for a in row.get("asked_by") or []]
    parts.append(f"asked for by {', '.join(askers)}" if askers else "nothing installed asks for it")
    people = f"{row.get('connected', 0)} connected"
    if row.get("needs_reconnect"):
        people += f", {row['needs_reconnect']} to reconnect"
    parts.append(people)
    if row.get("narrowable"):
        parts.append(narrowing_text(row.get("narrowed") or {}))
    return "; ".join(parts)


@click.group("services", invoke_without_command=True)
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
@click.pass_context
def services_command(ctx: click.Context, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Services: what an organization's people connect in their Lockbox, and what it does not allow (its admin)."""
    if ctx.invoked_subcommand is not None:
        return
    params = {"tenant_id": tenant_id} if tenant_id else {}
    payload = api_request("GET", f"{normalize_base_url(api_url)}/api/v1/services", headers=get_api_headers(),
                          params=params, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    for row in payload.get("services") or []:
        click.echo(service_line(row))
    if not payload.get("services"):
        click.echo(f"No service can be connected in {payload.get('tenant_id')} yet.")
    if not payload.get("askers_known", True):
        click.echo("(what the organization installed could not be read; what asks is not shown)")
    if not payload.get("people_known", True):
        click.echo("(people's connections could not be read; the counts are 0)")


@services_command.command("narrow")
@click.argument("service")
@click.option("--not-offered", is_flag=True, help="Not offered here: nobody adds it; no agent code or skills use it")
@click.option("--read-only", is_flag=True, help="The agent's own code, schedules and skills only read with it")
@click.option("--not-for-agent-code", is_flag=True, help="The agent's own code and schedules may not use it")
@click.option("--not-for-skills", is_flag=True, help="Skills may not use it")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def narrow_command(service: str, not_offered: bool, read_only: bool, not_for_agent_code: bool, not_for_skills: bool,
                   tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Set what the organization does not allow with a platform service; a switch left out is turned off."""
    params = {"tenant_id": tenant_id} if tenant_id else {}
    body = {"not_offered": not_offered, "read_only": read_only, "not_for_agent_code": not_for_agent_code,
            "not_for_skills_bundles": not_for_skills}
    row = api_request("PUT", f"{normalize_base_url(api_url)}/api/v1/services/{quote(service, safe='')}/narrowing",
                      headers=get_api_headers(), params=params, json=body, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(row)
        return
    click.echo(f"{row['title']}: {narrowing_text(row.get('narrowed') or {})}.")


def _form(title: str, hosts: Tuple[str, ...], header: str, help_text: str, description: str, check_url: str,
          account_field: str) -> Dict[str, Any]:
    """The token service's form as the API takes it."""
    return {"title": title, "hosts": list(hosts), "header_format": "named" if header else "bearer",
            "header_name": header, "help": help_text, "description": description, "check_url": check_url,
            "account_field": account_field}


def _form_options(command: Any) -> Any:
    """The options of a token service's form, shared by add and change."""
    for option in reversed((
        click.option("--title", required=True, help="The service's name for people"),
        click.option("--host", "hosts", multiple=True, required=True,
                     help="An exact host a person's token is sent to; repeat it, at most five"),
        click.option("--header", default="", help="A header of the service's own, with the raw token; left out, "
                     "Authorization: Bearer"),
        click.option("--help-text", default="", help="How a person makes a token, shown beside the token field"),
        click.option("--description", default="", help="One line on what it is for"),
        click.option("--check-url", default="", help="An https GET on one of the hosts that answers 200 for a good "
                     "token and 401 for a bad one"),
        click.option("--account-field", default="", help="The field of the check's JSON answer naming the account"),
        click.option("--tenant-id", default=None, help="Organization (platform admins); default your own"),
        json_option(help="Print the raw response"),
        api_url_option(),
    )):
        command = option(command)
    return command


@services_command.command("add")
@click.option("--id", "service_id", default="", help="The id after org_; left out, made from the title")
@_form_options
def add_command(service_id: str, title: str, hosts: Tuple[str, ...], header: str, help_text: str, description: str,
                check_url: str, account_field: str, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Add a token service of the organization's own (its admin); people connect it in their Lockbox."""
    params = {"tenant_id": tenant_id} if tenant_id else {}
    body = {**_form(title, hosts, header, help_text, description, check_url, account_field), "id": service_id}
    row = api_request("POST", f"{normalize_base_url(api_url)}/api/v1/services", headers=get_api_headers(),
                      params=params, json=body, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(row)
        return
    click.echo(f"Added {row['title']} ({row['service']}): sent to {', '.join(row.get('hosts') or [])}.")


@services_command.command("change")
@click.argument("service")
@_form_options
def change_command(service: str, title: str, hosts: Tuple[str, ...], header: str, help_text: str, description: str,
                   check_url: str, account_field: str, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Change a token service the organization added; its hosts, header or check address ask each person again."""
    params = {"tenant_id": tenant_id} if tenant_id else {}
    row = api_request("PUT", f"{normalize_base_url(api_url)}/api/v1/services/{quote(service, safe='')}",
                      headers=get_api_headers(), params=params,
                      json=_form(title, hosts, header, help_text, description, check_url, account_field),
                      timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(row)
        return
    click.echo(f"{row['title']} ({row['service']}): sent to {', '.join(row.get('hosts') or [])}; revision "
               f"{row.get('revision', 0)}.")


def _params(pairs: Tuple[str, ...]) -> Dict[str, str]:
    """``KEY=VALUE`` options as the form's parameters."""
    found: Dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key.strip():
            raise click.BadParameter(f"{pair!r} is not KEY=VALUE", param_hint="--param")
        found[key.strip()] = value.strip()
    return found


def _secret(from_stdin: bool, ask: bool) -> str:
    """The client secret: one line of stdin, or asked for with the input hidden; "" when neither is wanted."""
    if from_stdin:
        return click.get_text_stream("stdin").readline().rstrip("\r\n")
    if ask:
        return click.prompt("Client secret", hide_input=True)
    return ""


def _sign_in_form(title: str, auth_url: str, token_url: str, revoke_url: str, scopes: Tuple[str, ...],
                  params: Tuple[str, ...], client_id: str, client_auth: str, hosts: Tuple[str, ...], header: str,
                  help_text: str, description: str, check_url: str, account_field: str) -> Dict[str, Any]:
    """The sign-in's form as the API takes it, with no secret."""
    return {"title": title, "auth_url": auth_url, "token_url": token_url, "revoke_url": revoke_url,
            "scopes": list(scopes), "params": _params(params), "client_id": client_id, "client_auth": client_auth,
            "hosts": list(hosts), "header_format": "named" if header else "bearer", "header_name": header,
            "help": help_text, "description": description, "check_url": check_url, "account_field": account_field}


def _sign_in_options(command: Any) -> Any:
    """The options of a sign-in's form, shared by add-sign-in and change-sign-in."""
    for option in reversed((
        click.option("--title", required=True, help="The service's name for people and on the sign-in"),
        click.option("--auth-url", required=True, help="Where a person signs in: https on an exact host, no query"),
        click.option("--token-url", required=True, help="Where codes and refresh tokens are exchanged"),
        click.option("--revoke-url", default="", help="Where a token is revoked when a person removes it"),
        click.option("--scope", "scopes", multiple=True, help="A scope a sign-in asks for; repeat it"),
        click.option("--param", "params", multiple=True, help="An extra authorization parameter KEY=VALUE "
                     "(access_type, prompt, include_granted_scopes, audience); repeat it"),
        click.option("--client-id", required=True, help="The OAuth client the organization registered"),
        click.option("--client-auth", type=click.Choice(["client_secret_post", "client_secret_basic"]),
                     default="client_secret_post", show_default=True, help="How the client authenticates"),
        click.option("--client-secret-stdin", is_flag=True, help="Read the client secret from stdin"),
        click.option("--host", "hosts", multiple=True, required=True,
                     help="An exact host a person's access token is sent to; repeat it, at most five"),
        click.option("--header", default="", help="A header of the service's own, with the raw token; left out, "
                     "Authorization: Bearer"),
        click.option("--help-text", default="", help="What a person should know before signing in"),
        click.option("--description", default="", help="One line on what it is for"),
        click.option("--check-url", default="", help="An https GET on one of the hosts or the sign-in's own host "
                     "that says whose a sign-in is"),
        click.option("--account-field", default="", help="The field of the check's JSON answer naming the account"),
        click.option("--tenant-id", default=None, help="Organization (platform admins); default your own"),
        json_option(help="Print the raw response"),
        api_url_option(),
    )):
        command = option(command)
    return command


def _sign_in_said(row: Dict[str, Any]) -> str:
    callbacks = ", ".join(row.get("callback_urls") or [])
    words = (f"{row['title']} ({row['service']}): signs in at {row.get('signs_in_at') or '?'}; sent to "
             f"{', '.join(row.get('hosts') or [])}; revision {row.get('revision', 0)}.")
    return f"{words}\nRegister this callback with the provider: {callbacks}" if callbacks else words


@services_command.command("add-sign-in")
@click.option("--id", "service_id", default="", help="The id after org_; left out, made from the title")
@_sign_in_options
def add_sign_in_command(service_id: str, title: str, auth_url: str, token_url: str, revoke_url: str,
                        scopes: Tuple[str, ...], params: Tuple[str, ...], client_id: str, client_auth: str,
                        client_secret_stdin: bool, hosts: Tuple[str, ...], header: str, help_text: str,
                        description: str, check_url: str, account_field: str, tenant_id: Optional[str],
                        as_json: bool, api_url: str) -> None:
    """Add a sign-in of the organization's own, with its OAuth client (its admin); people sign in from their
    Lockbox."""
    query = {"tenant_id": tenant_id} if tenant_id else {}
    body = {**_sign_in_form(title, auth_url, token_url, revoke_url, scopes, params, client_id, client_auth, hosts,
                            header, help_text, description, check_url, account_field),
            "id": service_id, "client_secret": _secret(client_secret_stdin, ask=True)}
    row = api_request("POST", f"{normalize_base_url(api_url)}/api/v1/services/sign-ins", headers=get_api_headers(),
                      params=query, json=body, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(row)
        return
    click.echo(f"Added {_sign_in_said(row)}")


@services_command.command("change-sign-in")
@click.argument("service")
@click.option("--new-client-secret", is_flag=True, help="Ask for a new client secret, hidden (needed with a new "
              "client id)")
@_sign_in_options
def change_sign_in_command(service: str, new_client_secret: bool, title: str, auth_url: str, token_url: str,
                           revoke_url: str, scopes: Tuple[str, ...], params: Tuple[str, ...], client_id: str,
                           client_auth: str, client_secret_stdin: bool, hosts: Tuple[str, ...], header: str,
                           help_text: str, description: str, check_url: str, account_field: str,
                           tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Change a sign-in the organization added; a change to where it goes asks each person to sign in again."""
    query = {"tenant_id": tenant_id} if tenant_id else {}
    body = {**_sign_in_form(title, auth_url, token_url, revoke_url, scopes, params, client_id, client_auth, hosts,
                            header, help_text, description, check_url, account_field),
            "client_secret": _secret(client_secret_stdin, ask=new_client_secret)}
    row = api_request("PUT", f"{normalize_base_url(api_url)}/api/v1/services/{quote(service, safe='')}/sign-in",
                      headers=get_api_headers(), params=query, json=body, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(row)
        return
    click.echo(_sign_in_said(row))


@services_command.command("remove")
@click.argument("service")
@click.option("--yes", is_flag=True, help="Remove it, with every person's connection to it")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def remove_command(service: str, yes: bool, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Remove a service the organization added (a token service or a sign-in), with every person's connection."""
    params: Dict[str, Any] = {"tenant_id": tenant_id} if tenant_id else {}
    url = f"{normalize_base_url(api_url)}/api/v1/services/{quote(service, safe='')}"
    found = api_request("GET", f"{url}/removal", headers=get_api_headers(), params=params,
                        timeout=API_TIMEOUT).json()
    people = int(found.get("people") or 0)
    who = f"{people} {'person loses' if people == 1 else 'people lose'} their connection"
    if not yes:
        click.echo(f"Removing {found['title']} ({found['service']}): {who}. Run again with --yes to remove it.")
        return
    removed = api_request("DELETE", url, headers=get_api_headers(), params={**params, "people": people},
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(removed)
        return
    click.echo(f"Removed {removed['title']} ({removed['service']}): {who}.")
