"""
Motet - Agent Loop Failed Call Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Every tool call the model makes gets a tool message, including a
    workflow that fails to prepare. Without one, the provider adapters'
    orphan sanitizer drops the whole assistant tool-call block, and the
    model loses the results of the other calls it made in the same step.
    The batch's commands carry the loop round that issued them and the
    turn's skill list, which the skill tools hold each call to.

Dependencies:
    - motet.core.reasoning.react.loop_execution: execute_tools_and_append_results
    - motet.core.models.adapters.providers.message_history_sanitizer: sanitize_orphan_tool_call_messages

Usage:
    pytest tests/unit/core/test_loop_failed_calls.py -q
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from motet.core.models.adapters.providers.message_history_sanitizer import sanitize_orphan_tool_call_messages
from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData
from motet.core.reasoning.react.loop_execution import execute_tools_and_append_results
from motet.core.reasoning.react.loop_results import empty_usage_accumulator
from motet.core.types import Message

SECRET = "workflow 'web_research' requires 'query'"


def test_a_workflow_that_fails_to_prepare_answers_its_call_and_keeps_the_step() -> None:
    calls = [
        {"tool_call_id": "c_wf", "tool_name": "workflow_web_research", "parameters": {}, "signature": "wf"},
        {"tool_call_id": "c_http", "tool_name": "core.http_get", "parameters": {"url": "x"}, "signature": "http"},
    ]
    data = AgenticLoopData(query="research", conversation_history=[
        Message(role="user", content="research"),
        Message(role="assistant", content="", tool_calls_canonical=[
            {"call_id": c["tool_call_id"], "tool_name": c["tool_name"], "arguments_json": "{}"} for c in calls
        ]),
    ])
    motet = MagicMock()
    motet.metadata = {}
    motet.join.return_value = [{"result": {"text": "page"}, "tool_outcome": {"status": "success"}}]
    with patch(
        "motet.core.workflow.WorkflowRegistry.prepare_workflow_for_execution", side_effect=ValueError(SECRET)
    ), patch(
        "motet.core.reasoning.react.loop_execution.emit_reasoning_event"
    ) as reasoning:
        executed = execute_tools_and_append_results(
            calls, [], data, motet, current_iteration=1, iterations_used=1,
            accumulated_usage=empty_usage_accumulator(),
            timings={"embedding_ms": 0.0, "llm_ms": 0.0, "tool_execution_ms": 0.0},
        )

    assert [(e["tool_name"], e["status"]) for e in executed.tool_results] == [
        ("workflow_web_research", "error"), ("core.http_get", "success"),
    ]
    answered = {m.tool_call_id: m.content for m in data.conversation_history if m.role == "tool"}
    assert answered["c_wf"] == f"Error: {SECRET}" and "c_http" in answered
    # The client's step says only that the tool failed.
    failed_step = reasoning.call_args_list[0].kwargs
    assert failed_step["observation"] == "The tool 'workflow_web_research' failed."

    _kept, stats = sanitize_orphan_tool_call_messages(data.conversation_history)
    assert stats["removed_assistant_calls"] == 0 and stats["removed_tool_messages"] == 0


def test_the_tool_batch_carries_the_loop_round_that_issued_it() -> None:
    calls = [{"tool_call_id": "c_http", "tool_name": "core.http_get", "parameters": {"url": "x"}, "signature": "http"}]
    data = AgenticLoopData(query="fetch", model_name="gpt-4o-mini", conversation_history=[
        Message(role="user", content="fetch"),
        Message(role="assistant", content="", tool_calls_canonical=[
            {"call_id": "c_http", "tool_name": "core.http_get", "arguments_json": "{}"}]),
    ])
    motet = MagicMock()
    motet.metadata = {"agentic_loop_iteration": 3, "agent_id": "core.default.spawn-1", "not_delegated": "x",
                      "oversight_agent_id": "core.default"}
    motet.join.return_value = [{"result": {"text": "page"}, "tool_outcome": {"status": "success"}}]
    with patch("motet.core.reasoning.react.loop_execution.emit_reasoning_event"):
        execute_tools_and_append_results(
            calls, [], data, motet, current_iteration=3, iterations_used=3,
            accumulated_usage=empty_usage_accumulator(),
            timings={"embedding_ms": 0.0, "llm_ms": 0.0, "tool_execution_ms": 0.0},
        )

    metadata = motet.join.call_args.kwargs["metadata"]
    assert metadata["agentic_loop_iteration"] == 3  # the tool command's audit row names its round
    assert metadata["agent_id"] == "core.default.spawn-1" and metadata["model_name"] == "gpt-4o-mini"
    # The tool command is held to the oversight settings of the agent whose turn the loop is part of.
    assert metadata["oversight_agent_id"] == "core.default"
    assert "not_delegated" not in metadata


def test_the_tool_batch_carries_the_turn_skill_list() -> None:
    # The skill tools hold each call to the turn's list; without it they refuse "this turn has no skills".
    calls = [{"tool_call_id": "c_act", "tool_name": "core.activate_skill", "parameters": {"name": "pdf"}, "signature": "act"}]
    data = AgenticLoopData(query="use pdf", conversation_history=[
        Message(role="user", content="use pdf"),
        Message(role="assistant", content="", tool_calls_canonical=[
            {"call_id": "c_act", "tool_name": "core.activate_skill", "arguments_json": "{}"}]),
    ])
    motet = MagicMock()
    motet.metadata = {"turn_skill_ids": ["vendor.pdf"], "turn_skill_catalog_listed": False,
                      "active_skill_ids": ["vendor.docx"]}
    motet.join.return_value = [{"result": {"text": "ok"}, "tool_outcome": {"status": "success"}}]
    with patch("motet.core.reasoning.react.loop_execution.emit_reasoning_event"):
        execute_tools_and_append_results(
            calls, [], data, motet, current_iteration=1, iterations_used=1,
            accumulated_usage=empty_usage_accumulator(),
            timings={"embedding_ms": 0.0, "llm_ms": 0.0, "tool_execution_ms": 0.0},
        )

    metadata = motet.join.call_args.kwargs["metadata"]
    assert metadata["turn_skill_ids"] == ["vendor.pdf"]
    assert metadata["turn_skill_catalog_listed"] is False
    assert metadata["active_skill_ids"] == ["vendor.docx"]
