"""
Motet - Public Base URL of a Request

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-31

Description:
    The base URL a browser, Keycloak or an OAuth authorization server sees
    for this stack, built from one request. Behind a reverse proxy (nginx)
    it is the forwarded scheme and host (``X-Forwarded-Proto``,
    ``X-Forwarded-Host``), with a default port dropped so
    ``https://host:443`` and ``https://host`` are the same URL; otherwise
    the request's own base URL. Sign-in redirects, OAuth callbacks and the
    client ID metadata document are built from it, so each matches the URL
    the provider was given.

Dependencies:
    - fastapi.Request: the request whose headers and base URL are read

Usage:
    from motet.interfaces.api.shared.public_url import public_base_url

    callback = f"{public_base_url(request)}/api/v1/oauth/callback"

Notes:
    - No request (a call outside a route) gives ``http://localhost:8000``
    - The forwarded headers are trusted as nginx sets them; the API is not
      reachable except through it on a hosted stack
"""

from __future__ import annotations

from typing import Optional

from fastapi import Request


def public_base_url(request: Optional[Request]) -> str:
    """The public base URL for ``request``: the forwarded scheme and host behind a proxy, else its own base URL."""
    if not request:
        return "http://localhost:8000"
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").strip().lower()
    raw_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").strip()
    # Strip default port so https://host:443 and http://host:80 match Keycloak patterns
    if raw_host and ":" in raw_host:
        host_part, _, port_part = raw_host.rpartition(":")
        if (forwarded_proto == "https" and port_part == "443") or (
            forwarded_proto == "http" and port_part == "80"
        ):
            raw_host = host_part
    if forwarded_proto and raw_host:
        return f"{forwarded_proto}://{raw_host}".rstrip("/")
    return str(request.base_url).rstrip("/")


__all__ = ["public_base_url"]
