"""
Motet - Tenant-Chosen Endpoint URLs

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    The checks every URL a tenant chooses passes before Motet connects to
    it: a provider key's ``base_url`` and a remote MCP server's URL. The
    shape (``https``, no credentials, a host, no fragment, and no query
    unless the caller allows one) and every address the host resolves to
    (public only: ``motet_sdk.process.egress_proxy.refused_address``).

    A remote MCP server's URL may carry a query (``allow_query``): the
    bridge posts to the URL as given, and a server reads its settings
    there (Supabase's ``?read_only=true&project_ref=...``). A parameter
    whose name reads as a credential (``query_credential_names``: key,
    token, secret, password, auth, signature and the like) is still
    refused, since the URL is stored and shown, never sealed; such a
    server signs in with a key, which the vault holds.

    A check at save time is not enough on its own, since the name can
    resolve elsewhere by the time of the connect. ``pinned_session`` builds
    an ``aiohttp`` session whose resolver checks each answer at connect
    time and hands the connector only the addresses it checked, so a
    rebinding answer is never dialled. The URL keeps its host name, so TLS
    verifies the name and ``Host`` names it.

Dependencies:
    - motet_sdk.process.egress_proxy: destination_refusal / refused_address, the public-address rule
    - aiohttp: the session and its resolver interface

Usage:
    from motet.core.security.endpoint_urls import endpoint_url_refusal, pinned_session

    why = endpoint_url_refusal("https://mcp.linear.app/mcp")   # None, or the reason
    why = endpoint_url_refusal("https://mcp.supabase.com/mcp?read_only=true", allow_query=True)   # None
    async with pinned_session() as session:
        async with session.post(url, json=payload, allow_redirects=False) as response:
            ...

Notes:
    - ``allow_private`` (a local stack's own servers only) accepts ``http``
      and private, loopback and link-local addresses; the shape rules other
      than the scheme still hold.
    - The resolver refuses a host when any address it resolves to is
      refused, not only the first, so a mixed answer is refused as a whole.
    - A refused connect raises ``EndpointRefused`` (an ``OSError``), which
      ``aiohttp`` reports as a ``ClientConnectorError`` naming the reason.
    - ``aiohttp`` does not resolve an address literal, so a URL whose host
      is an address is held to the rule by ``endpoint_url_refusal`` only;
      check the URL before the first connect.
"""

from __future__ import annotations

import asyncio
import socket
import re
from typing import Any, Callable, List, Optional
from urllib.parse import parse_qsl, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult


# The words of a query parameter's name that make it read as a credential (``x-api-key``, ``access_token``).
_CREDENTIAL_WORDS = frozenset({
    "key", "apikey", "token", "secret", "password", "passwd", "pwd", "auth", "authorization", "credential",
    "credentials", "sig", "signature", "bearer", "jwt", "session", "sessionid", "cookie",
})


class EndpointRefused(OSError):
    """A connect the pinned resolver refused, with the reason."""


def credential_like_name(name: str) -> bool:
    """Whether a name reads as a credential: a word of it (split on ``_ - .``) is one, or the whole name joined is."""
    words = {w for w in re.split(r"[_\-.\s]+", (name or "").lower()) if w}
    return bool(words & _CREDENTIAL_WORDS) or (name or "").lower().replace("-", "").replace("_", "") in _CREDENTIAL_WORDS


def query_credential_names(query: str) -> List[str]:
    """The query parameters whose names read as a credential (``credential_like_name``)."""
    return sorted({name for name, _value in parse_qsl(query or "", keep_blank_values=True)
                   if credential_like_name(name)})


def endpoint_url_refusal(
    url: str,
    *,
    allow_private: bool = False,
    allow_query: bool = False,
    resolve: bool = True,
    resolver: Callable[..., Any] = socket.getaddrinfo,
) -> Optional[str]:
    """Why a tenant-chosen endpoint is refused, or None: https, no credentials, every resolved address public.

    ``allow_query`` accepts a query whose parameter names do not read as a credential.
    """
    from motet_sdk.process.egress_proxy import destination_refusal

    text = (url or "").strip()
    if not text:
        return "the endpoint is empty"
    try:
        parts = urlsplit(text)
        port = parts.port or (80 if parts.scheme == "http" else 443)
    except ValueError as exc:
        return f"the endpoint is not a URL ({exc})"
    schemes = ("https", "http") if allow_private else ("https",)
    if parts.scheme not in schemes:
        return "the endpoint must use https"
    if parts.username or parts.password or "@" in (parts.netloc or ""):
        return "the endpoint must not carry credentials"
    host = parts.hostname or ""
    if not host:
        return "the endpoint names no host"
    if parts.fragment:
        return "the endpoint must not carry a fragment"
    if parts.query and not allow_query:
        return "the endpoint must not carry a query"
    secrets = query_credential_names(parts.query)
    if secrets:
        return (f"the URL's query names a credential ({', '.join(secrets)}): the URL is stored and shown, so "
                "sign in with a key instead, which the vault holds")
    if not resolve or allow_private:
        return None
    refusal, _addresses = destination_refusal(host, port, resolve=resolver)
    return refusal


class PinnedResolver(AbstractResolver):
    """Resolves a host and returns only addresses it checked as public; refuses the host otherwise."""

    def __init__(self, *, allow_private: bool = False,
                 resolve: Optional[Callable[..., Any]] = None) -> None:
        self._allow_private = allow_private
        self._resolve = resolve

    async def _getaddrinfo(self, host: str, port: int, family: int) -> List[Any]:
        if self._resolve is not None:
            return list(self._resolve(host, port, family=family, type=socket.SOCK_STREAM))
        loop = asyncio.get_running_loop()
        return await loop.getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM)

    async def resolve(self, host: str, port: int = 0,
                      family: socket.AddressFamily = socket.AF_INET) -> List[ResolveResult]:
        from motet_sdk.process.egress_proxy import refused_address

        try:
            infos = await self._getaddrinfo(host, port, family)
        except (OSError, UnicodeError) as exc:
            raise EndpointRefused(f"{host!r} does not resolve ({exc})") from exc
        results: List[ResolveResult] = []
        for fam, _type, proto, _canon, sockaddr in infos:
            address = str(sockaddr[0])
            if not self._allow_private:
                try:
                    why = refused_address(address)
                except ValueError:
                    why = "not an address"
                if why:
                    raise EndpointRefused(f"{host!r} resolves to a non-public address ({address}, {why})")
            results.append(ResolveResult(hostname=host, host=address, port=int(sockaddr[1]), family=fam,
                                         proto=proto, flags=socket.AI_NUMERICHOST))
        if not results:
            raise EndpointRefused(f"{host!r} does not resolve")
        return results

    async def close(self) -> None:
        return None


def pinned_session(*, allow_private: bool = False, resolve: Optional[Callable[..., Any]] = None,
                   connect_timeout_seconds: float = 10.0) -> aiohttp.ClientSession:
    """An ``aiohttp`` session that dials only addresses its resolver checked; no proxy from the environment."""
    connector = aiohttp.TCPConnector(resolver=PinnedResolver(allow_private=allow_private, resolve=resolve),
                                     use_dns_cache=False)
    return aiohttp.ClientSession(connector=connector, trust_env=False,
                                 timeout=aiohttp.ClientTimeout(total=None, sock_connect=connect_timeout_seconds))


__all__ = ["EndpointRefused", "PinnedResolver", "credential_like_name", "endpoint_url_refusal", "pinned_session",
           "query_credential_names"]
