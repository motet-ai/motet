"""
Motet - Worker Lifecycle Command Identity Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    Start, stop, restart and ensure-seat stamp the lifecycle identity onto
    the command for encryption: the platform's (tenant ``platform``, project
    ``default``) for a platform admin, the caller's own otherwise. They do
    not use the target worker's assigned compute-domain tenant.

Dependencies:
    - pytest: Test runner
    - fastapi.testclient: HTTP endpoint checks
    - motet.interfaces.api.v1.workers: Lifecycle identity helpers

Usage:
    pytest tests/unit/interfaces/api/test_workers_lifecycle_identity.py -q

Notes:
    - motet-admin in the ``operator`` tenant acts as the platform, so the
      command encrypts under ``platform`` and names the admin as principal.
    - core_worker2's assignment is targeting only, not command identity.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from motet.core.commands.command_data_classes import WorkerLifecycleAction
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.core.workers.worker_utils import PLATFORM_TARGET
from motet.interfaces.api.v1.workers import (
    _build_lifecycle_command,
    router,
)
from motet.interfaces.api.shared.lifecycle_dispatch import lifecycle_command_identity

ADMIN = Principal(
    id="motet-admin",
    roles=["motet-admin"],
    tenant_id="operator",
    project_id="staff",
)


def test_lifecycle_identity_of_a_platform_admin_is_the_platform() -> None:
    project_id, tenant_id, principal_id = lifecycle_command_identity(ADMIN)
    assert tenant_id == "platform"
    assert project_id == "default"
    assert principal_id == "motet-admin"


def test_lifecycle_identity_of_a_tenant_admin_is_its_own() -> None:
    tenant_admin = Principal(id="acme-admin", roles=["tenant-admin"], tenant_id="acme", project_id="research")
    assert lifecycle_command_identity(tenant_admin) == ("research", "acme", "acme-admin")


def test_a_route_that_checked_the_caller_itself_may_run_a_platform_command_for_a_tenant_admin() -> None:
    """``core.delete_project`` is the platform's alone; the route checks the organization's admin and asks for the
    platform's identity, keeping the admin as the principal."""
    tenant_admin = Principal(id="acme-admin", roles=["tenant-admin"], tenant_id="acme", project_id="research")
    assert lifecycle_command_identity(tenant_admin, as_platform=True) == ("default", "platform", "acme-admin")


def test_lifecycle_identity_rejects_missing_tenant() -> None:
    principal = Principal(id="motet-admin", roles=["motet-admin"], tenant_id="")
    with pytest.raises(HTTPException) as exc:
        lifecycle_command_identity(principal)
    assert exc.value.status_code == 403


def test_build_lifecycle_command_stamps_caller_not_worker_assignment() -> None:
    command = _build_lifecycle_command(
        "core_worker2", WorkerLifecycleAction.STOP, ADMIN
    )
    ctx = command.distributed_context
    assert ctx.tenant_id == "platform"
    assert ctx.project_id == "default"
    assert ctx.principal_id == "motet-admin"
    assert command.data.worker_id == "core_worker2"
    assert command.data.action == WorkerLifecycleAction.STOP


def _client_for(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


def test_stop_worker_stamps_caller_tenant_on_invoked_command() -> None:
    captured: dict[str, object] = {}

    def fake_execute(command, target=None):
        captured["command"] = command
        captured["target"] = target
        return {"status": "success", "data": {"success": True}}

    with patch("motet.core.workers.global_invoker.execute_command", side_effect=fake_execute):
        response = _client_for(ADMIN).post("/api/v1/workers/core_worker2/stop")

    assert response.status_code == 200, response.text
    command = captured["command"]
    assert captured["target"] == PLATFORM_TARGET
    assert command.distributed_context.tenant_id == "platform"
    assert command.distributed_context.project_id == "default"
    assert command.distributed_context.principal_id == "motet-admin"
    assert command.data.worker_id == "core_worker2"
    assert command.data.action == WorkerLifecycleAction.STOP


def test_stop_worker_rejects_non_admin() -> None:
    user = Principal(id="acme-user", roles=["user"], tenant_id="acme")
    response = _client_for(user).post("/api/v1/workers/core_worker2/stop")
    assert response.status_code == 403


def test_ensure_seat_dispatches_to_lifecycle_worker() -> None:
    captured: dict[str, object] = {}

    def fake_execute(command, target=None):
        captured["command"] = command
        captured["target"] = target
        return {
            "status": "success",
            "data": {
                "worker_id": "core_deadbeef",
                "path": "restore_blank_and_claim",
            },
        }

    with patch("motet.core.workers.global_invoker.execute_command", side_effect=fake_execute):
        response = _client_for(ADMIN).post(
            "/api/v1/workers/ensure-seat",
            json={"tenant_id": "acme", "timeout_seconds": 60},
        )

    assert response.status_code == 200, response.text
    assert captured["target"] == PLATFORM_TARGET
    command = captured["command"]
    assert command.distributed_context.tenant_id == "platform"
    assert command.distributed_context.target_worker_id == PLATFORM_TARGET
    assert command.data.tenant_id == "acme"
    assert "wake_manager" not in type(command.data).model_fields
    body = response.json()
    assert body["status"] == "success"
    assert body["result"]["worker_id"] == "core_deadbeef"


def test_ensure_seat_rejects_non_admin() -> None:
    user = Principal(id="acme-user", roles=["user"], tenant_id="acme")
    response = _client_for(user).post(
        "/api/v1/workers/ensure-seat",
        json={"tenant_id": "acme"},
    )
    assert response.status_code == 403


def test_stop_worker_rejects_admin_without_tenant() -> None:
    principal = Principal(id="motet-admin", roles=["motet-admin"], tenant_id="")
    response = _client_for(principal).post("/api/v1/workers/core_worker2/stop")
    assert response.status_code == 403
