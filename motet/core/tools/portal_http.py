"""
Motet - Portal HTTP Client

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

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

    # several at once on the same pooled client (a claim's bundle packages)
    answers = portal_request_many("GET", urls, headers=headers, timeout=60.0, concurrency=6)

Notes:
    - Tool ``run`` functions stay sync. Do not convert them to async def.
    - AsyncClients are cached per (event loop, limits) so keep-alive
      connections are reused across calls on the same loop. ``timeout`` and
      ``follow_redirects`` are per-request options, not client state.
    - ``limits`` is omitted when unset; httpx rejects ``limits=None``.
    - ``content`` is the raw body (image URL downloads use this); ``text``
      decodes it on first read, so a binary body costs no decode.
    - ``max_bytes`` streams the body and stops reading there:
      ``content`` is its first ``max_bytes`` bytes (after content-encoding)
      and ``truncated`` says the body went on.
    - ``pinned_addresses`` connects to those addresses, in order, instead of
      resolving the URL's host again: the caller checked them (the HTTP
      tools' address rule), and a name that answers differently a moment
      later cannot move the request. The request still names the host: the
      ``Host`` header, the TLS server name and the certificate check use it.
      The next address is tried only when a connection cannot be opened, at
      most ``PINNED_ADDRESS_TRIES`` in all.
    - ``portal_request_many`` gathers on one loop, so concurrent requests
      share the cached client; each answer is a response or the exception
      its request raised.
    - The cached clients are snapshot-unsafe: a seat's quiesce closes and
      drops them, so a warm restore never reuses a keep-alive connection
      whose peer has since gone (the vault resolve rides this pool).
"""

from __future__ import annotations

import asyncio
import json
import threading
import weakref
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import httpx

from motet.core.utils.async_helpers import run_async_safe


class PortalResponse:
    """Materialized HTTP response (body already read).

    ``text`` is decoded from ``content`` on first read, in ``encoding``: a
    binary body (a 3.4 MB bundle package) is never turned into a string
    nobody reads.
    """

    def __init__(
        self,
        status_code: int,
        headers: Dict[str, str],
        text: Optional[str] = None,
        content: bytes = b"",
        url: str = "",
        method: str = "GET",
        encoding: str = "utf-8",
        truncated: bool = False,
    ) -> None:
        self.status_code = status_code
        self.truncated = truncated
        self.headers = headers
        self._text = text
        self.content = content
        self.url = url
        self.method = method
        self.encoding = encoding

    @property
    def text(self) -> str:
        if self._text is None:
            self._text = self.content.decode(self.encoding, errors="replace")
        return self._text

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


#: How many of a host's checked addresses one pinned request tries.
PINNED_ADDRESS_TRIES = 3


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


