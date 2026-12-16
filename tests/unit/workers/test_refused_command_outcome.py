"""
Motet - A command refused before it runs is answered at once (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    A worker refuses some commands before they run: a user grant the check
    refuses under ``enforce``, a seat's command type the platform does not
    serve. Each refusal stores the command's error outcome and wakes its
    waiter, so the caller reads the refusal with its type
    (``UserGrantRefused``, ``SeatRequestRefused``) at once, not a lost-command error once the
    transport ends; a suspended parent waiting on the command resumes.

Dependencies:
    - motet.core.workers.command_tasks: the command body and its refusals
      (each check faked to refuse)
    - motet.core.workers.routing.worker_communicator: the real wait path
    - tests.fixtures.memory_redis: waiters and wake lists

Usage:
    pytest tests/unit/workers/test_refused_command_outcome.py -q
"""

from __future__ import annotations

import time
from typing import Any, Dict, List

import pytest

from motet.core.commands.builtin.tool import tool_execution
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.commands.distributed import DistributedCommand
from motet.core.distributed import task_control as tc
from motet.core.workers import command_tasks
from motet.core.workers.concurrency_primitives import WorkerExecutor, worker_sleep
from tests.fixtures.memory_redis import MemoryRedis, pin_redis_manager

pytestmark = pytest.mark.unit

TENANT = "acme"
GRANT = "user grant refused: root_mismatch"


class _Outcomes:
    def __init__(self) -> None:
        self.stored: Dict[str, Dict[str, Any]] = {}

    def store_command_wait_outcome(self, *, command_id: str, envelope: Dict[str, Any], **_: Any) -> str:
        self.stored[command_id] = envelope
        return f"{TENANT}:cmd:outcome:{command_id}"

    def retrieve_command_wait_outcome(self, command_id: str, **_: Any) -> Dict[str, Any]:
        return self.stored[command_id]

    def has_command_wait_outcome(self, command_id: str, **_: Any) -> bool:
        return command_id in self.stored


def _command() -> Any:
    return tool_execution(
        task_id="task-g159", conversation_id="conv-g159", tenant_id=TENANT, principal_id="acme-user",
        data=ToolExecutionData(tool_name="hello-world.hello_world_tool", parameters={"name": "g159"}),
        timeout_seconds=60,
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    redis = MemoryRedis()
    pin_redis_manager(monkeypatch, redis)
    outcomes = _Outcomes()
    monkeypatch.setattr(
        "motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
        lambda *_a, **_k: outcomes,
    )
    command = _command()
    monkeypatch.setattr(DistributedCommand, "deserialize_from_transport", staticmethod(lambda _data: command))
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.remint_for_resume", lambda _c: None)
    monkeypatch.setattr("motet.core.security.user_grant_check.check_command_grant", lambda _c: None)
    monkeypatch.setattr(command_tasks, "_seat_request_refusal", lambda _c: "")
    resumed: List[str] = []
    monkeypatch.setattr(command_tasks, "_maybe_resume_continuation_parent",
                        lambda c: resumed.append(str(c.command_id)))
    return {"redis": redis, "outcomes": outcomes, "command": command, "resumed": resumed}


def _refuse(monkeypatch: pytest.MonkeyPatch, which: str) -> str:
    """Make one of the two checks refuse; the reason it gives."""
    if which == "UserGrantRefused":
        monkeypatch.setattr("motet.core.security.user_grant_check.check_command_grant", lambda _c: GRANT)
        return GRANT
    reason = "a seat may send the platform worker only seat requests, not core.tool_execution"
    monkeypatch.setattr(command_tasks, "_seat_request_refusal", lambda _c: reason)
    return reason


@pytest.mark.parametrize("which", ["UserGrantRefused", "SeatRequestRefused"])
def test_a_refused_command_stores_its_error_outcome_and_wakes_its_waiter(
    monkeypatch: pytest.MonkeyPatch, world: Dict[str, Any], which: str,
) -> None:
    reason = _refuse(monkeypatch, which)
    monkeypatch.setattr(command_tasks, "current_transport_task_id", lambda: "waiter-1")
    command = world["command"]

    answer = command_tasks._process_distributed_command_body("{}", worker_id="core_w1")

    assert answer["status"] == "error" and answer["error_type"] == which and answer["error"] == reason
    stored = world["outcomes"].stored[command.command_id]
    assert stored["error_type"] == which and stored["error"] == reason
    assert stored["tenant_id"] == TENANT and stored["command_type"] == "core.tool_execution"
    assert world["redis"].lrange(tc.result_wake_key("waiter-1", TENANT), 0, -1), "the waiter was not woken"
    assert world["resumed"] == [command.command_id]


def test_the_caller_reads_the_grant_refusal_not_a_lost_command(
    monkeypatch: pytest.MonkeyPatch, world: Dict[str, Any],
) -> None:
    """On dev-ovh the caller read "hard-killed or lost before wait outcome was stored"."""
    from motet.core.workers.routing import worker_communicator as wc

    _refuse(monkeypatch, "UserGrantRefused")
    redis, command = world["redis"], world["command"]
    monkeypatch.setattr(command, "serialize_for_transport", lambda **_k: "{}")
    monkeypatch.setattr(wc, "reclaim_if_unroutable", lambda *_a: None)
    runs: List[Any] = []

    def _worker() -> None:
        key = tc.waiter_registry_key(command.command_id, tenant_id=TENANT)
        for _ in range(400):
            if "transport-1" in redis.smembers(key):
                break
            worker_sleep(0.005)
        monkeypatch.setattr(command_tasks, "current_transport_task_id", lambda: "transport-1")
        command_tasks._process_distributed_command_body("{}", worker_id="core_w1")

    with WorkerExecutor(max_workers=1) as pool:

        def _enqueue(_command_data: str, *, queue_name: str) -> str:
            runs.append(pool.submit(_worker))
            return "transport-1"

        monkeypatch.setattr("motet.core.workers.taskiq_app.enqueue_process_command", _enqueue)
        started = time.monotonic()
        result = wc.WorkerCommunicator().send_command({"worker_id": "core_w1"}, command)
        runs[0].result(timeout=5)

    assert time.monotonic() - started < 5
    assert result["status"] == "error", result
    assert result["error_type"] == "UserGrantRefused"
    assert GRANT in result["error"]
    assert "lost before wait outcome" not in result["error"]


def test_a_refusal_whose_outcome_cannot_be_stored_is_logged_and_answered_once(
    monkeypatch: pytest.MonkeyPatch, world: Dict[str, Any],
) -> None:
    """One answer: the store failure is logged and the transport's own hook answers the waiter,
    not a second, different envelope from the outer error handler."""
    from structlog.testing import capture_logs

    _refuse(monkeypatch, "UserGrantRefused")
    monkeypatch.setattr(command_tasks, "current_transport_task_id", lambda: "waiter-1")

    def _down(*_a: Any, **_k: Any) -> None:
        raise ConnectionError("valkey down")

    monkeypatch.setattr(command_tasks, "persist_command_wait_outcome", _down)
    monkeypatch.setattr(command_tasks, "logger", __import__("structlog").get_logger("motet.core.workers.command_tasks"))
    with capture_logs() as logs:
        answer = command_tasks._process_distributed_command_body("{}", worker_id="core_w1")
    assert answer["error_type"] == "UserGrantRefused"
    events = [line["event"] for line in logs]
    assert "process_distributed_command_error_outcome_store_failed" in events
    assert "process_distributed_command_failed" not in events
    assert world["resumed"] == []  # nothing stored, nothing for a parent to read

