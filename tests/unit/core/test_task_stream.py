"""
Motet - Task stream task_end frame, live row and SSE reader tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    A client can watch any task to its end: the worker writes a ``task_end``
    frame when a root finishes, with the status its call site states or
    ``classify_result`` reads from a returned result (completed with its
    result, or ``result_truncated`` past the
    cap; failed with the public error; cancelled; paused with the workflow
    run), never for a child or an agent turn. The task's live row keeps
    its final status for the stream's hour, which is what the routes check
    ownership against. ``task_stream_frames`` reads the
    stream from the start or after ``Last-Event-ID``, sends chat's frames
    with each entry id, drops events the frame builder does not know,
    keeps going past a command's ``error`` and a child turn's ``end``, and
    ends after ``task_end`` (a turn's stream ends on its ``end``).
    ``GET /api/v1/tasks/{task_id}/events`` and ``/result`` serve the owner
    only: the tenant's admin, like anyone else, gets 404 (a turn's stream
    is conversation content).

Dependencies:
    - motet.core.distributed.task_stream, task_control (the live row)
    - motet.interfaces.api.shared.task_stream_sse
    - motet.interfaces.api.v1.tasks: the routes, on a bare FastAPI app
    - tests.fixtures.memory_redis.MemoryRedis, with a small async xread over it

Usage:
    pytest tests/unit/core/test_task_stream.py -q

Notes:
    - Envelope encryption is a JSON stand-in: these tests are about what is
      written and read, not the cipher.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.distributed import task_stream as ts
from motet.core.distributed import task_control as tc
from motet.core.distributed.tenant_keys import task_response_stream
from tests.fixtures.memory_redis import MemoryRedis

TENANT = "acme"
TASK = "task-1"
STREAM = task_response_stream(TENANT, TASK)


class _AsyncRedis:
    """The async calls the SSE reader makes, over a MemoryRedis."""

    def __init__(self, redis: MemoryRedis) -> None:
        self.redis = redis

    async def xread(self, streams: Dict[str, str], count: int = 100, block: int = 0) -> List[Any]:
        out = []
        for key, after in streams.items():
            entries = [(eid, f) for eid, f in self.redis.xrange(key)
                       if after == "0" or self.redis._id_key(eid) > self.redis._id_key(after)]
            if entries:
                out.append((key, entries[:count]))
        await asyncio.sleep(0)
        return out

    async def exists(self, key: str) -> int:
        return self.redis.exists(key)


@pytest.fixture()
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    fake = MemoryRedis()
    monkeypatch.setattr(ts, "_client", lambda: fake)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: fake)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: fake)
    monkeypatch.setattr("motet.core.security.encrypted_stream_codec.encode_encrypted_message_data",
                        lambda *, message_data, include_plaintext, **_k: {**include_plaintext,
                                                                          "_envelope": json.dumps(message_data)})
    monkeypatch.setattr("motet.core.security.envelope_decode_helpers.decode_command_stream_envelope",
                        lambda *, envelope_json, **_k: json.loads(envelope_json))
    return fake


def _command(command_type: str = "core.model_stream", *, parent: Optional[str] = None) -> Any:
    ctx = SimpleNamespace(task_id=TASK, parent_command_id=parent, tenant_id=TENANT, project_id="default")
    return SimpleNamespace(distributed_context=ctx, command_id="cmd-root", get_command_type=lambda: command_type)


def _ok(data: Any) -> Dict[str, Any]:
    return {"status": "success", "data": data}


@pytest.mark.parametrize("result, expected", [
    (_ok({"answer": 42}), (ts.COMPLETED, None, None)),
    ({"status": "completed", "result": _ok("x")}, (ts.COMPLETED, None, None)),
    ({"status": "error", "error": {"type": "ValueError", "message": "bad row"}}, (ts.FAILED, "ValueError", "bad row")),
    ({"status": "error", "error": "UserGrantRefused: no grant", "error_type": "UserGrantRefused"},
     (ts.FAILED, "UserGrantRefused", "UserGrantRefused: no grant")),
    ({"status": "completed", "cancelled": True, "result": {
        "status": "error", "error": {"type": "TaskCancelled", "details": {"code": "task_cancelled"}}}},
     (ts.CANCELLED, None, None)),
    (_ok({"suspended": True, "workflow_run_id": "wr-1", "suspend_reason": "handback"}), (ts.PAUSED, None, None)),
])
def test_a_returned_result_is_classified_once(result: Any, expected: ts.Classified) -> None:
    assert ts.classify_result(result) == expected


@pytest.mark.parametrize("args, result, expected", [
    ((ts.COMPLETED,), _ok({"answer": 42}), {"status": "completed", "result": {"answer": 42}}),
    ((ts.FAILED, "RuntimeError", "boom"), None, {"status": "failed", "code": "command_failed", "error": "RuntimeError: boom"}),
    ((ts.CANCELLED,), None, {"status": "cancelled", "code": "cancelled"}),
    ((ts.PAUSED,), _ok({"suspended": True, "workflow_run_id": "wr-1", "suspend_reason": "handback"}),
     {"status": "paused", "workflow_run_id": "wr-1", "suspend_reason": "handback"}),
])
def test_the_end_payload_states_the_status_it_was_given(args: Any, result: Any, expected: Dict[str, Any]) -> None:
    payload = ts.end_payload(TASK, *args, result=result)
    assert payload["task_id"] == TASK
    assert {k: payload.get(k) for k in expected} == expected
    assert "result" not in payload or payload["status"] == "completed"


def test_a_result_past_the_cap_is_left_for_the_result_route() -> None:
    big = _ok({"rows": "x" * (ts.END_RESULT_CAP_BYTES + 10)})
    assert ts.end_payload(TASK, ts.COMPLETED, result=big) == {"status": "completed", "task_id": TASK, "result_truncated": True}
    assert ts.end_payload(TASK, ts.COMPLETED, result=big, cap_bytes=None)["result"]["rows"].startswith("xxx")


def test_the_live_row_keeps_its_first_owner_and_its_final_status(redis: MemoryRedis) -> None:
    tc.register_live_task(TASK, tenant_id=TENANT, project_id="default", principal_id="alice",
                          command_type="core.model_stream", root_command_id="cmd-root", status="starting")
    assert tc.get_live_task(TASK, tenant_id=TENANT)["status"] == "starting"
    tc.register_live_task(TASK, tenant_id=TENANT, project_id="default", principal_id="alice",
                          command_type="core.model_stream", root_command_id="cmd-root")
    assert [m["task_id"] for m in tc.list_live_tasks(tenant_id=TENANT, principal_id="alice")] == [TASK]
    tc.unregister_live_task(TASK, tenant_id=TENANT, principal_id="alice", status=ts.COMPLETED)
    row = tc.get_live_task(TASK, tenant_id=TENANT)
    assert (row["principal_id"], row["root_command_id"], row["status"]) == ("alice", "cmd-root", "completed")
    assert row["ended_at"] > 0 and tc.list_live_tasks(tenant_id=TENANT, principal_id="alice") == []


def test_only_a_roots_end_is_written_and_never_a_turns(redis: MemoryRedis) -> None:
    ts.write_task_end(_command(parent="cmd-parent"), ts.COMPLETED, result=_ok(1))
    ts.write_task_end(_command("core.agent_turn"), ts.COMPLETED, result=_ok(1))
    assert redis.xrange(STREAM) == []
    ts.write_task_end(_command(), ts.COMPLETED, result=_ok({"answer": 42}))
    [(_id, fields)] = redis.xrange(STREAM)
    assert fields["event"] == "task_end" and json.loads(fields["_envelope"])["result"] == {"answer": 42}
    assert redis.ttl(STREAM) > 0


def _stream_event(redis: MemoryRedis, event: str, payload: Dict[str, Any]) -> str:
    return redis.xadd(STREAM, {"event": event, "_envelope": json.dumps(payload), "command_id": "cmd-root",
                               "task_id": TASK, "tenant_id": TENANT, "project_id": "default", "timestamp": "1.5"})


def _frames(raw: List[bytes]) -> List[Dict[str, Any]]:
    out = []
    for chunk in raw:
        lines = dict(line.split(": ", 1) for line in chunk.decode().strip().splitlines() if ": " in line)
        if "event" in lines:
            out.append({"id": lines.get("id"), "event": lines["event"], "data": json.loads(lines["data"])})
    return out


async def _read(redis: MemoryRedis, start_id: Optional[str] = None, terminal: Any = None) -> List[Dict[str, Any]]:
    from motet.interfaces.api.shared.task_stream_sse import task_stream_frames

    return _frames([c async for c in task_stream_frames(TASK, TENANT, start_id=start_id, terminal=terminal,
                                                        client=_AsyncRedis(redis))])


def test_the_reader_sends_chats_frames_with_entry_ids_through_the_end(redis: MemoryRedis) -> None:
    first = _stream_event(redis, "workflow_step", {"data": json.dumps({"step_id": "s1", "status": "completed"})})
    _stream_event(redis, "rows_loaded", {"count": 3, "worker_id": "w1", "traceback": "Traceback (most recent)"})
    _stream_event(redis, "token", {"data": "Hel"})
    _stream_event(redis, "error", {"error": "provider said no"})             # a command's error: not the end
    _stream_event(redis, "end", {"content": "a child turn's reply", "stop_reason": "stop"})  # does not end a task
    ts.write_task_end(_command(), ts.COMPLETED, result=_ok({"answer": 42}))
    _stream_event(redis, "token", {"data": "after the end"})                 # never read
    frames = asyncio.run(_read(redis))
    assert [f["event"] for f in frames] == ["workflow_step", "rows_loaded", "token", "error", "end", "task_end"]
    assert frames[1]["data"] == {"count": 3}  # a command's own event: its fields, less routing and error ones
    assert frames[0]["id"] == first and frames[2]["data"] == {"t": "Hel"}
    end = frames[-1]["data"]
    assert end == {"status": "completed", "task_id": TASK, "result": {"answer": 42}}
    text = json.dumps(frames)
    assert "cmd-root" not in text and '"tenant_id"' not in text and "provider said no" not in text
    assert "Traceback" not in text and "w1" not in text

    # Reattach after the first frame: the rest, not the first again.
    again = asyncio.run(_read(redis, start_id=frames[0]["id"]))
    assert [f["event"] for f in again] == ["rows_loaded", "token", "error", "end", "task_end"]


def test_a_turns_stream_ends_on_its_own_end(redis: MemoryRedis) -> None:
    _stream_event(redis, "token", {"data": "Hi"})
    _stream_event(redis, "end", {"content": "Hi", "stop_reason": "stop"})
    _stream_event(redis, "token", {"data": "never"})
    frames = asyncio.run(_read(redis, terminal=ts.terminal_events("core.agent_turn")))
    assert [f["event"] for f in frames] == ["token", "end"] and frames[-1]["data"]["content"] == "Hi"
    assert ts.terminal_events("core.workflow_execution") == frozenset({"task_end"})


def test_the_reader_ends_when_the_stream_and_row_are_gone(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.interfaces.api.shared import task_stream_sse

    monkeypatch.setattr(task_stream_sse, "HEARTBEAT_SECONDS", 0.0)
    assert asyncio.run(_read(redis)) == []


# --- the routes ---------------------------------------------------------------------------------------------------


def _client(principal: Any) -> Any:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from motet.interfaces.api.shared.auth import get_current_principal
    from motet.interfaces.api.v1.tasks import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


@pytest.fixture()
def owned(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    tc.register_live_task(TASK, tenant_id=TENANT, project_id="default", principal_id="alice",
                          command_type="core.model_stream", root_command_id="cmd-root")
    tc.unregister_live_task(TASK, tenant_id=TENANT, principal_id="alice", status=ts.COMPLETED)  # ended: row kept
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_pubsub_redis_client",
                        lambda *_a, **_k: _AsyncRedis(redis))
    return redis


def test_only_the_owner_watches_and_reads_the_result(owned: MemoryRedis) -> None:
    from motet.core.types import Principal

    ts.write_task_end(_command(), ts.COMPLETED, result=_ok({"answer": 42}))
    alice = Principal(id="alice", roles=["user"], tenant_id=TENANT)
    admin = Principal(id="boss", roles=["tenant-admin"], tenant_id=TENANT)
    bob = Principal(id="bob", roles=["user"], tenant_id=TENANT)
    response = _client(alice).get(f"/api/v1/tasks/{TASK}/events")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    assert _frames([response.content])[-1]["data"]["result"] == {"answer": 42}
    for who in (admin, bob):
        assert _client(who).get(f"/api/v1/tasks/{TASK}/events").status_code == 404
        assert _client(who).get(f"/api/v1/tasks/{TASK}/result").status_code == 404


def test_the_tenant_admin_still_cancels_another_persons_task(owned: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.types import Principal

    tc.register_live_task("t-live", tenant_id=TENANT, project_id="default", principal_id="alice",
                          command_type="core.agent_turn", root_command_id="cmd-live")
    asked: List[Any] = []
    monkeypatch.setattr("motet.core.distributed.task_control.request_task_cancel",
                        lambda tid, **kw: asked.append(tid) or {"task_id": tid})
    admin = Principal(id="boss", roles=["tenant-admin"], tenant_id=TENANT)
    assert _client(admin).post("/api/v1/tasks/t-live/cancel", json={}).status_code == 200
    assert asked == ["t-live"]


def test_the_result_route_reads_the_whole_outcome(owned: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.types import Principal

    big = {"rows": "x" * (ts.END_RESULT_CAP_BYTES + 10)}
    asked: List[Any] = []
    manager = SimpleNamespace(find_command_wait_outcome=lambda cid, **kw: asked.append((cid, kw))
                              or {"status": "completed", "result": _ok(big)})
    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
                        lambda: manager)
    body = _client(Principal(id="alice", roles=["user"], tenant_id=TENANT)).get(f"/api/v1/tasks/{TASK}/result").json()
    assert body["status"] == "completed" and body["result"] == big
    assert asked == [("cmd-root", {"tenant_id": TENANT, "project_id": "default"})]


@pytest.mark.parametrize("name, fields, expected", [
    ("rows_loaded", {"count": 3}, ("rows_loaded", {"count": 3})),
    ("Rows-Loaded", {"count": 3}, None),                    # not a name a command may choose
    ("stream_complete", {"final": "x"}, None),               # reserved: the model stream's own marker
    ("task_created", {"task_id": "t"}, None),                # reserved: the execute route's first frame
    ("command_start", {"command_type": "core.x"}, None),     # reserved: the runtime's lifecycle events
    ("agentic_loop_iteration", {"n": 1}, None),
    ("big", {"blob": "x" * (20 * 1024)}, ("big", {"truncated": True})),
])
def test_a_commands_own_event_reaches_the_task_route_only(name: str, fields: Dict[str, Any], expected: Any) -> None:
    from motet.interfaces.api.shared.client_frames import client_frame

    ev = {"event": name, **fields}
    assert client_frame(ev, TASK, custom=True) == expected
    assert client_frame(ev, TASK) is None  # chat keeps its own list


# --- a workflow run across its tasks ----------------------------------------------------------------------------


def _checkpoint(task_id: str, status: str) -> Any:
    return SimpleNamespace(task_id=task_id, status=SimpleNamespace(value=status), principal_id="alice")


def _run_stream(redis: MemoryRedis, task_a: str, task_b: str) -> None:
    """Task A pauses the run; task B (the resume) completes it."""
    for task, events in ((task_a, [("token", {"data": "A"}), ("task_end", {"status": "paused", "task_id": task_a, "workflow_run_id": "wr-1"})]),
                         (task_b, [("workflow_step", {"data": json.dumps({"step_id": "s2"})}), ("task_end", {"status": "completed", "task_id": task_b, "result": {"ok": True}})])):
        for event, payload in events:
            redis.xadd(task_response_stream(TENANT, task), {"event": event, "_envelope": json.dumps(payload), "command_id": "c",
                                                           "task_id": task, "tenant_id": TENANT, "project_id": "default", "timestamp": "1"})


async def _read_run(redis: MemoryRedis, checkpoints: List[Any], *, follow: bool, start_id: Optional[str] = None) -> List[Dict[str, Any]]:
    from motet.interfaces.api.shared import task_stream_sse

    seen = iter(checkpoints)
    last = {"cp": None}

    def _load(**_k: Any) -> Any:
        last["cp"] = next(seen, last["cp"])
        return last["cp"]

    import unittest.mock as mock
    with mock.patch("motet.core.workflow.checkpoint.load_workflow_checkpoint", _load), \
         mock.patch.object(task_stream_sse, "FOLLOW_POLL_SECONDS", 0.0):
        chunks = [c async for c in task_stream_sse.workflow_run_frames("wr-1", TENANT, "default", start_id=start_id,
                                                                       follow=follow, client=_AsyncRedis(redis))]
    return _frames(chunks)


def test_a_run_stream_follows_the_run_onto_the_resumes_task(redis: MemoryRedis) -> None:
    _run_stream(redis, "task-a", "task-b")
    # paused on A; after the poll the resume claimed B; then the run completed.
    checkpoints = [_checkpoint("task-a", "paused"), _checkpoint("task-a", "paused"), _checkpoint("task-b", "running"),
                   _checkpoint("task-b", "completed")]
    frames = asyncio.run(_read_run(redis, checkpoints, follow=True))
    assert [f["event"] for f in frames] == ["token", "task_end", "workflow_step", "task_end"]
    assert [f["id"].split(":")[0] for f in frames] == ["task-a", "task-a", "task-b", "task-b"]
    assert frames[1]["data"]["status"] == "paused" and frames[-1]["data"]["status"] == "completed"


def test_a_run_stream_closes_at_the_pause_unless_asked_to_follow(redis: MemoryRedis) -> None:
    _run_stream(redis, "task-a", "task-b")
    frames = asyncio.run(_read_run(redis, [_checkpoint("task-a", "paused"), _checkpoint("task-a", "paused")], follow=False))
    assert [f["event"] for f in frames] == ["token", "task_end"]


def test_a_run_stream_resumes_after_an_entry_of_the_right_task(redis: MemoryRedis) -> None:
    from motet.interfaces.api.shared.task_stream_sse import split_run_event_id

    _run_stream(redis, "task-a", "task-b")
    all_frames = asyncio.run(_read_run(redis, [_checkpoint("task-b", "running"), _checkpoint("task-b", "completed")], follow=False))
    first_id = all_frames[0]["id"]
    assert split_run_event_id(first_id) == ("task-b", first_id.split(":")[1]) and split_run_event_id(None) == ("", "")
    again = asyncio.run(_read_run(redis, [_checkpoint("task-b", "running"), _checkpoint("task-b", "completed")],
                                  follow=False, start_id=first_id))
    assert [f["event"] for f in again] == ["task_end"]
    # An id from another task starts the current task from its beginning.
    other = asyncio.run(_read_run(redis, [_checkpoint("task-b", "running"), _checkpoint("task-b", "completed")],
                                  follow=False, start_id="task-a:0-0"))
    assert [f["event"] for f in other] == ["workflow_step", "task_end"]


def test_a_run_stream_of_an_unknown_or_finished_run_closes(redis: MemoryRedis) -> None:
    assert asyncio.run(_read_run(redis, [None], follow=True)) == []
    _run_stream(redis, "task-a", "task-b")
    frames = asyncio.run(_read_run(redis, [_checkpoint("task-b", "completed"), _checkpoint("task-b", "completed")], follow=True))
    assert [f["event"] for f in frames] == ["workflow_step", "task_end"]
