"""
Motet - Where the request project check applies

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Pins which requests are placed in a project and in what order:

    - Credentials are checked before the project: a request with no, bad
      or wrong credentials is 401 whatever ``X-Project-Id`` names, never
      404 ``project_not_found``.
    - ``get_authenticated_principal`` (routes outside a project) reads no
      project: a tenant with no catalog entry is served, ``X-Project-Id``
      is ignored and ``principal.project_id`` is None. The API key's
      principal is of the ``operator`` tenant.
    - The routers that act on the tenant or the platform use it; every
      other principal route keeps ``get_current_principal``. The list is
      the one ``docs/architecture/current/auth-oauth.md`` names.
    - ``require_project_access`` checks the catalog for a principal in no
      project, even for ``default``.
    - The OAuth popup answers a refused project as 404, not as bad
      credentials.

Dependencies:
    - fastapi TestClient: small apps around the shared dependencies and routers
    - tests.fixtures.memory_catalog: the per-test project catalog (``memory_records``)

Usage:
    pytest tests/unit/interfaces/api/test_project_check_scope.py -q

Notes:
    - The route inventory walks each router's dependency tree, so a route
      that reaches ``get_current_principal`` through a helper dependency
      counts as placed in a project.
"""

from __future__ import annotations

import importlib
from typing import Any, Callable, Dict, Iterator, Set

import pytest
from fastapi import Depends, FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import (
    get_authenticated_principal,
    get_current_principal,
    principal_from_credentials,
    require_project_access,
)
from motet.interfaces.api.shared.errors import PublicHTTPException, register_error_handlers
from motet.interfaces.api.shared.projects import forget_project_status

#: Routers outside a project, as current/auth-oauth.md lists them.
OUTSIDE_A_PROJECT = {
    "audit", "auth", "bundles", "cost", "devices", "grants", "handlers", "health", "identity", "identity_providers",
    "image_stacks", "logs", "mcp", "model_endpoints", "models", "people", "providers", "seats", "services", "skills", "surfaces", "tenants", "version",
    "webhooks", "workspaces",
}
#: Routers whose principal routes work in the request's project.
IN_A_PROJECT = {
    "action_record", "agents", "approvals", "artifacts", "cases", "chat", "checks", "commands", "conversations", "debug", "deploy", "events", "lockbox", "lockbox_organization",
    "memories",
    "oauth", "previews", "privacy", "schedules", "service_accounts", "support", "tasks", "tool_policy", "tools", "vault",
    "workers", "workflows",
}


def _app(dependency: Callable[..., Any]) -> TestClient:
    app = FastAPI()
    register_error_handlers(app)

    @app.get("/whoami")
    async def whoami(principal: Principal = Depends(dependency)) -> Dict[str, Any]:
        return {"tenant_id": principal.tenant_id, "project_id": principal.project_id}

    return TestClient(app)


@pytest.fixture
def api_key_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_API_KEY", "secret")
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "false")
    monkeypatch.setenv("MOTET_JWT_JWKS_URL", "")
    monkeypatch.setenv("MOTET_JWT_PUBLIC_KEY_PEM", "")
    monkeypatch.delenv("MOTET_PROJECT_ID", raising=False)


# --- credentials first ----------------------------------------------------------


@pytest.mark.parametrize("headers", [
    {},
    {"X-API-Key": "wrong"},
    {"Authorization": "Bearer not-a-token"},
])
def test_missing_or_bad_credentials_are_401_whatever_the_project(
    api_key_only: None, memory_records: Dict[str, Any], headers: Dict[str, str],
) -> None:
    for dependency in (get_current_principal, get_authenticated_principal):
        response = _app(dependency).get("/whoami", headers={**headers, "X-Project-Id": "nope"})
        assert response.status_code == 401, response.text


def test_good_credentials_in_an_uncatalogued_project_are_project_not_found(
    api_key_only: None, memory_records: Dict[str, Any],
) -> None:
    response = _app(get_current_principal).get("/whoami", headers={"X-API-Key": "secret"})
    assert (response.status_code, response.json()["code"]) == (404, "project_not_found")


