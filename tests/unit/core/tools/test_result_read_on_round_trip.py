"""
Motet - A large tool result, from storage to the model's read-on

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    One large result carried through every step that has to agree on its
    offsets: ``core.tool_execution`` stores its payload (``_store_result``)
    and carries a view (``_carried_result``), the agent loop renders and
    clips the view and names an offset in its marker
    (``execute_tools_and_append_results``), and ``core.artifact_read`` at
    that offset returns the next character of the result's text. Covers a
    result with a ``text`` field, one rendered from its JSON, non-ASCII
    text, an error result, a tool whose clip is larger than the view, and
    a view key a tool put in its own result.

Dependencies:
    - motet.core.commands.builtin.tool: _store_result, _carried_result
    - motet.core.reasoning.react.loop_execution: execute_tools_and_append_results
    - motet.core.tools.builtin.artifact_read: run
    - motet.core.tools.result_formatting: extract_text_from_mcp_result

Usage:
    pytest tests/unit/core/tools/test_result_read_on_round_trip.py -q
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any, Dict, Optional, Tuple
from unittest.mock import MagicMock, patch

import pytest

from motet.core.artifacts import ArtifactKind
from motet.core.commands.builtin.tool import _carried_result, _store_result
from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData
from motet.core.reasoning.react.loop_execution import execute_tools_and_append_results
from motet.core.reasoning.react.loop_results import empty_usage_accumulator
from motet.core.tools.builtin import artifact_read as artifact_read_module
from motet.core.tools.result_formatting import extract_text_from_mcp_result, view_record
from motet.core.types import Message

INLINE_MAX = 100_000
PAGE = "".join(f"Section {n}: the quick brown fox jumps over the lazy dog.\n" for n in range(12_000))


class _Store:
    """The artifact store as ``core.artifact_read`` uses it, holding what ``create_artifact`` was given."""

    def __init__(self) -> None:
        self.payloads: Dict[str, bytes] = {}
        self.meta: Dict[str, Any] = {}

    def get_metadata(self, artifact_id: str) -> Optional[Any]:
        return self.meta.get(artifact_id)

    def get(self, artifact_id: str) -> Optional[bytes]:
        return self.payloads.get(artifact_id)

    def find_derived(self, *, source_artifact_id: str, kind: Any) -> None:
        return None


class _Motet:
    conversation_id = "conv-1"
    tenant_id = "acme"
    principal_id = "pat"

    def __init__(self, store: _Store) -> None:
        self.store = store

    def do(self, command: Any, data: Any) -> Dict[str, Any]:
        artifact_id = f"art-{len(self.store.payloads) + 1}"
        self.store.payloads[artifact_id] = data.payload
        self.store.meta[artifact_id] = SimpleNamespace(
            id=artifact_id, kind=ArtifactKind.TOOL_ARTIFACT.value, source_artifact_id=None,
            content_type=data.content_type, metadata=dict(data.metadata or {}))
        return {"artifact_id": artifact_id}


def _stack() -> Any:
    config = SimpleNamespace(store_tool_artifacts=True, tool_artifact_denylist=None, tool_artifact_allowlist="",
                             tool_result_artifact_min_bytes=8192, tool_result_inline_max_chars=INLINE_MAX,
                             artifact_store_max_bytes=25_000_000)
    return SimpleNamespace(config=config, tool_registry=SimpleNamespace(get=lambda name: None))


def _executed(tool_name: str, payload: Dict[str, Any]) -> Tuple[Dict[str, Any], _Store]:
    """The response ``core.tool_execution`` returns for ``payload``, and the store it wrote to."""
    store = _Store()
    exec_result = {"tool_name": tool_name, "result": payload, "executed": True}
    data = SimpleNamespace(tool_name=tool_name, parameters={})
    artifact_id, serialized, store_failed = _store_result(
        stack=_stack(), motet=_Motet(store), data=data, exec_result=exec_result, tool_call_id="call-1")
    response = _carried_result(dict(exec_result), serialized_result=serialized, artifact_id=artifact_id,
                               max_chars=INLINE_MAX, tool_name=tool_name, store_failed=store_failed,
                               store_max_bytes=25_000_000)
    if artifact_id:
        response["artifact_id"] = artifact_id
    response["tool_outcome"] = {"status": "error" if payload.get("status") == "error" else "success"}
    return response, store


def _observation(tool_name: str, response: Dict[str, Any], *, presentation: Optional[Dict[str, Any]] = None) -> str:
    """What the agent loop puts in the model's prompt for the call."""
    call = {"tool_call_id": "call-1", "tool_name": tool_name, "parameters": {}, "signature": ""}
    data = AgenticLoopData(query="q", conversation_history=[
        Message(role="user", content="q"),
        Message(role="assistant", content="", tool_calls_canonical=[
            {"call_id": "call-1", "tool_name": tool_name, "arguments_json": "{}"}]),
    ])
    motet = MagicMock()
    motet.metadata = {}
    motet.join.return_value = [response]
    with patch("motet.core.reasoning.react.loop_execution.emit_reasoning_event"), patch(
        "motet.core.reasoning.react.loop_execution._get_presentation_for_tool", return_value=presentation or {}
    ):
        execute_tools_and_append_results(
            [call], [], data, motet, current_iteration=1, iterations_used=1,
            accumulated_usage=empty_usage_accumulator(),
            timings={"embedding_ms": 0.0, "llm_ms": 0.0, "tool_execution_ms": 0.0},
        )
    return str(next(m.content for m in data.conversation_history if m.role == "tool"))


