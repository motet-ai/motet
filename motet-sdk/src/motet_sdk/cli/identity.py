"""
Motet - Identity CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    CLI for identity — calls /api/v1/identity.
    Current principal (me), current tenant (tenant), and your own approver
    and reviewer assignments (grants): where you decide approval requests
    and review agents' actions.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._auth: get_api_headers
    - motet_sdk.cli._api: api_request, normalize_base_url
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet identity me
    motet identity tenant
    motet identity grants
"""

from __future__ import annotations


import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_flag

API_TIMEOUT = 30


@click.group("identity")
def identity_group() -> None:
    """Current principal and tenant (API: /api/v1/identity)."""
    pass


@identity_group.command("me")
@json_flag()
@api_url_option()
def me(api_url: str) -> None:
    """Current principal (GET /api/v1/identity/me)."""
    base = normalize_base_url(api_url)
    r = api_request(
        "GET", f"{base}/api/v1/identity/me", headers=get_api_headers(), timeout=API_TIMEOUT
    )
    emit_json(r.json())


@identity_group.command("tenant")
@json_flag()
@api_url_option()
def tenant(api_url: str) -> None:
    """Current tenant (GET /api/v1/identity/tenant)."""
    base = normalize_base_url(api_url)
    r = api_request(
        "GET", f"{base}/api/v1/identity/tenant", headers=get_api_headers(), timeout=API_TIMEOUT
    )
    emit_json(r.json())


@identity_group.command("grants")
@json_flag()
@api_url_option()
def grants(api_url: str) -> None:
    """Where you approve or review (GET /api/v1/identity/grants)."""
    base = normalize_base_url(api_url)
    r = api_request(
        "GET", f"{base}/api/v1/identity/grants", headers=get_api_headers(), timeout=API_TIMEOUT
    )
    emit_json(r.json())


__all__ = ["identity_group"]
