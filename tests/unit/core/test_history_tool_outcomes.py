"""
Motet - Conversation History Tool Outcome Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    A tool that fails behind ``core.tool_call`` reaches conversation history
    as one clean error row: the status and code ``core.tool_execution``
    decided (the same ones its stream frame carried), the fixed preview, and
    no error text, ``meta`` or ``provider`` anywhere in the response. History
    holds user and assistant items only; the model's own replay keeps the
    tool messages. A tool's ``tool_execution_started`` frame carries its
    plain-word ``label`` when it has one, and none otherwise.

    The chain is real from end to end: the outer ``core.tool_execution`` runs
    ``core.tool_call``, whose ``motet.do`` runs the inner
    ``core.tool_execution`` through the command decorator's envelope; the
    agent loop records the outer result; ``store_turn_transcript`` writes the
    row with both tool invocations; ``conversation_get`` reads it back. The
    MCP call, invocation persistence, Redis and the registry are fakes.

Dependencies:
    - motet.core.commands.builtin.tool: tool_execution
    - motet.core.tools.builtin.tool_call: core.tool_call
    - motet.core.reasoning.react.loop_execution: execute_tools_and_append_results
    - motet.core.conversations.transcript_storage: store_turn_transcript
    - motet.core.commands.builtin.conversation: conversation_get

Usage:
    pytest tests/unit/core/test_history_tool_outcomes.py -q
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest.mock import patch

import pytest

from motet.core.commands.builtin import conversation as conversation_mod
from motet.core.commands.builtin import tool as tool_mod
from motet.core.commands.command_data_classes import GetConversationData
from motet.core.commands.context import unwrap_child_envelope
from motet.core.commands.context.composition import MotetCompositionMixin
from motet.core.commands.response_models import CommandExecutionError, parse_command_envelope
from motet.core.conversations.transcript_replay import get_conversation_history_from_transcripts
from motet.core.conversations.transcript_storage import store_turn_transcript
from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData
from motet.core.reasoning.react.loop_execution import execute_tools_and_append_results
from motet.core.reasoning.react.loop_results import summarize_tool_results
from motet.core.tools import call_checks as call_checks_mod
from motet.core.tools.builtin import tool_call as tool_call_mod
from motet.core.tools.registry import ToolRegistry
from motet.core.types import Message
from motet.interfaces.api.v1.conversations import ConversationDetailResponse, _coerce_conversation_history

TARGET = "mcp.playwright.browser_navigate"
SECRET = "connect 10.8.0.5:6379 at /opt/motet/seat/run.py SELECT * FROM vault_secrets"
TIMEOUT = "Request 5a357fcc-0d1e timed out after 30.0 seconds (10.8.0.5)"
CONVERSATION = "conv-g80"
FORBIDDEN = ("10.8.0.5", "/opt/motet", "SELECT", "5a357fcc", "vault_secrets", "CommandExecutionError")
FORBIDDEN_KEYS = ('"meta"', '"provider"', '"phase"', '"dispatch"', '"error_type"')


class _Memory:
    """Conversation memory: stores transcript rows, recalls them by type."""

    def __init__(self) -> None:
        self.rows: List[Any] = []

    def store_row(self, *, type: str, metadata: Dict[str, Any], **_k: Any) -> None:
        self.rows.append(SimpleNamespace(
            type=type, metadata=metadata, created_at=datetime(2026, 10, 9, tzinfo=timezone.utc), id="m1",
        ))

    def recall_conversation(self, *, types: List[str], **_k: Any) -> List[Any]:
        return [row for row in self.rows if row.type in types]

    def conversation_turns_page(self, *, before: Any, count: int, **_k: Any) -> Any:
        rows = [row for row in self.rows if row.type == "conversation_transcript"
                and (before is None or int(row.metadata["sequence"]) < before)]
        return rows[-count:], len(rows) > count

    def conversation_summary(self, conversation_id: str, **_k: Any) -> None:
        return None


class _Motet:
    """The context every command in the chain sees; records stream frames."""

    def __init__(self, registry: ToolRegistry) -> None:
        self.command_id = "cmd-outer"
        self.task_id = "task-1"
        self.parent_command_id = None
        self.conversation_id = CONVERSATION
        self.tenant_id = "tenant-1"
        self.principal_id = "user-1"
        self.project_id = "motet-1"
        self.agent_id = "core.default"
        self.replaying = False
        self.metadata: Dict[str, Any] = {}
        self.redis = None
        self.artifact_store = None
        self.memory = _Memory()
        self.tools = registry
        self.stack = SimpleNamespace(config=None, tool_registry=registry, memory=None)
        self.frames: List[Tuple[str, Dict[str, Any]]] = []

    def stream_event(self, event_type: str, stream_key: Optional[str] = None, **fields: Any) -> None:
        body = json.loads(fields["data"]) if isinstance(fields.get("data"), str) else fields
        self.frames.append((event_type, body))

    def publish_event(self, event: Dict[str, Any]) -> None:
        pass

    def do(self, command: Any, data: Any) -> Any:
        """``motet.do``: run the command through its decorator and unwrap the envelope."""
        raw = command(data=data, task_id=self.task_id, conversation_id=self.conversation_id)._do_execute({})
        return MotetCompositionMixin._unwrap_do_envelope(parse_command_envelope(raw), CommandExecutionError)

    def join(self, commands: List[Tuple[Any, Any]], **_k: Any) -> List[Any]:
        """``motet.join``: each child's unwrapped data, or its ``_error`` marker."""
        return [
            unwrap_child_envelope(
                command(data=data, task_id=self.task_id, conversation_id=self.conversation_id)._do_execute({})
            )
            for command, data in commands
        ]


