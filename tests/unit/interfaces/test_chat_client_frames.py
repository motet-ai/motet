"""
Motet - Chat Client Frame Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    The frames a chat client receives carry no exception text and no
    internal ids. Real producers (``core.tool_execution``, the workflow step
    emitter, the auth handler, the turn lifecycle) write task-stream records
    the way the context does, with the record's routing fields; the
    orchestrator's stream reader decodes them; the chat route's
    ``_client_frame`` builds what SSE and the WebSocket send. Every error
    carries a secret (an internal address, a path, SQL) that must not appear
    in any frame.

Dependencies:
    - motet.core.commands.builtin.tool: tool_execution and its frame helpers
    - motet.core.workflow.executor_steps: WorkflowStepsMixin
    - motet.core.orchestration.orchestrator: DistributedOrchestrator
    - motet.interfaces.api.v1.chat: _client_frame, _ws_send_frame

Usage:
    pytest tests/unit/interfaces/test_chat_client_frames.py -q

Notes:
    - Every frame chat documents but ``token`` is one a bundle process may
      not write (``motet_sdk.streams.stream_refusal``).
    - Redis, envelope decryption and tool execution are fakes; the frame
      shaping under test is real.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

import pytest
import structlog

from motet.core.commands.builtin import tool as tool_mod
from motet.core.commands.builtin.auth_handler import handle_auth_required
from motet.core.commands.public_errors import tool_failure
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.orchestration.orchestrator import DistributedOrchestrator
from motet.core.workflow.executor_steps import WorkflowStepsMixin
from motet.interfaces.api.v1.chat import _client_frame, _ws_send_frame

SECRET = "connect to 10.8.0.5:6379 failed at /opt/motet/seat/run.py: SELECT * FROM vault_secrets"
RECORD_COMMAND_ID = "cmd-record-internal"
TOOL_COMMAND_ID = "cmd-tool-7"
INTERNAL_KEYS = {"tenant_id", "project_id", "command_id", "timestamp", "principal_id"}
INTERNAL_VALUES = (RECORD_COMMAND_ID, "tenant-internal", "motet-internal", "1760000000.25")


class _Recorder:
    """A MotetContext stand-in that records ``stream_event`` calls."""

    def __init__(self, command_id: str = TOOL_COMMAND_ID) -> None:
        self.command_id = command_id
        self.task_id = "task-1"
        self.parent_command_id = None
        self.conversation_id = "conv-1"
        self.tenant_id = "tenant-internal"
        self.principal_id = "user-1"
        self.project_id = "motet-internal"
        self.replaying = False
        self.metadata: Dict[str, Any] = {}   # a context's command metadata: always a live dict
        self.events = None
        self.stack = SimpleNamespace(config=None, tool_registry=SimpleNamespace(get=lambda name: None))
        self.records: List[Tuple[str, Dict[str, Any]]] = []

    def stream_event(self, event_type: str, stream_key: Optional[str] = None, **fields: Any) -> None:
        self.records.append((event_type, {k: v for k, v in fields.items() if v is not None}))

    def publish_event(self, event: Dict[str, Any]) -> None:
        pass


def _record(event: str, payload: Dict[str, Any]) -> Dict[str, str]:
    """A task-stream record as ``_stream_event_raw`` writes it: routing plaintext plus the envelope."""
    return {
        "event": event,
        "_envelope": json.dumps(payload),
        "timestamp": "1760000000.25",
        "command_id": RECORD_COMMAND_ID,
        "task_id": "task-1",
        "tenant_id": "tenant-internal",
        "project_id": "motet-internal",
        "agent_id": "core.default",
    }


class _FakeRedis:
    def __init__(self, records: List[Dict[str, str]]) -> None:
        self._batch = [("stream", [(f"{i}-0", r) for i, r in enumerate(records)])]

    async def xread(self, *_a: Any, **_k: Any) -> Any:
        batch, self._batch = self._batch, []
        return batch

    async def close(self) -> None:
        pass


async def _read(
    records: List[Tuple[str, Dict[str, Any]]], plaintext: Optional[List[Dict[str, str]]] = None
) -> List[Dict[str, Any]]:
    """Orchestrator events for these producer records (and plaintext records), then ``end``."""
    entries = [_record(name, fields) for name, fields in records] + list(plaintext or [])
    entries.append(_record("end", {"content": "done"}))
    turn_task = asyncio.ensure_future(asyncio.sleep(0))
    with patch("motet.core.distributed.redis_manager.get_redis_client", return_value=_FakeRedis(entries)), patch(
        "motet.core.security.envelope_decode_helpers.decode_command_stream_envelope",
        side_effect=lambda envelope_json, **_k: json.loads(envelope_json),
    ):
        return [ev async for ev in DistributedOrchestrator()._consume_command_stream("task-1", "conv-1", turn_task, "t")]


def _frames(events: List[Dict[str, Any]]) -> List[Tuple[str, Dict[str, Any]]]:
    return [f for f in (_client_frame(ev, "task-1") for ev in events) if f is not None]


def _assert_clean(frames: List[Tuple[str, Dict[str, Any]]]) -> None:
    text = json.dumps(frames, default=str)
    assert "10.8.0.5" not in text and "/opt/motet" not in text and "SELECT" not in text, text
    for value in INTERNAL_VALUES:
        assert value not in text, f"internal value {value!r} reached a client frame: {text}"
    for name, body in frames:
        leaked = INTERNAL_KEYS & set(body)
        assert not leaked, f"{name} carries {sorted(leaked)}"


def _run_tool(execute: Any) -> _Recorder:
    """Run ``core.tool_execution``'s body with ``execute`` standing in for the tool."""
    motet = _Recorder()
    with patch.object(tool_mod, "get_motet_context", return_value=motet), patch.object(
        tool_mod, "_persist_tool_invocation"
    ), patch.object(tool_mod, "_execute_regular_tool", side_effect=execute):
        try:
            tool_mod.tool_execution.__wrapped__(
                ToolExecutionData(tool_name="core.http_get", parameters={"url": "x"}, tool_call_id="call_1")
            )
        except RuntimeError:
            pass
    return motet


