"""
Motet - MCP HTTP Reads

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    The two pieces of HTTP reading that the API's own fetches for MCP
    servers share: reading a ``WWW-Authenticate: Bearer ...`` challenge's
    parameters, and reading a response body to its end under a size cap.
    A remote server's sign-in discovery (``remote_oauth``) and an image
    registry's anonymous reads (``image_registry``) both go through them.

Dependencies:
    - aiohttp: the response a body is read from

Usage:
    from motet.core.mcp.http_reads import parse_bearer_challenge, read_capped

    parse_bearer_challenge('Bearer realm="https://auth.example/token",service="registry"')
    body = await read_capped(response, 1024 * 1024, lambda: SignInError("the answer is too large"))

Notes:
    - A challenge's parameter names are lowercased; a value may be quoted
      (with backslash escapes) or bare. Anything but a Bearer challenge is {}.
    - ``read_capped`` reads in 64 KiB chunks (``content.read(n)`` returns only
      what has arrived) and raises the caller's own error once the body
      passes the cap, so each caller keeps its own message.
"""

from __future__ import annotations

from typing import Callable, Dict

import aiohttp

CHUNK_BYTES = 64 * 1024


def parse_bearer_challenge(header: str) -> Dict[str, str]:
    """The parameters of a ``WWW-Authenticate: Bearer ...`` challenge ({} when it is not one)."""
    text = (header or "").strip()
    if not text.lower().startswith("bearer"):
        return {}
    rest, out = text[len("bearer"):], {}
    i = 0
    while i < len(rest):
        while i < len(rest) and rest[i] in " ,":
            i += 1
        eq = rest.find("=", i)
        if eq < 0:
            break
        name = rest[i:eq].strip().lower()
        i = eq + 1
        if i < len(rest) and rest[i] == '"':
            end, value = i + 1, []
            while end < len(rest) and rest[end] != '"':
                if rest[end] == "\\" and end + 1 < len(rest):
                    end += 1
                value.append(rest[end])
                end += 1
            out[name] = "".join(value)
            i = end + 1
        else:
            end = rest.find(",", i)
            end = len(rest) if end < 0 else end
            out[name] = rest[i:end].strip()
            i = end
    return out


async def read_capped(response: aiohttp.ClientResponse, max_bytes: int,
                      too_large: Callable[[], Exception]) -> bytes:
    """The whole body, to its end; raises ``too_large()`` once it passes ``max_bytes``."""
    body = bytearray()
    async for chunk in response.content.iter_chunked(CHUNK_BYTES):
        body.extend(chunk)
        if len(body) > max_bytes:
            raise too_large()
    return bytes(body)


__all__ = ["CHUNK_BYTES", "parse_bearer_challenge", "read_capped"]
