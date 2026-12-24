"""
Motet - Workflow Suspend Wait Policy Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    Unit coverage for workflow step-wait suspension: the env flag plus
    journal-active policy, allocate-once workflow_run_id and isolate mint,
    and executor wiring (do / join get suspend=True when the policy is on).

Usage:
    pytest tests/unit/core/test_workflow_suspend.py -q
"""

from __future__ import annotations

from typing import Any, Dict
import os
from unittest.mock import Mock, patch


from motet.core.commands.continuation import ContinuationJournal
from motet.core.commands.open_to import OpenTo
from motet.core.workflow import Workflow, WorkflowStep
from motet.core.workflow.checkpoint import allocate_workflow_run_id_once
from motet.core.workflow.executor import WorkflowExecutor
from motet.core.workflow.executor_steps import WORKFLOW_STEP_META_KEY
from motet.core.commands.suspend_policy import suspend_workflow_waits


class _MemRedis:
    """Minimal get/set stub returning bytes like a non-decoding Redis client."""

    def __init__(self) -> None:
        self._store: Dict[str, bytes] = {}

    def get(self, key: str):
        return self._store.get(key)

    def set(self, key: str, value: Any, ex: Any = None):
        raw = value if isinstance(value, (bytes, bytearray)) else str(value).encode()
        self._store[key] = raw
        return True


def test_workflow_suspend_policy_requires_flag_and_journal(monkeypatch) -> None:
    class _Ctx:
        pass

    ctx = _Ctx()
    monkeypatch.delenv("MOTET_WORKFLOW_SUSPEND_WAITS", raising=False)
    assert suspend_workflow_waits(ctx) is False

    monkeypatch.setenv("MOTET_WORKFLOW_SUSPEND_WAITS", "1")
    assert suspend_workflow_waits(ctx) is False  # no journal — not resumable

    ctx._continuation_journal = ContinuationJournal("cmd-wf", [])
    assert suspend_workflow_waits(ctx) is True

    monkeypatch.setenv("MOTET_WORKFLOW_SUSPEND_WAITS", "off")
    assert suspend_workflow_waits(ctx) is False


def test_workflow_run_id_once_is_replay_stable() -> None:
    redis = _MemRedis()
    motet = Mock()
    motet.redis = redis
    motet.tenant_id = None

    first = allocate_workflow_run_id_once(motet, once_id="cmd-wf-1")
    again = allocate_workflow_run_id_once(motet, once_id="cmd-wf-1")
    other = allocate_workflow_run_id_once(motet, once_id="cmd-wf-2")
    assert again == first
    assert first.startswith("wfrun-")
    assert other != first


def test_isolate_mint_once_is_replay_stable() -> None:
    from motet.core.conversations.lineage import mint_isolated_conversation

    redis = _MemRedis()
    first = mint_isolated_conversation(
        "parent-1",
        tenant_id=None,
        once_id="cmd-wf-1:review",
        redis_client=redis,
    )
    again = mint_isolated_conversation(
        "parent-1",
        tenant_id=None,
        once_id="cmd-wf-1:review",
        redis_client=redis,
    )
    assert again.conversation_id == first.conversation_id
    assert again.parent_conversation_id == first.parent_conversation_id


def test_workflow_execution_and_resume_are_resumable() -> None:
    from motet.core.commands.builtin.workflow import (
        resume_workflow,
        workflow_execution,
    )
    from motet.core.commands.command_data_classes import (
        ResumeWorkflowData,
        WorkflowExecutionData,
    )

    exec_cmd = workflow_execution(
        task_id="wf-resumable",
        data=WorkflowExecutionData(workflow_id="demo"),
    )
    resume_cmd = resume_workflow(
        task_id="wf-resume-resumable",
        data=ResumeWorkflowData(workflow_run_id="wfrun-demo"),
    )
    assert exec_cmd._get_resumable() is True
    assert resume_cmd._get_resumable() is True


