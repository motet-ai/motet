"""
Motet - Docs CLI: the developer onboarding docs

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-09

Description:
    ``motet docs`` reads the developer onboarding docs the API serves
    (``/api/v1/developer-docs``): ``list`` shows every page by section,
    ``search`` finds pages by words, and ``get`` prints a page's markdown
    (or writes it to a file). The docs are the stack's own version, so a
    bundle author reads the pages that match the runtime they deploy to.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet docs list [--json]
    motet docs search "memory policy" [--json]
    motet docs get sdk-reference [--out sdk.md]

Notes:
    - ``search`` ANDs its words; a query under two characters finds nothing.
    - ``get`` prints raw markdown on stdout; ``--out`` writes the file instead.
"""

from __future__ import annotations

from typing import Any, Dict, Optional
from urllib.parse import quote

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 60


def _url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/developer-docs{suffix}"


@click.group("docs")
def docs_group() -> None:
    """Docs: the developer onboarding docs this stack serves."""


@docs_group.command("list")
@json_option(help="Print the raw response")
@api_url_option()
def list_docs(as_json: bool, api_url: str) -> None:
    """List every doc by section."""
    payload: Dict[str, Any] = api_request("GET", _url(api_url), headers=get_api_headers(), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(f"Developer docs, version {payload.get('version', '?')}")
    section = None
    for item in payload.get("items") or []:
        if item.get("section") != section:
            section = item.get("section")
            click.echo(f"\n[{section}]")
        click.echo(f"  {item.get('id'):<40} {item.get('title')}")


@docs_group.command("search")
@click.argument("q")
@json_option(help="Print the raw response")
@api_url_option()
def search_docs(q: str, as_json: bool, api_url: str) -> None:
    """Find docs whose text has every word of Q."""
    payload = api_request(
        "GET", _url(api_url, "/search"), headers=get_api_headers(), params={"q": q}, timeout=API_TIMEOUT
    ).json()
    if as_json:
        emit_json(payload)
        return
    hits = payload.get("items") or []
    if not hits:
        click.echo(f"No docs match {q!r}.")
        return
    for hit in hits:
        where = f" › {hit['heading']}" if hit.get("heading") else ""
        click.echo(f"{hit.get('id'):<40} {hit.get('title')}{where}")
        if hit.get("snippet"):
            click.echo(f"    {hit['snippet']}")
    click.echo(f"{len(hits)} hit(s)")


@docs_group.command("get")
@click.argument("doc_id")
@click.option("--out", type=click.Path(dir_okay=False), default=None, help="Write the markdown here instead of stdout")
@json_option(help="Print {\"id\", \"content\"} instead of the markdown")
@api_url_option()
def get_doc(doc_id: str, out: Optional[str], as_json: bool, api_url: str) -> None:
    """Print a doc's markdown."""
    response = api_request(
        "GET", _url(api_url, f"/{quote(doc_id, safe='')}"), headers=get_api_headers(), timeout=API_TIMEOUT
    )
    text = response.text
    if as_json:
        emit_json({"id": doc_id, "content": text})
        return
    if out:
        with open(out, "w", encoding="utf-8") as handle:
            handle.write(text)
        click.echo(f"Wrote {out}")
        return
    click.echo(text, nl=not text.endswith("\n"))
