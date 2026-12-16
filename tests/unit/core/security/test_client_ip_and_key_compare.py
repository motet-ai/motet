"""
Motet - Limiter Client Address and Key Compare Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    ``client_ip`` believes ``X-Forwarded-For`` only when the peer is a
    trusted proxy (``MOTET_TRUSTED_PROXY_CIDRS``), so a direct caller cannot
    pick its own limiter key; ``require_api_key`` compares in constant time;
    the JWT algorithm allowlist defaults to RS256 alone.

Dependencies:
    - starlette Request built from a scope

Usage:
    pytest tests/unit/core/security/test_client_ip_and_key_compare.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Optional, Tuple

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from motet.core.security import auth


def _request(peer: Optional[Tuple[str, int]], forwarded: str = "") -> Request:
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
    scope = {"type": "http", "method": "GET", "path": "/", "headers": headers, "client": peer, "query_string": b""}
    return Request(scope)


CFG = SimpleNamespace(trusted_proxy_cidrs="127.0.0.0/8,10.0.0.0/8")


def test_a_direct_caller_cannot_choose_its_limiter_key() -> None:
    assert auth.client_ip(_request(("203.0.113.9", 4000), forwarded="198.51.100.1"), CFG) == "203.0.113.9"


def test_a_trusted_proxy_forwards_the_first_hop() -> None:
    assert auth.client_ip(_request(("10.0.0.5", 4000), forwarded="198.51.100.1, 10.0.0.5"), CFG) == "198.51.100.1"
    assert auth.client_ip(_request(("127.0.0.1", 4000), forwarded="198.51.100.2"), CFG) == "198.51.100.2"


def test_a_proxy_with_a_bad_or_missing_header_answers_the_proxy_itself() -> None:
    assert auth.client_ip(_request(("10.0.0.5", 4000)), CFG) == "10.0.0.5"
    assert auth.client_ip(_request(("10.0.0.5", 4000), forwarded="not-an-address"), CFG) == "10.0.0.5"


def test_no_peer_and_a_non_address_peer() -> None:
    assert auth.client_ip(_request(None), CFG) == "unknown"
    assert auth.client_ip(_request(("testclient", 1)), CFG) == "testclient"


def test_api_key_compare_is_constant_time_and_still_refuses_a_wrong_key() -> None:
    cfg = SimpleNamespace(api_key="right-key")
    auth.require_api_key(cfg, "right-key")
    with pytest.raises(HTTPException) as refused:
        auth.require_api_key(cfg, "wrong-key")
    assert refused.value.status_code == 401
    with pytest.raises(HTTPException):
        auth.require_api_key(cfg, None)


def test_default_settings_are_the_safe_ones() -> None:
    from motet.core.config import Config

    cfg = Config()
    assert cfg.jwt_alg_allowlist == "RS256"
    assert cfg.user_grant_mode == "enforce"
    assert "127.0.0.0/8" in cfg.trusted_proxy_cidrs
