"""
Motet - Schedule Limits Tool Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    The schedule tools carry max_executions and recurring_until:
    core.schedule_command takes both and hands them to
    ScheduleCommandService.create_schedule; core.scheduled_commands_list,
    core.manage_schedule and the admin schedule summary show them beside
    execution_count.

Dependencies:
    - motet.core.tools.builtin.schedule_command / scheduled_commands_list /
      manage_schedule / admin_tools: the tools' run functions
    - unittest.mock.patch: runtime stack, identity, the schedule service,
      the invoker and ScheduledCommandManager

Usage:
    pytest tests/unit/core/tools/test_schedule_limits_tools.py -q

Notes:
    - The listing and change tools ask the platform worker
      (``platform_request.ask_platform``); the tests answer in-process with the
      platform's own logic over a mocked ScheduledCommandManager, so nothing
      is stored. The admin schedule summary already runs on the platform
      worker and reads its ScheduledCommandManager directly, so that test
      patches the manager class.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterator
from unittest.mock import MagicMock, patch

from motet.core.orchestration.scheduling.models import ScheduleMetadata, ScheduleStatus, ScheduleType

UNTIL = datetime(2099, 1, 1, tzinfo=timezone.utc)
IDENTITY = SimpleNamespace(tenant_id="acme", project_id="default", principal_id="acme-user")


@contextmanager
def _tool_context(module: str) -> Iterator[None]:
    with patch(f"{module}.get_runtime_stack", return_value=SimpleNamespace()), patch(
        "motet.core.workers.invoker_context.resolve_current_identity", return_value=IDENTITY
    ):
        yield


def _schedule_command(params: Dict[str, Any]) -> tuple[Dict[str, Any], MagicMock]:
    from motet.core.tools.builtin.schedule_command import run

    create = MagicMock(return_value=object())
    with _tool_context("motet.core.tools.builtin.schedule_command"), patch(
        "motet.core.commands.builtin.schedule.ScheduleCommandService.create_schedule", create
    ), patch("motet.core.workers.global_invoker.initialize"), patch(
        "motet.core.workers.global_invoker.execute_command",
        return_value={"status": "success", "schedule_id": "sched-1"},
    ):
        out = run({
            "command_type": "core.agent_turn",
            "command_data": {"messages": [{"role": "user", "content": "hi"}]},
            "schedule_type": "recurring",
            "interval_seconds": 60,
            **params,
        })
    return out, create


def test_schedule_command_passes_both_limits() -> None:
    out, create = _schedule_command({"max_executions": 3, "recurring_until": "2099-01-01T00:00:00Z"})
    assert out.get("status") == "success", out
    assert create.call_args.kwargs["max_executions"] == 3
    assert create.call_args.kwargs["recurring_until"] == UNTIL
    assert out["result"]["max_executions"] == 3
    assert out["result"]["recurring_until"] == UNTIL.isoformat()


def test_schedule_command_reads_a_recurring_until_without_an_offset_as_utc() -> None:
    out, create = _schedule_command({"recurring_until": "2099-01-01T00:00:00"})
    assert out.get("status") == "success", out
    assert create.call_args.kwargs["recurring_until"] == UNTIL


def test_schedule_command_refuses_a_bad_or_past_recurring_until() -> None:
    for value, needle in (("next tuesday", "invalid recurring_until"), ("2020-01-01T00:00:00Z", "future")):
        out, create = _schedule_command({"recurring_until": value})
        assert out.get("status") == "error"
        assert needle in out["error"]
        create.assert_not_called()


def test_schedule_command_refuses_max_executions_below_one() -> None:
    out, create = _schedule_command({"max_executions": 0})
    assert out.get("status") == "error"
    assert "max_executions" in out["error"]
    create.assert_not_called()


def _schedule(**overrides: Any) -> ScheduleMetadata:
    fields: Dict[str, Any] = dict(
        schedule_id="s1",
        command_id="c1",
        command_type="core.current_time",
        schedule_type=ScheduleType.RECURRING,
        interval_seconds=60,
        execution_count=2,
        max_executions=5,
        recurring_until=UNTIL,
        tenant_id="acme",
        project_id="default",
        created_by="acme-user",
    )
    fields.update(overrides)
    return ScheduleMetadata(**fields)


def _platform(manager: Any) -> Any:
    """``ask_platform`` answered in-process: what the platform worker runs for each command."""
    from motet.core.orchestration.scheduling import requests

    def _ask(command: Any, data: Any, *, tenant_id: str, project_id: Any, principal_id: Any, **_kw: Any) -> Any:
        if type(data).__name__ == "ScheduleListData":
            return requests.list_schedules_for(
                manager, tenant_id=tenant_id, project_id=project_id, principal_id=principal_id, status=data.status,
                schedule_type=data.schedule_type, limit=data.limit, offset=data.offset,
                include_metadata=data.include_metadata,
            )
        return requests.change_schedule_for(
            manager, schedule_id=data.schedule_id, action=data.action, tenant_id=tenant_id, project_id=project_id,
            principal_id=principal_id,
        )

    return _ask


def test_scheduled_commands_list_shows_the_limits_without_metadata() -> None:
    from motet.core.tools.builtin.scheduled_commands_list import run

    manager = MagicMock()
    manager.list_schedules.return_value = [_schedule()]
    with _tool_context("motet.core.tools.builtin.scheduled_commands_list"), patch(
        "motet.core.workers.platform_request.ask_platform", _platform(manager)
    ):
        out = run({"include_metadata": False})
    (row,) = out["result"]["schedules"]
    assert (row["execution_count"], row["max_executions"], row["recurring_until"]) == (2, 5, UNTIL.isoformat())


def test_scheduled_commands_list_names_the_next_page_only_after_a_full_one() -> None:
    from motet.core.tools.builtin.scheduled_commands_list import run

    manager = MagicMock()
    manager.list_schedules.return_value = [_schedule(), _schedule()]
    with _tool_context("motet.core.tools.builtin.scheduled_commands_list"), patch(
        "motet.core.workers.platform_request.ask_platform", _platform(manager)
    ):
        full = run({"limit": 2, "offset": 4})["result"]
        short = run({"limit": 50})["result"]
    assert full["next_offset"] == 6
    assert short["next_offset"] is None


def test_manage_schedule_reports_the_limits_after_an_action() -> None:
    from motet.core.tools.builtin.manage_schedule import run

    manager = MagicMock()
    manager.get_schedule.side_effect = [_schedule(), _schedule(status=ScheduleStatus.PAUSED)]
    manager.suspend_schedule.return_value = True
    with _tool_context("motet.core.tools.builtin.manage_schedule"), patch(
        "motet.core.workers.platform_request.ask_platform", _platform(manager)
    ):
        out = run({"schedule_id": "s1", "action": "suspend"})
    result = out["result"]
    assert result["current_status"] == "paused"
    assert (result["execution_count"], result["max_executions"], result["recurring_until"]) == (
        2, 5, UNTIL.isoformat(),
    )


def test_admin_schedule_summary_shows_the_limits() -> None:
    from motet.core.tools.builtin.admin_tools import run_get_schedule_summary

    manager = MagicMock()
    manager.list_schedules.return_value = [_schedule()]
    with patch(
        "motet.core.tools.builtin.admin_tools._runtime_context",
        return_value={"tenant_id": "acme", "project_id": "default"},
    ), patch("motet.core.orchestration.scheduling.manager.ScheduledCommandManager", return_value=manager):
        out = run_get_schedule_summary({})
    (row,) = out["result"]["schedules"]
    assert (row["execution_count"], row["max_executions"], row["recurring_until"]) == (2, 5, UNTIL.isoformat())
