"""
Motet - A failing command's caller reads its error

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    A command that raises gives up, and a command that gives up cancels its
    own cancel scope so its subtree stops. The scope cancel wakes every
    waiter registered under that scope, the command's own caller included.
    These tests hold the order that keeps both promises: the decorator
    defers the cancel, the task layer stores the error outcome and signals
    the waiter, and only then cancels the scope. The caller reads the
    command's error type and message; a parked descendant under the same
    scope is still cancelled. When a worker cancels before its outcome is
    stored, the caller still reads the error: it waits a short grace for the
    outcome, and without one answers ``command_failed`` with the type the
    cancel reason records (never its message: the reason is kept in clear). An outcome that is stored but does
    not decrypt (wrong AAD, wrong key) answers ``command_failed`` with
    ``RecordUnreadable`` (``record_unreadable`` to a client), never "outcome
    not found".

Dependencies:
    - tests.fixtures.memory_redis: one in-memory Redis behind every client
    - motet.core.distributed.task_control: scopes, waiters, deferred cancel
    - motet.core.workers.command_tasks: ``persist_command_wait_outcome``
    - motet.core.workers.routing.worker_communicator: the real wait path

Usage:
    pytest tests/unit/core/distributed/test_command_error_reaches_caller.py -q

Notes:
    - The worker side runs the decorated body (``_do_execute``) and then
      ``persist_command_wait_outcome`` with the waiter's transport id: the two
      steps ``imf.commands.process`` takes around a command.
    - ``cmd:outcome`` storage is a dict here (it encrypts with the tenant key
      against a real store); every cancel, waiter and wake key is MemoryRedis.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
from pydantic import Field

from motet import motet
from motet.core.commands.base_command_data import BaseCommandData
from motet.core.commands.response_models import parse_command_envelope
from motet.core.distributed import task_control as tc
from motet.core.tenancy.tenant_status import TenantDisabledError
from motet.core.workers.command_tasks import persist_command_wait_outcome
from motet.core.workers.concurrency_primitives import WorkerExecutor, worker_sleep
from tests.fixtures.memory_redis import MemoryRedis, pin_redis_manager

TENANT = "acme"
TASK_ID = "task-error-1"
ERROR_MESSAGE = str(TenantDisabledError(TENANT))


class _SeatData(BaseCommandData):
    tenant: str = Field(default=TENANT, description="Tenant whose seat is asked for")


@motet.command()
def _ensure_seat_for_disabled_tenant(data: _SeatData) -> dict:
    raise TenantDisabledError(data.tenant)


class _Outcomes:
    """``cmd:outcome`` as a dict; records whether the scope was cancelled at store time."""

    def __init__(self, redis: MemoryRedis, scopes: List[str]) -> None:
        self._redis = redis
        self._scopes = scopes
        self.stored: Dict[str, Dict[str, Any]] = {}
        self.cancelled_at_store: Optional[bool] = None

    def store_command_wait_outcome(self, *, command_id: str, envelope: Dict[str, Any], **_: Any) -> str:
        self.cancelled_at_store = tc.is_cancelled(self._scopes, tenant_id=TENANT)
        self.stored[command_id] = envelope
        return f"{TENANT}:cmd:outcome:{command_id}"

    def retrieve_command_wait_outcome(self, command_id: str, **_: Any) -> Dict[str, Any]:
        return self.stored[command_id]


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    memory = MemoryRedis()
    pin_redis_manager(monkeypatch, memory)
    return memory


def _root_command() -> Any:
    command = _ensure_seat_for_disabled_tenant(
        data=_SeatData(), task_id=TASK_ID, tenant_id=TENANT, principal_id="platform"
    )
    ctx = command.distributed_context
    assert ctx.own_cancel_scope == command.command_id
    assert ctx.cancel_scopes == [TASK_ID, command.command_id]
    return command


def _use_outcomes(monkeypatch: pytest.MonkeyPatch, outcomes: _Outcomes) -> None:
    monkeypatch.setattr(
        "motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
        lambda *_a, **_k: outcomes,
    )


def _run_on_worker(command: Any, waiter_id: str) -> None:
    """The task layer's two steps: run the body, then store + signal the outcome."""
    raw = command._do_execute({})
    persist_command_wait_outcome(
        command,
        {
            "status": "completed",
            "result": raw,
            "command_id": command.command_id,
            "command_type": command.get_command_type(),
            "task_id": waiter_id,
            "tenant_id": TENANT,
        },
        waiter_id=waiter_id,
    )


def _wait_until_registered(redis: MemoryRedis, scope: str, waiter_id: str) -> None:
    key = tc.waiter_registry_key(scope, tenant_id=TENANT)
    for _ in range(400):
        if waiter_id in redis.smembers(key):
            return
        worker_sleep(0.005)
    raise AssertionError(f"waiter {waiter_id} never registered under {scope}")


