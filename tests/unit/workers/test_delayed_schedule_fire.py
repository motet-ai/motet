"""
Motet - Delayed schedule fire tests: the check never pre-empts the fire

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    The delayed check takes the schedule off the due set and enqueues a
    fire, keeping it ACTIVE: the fire task (which skips a schedule that is
    not ACTIVE) runs it, and record_execution_result counts and completes
    it (``tests/unit/core/test_schedule_storage.py``). Pins that, and that a
    failed enqueue puts the schedule back on the due set. A fire names its
    due time, so its target has one command id per due time; a one-time
    fire lost with its platform member goes back on its due set, and a
    refire whose target already ran records that run and never runs it
    again.

Dependencies:
    - motet.core.workers.schedule_tasks: check_delayed_schedules

Usage:
    pytest tests/unit/workers/test_delayed_schedule_fire.py -q
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from motet.core.orchestration.scheduling.models import ScheduleMetadata, ScheduleStatus, ScheduleType
from motet.core.workers import schedule_tasks

pytestmark = pytest.mark.unit


class _Storage:
    def __init__(self) -> None:
        self.due = []

    def set_next(self, schedule_id, when):
        self.due.append((schedule_id, when))


def _run_check():
    task = schedule_tasks.check_delayed_schedules
    return getattr(task, "original_func", task)()


def _setup(monkeypatch, enqueue):
    due = datetime.now(timezone.utc) - timedelta(seconds=5)
    schedule = ScheduleMetadata(schedule_id="s1", command_id="c1", command_type="core.tool_execution",
                                schedule_type=ScheduleType.DELAYED, tenant_id="acme", scheduled_at=due,
                                next_execution_at=due, status=ScheduleStatus.ACTIVE, metadata={})
    storage = _Storage()
    manager = SimpleNamespace(get_schedules_ready_for_execution=lambda: [schedule], storage=storage)
    monkeypatch.setattr(schedule_tasks, "ScheduledCommandManager", lambda: manager)
    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda **kw: SimpleNamespace(release_sync=lambda: None))
    monkeypatch.setattr(schedule_tasks, "enqueue_named_task", enqueue)
    return schedule, storage, due


def test_the_check_leaves_the_schedule_active_and_not_due(monkeypatch) -> None:
    sent = []
    schedule, storage, _ = _setup(monkeypatch, lambda task, data, **kw: sent.append(data) or "w1")
    _run_check()
    assert sent and '"tenant_id": "acme"' in sent[0]
    assert storage.due == [("s1", None)]  # off the due set, so the next check does not fire it again
    assert schedule.status == ScheduleStatus.ACTIVE and schedule.execution_count == 0  # counted at its result
    assert schedule.should_execute()


def test_a_failed_enqueue_leaves_it_due(monkeypatch) -> None:
    def _fail(task, data, **kw):
        raise ConnectionError("broker down")

    schedule, storage, due = _setup(monkeypatch, _fail)
    _run_check()
    assert storage.due == [("s1", None), ("s1", due)] and schedule.status == ScheduleStatus.ACTIVE


def test_a_fire_names_its_due_time_and_its_target_has_one_id_per_due_time(monkeypatch) -> None:
    import json

    sent = []
    _schedule, _storage, due = _setup(monkeypatch, lambda task, data, **kw: sent.append(json.loads(data)) or "w1")
    _run_check()
    assert sent[0]["due_at"] == due.isoformat() and sent[0]["one_time"] is True
    first = schedule_tasks.fire_command_id("s1", due.isoformat())
    assert first == schedule_tasks.fire_command_id("s1", due.isoformat())  # a refire's target is the same command
    assert first != schedule_tasks.fire_command_id("s1", (due + timedelta(seconds=1)).isoformat())
    assert schedule_tasks.fire_command_id("s1", None) is None


def _manager_for(schedule, storage):
    return SimpleNamespace(get_schedule=lambda sid, tenant_id=None: schedule if sid == schedule.schedule_id else None,
                           storage=storage)


def test_a_one_time_fire_lost_with_its_member_goes_back_on_its_due_set(monkeypatch) -> None:
    import json

    due = datetime.now(timezone.utc) - timedelta(seconds=5)
    schedule = ScheduleMetadata(schedule_id="s1", command_id="c1", command_type="core.tool_execution",
                                schedule_type=ScheduleType.DELAYED, tenant_id="acme", scheduled_at=due,
                                next_execution_at=None, status=ScheduleStatus.ACTIVE, metadata={})
    storage = _Storage()
    monkeypatch.setattr(schedule_tasks, "ScheduledCommandManager", lambda: _manager_for(schedule, storage))

    def message(**info):
        return {"task_name": "imf.commands.schedule",
                "args": [json.dumps({"schedule_id": "s1", "tenant_id": "acme", "due_at": due.isoformat(), **info})]}

    assert schedule_tasks.refire_lost_fire(message(one_time=True)) == "s1"
    assert storage.due == [("s1", due)]
    # A recurring fire is not put back (its next time was set before it fired).
    assert schedule_tasks.refire_lost_fire(message()) is None
    # Neither is one already due again, or one that ran (its result completed it).
    schedule.next_execution_at = due
    assert schedule_tasks.refire_lost_fire(message(one_time=True)) is None
    schedule.next_execution_at, schedule.status = None, ScheduleStatus.COMPLETED
    assert schedule_tasks.refire_lost_fire(message(one_time=True)) is None
    assert storage.due == [("s1", due)]


def test_the_reclaim_hands_a_lost_fire_to_its_refire(monkeypatch) -> None:
    import json

    from motet.core.distributed import command_reclaim

    seen = []
    monkeypatch.setattr(schedule_tasks, "refire_lost_fire", lambda message: seen.append(message["task_name"]) or "s1")
    fields = {b"data": json.dumps({"task_name": "imf.commands.schedule", "args": ["{}"]}).encode()}
    assert command_reclaim._fail_entry(fields, "lost") is None and seen == ["imf.commands.schedule"]


def test_a_refire_whose_target_already_ran_records_it_and_never_runs_it_again(monkeypatch) -> None:
    import json

    due = datetime.now(timezone.utc) - timedelta(seconds=5)
    schedule = ScheduleMetadata(schedule_id="s1", command_id="c1", command_type="core.tool_execution",
                                schedule_type=ScheduleType.DELAYED, tenant_id="acme", scheduled_at=due,
                                next_execution_at=None, status=ScheduleStatus.ACTIVE, metadata={},
                                created_by="u-1", made_by="u-1")
    recorded = []
    manager = SimpleNamespace(get_schedule=lambda sid, tenant_id=None: schedule,
                              record_execution_result=lambda sid, result, tenant_id=None: recorded.append(result))
    monkeypatch.setattr(schedule_tasks, "ScheduledCommandManager", lambda: manager)
    built = []

    def _deserialize(data_json, command_type, tenant_id):
        envelope = json.loads(data_json)["envelope"]
        built.append(envelope["command_id"])
        return SimpleNamespace(command_id=envelope["command_id"], get_command_type=lambda: command_type,
                               distributed_context=SimpleNamespace(tenant_id="acme",
                                                                   project_id=envelope["project_id"]))

    monkeypatch.setattr(schedule_tasks, "_deserialize_scheduled", _deserialize)
    fire_id = schedule_tasks.fire_command_id("s1", due.isoformat())
    looked_up = []

    def _fire_outcome(cid, tenant_id, project_id):
        looked_up.append((cid, tenant_id, project_id))
        return {"status": "failed", "error": "boom"} if cid == fire_id else None

    monkeypatch.setattr(schedule_tasks, "_fire_outcome", _fire_outcome)
    monkeypatch.setattr("motet.core.workers.invoker_context.get_distributed_invoker",
                        lambda: (_ for _ in ()).throw(AssertionError("the target must not run again")))
    data = json.dumps({"schedule_id": "s1", "tenant_id": "acme", "due_at": due.isoformat(), "one_time": True,
                       "command_data": {"x": 1}, "distributed_context": {"tenant_id": "acme"}})
    task = schedule_tasks.schedule_distributed_command
    answer = getattr(task, "original_func", task)(data)
    assert built == [fire_id] and answer["status"] == "skipped" and answer["reason"] == "already_ran"
    # Read under the target's own tenant and project, the binding its outcome was sealed with.
    assert looked_up == [(fire_id, "acme", "default")]
    # The earlier run failed: that is what is recorded.
    assert len(recorded) == 1 and recorded[0].success is False and recorded[0].error == "boom"
