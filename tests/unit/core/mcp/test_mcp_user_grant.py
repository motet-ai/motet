"""
Motet - MCP and user grants: a request carries no grant; the worker reads the credential under its own

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Pins where a tool call's user grant stops. An MCP request message has
    no place for one: the worker that sends it read the caller's credential
    under its own command's grant and handed the server its environment,
    so nothing of the grant travels to the server's seat. With grants on,
    work for a principal needs a calling grant, and the seat's vault cache
    keys a user's credential by grant and never serves it without one.

Dependencies:
    - motet.core.mcp.protocol: MCPRequestMessage
    - motet.core.security.seat_vault_client, motet.core.security.user_grant_dispatch

Usage:
    pytest tests/unit/core/mcp/test_mcp_user_grant.py -q
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.mcp.protocol import MCPRequestMessage
from motet.core.security.user_grant_token import UserGrantToken
from motet.core.workers import invoker_context as ic

pytestmark = pytest.mark.unit
GRANT = UserGrantToken("e30.eyJqdGkiOiJqdGktMSIsInN1YiI6InUxIn0.sig")


def test_a_request_message_has_no_place_for_a_grant() -> None:
    message = MCPRequestMessage(id="r1", service_id="gh", instance_key="k", worker_id="m", principal_id="u1",
                                tenant_id="acme", project_id="default", jsonrpc_request={"method": "tools/call"},
                                task_id="t1")
    dumped = message.model_dump(mode="json")
    assert "user_grant" not in MCPRequestMessage.model_fields and "user_grant" not in dumped
    assert dumped["task_id"] == "t1" and dumped["principal_id"] == "u1"


def test_a_principals_work_needs_a_calling_grant_once_grants_are_on(monkeypatch) -> None:
    from motet.core.security.user_grant_dispatch import needs_a_calling_grant

    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "off")
    assert not needs_a_calling_grant("u1")
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "log")
    assert needs_a_calling_grant("u1") and not needs_a_calling_grant(None)


def test_a_user_credential_is_cached_per_grant_and_never_served_without_one(monkeypatch) -> None:
    from motet.core.security import seat_vault_client as hv

    hv.reset_http_vault_cache()
    posts: List[Dict[str, Any]] = []

    def _request(method, url, **kw):
        posts.append(kw.get("headers") or {})
        return SimpleNamespace(status_code=200, text=json.dumps({"ok": True, "found": True, "credential_data": {"t": "v"}}), headers={})

    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", _request)
    seat = hv.HttpVaultClient(resolve_url="http://10.0.0.1:8000/api/v1/vault/resolve", auth_token="sl_lease")
    context = SimpleNamespace(project_id="default", principal_id="u1")
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "log")
    seat.get_credential("google_oauth_token", context)
    seat.get_credential("google_oauth_token", context)
    assert len(posts) == 2  # no grant: asked every time, never cached
    token = ic.set_current_user_grant(GRANT)
    try:
        seat.get_credential("google_oauth_token", context)
        seat.get_credential("google_oauth_token", context)
    finally:
        ic.reset_current_user_grant(token)
    assert len(posts) == 3  # under one grant: cached
    hv.reset_http_vault_cache()
