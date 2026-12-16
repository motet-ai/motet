"""
Motet - Role permission table tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Holds the ``limited`` role's permission table to the API's router:
    every route it names exists, a route it does not name is closed to
    the role, and the routes that change an organization, run a command
    or read other people's data are not in it.

Dependencies:
    - motet.core.security.role_permissions: the table under test
    - motet.interfaces.http.create_app: the API's routes

Usage:
    pytest tests/unit/core/security/test_role_permissions.py -q

Notes:
    - A route template is compared as FastAPI matches it (``scope["route"].path``),
      trailing slash included.
"""

from __future__ import annotations

from typing import Any, Iterable, Set

import pytest

from motet.core.security.role_permissions import (
    LIMITED_ROLE, PERMISSIONS, ROLE_PERMISSIONS, WEBSOCKET, Route, is_limited, permission_roles, role_routes,
    route_refusal,
)


def _walk(routes: Iterable[Any], prefix: str, found: Set[Route]) -> None:
    for route in routes:
        path = getattr(route, "path", None)
        if path is None:  # an included router: its own routes, under its prefix
            inner = getattr(route, "original_router", None)
            context = getattr(route, "include_context", None)
            assert inner is not None, f"a route of a kind this walk does not know: {type(route).__name__}"
            _walk(inner.routes, prefix + (getattr(context, "prefix", "") or ""), found)
            continue
        for method in (getattr(route, "methods", None) or {WEBSOCKET}) - {"HEAD"}:
            found.add((method, prefix + path))


@pytest.fixture(scope="module")
def api_routes() -> Set[Route]:
    from motet.interfaces.http import create_app

    found: Set[Route] = set()
    _walk(create_app().routes, "", found)
    assert len(found) > 300, "the walk did not find the API's routes"
    return found


def test_every_route_in_the_table_is_a_route_of_the_api(api_routes: Set[Route]) -> None:
    unknown = sorted(route for routes in PERMISSIONS.values() for route in routes if route not in api_routes)
    assert not unknown, f"the permission table names routes the API does not have: {unknown}"


def test_a_role_names_only_permissions_that_exist() -> None:
    for role, permissions in ROLE_PERMISSIONS.items():
        assert permissions <= set(PERMISSIONS), role
    assert ROLE_PERMISSIONS[LIMITED_ROLE] == frozenset(PERMISSIONS)


def test_a_route_outside_the_table_is_closed_to_the_role(api_routes: Set[Route]) -> None:
    opened = role_routes(LIMITED_ROLE)
    for method, path in sorted(api_routes - opened):
        assert route_refusal([LIMITED_ROLE], method if method != WEBSOCKET else None, path), (method, path)
    for method, path in opened:
        assert route_refusal([LIMITED_ROLE], method if method != WEBSOCKET else None, path) is None
    # A route added tomorrow, a path nobody matched, and another method of an open path are all closed.
    assert route_refusal([LIMITED_ROLE], "POST", "/api/v1/something-new")
    assert route_refusal([LIMITED_ROLE], "GET", "")
    assert route_refusal([LIMITED_ROLE], "DELETE", "/api/v1/chat")
    assert route_refusal(["limited", "tenant-admin"], "GET", "/api/v1/people")  # another role does not widen it


def test_other_roles_are_held_to_no_list() -> None:
    for roles in ([], None, ["tenant-admin"], ["motet-admin"], ["service-account"]):
        assert route_refusal(roles, "POST", "/api/v1/commands/execute") is None
        assert permission_roles(roles) == ()
    assert permission_roles(["tenant-admin", "limited"]) == ("limited",)
    from types import SimpleNamespace

    assert is_limited(SimpleNamespace(roles=["limited"])) and not is_limited(SimpleNamespace(roles=["tenant-admin"]))


@pytest.mark.parametrize("prefix", [
    "/api/v1/commands", "/api/v1/workflows", "/api/v1/tools", "/api/v1/mcp/servers", "/api/v1/models",
    "/api/v1/identity-providers", "/api/v1/people", "/api/v1/tenants", "/api/v1/service-accounts",
    "/api/v1/vault", "/api/v1/cost", "/api/v1/deploy", "/api/v1/bundles", "/api/v1/audit", "/api/v1/seats",
    "/api/v1/surfaces", "/api/v1/projects", "/api/v1/events", "/api/v1/skills", "/api/v1/admin",
    "/v1/",  # the OpenAI-shaped routes take overrides the role may not send
])
def test_the_role_reaches_nothing_under_these(prefix: str) -> None:
    reached = sorted(route for route in role_routes(LIMITED_ROLE) if route[1].startswith(prefix))
    assert not reached, reached


def test_the_role_cannot_create_a_schedule_share_a_file_or_start_a_sign_in_as_someone() -> None:
    opened = role_routes(LIMITED_ROLE)
    for route in (("POST", "/api/v1/schedules"), ("POST", "/api/v1/artifacts/{artifact_id}/share"),
                  ("POST", "/api/v1/oauth/{provider}/initiate"), ("POST", "/api/v1/privacy/delete")):
        assert route not in opened, route
