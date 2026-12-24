"""
Motet - Workflow step gate tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    A step names a command open to a workflow's author
    (``OpenTo.AUTHORS`` or wider) or a bundle's command. The executor
    refuses a command only Motet itself sends before it is dispatched,
    whichever way the run started, and a step sets nothing on its command's
    run but the time limit.

Dependencies:
    - motet.core.workflow: the executor and the step model
    - motet.core.commands.open_to: the marks

Usage:
    pytest tests/unit/core/orchestration/test_workflow_step_gate.py -q

Notes:
    - ``_Motet`` records what a step would dispatch; nothing is sent.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.workflow import Workflow, WorkflowExecutor, WorkflowStep


class _Motet:
    """The parts of a command's context a step run uses; ``sent`` is what would have been dispatched."""

    tenant_id, project_id, principal_id = "acme", "default", "bob"
    task_id, conversation_id, command_id = "task-1", "conv-1", "cmd-1"
    stream_key = None
    replaying = False

    def __init__(self) -> None:
        self.metadata: Dict[str, Any] = {}
        self.sent: List[Any] = []

    def stream_event(self, *_a: Any, **_k: Any) -> None:
        return None

    def do(self, command: Any, data: Any = None, **options: Any) -> Dict[str, Any]:
        self.sent.append((command, data, options))
        return {"ok": True}


@pytest.fixture(autouse=True)
def _commands() -> None:
    from motet.core.commands.distributed import DistributedCommand

    DistributedCommand._ensure_commands_registered()


def _run(command_type: str, command_data: Dict[str, Any], **step: Any) -> _Motet:
    motet = _Motet()
    workflow = Workflow(workflow_id="wf", name="wf", steps={
        "s1": WorkflowStep(step_id="s1", name="s1", command_type=command_type, command_data=command_data, **step)})
    try:
        WorkflowExecutor().execute_workflow(workflow, motet)
    except Exception as exc:
        motet.refused = str(exc)  # type: ignore[attr-defined]
    return motet


@pytest.mark.parametrize("command_type, command_data", [
    # The platform does it for the organization's own seat: a colleague's workspaces, files included.
    ("core.discard_conversation_workspaces", {"tenant_id": "acme", "conversation_ids": ["alices-conversation"]}),
    ("core.conversation_shelf_page", {"conversation_id": "alices-conversation"}),
    # Events a bundle's handler would take as the platform's.
    ("core.event_handler_invoke", {"bundle_id": "shop", "handler": "paid", "handler_id": "shop:paid",
                                   "batch_id": "b1", "events": [{"kind": "order.paid"}]}),
    # They run the commands named inside them.
    ("core.gather", {"commands": []}),
    ("gather", {"commands": []}),
    ("core.map", {"command_type": "core.ensure_tenant_seat", "inputs": [{"tenant_id": "acme"}]}),
])
def test_a_step_cannot_run_an_internal_command(command_type: str, command_data: Dict[str, Any]) -> None:
    motet = _run(command_type, command_data)
    assert motet.sent == []
    assert "cannot be a workflow step" in motet.refused


@pytest.mark.parametrize("command_type, command_data", [
    ("core.tool_execution", {"tool_name": "core.current_time", "parameters": {}}),
    ("core.agent_loop", {"input": "Score this lead"}),
    ("finalize_turn", {"assistant_response": "named without its namespace"}),
])
def test_a_step_runs_what_is_open_to_its_author(command_type: str, command_data: Dict[str, Any]) -> None:
    assert len(_run(command_type, command_data).sent) == 1


@pytest.mark.parametrize("setting", [
    {"target_worker_id": "core_w9"},
    {"cancel_scopes": []},
    {"conversation_id": "alices-conversation"},
    {"metadata": {"workflow_nesting_depth": -1000}},
    {"timeout_secs": 30},
])
def test_a_step_names_no_dispatch_option_but_its_timeout(setting: Dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=next(iter(setting))):
        WorkflowStep(step_id="s1", name="s1", command_type="core.tool_execution",
                     command_data={"tool_name": "core.current_time", "parameters": {}}, execution_context=setting)


def test_a_steps_timeout_reaches_its_command() -> None:
    (sent,) = _run("core.tool_execution", {"tool_name": "core.current_time", "parameters": {}},
                   execution_context={"timeout_seconds": 30}).sent
    assert sent[2]["timeout_seconds"] == 30