def _boom(*_a: Any, **_k: Any) -> Any:
    raise RuntimeError(SECRET)


@pytest.mark.asyncio
async def test_a_tool_that_raises_sends_a_coded_failure_without_its_text() -> None:
    motet = _run_tool(_boom)
    names = [name for name, _ in motet.records]
    assert "tool_execution_failed" in names and "tool_execution_completed" not in names

    frames = _frames(await _read(motet.records))
    _assert_clean(frames)
    failed = next(body for name, body in frames if name == "tool_execution_failed")
    assert failed["code"] == "tool_failed"
    assert failed["error"] == "The tool 'core.http_get' failed."
    assert failed["retryable"] is False
    assert failed["error_ref"] == TOOL_COMMAND_ID
    assert failed["tool_call_id"] == "call_1"


@pytest.mark.asyncio
async def test_an_error_result_is_completed_with_status_error_and_no_preview() -> None:
    motet = _run_tool(lambda *_a, **_k: {"result": {"isError": True, "content": [{"type": "text", "text": SECRET}]}})
    frames = _frames(await _read(motet.records))
    _assert_clean(frames)
    completed = next(body for name, body in frames if name == "tool_execution_completed")
    assert completed["status"] == "error"
    assert completed["preview"] == ""
    assert completed["code"] == "tool_failed"
    assert completed["error_ref"] == TOOL_COMMAND_ID


@pytest.mark.asyncio
async def test_a_successful_tool_keeps_its_preview() -> None:
    motet = _run_tool(lambda *_a, **_k: {"result": {"text": "42 results"}})
    frames = _frames(await _read(motet.records))
    completed = next(body for name, body in frames if name == "tool_execution_completed")
    assert completed["status"] == "success" and "42 results" in completed["preview"]
    assert "error" not in completed and "code" not in completed


def test_a_timeout_keeps_its_own_code() -> None:
    failure = tool_failure("core.http_get", RuntimeError("Command timed out after 30s"))
    assert failure.code.value == "timeout" and failure.retryable is True


def test_a_call_whose_mcp_server_did_not_start_says_so_without_the_servers_error() -> None:
    error = RuntimeError("weather did not start: exited immediately with code 1: STDERR: KEY=s3cret missing")
    failure = tool_failure("mcp.weather.forecast", error)
    assert failure.code.value == "tool_failed"
    assert failure.message == ("The server 'weather' could not start. An admin of your organization can see why "
                               "in Manage.")
    assert "s3cret" not in failure.message
    # Any other tool, or any other failure of the server's tool, keeps the plain sentence.
    assert tool_failure("core.http_get", error).message == "The tool 'core.http_get' failed."
    assert tool_failure("mcp.weather.forecast", RuntimeError("boom")).message == "The tool 'mcp.weather.forecast' failed."


