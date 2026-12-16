"""
Motet - Cases CLI: an admin's reason given once for a piece of work

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet cases`` is an organization admin's surface for cases
    (``/api/v1/cases``): open one with a name, a reason and the people (or
    the project) it covers, list the open and recently ended ones, show
    one, renew it (its holder) and close it. While a case is open its
    holder opens the covered people's private files and memories without
    giving a reason each time; every read is recorded under the case.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet cases open --name "Departure: Ada" --reason "HR ticket 88" --person ada [--days 7]
    motet cases open --name "Project audit" --reason "Quarterly review" --project default
    motet cases ls [--person ada] [--json]
    motet cases show <case_id>
    motet cases search <case_id> "the boat" [--kind conversations]
    motet cases renew <case_id> --days 7
    motet cases close <case_id>

Notes:
    - ``--tenant-id`` / ``--project-id`` are the Manage scope; omitted, the
      API uses your own organization and project.
    - An organization whose admin data access is off opens and renews no
      case (403).
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 60


def _url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/cases{suffix}"


def _scope(tenant_id: Optional[str], project_id: Optional[str]) -> Dict[str, str]:
    params: Dict[str, str] = {}
    if tenant_id:
        params["tenant_id"] = tenant_id
    if project_id:
        params["project_id"] = project_id
    return params


def _scope_options(fn: Any) -> Any:
    fn = click.option("--project-id", default=None, help="Project (Manage scope); default your own")(fn)
    return click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")(fn)


def _line(case: Dict[str, Any]) -> str:
    covers = ", ".join(case.get("people") or []) or f"project {case.get('project_id')}"
    state = "open" if case.get("open") else ("ended" if case.get("access", True) else "no access")
    end = (case.get("ended_at") or case.get("ends_at") or "")[:10]
    mine = " (yours)" if case.get("yours") else ""
    diag = case.get("diagnostics") or {}
    diagnostics = ""
    if diag:
        where = f"project {diag.get('project_id')}" if diag.get("project_id") else "the organization"
        diagnostics = (f"  diagnostics of {where} until {(diag.get('ends_at') or '')[:16]}" if diag.get("open")
                       else "  diagnostics ended")
    return f"{case.get('case_id')}  {state:<5}  until {end}  {case.get('name')}{mine}  covers {covers}{diagnostics}"


@click.group("cases")
def cases_group() -> None:
    """Cases: open, list, renew and close an admin's cases, and their diagnostics part (organization admins)."""


