"""
Motet - Memories CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet memories`` reads and changes memory facts through the
    memories API's fact routes (``/api/v1/memories/facts``). A person lists
    their own facts and the project's facts, remembers a fact, edits,
    confirms and forgets their own, and searches their facts by meaning or
    what was said in their conversations. ``memories admin`` is for a tenant
    admin (a platform admin for any tenant): per-person counts, a person's
    facts without text, an audited View or export of a person's facts, an
    audited forget, the project's own facts, and the memory policy.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api: API requests and their errors
    - motet_sdk.cli._auth: request headers with the saved sign-in
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet memories list [--kind preference] [--status held] [--contains lisbon] [--no-project] [--json]
    motet memories search "what do I eat?"
    motet memories search --conversations "what did we decide about the boat last week?"
    motet memories remember --text "I'm vegetarian" --kind preference --subject diet
    motet memories edit <fact_id> --text "I eat fish" [--pin]
    motet memories confirm <fact_id>
    motet memories forget <fact_id> [<fact_id> ...]
    motet memories admin summary [--tenant-id acme] [--project-id default]
    motet memories admin person <principal_id>
    motet memories admin view <principal_id> --reason "Support ticket 4411"
    motet memories admin export <principal_id> --reason "The person asked for their data"
    motet memories admin forget-person <principal_id> --all --reason "Account closed" --yes
    motet memories admin project list|remember|forget
    motet memories admin policy show [--agent-id core.default]

Notes:
    - ``list`` filters (``--kind``, ``--source``, ``--status``,
      ``--contains``) run in the CLI over what the API returns;
      ``--status superseded`` asks the API for superseded facts too.
      ``search`` is the server's search by meaning
      (``GET /facts/search``, ``GET /conversations/search``).
    - The person's routes act in the caller's own tenant and project
      (``MOTET_PROJECT_ID`` sets ``X-Project-Id``). Admin commands take
      ``--tenant-id`` / ``--project-id`` as the Manage scope query
      parameters; omitted, the API uses the caller's tenant and project.
    - ``admin person`` never shows fact text. ``admin view``, ``admin
      export`` and ``admin forget-person`` take a reason (5 characters or
      more) and write an access row before they read or delete; an
      organization whose admin data access is off refuses them (403).
"""

from __future__ import annotations

import json
import sys

from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import CliError, emit_json, json_flag, json_option

API_TIMEOUT = 60

FACT_KINDS = ("preference", "profile", "instruction", "plan", "event", "knowledge")
FACT_SOURCES = ("user_stated", "user_confirmed", "admin", "tool_result", "inferred")
FACT_STATUSES = ("current", "held", "superseded")


def _url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/memories{suffix}"


def _id(value: str) -> str:
    return quote(value, safe="")


def _scope(tenant_id: Optional[str], project_id: Optional[str]) -> Dict[str, str]:
    """The Manage scope query parameters an admin route reads."""
    params: Dict[str, str] = {}
    if tenant_id:
        params["tenant_id"] = tenant_id
    if project_id:
        params["project_id"] = project_id
    return params


def _scope_options(func: Any) -> Any:
    func = click.option("--project-id", default=None, help="Project (default: yours)")(func)
    return click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")(func)


def _day(value: Any) -> str:
    return str(value or "")[:10] or "?"


def _fact_line(fact: Dict[str, Any], *, with_text: bool = True) -> str:
    pin = "pinned " if fact.get("pinned") else ""
    line = (f"{fact.get('id')}  {fact.get('status', '?'):<10} {fact.get('kind', '?'):<11} "
            f"{fact.get('source', '?'):<14} {fact.get('owner', '?'):<12} {_day(fact.get('created_at'))}")
    if with_text:
        subject = f"[{fact['subject']}] " if fact.get("subject") else ""
        line += f"  {pin}{subject}{fact.get('text', '')}"
    elif pin:
        line += "  pinned"
    if fact.get("status") == "held" and fact.get("conflicts_with"):
        line += f"  (contradicts {', '.join(fact['conflicts_with'])})"
    return line


