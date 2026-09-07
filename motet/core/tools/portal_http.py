"""
Motet - Portal HTTP Client

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-03

Description:
    Sync-looking HTTP helper for builtin tools. Uses httpx.AsyncClient and
    run_async_safe so a Taskiq command portal can await the request instead
    of blocking the worker loop with httpx.Client.

Dependencies:
    - httpx: AsyncClient
    - motet.core.utils.async_helpers: run_async_safe

Usage:
    from motet.core.tools.portal_http import portal_request

    resp = portal_request("GET", url, timeout=10.0)
    resp.raise_for_status()
    data = resp.json()

Notes:
    - Tool ``run`` functions stay sync. Do not convert them to async def.
    - AsyncClients are cached per (event loop, limits) so keep-alive
      connections are reused across calls on the same loop. ``timeout`` and
      ``follow_redirects`` are per-request options, not client state.
    - ``limits`` is omitted when unset; httpx rejects ``limits=None``.
    - ``content`` is the raw body (image URL downloads use this).
"""

from __future__ import annotations

import asyncio
import json
import threading
import weakref
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

import httpx

from motet.core.utils.async_helpers import run_async_safe


@dataclass
class PortalResponse:
    """Materialized HTTP response (body already read)."""

    status_code: int
    headers: Dict[str, str]
    text: str
    content: bytes = b""
    url: str = ""
    method: str = "GET"

    def json(self) -> Any:
        return json.loads(self.text)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request(self.method or "GET", self.url or "https://invalid.local/")
            response = httpx.Response(
                self.status_code,
                request=request,
                content=self.content or self.text.encode(),
            )
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code} for {self.method} {self.url or 'request'}",
                request=request,
                response=response,
            )


# AsyncClients are bound to the loop that opened their connections, so cache
# per event loop (WeakKeyDictionary drops entries when a loop is collected)
# and per limits configuration. The lock guards map access only.
_clients_lock = threading.Lock()
_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[Any, httpx.AsyncClient]]" = (
    weakref.WeakKeyDictionary()
)


def _limits_key(limits: Optional[httpx.Limits]) -> Optional[Tuple[Any, ...]]:
    if limits is None:
        return None
    return (
        limits.max_connections,
        limits.max_keepalive_connections,
        limits.keepalive_expiry,
    )


def _get_client(limits: Optional[httpx.Limits]) -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    key = _limits_key(limits)
    with _clients_lock:
        per_loop = _clients.get(loop)
        if per_loop is None:
            per_loop = {}
            _clients[loop] = per_loop
        client = per_loop.get(key)
        if client is None or client.is_closed:
            client_kwargs: Dict[str, Any] = {}
            if limits is not None:
                client_kwargs["limits"] = limits
            client = httpx.AsyncClient(**client_kwargs)
            per_loop[key] = client
        return client


def reset_portal_http_clients() -> None:
    """Drop cached AsyncClients (unit tests that swap loops or stubs)."""
    with _clients_lock:
        _clients.clear()


def portal_request(
    method: str,
    url: str,
    *,
    timeout: float = 10.0,
    headers: Optional[Mapping[str, str]] = None,
    limits: Optional[httpx.Limits] = None,
    follow_redirects: bool = False,
    **kwargs: Any,
) -> PortalResponse:
    """GET/POST (and other methods) that await on a command portal."""

    async def _do() -> PortalResponse:
        client = _get_client(limits)
        response = await client.request(
            method,
            url,
            headers=headers,
            timeout=timeout,
            follow_redirects=follow_redirects,
            **kwargs,
        )
        body = await response.aread()
        return PortalResponse(
            status_code=response.status_code,
            headers=dict(response.headers),
            text=response.text,
            content=body,
            url=str(response.request.url) if response.request else url,
            method=method,
        )

    return run_async_safe(_do())
