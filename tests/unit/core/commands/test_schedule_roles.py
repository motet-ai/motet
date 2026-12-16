"""
Motet - Scheduled Run Roles Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    A schedule stores no roles: each run carries the roles its owner holds
    when it fires, read from the identity provider (``owner_roles``, tested
    with the fire in ``tests/unit/workers/test_schedule_owner_roles.py``).
    Admin tools and agent visibility read ``principal_roles`` from a
    command's metadata, so a role a caller wrote in ``schedule_context``,
    or a role a scheduling command carried, would let a regular user
    schedule an admin run: ScheduleCommand stores neither, the API records
    none (only who made the schedule) and the schedule tool none, whatever
    the model put in its ``context`` argument. The command answers a
    ``BaseCommandResponse`` whose data names the schedule, so ``motet.do``
    (and with it ``motet.schedules.create``) unwraps it, and the API reads
    it.

Dependencies:
    - motet.core.commands.builtin.schedule: ScheduleCommand,
      ScheduleCommandService
    - motet.interfaces.api.v1.schedules: the router on a bare FastAPI app
    - motet.core.tools.builtin.schedule_command: the agent tool

Usage:
    pytest tests/unit/core/commands/test_schedule_roles.py -q

Notes:
    - ScheduledCommandManager.schedule_command is patched to capture the
      target command; nothing is stored.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import motet.interfaces.api.v1.schedules as schedules_module
from motet.core.commands.builtin.schedule import ScheduleCommandService
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal


def _schedule_result(manager: Any) -> Dict[str, Any]:
    """What ScheduleCommand answers when ``manager`` stores (or fails to store) the target."""
    command = ScheduleCommandService.create_schedule(
        task_id="t1", target_command_type="core.tool_execution",
        target_command_data={"tool_name": "core.current_time", "parameters": {}},
        schedule_type="recurring", interval_seconds=30, max_executions=2,
        conversation_id="c1", tenant_id="globex", principal_id="globex-user",
    )
    with patch("motet.core.orchestration.scheduling.manager.ScheduledCommandManager", return_value=manager):
        return command._do_execute({})


def _stored(schedule_id: str = "s1") -> MagicMock:
    manager = MagicMock()
    manager.schedule_command.return_value = schedule_id
    return manager


def _invoker_result(schedule_id: str = "s1") -> Dict[str, Any]:
    """The invoker's transport layer around what ScheduleCommand answers."""
    return {"status": "completed", "result": _schedule_result(_stored(schedule_id))}


def test_the_command_answers_an_envelope_that_motet_do_unwraps() -> None:
    """motet.schedules.create goes through motet.do, which refuses a result that is not a BaseCommandResponse."""
    from motet.core.commands.context.composition import MotetCompositionMixin
    from motet.core.commands.response_models import CommandExecutionError

    reader = MotetCompositionMixin()
    envelope = reader._parse_envelope(_schedule_result(_stored("sched-9")))
    data = reader._unwrap_do_envelope(envelope, CommandExecutionError)
    assert data["schedule_id"] == "sched-9"
    assert data["schedule_type"] == "recurring" and data["target_command_type"] == "core.tool_execution"


def test_a_schedule_that_cannot_be_stored_raises_through_motet_do() -> None:
    import pytest

    from motet.core.commands.context.composition import MotetCompositionMixin
    from motet.core.commands.response_models import CommandExecutionError

    manager = MagicMock()
    manager.schedule_command.side_effect = RuntimeError("store down")
    reader = MotetCompositionMixin()
    envelope = reader._parse_envelope(_schedule_result(manager))
    assert envelope.status == "error"
    with pytest.raises(CommandExecutionError, match="store down"):
        reader._unwrap_do_envelope(envelope, CommandExecutionError)


def _fire_target(metadata: Dict[str, Any], schedule_context: Dict[str, Any]) -> Dict[str, Any]:
    """Run ScheduleCommand and return the metadata of the command it would store."""
    command = ScheduleCommandService.create_schedule(
        task_id="t1", target_command_type="core.tool_execution",
        target_command_data={"tool_name": "core.current_time", "parameters": {}},
        schedule_type="delayed", delay_seconds=30, schedule_context=schedule_context,
        conversation_id="c1", tenant_id="acme", principal_id="acme-user", metadata=metadata,
    )
    captured: List[Any] = []
    manager = MagicMock()
    manager.schedule_command.side_effect = lambda cmd, **_k: captured.append(cmd) or "sched-1"
    with patch("motet.core.orchestration.scheduling.manager.ScheduledCommandManager", return_value=manager):
        command._do_execute({})
    (target,) = captured
    return dict(target.distributed_context.metadata or {})


def test_no_role_is_stored_with_the_schedule() -> None:
    meta = _fire_target({"principal_roles": ["user"], "role": "tenant-admin"},
                        {"principal_roles": ["admin"], "role": "admin", "agent_id": "core.default"})
    assert "principal_roles" not in meta and "role" not in meta
    assert meta["agent_id"] == "core.default"  # the rest of the context still applies