def _print_facts(facts: List[Dict[str, Any]], *, with_text: bool = True, empty: str = "No facts.") -> None:
    if not facts:
        click.echo(empty)
        return
    for fact in facts:
        click.echo(_fact_line(fact, with_text=with_text))


def _fact_body(text: Optional[str], kind: Optional[str], subject: Optional[str],
               entities: Tuple[str, ...], pinned: Optional[bool]) -> Dict[str, Any]:
    body: Dict[str, Any] = {}
    if text is not None:
        body["text"] = text
    if kind is not None:
        body["kind"] = kind
    if subject is not None:
        body["subject"] = subject
    if entities:
        body["entities"] = list(entities)
    if pinned is not None:
        body["pinned"] = pinned
    return body


def _print_write(result: Dict[str, Any], verb: str) -> None:
    fact = result.get("fact") or {}
    if result.get("duplicate_of"):
        click.echo(f"Already remembered as {result['duplicate_of']}: {fact.get('text', '')}")
    else:
        click.echo(f"{verb} {fact.get('id')}: {fact.get('text', '')}")
    for old in result.get("superseded") or []:
        click.echo(f"  replaced {old.get('id')}: {old.get('content', old.get('text', ''))}")
    if fact.get("status") == "held":
        click.echo(f"  held: contradicts {', '.join(fact.get('conflicts_with') or [])}; "
                   f"confirm it with 'motet memories confirm {fact.get('id')}' or forget it")


def _print_forget(fact_id: str, result: Dict[str, Any]) -> None:
    cascaded = result.get("cascaded")
    older = len(cascaded) if isinstance(cascaded, list) else int(cascaded or 0)
    extra = f", {older} older fact(s) with it" if older else ""
    click.echo(f"Forgot {fact_id}: {result.get('deleted', 0)} deleted{extra}")


def _fact_options(func: Any, *, kind_default: Optional[str]) -> Any:
    func = click.option("--pin/--no-pin", "pinned", default=None,
                        help="Inject into every turn, or not (omitted: the server decides)")(func)
    func = click.option("--entity", "entities", multiple=True, help="A name the fact mentions (repeatable)")(func)
    func = click.option("--subject", default=None,
                        help="What the fact is about; a newer fact with the same subject replaces it")(func)
    return click.option("--kind", type=click.Choice(FACT_KINDS, case_sensitive=False), default=kind_default,
                        help=f"Kind of fact{f' (default: {kind_default})' if kind_default else ''}")(func)


def _new_fact_options(func: Any) -> Any:
    return _fact_options(func, kind_default="knowledge")


def _edit_fact_options(func: Any) -> Any:
    return _fact_options(func, kind_default=None)


@click.group("memories")
def memories_group() -> None:
    """Memory facts: yours and your project's; tenant admins see 'memories admin'."""


# ---------------------------------------------------------------------------
# The caller's own facts
# ---------------------------------------------------------------------------


@memories_group.command("list")
@click.option("--kind", type=click.Choice(FACT_KINDS, case_sensitive=False), default=None, help="Only this kind")
@click.option("--source", type=click.Choice(FACT_SOURCES, case_sensitive=False), default=None,
              help="Only this source")
@click.option("--status", type=click.Choice(FACT_STATUSES, case_sensitive=False), default=None,
              help="Only this status")
@click.option("--contains", default=None, help="Only facts whose text contains this (case-insensitive)")
@click.option("--include-superseded/--current-only", default=False,
              help="Include facts a newer one replaced (default: current and held only)")
@click.option("--project/--no-project", "include_project", default=True,
              help="Include the project's facts an admin wrote (default: yes)")
