"""
Motet - Schedule wake tests: a schedule whose target's seat is parked wakes it

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A schedule fires its target through the invoker's ``execute_command``,
    whose ``_wake_tenant_for`` wakes a released tenant or hosted bundle seat
    once and routes again. These tests pin both places a schedule reaches a
    worker:

    - ``core.schedule``'s immediate dispatch: a target that routes is
      enqueued inline and nothing wakes; a target whose seat is parked is
      handed to its fire (``imf.commands.schedule``) instead of failing the
      call, and the call never waits on the wake; a target no wake can help
      still fails the call.
    - the fire (``imf.commands.schedule``): routing that fails for a parked
      seat wakes it once and the target runs; a target still unroutable
      after the wake fails the fire with ``tenant_waking`` on the schedule;
      a target that routes never wakes.

Dependencies:
    - motet.core.commands.builtin.schedule: ScheduleCommand._dispatch_immediate
    - motet.core.workers.schedule_tasks: schedule_distributed_command,
      enqueue_one_time_fire
    - motet.core.workers.command_invoker.DistributedInvokerNode, built with
      __new__ over scripted executor outcomes
    - motet.core.workers.tenant_wake: wake_tenant (recorded, never sent)

Usage:
    pytest tests/unit/workers/test_schedule_wake.py -q

Notes:
    - ``tenant_domain_is_enforced`` is true for acme only, so acme's
      routing failures are demand; the platform tenant's never are.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.commands.builtin.schedule import ScheduleCommand
from motet.core.orchestration.scheduling.models import ScheduleMetadata, ScheduleStatus, ScheduleType
from motet.core.workers import schedule_tasks
from motet.core.workers import tenant_wake as tw

pytestmark = pytest.mark.unit

ROUTING = "No workers passed filtering (killer: TenantDomainFilter)"


@pytest.fixture(autouse=True)
def _acme_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(tw.WAKE_ENV, raising=False)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.tenant_domain_is_enforced", lambda tid: tid == "acme")


@pytest.fixture()
def wakes(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    seen: List[Any] = []
    monkeypatch.setattr(tw, "wake_tenant", lambda tid, dispatch, seat: seen.append((tid, seat.bundle_id)))
    return seen


# --- core.schedule: the immediate dispatch ---


class _Storage:
    def __init__(self, schedule: ScheduleMetadata) -> None:
        self.schedule = schedule
        self.due: List[Any] = [schedule.next_execution_at]

    def retrieve_schedule(self, schedule_id: str) -> Any:
        if schedule_id != self.schedule.schedule_id:
            return None
        return self.schedule.model_copy(update={"next_execution_at": self.due[-1]})

    def set_next(self, schedule_id: str, when: Any) -> None:
        self.due.append(when)


def _immediate(monkeypatch: pytest.MonkeyPatch, decision: Any, *, tenant_id: str = "acme",
               target_worker_id: Any = None) -> Dict[str, Any]:
    """An immediate schedule for ``tenant_id`` stored due now, routing answering ``decision``."""
    now = datetime.now(timezone.utc)
    schedule = ScheduleMetadata(schedule_id="s1", command_id="c1", command_type="core.agent_turn",
                                schedule_type=ScheduleType.IMMEDIATE, tenant_id=tenant_id, scheduled_at=now,
                                next_execution_at=now, status=ScheduleStatus.ACTIVE,
                                metadata={"original_command_data": {"x": 1}, "distributed_context": {}})
    storage = _Storage(schedule)
    world: Dict[str, Any] = {"storage": storage, "fires": [], "enqueued": [], "marked": []}
    router = SimpleNamespace(route_command=lambda cmd, target_worker_id=None: decision)
    monkeypatch.setattr("motet.core.workers.global_invoker",
                        SimpleNamespace(initialize=lambda: None, primary_node=SimpleNamespace(worker_router=router)))
    monkeypatch.setattr("motet.core.orchestration.scheduling.manager.ScheduledCommandManager",
                        lambda: SimpleNamespace(storage=storage))
    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda **kw: SimpleNamespace(release_sync=lambda: None))
    monkeypatch.setattr(schedule_tasks, "enqueue_named_task",
                        lambda task, data, **kw: world["fires"].append((task, json.loads(data), kw)) or "fire-1")
    monkeypatch.setattr("motet.core.workers.taskiq_app.enqueue_process_command",
                        lambda data, *, queue_name, task_id=None: world["enqueued"].append(queue_name) or "t-1")
    monkeypatch.setattr(ScheduleCommand, "_mark_immediate_schedule_dispatched",
                        lambda self, sid: world["marked"].append(sid))
    command = ScheduleCommand.__new__(ScheduleCommand)
    command.data = SimpleNamespace(target_worker_id=target_worker_id)
    world["target"] = SimpleNamespace(
        command_id="target-1", get_command_type=lambda: "core.agent_turn",
        distributed_context=SimpleNamespace(tenant_id=tenant_id, timeout_seconds=60),
        serialize_for_transport=lambda target_worker_id=None: "payload",
    )
    world["dispatch"] = lambda: command._dispatch_immediate(world["target"], "s1")
    return world


_NO_ROUTE = SimpleNamespace(selected_worker=None, error=ROUTING)
_ROUTED = SimpleNamespace(selected_worker={"worker_id": "acme_seat_1"}, error=None)


def test_an_immediate_target_that_routes_is_enqueued_inline_and_nothing_wakes(monkeypatch, wakes) -> None:
    world = _immediate(monkeypatch, _ROUTED)
    info = world["dispatch"]()
    assert info["worker_id"] == "acme_seat_1" and "waking" not in info
    assert world["enqueued"] == ["acme:worker.acme_seat_1"] and world["marked"] == ["s1"]
    assert world["fires"] == [] and wakes == []


def test_an_immediate_target_whose_seat_is_parked_goes_to_its_fire_without_waiting(monkeypatch, wakes) -> None:
    world = _immediate(monkeypatch, _NO_ROUTE)
    due_at = world["storage"].due[0]
    info = world["dispatch"]()
    assert info["waking"] is True and info["worker_id"] is None and info["transport_task_id"] == "fire-1"
    assert info["target_command_id"] == schedule_tasks.fire_command_id("s1", due_at.isoformat())
    # The fire is the one the delayed check sends: off the due set, one-time, on the platform's control stream.
    (task, data, kw) = world["fires"][0]
    assert task is schedule_tasks.schedule_distributed_command
    assert data["schedule_id"] == "s1" and data["one_time"] is True and data["due_at"] == due_at.isoformat()
    assert kw["queue_name"] == "worker.platform"
    assert world["storage"].due[-1] is None
    # This call neither waits on the wake nor enqueues the target itself, nor marks it done.
    assert wakes == [] and world["enqueued"] == [] and world["marked"] == []


def test_an_immediate_target_the_check_already_fired_is_not_fired_twice(monkeypatch, wakes) -> None:
    world = _immediate(monkeypatch, _NO_ROUTE)
    world["storage"].due.append(None)  # the delayed check took it off the due set first
    info = world["dispatch"]()
    assert info["worker_id"] is None and "waking" not in info
    assert world["fires"] == [] and world["enqueued"] == []


@pytest.mark.parametrize("tenant_id,target_worker_id", [("platform", None), ("acme", "acme_seat_9")])
def test_an_immediate_target_no_wake_can_help_still_fails_the_call(monkeypatch, wakes, tenant_id,
                                                                    target_worker_id) -> None:
    world = _immediate(monkeypatch, _NO_ROUTE, tenant_id=tenant_id, target_worker_id=target_worker_id)
    with pytest.raises(RuntimeError, match="no eligible worker for core.agent_turn"):
        world["dispatch"]()
    assert world["fires"] == [] and world["enqueued"] == [] and wakes == []


# --- imf.commands.schedule: the fire ---


class _Executor:
    def __init__(self, outcomes: List[Dict[str, Any]]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def execute_command(self, **_kw: Any) -> Dict[str, Any]:
        self.calls += 1
        return self.outcomes.pop(0)


def _fire(monkeypatch: pytest.MonkeyPatch, outcomes: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Run one fire of acme's delayed schedule through a real invoker node over ``outcomes``."""
    from motet.core.workers.command_invoker import DistributedInvokerNode

    due = datetime.now(timezone.utc) - timedelta(seconds=1)
    schedule = ScheduleMetadata(schedule_id="s1", command_id="c1", command_type="core.agent_turn",
                                schedule_type=ScheduleType.DELAYED, tenant_id="acme", scheduled_at=due,
                                next_execution_at=None, status=ScheduleStatus.ACTIVE, metadata={},
                                created_by="u-1", made_by="u-1")
    recorded: List[Any] = []
    monkeypatch.setattr(schedule_tasks, "ScheduledCommandManager", lambda: SimpleNamespace(
        get_schedule=lambda sid, tenant_id=None: schedule,
        record_execution_result=lambda sid, result, tenant_id=None: recorded.append(result)))
    target = SimpleNamespace(
        command_id="fire-1", status=None, get_command_type=lambda: "core.agent_turn",
        distributed_context=SimpleNamespace(tenant_id="acme", project_id="default", principal_id="u-1",
                                            target_worker_id=None, user_grant=None))
    monkeypatch.setattr(schedule_tasks, "_deserialize_scheduled", lambda data, ctype, tenant_id: target)
    monkeypatch.setattr(schedule_tasks, "_fire_outcome", lambda cid, tenant_id, project_id: None)
    monkeypatch.setattr("motet.core.workers.tasks._create_worker_context", lambda: {})
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.mint_for", lambda cmd, **kw: False)
    monkeypatch.setattr("motet.core.orchestration.scheduling.owner_roles.owner_roles", lambda *_a: [])  # no identity provider here
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.ensure_root_grant", lambda cmd: None)
    monkeypatch.setattr("motet.core.workers.command_invoker._require_tenant_for_dispatch", lambda cmd: None)
    monkeypatch.setattr("motet.core.workers.command_invoker._refuse_disabled_tenant", lambda cmd, target: None)

    executor = _Executor(outcomes)
    node = DistributedInvokerNode.__new__(DistributedInvokerNode)
    node.command_executor = executor
    node.local_stats = defaultdict(int)
    node._execution_stack = set()
    node._add_to_history = lambda _c: None
    monkeypatch.setattr("motet.core.workers.invoker_context.get_distributed_invoker", lambda: node)

    data = json.dumps({"schedule_id": "s1", "tenant_id": "acme", "due_at": due.isoformat(), "one_time": True,
                       "command_data": {"x": 1}, "distributed_context": {"tenant_id": "acme"}})
    task = schedule_tasks.schedule_distributed_command
    answer = getattr(task, "original_func", task)(data)
    return {"answer": answer, "recorded": recorded, "executor": executor}


