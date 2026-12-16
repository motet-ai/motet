"""
Motet - Schedule Worker Targeting Authorization Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    POST /api/v1/schedules refuses target_worker_id / preferred_worker_ids
    from principals without global tenant access, so a tenant caller cannot
    pin recurring commands onto another tenant's worker.

Dependencies:
    - motet.interfaces.api.v1.schedules: the router, mounted on a bare
      FastAPI app with get_current_principal overridden
    - fastapi.testclient.TestClient
    - unittest.mock.patch: ScheduleCommandService.create_schedule,
      global_invoker.execute_command and validate_command_data are patched
      for the admin path

Usage:
    pytest tests/unit/interfaces/api/test_schedules_worker_targeting.py -q

Notes:
    - _create_path reads the POST route's exact path from the router so a
      slash variant cannot answer 307 or 405.
    - _body is a minimal delayed schedule of the tool core.current_time.
    - The refusal is a 403 whose detail names "global tenant access"; the
      admin test only asserts the request is not refused.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import motet.interfaces.api.v1.schedules as schedules_module
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal

ADMIN = Principal(id="motet-admin", roles=["motet-admin"], tenant_id="operator", project_id="default")
USER = Principal(id="acme-user", roles=["user"], tenant_id="acme", project_id="default")


def _client_for(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(schedules_module.router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


def _create_path() -> str:
    """The create route's exact path (avoid a 405/307 on a slash variant)."""
    for route in schedules_module.router.routes:
        if "POST" in (getattr(route, "methods", None) or ()) and route.path.rstrip("/").endswith("schedules"):
            return route.path
    raise AssertionError("schedules create route not found")


def _body(**extra):
    return {
        "command_type": "core.tool_execution",
        "command_data": {"tool_name": "core.current_time", "parameters": {}},
        "schedule_type": "delayed",
        "delay_seconds": 30,
        **extra,
    }


def test_tenant_user_cannot_pin_a_worker() -> None:
    client = _client_for(USER)
    for extra in ({"target_worker_id": "core_globex_1"}, {"preferred_worker_ids": ["core_globex_1"]}):
        response = client.post(_create_path(), json=_body(**extra))
        assert response.status_code == 403, response.text
        assert "platform role" in response.json()["detail"]


def test_admin_may_pin_a_worker() -> None:
    with patch(
        "motet.core.commands.builtin.schedule.ScheduleCommandService.create_schedule",
        return_value=SimpleNamespace(),
    ), patch(
        "motet.core.workers.global_invoker.execute_command",
        return_value={"status": "completed", "result": {
            "status": "success", "data": {"schedule_id": "s1"}, "warnings": [],
            "metadata": {"command_id": "c1", "command_type": "core.schedule", "execution_time_ms": 1.0},
        }},
    ), patch(
        "motet.core.commands.command_data_classes.validate_command_data", return_value=None
    ):
        response = _client_for(ADMIN).post(
            _create_path(), json=_body(target_worker_id="core_globex_1")
        )
    assert response.status_code == 200, response.text
    assert response.json()["schedule_id"] == "s1"