# --- outside a project ----------------------------------------------------------


def test_outside_a_project_an_uncatalogued_tenant_is_served_in_no_project(
    api_key_only: None, memory_records: Dict[str, Any],
) -> None:
    response = _app(get_authenticated_principal).get("/whoami", headers={"X-API-Key": "secret", "X-Project-Id": "nope"})
    assert response.status_code == 200, response.text
    assert response.json() == {"tenant_id": "operator", "project_id": None}


def test_require_project_access_checks_default_for_a_principal_in_no_project(memory_records: Dict[str, Any]) -> None:
    outside = Principal(id="ada", tenant_id="acme", roles=[], project_id=None)
    with pytest.raises(PublicHTTPException) as refused:
        require_project_access(outside, None)
    assert refused.value.error.code == "project_not_found"
    memory_records["tenant"].seed("acme")
    forget_project_status("acme", "default")
    assert require_project_access(outside, None) == "default"


# --- which routes ---------------------------------------------------------------


def _calls(dependant: Dependant) -> Iterator[Any]:
    for sub in dependant.dependencies:
        yield sub.call
        yield from _calls(sub)


def _principal_dependencies(module_name: str) -> Dict[str, Set[Any]]:
    router = importlib.import_module(f"motet.interfaces.api.v1.{module_name}").router
    found: Dict[str, Set[Any]] = {}
    for route in router.routes:
        if isinstance(route, (APIRoute, APIWebSocketRoute)):
            calls = set(_calls(route.dependant)) & {get_current_principal, get_authenticated_principal}
            if calls:
                found[f"{sorted(getattr(route, 'methods', None) or ['WS'])[0]} {route.path}"] = calls
    return found


def test_every_v1_router_is_classified() -> None:
    import pkgutil

    import motet.interfaces.api.v1 as v1

    with_principal = {m.name for m in pkgutil.iter_modules(v1.__path__) if _principal_dependencies(m.name)}
    assert with_principal == OUTSIDE_A_PROJECT | IN_A_PROJECT


@pytest.mark.parametrize("module_name", sorted(OUTSIDE_A_PROJECT))
def test_routers_outside_a_project_never_place_one(module_name: str) -> None:
    placed = [route for route, calls in _principal_dependencies(module_name).items() if get_current_principal in calls]
    assert placed == []


@pytest.mark.parametrize("module_name", sorted(IN_A_PROJECT))
def test_routers_inside_a_project_place_every_principal(module_name: str) -> None:
    unplaced = [route for route, calls in _principal_dependencies(module_name).items()
                if get_authenticated_principal in calls]
    assert unplaced == []


# --- the OAuth popup ------------------------------------------------------------


def test_popup_credentials_authenticate_without_choosing_a_project(
    api_key_only: None, memory_records: Dict[str, Any],
) -> None:
    principal = principal_from_credentials(api_key="secret")
    assert principal is not None and principal.tenant_id == "operator"
    assert principal_from_credentials(api_key="wrong") is None


def test_the_popup_answers_a_refused_project_as_404_not_bad_credentials(
    api_key_only: None, memory_records: Dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.interfaces.api.v1.oauth import router
    from tests.fixtures.memory_redis import MemoryRedis

    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: MemoryRedis())
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(router)
    client = TestClient(app)
    assert client.get("/api/v1/oauth/github/initiate", params={"ticket": "wrong"}).status_code == 401
    assert client.post("/api/v1/oauth/github/popup-ticket", headers={"X-API-Key": "wrong"}).status_code == 401
    # The popup is reached with a one-time ticket minted by the signed-in page, never with the credential itself.
    refused = client.get("/api/v1/oauth/github/initiate", headers={"X-API-Key": "secret"})
    assert (refused.status_code, refused.json()["code"]) == (404, "project_not_found")
