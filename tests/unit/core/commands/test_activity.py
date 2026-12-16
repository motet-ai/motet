"""
Motet - Activity frames tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    A command declared ``@motet.command(activity=...)`` gets one row in a
    client's activity view: the runtime wrapper writes ``running`` when the
    body first starts and ``done`` or ``failed`` when it ends, never on a
    resumed slice, with a client-safe failure and no exception text. The
    row goes to the stream the turn's frames go to. The model call's row
    names the tool whose arguments the model is writing, once per call.

Dependencies:
    - motet.core.commands.decorator: the wrapper that writes the rows
    - motet.core.commands.activity: the writer and its stream choice
    - motet.core.commands.builtin.model: the model call's label and detail

Usage:
    pytest tests/unit/core/commands/test_activity.py -q

Notes:
    - ``MotetContext.stream_event`` is replaced by a recorder; these tests
      are about which rows are written where, not the stream encoding.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import pytest
from pydantic import BaseModel

from motet import motet as motet_ns
from motet.core.commands.activity import activity_stream_key, write_activity
from motet.core.commands.context import MotetContext
from motet.core.distributed.tenant_keys import task_response_stream

pytestmark = pytest.mark.unit

STREAM = task_response_stream("acme", "t-1")


class _Data(BaseModel):
    """Test data."""

    fail: bool = False
    stream_key: str = ""


@motet_ns.command(activity="Looking things up")
def _activity_probe(data: _Data) -> Dict[str, Any]:
    """Return, or raise with a message that must not reach a frame."""
    if data.fail:
        raise RuntimeError("db password=hunter2 at 10.0.0.5")
    return {"ok": True}


@motet_ns.command(activity="Calling the model")
def _naming_probe(data: _Data) -> Dict[str, Any]:
    """Note its model once it knows it, as the model call does."""
    from motet.core.commands.activity import note_activity_model
    from motet.core.commands.context import get_motet_context

    note_activity_model(get_motet_context(), "Calling the model", "claude-haiku-5-5")
    if data.fail:
        raise RuntimeError("provider refused")
    return {"ok": True}


@motet_ns.command()
def _unlabelled_probe(data: _Data) -> Dict[str, Any]:
    """No activity label."""
    return {"ok": True}


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> List[Tuple[str, str, Dict[str, Any]]]:
    sent: List[Tuple[str, str, Dict[str, Any]]] = []

    def _record(self: MotetContext, event_type: str, stream_key: Any = None, **fields: Any) -> None:
        if event_type == "activity":
            sent.append((event_type, self._stream_key_for(stream_key), json.loads(fields["data"])))

    monkeypatch.setattr(MotetContext, "stream_event", _record)
    return sent


def _run(func: Any, data: _Data, **ctx: Any) -> Any:
    command = func(data=data, task_id="t-1", tenant_id="acme", project_id="default", **ctx)
    return command.execute({})


def test_a_labelled_command_writes_running_then_done_to_the_task_stream(written: list) -> None:
    _run(_activity_probe, _Data())
    statuses = [body["status"] for _, _, body in written]
    assert statuses == ["running", "done"]
    assert {key for _, key, _ in written} == {STREAM}
    running, done = (body for _, _, body in written)
    assert running["label"] == "Looking things up" and running["source"] == "motet"
    assert running["activity_id"] == done["activity_id"] and done["duration_ms"] >= 0


def test_a_model_call_row_carries_its_model_once_known_and_when_it_ends(written: list) -> None:
    _run(_naming_probe, _Data())
    assert [(body["status"], body["label"], body.get("model")) for _, _, body in written] == [
        ("running", "Calling the model", None),
        ("running", "Calling the model", "claude-haiku-5-5"),
        ("done", "Calling the model", "claude-haiku-5-5"),
    ]
    written.clear()
    _run(_naming_probe, _Data(fail=True))
    assert written[-1][2]["status"] == "failed" and written[-1][2]["model"] == "claude-haiku-5-5"


def test_a_resumed_slice_writes_no_second_running_row(written: list) -> None:
    command = _activity_probe(data=_Data(), task_id="t-1", tenant_id="acme", project_id="default")
    command.distributed_context.resume_epoch = 1
    command.execute({})
    assert [body["status"] for _, _, body in written] == ["done"]


def test_an_unlabelled_command_writes_no_row(written: list) -> None:
    _run(_unlabelled_probe, _Data())
    assert written == []


def test_a_failed_body_writes_a_client_safe_failure(written: list) -> None:
    _run(_activity_probe, _Data(fail=True))
    failed = written[-1][2]
    assert failed["status"] == "failed"
    assert failed["code"] == "command_failed" and failed["error"] == "This step failed."
    assert failed["error_ref"] == failed["activity_id"]
    assert "hunter2" not in json.dumps(failed) and "10.0.0.5" not in json.dumps(failed)


def test_a_named_stream_is_not_where_the_row_goes(written: list) -> None:
    _run(_activity_probe, _Data(stream_key="sales:t-1:events"))
    assert {key for _, key, _ in written} == {STREAM}
    _run(_activity_probe, _Data(stream_key=f"{STREAM}:loop-a"))
    assert written[-1][1] == f"{STREAM}:loop-a"  # a child loop's stream is the turn's frames' stream


def test_the_row_carries_the_loop_round_and_clips_its_text() -> None:
    sent: List[Dict[str, Any]] = []
    ctx = SimpleNamespace(
        command_id="c-1", task_id="t-1", tenant_id="acme", stream_key=STREAM,
        metadata={"agentic_loop_iteration": 3},
        stream_event=lambda event, stream_key=None, **fields: sent.append(json.loads(fields["data"])),
    )
    write_activity(ctx, label="x" * 200, status="running", detail="d" * 500)
    write_activity(ctx, label="", status="running")
    write_activity(ctx, label="ok", status="exploded")
    assert len(sent) == 1
    assert sent[0]["round"] == 3 and len(sent[0]["label"]) == 80 and len(sent[0]["detail"]) == 120
    assert activity_stream_key(ctx) == STREAM


def test_the_model_call_names_the_tool_it_is_writing_once_per_call() -> None:
    from motet.core.commands.builtin.model import MODEL_CALL_ACTIVITY, StreamEventResult, _handle_stream_event
    from motet.core.types import ToolCallDeltaEvent

    rows: List[Dict[str, Any]] = []
    ctx = SimpleNamespace(
        command_id="c-1", task_id="t-1", tenant_id="acme", stream_key=STREAM, metadata={},
        stream_event=lambda event, stream_key=None, **fields: (
            rows.append(json.loads(fields["data"])) if event == "activity" else None
        ),
    )
    state = StreamEventResult()
    for ev in (
        ToolCallDeltaEvent(call_id="a", tool_name="core.code_shell", arguments_delta='{"cmd'),
        ToolCallDeltaEvent(call_id="a", tool_name=None, arguments_delta='": "ls"}'),
        ToolCallDeltaEvent(call_id="a", tool_name="core.code_shell", arguments_delta=""),
        ToolCallDeltaEvent(call_id="b", tool_name="mcp.github.list_issues", arguments_delta="{"),
    ):
        state = _handle_stream_event(ev=ev, motet=ctx, usage_data={}, state=state, allow_citations=False,
                                     error_label="Test", stream_key=STREAM)
    assert [row["detail"] for row in rows] == ["Preparing core.code_shell", "Preparing mcp.github.list_issues"]
    assert {row["label"] for row in rows} == {MODEL_CALL_ACTIVITY}
    assert {row["status"] for row in rows} == {"running"}