def _target_returns(result: Dict[str, Any]) -> Callable[..., Any]:
    return lambda data, motet: {"tool_name": data.tool_name, "result": result, "executed": True}


def _target_raises(error: BaseException) -> Callable[..., Any]:
    def run(data: Any, motet: Any) -> Any:
        raise error

    return run


def _run_turn(
    target: Callable[..., Any], *, dispatched: bool = True
) -> Tuple[_Motet, List[Dict[str, Any]], Dict[str, Any]]:
    """One chat turn whose only tool call is ``core.tool_call`` → TARGET (or TARGET itself).

    Returns the context (frames, stored row), the loop's tool result entries,
    and the ``conversation_get`` result.
    """
    registry = ToolRegistry()
    tool_call_mod.register(registry)
    motet = _Motet(registry)
    invocations: Dict[int, Any] = {}

    target_parameters = {"url": "http://10.99.0.1:9400/shelf"}
    call = {
        "tool_call_id": "call_nav",
        "tool_name": "core.tool_call" if dispatched else TARGET,
        "parameters": {"tool_name": TARGET, "parameters": target_parameters} if dispatched else target_parameters,
        "signature": "nav",
    }
    data = AgenticLoopData(query="Fetch http://10.99.0.1:9400/shelf", conversation_history=[])
    with patch.object(tool_mod, "get_motet_context", return_value=motet), patch.object(
        tool_mod, "_persist_tool_invocation", side_effect=lambda **kw: invocations.setdefault(id(kw["invocation"]), kw["invocation"])
    ), patch.object(tool_mod, "_execute_mcp_tool_via_motet", side_effect=target), patch.object(tool_call_mod, "get_motet_context_optional", return_value=motet), patch.object(
        call_checks_mod, "tool_offered_to_user", return_value=True
    ), patch("motet.core.reasoning.react.loop_execution.normalize_catalog_parameters"):
        executed = execute_tools_and_append_results(
            [call], [], data, motet,
            current_iteration=1, iterations_used=1,
            accumulated_usage={key: 0 for key in (
                "prompt_tokens", "completion_tokens", "total_tokens", "cache_read_tokens",
                "cache_creation_tokens", "reasoning_tokens", "tool_time_ms",
            )},
            timings={"embedding_ms": 0.0, "llm_ms": 0.0, "tool_execution_ms": 0.0},
        )
    summaries = summarize_tool_results(executed.tool_results, step=1, tool_calls=[call])

    with patch(
        "motet.core.tools.transcript_service.parse_and_dedupe_tool_invocation_memories",
        return_value=list(invocations.values()),
    ):
        stored = store_turn_transcript(
            motet,
            [Message(role="user", content="Fetch http://10.99.0.1:9400/shelf")],
            "I could not open that page.",
            agent_id="core.default",
            transcript_sequence=1,
            tool_summaries=summaries,
        )
    assert stored.get("canonical_transcript_stored") is True, stored

    with patch.object(conversation_mod, "get_motet_context", return_value=motet), patch.object(
        conversation_mod, "_require_conversation_identity", return_value=("motet-1", "tenant-1", "user-1")
    ), patch.object(conversation_mod, "authorize_conversation_access_sync"), patch(
        "motet.core.conversations.registry.get_conversation_sync", return_value=None
    ), patch("motet.core.conversations.lineage.is_child_conversation_id", return_value=False):
        history = conversation_mod.conversation_get.__wrapped__(GetConversationData(conversation_id=CONVERSATION))
    return motet, executed.tool_results, history


def _assert_clean_history(history: Dict[str, Any]) -> None:
    """Nothing in the response is raw tool output, error text or internal meta."""
    response = ConversationDetailResponse(
        conversation_id=history["conversation_id"],
        history=_coerce_conversation_history(history["history"]),
        counts=history["counts"],
        parent_conversation_id=None,
    )
    assert len(response.history) == len(history["history"]), "a history item failed the API model"
    for text in (json.dumps(history, default=str), response.model_dump_json()):
        for value in FORBIDDEN:
            assert value not in text, f"{value!r} reached conversation history: {text}"
        for key in FORBIDDEN_KEYS:
            assert key not in text, f"{key} reached conversation history: {text}"


