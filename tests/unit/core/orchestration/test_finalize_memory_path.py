"""
Motet - Finalize turn memory write and its path cost, end to end (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-04

Description:
    ``core.finalize_turn`` writes the turn's transcript row (the user's
    message and the reply) through ``motet.memory.store_row``, which runs
    ``core.memory_store``'s body inline on the worker, then dispatches one
    ``core.memory_after_turn`` (``motet.dispatch`` routes and enqueues it in
    the caller). The path test counts what the turn waits
    for: command round trips through the invoker (none), enqueued commands
    (one, ``core.memory_after_turn``) and Valkey round trips (a pipeline is
    one). It also checks the rows: one ``conversation_transcript`` and no
    reply copy. ``store_row`` keeps the command's checks (scope, principal
    facts, a ``conversation_id`` that is not this conversation's is
    dropped, a principal fact written in the second person) and is a ``core.memory_store`` call inside a resumable body.
    ``motet.memory.store`` writes the person's fact in the second person.

Dependencies:
    - tests.fixtures.memory_redis: in-memory Valkey behind the real RedisStore
    - motet.core.commands.context: MotetContext, its memory helper and ``dispatch``
    - motet.core.commands.builtin.memory: core.memory_store
    - motet.core.orchestration.turn.phases: finalize_turn

Usage:
    pytest tests/unit/core/orchestration/test_finalize_memory_path.py -q

Notes:
    - The invoker is replaced by one that counts and refuses
      ``execute_command`` (a command round trip), the Taskiq enqueue by a
      list, and routing by a router that always picks ``w-1``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable, List
from unittest.mock import patch

import pytest

from motet.core.commands.builtin import memory as memory_commands
from motet.core.commands.command_data_classes import FinalizeTurnData
from motet.core.commands.context import MotetContext
from motet.core.memory.manager import MemoryManager
from motet.core.memory.redis_store import RedisStore
from motet.core.orchestration.turn import phases
from motet.core.types import Message
from tests.fixtures.memory_redis import MemoryRedis

IDS = dict(tenant_id="acme", principal_id="ada", project_id="default", conversation_id="conv-a")
REPLY = "Got it, you are vegetarian."


class CountingRedis(MemoryRedis):
    """MemoryRedis that counts round trips: each top-level command, and each pipeline ``execute``, is one."""

    def __init__(self) -> None:
        super().__init__()
        self.round_trips = 0
        self._depth = 0

    def pipeline(self, transaction: bool = True) -> Any:
        pipe = super().pipeline(transaction)
        execute = pipe.execute

        def counted() -> List[Any]:
            self.round_trips += 1
            self._depth += 1
            try:
                return execute()
            finally:
                self._depth -= 1

        pipe.execute = counted
        return pipe


def _counted(method: Callable[..., Any]) -> Callable[..., Any]:
    def wrapper(self: CountingRedis, *args: Any, **kwargs: Any) -> Any:
        if self._depth == 0:
            self.round_trips += 1
        self._depth += 1
        try:
            return method(self, *args, **kwargs)
        finally:
            self._depth -= 1

    return wrapper


for _name in dir(MemoryRedis):
    if not _name.startswith("_") and _name != "pipeline" and callable(getattr(MemoryRedis, _name)):
        setattr(CountingRedis, _name, _counted(getattr(MemoryRedis, _name)))


class _RefusingInvoker:
    """Counts command round trips; the finalize path must make none."""

    def __init__(self) -> None:
        self.commands: List[str] = []

    def execute_command(self, command: Any, *_a: Any, **_k: Any) -> Any:
        self.commands.append(command.get_command_type())
        raise AssertionError(f"finalize_turn waited on a command round trip: {command.get_command_type()}")


class _Router:
    def route_command(self, cmd: Any, *_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(selected_worker={"worker_id": "w-1"}, error=None, strategy_used="test")


@pytest.fixture
def worker() -> SimpleNamespace:
    redis = CountingRedis()
    template = RedisStore(redis, project_id="default", tenant_id="_stack")
    template._r = redis
    stack = SimpleNamespace(config=None, memory=template, vector=None)
    manager = MemoryManager(stack)
    worker_context = {"memory_manager": manager, "stack": stack, "worker_router": _Router()}
    turn = MotetContext(worker_context=worker_context, task_id="task-1", **IDS)
    turn.redis = redis
    manager._get_motet_context_best_effort = lambda: turn
    invoker = _RefusingInvoker()
    enqueued: List[dict] = []

    with patch("motet.core.workers.invoker_context.get_distributed_invoker", return_value=invoker), \
            patch("motet.core.workers.taskiq_app.enqueue_process_commands", side_effect=enqueued.extend), \
            patch("motet.core.conversations.ownership.authorize_motet_conversation_access", lambda *_a, **_k: None):
        yield SimpleNamespace(turn=turn, manager=manager, redis=redis, invoker=invoker, enqueued=enqueued,
                              kv=lambda: manager._scoped_kv_store(turn))


def test_finalize_waits_on_no_command_and_enqueues_the_memory_work(worker: SimpleNamespace) -> None:
    data = FinalizeTurnData(messages=[Message(role="user", content="I'm vegetarian")],
                            assistant_response=REPLY, store_conversation=True, update_memory=True,
                            root_turn=True, transcript_sequence=1)
    worker.redis.round_trips = 0
    with patch.object(phases, "get_motet_context", return_value=worker.turn):
        result = phases.finalize_turn.__wrapped__(data)

    assert result["canonical_transcript_stored"] is True, result
    assert result["memory_background"]["dispatched"] is True, result
    assert worker.invoker.commands == []
    assert [job["queue_name"] for job in worker.enqueued] == ["acme:worker.w-1"]
    assert '"core.memory_after_turn"' in worker.enqueued[0]["command_data"]
    # No tool ran, so no tool invocation read: commit claim, lock, transcript row (one pipeline), claim written,
    # lock released.
    assert worker.redis.round_trips == 5, worker.redis.round_trips

    rows = worker.kv().all()
    assert [m.type for m in rows] == ["conversation_transcript"]
    assert rows[0].conversation_id == "conv-a"


def test_a_turn_that_called_a_tool_reads_its_tool_invocations(worker: SimpleNamespace) -> None:
    data = FinalizeTurnData(messages=[Message(role="user", content="What time is it?")],
                            assistant_response=REPLY, store_conversation=True, update_memory=False,
                            root_turn=True, transcript_sequence=1,
                            tool_summaries=[{"name": "core.current_time", "status": "success"}])
    worker.redis.round_trips = 0
    with patch.object(phases, "get_motet_context", return_value=worker.turn):
        result = phases.finalize_turn.__wrapped__(data)
    assert result["canonical_transcript_stored"] is True, result
    # The tool invocations read comes back with the rest.
    assert worker.redis.round_trips == 6, worker.redis.round_trips


def test_a_failed_dispatch_is_logged_and_the_turn_completes(worker: SimpleNamespace) -> None:
    data = FinalizeTurnData(messages=[Message(role="user", content="I'm vegetarian")],
                            assistant_response=REPLY, store_conversation=True, update_memory=True,
                            root_turn=True, transcript_sequence=1)
    with patch.object(phases, "get_motet_context", return_value=worker.turn), \
            patch("motet.core.workers.taskiq_app.enqueue_process_commands",
                  side_effect=ConnectionError("valkey down")), \
            patch("motet.core.commands.builtin.memory_extraction.logger") as log:
        result = phases.finalize_turn.__wrapped__(data)

    assert result["canonical_transcript_stored"] is True
    assert result["memory_background"]["dispatched"] is False and "error" in result["memory_background"]
    assert worker.enqueued == []
    (call,) = [c for c in log.error.call_args_list if c.args[0] == "memory_after_turn_failed"]
    assert call.kwargs["stage"] == "dispatch"


def test_store_row_keeps_the_commands_checks(worker: SimpleNamespace) -> None:
    worker.turn.memory.store_row("scratch", "note")
    worker.turn.memory.store_row("I'm vegetarian", "note", long_term=True)
    worker.turn.memory.store_row("a note in this chat", "note", metadata={"conversation_id": "conv-other"})
    with pytest.raises(ValueError, match="project facts"):
        worker.turn.memory.store_row("everyone", "note", scope="global")

    rows = {m.content: m for m in worker.kv().all()}
    assert rows["scratch"].scope_type == "conversation" and rows["scratch"].conversation_id == "conv-a"
    # A principal fact is written to the person: "I'm vegetarian" is stored as "You are vegetarian".
    assert rows["You are vegetarian"].scope_type == "principal" and rows["You are vegetarian"].conversation_id is None
    assert rows["a note in this chat"].scope_type == "conversation"
    assert rows["a note in this chat"].conversation_id == "conv-a"
    assert worker.invoker.commands == []


def test_store_row_inside_a_resumable_body_is_a_journaled_command(worker: SimpleNamespace) -> None:
    calls: List[Any] = []
    with patch.object(MotetContext, "_continuation_state", lambda self: object()), \
            patch.object(MotetContext, "do", lambda self, cmd, data=None, **_k: calls.append((cmd, data)) or
                         {"memory_id": "m-1", "stored": True}):
        out = worker.turn.memory.store_row("Canonical transcript for replay.", "conversation_transcript")

    assert out == {"memory_id": "m-1", "stored": True}
    ((cmd, data),) = calls
    assert cmd is memory_commands.memory_store and data.type == "conversation_transcript"
    assert worker.kv().all() == []


def test_motet_memory_store_writes_the_persons_fact_in_the_second_person(worker: SimpleNamespace) -> None:
    def _do(self: Any, command: Any, data: Any = None, **_kw: Any) -> Any:
        with patch.object(memory_commands, "get_motet_context", return_value=worker.turn):
            return command.__wrapped__(data)

    with patch("motet.core.bundles.permissions.require"), patch.object(MotetContext, "do", _do):
        out = worker.turn.memory.store("The user is vegetarian", kind="preference", source="user_stated")

    row = worker.kv().get(out.id)
    assert row.content == "You are vegetarian"
    assert row.type == "fact" and row.scope_type == "principal" and row.fact.created_by == "core.memory_store"
