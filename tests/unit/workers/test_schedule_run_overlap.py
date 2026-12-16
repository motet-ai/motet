"""
Motet - A recurring schedule's runs never overlap

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A recurring schedule's fire holds the schedule's run lock while its
    target runs (``due.acquire_run_lock``, the target's timeout and a
    minute more). A fire that finds the lock held is skipped
    (``last_run_still_running``): its target does not run, and it counts
    as neither a run nor a failure. The lock is released when the run
    ends, whatever it did.

Dependencies:
    - motet.core.workers.schedule_tasks: the fire
    - motet.core.orchestration.scheduling.due: ``acquire_run_lock``
    - tests.unit.core.test_schedule_storage: the plaintext sealing stand-in for schedule rows

Usage:
    pytest tests/unit/workers/test_schedule_run_overlap.py -q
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
from tests.unit.core.test_schedule_storage import _open, _seal

pytestmark = pytest.mark.unit

DUE = datetime.now(timezone.utc) - timedelta(seconds=5)


class _Lock:
    def __init__(self, held: Dict[str, Any]) -> None:
        self.held = held

    def release_sync(self) -> bool:
        self.held["released"] += 1
        return True


@pytest.fixture
def fire(monkeypatch: pytest.MonkeyPatch) -> Any:
    storage = ScheduleStorage.__new__(ScheduleStorage)
    storage._record = None
    storage._redis = MemoryRedis()
    storage._encryption_service = None
    storage._encrypt_sensitive_fields = _seal
    storage._decrypt_sensitive_fields = _open
    manager = ScheduledCommandManager.__new__(ScheduledCommandManager)
    manager.storage = storage
    monkeypatch.setattr(schedule_tasks, "ScheduledCommandManager", lambda: manager)
    monkeypatch.setattr(schedule_tasks, "_deserialize_scheduled", lambda data_json, command_type, tenant_id: SimpleNamespace(
        command_id=json.loads(data_json)["envelope"]["command_id"], get_command_type=lambda: command_type,
        distributed_context=SimpleNamespace(tenant_id="acme", principal_id="u-1", project_id="default",
                                            metadata={}, user_grant=None, cancel_scopes=[])))
    monkeypatch.setattr(schedule_tasks, "_fire_outcome", lambda *args: None)
    monkeypatch.setattr("motet.core.workers.tasks._create_worker_context", lambda: {})
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.mint_for", lambda command, **_k: True)
    monkeypatch.setattr("motet.core.orchestration.scheduling.owner_roles.owner_roles", lambda *_a: [])

    def run(*, held: bool, schedule_type: ScheduleType = ScheduleType.RECURRING) -> Dict[str, Any]:
        storage.store_schedule(ScheduleMetadata(
            schedule_id="s1", command_id="c1", command_type="core.agent_turn", schedule_type=schedule_type,
            interval_seconds=3600 if schedule_type == ScheduleType.RECURRING else None, timeout_seconds=120,
            tenant_id="acme", project_id="default", scheduled_at=DUE, next_execution_at=DUE,
            status=ScheduleStatus.ACTIVE, created_by="u-1", made_by="u-1", metadata={}))
        state: Dict[str, Any] = {"asked": [], "released": 0}

        def acquire(schedule_id: str, *, timeout_seconds: int) -> Any:
            state["asked"].append((schedule_id, timeout_seconds))
            return None if held else _Lock(state)

        monkeypatch.setattr(due, "acquire_run_lock", acquire)
        ran: List[Any] = []
        monkeypatch.setattr("motet.core.workers.invoker_context.get_distributed_invoker", lambda: SimpleNamespace(
            execute_command=lambda command: ran.append(command) or {"status": "completed"}))
        data = json.dumps({"schedule_id": "s1", "tenant_id": "acme", "due_at": DUE.isoformat(),
                           "command_data": {"messages": [{"role": "user", "content": "hi"}]},
                           "distributed_context": {"tenant_id": "acme", "principal_id": "u-1",
                                                   "project_id": "default", "conversation_id": "conv-1"}})
        task = schedule_tasks.schedule_distributed_command
        result = getattr(task, "original_func", task)(data)
        schedule = manager.get_schedule("s1", tenant_id="acme")
        storage._redis = MemoryRedis()
        return {"result": result, "ran": ran, "state": state, "schedule": schedule}

    return run


def test_a_fire_runs_under_the_run_lock_and_releases_it(fire: Any) -> None:
    out = fire(held=False)
    assert out["result"]["status"] == "success" and len(out["ran"]) == 1
    assert out["state"]["asked"] == [("s1", 120)] and out["state"]["released"] == 1


def test_a_fire_while_the_last_run_still_runs_is_skipped_and_counts_nothing(fire: Any) -> None:
    out = fire(held=True)
    assert out["result"]["reason"] == "last_run_still_running" and out["ran"] == []
    assert out["schedule"].execution_count == 0 and out["schedule"].consecutive_failures == 0


def test_a_one_time_schedule_takes_no_run_lock(fire: Any) -> None:
    out = fire(held=True, schedule_type=ScheduleType.DELAYED)
    assert out["result"]["status"] == "success" and out["state"]["asked"] == []
