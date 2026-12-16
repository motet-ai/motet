"""
Motet - Conditional schedules are refused

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Nothing evaluates a schedule condition, so a conditional schedule could
    be created and never fire. Every create path refuses ``conditional``
    with one message (``core.schedule`` / ``motet.schedules.create`` through
    ``ScheduleData``, the schedules API, the ``core.schedule_command`` tool,
    the CLI), the models carry no condition fields, and there is no
    condition-check job.

Dependencies:
    - pydantic: the models' validation errors
    - motet.core.commands.distributed_types: ScheduleType and the refusal message

Usage:
    pytest tests/unit/core/test_conditional_schedules_refused.py -q

Notes:
    - The record's CHECK on ``catalog.schedules`` is covered against
      Postgres (tests/integration/test_catalog_schedules_postgres.py).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from motet.core.commands.distributed import ScheduleType
from motet.core.orchestration.scheduling.models import ScheduleMetadata

REFUSED = "conditional schedules are not supported"


def test_conditional_is_not_a_schedule_type_and_no_model_carries_a_condition() -> None:
    from motet.core.commands.command_data_classes import ScheduleData
    from motet.core.commands.distributed_types import DistributedCommandContext
    from motet.core.tools.builtin.schedule_command import ScheduleCommandParams
    from motet.interfaces.api.v1.schedules import CreateScheduleRequest

    assert {t.value for t in ScheduleType} == {"immediate", "delayed", "recurring"}
    for model in (ScheduleMetadata, DistributedCommandContext, ScheduleData, ScheduleCommandParams,
                  CreateScheduleRequest):
        assert not [name for name in model.model_fields if name.startswith("condition")], model.__name__


def test_core_schedule_and_motet_schedules_create_refuse_conditional() -> None:
    from motet.core.commands.command_data_classes import ScheduleData

    with pytest.raises(ValidationError, match=REFUSED):
        ScheduleData(target_command_type="core.agent_turn", target_command_data={}, schedule_type="conditional")
    with pytest.raises(ValidationError, match="immediate, delayed, recurring"):
        ScheduleData(target_command_type="core.agent_turn", target_command_data={}, schedule_type="weekly")
    assert ScheduleData(target_command_type="core.agent_turn", target_command_data={},
                        schedule_type="Recurring").schedule_type == "recurring"


def test_the_schedules_api_refuses_conditional() -> None:
    from motet.interfaces.api.v1.schedules import CreateScheduleRequest

    with pytest.raises(ValidationError, match=REFUSED):
        CreateScheduleRequest(command_type="core.agent_turn", command_data={}, schedule_type="conditional")


def test_the_schedule_command_tool_refuses_conditional() -> None:
    from motet.core.tools.builtin.schedule_command import run

    with patch(
        "motet.core.tools.builtin.schedule_command.get_runtime_stack",
        return_value=SimpleNamespace(_task_id="t1", _conversation_id="c1"),
    ), patch(
        "motet.core.workers.invoker_context.resolve_current_identity",
        return_value=SimpleNamespace(tenant_id="tenant", principal_id="user"),
    ):
        out = run({"command_type": "core.agent_turn",
                   "command_data": {"messages": [{"role": "user", "content": "hi"}]},
                   "schedule_type": "conditional", "condition_expression": "x > 1"})
    assert out.get("status") == "error"
    assert REFUSED in (out.get("error") or "")


def test_the_cli_offers_no_conditional_type() -> None:
    from motet_sdk.cli.schedules import schedules_group

    create = schedules_group.commands["create"]
    option = next(p for p in create.params if p.name == "schedule_type")
    assert "conditional" not in option.type.choices


def test_there_is_no_condition_check_job() -> None:
    from motet.core.workers import schedule_tasks

    assert not hasattr(schedule_tasks, "check_conditional_schedules")
    assert "imf.schedules.condition_check" not in schedule_tasks.broker.get_all_tasks()
