"""
Motet - Schedules Take No Worker Option Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Nobody who makes a schedule picks the worker it runs on or a priority.
    The create route, ``core.schedule``'s data, the agent's schedule tool,
    the stored record and the SDK's helper have no such field, and a value
    sent anyway never reaches the command the schedule runs.

Dependencies:
    - motet.interfaces.api.v1.schedules, motet.core.tools.builtin.schedule_command,
      motet.core.commands.command_data_classes, motet.core.orchestration.scheduling.models,
      motet_sdk.process.interface: the places a schedule is described
    - motet.core.commands.builtin.schedule: ScheduleCommand, for the value sent anyway

Usage:
    pytest tests/unit/interfaces/api/test_schedules_no_worker_options.py -q
"""

from __future__ import annotations

from typing import Any, Dict, Set
from unittest.mock import MagicMock, patch

import pytest

from motet.core.commands.builtin.schedule import ScheduleCommand
from motet.core.commands.command_data_classes import ScheduleData
from motet.core.orchestration.scheduling.models import ScheduleMetadata
from motet.core.tools.builtin import schedule_command as schedule_tool
from motet.interfaces.api.v1 import schedules as schedules_api
from motet_sdk.process.interface import interface

REMOVED = {"target_worker_id", "preferred_worker_ids", "worker_affinity", "avoid_worker_ids", "priority"}


def _models(module: Any) -> Dict[str, Set[str]]:
    """Each pydantic model the module defines itself, with its field names."""
    return {name: set(value.model_fields) for name, value in vars(module).items()
            if isinstance(value, type) and hasattr(value, "model_fields") and value.__module__ == module.__name__}


@pytest.mark.parametrize("module", [schedules_api, schedule_tool], ids=["api", "tool"])
def test_no_request_for_a_schedule_names_a_worker_or_a_priority(module: Any) -> None:
    models = _models(module)
    assert any("schedule_type" in fields for fields in models.values())
    assert {name: fields & REMOVED for name, fields in models.items() if fields & REMOVED} == {}


def test_neither_the_commands_data_nor_the_record_nor_the_sdk_has_them() -> None:
    assert not set(ScheduleData.model_fields) & REMOVED
    assert not set(ScheduleMetadata.model_fields) & REMOVED
    options = interface().methods["schedules.create"]["params"]["properties"]["kwargs"]["properties"]
    assert not set(options) & REMOVED


def test_a_worker_sent_anyway_never_reaches_the_target() -> None:
    """The raw data a hostile seat could write: the schedule is made, its target is not pinned."""
    command = ScheduleCommand(
        task_id="t1", conversation_id="c1", tenant_id="acme", principal_id="ada",
        data=ScheduleData.model_validate({
            "target_command_type": "core.agent_turn",
            "target_command_data": {"messages": [{"role": "user", "content": "hi"}]},
            "schedule_type": "recurring", "interval_seconds": 3600,
            "target_worker_id": "core_globex_1", "avoid_worker_ids": ["core_acme_1"], "priority": 10,
        }),
    )
    manager = MagicMock()
    manager.schedule_command.return_value = "s1"
    with patch("motet.core.orchestration.scheduling.manager.ScheduledCommandManager", return_value=manager):
        answer = command._do_execute({})
    assert answer["status"] == "success", answer
    target = manager.schedule_command.call_args.args[0]
    assert target.distributed_context.target_worker_id is None
    assert target.distributed_context.avoid_worker_ids == []
    assert command.distributed_context.target_worker_id is None
