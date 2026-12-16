"""
Motet - Schedule types end to end

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    Each schedule type, from create to cancel, through the code a real
    schedule runs: created through one of the four create paths
    (``core.schedule``, ``motet.schedules.create``, the
    ``core.schedule_command`` tool, ``POST /api/v1/schedules``), stored in
    the record with its due time, fired by the platform check that owns its
    type (``imf.schedules.delayed_check`` for immediate and delayed,
    ``imf.schedules.recurring_check`` for recurring cron and interval),
    listed by ``core.schedule_list``, and cancelled or deleted by
    ``core.schedule_change``.

    - immediate: ``core.schedule`` dispatches it inline; the delayed check
      also fires it when it is still due (the inline dispatch lost the race)
    - delayed: fires once when due, then completes on its result
    - recurring (interval and cron): fires, moves its next time forward,
      and fires again only when that time comes

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis: the due set
    - the unit conftest's in-memory schedule record (``memory_schedule_record``)
    - fastapi.testclient: the schedules API

Usage:
    pytest tests/unit/core/test_schedule_types_end_to_end.py -q

Notes:
    - The sensitive-field envelope is a plaintext stand-in, the platform
      job lock and per-schedule lock are always granted, and the fire
      (``imf.commands.schedule``) is captured instead of sent: these tests
      are about what the schedule code stores, fires and changes.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List
from unittest.mock import patch

import pytest

from motet.core.commands.builtin import schedule as schedule_mod
from motet.core.commands.command_data_classes import ScheduleChangeData, ScheduleData, ScheduleListData
from motet.core.commands.response_models import parse_command_envelope
from motet.core.orchestration.scheduling import due
from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
from motet.core.orchestration.scheduling.models import ScheduleExecutionResult, ScheduleStatus
from motet.core.orchestration.scheduling.storage import ScheduleStorage
from motet.core.workers import schedule_tasks
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

TENANT = "acme"
USER = "acme-user"
AGENT_TURN = {"messages": [{"role": "user", "content": "report"}]}


def _seal(data: Any, schedule_id: str) -> Any:
    payload = {k: data.get(k) for k in ("metadata", "last_error")}
    return {**data, "metadata": None, "last_error": None, "_sensitive_envelope": {"plain": payload}}


def _open(data: Any, schedule_id: str) -> Any:
    return {**data, **data.pop("_sensitive_envelope")["plain"]}


class _World:
    """The stores and what the platform sent while a test ran."""

    def __init__(self, storage: ScheduleStorage, redis: MemoryRedis) -> None:
        self.storage = storage
        self.redis = redis
        self.fires: List[Dict[str, Any]] = []
        self.inline: List[str] = []

    def due_at(self, schedule_id: str) -> Any:
        return self.redis.zscore(due.DUE_KEY, schedule_id)

    def make_due(self, schedule_id: str) -> None:
        due.set_next(self.redis, schedule_id, datetime.now(timezone.utc) - timedelta(seconds=1))

    def fired(self, schedule_id: str) -> List[Dict[str, Any]]:
        return [f for f in self.fires if f["schedule_id"] == schedule_id]


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch, memory_schedule_record: Any) -> Iterator[_World]:
    redis = MemoryRedis()
    redis.set(due.BUILT_KEY, "1")
    storage = ScheduleStorage.__new__(ScheduleStorage)
    storage._record, storage._redis, storage._encryption_service = None, redis, None
    storage._encrypt_sensitive_fields, storage._decrypt_sensitive_fields = _seal, _open
    monkeypatch.setattr("motet.core.orchestration.scheduling.manager.ScheduleStorage", lambda *a, **k: storage)
    built = _World(storage, redis)

    granted = lambda **kw: SimpleNamespace(release_sync=lambda: True)  # noqa: E731
    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync", granted)
    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda tenant_id: False)
    monkeypatch.setattr(schedule_tasks, "enqueue_named_task",
                        lambda task, payload, **kw: built.fires.append(__import__("json").loads(payload)) or "w-1")

    def _inline(self: Any, target_command: Any, schedule_id: str) -> Dict[str, Any]:
        built.inline.append(schedule_id)
        return {"dispatched": True, "target_command_id": target_command.command_id}

    monkeypatch.setattr(schedule_mod.ScheduleCommand, "_dispatch_immediate", _inline)
    yield built


def _run_schedule_command(command: Any) -> Dict[str, Any]:
    """What the invoker answers for ``core.schedule`` (its transport envelope around the command's response)."""
    return {"status": "completed", "result": command._do_execute({})}


def _schedule_id(response: Dict[str, Any]) -> str:
    envelope = parse_command_envelope(response["result"])
    assert envelope.status == "success", envelope.error
    return envelope.data["schedule_id"]


def _ctx(principal: str = USER) -> Any:
    return SimpleNamespace(tenant_id=TENANT, project_id="", principal_id=principal)


def _list(schedule_type: str = "") -> List[Dict[str, Any]]:
    data = ScheduleListData(schedule_type=schedule_type or None)
    return getattr(schedule_mod.schedule_list, "__wrapped__", schedule_mod.schedule_list)(data, _ctx())["schedules"]


def _change(schedule_id: str, action: str) -> Dict[str, Any]:
    change = getattr(schedule_mod.schedule_change, "__wrapped__", schedule_mod.schedule_change)
    return change(ScheduleChangeData(schedule_id=schedule_id, action=action), _ctx())


def _check_delayed() -> Dict[str, Any]:
    return schedule_tasks.check_delayed_schedules.original_func()


def _check_recurring() -> Dict[str, Any]:
    return schedule_tasks.check_recurring_schedules.original_func()


# --- the four create paths ---


def _create_with_core_schedule(schedule_type: str, **fields: Any) -> str:
    command = schedule_mod.ScheduleCommand(
        task_id="t-1", tenant_id=TENANT, principal_id=USER,
        data=ScheduleData(target_command_type="core.agent_turn", target_command_data=AGENT_TURN,
                          schedule_type=schedule_type, **fields),
    )
    return _schedule_id(_run_schedule_command(command))


def _create_with_motet_schedules(schedule_type: str, **fields: Any) -> str:
    from motet.core.commands.context.helpers import MotetSchedulesHelper

    motet = SimpleNamespace(task_id="t-2", conversation_id="", tenant_id=TENANT, principal_id=USER, project_id="",
                            do=lambda command: parse_command_envelope(command._do_execute({})).data)
    return MotetSchedulesHelper(motet).create("core.agent_turn", AGENT_TURN, schedule_type, **fields)["schedule_id"]


def _create_with_the_tool(schedule_type: str, **fields: Any) -> str:
    from motet.core.tools.builtin.schedule_command import run

    with patch("motet.core.tools.builtin.schedule_command.get_runtime_stack", return_value=SimpleNamespace()), \
            patch("motet.core.workers.invoker_context.resolve_current_identity",
                  return_value=SimpleNamespace(tenant_id=TENANT, principal_id=USER)), \
            patch("motet.core.workers.global_invoker.initialize", lambda: None), \
            patch("motet.core.workers.global_invoker.execute_command", _run_schedule_command):
        out = run({"command_type": "core.agent_turn", "command_data": AGENT_TURN, "schedule_type": schedule_type,
                   **fields})
    assert out.get("status") != "error", out
    return out["result"]["schedule_id"]


def _create_with_the_api(schedule_type: str, **fields: Any) -> str:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from motet.core.types import Principal
    from motet.interfaces.api.shared.auth import get_current_principal
    from motet.interfaces.api.v1.schedules import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_principal] = lambda: Principal(id=USER, roles=["user"], tenant_id=TENANT)
    with patch("motet.core.workers.global_invoker.initialize", lambda: None), \
            patch("motet.core.workers.global_invoker.execute_command", _run_schedule_command):
        response = TestClient(app).post("/api/v1/schedules/", json={
            "command_type": "core.agent_turn", "command_data": AGENT_TURN, "schedule_type": schedule_type, **fields,
        })
    assert response.status_code == 200, response.text
    return response.json()["schedule_id"]


