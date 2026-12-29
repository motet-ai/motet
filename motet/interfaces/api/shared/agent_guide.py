"""
Motet - Signed-Out Guide for Agents and Programs

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    What a stack tells a reader who is not signed in: the text of
    ``/llms.txt`` and the address ``/help`` redirects to. Chat Explorer and
    Manage are JavaScript apps behind a sign-in, so a program or an AI agent
    that fetches them reads nothing. ``/llms.txt`` is a short Markdown page
    that says what answers at this address, where the documentation is, and
    how a program signs in.

Dependencies:
    - urllib.parse: checks that the documentation address is an http(s) URL

Usage:
    from motet.interfaces.api.shared.agent_guide import docs_address, llms_text

    docs = docs_address(get_config().docs_url)
    body = llms_text(base_url="https://my.example.com", docs_url=docs,
                     serves_chat=True, serves_manage=True)

Notes:
    - The documentation address comes from ``MOTET_DOCS_URL``; a value that
      is not an http(s) URL is refused and the default is used, so ``/help``
      never redirects to another scheme
    - The text names no organization, person or version: it is served
      without a sign-in
"""

from __future__ import annotations

from urllib.parse import urlsplit

import structlog

logger = structlog.get_logger(__name__)

DEFAULT_DOCS_URL = "https://docs.motet.dev"


def docs_address(configured: str | None) -> str:
    """The documentation address to link to: ``configured`` when it is an http(s) URL, else the default."""
    value = (configured or "").strip().rstrip("/")
    if not value:
        return DEFAULT_DOCS_URL
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        logger.warning("docs_url_refused", reason="not an http(s) URL", fallback=DEFAULT_DOCS_URL)
        return DEFAULT_DOCS_URL
    return value


def llms_text(*, base_url: str, docs_url: str, serves_chat: bool, serves_manage: bool) -> str:
    """The Markdown body of ``/llms.txt`` for the stack at ``base_url``."""
    base = base_url.rstrip("/")
    lines = [
        "# Motet",
        "",
        "> This address runs Motet, which runs an organization's AI agents. "
        "The apps and the API need a sign-in; this page and the documentation do not.",
        "",
        "## Documentation",
        "",
        f"- [Every documentation page]({docs_url}/llms.txt): the index for agents, each page as Markdown",
        f"- [Documentation]({docs_url}): the same pages for people",
        "",
        "## At this address",
        "",
    ]
    if serves_chat:
        lines.append(f"- [Chat]({base}/chat): talk to the organization's agents (sign-in, runs in a browser)")
    if serves_manage:
        lines.append(f"- [Manage]({base}/manage): an organization's admin pages (sign-in, runs in a browser)")
    lines += [
        f"- [API reference]({base}/docs): every route, from [the OpenAPI description]({base}/openapi.json)",
        f"- API: `{base}/api/v1/`",
        "",
        "## Signing in as a program",
        "",
        "- Send `Authorization: Bearer <token>` on every API call. The token is a service account token "
        "(`sa_...`) or a JWT from the organization's sign-in.",
        "- An admin of the organization creates a service account in Manage. This page cannot give you one.",
        "- The SDK and the `motet` command: `pip install motet-ai`.",
        "",
    ]
    return "\n".join(lines)


__all__ = ["DEFAULT_DOCS_URL", "docs_address", "llms_text"]