def _two_step_workflow(*, parallel: bool) -> Workflow:
    second_deps = [] if parallel else ["step1"]
    return Workflow(
        workflow_id="suspend_demo",
        name="Suspend demo",
        steps={
            "step1": WorkflowStep(
                step_id="step1",
                name="Step 1",
                command_type="tool_execution",
                command_data={"tool_name": "test_tool"},
                dependencies=[],
            ),
            "step2": WorkflowStep(
                step_id="step2",
                name="Step 2",
                command_type="tool_execution",
                command_data={"tool_name": "test_tool"},
                dependencies=second_deps,
            ),
        },
    )


def _motet_with_journal() -> Mock:
    motet = Mock()
    motet.tenant_id = None
    motet.task_id = "task_123"
    motet.conversation_id = "conv_456"
    motet.command_id = "cmd-wf-susp"
    motet.events = Mock()
    motet.events.publish = Mock()
    motet.metadata = {}
    motet.replaying = False
    motet.redis = _MemRedis()
    motet._continuation_journal = ContinuationJournal("cmd-wf-susp", [])
    motet.stream_event = Mock()
    motet.publish_event = Mock()
    return motet


@patch("motet.core.commands.command_type_registry.command_type_registry")
def test_executor_passes_suspend_on_step_do(mock_registry, monkeypatch) -> None:
    monkeypatch.setenv("MOTET_WORKFLOW_SUSPEND_WAITS", "1")
    mock_reg = Mock(command_type="core.tool_execution", open_to=OpenTo.MEMBERS)
    mock_reg.implementation = Mock()
    mock_reg.data_class = Mock(return_value=Mock())
    mock_registry.get.return_value = mock_reg

    motet = _motet_with_journal()
    motet.do = Mock(return_value={"status": "success", "data": "ok"})

    executor = WorkflowExecutor()
    result = executor.execute_workflow(_two_step_workflow(parallel=False), motet)

    assert "step_results" in result
    assert motet.do.call_count == 2
    for call in motet.do.call_args_list:
        assert call.kwargs.get("suspend") is True


def test_executor_resolves_unprefixed_core_command(monkeypatch) -> None:
    """Live steps often omit the core. prefix; prepare must still resolve."""
    monkeypatch.setenv("MOTET_WORKFLOW_SUSPEND_WAITS", "1")
    from tests.fixtures.commands.decorator_echo import test_decorator_command  # noqa: F401
    from motet.core.workflow.utils import step_command

    motet = _motet_with_journal()
    motet.do = Mock(return_value={"status": "success", "original_message": "alpha"})
    workflow = Workflow(
        workflow_id="unprefixed",
        name="Unprefixed",
        steps={
            "one": WorkflowStep(
                step_id="one",
                name="One",
                command_type="test_decorator_command",
                command_data={"message": "alpha", "count": 1},
                dependencies=[],
            ),
        },
    )
    result = WorkflowExecutor().execute_workflow(workflow, motet)
    assert result["step_results"]["one"]["status"] == "success"
    assert motet.do.call_args.args[0] is step_command("test_decorator_command").implementation


@patch("motet.core.commands.command_type_registry.command_type_registry")
def test_executor_joins_parallel_level_when_suspending(mock_registry, monkeypatch) -> None:
    monkeypatch.setenv("MOTET_WORKFLOW_SUSPEND_WAITS", "1")
    mock_reg = Mock(command_type="core.tool_execution", open_to=OpenTo.MEMBERS)
    # Calling the command function itself builds a command with no task or tenant.
    mock_reg.implementation = Mock(side_effect=AssertionError("a join child is built by the context, not called"))
    mock_reg.data_class = Mock(return_value=Mock())
    mock_registry.get.return_value = mock_reg

    motet = _motet_with_journal()
    motet.do = Mock(side_effect=AssertionError("parallel level must join, not do"))
    children = [Mock(name="child1"), Mock(name="child2")]
    motet._build_child_command = Mock(side_effect=children)
    motet.join = Mock(return_value=[{"ok": 1}, {"ok": 2}])

    executor = WorkflowExecutor()
    result = executor.execute_workflow(_two_step_workflow(parallel=True), motet)

    assert "step_results" in result
    assert motet.join.call_count == 1
    assert motet.join.call_args.kwargs.get("suspend") is True
    assert motet.join.call_args.args[0] == children
    assert motet.do.call_count == 0
    built = motet._build_child_command.call_args_list
    assert [c.args[0] for c in built] == [mock_reg.implementation, mock_reg.implementation]
    assert sorted(c.kwargs["metadata"][WORKFLOW_STEP_META_KEY]["step_id"] for c in built) == ["step1", "step2"]