# --- each type, create to cancel ---


def test_an_immediate_schedule_dispatches_inline_fires_once_and_is_deleted(world: _World) -> None:
    sid = _create_with_core_schedule("immediate")
    assert world.inline == [sid]
    row = world.storage.record.get(sid)
    assert (row.tenant_id, row.created_by, row.schedule_type, row.status) == (TENANT, USER, "immediate", "active")
    assert [s["schedule_id"] for s in _list("immediate")] == [sid]

    # Still due (the inline dispatch lost its race): the delayed check fires it, once.
    world.make_due(sid)
    assert _check_delayed()["executed_count"] == 1
    fire = world.fired(sid)[0]
    assert fire["one_time"] is True and fire["tenant_id"] == TENANT
    assert [m["content"] for m in fire["command_data"]["messages"]] == ["report"]
    assert world.due_at(sid) is None
    assert _check_delayed()["executed_count"] == 0

    assert _change(sid, "delete")["action"] == "delete"
    assert world.storage.record.get(sid) is None and _list() == []


def test_a_delayed_schedule_fires_once_when_due_completes_and_a_second_is_cancelled(world: _World) -> None:
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    sid = _create_with_the_tool("delayed", scheduled_at=later.isoformat())
    assert world.storage.record.get(sid).schedule_type == "delayed"
    assert world.due_at(sid) == pytest.approx(later.timestamp(), abs=1)
    assert _check_delayed()["executed_count"] == 0  # not due yet

    world.make_due(sid)
    assert _check_delayed()["executed_count"] == 1 and len(world.fired(sid)) == 1
    manager = ScheduledCommandManager()
    manager.record_execution_result(sid, ScheduleExecutionResult(
        schedule_id=sid, execution_id="e-1", success=True, schedule_status=ScheduleStatus.ACTIVE,
        execution_count=0, consecutive_failures=0))
    done = world.storage.retrieve_schedule(sid)
    assert done.status == ScheduleStatus.COMPLETED and done.execution_count == 1
    assert [s["status"] for s in _list("delayed")] == ["completed"]

    other = _create_with_core_schedule("delayed", delay_seconds=600)
    assert _change(other, "cancel")["current_status"] == "cancelled"
    assert world.due_at(other) is None
    world.make_due(other)  # even a stale due entry does not fire a cancelled schedule
    assert _check_delayed()["executed_count"] == 0 and world.fired(other) == []
    assert world.due_at(other) is None


