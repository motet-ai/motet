"""
Motet - Schedule Limits API Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    POST /api/v1/schedules takes max_executions and recurring_until and
    hands both to ScheduleCommandService.create_schedule; GET list and GET
    detail show them beside execution_count. A recurring_until without an
    offset is UTC and must be in the future; max_executions is at least 1.
    The create route answers with and without the trailing slash.

Dependencies:
    - motet.interfaces.api.v1.schedules: the router, mounted on a bare
      FastAPI app with get_current_principal overridden
    - fastapi.testclient.TestClient
    - unittest.mock.patch: ScheduleCommandService.create_schedule,
      global_invoker.execute_command, validate_command_data and the
      module's schedule_manager

Usage:
    pytest tests/unit/interfaces/api/test_schedules_limits.py -q

Notes:
    - The list and detail tests hand the module a manager whose schedules
      are real ScheduleMetadata rows in the caller's tenant.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import motet.interfaces.api.v1.schedules as schedules_module
from motet.core.orchestration.scheduling.models import ScheduleMetadata, ScheduleType
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal

USER = Principal(id="acme-user", roles=["user"], tenant_id="acme", project_id="default")
UNTIL = datetime(2099, 1, 1, tzinfo=timezone.utc)


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(schedules_module.router)
    app.dependency_overrides[get_current_principal] = lambda: USER
    return TestClient(app)


def _recurring(**extra: Any) -> Dict[str, Any]:
    return {
        "command_type": "core.tool_execution",
        "command_data": {"tool_name": "core.current_time", "parameters": {}},
        "schedule_type": "recurring",
        "interval_seconds": 60,
        **extra,
    }


def _post(body: Dict[str, Any], path: str = "/api/v1/schedules") -> tuple[Any, MagicMock]:
    create = MagicMock(return_value=SimpleNamespace())
    with patch(
        "motet.core.commands.builtin.schedule.ScheduleCommandService.create_schedule", create
    ), patch("motet.core.workers.global_invoker.initialize"), patch(
        "motet.core.workers.global_invoker.execute_command",
        return_value={"status": "completed", "result": {
            "status": "success", "data": {"schedule_id": "s1"}, "warnings": [],
            "metadata": {"command_id": "c1", "command_type": "core.schedule", "execution_time_ms": 1.0},
        }},
    ), patch(
        "motet.core.commands.command_data_classes.validate_command_data", return_value=None
    ):
        response = _client().post(path, json=body, follow_redirects=False)
    return response, create


@pytest.mark.parametrize("path", ["/api/v1/schedules", "/api/v1/schedules/"])
def test_create_answers_with_and_without_the_trailing_slash(path: str) -> None:
    response, create = _post(_recurring(), path)
    assert response.status_code == 200, (path, response.text)
    assert create.call_count == 1


def test_create_passes_both_limits_to_the_service() -> None:
    response, create = _post(_recurring(max_executions=3, recurring_until="2099-01-01T00:00:00Z"))
    assert response.status_code == 200, response.text
    assert create.call_args.kwargs["max_executions"] == 3
    assert create.call_args.kwargs["recurring_until"] == UNTIL


def test_create_reads_a_recurring_until_without_an_offset_as_utc() -> None:
    response, create = _post(_recurring(recurring_until="2099-01-01T00:00:00"))
    assert response.status_code == 200, response.text
    assert create.call_args.kwargs["recurring_until"] == UNTIL
    assert create.call_args.kwargs["max_executions"] is None


def test_create_refuses_a_recurring_until_in_the_past() -> None:
    response, create = _post(_recurring(recurring_until="2020-01-01T00:00:00Z"))
    assert response.status_code == 400
    assert "recurring_until" in response.json()["detail"]
    create.assert_not_called()


def test_create_refuses_max_executions_below_one() -> None:
    response, create = _post(_recurring(max_executions=0))
    assert response.status_code == 422
    create.assert_not_called()


def _schedule() -> ScheduleMetadata:
    return ScheduleMetadata(
        schedule_id="s1",
        command_id="c1",
        command_type="core.current_time",
        schedule_type=ScheduleType.RECURRING,
        interval_seconds=60,
        execution_count=2,
        max_executions=5,
        recurring_until=UNTIL,
        tenant_id="acme",
        created_by="acme-user",
    )


def test_list_and_detail_show_runs_beside_the_limits() -> None:
    manager = MagicMock()
    manager.list_schedules.return_value = [_schedule()]
    manager.get_schedule.return_value = _schedule()
    with patch.object(schedules_module, "schedule_manager", manager):
        client = _client()
        listed = client.get("/api/v1/schedules")
        detail = client.get("/api/v1/schedules/s1")
    assert listed.status_code == 200, listed.text
    assert detail.status_code == 200, detail.text
    for row in (listed.json()["schedules"][0], detail.json()["schedule"]):
        assert row["execution_count"] == 2
        assert row["max_executions"] == 5
        assert row["recurring_until"] == UNTIL.isoformat()
