"""
Motet - workflow runs with failed steps

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    How WorkflowExecutor ends a run when steps fail: an agent turn that ended
    in a model error fails its step, a skip caused by a failed dependency
    carries down the graph while a skip_condition branch does not, and a run
    with a required failure raises WorkflowStepsFailed naming the steps.

Dependencies:
    - motet.core.workflow: Workflow, WorkflowStep, WorkflowExecutor
    - unittest.mock: a fake command registry and MotetContext

Usage:
    pytest tests/unit/core/orchestration/test_workflow_failed_steps.py -q

Notes:
    - Each step's command data carries a ``name`` the fake ``motet.do`` answers by.
"""

from typing import Any, Callable, Dict, List
from unittest.mock import Mock, patch

from motet.core.commands.open_to import OpenTo
from motet.core.workflow import Workflow, WorkflowExecutor, WorkflowStep
from motet.core.workflow.executor_steps import WorkflowStepsFailed


def _step(step_id: str, deps: List[str] = (), **kwargs: Any) -> WorkflowStep:
    return WorkflowStep(
        step_id=step_id,
        name=step_id,
        command_type="tool_execution",
        command_data={"name": step_id},
        dependencies=list(deps),
        **kwargs,
    )


def _run(steps: List[WorkflowStep], answer: Callable[[str], Any]) -> tuple:
    """Run the steps; ``answer(name)`` is each step's result (or raises). Returns (result or error, calls)."""
    calls: List[str] = []
    registration = Mock(command_type="core.tool_execution", open_to=OpenTo.MEMBERS)
    registration.implementation = Mock()
    registration.data_class = lambda **kw: dict(kw)

    motet = Mock()
    motet.tenant_id = None
    motet.task_id = "task_failed_steps"
    motet.conversation_id = "conv_failed_steps"
    motet.metadata = {}

    def _do(_impl: Any, data: Dict[str, Any], **_kw: Any) -> Any:
        calls.append(data["name"])
        return answer(data["name"])

    motet.do = Mock(side_effect=_do)
    workflow = Workflow(workflow_id="wf", name="wf", steps={s.step_id: s for s in steps})
    with patch("motet.core.commands.command_type_registry.command_type_registry") as registry:
        registry.get.return_value = registration
        try:
            return WorkflowExecutor().execute_workflow(workflow, motet), calls
        except WorkflowStepsFailed as failed:
            return failed, calls


def _ok(name: str) -> Dict[str, Any]:
    return {"final_response": f"{name} answered"}


def test_an_agent_turn_that_ended_in_a_model_error_fails_the_step_and_the_run() -> None:
    def answer(name: str) -> Dict[str, Any]:
        if name == "analyze":
            return {"final_response": "provider_model_not_found: o3-mini", "stop_reason": "error"}
        return _ok(name)

    failed, calls = _run([_step("analyze"), _step("synthesize", ["analyze"])], answer)

    assert isinstance(failed, WorkflowStepsFailed)
    assert calls == ["analyze"]  # synthesize never read the error as an answer
    assert failed.step_results["analyze"]["status"] == "failed"
    assert "provider_model_not_found" in failed.step_results["analyze"]["error"]
    assert failed.step_results["synthesize"]["cause"] == "dependency"
    assert "analyze failed" in str(failed) and "synthesize skipped" in str(failed)


def test_a_skip_caused_by_a_failed_dependency_carries_down_the_graph() -> None:
    def answer(name: str) -> Dict[str, Any]:
        if name == "first":
            raise RuntimeError("first broke")
        return _ok(name)

    failed, calls = _run(
        [_step("first"), _step("second", ["first"]), _step("record", ["second"])], answer
    )

    assert isinstance(failed, WorkflowStepsFailed)
    assert calls == ["first"]  # record does not run on a skipped step's missing output
    assert failed.step_results["record"]["status"] == "skipped"
    assert failed.step_results["record"]["cause"] == "dependency"


def test_a_branch_skipped_by_its_condition_lets_its_dependents_run_and_the_run_complete() -> None:
    steps = [
        _step("check"),
        _step("optional_branch", ["check"], skip_condition="if_not_empty:check.final_response"),
        _step("finish", ["optional_branch"]),
    ]

    result, calls = _run(steps, _ok)

    assert result["status"] == "completed"
    assert calls == ["check", "finish"]
    assert result["step_results"]["optional_branch"]["cause"] == "condition"


def test_a_continue_on_failure_step_that_fails_does_not_fail_the_run() -> None:
    def answer(name: str) -> Dict[str, Any]:
        if name == "enrich":
            raise RuntimeError("enrichment unavailable")
        return _ok(name)

    result, calls = _run(
        [_step("enrich", continue_on_failure=True), _step("main", ["enrich"])], answer
    )

    assert result["status"] == "completed"
    assert calls == ["enrich", "main"]
    assert result["step_results"]["enrich"]["status"] == "failed"


def test_a_fallback_that_depends_on_its_step_runs_in_its_place() -> None:
    def answer(name: str) -> Dict[str, Any]:
        if name == "primary":
            raise RuntimeError("primary broke")
        return _ok(name)

    result, calls = _run(
        [_step("primary", fallback_step_id="backup"), _step("backup", ["primary"])], answer
    )

    assert result["status"] == "completed"
    assert result["step_results"]["primary"] == _ok("backup")
    assert calls[:2] == ["primary", "backup"]
