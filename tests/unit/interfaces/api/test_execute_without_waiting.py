"""
Motet - Execute without waiting tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    ``POST /api/v1/commands/{type}/execute`` and ``POST /api/v1/workflows/execute``
    answer at once when asked: ``wait: false`` is 202 with the task id,
    command id and the stream and result URLs, the task's live row written
    for the caller before dispatch (status ``starting``); ``Accept: text/event-stream`` is the
    task's stream, ``task_created`` first and the worker's ``task_end`` last. The
    command is started (``invoker.start``), never waited on, and a dispatch
    failure is the public error a waited run would get.

Dependencies:
    - motet.interfaces.api.v1.commands / workflows: the routes, on a bare FastAPI app
    - motet.core.distributed.task_stream: the ``task_end`` frame; task_control: the live row
    - tests.fixtures.memory_redis.MemoryRedis, with the async xread stand-in
      from tests/unit/core/test_task_stream.py

Usage:
    pytest tests/unit/interfaces/api/test_execute_without_waiting.py -q

Notes:
    - The fake ``start`` writes the ``task_end`` the worker would, so the
      stream has an end to reach.
"""

from __future__ import annotations

import json
from typing import Any, Dict

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.distributed import task_stream as ts
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.test_task_stream import _AsyncRedis, _frames

ALICE = Principal(id="alice", roles=["user"], tenant_id="acme")


@pytest.fixture()
def started(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    from motet.core.commands.distributed import DistributedCommand

    DistributedCommand._ensure_commands_registered()  # the API process does this at start
    redis = MemoryRedis()
    state: Dict[str, Any] = {"redis": redis, "started": [], "waited": [], "fail": None}
    monkeypatch.setattr(ts, "_client", lambda: redis)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.core.security.encrypted_stream_codec.encode_encrypted_message_data",
                        lambda *, message_data, include_plaintext, **_k: {**include_plaintext,
                                                                          "_envelope": json.dumps(message_data)})
    monkeypatch.setattr("motet.core.security.envelope_decode_helpers.decode_command_stream_envelope",
                        lambda *, envelope_json, **_k: json.loads(envelope_json))
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_redis_client",
                        lambda *_a, **_k: _AsyncRedis(redis))

    def _start(command: Any, *_a: Any) -> str:
        if state["fail"] is not None:
            raise state["fail"]
        state["started"].append(command)
        ts.write_task_end(command, ts.COMPLETED, result={"status": "success", "data": {"models": ["m1"]}})
        return "core_w1"

    monkeypatch.setattr("motet.core.workers.global_invoker.start", _start)
    monkeypatch.setattr("motet.core.workers.global_invoker.execute_command",
                        lambda command, *_a, **_k: state["waited"].append(command))
    return state


def _client(*routers: Any) -> TestClient:
    from motet.interfaces.api.shared.errors import register_error_handlers

    app = FastAPI()
    register_error_handlers(app)
    for router in routers:
        app.include_router(router)
    app.dependency_overrides[get_current_principal] = lambda: ALICE
    return TestClient(app)


def _commands() -> TestClient:
    from motet.interfaces.api.v1.commands import router

    return _client(router)


def test_wait_false_answers_202_with_the_ids_and_the_live_row_written(started: Dict[str, Any]) -> None:
    response = _commands().post("/api/v1/commands/core.model_list/execute", json={"data": {}, "wait": False})
    assert response.status_code == 202, response.text
    body = response.json()
    task_id = body["task_id"]
    assert body["stream_url"] == f"/api/v1/tasks/{task_id}/events"
    assert body["result_url"] == f"/api/v1/tasks/{task_id}/result" and body["command_type"] == "core.model_list"
    assert [c.command_id for c in started["started"]] == [body["command_id"]] and started["waited"] == []
    from motet.core.distributed.task_control import get_live_task

    row = get_live_task(task_id, tenant_id="acme")
    assert (row["principal_id"], row["root_command_id"], row["status"]) == ("alice", body["command_id"], "starting")