@pytest.mark.asyncio
async def test_a_failed_workflow_step_sends_a_coded_failure_without_its_text() -> None:
    steps = WorkflowStepsMixin()
    steps.logger = structlog.get_logger("test")
    motet = _Recorder(command_id="cmd-workflow-1")
    child_error = RuntimeError(SECRET)
    child_error.command_id = "cmd-child-3"  # type: ignore[attr-defined]
    steps._emit_workflow_step_event(
        motet, "wf", "Research", "fetch", "Fetch sources", "core.http_get",
        status="failed", duration_ms=12, error=child_error,
    )
    frames = _frames(await _read(motet.records))
    _assert_clean(frames)
    step = next(body for name, body in frames if name == "workflow_step")
    assert step["code"] == "step_failed"
    assert step["error"] == "The workflow step 'Fetch sources' failed."
    assert step["error_ref"] == "cmd-child-3"


@pytest.mark.asyncio
async def test_turn_lifecycle_frames_keep_task_and_agent_ids_only() -> None:
    motet = _Recorder()
    motet.stream_event("agent_turn_start", agent_id="core.default")
    motet.stream_event(
        "agent_turn_complete", agent_id="core.default.spawn-1", final_response=SECRET,
        media=[], stop_reason="error",
    )
    frames = _frames(await _read(motet.records))
    _assert_clean(frames)
    start = next(body for name, body in frames if name == "agent_turn_start")
    assert start == {"agent_id": "core.default", "task_id": "task-1"}
    complete = next(body for name, body in frames if name == "agent_turn_complete")
    assert complete["final_response"] == "" and complete["task_id"] == "task-1"


@pytest.mark.asyncio
async def test_auth_required_scopes_are_an_array() -> None:
    motet = _Recorder()
    handle_auth_required(
        {"auth_required": True, "service_id": "google_workspace", "display_name": "Google",
         "message": "Authorize Google", "authorization_endpoint": "/api/v1/oauth/google",
         "required_scopes": ["gmail.readonly", "drive"]},
        tool_name="mcp.google_workspace.search_docs", tool_call_id="call_2", motet=motet,
    )
    frames = _frames(await _read(motet.records))
    auth = next(body for name, body in frames if name == "auth_required")
    assert auth["required_scopes"] == ["gmail.readonly", "drive"]
    end = next(body for name, body in frames if name == "end")
    assert end["content"] == "done" and end["task_id"] == "task-1"


def test_a_server_the_organization_has_not_installed_is_a_frame_of_its_own() -> None:
    name, body = _client_frame(
        {"event": "mcp_not_installed", "service_id": "playwright", "display_name": "Playwright",
         "message": "Playwright is not installed", "gallery_url": "/manage/acme/tools/mcp-servers",
         "agent_id": "core.default"}, "task-1")  # type: ignore[misc]
    assert name == "mcp_not_installed"
    assert body["service_id"] == "playwright" and body["gallery_url"] == "/manage/acme/tools/mcp-servers"


def test_a_call_refused_at_the_seat_budget_is_a_frame_of_its_own() -> None:
    name, body = _client_frame(
        {"event": "seat_budget_full", "tool_name": "mcp.playwright.navigate",
         "message": "This organization's running seats hold 16 GiB of its 16 GiB seat budget",
         "agent_id": "core.default"}, "task-1")  # type: ignore[misc]
    assert name == "seat_budget_full"
    assert body["tool_name"] == "mcp.playwright.navigate" and body["message"].startswith("This organization")


@pytest.mark.asyncio
async def test_the_websocket_sends_the_sse_frame_as_event_and_data() -> None:
    sent: List[Any] = []
    ws = SimpleNamespace(send_json=lambda msg: _append(sent, msg))
    name, body = _client_frame(
        {"event": "end", "content": "hi", "stop_reason": "stop", "agent_id": "core.default"}, "task-1"
    )  # type: ignore[misc]
    await _ws_send_frame(ws, name, body)  # type: ignore[arg-type]
    assert sent == [{"event": "end", "data": {"content": "hi", "stop_reason": "stop", "task_id": "task-1",
                                               "agent_id": "core.default"}}]


