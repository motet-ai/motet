"""
Motet - A command keeps the time it was made across its slices

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-19

Description:
    The audit record folds a command's events into one row keyed by the
    envelope's ``created_at``. A resumable command is rebuilt from its
    transport by every worker slice and serialized again when it suspends;
    these tests hold that it keeps the ``created_at`` it was made with, so
    a resume slice's events land on the first slice's row and not on a
    row of their own that stays ``suspended``. The budget a slice hands its
    children still counts from when that slice started
    (``distribution_started_at``), not from when the command was made.

Dependencies:
    - motet.core.commands.builtin.tool: ``tool_execution`` as the command under test
    - motet.core.commands.distributed: transport serialization and rebuild
    - motet.core.audit.events: ``CommandAuditRecorder`` (the row key an event carries)
    - motet.core.commands.context: ``remaining_command_timeout_seconds``

Usage:
    pytest tests/unit/core/commands/test_created_at_kept.py -q
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from motet.core.audit.events import CommandAuditRecorder
from motet.core.commands.builtin.tool import tool_execution
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.commands.context import remaining_command_timeout_seconds
from motet.core.commands.distributed import DistributedCommand

pytestmark = pytest.mark.unit


def _made_earlier() -> DistributedCommand:
    command = tool_execution(task_id="t-1", tenant_id="acme", principal_id="ada", project_id="default",
                             conversation_id="c-1",
                             data=ToolExecutionData(tool_name="core.web_search", parameters={"query": "q"}))
    command.distributed_context.created_at = datetime.utcnow() - timedelta(minutes=5)
    return command


def _envelope(transport: str) -> dict:
    return json.loads(transport)["envelope"]


def test_a_command_rebuilt_from_its_transport_keeps_when_it_was_made() -> None:
    command = _made_earlier()
    made = command.distributed_context.created_at
    first = command.serialize_for_transport()

    rebuilt = DistributedCommand.deserialize_from_transport(first)
    assert rebuilt.distributed_context.created_at == made
    # What a slice stores when it suspends, and the resume slice is sent: the same time, so the same row.
    again = rebuilt.serialize_for_transport()
    assert _envelope(again)["created_at"] == _envelope(first)["created_at"] == made.isoformat()


def test_every_slices_audit_events_carry_the_first_slices_row_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "true")  # the unit suite turns audit events off
    first = _made_earlier().serialize_for_transport()
    resumed = DistributedCommand.deserialize_from_transport(first)
    resumed.distributed_context.resume_epoch = 1
    second = resumed.serialize_for_transport()

    keys = {CommandAuditRecorder.from_transport(t, worker_id="w-1")._fields("started")["created_at"]
            for t in (first, second)}
    assert keys == {_envelope(first)["created_at"]}


def test_a_new_command_is_made_now() -> None:
    before = datetime.utcnow()
    command = tool_execution(task_id="t-2", tenant_id="acme", principal_id="ada", project_id="default",
                             data=ToolExecutionData(tool_name="core.web_search", parameters={"query": "q"}))
    assert before <= command.distributed_context.created_at <= datetime.utcnow()
    assert command.distribution_started_at is None


def test_the_budget_counts_from_the_slices_start_not_from_when_the_command_was_made() -> None:
    command = _made_earlier()
    command.distributed_context.timeout_seconds = 120
    # Five minutes after it was made, with no slice start recorded, nothing is left but the floor.
    assert remaining_command_timeout_seconds(command) == 1
    # A worker records when its slice began (``command_tasks``); the budget runs from there.
    command.distribution_started_at = datetime.utcnow()
    assert remaining_command_timeout_seconds(command) in (119, 120)


def test_the_budget_of_a_bare_context_still_reads_created_at() -> None:
    command = SimpleNamespace(distributed_context=SimpleNamespace(
        timeout_seconds=60, created_at=datetime.utcnow() - timedelta(seconds=30)))
    assert remaining_command_timeout_seconds(command) in (29, 30)