def test_an_event_stream_request_gets_task_created_then_the_frames_then_task_end(started: Dict[str, Any]) -> None:
    response = _commands().post("/api/v1/commands/core.model_list/execute", json={"data": {}},
                                headers={"Accept": "text/event-stream"})
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    frames = _frames([chunk + b"\n\n" for chunk in response.content.split(b"\n\n") if chunk])
    assert [f["event"] for f in frames] == ["task_created", "task_end"]
    created, end = frames[0]["data"], frames[-1]["data"]
    assert created["task_id"] == end["task_id"] and end == {"status": "completed", "task_id": created["task_id"],
                                                             "result": {"models": ["m1"]}}
    assert started["waited"] == []


def test_a_dispatch_failure_is_the_public_error(started: Dict[str, Any]) -> None:
    from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode

    started["fail"] = CommandDispatchError("no worker", code=DispatchErrorCode.NO_WORKER_ROUTE.value,
                                           command_type="core.model_list")
    response = _commands().post("/api/v1/commands/core.model_list/execute", json={"data": {}, "wait": False})
    assert response.status_code == 503 and response.json()["code"] == "no_worker_available"


def test_the_gate_still_holds_without_waiting(started: Dict[str, Any]) -> None:
    response = _commands().post("/api/v1/commands/core.worker_lifecycle/execute",
                                json={"data": {"worker_id": "core_w1", "action": "stop"}, "wait": False})
    assert response.status_code == 403 and started["started"] == []


def test_a_workflow_starts_without_waiting(started: Dict[str, Any]) -> None:
    from motet.interfaces.api.v1.workflows import router

    response = _client(router).post("/api/v1/workflows/execute", json={
        "workflow_id": "wf-1", "workflow_name": "One step", "wait": False,
        "steps": [{"step_id": "s1", "name": "Time", "command_type": "core.tool_execution",
                   "command_data": {"tool_name": "core.current_time", "parameters": {"timezone": "UTC"}}}]})
    assert response.status_code == 202, response.text
    assert response.json()["command_type"] == "core.workflow_execution"
    assert [c.get_command_type() for c in started["started"]] == ["core.workflow_execution"]
    # The step reaches the worker in the shape every YAML step has: command_type and command_data.
    (step,) = started["started"][0].data.workflow_steps
    assert (step["step_id"], step["command_type"]) == ("s1", "core.tool_execution")
    assert step["command_data"] == {"tool_name": "core.current_time", "parameters": {"timezone": "UTC"}}


def test_a_workflow_step_naming_an_unknown_command_is_refused_before_anything_runs(started: Dict[str, Any]) -> None:
    from motet.interfaces.api.v1.workflows import router

    client = _client(router)
    response = client.post("/api/v1/workflows/execute", json={
        "workflow_id": "wf-1", "workflow_name": "Bad", "wait": False,
        "steps": [{"step_id": "s1", "command_type": "core.no_such_command", "command_data": {}}]})
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "invalid_request" and "core.no_such_command" in response.json()["detail"]
    response = client.post("/api/v1/workflows/execute", json={
        "workflow_id": "wf-1", "workflow_name": "Bad", "wait": False,
        "steps": [{"step_id": "s1", "command_data": {}}]})
    assert response.status_code == 400 and "command_type" in response.json()["detail"]
    assert started["started"] == [] and started["waited"] == []


def test_a_workflow_step_naming_an_internal_command_is_refused_before_anything_runs(
        started: Dict[str, Any]) -> None:
    from motet.interfaces.api.v1.workflows import router

    client = _client(router)
    for command_type, command_data in (
        ("core.discard_conversation_workspaces", {"tenant_id": "acme", "conversation_ids": ["alices"]}),
        ("core.gather", {"commands": []}),
    ):
        response = client.post("/api/v1/workflows/execute", json={
            "workflow_id": "wf-1", "workflow_name": "Bad", "wait": False,
            "steps": [{"step_id": "s1", "command_type": command_type, "command_data": command_data}]})
        assert response.status_code == 400, (command_type, response.text)
        assert command_type in response.json()["detail"]
    assert started["started"] == [] and started["waited"] == []