@cases_group.command("ls")
@click.option("--person", "subject_id", default=None, help="Only the open cases that cover this person")
@_scope_options
@json_option(help="Print the raw response")
@api_url_option()
def list_cases(subject_id: Optional[str], tenant_id: Optional[str], project_id: Optional[str], as_json: bool,
               api_url: str) -> None:
    """List open cases and those ended in the last 30 days."""
    params = _scope(tenant_id, project_id)
    if subject_id:
        params["subject_id"] = subject_id
    payload = api_request("GET", _url(api_url), headers=get_api_headers(), params=params,
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    cases = payload.get("cases") or []
    click.echo(f"Admin data access in {payload.get('tenant_id')}: {payload.get('admin_data_access')}")
    if not cases:
        click.echo("No cases.")
        return
    for case in cases:
        click.echo(_line(case))


@cases_group.command("open")
@click.option("--name", required=True, help="What the work is")
@click.option("--reason", required=True, help="Why the covered people's data is read (5-500 characters)")
@click.option("--person", "people", multiple=True, help="A person the case covers (repeat for several)")
@click.option("--project", "covered_project", default=None, help="Cover everyone in this project instead")
@click.option("--days", type=int, default=7, show_default=True, help="How long its access part lasts (1-30)")
@click.option("--no-access", is_flag=True, help="No access part: a diagnostics-only case (with --diagnostics-hours)")
@click.option("--diagnostics-hours", type=int, default=None,
              help="Also record every command in its scope for this many hours (1-168); allowed under off")
@_scope_options
@json_option(help="Print the raw response")
@api_url_option()
def open_case(name: str, reason: str, people: Tuple[str, ...], covered_project: Optional[str], days: int,
              no_access: bool, diagnostics_hours: Optional[int], tenant_id: Optional[str], project_id: Optional[str],
              as_json: bool, api_url: str) -> None:
    """Open a case covering named people or a project: access, diagnostics or both."""
    body: Dict[str, Any] = {"name": name, "reason": reason, "people": list(people), "days": days,
                            "access": not no_access}
    if diagnostics_hours is not None:
        body["diagnostics_hours"] = diagnostics_hours
    if covered_project:
        body["project_id"] = covered_project
    payload = api_request("POST", _url(api_url), headers=get_api_headers(), params=_scope(tenant_id, project_id),
                          json=body, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(f"Opened {_line(payload)}")


@cases_group.command("show")
@click.argument("case_id")
@_scope_options
@json_option(help="Print the raw response")
@api_url_option()
def show_case(case_id: str, tenant_id: Optional[str], project_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Show one case."""
    payload = api_request("GET", _url(api_url, f"/{case_id}"), headers=get_api_headers(),
                          params=_scope(tenant_id, project_id), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(_line(payload))
    click.echo(f"Reason: {payload.get('reason')}")


@cases_group.command("search")
@click.argument("case_id")
@click.argument("query")
@click.option("--kind", type=click.Choice(["files", "conversations"]), default="files", show_default=True)
@_scope_options
@json_option(help="Print the raw response")
@api_url_option()
def search_case(case_id: str, query: str, kind: str, tenant_id: Optional[str], project_id: Optional[str],
                as_json: bool, api_url: str) -> None:
    """Search the covered people's files or conversations (names, pages, dates; never content)."""
    payload = api_request("POST", _url(api_url, f"/{case_id}/search"), headers=get_api_headers(),
                          params=_scope(tenant_id, project_id), json={"query": query, "kind": kind},
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    for f in payload.get("files") or []:
        pages = f" pages {', '.join(str(p) for p in f['pages'])}" if f.get("pages") else ""
        click.echo(f"  {f['artifact_id']}  {f['file']}  ({f['owner_id']}){pages}")
    for c in payload.get("conversations") or []:
        click.echo(f"  {c['conversation_id']}  ({c['owner_id']})  {', '.join(c.get('dates') or [])}")
    click.echo(f"Searched {len(payload.get('people_searched') or [])} people.")


@cases_group.command("renew")
@click.argument("case_id")
@click.option("--days", type=int, default=7, show_default=True, help="Days from now until it ends (1-30)")
@_scope_options
@api_url_option()
def renew_case(case_id: str, days: int, tenant_id: Optional[str], project_id: Optional[str], api_url: str) -> None:
    """Renew an open case you hold."""
    payload = api_request("POST", _url(api_url, f"/{case_id}/renew"), headers=get_api_headers(),
                          params=_scope(tenant_id, project_id), json={"days": days}, timeout=API_TIMEOUT).json()
    click.echo(f"Renewed {_line(payload)}")


@cases_group.command("close")
@click.argument("case_id")
@_scope_options
@api_url_option()
def close_case(case_id: str, tenant_id: Optional[str], project_id: Optional[str], api_url: str) -> None:
    """Close an open case now (both its parts)."""
    payload = api_request("POST", _url(api_url, f"/{case_id}/close"), headers=get_api_headers(),
                          params=_scope(tenant_id, project_id), timeout=API_TIMEOUT).json()
    click.echo(f"Closed {_line(payload)}")


@cases_group.command("diagnostics")
@click.argument("case_id")
@click.option("--hours", type=int, default=24, show_default=True, help="Hours from now (1-168)")
@_scope_options
@api_url_option()
def renew_diagnostics(case_id: str, hours: int, tenant_id: Optional[str], project_id: Optional[str],
                      api_url: str) -> None:
    """Add a diagnostics part to an open case, or renew it (its holder): record every command in its scope."""
    payload = api_request("POST", _url(api_url, f"/{case_id}/diagnostics"), headers=get_api_headers(),
                          params=_scope(tenant_id, project_id), json={"hours": hours}, timeout=API_TIMEOUT).json()
    click.echo(f"Diagnostics {_line(payload)}")


@cases_group.command("end-diagnostics")
@click.argument("case_id")
@_scope_options
@api_url_option()
def end_diagnostics(case_id: str, tenant_id: Optional[str], project_id: Optional[str], api_url: str) -> None:
    """End a case's diagnostics part now; what it recorded is kept seven days."""
    payload = api_request("POST", _url(api_url, f"/{case_id}/diagnostics/end"), headers=get_api_headers(),
                          params=_scope(tenant_id, project_id), timeout=API_TIMEOUT).json()
    click.echo(f"Ended diagnostics: {_line(payload)}")
