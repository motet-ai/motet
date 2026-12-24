"""
Motet - Model Endpoint Connections

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    The HTTP client a call to a model endpoint goes through. Someone who is
    not Motet chose the address, so where the client connects is checked at
    the connect itself, by the rule in ``endpoint_addresses``, and only a
    checked address is dialled, ``http`` to a listed private address alone. Redirects are not followed, since the next
    address would be the server's choice.

Dependencies:
    - httpx2 / httpcore2: the HTTP library the OpenAI SDK sends through
    - motet.core.models.endpoint_addresses: which addresses may be dialled

Usage:
    client = guarded_http_client(ranges, timeout=120.0)
    AsyncOpenAI(api_key=key, base_url=url, http_client=client)

Notes:
    - Only the model adapters import this: the HTTP library is in the worker
      image and not in the API's or the platform worker's.
    - TLS still verifies the URL's host name; only the dialled address is
      chosen here.
    - A proxy from the environment is not used: it would choose the address.
"""

from __future__ import annotations

import asyncio
import socket
from typing import Any, Callable, Optional, Sequence

import httpcore2
import httpx2
import structlog
from httpcore2._backends.auto import AutoBackend

from motet.core.models.endpoint_addresses import AddressRefused, PrivateRange, checked_addresses

logger = structlog.get_logger(__name__)


class EndpointAddressRefused(httpcore2.ConnectError, AddressRefused):
    """A connect refused because of where it would go; the message says why."""


class _CheckedBackend(AutoBackend):
    """Resolves at the connect and dials only an address that passed the check."""

    def __init__(self, ranges: Sequence[PrivateRange], resolver: Optional[Callable[..., Any]] = None, *,
                 plaintext: bool = False) -> None:
        self._ranges = tuple(ranges)
        self._resolver = resolver
        self._plaintext = plaintext

    async def _resolve(self, host: str, port: int) -> Sequence[Any]:
        if self._resolver is not None:
            return list(self._resolver(host, port, type=socket.SOCK_STREAM))
        return await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)

    async def connect_tcp(self, host: str, port: int, timeout: Optional[float] = None,
                          local_address: Optional[str] = None, socket_options: Any = None) -> Any:
        try:
            infos = await self._resolve(host, port)
        except (OSError, UnicodeError) as exc:
            raise httpcore2.ConnectError(f"{host!r} does not resolve ({exc})") from exc
        why, addresses = checked_addresses(host, port, self._ranges, infos, plaintext=self._plaintext)
        if why:
            logger.warning("model_endpoint_address_refused", host=host, port=port, reason=why)
            raise EndpointAddressRefused(why)
        failure: Optional[Exception] = None
        for address in addresses[:4]:
            try:
                return await super().connect_tcp(address, port, timeout=timeout, local_address=local_address,
                                                 socket_options=socket_options)
            except (httpcore2.ConnectError, httpcore2.ConnectTimeout) as exc:
                failure = exc
        raise failure  # type: ignore[misc]  # addresses is never empty here

    async def connect_unix_socket(self, path: str, timeout: Optional[float] = None,
                                  socket_options: Any = None) -> Any:
        raise EndpointAddressRefused("a model endpoint is not a socket on this machine")


def guarded_http_client(
    ranges: Sequence[PrivateRange],
    *,
    timeout: float,
    resolver: Optional[Callable[..., Any]] = None,
) -> httpx2.AsyncClient:
    """An async client that connects only where :func:`address_refusal` allows, and follows no redirect."""
    def _transport(*, plaintext: bool) -> httpx2.AsyncHTTPTransport:
        transport = httpx2.AsyncHTTPTransport(trust_env=False)
        transport._pool = httpcore2.AsyncConnectionPool(
            ssl_context=httpx2.create_ssl_context(),  # SSL_CERT_FILE names a private CA
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5.0,
            network_backend=_CheckedBackend(ranges, resolver, plaintext=plaintext),
        )
        return transport

    # A connect does not see the scheme, so ``http`` has a pool of its own.
    return httpx2.AsyncClient(transport=_transport(plaintext=False), mounts={"http://": _transport(plaintext=True)},
                              timeout=timeout, follow_redirects=False, trust_env=False)


__all__ = [
    "EndpointAddressRefused",
    "guarded_http_client",
]