@json_option(help="Print the response, filtered, as JSON")
@api_url_option()
def list_command(kind: Optional[str], source: Optional[str], status: Optional[str], contains: Optional[str],
                 include_superseded: bool, include_project: bool, as_json: bool, api_url: str) -> None:
    """List your facts, then the project's facts."""
    params = {
        "include_superseded": "true" if include_superseded or (status or "").lower() == "superseded" else "false",
        "include_project": "true" if include_project else "false",
    }
    payload = api_request("GET", _url(api_url, "/facts"), headers=get_api_headers(), params=params,
                          timeout=API_TIMEOUT).json()
    needle = (contains or "").lower()
    facts = [
        f for f in payload.get("facts") or []
        if (not kind or f.get("kind") == kind.lower())
        and (not source or f.get("source") == source.lower())
        and (not status or f.get("status") == status.lower())
        and (not needle or needle in str(f.get("text") or "").lower())
    ]
    if as_json:
        emit_json({**payload, "facts": facts, "count": len(facts)})
        return
    _print_facts(facts)
    click.echo(f"{len(facts)} fact(s) in {payload.get('tenant_id')}/{payload.get('project_id')}")


@memories_group.command("search")
@click.argument("query")
@click.option("--conversations", is_flag=True, default=False,
              help="Search what was said in your conversations instead of your facts")