def _read(store: _Store, artifact_id: str, offset: int, count: int = 400) -> str:
    with patch.object(artifact_read_module, "get_motet_context_optional",
                      return_value=SimpleNamespace(artifact_store=store)):
        result = artifact_read_module.run({"artifact_id": artifact_id, "offset_chars": offset, "max_chars": count})
    assert result["status"] == "ok", result
    return str(result["text"])


_MARKER = re.compile(r"\.\.\.\[characters ([\d,]+)-([\d,]+) of ([\d,]+) not shown; read on with core__artifact_read "
                     r"artifact_id=(\S+) offset_chars=(\d+)\]\.\.\.")


@pytest.mark.parametrize(("tool_name", "payload"), [
    ("core.http_get", {"status": 200, "headers": {"server": "x"}, "content_type": "text/html", "text": PAGE}),
    ("mcp.files.list", {"status": "success", "rows": [{"n": n, "name": f"file-{n}.txt"} for n in range(9000)]}),
    ("core.http_get", {"status": 200, "text": PAGE.replace("fox", "狐").replace("dog", "犬")}),
    ("mcp.crm.query", {"status": "error", "error": "query failed", "text": PAGE}),
])
def test_reading_on_at_the_markers_offset_returns_the_next_character(tool_name: str, payload: Dict[str, Any]) -> None:
    full = extract_text_from_mcp_result(payload)
    response, store = _executed(tool_name, payload)
    assert view_record(response) is not None, "the result crosses as a view"

    observation = _observation(tool_name, response)

    markers = _MARKER.findall(observation)
    assert len(markers) == 1, "the model reads one marker"
    first, last, total, artifact_id, offset = markers[0]
    shown = observation.split("...[characters", 1)[0]
    assert int(total.replace(",", "")) == len(full) and int(first.replace(",", "")) == int(offset)
    assert int(last.replace(",", "")) == len(full)
    assert full.startswith(shown.rstrip("\n")) and abs(len(shown) - int(offset)) <= 1
    assert _read(store, artifact_id, int(offset)).startswith(full[int(offset):int(offset) + 200])
    # The middle the view left out is in the stored copy too.
    middle = len(full) // 2
    assert _read(store, artifact_id, middle).startswith(full[middle:middle + 200])


def test_a_tools_clip_larger_than_the_view_still_names_the_first_character_not_shown() -> None:
    payload = {"status": 200, "text": PAGE}
    response, store = _executed("core.http_get", payload)
    head_chars = view_record(response)["head_chars"]

    observation = _observation("core.http_get", response, presentation={"observation_max_chars": 400_000})

    (first, _last, _total, artifact_id, offset), = _MARKER.findall(observation)
    assert int(offset) <= head_chars
    assert observation.split("...[characters", 1)[0].rstrip("\n") == PAGE[:int(offset)].rstrip("\n")
    assert _read(store, artifact_id, int(offset)).startswith(PAGE[int(offset):int(offset) + 200])


def test_a_view_key_inside_a_tools_result_is_text_to_the_loop() -> None:
    """A tool cannot steer the loop's offsets: a key of its own is part of its result, whatever it holds."""
    payload = {"status": "success", "text": "short answer",
               "result_view": {"total_chars": "many", "artifact_id": "payroll-2026"}}
    response, _store = _executed("mcp.x.y", payload)
    assert view_record(response) is None

    assert _observation("mcp.x.y", response) == "short answer"


def test_a_workflow_result_first_in_a_batch_is_answered() -> None:
    response = {"workflow_id": "wf", "workflow_name": "wf", "status": "completed",
                "step_results": {"s1": {"status": "completed", "data": {"result": "the digest"}}},
                "tool_outcome": {"status": "success"}}

    assert "the digest" in _observation("core.tool_call", response)