async def _send(
    method: str,
    url: str,
    *,
    timeout: float,
    headers: Optional[Mapping[str, str]],
    limits: Optional[httpx.Limits],
    follow_redirects: bool,
    max_bytes: Optional[int] = None,
    pinned_addresses: Optional[Sequence[str]] = None,
    **kwargs: Any,
) -> PortalResponse:
    if not pinned_addresses:
        return await _send_once(method, url, timeout=timeout, headers=headers, limits=limits,
                                follow_redirects=follow_redirects, max_bytes=max_bytes, **kwargs)
    if follow_redirects:
        raise ValueError("a pinned request does not follow redirects: the next address has not been checked")
    named = httpx.URL(url)
    pinned_headers = {**dict(headers or {}), "Host": named.netloc.decode("ascii")}
    extensions = dict(kwargs.pop("extensions", None) or {})
    if named.scheme == "https":
        extensions["sni_hostname"] = named.host
    failure: Optional[Exception] = None
    for address in list(pinned_addresses)[:PINNED_ADDRESS_TRIES]:
        try:
            response = await _send_once(method, str(named.copy_with(host=address)), timeout=timeout,
                                        headers=pinned_headers, limits=limits, follow_redirects=False,
                                        max_bytes=max_bytes, extensions=extensions, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            failure = exc  # no connection on this address: the next one the caller checked
            continue
        response.url = url
        return response
    assert failure is not None
    raise failure


async def _send_once(
    method: str,
    url: str,
    *,
    timeout: float,
    headers: Optional[Mapping[str, str]],
    limits: Optional[httpx.Limits],
    follow_redirects: bool,
    max_bytes: Optional[int] = None,
    **kwargs: Any,
) -> PortalResponse:
    client = _get_client(limits)
    truncated = False
    if max_bytes is None:
        response = await client.request(
            method,
            url,
            headers=headers,
            timeout=timeout,
            follow_redirects=follow_redirects,
            **kwargs,
        )
        body = await response.aread()
    else:
        request = client.build_request(method, url, headers=headers, timeout=timeout, **kwargs)
        response = await client.send(request, stream=True, follow_redirects=follow_redirects)
        try:
            chunks: List[bytes] = []
            size = 0
            stream = response.aiter_bytes()
            async for chunk in stream:
                chunks.append(chunk)
                size += len(chunk)
                if size >= max_bytes:
                    truncated = size > max_bytes or await _more_follows(stream)
                    break
            body = b"".join(chunks)[:max_bytes]
        finally:
            await response.aclose()
    return PortalResponse(
        status_code=response.status_code,
        headers=dict(response.headers),
        content=body,
        url=str(response.request.url) if response.request else url,
        method=method,
        encoding=response.encoding or "utf-8",
        truncated=truncated,
    )


async def _more_follows(stream: AsyncIterator[bytes]) -> bool:
    """True when a body read exactly to its cap has more bytes after it."""
    async for chunk in stream:
        if chunk:
            return True
    return False


def portal_request(
    method: str,
    url: str,
    *,
    timeout: float = 10.0,
    headers: Optional[Mapping[str, str]] = None,
    limits: Optional[httpx.Limits] = None,
    follow_redirects: bool = False,
    max_bytes: Optional[int] = None,
    pinned_addresses: Optional[Sequence[str]] = None,
    **kwargs: Any,
) -> PortalResponse:
    """GET/POST (and other methods) that await on a command portal.

    ``max_bytes`` caps the body read; ``pinned_addresses`` are the addresses to connect to in place of
    resolving the host again.
    """
    response: PortalResponse = run_async_safe(_send(method, url, timeout=timeout, headers=headers, limits=limits,
                                                    follow_redirects=follow_redirects, max_bytes=max_bytes,
                                                    pinned_addresses=pinned_addresses, **kwargs))
    return response


def portal_request_many(
    method: str,
    urls: Sequence[str],
    *,
    timeout: float = 10.0,
    headers: Optional[Mapping[str, str]] = None,
    concurrency: int = 4,
) -> List[Union[PortalResponse, BaseException]]:
    """``method`` on each of ``urls`` at once, at most ``concurrency`` in flight, on the one pooled client.

    One answer per URL, in order: the response, or the exception that
    request raised (the others still finish). Threads would each open their
    own loop and so their own client and TLS connections; this keeps the
    pool the single requests use.
    """

    async def _all() -> List[Union[PortalResponse, BaseException]]:
        gate = asyncio.Semaphore(max(1, concurrency))

        async def _one(url: str) -> PortalResponse:
            async with gate:
                return await _send(method, url, timeout=timeout, headers=headers, limits=None,
                                   follow_redirects=False)

        # An exception is that URL's answer; the caller decides per URL.
        return list(await asyncio.gather(*(_one(url) for url in urls), return_exceptions=True))

    answers: List[Union[PortalResponse, BaseException]] = run_async_safe(_all())
    return answers


# --- snapshot hygiene ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


async def _drop_for_snapshot() -> bool:
    """Close and forget every cached client; a restored seat opens fresh connections."""
    with _clients_lock:
        held = [(loop, list(per_loop.values())) for loop, per_loop in _clients.items()]
        _clients.clear()
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    for loop, clients in held:
        for client in clients:
            if getattr(client, "is_closed", False):
                continue
            try:
                if loop is current:
                    await client.aclose()
                elif loop.is_running() and not loop.is_closed():
                    asyncio.run_coroutine_threadsafe(client.aclose(), loop)
            except Exception:  # a dead socket must not keep the rest frozen in
                continue
    return any(clients for _, clients in held)


register_snapshot_unsafe("portal_http", _drop_for_snapshot)
