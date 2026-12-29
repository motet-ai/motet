"""
Motet - What later turns are told of an earlier tool result

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    A call run by ``core.tool_execution``, stored as the turn's transcript
    and replayed: a short result is kept whole; a longer one is its preview
    with a note that it is cut and how to get the rest, naming
    ``core.artifact_read`` when a copy was saved and running the tool again
    when none was. The replayed message carries the saved copy's id, and
    the agent loop offers ``core.artifact_read`` for it.

Dependencies:
    - motet.core.commands.builtin.tool: tool_execution
    - motet.core.conversations: transcript_codec, transcript_rendering
    - motet.core.reasoning.react.loop_discovery: offer_saved_result_reader

Usage:
    pytest tests/unit/core/conversations/test_history_tool_results.py -q

Notes:
    - The tool body and the artifact store are patched; the invocation
      record, the codec and the rendering are real.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

from motet.core.commands.builtin import tool as tool_mod
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.commands.context import MotetContext
from motet.core.conversations.transcript_codec import build_transcript_items_for_turn
from motet.core.conversations.transcript_rendering import render_transcript_items_to_messages
from motet.core.memory.inmemory import InMemoryStore
from motet.core.memory.manager import MemoryManager
from motet.core.reasoning.react import loop_discovery
from motet.core.tools.result_formatting import whole_result_text
from motet.core.tools.tool_transcripts import ToolInvocation
from motet.core.types import TOOL_ARTIFACT_KEY, Message

pytestmark = pytest.mark.unit

READ = "core.artifact_read"
LONG = "line of a long page\n" * 600


def _replayed(
    result: Any, *, tool_name: str = "core.current_time", artifact_id: Optional[str] = None,
) -> Message:
    """The tool message a later turn reads for a call whose tool returned ``result``."""
    store = InMemoryStore()
    manager = MemoryManager(SimpleNamespace(memory=store, config=None, vector=None))
    stack = SimpleNamespace(config=None, tool_registry=SimpleNamespace(get=lambda name: None), memory_manager=manager)
    motet = MotetContext(
        worker_context={"stack": stack, "memory_manager": manager}, task_id="task-1", conversation_id="conv-1",
        command_id="cmd-1", tenant_id="acme", principal_id="acme-user", project_id="default",
    )
    motet.stream_event = lambda event_type, stream_key=None, **fields: None  # type: ignore[method-assign]
    with patch.object(tool_mod, "get_motet_context", return_value=motet), \
            patch.object(tool_mod, "_execute_regular_tool", return_value={"status": "success", "result": result}), \
            patch.object(tool_mod, "_store_checked", return_value=(artifact_id, json.dumps(result), False)):
        tool_mod.tool_execution.__wrapped__(
            ToolExecutionData(tool_name=tool_name, parameters={}, tool_call_id="call_1"))
    (row,) = [item for item in store.all() if item.type == "tool_invocation"]
    items = build_transcript_items_for_turn([], [ToolInvocation.model_validate(row.metadata)], "done")
    (message,) = [m for m in render_transcript_items_to_messages(items) if m.role == "tool"]
    return message


def test_a_short_result_is_kept_whole_and_says_nothing_of_a_cut() -> None:
    message = _replayed({"status": "sent", "id": "m-1", "text": "Sent."})
    content = json.loads(message.content)

    assert json.loads(content["result"]) == {"status": "sent", "id": "m-1", "text": "Sent."}
    assert "preview" not in content and "note" not in content
    assert TOOL_ARTIFACT_KEY not in message.metadata


def test_a_long_saved_result_names_the_tool_that_reads_it() -> None:
    message = _replayed(LONG, artifact_id="art-9")
    content = json.loads(message.content)

    assert content["preview"] == LONG[:200] + "..."
    assert content["note"] == (
        "Cut: only a preview of this result is kept here. All of it is saved: call core__artifact_read "
        'with artifact_id "art-9" to read it.')
    assert message.metadata[TOOL_ARTIFACT_KEY] == "art-9"


def test_a_cut_result_with_no_saved_copy_says_only_running_the_tool_again_gives_it() -> None:
    message = _replayed("x" * 300)
    note = json.loads(message.content)["note"]

    assert note.startswith("Cut: only a preview of this result is kept here. The rest was not saved.")
    assert "running it again changes nothing" in note and "core__artifact_read" not in note
    assert TOOL_ARTIFACT_KEY not in message.metadata


def test_a_field_the_preview_would_leave_out_is_kept_when_the_result_is_short() -> None:
    message = _replayed({"text": "ok", "exit_code": 3})

    assert json.loads(json.loads(message.content)["result"]) == {"text": "ok", "exit_code": 3}


def test_a_tool_whose_output_may_not_be_stored_keeps_only_its_preview() -> None:
    message = _replayed({"text": "Signed in.", "token": "tok-123"}, tool_name="acme.oauth_exchange")
    content = json.loads(message.content)

    assert content["preview"] == "Signed in." and "tok-123" not in message.content


def test_a_long_error_result_is_cut_and_keeps_its_saved_copy() -> None:
    message = _replayed({"status": "error", "text": "boom " * 400}, artifact_id="art-err")
    content = json.loads(message.content)

    assert content["artifact_id"] == "art-err" and "core__artifact_read" in content["note"]
    assert len(content["error"]) <= 503
    assert message.metadata[TOOL_ARTIFACT_KEY] == "art-err"


def test_a_short_error_result_is_whole() -> None:
    content = json.loads(_replayed({"status": "error", "text": "no such file", "code": 2}).content)

    assert json.loads(content["error"]) == {"status": "error", "text": "no such file", "code": 2}
    assert "note" not in content


def test_a_record_without_the_fields_replays_as_its_preview() -> None:
    record = ToolInvocation(tool_name="core.current_time", tool_call_id="c", status="success",
                            preview_observation="12:00")
    items = build_transcript_items_for_turn([], [record], "done")
    (message,) = [m for m in render_transcript_items_to_messages(items) if m.role == "tool"]

    assert json.loads(message.content) == {"preview": "12:00", "artifact_id": None, "provider": "builtin"}


def test_a_cut_spawn_result_keeps_its_sub_agents_ids_and_its_saved_results() -> None:
    rows = [{"task": "Read the three reports and say what changed. " * 8, "status": "success",
             "response": "Nothing changed.", "child_conversation_id": cid} for cid in ("iso-1", "iso-2")]
    envelope = {"status": "success", "result": {"results": rows, "artifact_id": "art-fan-in"}, "meta": {},
                "text": "1. [success] " + rows[0]["task"]}
    message = _replayed(envelope, tool_name="core.spawn_agents")
    content = json.loads(message.content)

    assert content["sub_agent_conversation_ids"] == ["iso-1", "iso-2"] and "iso-1" not in content["preview"]
    assert content["artifact_id"] == "art-fan-in" and "core__artifact_read" in content["note"]
    assert message.metadata[TOOL_ARTIFACT_KEY] == "art-fan-in"


@pytest.mark.parametrize("result, expected", [
    ({"content": [{"type": "text", "text": "Saved."}]}, "Saved."),
    ({"content": [{"type": "text", "text": "a"}], "isError": False, "structuredContent": {"result": "a"}}, "a"),
    ({"content": [{"type": "text", "text": "a"}], "structuredContent": {"id": 7}},
     '{"content": [{"type": "text", "text": "a"}], "structuredContent": {"id": 7}}'),
    ({"base64": "aGk="}, None),
    ("é" * 200, "é" * 200),
    ("é" * 201, None),
])
def test_whole_result_text(result: Any, expected: Optional[str]) -> None:
    assert whole_result_text(result, max_chars=200) == expected


def _offer(tools: Optional[List[str]], *, saved: bool = True,
           filters: Optional[Dict[str, Any]] = None) -> Any:
    history = [Message(role="tool", content="{}", tool_call_id="c",
                       metadata={TOOL_ARTIFACT_KEY: "art-9"} if saved else {})]
    data = SimpleNamespace(conversation_history=history, tool_filter_metadata=filters,
                           tools=None if tools is None else [SimpleNamespace(name=n) for n in tools])
    with patch.object(loop_discovery, "_resolve_tool_schemas_by_name",
                      lambda names, motet: {n: SimpleNamespace(name=n) for n in names}):
        loop_discovery.offer_saved_result_reader(data, SimpleNamespace())
    return data


def test_a_discovery_agent_is_given_the_read_tool() -> None:
    assert _offer(None).tool_filter_metadata == {"required_tools": [READ]}


def test_a_fixed_tool_list_gets_the_read_tool_once() -> None:
    assert [t.name for t in _offer(["core.http_get"]).tools] == ["core.http_get", READ]
    assert [t.name for t in _offer([READ]).tools] == [READ]


def test_the_read_tool_is_not_offered_without_a_saved_copy_to_a_turn_without_tools_or_past_an_exclusion() -> None:
    assert _offer(None, saved=False).tool_filter_metadata is None
    assert _offer([]).tools == []
    excluded = {"exclude_tools": [READ]}
    assert _offer(None, filters=excluded).tool_filter_metadata == excluded
    assert [t.name for t in _offer(["core.http_get"], filters=excluded).tools] == ["core.http_get"]
