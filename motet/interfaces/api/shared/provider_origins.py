"""
Motet - Browser Origins of Identity Providers (CORS)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    An application that signs its people in with an organization's identity
    provider calls the API from its own web origin. ``ProviderOriginCors``
    answers the browser's cross-origin checks for the origins enabled
    providers list: the preflight, and ``Access-Control-Allow-Origin`` on
    the response. It never allows credentials (the application sends its
    token in ``Authorization``, not a cookie) and it exposes the headers a
    client needs to back off and sign in again.

    Origins the stack itself allows (``MOTET_CORS_ALLOWED_ORIGINS``) and
    every other origin pass through untouched to the app inside.

Dependencies:
    - starlette.middleware.cors: the CORS answers themselves
    - motet.core.security.identity_providers: the origins enabled providers list

Usage:
    from motet.interfaces.api.shared.provider_origins import ProviderOriginCors

    app.add_middleware(ProviderOriginCors, static_origins=origins, allow_methods=methods, allow_headers=headers)

Notes:
    - The list is every enabled provider's origins on the stack, read at
      most every 30 seconds off the event loop. Allowing an origin here
      lets a browser read the answer; whether a request is accepted is
      authentication's decision, which holds a provider's token to that
      provider's own origins
    - A failed read keeps the last list, so a catalog outage never widens
      what a preflight allows
"""

from __future__ import annotations

import asyncio
from typing import Collection, FrozenSet

from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from motet.core.security.identity_providers import allowed_origins, cached_origins

#: Request headers an application may send beyond the stack's own list.
PROVIDER_REQUEST_HEADERS = ("Last-Event-ID",)
#: Response headers its script may read.
EXPOSED_HEADERS = ("Retry-After", "WWW-Authenticate", "X-Trace-Id")


async def provider_origins() -> FrozenSet[str]:
    """Every origin an enabled provider lists, from the cache or read off the loop."""
    fresh = cached_origins()
    return fresh if fresh is not None else await asyncio.to_thread(allowed_origins)


class ProviderOriginCors(CORSMiddleware):
    """CORS for identity providers' origins; any other origin is the inner app's to answer."""

    def __init__(self, app: ASGIApp, *, static_origins: Collection[str], allow_methods: Collection[str],
                 allow_headers: Collection[str]) -> None:
        super().__init__(app, allow_origins=(), allow_methods=allow_methods,
                         allow_headers=[*allow_headers, *PROVIDER_REQUEST_HEADERS], allow_credentials=False,
                         expose_headers=EXPOSED_HEADERS)
        self._static_origins = frozenset(static_origins)

    def is_allowed_origin(self, origin: str) -> bool:
        # Only a provider's origin is handed to the CORS answers (see __call__).
        return True

    async def send(self, message: Message, send: Send, request_headers: Headers) -> None:
        if message["type"] == "http.response.start":
            # The stack's own CORS marks every answer to a cross-origin request as allowing credentials.
            # A provider's origin is answered without: its script sends a bearer token, never the stack's cookie.
            message.setdefault("headers", [])
            del MutableHeaders(scope=message)["Access-Control-Allow-Credentials"]
        await super().send(message, send, request_headers)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            origin = Headers(scope=scope).get("origin")
            if (origin and "*" not in self._static_origins and origin not in self._static_origins
                    and origin.lower() in await provider_origins()):
                await super().__call__(scope, receive, send)
                return
        await self.app(scope, receive, send)


__all__ = ["EXPOSED_HEADERS", "PROVIDER_REQUEST_HEADERS", "ProviderOriginCors", "provider_origins"]
