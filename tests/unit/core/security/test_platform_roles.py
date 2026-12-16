"""
Motet - Platform and Tenant Admin Role Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    Unit tests for the one rule of which roles carry authority, and where:
    ``motet-admin`` only in the ``operator`` tenant (the staff's
    organization), never in ``platform``, ``tenant-admin`` in the
    holder's own tenant, the reserved names nowhere. Covers the role
    helpers, the HTTP helpers built on them, ``GET /api/v1/identity/me``,
    the admin agent's visibility, the ``motet_admin.*`` tool gate and the
    tools' requests to the platform.

Dependencies:
    - motet.core.security.platform_roles: scope_roles and the role predicates
    - motet.interfaces.api.shared.auth: is_platform_admin / require_tenant_admin
    - fastapi.testclient: the identity router with an overridden principal

Usage:
    pytest tests/unit/core/security/test_platform_roles.py -q

Notes:
    - Principals here are built by hand, not extracted, so the helpers are
      shown to check the tenant themselves rather than trusting extraction.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from motet.core.security.platform_roles import (
    RESERVED_ROLE_NAMES,
    is_operator_tenant,
    is_platform_admin_roles,
    is_tenant_admin_roles,
    scope_roles,
)
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import (
    get_authenticated_principal,
    is_platform_admin,
    is_tenant_admin,
    require_platform_admin,
    require_tenant_access,
    require_tenant_admin,
)

PLATFORM_ADMIN = Principal(id="root", roles=["motet-admin"], tenant_id="operator")
ACME_ADMIN = Principal(id="acme-admin", roles=["tenant-admin"], tenant_id="acme")
ACME_WITH_PLATFORM_ROLE = Principal(
    id="acme-root", roles=["tenant-admin"], tenant_id="acme", claims={"ignored_roles": ["motet-admin"]},
)


# ---------------------------------------------------------------------------
# The role rule
# ---------------------------------------------------------------------------


def test_scope_roles_drops_reserved_names_and_the_platform_role_outside_operator() -> None:
    assert scope_roles(["motet-admin", "admin", "ci", "ci"], "operator") == (["motet-admin", "ci"], ["admin"])
    # ``platform`` holds no people: the role applies there no more than in a customer's organization.
    assert scope_roles(["motet-admin", "ci"], "platform") == (["ci"], ["motet-admin"])
    assert scope_roles(["motet-admin", "tenant-admin", "operator"], "acme") == (
        ["tenant-admin"], ["motet-admin", "operator"],
    )
    kept, _ = scope_roles(["motet-admin", "admin"], "acme")
    assert scope_roles(kept, "acme") == (kept, [])


@pytest.mark.parametrize("tenant", [None, "", "acme", "platform", "operator-x", "motet-global"])
def test_only_the_operator_tenant_holds_platform_admins(tenant: Optional[str]) -> None:
    assert not is_operator_tenant(tenant)
    assert not is_platform_admin_roles(["motet-admin"], tenant)
    assert is_operator_tenant("Operator ")
    assert is_platform_admin_roles(["motet-admin"], "operator")


def test_reserved_names_grant_nothing_anywhere() -> None:
    for role in RESERVED_ROLE_NAMES:
        assert not is_platform_admin_roles([role], "operator")
        assert not is_tenant_admin_roles([role], "acme", "acme")


def test_tenant_admin_is_its_own_tenant_and_the_platform_admin_every_tenant() -> None:
    assert is_tenant_admin_roles(["tenant-admin"], "acme", "acme")
    assert not is_tenant_admin_roles(["tenant-admin"], "acme", "globex")
    assert not is_tenant_admin_roles(["tenant-admin"], None, None)
    assert is_tenant_admin_roles(["motet-admin"], "operator", "globex")
    assert not is_tenant_admin_roles(["motet-admin"], "platform", "globex")
    assert not is_tenant_admin_roles(["motet-admin"], "acme", "acme")


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def test_http_helpers_check_the_tenant_themselves() -> None:
    hand_built = Principal(id="x", roles=["motet-admin"], tenant_id="acme")
    assert not is_platform_admin(hand_built)
    assert is_platform_admin(PLATFORM_ADMIN)
    assert is_tenant_admin(ACME_ADMIN, "acme") and not is_tenant_admin(ACME_ADMIN, "globex")
    with pytest.raises(HTTPException) as refused:
        require_tenant_access(hand_built, "globex")
    assert refused.value.status_code == 403


def test_require_tenant_admin_resolves_the_tenant_or_refuses() -> None:
    assert require_tenant_admin(ACME_ADMIN, None) == "acme"
    assert require_tenant_admin(PLATFORM_ADMIN, "globex") == "globex"
    member = Principal(id="m", roles=["ci"], tenant_id="acme")
    with pytest.raises(HTTPException) as refused:
        require_tenant_admin(member, None)
    assert refused.value.status_code == 403 and "'tenant-admin' of 'acme'" in refused.value.detail


def test_a_refusal_says_why_a_held_role_was_ignored() -> None:
    with pytest.raises(HTTPException) as refused:
        require_platform_admin(ACME_WITH_PLATFORM_ROLE)
    assert "applies only in the 'operator' organization" in refused.value.detail


# ---------------------------------------------------------------------------
# GET /api/v1/identity/me
# ---------------------------------------------------------------------------


def _me(principal: Principal) -> Dict[str, Any]:
    from motet.interfaces.api.v1.identity import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    response = TestClient(app).get("/api/v1/identity/me")
    assert response.status_code == 200, response.text
    return response.json()


def test_identity_me_reports_authority_and_ignored_roles() -> None:
    assert (_me(PLATFORM_ADMIN)["is_platform_admin"], _me(PLATFORM_ADMIN)["is_tenant_admin"]) == (True, True)
    body = _me(ACME_WITH_PLATFORM_ROLE)
    assert (body["is_platform_admin"], body["is_tenant_admin"]) == (False, True)
    assert [item["role"] for item in body["ignored_roles"]] == ["motet-admin"]
    assert "you are signed in to 'acme'" in body["ignored_roles"][0]["reason"]


# ---------------------------------------------------------------------------
# Worker-side gates
# ---------------------------------------------------------------------------


class _Agent:
    def __init__(self, allowed_roles: List[str]) -> None:
        self.allowed_roles = allowed_roles


def test_the_admin_agent_is_visible_to_the_platform_role_in_operator_only() -> None:
    from motet.core.agents.discovery import principal_may_access_agent

    admin_agent = _Agent(["motet-admin"])
    assert principal_may_access_agent(admin_agent, ["motet-admin"], tenant_id="operator")
    assert not principal_may_access_agent(admin_agent, ["motet-admin"], tenant_id="acme")
    assert not principal_may_access_agent(admin_agent, ["motet-admin"], tenant_id="platform")
    assert not principal_may_access_agent(_Agent(["admin"]), ["admin"], tenant_id="operator")
    assert principal_may_access_agent(_Agent(["*"]), [], tenant_id="acme")


@pytest.mark.parametrize(("roles", "tenant", "allowed"), [
    (["motet-admin"], "operator", True),
    (["motet-admin"], "platform", False),
    (["motet-admin"], "acme", False),
    (["admin", "operator"], "operator", False),
    (["tenant-admin"], "acme", False),
])
def test_every_admin_tool_needs_the_platform_role(roles: List[str], tenant: str, allowed: bool) -> None:
    from motet.core.tools.builtin import admin_tools

    ran: List[Dict[str, Any]] = []
    guarded = admin_tools._platform_only(lambda params: ran.append(params) or {"ok": True})
    context = {"project_id": "default", "tenant_id": tenant, "principal_id": "p", "roles": roles}
    with patch.object(admin_tools, "_runtime_context", return_value=context):
        result = guarded({"limit": 1})
    assert bool(ran) is allowed
    if not allowed:
        assert "platform role" in str(result)


def test_every_admin_tool_but_the_conversation_summary_is_a_platform_read() -> None:
    from motet.core.tools.builtin import admin_tools
    from motet.core.tools.registry import ToolRegistry

    registry = ToolRegistry()
    admin_tools.register(registry)
    names = {n for n in registry.list_items() if n.startswith("motet_admin.")}
    assert set(admin_tools.PLATFORM_READS) == names - {"motet_admin.get_conversation_summary"}


def test_a_platform_read_asks_the_platform_as_the_caller_and_returns_the_tools_answer() -> None:
    from motet.core.tools.builtin import admin_tools

    asked: List[Dict[str, Any]] = []

    def ask_platform(command: Any, data: Any, **identity: Any) -> Dict[str, Any]:
        asked.append({"command": command.__name__, "tool": data.tool, "params": data.params, **identity})
        return {"answer": {"status": "success", "result": {"total_workers": 2}}}

    read = admin_tools._platform_read("motet_admin.get_worker_summary")
    context = {"project_id": "default", "tenant_id": "operator", "principal_id": "root", "roles": ["motet-admin"]}
    with patch.object(admin_tools, "_runtime_context", return_value=context), \
            patch("motet.core.workers.platform_request.ask_platform", ask_platform):
        assert read({"limit": 5}) == {"status": "success", "result": {"total_workers": 2}}
        refused_context = {**context, "roles": ["tenant-admin"]}
        with patch.object(admin_tools, "_runtime_context", return_value=refused_context):
            assert "platform role" in str(read({}))
    assert asked == [{"command": "admin_read", "tool": "motet_admin.get_worker_summary", "params": {"limit": 5},
                      "tenant_id": "operator", "project_id": "default", "principal_id": "root"}]


def test_tenant_access_compares_tenant_ids_in_their_one_spelling() -> None:
    """A tenant id is a lower-case slug: ``" Acme "`` names acme, for the caller and for the request."""
    assert require_tenant_access(ACME_ADMIN, " Acme ") == "acme"
    shouting = Principal(id="m", roles=[], tenant_id="ACME")
    assert require_tenant_access(shouting, None) == "acme"
    assert require_tenant_access(shouting, "acme") == "acme"
    with pytest.raises(HTTPException) as refused:
        require_tenant_access(shouting, "Globex")
    assert refused.value.status_code == 403