@patch("motet.core.commands.command_type_registry.command_type_registry")
def test_a_journaled_run_joins_a_parallel_level_while_parking(mock_registry, monkeypatch) -> None:
    """Waits that park still join a level when the run keeps a journal: its steps on their own threads would
    take journal indexes in call order and record them in completion order ("journal is append-only")."""
    monkeypatch.delenv("MOTET_WORKFLOW_SUSPEND_WAITS", raising=False)
    mock_reg = Mock(command_type="core.tool_execution", open_to=OpenTo.MEMBERS)
    mock_reg.data_class = Mock(return_value=Mock())
    mock_registry.get.return_value = mock_reg

    motet = _motet_with_journal()
    motet.do = Mock(side_effect=AssertionError("a journaled parallel level joins"))
    motet._build_child_command = Mock(side_effect=[Mock(name="child1"), Mock(name="child2")])
    motet.join = Mock(return_value=[{"ok": 1}, {"ok": 2}])

    with patch("motet.core.workers.sync_portal.portal_run_many",
               side_effect=AssertionError("steps of a journaled run never run on their own threads")):
        result = WorkflowExecutor().execute_workflow(_two_step_workflow(parallel=True), motet)

    assert result["step_results"] == {"step1": {"ok": 1}, "step2": {"ok": 2}}
    assert motet.join.call_count == 1
    assert motet.join.call_args.kwargs.get("suspend") is False


def test_a_level_lists_its_steps_in_definition_order_in_every_process() -> None:
    """A resumed join zips its recorded results with the level's steps, so each process must see one order."""
    import subprocess
    import sys

    script = (
        "from motet.core.workflow import Workflow, WorkflowStep\n"
        "ids = ['zeta', 'alpha', 'mid', 'beta', 'omega', 'gamma', 'kappa', 'delta']\n"
        "steps = {i: WorkflowStep(step_id=i, name=i, command_type='core.transform', command_data={}) for i in ids}\n"
        "steps['last'] = WorkflowStep(step_id='last', name='last', command_type='core.transform', command_data={},"
        " dependencies=['zeta', 'beta'])\n"
        "print(Workflow(workflow_id='w', name='w', steps=steps).execution_order)\n"
    )
    seen = {
        subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True,
                       env={**os.environ, "PYTHONHASHSEED": str(seed)}).stdout.strip().splitlines()[-1]
        for seed in range(6)
    }
    assert seen == {str([["zeta", "alpha", "mid", "beta", "omega", "gamma", "kappa", "delta"], ["last"]])}


def test_resume_check_workflow_shaped_body() -> None:
    """Stable sequential + join + skip-on-result matches the executor contract."""
    from motet_sdk import run_resume_check

    def fetch(data: Dict[str, Any]) -> Dict[str, Any]:
        return {"item": data["name"].upper(), "status": "success"}

    def score(data: Dict[str, Any]) -> Dict[str, Any]:
        return {"score": 1, "status": "success"}

    def workflow_shaped(data: Dict[str, Any], motet: Any) -> Dict[str, Any]:
        first = motet.do(fetch, {"name": data["seed"]}, suspend=True)
        left, right = motet.join(
            [(score, {"src": first["item"]}), (score, {"src": "other"})],
            suspend=True,
        )
        # Branch on a command result (legal). Skip a third wait.
        if first["item"] == "A":
            return {"first": first["item"], "scores": [left["score"], right["score"]]}
        extra = motet.do(fetch, {"name": "late"}, suspend=True)
        return {"first": first["item"], "extra": extra["item"]}

    report = run_resume_check(workflow_shaped, {"seed": "a"})
    assert report.resume_count == 2
    assert report.result["first"] == "A"
    assert report.result["scores"] == [1, 1]
