"""
Motet - A schedule fire's outcome: one that does not decrypt never runs twice, a failed target is a failed run

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    A fire reads its target's stored outcome (one command id per due time)
    before it runs the target. These tests drive ``imf.commands.schedule``
    against a real sealed outcome in the command store and the real
    schedule manager:

    - an outcome sealed for another command (wrong AAD) or under a key that
      no longer opens it (wrong key) means the target ran: the fire is
      recorded failed with ``record_unreadable``, the one-time schedule ends
      FAILED (off the due set), and a second fire of the same due time is
      skipped; the target never runs;
    - the outcome is read under the target's tenant and project: one sealed
      for another project under the fire's command id does not open, and is
      treated as unreadable, never as this fire's outcome;
    - an outage reading the outcome records a retryable failure without
      running the target; once the store answers, the refire reads the
      earlier run's outcome and records it, still without running it;
    - a target that ran and failed is a failed run: the transport's
      ``completed`` says only that the command ended, and the command's own
      envelope says it failed. The schedule keeps the target's error and a
      one-time schedule ends FAILED, on the run and on a refire that reads
      the earlier run's outcome.

Dependencies:
    - motet.core.workers.schedule_tasks: schedule_distributed_command, fire_command_id
    - tests.fixtures.sealed_command_store: real envelopes that do not open
    - tests.unit.core.test_schedule_storage: the plaintext sealing stand-in for schedule rows

Usage:
    pytest tests/unit/workers/test_schedule_fire_unreadable_outcome.py -q
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.commands.distributed import ScheduleType
from motet.core.orchestration.scheduling import due
from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
from motet.core.orchestration.scheduling.models import ScheduleMetadata, ScheduleStatus
from motet.core.orchestration.scheduling.storage import ScheduleStorage
from motet.core.workers import schedule_tasks
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import SealedCommandStore
from tests.unit.core.test_schedule_storage import _open, _seal

pytestmark = pytest.mark.unit

DUE = datetime.now(timezone.utc) - timedelta(seconds=5)


@pytest.fixture
def redis() -> MemoryRedis:
    return MemoryRedis()


@pytest.fixture
def manager(redis: MemoryRedis) -> ScheduledCommandManager:
    storage = ScheduleStorage.__new__(ScheduleStorage)
    storage._record = None
    storage._redis = redis
    storage._encryption_service = None
    storage._encrypt_sensitive_fields = _seal
    storage._decrypt_sensitive_fields = _open
    built = ScheduledCommandManager.__new__(ScheduledCommandManager)
    built.storage = storage
    schedule = ScheduleMetadata(schedule_id="s1", command_id="c1", command_type="core.tool_execution",
                                schedule_type=ScheduleType.DELAYED, tenant_id="acme", project_id="default",
                                scheduled_at=DUE, next_execution_at=DUE, status=ScheduleStatus.ACTIVE,
                                created_by="u-1", made_by="u-1", max_consecutive_failures=5, metadata={})
    assert storage.store_schedule(schedule)
    redis.zrem(due.DUE_KEY, "s1")  # the delayed check took it off before sending the fire
    return built


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> SealedCommandStore:
    sealed = SealedCommandStore()
    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
                        lambda: sealed.manager)
    return sealed


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch, manager: ScheduledCommandManager) -> List[str]:
    """The targets the fire ran (it must run none)."""
    runs: List[str] = []
    monkeypatch.setattr(schedule_tasks, "ScheduledCommandManager", lambda: manager)

    def _deserialize(data_json: str, command_type: str, tenant_id: str) -> Any:
        envelope = json.loads(data_json)["envelope"]
        return SimpleNamespace(command_id=envelope["command_id"], get_command_type=lambda: command_type,
                               distributed_context=SimpleNamespace(tenant_id="acme",
                                                                   project_id=envelope["project_id"]))

    def _invoker() -> Any:
        return SimpleNamespace(execute_command=lambda command: runs.append(command.command_id) or {"status": "completed"})

    monkeypatch.setattr(schedule_tasks, "_deserialize_scheduled", _deserialize)
    monkeypatch.setattr("motet.core.workers.invoker_context.get_distributed_invoker", _invoker)
    monkeypatch.setattr("motet.core.workers.tasks._create_worker_context", lambda: {})
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.mint_for", lambda command, **_k: None)
    monkeypatch.setattr("motet.core.orchestration.scheduling.owner_roles.owner_roles", lambda *_a: [])  # no identity provider here
    return runs


def _fire() -> Dict[str, Any]:
    data = json.dumps({"schedule_id": "s1", "tenant_id": "acme", "due_at": DUE.isoformat(), "one_time": True,
                       "command_data": {"x": 1}, "distributed_context": {"tenant_id": "acme"}})
    task = schedule_tasks.schedule_distributed_command
    return getattr(task, "original_func", task)(data)


FIRE_ID = schedule_tasks.fire_command_id("s1", DUE.isoformat())
OUTCOME = {"status": "completed", "command_id": FIRE_ID, "result": {"status": "success", "data": {}}}


@pytest.mark.parametrize("spoil", ["wrong_aad", "wrong_key"])
def test_an_unreadable_outcome_fails_the_fire_and_never_runs_the_target(
        spoil: str, store: SealedCommandStore, manager: ScheduledCommandManager, redis: MemoryRedis,
        ran: List[str]) -> None:
    if spoil == "wrong_aad":
        store.put_outcome("another-fire", OUTCOME)
        store.misplace("outcome", "another-fire", FIRE_ID)
    else:
        store.put_outcome(FIRE_ID, OUTCOME)
        store.rekey()

    answer = _fire()
    assert answer["status"] == "error" and answer["reason"] == "outcome_unreadable"
    schedule = manager.get_schedule("s1")
    assert schedule.status == ScheduleStatus.FAILED and "record_unreadable" in schedule.last_error
    assert redis.zscore(due.DUE_KEY, "s1") is None  # never due again

    # The same fire delivered again (a redelivery, a reclaim) does not run it either.
    assert _fire()["status"] == "skipped"
    assert ran == []


def test_an_outcome_sealed_for_another_project_is_unreadable_not_this_fires(
        store: SealedCommandStore, manager: ScheduledCommandManager, ran: List[str]) -> None:
    store.put_outcome(FIRE_ID, OUTCOME, project="another-project")

    answer = _fire()
    assert answer["status"] == "error" and answer["reason"] == "outcome_unreadable"
    assert ran == []


def test_an_outage_on_the_check_does_not_run_the_target_and_the_retry_reads_the_earlier_run(
        store: SealedCommandStore, manager: ScheduledCommandManager, redis: MemoryRedis, ran: List[str]) -> None:
    store.put_outcome(FIRE_ID, OUTCOME)  # an earlier run of this fire finished
    store.outage()

    answer = _fire()
    assert answer["status"] == "error" and answer["reason"] == "outcome_check_failed"
    schedule = manager.get_schedule("s1")
    assert schedule.status == ScheduleStatus.ACTIVE and "Failed to fetch KEK" in schedule.last_error
    assert redis.zscore(due.DUE_KEY, "s1") is not None  # due again at its own time: same command id

    store.keys.down = False
    answer = _fire()
    assert answer["status"] == "skipped" and answer["reason"] == "already_ran"
    assert manager.get_schedule("s1").status == ScheduleStatus.COMPLETED
    assert ran == []


def test_with_no_stored_outcome_the_fire_runs_its_target_once(
        store: SealedCommandStore, manager: ScheduledCommandManager, ran: List[str]) -> None:
    assert _fire()["status"] == "success"
    assert ran == [FIRE_ID]


REFUSED = {"type": "AgentNotOnSurfaceError", "message": "Agent sales.assistant is not allowed on surface demo_chat."}
FAILED_OUTCOME = {"status": "completed", "command_id": FIRE_ID, "result": {"status": "error", "error": REFUSED}}


@pytest.mark.parametrize("outcome, error", [
    ({"status": "completed", "result": {"status": "success", "data": {}}}, None),
    ({"status": "completed", "result": {"status": "partial_success", "data": {}}}, None),
    ({"status": "completed", "result": {"status": "completed", "step_results": {}}}, None),  # a domain payload
    ({"status": "completed"}, None),
    ({"status": "success", "result": "done"}, None),
    (FAILED_OUTCOME, "AgentNotOnSurfaceError: Agent sales.assistant is not allowed on surface demo_chat."),
    ({"status": "completed", "result": {"status": "error", "error": "the tool timed out"}}, "the tool timed out"),
    ({"status": "error", "error": {"type": "ValueError", "message": "ValueError: bad input"}}, "ValueError: bad input"),
    ({"status": "failed", "error": "no worker"}, "no worker"),
    ({"status": "failed"}, "the target failed"),
])
def test_a_targets_error_is_read_from_its_own_envelope(outcome: Dict[str, Any], error: Any) -> None:
    assert schedule_tasks._target_error(outcome) == error


def test_a_target_that_ran_and_failed_is_a_failed_run(
        store: SealedCommandStore, manager: ScheduledCommandManager, redis: MemoryRedis, ran: List[str],
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "motet.core.workers.invoker_context.get_distributed_invoker",
        lambda: SimpleNamespace(execute_command=lambda command: ran.append(command.command_id) or dict(FAILED_OUTCOME)))

    answer = _fire()
    assert answer["status"] == "error" and ran == [FIRE_ID]
    schedule = manager.get_schedule("s1")
    assert schedule.status == ScheduleStatus.FAILED and schedule.consecutive_failures == 1
    assert schedule.last_error == "AgentNotOnSurfaceError: Agent sales.assistant is not allowed on surface demo_chat."
    assert schedule.execution_count == 0
    assert redis.zscore(due.DUE_KEY, "s1") is None  # its target is never run twice, so it is never due again


def test_a_refire_reads_an_earlier_run_that_failed_as_a_failed_run(
        store: SealedCommandStore, manager: ScheduledCommandManager, redis: MemoryRedis, ran: List[str]) -> None:
    store.put_outcome(FIRE_ID, FAILED_OUTCOME)  # an earlier run of this fire finished, and its target failed

    answer = _fire()
    assert answer["status"] == "skipped" and answer["reason"] == "already_ran"
    schedule = manager.get_schedule("s1")
    assert schedule.status == ScheduleStatus.FAILED and "not allowed on surface demo_chat" in schedule.last_error
    assert redis.zscore(due.DUE_KEY, "s1") is None
    assert ran == []