def test_a_schedule_sets_none_of_motets_turn_stamps() -> None:
    """``schedule_context`` reaches the run's metadata without the stamps only Motet writes; the surface stays
    (the turn checks it) and so do the schedule's own settings."""
    meta = _fire_target({}, {
        "approvals_unavailable": False, "handoff_depth": 0, "tool_filter_metadata": {"x": 1},
        "memory_agent_scope_mode": "disabled", "conversation_primary_agent_id": "core.subagent",
        "surface_id": "ops", "model_name": "m", "declared_schedule": "nightly",
    })
    for key in ("approvals_unavailable", "handoff_depth", "tool_filter_metadata", "memory_agent_scope_mode",
                "conversation_primary_agent_id"):
        assert key not in meta, key
    assert (meta["surface_id"], meta["model_name"], meta["declared_schedule"]) == ("ops", "m", "nightly")


USER = Principal(id="acme-user", roles=["user"], tenant_id="acme", project_id="default")
ADMIN = Principal(id="motet-admin", roles=["motet-admin"], tenant_id="operator", project_id="default")


def _api_create(principal: Principal, **extra: Any) -> Dict[str, Any]:
    app = FastAPI()
    app.include_router(schedules_module.router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    path = next(r.path for r in schedules_module.router.routes
                if "POST" in (getattr(r, "methods", None) or ()) and r.path.rstrip("/").endswith("schedules"))
    create = MagicMock(return_value=SimpleNamespace())
    answer = _invoker_result("s1")
    with patch("motet.core.commands.builtin.schedule.ScheduleCommandService.create_schedule", create), \
            patch("motet.core.workers.global_invoker.initialize"), \
            patch("motet.core.workers.global_invoker.execute_command",
                  return_value=answer), \
            patch("motet.core.commands.command_data_classes.validate_command_data", return_value=None):
        body = {"command_type": "core.tool_execution", "command_data": {"tool_name": "core.current_time", "parameters": {}},
                "schedule_type": "delayed", "delay_seconds": 30, **extra}
        response = TestClient(app).post(path, json=body)
    assert response.status_code < 400, response.text
    assert response.json()["schedule_id"] == "s1"
    return create.call_args.kwargs


def test_the_api_records_who_made_it_and_no_roles() -> None:
    kwargs = _api_create(USER, schedule_context={"principal_roles": ["admin"]})
    assert kwargs["metadata"] == {"made_by": "acme-user"}


def test_a_schedule_an_admin_makes_for_someone_else_records_the_admin_as_its_maker() -> None:
    kwargs = _api_create(ADMIN, tenant_id="acme", created_by="acme-user")
    assert kwargs["principal_id"] == "acme-user" and kwargs["metadata"] == {"made_by": "motet-admin"}


def test_the_schedule_tool_records_no_roles() -> None:
    from motet.core.tools.builtin.schedule_command import run

    create = MagicMock(return_value=object())
    answer = _invoker_result("s1")
    with patch("motet.core.tools.builtin.schedule_command.get_runtime_stack",
               return_value=SimpleNamespace(_task_id="t1", _conversation_id="c1")), \
            patch("motet.core.tools.builtin.schedule_command.get_tool_execution_context",
                  return_value={"principal_roles": ["user"]}), \
            patch("motet.core.workers.invoker_context.resolve_current_identity",
                  return_value=SimpleNamespace(tenant_id="acme", principal_id="acme-user")), \
            patch("motet.core.commands.builtin.schedule.ScheduleCommandService.create_schedule", create), \
            patch("motet.core.workers.global_invoker.initialize"), \
            patch("motet.core.workers.global_invoker.execute_command",
                  return_value=answer):
        result = run({"command_type": "core.current_time", "command_data": {}, "schedule_type": "delayed",
             "delay_seconds": 30, "context": {"principal_roles": ["admin"]}})
    assert "metadata" not in create.call_args.kwargs
    assert "s1" in str(result)


def test_a_recurring_schedules_limits_reach_the_scheduled_command() -> None:
    """max_executions and recurring_until are fields of ScheduleData and land on the command the scheduler stores."""
    from datetime import datetime, timezone

    command = ScheduleCommandService.create_schedule(
        task_id="t1", target_command_type="core.tool_execution",
        target_command_data={"tool_name": "core.current_time", "parameters": {}},
        schedule_type="recurring", interval_seconds=60, max_executions=3,
        recurring_until="2026-12-31T00:00:00Z",
        conversation_id="c1", tenant_id="acme", principal_id="acme-user",
    )
    assert command.data.max_executions == 3
    captured: List[Any] = []
    manager = MagicMock()
    manager.schedule_command.side_effect = lambda cmd, **_k: captured.append(cmd) or "sched-1"
    with patch("motet.core.orchestration.scheduling.manager.ScheduledCommandManager", return_value=manager):
        command._do_execute({})
    (target,) = captured
    assert target.distributed_context.max_executions == 3
    assert target.distributed_context.recurring_until == datetime(2026, 12, 31, tzinfo=timezone.utc)


def test_a_recurring_until_without_an_offset_is_utc() -> None:
    """The scheduler compares recurring_until with an aware now, so ScheduleData never holds a naive time."""
    from datetime import datetime, timezone

    from motet.core.commands.command_data_classes import ScheduleData

    data = ScheduleData(target_command_type="core.current_time", target_command_data={},
                        schedule_type="recurring", recurring_until="2026-12-31T00:00:00")
    assert data.recurring_until == datetime(2026, 12, 31, tzinfo=timezone.utc)