def _outer_frame(motet: _Motet) -> Dict[str, Any]:
    return next(
        body for name, body in motet.frames
        if name == "tool_execution_completed" and body.get("tool_name") == "core.tool_call"
    )


FAILURES = [
    pytest.param(_target_returns({"isError": True, "content": [{"type": "text", "text": SECRET}]}),
                 "tool_failed", id="mcp-error-result"),
    pytest.param(_target_returns({"status": "error", "error": SECRET}), "tool_failed", id="error-result"),
    pytest.param(_target_raises(RuntimeError(SECRET)), "tool_failed", id="raises"),
    pytest.param(_target_raises(TimeoutError(TIMEOUT)), "timeout", id="times-out"),
]


@pytest.mark.parametrize("target, code", FAILURES)
def test_a_failure_behind_core_tool_call_is_one_clean_error_row(target: Callable[..., Any], code: str) -> None:
    motet, entries, history = _run_turn(target)

    # The loop recorded the outcome core.tool_execution decided for the call.
    assert [(e["tool_name"], e["status"], e["code"]) for e in entries] == [("core.tool_call", "error", code)]
    frame = _outer_frame(motet)
    assert (frame["status"], frame["code"]) == ("error", code)

    _assert_clean_history(history)
    assert [item["role"] for item in history["history"]] == ["user", "assistant"]
    assistant = history["history"][-1]
    assert assistant["content"] == "I could not open that page."
    assert [
        {k: v for k, v in row.items() if k != "duration_ms"} for row in assistant["tool_summaries"]
    ] == [{
        "tool_name": TARGET,
        "status": "error",
        "code": code,
        "preview": f"The tool '{TARGET}' failed.",
        "step": 1,
    }]


@pytest.mark.parametrize("error, code", [(RuntimeError(SECRET), "tool_failed"), (TimeoutError(TIMEOUT), "timeout")])
def test_a_direct_call_that_raises_records_the_code_from_its_error_details(error: BaseException, code: str) -> None:
    # The code comes from tool_execution's error details; the loop never classifies it itself.
    with patch(
        "motet.core.reasoning.react.loop_execution.tool_failure",
        side_effect=AssertionError("the loop decided the outcome itself"),
    ):
        motet, entries, history = _run_turn(_target_raises(error), dispatched=False)
    assert [(e["tool_name"], e["status"], e["code"]) for e in entries] == [(TARGET, "error", code)]
    frame = next(body for name, body in motet.frames if name == "tool_execution_failed")
    assert frame["code"] == code
    _assert_clean_history(history)
    row = history["history"][-1]["tool_summaries"][0]
    assert (row["status"], row["code"], row["preview"]) == ("error", code, f"The tool '{TARGET}' failed.")


def test_a_successful_call_behind_core_tool_call_is_a_success_row() -> None:
    motet, entries, history = _run_turn(_target_returns({"content": [{"type": "text", "text": "Shelf: 3 books"}]}))
    assert [(e["status"], e.get("code")) for e in entries] == [("success", None)]
    assert _outer_frame(motet)["status"] == "success"
    _assert_clean_history(history)
    row = history["history"][-1]["tool_summaries"][0]
    assert (row["tool_name"], row["status"]) == (TARGET, "success") and "code" not in row


def test_the_start_frame_carries_the_tool_label_only_when_the_tool_has_one() -> None:
    motet, _entries, _history = _run_turn(_target_returns({"content": [{"type": "text", "text": "Shelf: 3 books"}]}))
    started = {body["tool_name"]: body for name, body in motet.frames if name == "tool_execution_started"}
    assert started["core.tool_call"]["label"] == "Running a tool"
    assert "label" not in started[TARGET]  # an MCP tool whose server gave no title


def test_history_never_has_a_tool_item_but_model_replay_keeps_them() -> None:
    motet, _entries, history = _run_turn(_target_raises(RuntimeError(SECRET)))
    assert {item["role"] for item in history["history"]} == {"user", "assistant"}

    # The stored row holds both tool calls and results; the model's context
    # (prepare_context reads this same replay) still renders them.
    replay = [msg for _created, msg in get_conversation_history_from_transcripts(motet, CONVERSATION)]
    tool_messages = [msg for msg in replay if msg.role == "tool"]
    assert len(tool_messages) == 2
    assert any(SECRET in str(msg.content) for msg in tool_messages)


def test_a_history_item_is_built_for_user_and_assistant_messages_only() -> None:
    from motet.core.conversations.transcript_replay import message_to_history_item

    made = {
        role: message_to_history_item(Message(role=role, content=SECRET, tool_call_id="c1"), "")
        for role in ("system", "tool", "user", "assistant")
    }
    assert made["system"] is None and made["tool"] is None
    assert made["user"]["role"] == "user" and made["assistant"]["role"] == "assistant"
