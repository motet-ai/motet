"""
Motet - Commands List Manage-Selector Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    GET /api/v1/commands applies tenant_id / project_id as a visibility filter
    on bundle catalog rows. Omitted selector fields mean All Tenants.

Dependencies:
    - fastapi TestClient
    - motet.interfaces.api.v1.commands

Usage:
    pytest tests/unit/interfaces/api/test_commands_list_scope.py -q

Notes:
    - The client fixture mounts only the commands router on a bare FastAPI
      app and overrides get_current_principal with a platform admin.
    - CATALOGS is the bundle catalog table the endpoint reads; each test
      patches motet.core.bundles.bundle_catalog._list_all_catalogs to return it and
      stubs the sync Redis client, so no Redis or bundle store is reached.
    - The visible set is read from the command types in the response body.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Dict
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.api.v1.commands import router


CATALOGS: Dict[str, Dict[str, Any]] = {
    "hello-world": {
        "bundle_id": "hello-world",
        "bundle_version": "abc",
        "targeting": {"tenant_ids": ["acme"], "project_ids": []},
        "commands": ["hello-world.hello_world"],
        "hosted_descriptors": [{"kind": "command", "name": "hello-world.hello_world",
                                "description": "Return a greeting."}],
    },
    "hidden": {
        "bundle_id": "hidden",
        "bundle_version": "def",
        "targeting": {"tenant_ids": ["other"], "project_ids": []},
        "commands": ["hidden.secret"],
    },
}


@pytest.fixture()
def client() -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        id="admin",
        roles=["motet-admin"],
        tenant_id="operator",
        project_id="default",
    )
    yield TestClient(app)


def test_list_commands_filters_bundle_catalog_by_tenant(client: TestClient) -> None:
    with (
        patch(
            "motet.core.commands.command_type_registry.command_type_registry.get_command_types",
            return_value=[],
        ),
        patch("motet.core.distributed.redis_manager.get_sync_redis_client", return_value=object()),
        patch("motet.core.bundles.bundle_catalog._list_all_catalogs", return_value=CATALOGS),
    ):
        response = client.get("/api/v1/commands", params={"tenant_id": "acme"})

    assert response.status_code == 200, response.text
    types = {row["command_type"] for row in response.json()["commands"]}
    assert "hello-world.hello_world" in types
    assert "hidden.secret" not in types


def test_list_commands_all_tenants_includes_targeted_bundles(client: TestClient) -> None:
    with (
        patch(
            "motet.core.commands.command_type_registry.command_type_registry.get_command_types",
            return_value=[],
        ),
        patch("motet.core.distributed.redis_manager.get_sync_redis_client", return_value=object()),
        patch("motet.core.bundles.bundle_catalog._list_all_catalogs", return_value=CATALOGS),
    ):
        response = client.get("/api/v1/commands")

    assert response.status_code == 200, response.text
    types = {row["command_type"] for row in response.json()["commands"]}
    assert "hello-world.hello_world" in types
    assert "hidden.secret" in types
