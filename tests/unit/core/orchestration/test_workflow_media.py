"""
Motet - a workflow's media reaches the reply

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-19

Description:
    A screenshot a workflow step took is the workflow's product, as it is
    when the agent calls the tool itself: the completed run's result carries
    its steps' ``media`` at its top level (``nested_media`` finds them in
    each step's result, a nested workflow's included), the agentic loop's
    accumulator takes them from that result for the reply, and a turn that
    waited on the workflow gets them when it resumes. A run started through
    ``core.tool_call`` or the builder's execute mode copies them onto that
    tool's result, where the loop reads them.

Dependencies:
    - motet.core.workflow: Workflow, WorkflowStep, WorkflowExecutor
    - motet.core.tools.observation_media: nested_media
    - unittest.mock: a fake command registry and MotetContext

Usage:
    pytest tests/unit/core/orchestration/test_workflow_media.py -q

Notes:
    - Each step's command data carries a ``name`` the fake ``motet.do`` answers by.
"""

from typing import Any, Callable, Dict, List
from unittest.mock import Mock, patch

from motet.core.commands.open_to import OpenTo
from motet.core.orchestration.turn.runtime.resume import _workflow_media
from motet.core.reasoning.react.agentic_loop import _merge_tool_result_media
from motet.core.tools.observation_media import media_part_dict, nested_media
from motet.core.workflow import Workflow, WorkflowExecutor, WorkflowStep


def _shot(artifact_id: str, filename: str = "") -> Dict[str, Any]:
    return media_part_dict(artifact_id, "image/png", filename=filename or None)


def _run(answer: Callable[[str], Any]) -> Dict[str, Any]:
    """Run open -> shot; ``answer(name)`` is each step's result."""
    registration = Mock(command_type="core.tool_execution", open_to=OpenTo.MEMBERS)
    registration.implementation = Mock()
    registration.data_class = lambda **kw: dict(kw)
    motet = Mock()
    motet.tenant_id = None
    motet.task_id = "task_workflow_media"
    motet.conversation_id = "conv_workflow_media"
    motet.metadata = {}
    motet.do = Mock(side_effect=lambda _impl, data, **_kw: answer(data["name"]))
    steps = [
        WorkflowStep(step_id="open", name="open", command_type="tool_execution", command_data={"name": "open"}),
        WorkflowStep(step_id="shot", name="shot", command_type="tool_execution", command_data={"name": "shot"},
                     dependencies=["open"]),
    ]
    workflow = Workflow(workflow_id="wf", name="wf", steps={s.step_id: s for s in steps})
    with patch("motet.core.commands.command_type_registry.command_type_registry") as registry:
        registry.get.return_value = registration
        return WorkflowExecutor().execute_workflow(workflow, motet)


def test_a_completed_run_carries_the_screenshot_its_step_took() -> None:
    def answer(name: str) -> Dict[str, Any]:
        if name == "shot":
            return {"result": "Took the screenshot", "media": [_shot("shot-1")]}
        return {"result": "Opened bing.com"}

    result = _run(answer)

    assert result["status"] == "completed"
    assert [part["artifact_id"] for part in result["media"]] == ["shot-1"]


def test_a_run_whose_steps_made_no_media_carries_none() -> None:
    assert "media" not in _run(lambda name: {"result": f"{name} done"})


def test_nested_media_finds_each_step_and_nested_workflow_once_and_skips_staged() -> None:
    step_results = {
        "first": {"status": "success", "data": {"media": [_shot("a1", "page.png")]}},
        "again": {"status": "success", "data": {"media": [_shot("a2", "page.png"), _shot("b1")]}},
        "looked": {"status": "success", "data": {"staged_media": [_shot("model-only")]}},
        "child": {"status": "success", "data": {"step_results": {"x": {"data": {"media": [_shot("c1"), _shot("b1")]}}}}},
    }

    # page.png at its latest version, b1 once where it last appeared (after c1); staged_media is the model's only.
    assert [part["artifact_id"] for part in nested_media(step_results)] == ["a2", "c1", "b1"]
    assert nested_media({"s": {"data": "text"}}) == []


def test_the_loop_hands_a_workflow_results_media_to_the_reply() -> None:
    accumulator: List[Dict[str, Any]] = []
    workflow_result = {"status": "completed", "step_results": {}, "media": [_shot("shot-1")]}

    _merge_tool_result_media(accumulator, [{"tool_name": "workflow_user.ada.bing", "status": "success",
                                            "result": workflow_result}])

    assert [part["artifact_id"] for part in accumulator] == ["shot-1"]


def test_a_turn_that_waited_on_the_workflow_gets_its_media_when_it_resumes() -> None:
    assert [p["artifact_id"] for p in _workflow_media({"status": "completed", "media": [_shot("shot-1")]})] == ["shot-1"]
    assert _workflow_media({"status": "completed"}) == [] and _workflow_media("text") == []


def test_a_workflow_run_through_tool_call_carries_its_media_on_the_tool_result() -> None:
    from motet.core.tools.builtin import tool_call

    run = {"status": "completed", "step_results": {}, "media": [_shot("s1")]}
    motet = Mock()
    motet.do = Mock(return_value=run)
    with patch("motet.core.workflow.WorkflowRegistry.prepare_workflow_for_execution", return_value=Mock()):
        out = tool_call._dispatch_workflow(motet, "workflow_user.abc.shot", {})
    assert out["status"] == "success" and out["result"] is run
    assert [m["artifact_id"] for m in out["media"]] == ["s1"]
    accumulator: List[Dict[str, Any]] = []
    _merge_tool_result_media(accumulator, [{"status": "success", "result": out}])
    assert [m["artifact_id"] for m in accumulator] == ["s1"]


def test_a_workflow_run_through_tool_call_without_media_has_no_media_key() -> None:
    from motet.core.tools.builtin import tool_call

    motet = Mock()
    motet.do = Mock(return_value={"status": "completed", "step_results": {}})
    with patch("motet.core.workflow.WorkflowRegistry.prepare_workflow_for_execution", return_value=Mock()):
        out = tool_call._dispatch_workflow(motet, "workflow_user.abc.shot", {})
    assert "media" not in out


def test_the_builders_test_run_carries_its_media_on_the_tool_result() -> None:
    from motet.core.tools.builtin import workflow_builder
    from motet.core.workflow.builder import BuilderResult

    run = {"status": "completed", "step_results": {}, "media": [_shot("s2")]}
    built = BuilderResult(ok=True, mode="execute", data={"workflow": {}, "result": run})
    with patch.object(workflow_builder, "run_workflow_builder", return_value=built), \
            patch.object(workflow_builder, "get_motet_context_optional", return_value=None):
        out = workflow_builder.run({"mode": "execute", "yaml": "id: shot"})
    assert [m["artifact_id"] for m in out["media"]] == ["s2"]
    assert out["result"]["result"] is run