@click.option("--limit", type=int, default=None, help="Maximum results (facts: 10, conversations: 5)")
@click.option("--include-superseded", is_flag=True, default=False, help="Facts: include replaced facts")
@json_option(help="Print the response as JSON")
@api_url_option()
def search_command(query: str, conversations: bool, limit: Optional[int], include_superseded: bool,
                   as_json: bool, api_url: str) -> None:
    """Search your facts by meaning, or (--conversations) what was said in your conversations."""
    if conversations:
        params: Dict[str, Any] = {"q": query, "limit": limit or 5}
        payload = api_request("GET", _url(api_url, "/conversations/search"), headers=get_api_headers(),
                              params=params, timeout=API_TIMEOUT).json()
        if as_json:
            emit_json(payload)
            return
        window = payload.get("date_range")
        if window:
            click.echo(f"Dates: {window.get('start') or '…'} to {window.get('end') or 'now'} ({window.get('phrase')})")
        results = payload.get("results") or []
        if not results:
            click.echo("Nothing in your conversations matched.")
            return
        for result in results:
            click.echo(f"{result.get('date')}  {result.get('conversation_id')}  {result.get('title') or ''}  "
                       f"(score {result.get('score')})")
            for passage in result.get("passages") or []:
                click.echo(f"    {passage.get('speaker')}: {passage.get('text')}")
        return
    params = {"q": query, "limit": limit or 10, "include_superseded": "true" if include_superseded else "false"}
    payload = api_request("GET", _url(api_url, "/facts/search"), headers=get_api_headers(), params=params,
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    hits = payload.get("hits") or []
    if not hits:
        click.echo("No fact matched.")
        return
    for hit in hits:
        click.echo(f"{hit.get('score'):.2f}  {_fact_line(hit.get('fact') or {})}")


@memories_group.command("remember")
@click.option("--text", required=True, help="The fact, one sentence")
@_new_fact_options
@json_option(help="Print the response as JSON")
@api_url_option()
def remember_command(text: str, kind: str, subject: Optional[str], entities: Tuple[str, ...],
                     pinned: Optional[bool], as_json: bool, api_url: str) -> None:
    """Remember a fact you state."""
    body = _fact_body(text, kind.lower(), subject, entities, pinned)
    result = api_request("POST", _url(api_url, "/facts"), headers=get_api_headers(), json=body,
                         timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(result)
        return
    _print_write(result, "Remembered")


@memories_group.command("edit")
@click.argument("fact_id")
@click.option("--text", default=None, help="New text")
@_edit_fact_options
@json_option(help="Print the response as JSON")
@api_url_option()
def edit_command(fact_id: str, text: Optional[str], kind: Optional[str], subject: Optional[str],
                 entities: Tuple[str, ...], pinned: Optional[bool], as_json: bool, api_url: str) -> None:
    """Change one of your facts (--subject '' clears its subject; --entity replaces its names)."""
    body = _fact_body(text, kind.lower() if kind else None, subject, entities, pinned)
    if not body:
        raise click.UsageError("Nothing to change: pass --text, --kind, --subject, --entity or --pin/--no-pin")
    result = api_request("PATCH", _url(api_url, f"/facts/{_id(fact_id)}"), headers=get_api_headers(), json=body,
                         timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(result)
        return
    _print_write(result, "Updated")


@memories_group.command("confirm")
@click.argument("fact_id")
@json_option(help="Print the response as JSON")
@api_url_option()
def confirm_command(fact_id: str, as_json: bool, api_url: str) -> None:
    """Confirm a fact the agent inferred or held: its source becomes user_confirmed."""
    result = api_request("PATCH", _url(api_url, f"/facts/{_id(fact_id)}"), headers=get_api_headers(),
                         json={"confirm": True}, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(result)
        return
    _print_write(result, "Confirmed")


@memories_group.command("forget")
@click.argument("fact_ids", nargs=-1, required=True)
@json_option(help="Print each response as JSON")
@api_url_option()
def forget_command(fact_ids: Tuple[str, ...], as_json: bool, api_url: str) -> None:
    """Forget your facts by id (each with the older facts it replaced)."""
    results = []
    for fact_id in fact_ids:
        result = api_request("DELETE", _url(api_url, f"/facts/{_id(fact_id)}"), headers=get_api_headers(),
                             timeout=API_TIMEOUT).json()
        results.append({"fact_id": fact_id, **result})
        if not as_json:
            _print_forget(fact_id, result)
    if as_json:
        emit_json(results)


# ---------------------------------------------------------------------------
# Tenant admins
# ---------------------------------------------------------------------------


@memories_group.command("forget-chat")
@click.argument("conversation_id")
@click.option("--remember", is_flag=True, help="Turn extraction back on for this chat")
@click.option("--agent-id", default=None, help="The chat's agent, to list a new chat before its first turn")
@click.option("--surface-id", default=None, help="The chat's surface, for a new chat")
@click.option("--title", default=None, help="The new chat's title")
@json_option(help="Print the raw response")
@api_url_option()
def forget_chat(conversation_id: str, remember: bool, agent_id: Optional[str], surface_id: Optional[str],
                title: Optional[str], as_json: bool, api_url: str) -> None:
    """Don't remember this chat: no facts are extracted from it (``--remember`` turns extraction back on)."""
    body: Dict[str, Any] = {"enabled": remember}
    if agent_id:
        body["agent_id"] = agent_id
    if surface_id:
        body["surface_id"] = surface_id
    if title:
        body["title"] = title
    payload = api_request("PUT", _url(api_url, f"/conversations/{_id(conversation_id)}/extraction"),
                          headers=get_api_headers(), json=body, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    state = "remembered" if payload.get("memory_extraction") else "not remembered"
    click.echo(f"Chat {payload.get('conversation_id', conversation_id)}: {state}")


@memories_group.group("admin")
def admin_group() -> None:
    """Tenant admins: people's facts (counts, audited View/export/forget), project facts, the policy."""


@admin_group.command("summary")
@_scope_options
@json_option(help="Print the response as JSON")
@api_url_option()
def admin_summary(tenant_id: Optional[str], project_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Count the project's facts per person and for the project (no text)."""
    payload = api_request("GET", _url(api_url, "/facts/summary"), headers=get_api_headers(),
                          params=_scope(tenant_id, project_id), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    names = payload.get("principals") or {}
    click.echo(f"{payload.get('tenant_id')}/{payload.get('project_id')}")
    people = payload.get("people") or []
    if not people:
        click.echo("No person has facts.")
    for row in people:
        label = names.get(row.get("principal_id")) or {}
        who = label.get("email") or label.get("display_name") or ""
        click.echo(f"{row.get('principal_id')}  {who:<28} total={row.get('total', 0)} "
                   f"current={row.get('current', 0)} held={row.get('held', 0)} "
                   f"superseded={row.get('superseded', 0)} last={_day(row.get('last_at'))}")
    project = payload.get("project") or {}
    click.echo(f"project facts: total={project.get('total', 0)} current={project.get('current', 0)} "
               f"superseded={project.get('superseded', 0)}")
    if payload.get("truncated"):
        click.echo("Counted the newest facts only; the project holds more.")


@admin_group.command("person")
@click.argument("principal_id")
@_scope_options
@json_option(help="Print the response as JSON")
@api_url_option()
def admin_person(principal_id: str, tenant_id: Optional[str], project_id: Optional[str], as_json: bool,
                 api_url: str) -> None:
    """A person's facts without their text: kind, source, status and dates."""
    payload = api_request("GET", _url(api_url, f"/facts/people/{_id(principal_id)}"), headers=get_api_headers(),
                          params=_scope(tenant_id, project_id), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    _print_facts(payload.get("facts") or [], with_text=False, empty=f"{principal_id} has no facts.")
    click.echo(f"{payload.get('count', 0)} fact(s) of {principal_id} in "
               f"{payload.get('tenant_id')}/{payload.get('project_id')}")


def _view_body(reason: str, fact_ids: Tuple[str, ...], include_superseded: bool) -> Dict[str, Any]:
    body: Dict[str, Any] = {"reason": reason, "include_superseded": include_superseded}
    if fact_ids:
        body["fact_ids"] = list(fact_ids)
    return body


@admin_group.command("view")
@click.argument("principal_id")
@click.option("--reason", required=True, help="Why you read them (kept on the Audit row; 5 characters or more)")
@click.option("--fact-id", "fact_ids", multiple=True, help="Only this fact (repeatable; default all)")
@click.option("--include-superseded/--current-only", default=True, help="Include facts a newer one replaced")
@_scope_options
@json_option(help="Print the response as JSON")
@api_url_option()
def admin_view(principal_id: str, reason: str, fact_ids: Tuple[str, ...], include_superseded: bool,
               tenant_id: Optional[str], project_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Read a person's fact text (audited)."""
    payload = api_request("POST", _url(api_url, f"/facts/people/{_id(principal_id)}/view"),
                          headers=get_api_headers(), params=_scope(tenant_id, project_id),
                          json=_view_body(reason, fact_ids, include_superseded), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    _print_facts(payload.get("facts") or [], empty=f"{principal_id} has no facts.")
    click.echo(f"{payload.get('count', 0)} fact(s) of {principal_id}; this View is on the Audit log")


@admin_group.command("export")
@click.argument("principal_id")
@click.option("--reason", required=True, help="Why (kept on the Audit row; 5 characters or more)")
@_scope_options
@json_flag()
@api_url_option()
def admin_export(principal_id: str, reason: str, tenant_id: Optional[str], project_id: Optional[str],
                 api_url: str) -> None:
    """Export every fact of a person as JSON (audited), for the person's own request."""
    payload = api_request("POST", _url(api_url, f"/facts/people/{_id(principal_id)}/export"),
                          headers=get_api_headers(), params=_scope(tenant_id, project_id),
                          json={"reason": reason}, timeout=API_TIMEOUT).json()
    emit_json(payload)


@admin_group.command("forget-person")
@click.argument("principal_id")
@click.option("--fact-id", "fact_ids", multiple=True, help="A fact to forget (repeatable)")
@click.option("--all", "forget_all", is_flag=True, help="Forget every fact of the person in the project")
@click.option("--reason", required=True, help="Why (kept on the Audit row; 5 characters or more)")
@click.confirmation_option(prompt="Forget these facts of the person? This cannot be undone")
@_scope_options
@json_option(help="Print the response as JSON")
@api_url_option()
def admin_forget_person(principal_id: str, fact_ids: Tuple[str, ...], forget_all: bool, reason: str,
                        tenant_id: Optional[str], project_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Forget some (--fact-id) or all (--all) of a person's facts (audited)."""
    if bool(fact_ids) == forget_all:
        raise click.UsageError("Pass --fact-id (one or more) or --all, not both")
    body: Dict[str, Any] = {"reason": reason}
    if forget_all:
        body["all"] = True
    else:
        body["fact_ids"] = list(fact_ids)
    result = api_request("POST", _url(api_url, f"/facts/people/{_id(principal_id)}/forget"),
                         headers=get_api_headers(), params=_scope(tenant_id, project_id), json=body,
                         timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(result)
        return
    click.echo(f"Forgot {result.get('deleted', 0)} fact(s) of {principal_id} "
               f"({result.get('cascaded', 0)} older ones with them)")


@admin_group.group("project")
def project_group() -> None:
    """The project's own facts: every person's turns in the project use them."""


@project_group.command("list")
@click.option("--include-superseded/--current-only", default=False,
              help="Include facts a newer one replaced (default: current only)")
@_scope_options
@json_option(help="Print the response as JSON")
@api_url_option()
def project_list(include_superseded: bool, tenant_id: Optional[str], project_id: Optional[str], as_json: bool,
                 api_url: str) -> None:
    """List the project's facts."""
    params: Dict[str, str] = {**_scope(tenant_id, project_id),
                              "include_superseded": "true" if include_superseded else "false"}
    payload = api_request("GET", _url(api_url, "/facts/project"), headers=get_api_headers(), params=params,
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    _print_facts(payload.get("facts") or [], empty="The project has no facts.")
    click.echo(f"{payload.get('count', 0)} project fact(s) in {payload.get('tenant_id')}/{payload.get('project_id')}")


@project_group.command("remember")
@click.option("--text", required=True, help="The fact, one sentence")
@_new_fact_options
@_scope_options
@json_option(help="Print the response as JSON")
@api_url_option()
def project_remember(text: str, kind: str, subject: Optional[str], entities: Tuple[str, ...],
                     pinned: Optional[bool], tenant_id: Optional[str], project_id: Optional[str], as_json: bool,
                     api_url: str) -> None:
    """Write a project fact (source admin), used as true in every person's turns."""
    body = _fact_body(text, kind.lower(), subject, entities, pinned)
    result = api_request("POST", _url(api_url, "/facts/project"), headers=get_api_headers(),
                         params=_scope(tenant_id, project_id), json=body, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(result)
        return
    _print_write(result, "Remembered project fact")


@project_group.command("forget")
@click.argument("fact_ids", nargs=-1, required=True)
@_scope_options
@json_option(help="Print each response as JSON")
@api_url_option()
def project_forget(fact_ids: Tuple[str, ...], tenant_id: Optional[str], project_id: Optional[str], as_json: bool,
                   api_url: str) -> None:
    """Forget project facts by id."""
    results = []
    for fact_id in fact_ids:
        result = api_request("DELETE", _url(api_url, f"/facts/project/{_id(fact_id)}"), headers=get_api_headers(),
                             params=_scope(tenant_id, project_id), timeout=API_TIMEOUT).json()
        results.append({"fact_id": fact_id, **result})
        if not as_json:
            _print_forget(fact_id, result)
    if as_json:
        emit_json(results)


def _review(action: str, fact_id: str, reason: str, tenant_id: Optional[str], project_id: Optional[str],
            as_json: bool, api_url: str) -> None:
    payload = api_request("POST", _url(api_url, f"/facts/project/{_id(fact_id)}/{action}"), headers=get_api_headers(),
                          params=_scope(tenant_id, project_id), json={"reason": reason}, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(f"{payload.get('id', fact_id)}: {payload.get('status', action)}")


@project_group.command("approve")
@click.argument("fact_id")
@click.option("--reason", default="", help="Why, kept on the audit row")
@_scope_options
@json_option(help="Print the raw response")
@api_url_option()
def project_approve(fact_id: str, reason: str, tenant_id: Optional[str], project_id: Optional[str], as_json: bool,
                    api_url: str) -> None:
    """Approve a project fact a bundle wrote: it becomes current."""
    _review("approve", fact_id, reason, tenant_id, project_id, as_json, api_url)


@project_group.command("reject")
@click.argument("fact_id")
@click.option("--reason", default="", help="Why, kept on the audit row")
@_scope_options
@json_option(help="Print the raw response")
@api_url_option()
def project_reject(fact_id: str, reason: str, tenant_id: Optional[str], project_id: Optional[str], as_json: bool,
                   api_url: str) -> None:
    """Reject a project fact a bundle wrote."""
    _review("reject", fact_id, reason, tenant_id, project_id, as_json, api_url)


@project_group.command("forget-bundle")
@click.argument("bundle_id")
@click.option("--yes", is_flag=True, help="Do not ask")
@_scope_options
@json_option(help="Print the raw response")
@api_url_option()
def project_forget_bundle(bundle_id: str, yes: bool, tenant_id: Optional[str], project_id: Optional[str],
                          as_json: bool, api_url: str) -> None:
    """Forget every project fact one bundle wrote in the project."""
    if not yes:
        click.confirm(f"Forget every project fact bundle {bundle_id!r} wrote?", abort=True)
    payload = api_request("POST", _url(api_url, "/facts/project/forget-bundle"), headers=get_api_headers(),
                          params=_scope(tenant_id, project_id), json={"bundle_id": bundle_id},
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(f"Forgot {payload.get('deleted', 0)} fact(s) of {bundle_id} (cascaded {payload.get('cascaded', 0)})")


@admin_group.group("policy")
def policy_group() -> None:
    """The organization's memory policy."""


@policy_group.command("show")
@click.option("--agent-id", default=None, help="Agent the effective policy is for")
@_scope_options
@json_flag()
@api_url_option()
def policy_show(agent_id: Optional[str], tenant_id: Optional[str], project_id: Optional[str], api_url: str) -> None:
    """Show the stored policy and what it resolves to for a project and agent."""
    params = _scope(tenant_id, project_id)
    if agent_id:
        params["agent_id"] = agent_id
    payload = api_request("GET", _url(api_url, "/policy"), headers=get_api_headers(), params=params,
                          timeout=API_TIMEOUT).json()
    emit_json(payload)


def _load_json_document(value: str, option: str) -> Dict[str, Any]:
    """A JSON object from inline JSON, ``-`` for stdin, or a file path."""
    text = value.strip()
    if text == "-":
        text = sys.stdin.read()
    elif not text.startswith(("{", "[")):
        try:
            with open(value, "r", encoding="utf-8") as handle:
                text = handle.read()
        except OSError as e:
            raise CliError(f"cannot read {option} {value!r}: {e}", kind="input") from e
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError as e:
        raise CliError(f"invalid JSON for {option}: {e}", kind="input",
                       hint="Pass a file path, - for stdin, or an inline JSON object.") from e
    if not isinstance(loaded, dict):
        raise CliError(f"{option} must be a JSON object", kind="input")
    return loaded


@policy_group.command("set")
@click.option("--file", "document", required=True,
              help="The policy document: a JSON file, - for stdin, or inline JSON (replaces the stored policy)")
@_scope_options
@json_flag()
@api_url_option()
def policy_set(document: str, tenant_id: Optional[str], project_id: Optional[str], api_url: str) -> None:
    """Replace the organization's memory policy with a document (``policy show`` prints the current one)."""
    payload = api_request("PUT", _url(api_url, "/policy"), headers=get_api_headers(),
                          params=_scope(tenant_id, project_id), json=_load_json_document(document, "--file"),
                          timeout=API_TIMEOUT).json()
    emit_json(payload)


__all__ = ["memories_group"]