def test_a_fire_whose_seat_is_parked_wakes_it_once_then_runs(monkeypatch, wakes) -> None:
    fired = _fire(monkeypatch, [{"status": "failed", "error": ROUTING, "error_code": "no_worker_route"},
                                {"status": "completed", "result": {"status": "completed", "reply": "done"}}])
    assert wakes == [("acme", None)] and fired["executor"].calls == 2
    assert fired["answer"]["status"] == "success"
    assert len(fired["recorded"]) == 1 and fired["recorded"][0].success is True


def test_a_fire_still_unroutable_after_the_wake_fails_with_tenant_waking(monkeypatch, wakes) -> None:
    fired = _fire(monkeypatch, [{"status": "failed", "error": ROUTING, "error_code": "no_worker_route"},
                                {"status": "failed", "error": ROUTING, "error_code": "no_worker_route"}])
    assert wakes == [("acme", None)] and fired["executor"].calls == 2  # one wake, never a second
    assert fired["answer"]["status"] == "error"
    (result,) = fired["recorded"]
    assert result.success is False
    assert result.error.endswith(f"{ROUTING} [tenant_waking]")


def test_a_fire_that_routes_never_wakes(monkeypatch, wakes) -> None:
    fired = _fire(monkeypatch, [{"status": "completed", "result": {"status": "completed"}}])
    assert wakes == [] and fired["executor"].calls == 1
    assert fired["recorded"][0].success is True
