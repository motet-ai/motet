"""
Motet - HTTP POST Tool

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    HTTP POST tool for the Motet distributed framework.
    Provides a sync ``run`` that awaits ``httpx.AsyncClient`` on a Taskiq
    command portal so the worker loop is not stuck on the request.

    The response body is read up to ``HTTP_POST_MAX_BYTES`` (1,000,000);
    past that the read stops. The result shows the first 5,000 characters
    of the body and says ``truncated`` whenever that is not all of it.

Dependencies:
    - motet.core.tools.portal_http: portal-aware HTTP with a byte cap
    - motet.core.security.egress: egress_destination, the domain lists and the public-address rule
    - pydantic: Data validation and model definitions
    - typing: Type hints and annotations
    - Tool registry and protocol system

Usage:
    from motet.core.tools.builtin.http_post import run

    # POST data (registered as core.http_post by register())
    result = run({
        "url": "https://api.example.com/data",
        "data": {"key": "value"},
        "timeout": 30
    })

Notes:
    - Tool ``run`` stays sync. The POST awaits on a command portal.
    - The address passes ``egress_destination`` first (the domain lists,
      and public addresses only unless the stack allows private ones), and
      the request connects to the addresses that were checked; an error in
      the check refuses the request
    - A POST does not follow redirects
    - Integrates with tool registry and protocol system
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import httpx
from pydantic import BaseModel, Field

from ...security.egress import egress_destination
from ...constants import HTTP_MAX_CONNECTIONS, HTTP_MAX_KEEPALIVE_CONNECTIONS
from ..protocol import err
from ..registry import ToolRegistry
from ..portal_http import portal_request


HTTP_LIMITS = httpx.Limits(max_connections=HTTP_MAX_CONNECTIONS, max_keepalive_connections=HTTP_MAX_KEEPALIVE_CONNECTIONS)

#: The most bytes read of one response body. The result shows 5,000 characters,
#: so this bounds only the worker's memory.
HTTP_POST_MAX_BYTES = 1_000_000
#: Characters of the body the result shows.
HTTP_POST_SHOWN_CHARS = 5000


class Params(BaseModel):
    """The URL, the body to send, and how long to wait."""

    url: str = Field(..., description="Absolute http(s) URL to POST to.")
    data: Optional[Dict[str, Any]] = Field(
        default=None, description="Form fields, sent as application/x-www-form-urlencoded. Omit when sending json_body."
    )
    json_body: Optional[Dict[str, Any]] = Field(
        default=None, description="JSON object to send as the request body (application/json). Omit when sending data."
    )
    timeout: float = Field(default=10, ge=0.1, le=60, description="Seconds to wait for the response (0.1-60, default 10).")


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """HTTP POST. Awaits the Taskiq loop when a command portal is open."""
    url = params.get("url")
    data = params.get("data")
    json_body = params.get("json_body")
    timeout = float(params.get("timeout", 10))
    if not url:
        return err("url is required")
    refusal, addresses = egress_destination(url, tool_name="core.http_post")
    if refusal:
        return err(refusal)
    headers = {"User-Agent": "imf-bot/0.1"}
    try:
        from structlog.contextvars import get_contextvars  # type: ignore
        ctx = get_contextvars() or {}
        trace_id = ctx.get("trace_id")
    except Exception:
        trace_id = None
    if trace_id:
        headers["X-Trace-Id"] = str(trace_id)
    r = portal_request(
        "POST",
        url,
        headers=headers,
        timeout=timeout,
        limits=HTTP_LIMITS,
        data=data,
        json=json_body,
        max_bytes=HTTP_POST_MAX_BYTES,
        pinned_addresses=addresses or None,
    )
    text = r.text
    out: Dict[str, Any] = {"status": r.status_code, "headers": r.headers, "text": text[:HTTP_POST_SHOWN_CHARS]}
    if getattr(r, "truncated", False) or len(text) > HTTP_POST_SHOWN_CHARS:
        out["truncated"] = True  # the caller does not have the whole body
    return out


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.http_post",
        description=(
            "Send an HTTP POST with a form (data) or JSON (json_body) body. A "
            "POST can change state on the remote server (submit, create, "
            "trigger), so use it only when the user asked for that action or "
            "the API documents POST for a read. Do not use it to read a page; "
            "use core.http_get or core.http_get_browser. Returns the status "
            "code, response headers and the first 5,000 characters of the body."
        ),
        func=run,
        tool_schema=Params,
        triggers=["http_post:"],
        priority=4,
        estimate_tokens=lambda _: 100,
        category="http",
        # and do not include in system context unless explicitly enabled
        presentation={"activity": "Sending a web request"},
    )


__all__ = ["register"]


