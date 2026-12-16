"""
Motet - Tool Summary Error Preview Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    Conversation history's ``tool_summaries`` never carry a failed tool's
    error text, and a row's status is the one the loop recorded for the
    call, never a guess from the result's shape. A failed row keeps its
    ``code`` and has no preview; the display rows that every transcript
    write and read goes through give it the fixed ``tool_failed_message``.
    The error used here holds an internal address, a path and SQL.

Dependencies:
    - motet.core.reasoning.react.loop_results: summarize_tool_results
    - motet.core.reasoning.react.loop_execution: execute_tools_and_append_results
    - motet.core.conversations.transcript_storage: coerce_tool_summaries

Usage:
    pytest tests/unit/core/test_tool_summary_errors.py -q
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from motet.core.conversations.transcript_storage import TOOL_SUMMARY_OUTPUT_MAX, coerce_tool_summaries
from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData
from motet.core.reasoning.react.loop_execution import execute_tools_and_append_results
from motet.core.reasoning.react.loop_results import summarize_tool_results

SECRET = "Error (OperationalError): connect 10.8.0.5:5432 /opt/motet/db.py SELECT * FROM vault_secrets"
FAILED = "The tool 'core.http_get' failed."


def test_a_failed_tool_row_keeps_its_code_and_history_shows_the_fixed_message() -> None:
    rows = summarize_tool_results(
        [{"tool_call_id": "c1", "tool_name": "core.http_get", "result": SECRET, "status": "error", "code": "timeout"}]
    )
    assert rows == [{"tool_name": "core.http_get", "status": "error", "code": "timeout"}]
    assert coerce_tool_summaries(rows) == [
        {"tool_name": "core.http_get", "status": "error", "code": "timeout", "preview": FAILED}
    ]


def test_the_row_status_is_the_entrys_never_the_results_shape() -> None:
    error_shaped = [
        {"isError": True, "content": [{"type": "text", "text": SECRET}]},
        {"status": "error", "error": SECRET},
        {"error": SECRET, "items": []},
    ]
    rows = summarize_tool_results(
        [
            {"tool_call_id": f"c{i}", "tool_name": "core.http_get", "result": result, "status": "success"}
            for i, result in enumerate(error_shaped)
        ]
    )
    assert rows == [{"tool_name": "core.http_get", "status": "success"}] * 3


def test_history_rows_replace_a_stored_error_preview() -> None:
    rows = coerce_tool_summaries(
        [
            {"tool_name": "core.http_get", "status": "error", "preview": SECRET},
            {"tool_name": "core.http_get", "status": "failed", "preview": SECRET},
            {"tool_name": "core.web_search", "status": "success", "preview": "Found 3 pricing pages."},
        ]
    )
    assert [row["preview"] for row in rows] == [FAILED, FAILED, "Found 3 pricing pages."]
    assert "10.8.0.5" not in str(rows)


def test_a_workflow_that_fails_to_prepare_is_an_error_row() -> None:
    motet = MagicMock()
    motet.metadata = {}
    data = AgenticLoopData(query="research", conversation_history=[])
    call = {"tool_call_id": "c1", "tool_name": "workflow_web_research", "parameters": {}, "signature": "wf:1"}
    with patch(
        "motet.core.workflow.WorkflowRegistry.prepare_workflow_for_execution", side_effect=ValueError(SECRET)
    ):
        executed = execute_tools_and_append_results(
            [call], [], data, motet, current_iteration=1, iterations_used=1,
            accumulated_usage={"tool_time_ms": 0},
            timings={"embedding_ms": 0.0, "llm_ms": 0.0, "tool_execution_ms": 0.0},
        )
    rows = coerce_tool_summaries(summarize_tool_results(executed.tool_results))
    assert rows == [{
        "tool_name": "workflow_web_research",
        "status": "error",
        "code": "tool_failed",
        "preview": "The tool 'workflow_web_research' failed.",
    }]


def test_a_dispatched_target_named_in_wire_form_is_summarized_canonically() -> None:
    calls = [{"call_id": "c1", "tool_name": "core.tool_call",
              "arguments": {"tool_name": "core__web_search", "parameters": {"query": "q"}}}]
    rows = summarize_tool_results(
        [{"tool_call_id": "c1", "tool_name": "core.tool_call", "result": {"results": []}, "status": "success"}],
        tool_calls=calls,
    )
    assert rows == [{"tool_name": "core.web_search", "status": "success"}]


def test_a_command_row_keeps_the_end_of_what_it_printed_for_history() -> None:
    """A shell result's stdout then stderr, its end, rides the row and survives history; a failed row has none."""
    shell = {"status": "success", "result": {"process_status": "succeeded", "stdout": "x" * TOOL_SUMMARY_OUTPUT_MAX + "built\n",
                                             "stderr": "warn"}}
    [row] = summarize_tool_results([{"tool_name": "core.code_shell", "tool_call_id": "c1", "status": "success",
                                     "result": shell}])
    assert row["output"].endswith("built\nwarn\n") and len(row["output"]) == TOOL_SUMMARY_OUTPUT_MAX
    [stored] = coerce_tool_summaries([row])
    assert stored["output"] == row["output"]
    [plain] = summarize_tool_results([{"tool_name": "core.web_search", "status": "success", "result": {"preview": "x"}}])
    assert "output" not in plain  # only a result that printed something
    [failed] = coerce_tool_summaries([{"tool_name": "core.code_shell", "status": "error", "output": "secret"}])
    assert "output" not in failed


def test_a_structured_result_never_previews_as_raw_json() -> None:
    """``core.tool_call`` hands back its target's result as a JSON string; a row previews only its ``preview`` field."""
    shell_json = '{"status": "success", "result": {"process_status": "succeeded", "stdout": "hello\\n"}}'
    [dispatched] = summarize_tool_results([{"tool_name": "core.tool_call", "status": "success", "result": shell_json}])
    assert "preview" not in dispatched
    [with_preview] = summarize_tool_results(
        [{"tool_name": "core.tool_call", "status": "success", "result": '{"preview": "3 results"}'}]
    )
    assert with_preview["preview"] == "3 results"
    [text] = summarize_tool_results([{"tool_name": "core.web_search", "status": "success", "result": "Austin is the capital."}])
    assert text["preview"] == "Austin is the capital."
    [braces] = summarize_tool_results([{"tool_name": "core.math_eval", "status": "success", "result": "{not json"}])
    assert braces["preview"] == "{not json"
