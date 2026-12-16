"""
Motet - Commands Describe Bundle Lookup Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    GET /api/v1/commands/{type} finds the bundle commands GET /api/v1/commands
    lists: catalog rows under the same tenant scoping, by namespaced or bare
    name. A bundle installed for another tenant is 404 command_not_found for a
    tenant caller, and an unreadable catalog is 503 unavailable.

Dependencies:
    - fastapi TestClient
    - motet.interfaces.api.v1.commands
    - motet.interfaces.api.shared.errors: public error rendering (code, retryable)

Usage:
    pytest tests/unit/interfaces/api/test_commands_describe_bundle.py -q

Notes:
    - A bare FastAPI app mounts only the commands router and the public error
      handlers. Each test patches the bundle catalog table and the sync Redis
      client, so no Redis or bundle store is reached.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Callable, Dict
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.api.shared.errors import register_error_handlers
from motet.interfaces.api.v1.commands import router

SCHEMA = {"title": "HelloWorldData", "type": "object", "properties": {"name": {"type": "string"}}}

CATALOGS: Dict[str, Dict[str, Any]] = {
    "hello-world": {
        "bundle_version": "abc",
        "targeting": {},
        "commands": ["hello-world.hello_world"],
        "hosted_descriptors": [{"kind": "command", "name": "hello-world.hello_world",
                                "description": "Return a greeting.", "schema": SCHEMA}],
    },
    "calculator": {
        "bundle_version": "c1",
        "targeting": {"tenant_ids": ["acme"], "project_ids": []},
        "commands": ["calculator.calculate"],
    },
    "hidden": {
        "bundle_version": "def",
        "targeting": {"tenant_ids": ["other"], "project_ids": []},
        "commands": ["hidden.secret"],
    },
}

ACME_MEMBER = Principal(id="u1", roles=["member"], tenant_id="acme", project_id="default")
PLATFORM_ADMIN = Principal(id="admin", roles=["motet-admin"], tenant_id="operator", project_id="default")


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    register_error_handlers(app)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


@pytest.fixture()
def catalog_patch() -> Iterator[Callable[..., Any]]:
    """Patch the registry (no local types) and the catalog table; yields the catalog patcher."""
    with (
        patch(
            "motet.core.commands.command_type_registry.command_type_registry.get_command_types",
            return_value=[],
        ),
        patch("motet.core.commands.command_type_registry.command_type_registry.get", return_value=None),
        patch("motet.core.distributed.redis_manager.get_sync_redis_client", return_value=object()),
        patch("motet.core.bundles.bundle_catalog._list_all_catalogs", return_value=CATALOGS) as catalogs,
    ):
        yield catalogs


def test_describe_returns_bundle_command_with_schema(catalog_patch: Any) -> None:
    response = _client(ACME_MEMBER).get("/api/v1/commands/hello-world.hello_world")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["command_type"] == "hello-world.hello_world"
    assert body["implementation_type"] == "BUNDLE"
    assert body["bundle_id"] == "hello-world"
    assert body["version"] == "abc"
    assert body["description"] == "Return a greeting."
    assert body["data_schema"] == SCHEMA


def test_every_listed_command_can_be_described(catalog_patch: Any) -> None:
    client = _client(ACME_MEMBER)
    listed = [row["command_type"] for row in client.get("/api/v1/commands").json()["commands"]]

    assert set(listed) == {"hello-world.hello_world", "calculator.calculate"}
    for command_type in listed:
        response = client.get(f"/api/v1/commands/{command_type}")
        assert response.status_code == 200, (command_type, response.text)
        assert response.json()["command_type"] == command_type


def test_describe_resolves_bare_name_like_execute(catalog_patch: Any) -> None:
    response = _client(ACME_MEMBER).get("/api/v1/commands/calculate")

    assert response.status_code == 200, response.text
    assert response.json()["command_type"] == "calculator.calculate"


def test_describe_hides_other_tenants_bundle_command(catalog_patch: Any) -> None:
    response = _client(ACME_MEMBER).get("/api/v1/commands/hidden.secret")

    assert response.status_code == 404, response.text
    body = response.json()
    assert body["code"] == "command_not_found"
    assert body["retryable"] is False


def test_platform_admin_describes_any_tenants_bundle_command(catalog_patch: Any) -> None:
    client = _client(PLATFORM_ADMIN)

    assert client.get("/api/v1/commands/hidden.secret").status_code == 200
    narrowed = client.get("/api/v1/commands/hidden.secret", params={"tenant_id": "acme"})
    assert narrowed.status_code == 404
    assert narrowed.json()["code"] == "command_not_found"


def test_describe_unknown_command_is_not_found(catalog_patch: Any) -> None:
    response = _client(ACME_MEMBER).get("/api/v1/commands/nope.nothing")

    assert response.status_code == 404
    assert response.json()["code"] == "command_not_found"


def test_describe_unreadable_catalog_is_unavailable(catalog_patch: Any) -> None:
    catalog_patch.side_effect = ConnectionError("valkey down")

    response = _client(ACME_MEMBER).get("/api/v1/commands/hello-world.hello_world")

    assert response.status_code == 503, response.text
    body = response.json()
    assert body["code"] == "unavailable"
    assert body["retryable"] is True
    assert "valkey" not in body["detail"]