async def _append(sent: List[Any], msg: Any) -> None:
    sent.append(msg)


@pytest.mark.asyncio
async def test_a_plaintext_record_passes_through_without_routing_fields() -> None:
    cancelled = {
        "event": "task_cancelled", "task_id": "task-1", "reason": "client_disconnect",
        "principal_id": "user-1", "source": "sse_disconnect", "ts": "1760000000.5",
    }
    events = await _read([], plaintext=[cancelled])
    passed = next(ev for ev in events if ev["event"] == "task_cancelled")
    assert passed["reason"] == "client_disconnect"
    assert "task_id" not in passed and "tenant_id" not in passed
    assert _client_frame(passed, "task-1") is None


def test_a_provider_failure_mid_turn_is_an_error_frame_and_the_turn_still_ends() -> None:
    """model_stream's failure (``model_error``) and the loop's (``agentic_loop_error``) are ``error`` frames;
    the stream goes on to the turn's ``end`` with an empty reply, so the client sees the turn finish."""
    entries = [
        _record("model_error", {"error": SECRET}),
        _record("agentic_loop_error", {"phase": "llm_inference", "error": SECRET}),
        _record("end", {"content": "internal partial text", "stop_reason": "error"}),
        _record("token", {"data": "after the end: never read"}),
    ]
    async def _consume() -> List[Dict[str, Any]]:
        turn_task = asyncio.ensure_future(asyncio.sleep(0))
        return [ev async for ev in DistributedOrchestrator()._consume_command_stream("task-1", "conv-1", turn_task, "t")]

    with patch("motet.core.distributed.redis_manager.get_redis_client", return_value=_FakeRedis(entries)), patch(
        "motet.core.security.envelope_decode_helpers.decode_command_stream_envelope",
        side_effect=lambda envelope_json, **_k: json.loads(envelope_json),
    ):
        events = asyncio.run(_consume())
    frames = _frames(events)
    assert [name for name, _ in frames] == ["error", "error", "end"]
    assert frames[-1][1]["stop_reason"] == "error" and frames[-1][1]["content"] == ""
    _assert_clean(frames)



def test_reader_events_carry_their_entry_id_and_frames_do_not() -> None:
    """The orchestrator tags each event with the stream entry id (for SSE ``id:`` lines and reattach);
    the frame builder strips it with every other private key."""
    events = asyncio.run(_read([("token", {"data": "Hi"})]))
    assert [ev.get("_entry_id") for ev in events] == ["0-0", "1-0"]
    for name, body in _frames(events):
        assert not any(key.startswith("_") for key in body), (name, body)


def test_every_frame_chat_forwards_is_one_a_bundle_cannot_write() -> None:
    """A bundle process may write ``token`` and its own names; every other name chat forwards is Motet's."""
    from motet.core.orchestration.stream_entries import DATA_EVENTS
    from motet_sdk.streams import BUNDLE_WRITABLE_EVENTS, MOTET_STREAM_EVENTS, stream_refusal
    from tests.unit.docs.test_onboarding_doc_samples import _chat_sse_events

    assert DATA_EVENTS <= MOTET_STREAM_EVENTS
    for name in sorted(set(_chat_sse_events()) - BUNDLE_WRITABLE_EVENTS):
        assert stream_refusal(name, tenant_id="acme", task_id="task-1", stream_key=None), name
    assert not stream_refusal("rows_loaded", tenant_id="acme", task_id="task-1", stream_key=None)


def test_the_thinking_frame_that_ends_thinking_carries_its_time() -> None:
    """``model_stream`` puts ``thinking_ms`` on the frame that ends a call's thinking; chat forwards it."""
    from motet.core.orchestration.stream_entries import entry_event
    from motet.interfaces.api.shared.client_frames import client_frame

    done = entry_event("thinking", {"text": "", "is_complete": True, "thinking_ms": 4200}, {}, task_id="t-1")
    assert client_frame(done, "t-1") == ("thinking", {"text": "", "is_complete": True, "thinking_ms": 4200})
    delta = entry_event("thinking", {"text": "Plan.", "is_complete": False}, {}, task_id="t-1")
    assert client_frame(delta, "t-1") == ("thinking", {"text": "Plan.", "is_complete": False})
