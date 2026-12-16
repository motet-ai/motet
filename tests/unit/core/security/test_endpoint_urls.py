"""
Motet - Tenant-Chosen Endpoint URL Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    The endpoint rule every tenant-chosen URL passes (shape and public
    addresses) and the pinned resolver that checks each answer at connect
    time, including a name that resolves public first and private next. A
    query only when the caller allows one, and never one whose parameter
    names read as a credential.

Dependencies:
    - pytest (asyncio auto mode)
    - motet.core.security.endpoint_urls: the module under test

Usage:
    pytest tests/unit/core/security/test_endpoint_urls.py -q

Notes:
    - Resolvers are fakes shaped like ``socket.getaddrinfo``; nothing
      resolves a real name.
"""

from __future__ import annotations

import socket
from typing import Any, List

import pytest

from motet.core.security.endpoint_urls import EndpointRefused, PinnedResolver, endpoint_url_refusal


def _answers(*addresses: str):
    def resolve(host: str, port: int, family: int = 0, type: int = 0) -> List[Any]:
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port))
                for a in addresses]
    return resolve


@pytest.mark.parametrize("address", [
    "127.0.0.1",          # loopback
    "169.254.169.254",    # cloud metadata
    "10.1.2.3",           # private
    "100.64.0.1",         # CGNAT
    "::ffff:10.0.0.1",    # IPv4-mapped private
    "64:ff9b::a00:1",     # NAT64 of 10.0.0.1
    "2002:a00:1::1",      # 6to4 of 10.0.0.1
    "::1",
])
def test_a_name_resolving_to_a_non_public_address_is_refused(address: str) -> None:
    why = endpoint_url_refusal("https://mcp.example.com/mcp", resolver=_answers(address))
    assert why and "non-public" in why


@pytest.mark.parametrize("url,reason", [
    ("http://mcp.example.com/mcp", "https"),
    ("https://user:pw@mcp.example.com/mcp", "credentials"),
    ("https://mcp.example.com/mcp?key=1", "query"),
    ("https://mcp.example.com/mcp#x", "fragment"),
    ("", "empty"),
])
def test_the_shape_is_checked_before_any_lookup(url: str, reason: str) -> None:
    assert reason in (endpoint_url_refusal(url, resolver=_answers("8.8.8.8")) or "")


def test_a_public_https_endpoint_on_any_port_passes() -> None:
    assert endpoint_url_refusal("https://mcp.example.com:8443/mcp", resolver=_answers("8.8.8.8")) is None


def test_a_mixed_answer_is_refused_as_a_whole() -> None:
    why = endpoint_url_refusal("https://mcp.example.com/mcp", resolver=_answers("8.8.8.8", "10.0.0.5"))
    assert why and "10.0.0.5" in why


def test_allow_private_takes_http_and_private_addresses() -> None:
    assert endpoint_url_refusal("http://host.docker.internal:8080/mcp", allow_private=True) is None
    assert "credentials" in (endpoint_url_refusal("http://u:p@localhost/mcp", allow_private=True) or "")


async def test_the_resolver_refuses_a_rebinding_answer_at_connect_time() -> None:
    answers = iter([["8.8.8.8"], ["10.0.0.5"]])

    def resolve(host: str, port: int, family: int = 0, type: int = 0) -> List[Any]:
        return _answers(*next(answers))(host, port)

    resolver = PinnedResolver(resolve=resolve)
    first = await resolver.resolve("mcp.example.com", 443)
    assert [r["host"] for r in first] == ["8.8.8.8"]
    assert first[0]["hostname"] == "mcp.example.com"
    with pytest.raises(EndpointRefused, match="non-public"):
        await resolver.resolve("mcp.example.com", 443)


async def test_the_resolver_with_allow_private_returns_every_address() -> None:
    resolver = PinnedResolver(allow_private=True, resolve=_answers("127.0.0.1"))
    assert [r["host"] for r in await resolver.resolve("localhost", 80)] == ["127.0.0.1"]


def test_a_query_is_allowed_only_when_asked_and_never_names_a_credential() -> None:
    from motet.core.security.endpoint_urls import query_credential_names

    public = _answers("8.8.8.8")
    supabase = "https://mcp.supabase.com/mcp?read_only=true&project_ref=abc&features=docs"
    assert endpoint_url_refusal(supabase, allow_query=True, resolver=public) is None
    assert "query" in (endpoint_url_refusal(supabase, resolver=public) or "")
    for secret in ("api_key=1", "X-Api-Key=1", "access_token=t", "apikey=k", "sig=s", "client-secret=x"):
        why = endpoint_url_refusal(f"https://mcp.example.com/mcp?read_only=true&{secret}", allow_query=True,
                                   resolver=public)
        assert why and "credential" in why and "sign in with a key" in why, secret
    assert "fragment" in (endpoint_url_refusal("https://mcp.example.com/mcp?a=1#x", allow_query=True,
                                               resolver=public) or "")
    # A word of the name, not a substring: "monkey" and "keyboard_layout" are settings.
    assert query_credential_names("monkey=1&keyboard_layout=us&read_only=true") == []