def _wait(scopes: List[str], waiter_id: str) -> tc.CommandWaitResult:
    return tc.wait_for_command_outcome(
        TASK_ID, waiter_id, timeout_seconds=5, cancel_scopes=scopes, tenant_id=TENANT
    )


def test_the_body_defers_its_scope_cancel_until_the_outcome_is_stored(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = _root_command()
    scopes = command.distributed_context.cancel_scopes
    outcomes = _Outcomes(redis, scopes)
    _use_outcomes(monkeypatch, outcomes)

    raw = command._do_execute({})
    assert parse_command_envelope(raw).status == "error"
    assert tc.is_cancelled(scopes, tenant_id=TENANT) is False

    persist_command_wait_outcome(
        command,
        {"status": "completed", "result": raw, "command_id": command.command_id, "tenant_id": TENANT},
        waiter_id="transport-root",
    )
    assert outcomes.cancelled_at_store is False
    assert tc.is_cancelled([command.command_id], tenant_id=TENANT) is True
    assert tc.is_cancelled([TASK_ID], tenant_id=TENANT) is True
    control = tc.peek_task_control(command.command_id, tenant_id=TENANT)
    assert control is not None and control["source"] == "command_error"
    # The cancel runs once.
    assert tc.cancel_deferred_own_scope(command) is False


def test_a_parked_caller_reads_the_error_and_the_subtree_is_cancelled(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = _root_command()
    scopes = list(command.distributed_context.cancel_scopes)
    outcomes = _Outcomes(redis, scopes)
    _use_outcomes(monkeypatch, outcomes)

    with WorkerExecutor(max_workers=2) as pool:
        caller = pool.submit(_wait, scopes, "transport-root")
        # The command's child is parked on a grandchild that never answers.
        descendant = pool.submit(_wait, scopes, "transport-grandchild")
        _wait_until_registered(redis, command.command_id, "transport-root")
        _wait_until_registered(redis, command.command_id, "transport-grandchild")

        _run_on_worker(command, "transport-root")

        assert caller.result(timeout=5).outcome == "completed"
        cancelled = descendant.result(timeout=5)

    assert cancelled.outcome == "cancelled"
    assert cancelled.cancelled_scope in scopes
    envelope = parse_command_envelope(outcomes.stored[command.command_id]["result"])
    assert envelope.status == "error"
    assert envelope.error is not None
    assert envelope.error.type == "TenantDisabledError"
    assert envelope.error.message == ERROR_MESSAGE


@pytest.mark.parametrize("fan_in", [False, True], ids=["unary", "fan_in"])
def test_a_caller_that_arrives_after_both_wakes_still_reads_the_error(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch, fan_in: bool
) -> None:
    command = _root_command()
    scopes = list(command.distributed_context.cancel_scopes)
    _use_outcomes(monkeypatch, _Outcomes(redis, scopes))
    tc.register_command_waiter(TASK_ID, "transport-root", scopes=scopes, tenant_id=TENANT)

    _run_on_worker(command, "transport-root")

    # Both wake lists hold an entry; BLPOP would pop the cancel first.
    assert redis.lrange(tc.cancel_wake_key("transport-root", TENANT), 0, -1)
    assert redis.lrange(tc.result_wake_key("transport-root", TENANT), 0, -1)
    if not fan_in:
        assert _wait(scopes, "transport-root").outcome == "completed"
        return
    waited = tc.wait_for_command_outcomes(
        TASK_ID, ["transport-root", "transport-other"],
        timeout_seconds=1, cancel_scopes=scopes, tenant_id=TENANT,
    )
    assert waited["transport-root"].outcome == "completed"
    assert waited["transport-other"].outcome == "cancelled"


def test_the_communicator_hands_its_caller_the_commands_error(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.workers.routing import worker_communicator as wc

    command = _root_command()
    scopes = list(command.distributed_context.cancel_scopes)
    _use_outcomes(monkeypatch, _Outcomes(redis, scopes))
    monkeypatch.setattr(command, "serialize_for_transport", lambda **_k: "{}")
    monkeypatch.setattr(wc, "reclaim_if_unroutable", lambda *_a: None)

    worker_runs: List[Any] = []

    with WorkerExecutor(max_workers=1) as pool:

        def _enqueue(_command_data: str, *, queue_name: str) -> str:
            def _worker() -> None:
                _wait_until_registered(redis, command.command_id, "transport-root")
                _run_on_worker(command, "transport-root")

            worker_runs.append(pool.submit(_worker))
            return "transport-root"

        monkeypatch.setattr("motet.core.workers.taskiq_app.enqueue_process_command", _enqueue)
        result = wc.WorkerCommunicator().send_command({"worker_id": "platform-1"}, command)
        worker_runs[0].result(timeout=5)

    assert result["status"] == "completed", result
    envelope = parse_command_envelope(result["result"]["result"])
    assert envelope.error is not None
    assert envelope.error.type == "TenantDisabledError"
    assert envelope.error.message == ERROR_MESSAGE
    assert tc.is_cancelled([command.command_id], tenant_id=TENANT) is True


def _send_with_worker(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch, command: Any, worker: Any) -> Dict[str, Any]:
    from motet.core.workers.routing import worker_communicator as wc

    monkeypatch.setattr(command, "serialize_for_transport", lambda **_k: "{}")
    monkeypatch.setattr(wc, "reclaim_if_unroutable", lambda *_a: None)
    runs: List[Any] = []
    with WorkerExecutor(max_workers=1) as pool:

        def _enqueue(_command_data: str, *, queue_name: str) -> str:
            runs.append(pool.submit(worker))
            return "transport-root"

        monkeypatch.setattr("motet.core.workers.taskiq_app.enqueue_process_command", _enqueue)
        result = wc.WorkerCommunicator().send_command({"worker_id": "seat-1"}, command)
        runs[0].result(timeout=5)
    return result


@pytest.mark.parametrize("how", ["wrong_aad", "wrong_key"])
def test_an_outcome_that_does_not_open_is_record_unreadable_not_not_found(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The command ran and stored an outcome the caller cannot open: never "outcome not found"."""
    from motet.core.commands.public_errors import CommandDispatchError, PublicErrorCode, public_error_for
    from tests.fixtures.sealed_command_store import SealedCommandStore

    command = _root_command()
    store = SealedCommandStore()
    _use_outcomes(monkeypatch, store.manager)

    def _worker() -> None:
        _wait_until_registered(redis, command.command_id, "transport-root")
        if how == "wrong_aad":
            store.put_outcome("another-command", {"status": "completed", "result": {}}, tenant=TENANT)
            store.misplace("outcome", "another-command", command.command_id)
        else:
            store.put_outcome(command.command_id, {"status": "completed", "result": {}}, tenant=TENANT)
            store.rekey()
        tc.signal_command_result("transport-root", TENANT)

    result = _send_with_worker(redis, monkeypatch, command, _worker)

    assert result["status"] == "error" and result["error_code"] == "command_failed", result
    assert result["error_type"] == "RecordUnreadable" and "not found" not in result["error"]
    dispatch = CommandDispatchError(result["error"], code=result["error_code"], error_type=result["error_type"])
    assert public_error_for(dispatch).code == PublicErrorCode.RECORD_UNREADABLE


def test_a_cancel_before_the_outcome_still_hands_the_caller_the_error(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The give-up cancel lands before the outcome (a slow store): the caller waits for the outcome."""
    command = _root_command()
    scopes = list(command.distributed_context.cancel_scopes)
    _use_outcomes(monkeypatch, _Outcomes(redis, scopes))

    def _worker() -> None:
        _wait_until_registered(redis, command.command_id, "transport-root")
        raw = command._do_execute({})
        tc.cancel_deferred_own_scope(command)
        worker_sleep(0.2)
        persist_command_wait_outcome(
            command,
            {"status": "completed", "result": raw, "command_id": command.command_id, "tenant_id": TENANT},
            waiter_id="transport-root",
        )

    result = _send_with_worker(redis, monkeypatch, command, _worker)

    assert result["status"] == "completed", result
    envelope = parse_command_envelope(result["result"]["result"])
    assert envelope.error is not None and envelope.error.type == "TenantDisabledError"


def test_a_cancel_with_no_outcome_answers_command_failed_not_cancelled(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The outcome store failed (the cancel still runs): the answer is the error type from the cancel reason."""
    from motet.core.workers.routing import worker_communicator as wc

    monkeypatch.setattr(wc, "COMMAND_ERROR_OUTCOME_GRACE_SECONDS", 0.2)
    command = _root_command()
    scopes = list(command.distributed_context.cancel_scopes)
    _use_outcomes(monkeypatch, _Outcomes(redis, scopes))

    def _worker() -> None:
        _wait_until_registered(redis, command.command_id, "transport-root")
        command._do_execute({})
        tc.cancel_deferred_own_scope(command)

    result = _send_with_worker(redis, monkeypatch, command, _worker)

    assert result["status"] == "error"
    assert result["error_code"] == "command_failed"
    assert result["error_type"] == "TenantDisabledError"
    # The cancel reason is stored and streamed in clear: it names the type, never the message.
    assert "TenantDisabledError" in result["error"] and ERROR_MESSAGE not in result["error"]
    assert "cancelled" not in result["error"].lower()


def test_an_operator_cancel_is_still_a_cancellation(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop (any cancel whose source is not command_error) stays task_cancelled."""
    command = _root_command()
    scopes = list(command.distributed_context.cancel_scopes)
    _use_outcomes(monkeypatch, _Outcomes(redis, scopes))

    def _worker() -> None:
        _wait_until_registered(redis, command.command_id, "transport-root")
        tc.request_task_cancel(TASK_ID, reason="stopped", principal_id="p", source="api", tenant_id=TENANT)

    result = _send_with_worker(redis, monkeypatch, command, _worker)

    assert result["status"] == "error"
    assert result["error_code"] == "task_cancelled"
