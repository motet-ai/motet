"""
Motet - Workflow Step Call Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    A workflow marks each step's command with the step, and only that
    command (its parent is the workflow) answers ``step_of_workflow``, so
    ``core.tool_execution`` marks its frames as the step's while a tool an
    agent step calls does not. A step's time is its command's own execution
    time, not the clock across a suspended wait: a join keeps each child's
    metadata so steps run side by side are timed one by one.

Dependencies:
    - motet.core.workflow.executor_steps: step_of_workflow, _step_duration_ms

Usage:
    pytest tests/unit/core/test_workflow_step_calls.py -q
"""

from __future__ import annotations

from types import SimpleNamespace

from motet.core.commands.context.composition import MotetCompositionMixin
from motet.core.commands.response_models import parse_command_envelope
from motet.core.workflow.executor_steps import WORKFLOW_STEP_META_KEY, _ran_ms, _step_duration_ms, step_of_workflow

_MARK = {WORKFLOW_STEP_META_KEY: {"workflow_id": "user.acme.bing_search", "step_id": "type", "workflow_command_id": "wf-1"}}


def _command(parent: str, metadata: object = None) -> SimpleNamespace:
    return SimpleNamespace(metadata=_MARK if metadata is None else metadata,
                           distributed_context=SimpleNamespace(parent_command_id=parent))


def test_the_steps_own_command_is_the_step() -> None:
    assert step_of_workflow(_command("wf-1")) == {"workflow_id": "user.acme.bing_search", "step_id": "type"}


def test_a_command_further_down_inherits_the_mark_but_is_not_the_step() -> None:
    assert step_of_workflow(_command("agent-turn-7")) is None


def test_a_command_with_no_mark_is_no_step() -> None:
    assert step_of_workflow(_command("wf-1", metadata={})) is None
    assert step_of_workflow(SimpleNamespace()) is None


def test_a_steps_time_is_its_commands_own_run() -> None:
    ran = SimpleNamespace(last_metadata=SimpleNamespace(execution_time_ms=417.6))
    assert _step_duration_ms(ran, started=0.0) == 417
    unknown = SimpleNamespace(last_metadata=None)
    import time

    assert 0 <= _step_duration_ms(unknown, started=time.time()) < 1000


def test_a_run_time_reads_from_metadata_of_either_shape() -> None:
    assert _ran_ms({"execution_time_ms": 195.4}) == 195
    assert _ran_ms(SimpleNamespace(execution_time_ms=79)) == 79
    # A resumed join's own envelope says 0: that is no time, so the caller falls back.
    assert _ran_ms({"execution_time_ms": 0.0}) is None
    assert _ran_ms(None) is None


def test_a_join_keeps_each_childs_metadata_for_its_step() -> None:
    def child(ms: float) -> dict:
        return {"status": "success", "data": {"ok": True},
                "metadata": {"command_id": f"c{ms}", "command_type": "core.tool_execution", "execution_time_ms": ms}}

    resumed = parse_command_envelope({
        "status": "success",
        "data": {"results": [child(195.0), child(69.0)], "total_commands": 2},
        "metadata": {"command_id": "wf-1", "command_type": "core.gather", "execution_time_ms": 0.0},
    })
    context = MotetCompositionMixin()
    assert context._unwrap_join_envelope(resumed) == [{"ok": True}, {"ok": True}]
    assert [_ran_ms(m) for m in context._last_join_metadata] == [195, 69]