def test_an_interval_recurring_schedule_fires_moves_on_and_is_suspended_resumed_and_cancelled(world: _World) -> None:
    sid = _create_with_motet_schedules("recurring", interval_seconds=60, max_executions=5)
    row = world.storage.record.get(sid)
    assert (row.schedule_type, row.status) == ("recurring", "active")
    assert world.due_at(sid) is not None  # an interval schedule is due at once

    world.make_due(sid)
    assert _check_recurring()["executed_count"] == 1
    assert world.fired(sid)[0].get("one_time") is None
    next_at = world.due_at(sid)
    assert next_at == pytest.approx((datetime.now(timezone.utc) + timedelta(seconds=60)).timestamp(), abs=5)
    assert world.storage.retrieve_schedule(sid).last_execution_at is not None
    assert _check_recurring()["executed_count"] == 0  # not due again yet

    listed = _list("recurring")
    assert [(s["schedule_id"], s["status"]) for s in listed] == [(sid, "active")]

    assert _change(sid, "suspend")["current_status"] == "paused" and world.due_at(sid) is None
    assert _change(sid, "resume")["current_status"] == "active" and world.due_at(sid) is not None
    assert _change(sid, "cancel")["current_status"] == "cancelled" and world.due_at(sid) is None
    assert len(world.fired(sid)) == 1


def test_a_cron_recurring_schedule_fires_at_its_next_cron_time_and_is_cancelled(world: _World) -> None:
    sid = _create_with_the_api("recurring", cron_expression="*/5 * * * *",
                               recurring_until=(datetime.now(timezone.utc) + timedelta(days=30)).isoformat())
    stored = world.storage.retrieve_schedule(sid)
    assert stored.cron_expression == "*/5 * * * *" and stored.recurring_until is not None
    first = world.due_at(sid)
    assert first is not None and datetime.fromtimestamp(first, timezone.utc).minute % 5 == 0

    world.make_due(sid)
    assert _check_recurring()["executed_count"] == 1
    moved = datetime.fromtimestamp(world.due_at(sid), timezone.utc)
    assert moved > datetime.now(timezone.utc) and moved.minute % 5 == 0 and moved.second == 0

    assert [s["schedule_id"] for s in _list()] == [sid]
    assert _change(sid, "cancel")["current_status"] == "cancelled"
    world.make_due(sid)
    assert _check_recurring()["executed_count"] == 0 and len(world.fired(sid)) == 1
