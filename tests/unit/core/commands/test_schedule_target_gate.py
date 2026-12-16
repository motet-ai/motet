"""
Motet - Schedule target gate tests: a schedule runs only what a member may run

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    A schedule's target is sent by the platform worker, at once for an
    immediate schedule and at each fire for the rest, under the schedule's
    organization and with no gateway stamp. The caller checks read such an
    entry as the platform acting for that organization, so a target that a
    seat is refused when it sends the command itself would run. These tests
    show that reading (it stays: it is how the platform sends a claim), and
    that ``core.schedule`` therefore refuses every core target that is not a
    member command, whoever asks, when the schedule is made and again when
    it fires.

Dependencies:
    - motet.core.commands.builtin.schedule: resolve_schedule_target, ScheduleCommandService
    - motet.core.commands.api_exposure: the member commands, schedule_target_refusal
    - motet.core.tenancy.caller: the caller checks a fired target meets
    - motet.core.workers.schedule_tasks: the fire
    - motet.interfaces.api.v1.schedules: the create route and its command-types listing
    - tests.fixtures.memory_redis: the schedule storage's Redis

Usage:
    pytest tests/unit/core/commands/test_schedule_target_gate.py -q

Notes:
    - ScheduledCommandManager.schedule_command is patched where a create is
      driven; the fire runs against a schedule stored in memory.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

from motet.core.commands import api_exposure as exposure
from motet.core.commands.builtin.schedule import ScheduleCommandService, ScheduleTargetError, resolve_schedule_target
from motet.core.commands.distributed import ScheduleType
from motet.core.distributed.dispatch_stamp import DispatchStamp, set_current_stamp
from motet.core.orchestration.scheduling import due
from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
from motet.core.orchestration.scheduling.models import ScheduleMetadata, ScheduleStatus
from motet.core.orchestration.scheduling.storage import ScheduleStorage
from motet.core.tenancy.caller import require_platform_or_seat_of, require_platform_process
from motet.core.workers import schedule_tasks
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.test_schedule_storage import _open, _seal

pytestmark = pytest.mark.unit

ACME = SimpleNamespace(tenant_id="acme")
BUNDLE_SEAT = DispatchStamp(tenant_id="acme", seat_id="bundle_shop_1", role="bundle")

# What a seat is refused when it sends the command itself, or that only a platform process sends.
REFUSED_TARGETS = [
    "core.discard_conversation_workspaces",   # a worker seat's request (role checked on the stamp)
    "core.ensure_workspace_seat",             # the owning worker seat's request (seat id checked on the stamp)
    "core.claim_tenant_worker",               # the platform's claim of a blank seat
    "core.device_notify",                     # the platform's notice on a person's device
    "core.worker_lifecycle",
    "core.loop_sample",
    "core.schedule",                          # a schedule that makes schedules
    "core.resume_agent_turn",                 # a step the runtime runs on its own behalf
]


@pytest.fixture(autouse=True)
def _no_stamp() -> Any:
    set_current_stamp(None)
    yield
    set_current_stamp(None)


def test_an_unstamped_entry_under_a_tenant_reads_as_the_platform_acting_for_it() -> None:
    """Why the target matters: what the platform worker sends for a schedule carries no stamp."""
    # Sent by a bundle seat itself, both are refused.
    set_current_stamp(BUNDLE_SEAT)
    with pytest.raises(PermissionError, match="worker seat"):
        require_platform_or_seat_of(ACME, "core.discard_conversation_workspaces", "acme", role="worker")
    with pytest.raises(PermissionError, match="sent by the platform"):
        require_platform_process(ACME, "core.claim_tenant_worker", "acme")
    # Sent by the platform worker under the same tenant, both pass: no stamp says which seat asked.
    set_current_stamp(None)
    assert require_platform_or_seat_of(ACME, "core.discard_conversation_workspaces", "acme", role="worker") is None
    require_platform_process(ACME, "core.claim_tenant_worker", "acme")


@pytest.mark.parametrize("target", REFUSED_TARGETS)
def test_a_schedule_never_targets_a_command_that_is_not_a_members(target: str) -> None:
    with pytest.raises(ScheduleTargetError, match="cannot be scheduled"):
        resolve_schedule_target(target, {}, "acme")
    # A bare name is the core command it names.
    with pytest.raises(ScheduleTargetError, match="cannot be scheduled"):
        resolve_schedule_target(target.removeprefix("core."), {}, "acme")


def test_member_commands_are_still_scheduled() -> None:
    name, _cls, data = resolve_schedule_target(
        "core.tool_execution", {"tool_name": "core.current_time", "parameters": {}}, "acme")
    assert name == "core.tool_execution" and data.tool_name == "core.current_time"
    name, _cls, _data = resolve_schedule_target("agent_turn", {"messages": [{"role": "user", "content": "hi"}]}, "acme")
    assert name == "core.agent_turn"


def test_the_refusal_follows_the_execute_routes_groups() -> None:
    for name in exposure.MEMBER_COMMANDS:
        assert exposure.schedule_target_refusal(name) is None, name
    for name in exposure.PLATFORM_ONLY_COMMANDS | exposure.RUNTIME_COMMANDS:
        assert exposure.schedule_target_refusal(name), name
    assert exposure.schedule_target_refusal("core.something_new")  # in no group: closed
    # A bundle's command is not decided here: the tenant's install decides it.
    assert exposure.schedule_target_refusal("shop.sync") is None


def test_a_seat_cannot_schedule_the_claim_of_a_blank_worker() -> None:
    """The request a hostile seat would send: an immediate schedule, pinned to a blank worker."""
    command = ScheduleCommandService.create_schedule(
        task_id="t1", target_command_type="core.claim_tenant_worker", target_command_data={"tenant_id": "acme"},
        schedule_type="immediate", target_worker_id="core_blank01",
        conversation_id="c1", tenant_id="acme", principal_id="acme-user",
    )
    manager = MagicMock()
    manager.schedule_command.return_value = "s1"
    set_current_stamp(BUNDLE_SEAT)
    with patch("motet.core.orchestration.scheduling.manager.ScheduledCommandManager", return_value=manager), \
            patch.object(type(command), "_dispatch_immediate") as dispatched:
        answer = command._do_execute({})
    assert answer["status"] == "error" and "cannot be scheduled" in json.dumps(answer)
    manager.schedule_command.assert_not_called()
    dispatched.assert_not_called()


# --- the fire ---

DUE = datetime.now(timezone.utc) - timedelta(seconds=5)


@pytest.fixture
def fired(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """A stored one-time schedule whose target is the claim; what its fire dispatched, and its storage."""
    storage = ScheduleStorage.__new__(ScheduleStorage)
    storage._record = None
    storage._redis = MemoryRedis()
    storage._encryption_service = None
    storage._encrypt_sensitive_fields = _seal
    storage._decrypt_sensitive_fields = _open
    manager = ScheduledCommandManager.__new__(ScheduledCommandManager)
    manager.storage = storage
    assert storage.store_schedule(ScheduleMetadata(
        schedule_id="s1", command_id="c1", command_type="core.claim_tenant_worker",
        schedule_type=ScheduleType.DELAYED, tenant_id="acme", project_id="default", scheduled_at=DUE,
        next_execution_at=DUE, status=ScheduleStatus.ACTIVE, created_by="u-1", made_by="u-1",
        target_worker_id="core_blank01", max_consecutive_failures=5, metadata={}))
    storage._redis.zrem(due.DUE_KEY, "s1")
    monkeypatch.setattr(schedule_tasks, "ScheduledCommandManager", lambda: manager)

    dispatched: List[Any] = []
    monkeypatch.setattr(schedule_tasks, "_fire_outcome", lambda *args: None)
    monkeypatch.setattr(
        "motet.core.workers.invoker_context.get_distributed_invoker",
        lambda: SimpleNamespace(execute_command=lambda command: dispatched.append(command) or {"status": "completed"}))
    monkeypatch.setattr("motet.core.workers.tasks._create_worker_context", lambda: {})
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.mint_for", lambda command, **_k: None)
    monkeypatch.setattr("motet.core.orchestration.scheduling.owner_roles.owner_roles", lambda *_a: [])
    return {"dispatched": dispatched, "storage": storage}


def test_a_stored_schedule_with_such_a_target_does_not_fire(fired: Dict[str, Any]) -> None:
    data = json.dumps({"schedule_id": "s1", "tenant_id": "acme", "due_at": DUE.isoformat(), "one_time": True,
                       "command_data": {"tenant_id": "acme"},
                       "distributed_context": {"tenant_id": "acme", "principal_id": "u-1", "project_id": "default"}})
    task = schedule_tasks.schedule_distributed_command
    answer = getattr(task, "original_func", task)(data)
    assert answer["status"] == "error" and answer["reason"] == "target_not_schedulable"
    assert fired["dispatched"] == []
    # Not retried: a one-time schedule ends failed instead of falling due again.
    stored = fired["storage"].retrieve_schedule("s1")
    assert stored.status == ScheduleStatus.FAILED and "cannot be scheduled" in (stored.last_error or "")


# --- the API ---

def _api(principal: Any) -> Any:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import motet.interfaces.api.v1.schedules as schedules_module
    from motet.interfaces.api.shared.auth import get_current_principal

    app = FastAPI()
    app.include_router(schedules_module.router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    create = next(r.path for r in schedules_module.router.routes
                  if "POST" in (getattr(r, "methods", None) or ()) and r.path.rstrip("/").endswith("schedules"))
    return TestClient(app), create


@pytest.mark.parametrize("roles, tenant", [(["user"], "acme"), (["tenant-admin"], "acme"), (["motet-admin"], "operator")])
def test_the_api_refuses_such_a_target_for_every_caller(roles: List[str], tenant: str) -> None:
    from motet.core.types import Principal

    client, create = _api(Principal(id="someone", roles=roles, tenant_id=tenant, project_id="default"))
    with patch("motet.core.workers.global_invoker.execute_command") as sent:
        for target in ("core.discard_conversation_workspaces", "discard_conversation_workspaces", "core.device_notify"):
            response = client.post(create, json={
                "command_type": target, "command_data": {"tenant_id": tenant, "conversation_ids": ["c1"]},
                "schedule_type": "delayed", "delay_seconds": 30})
            assert response.status_code == 400, response.text
            assert "cannot be scheduled" in response.json()["detail"]
    sent.assert_not_called()


def test_the_api_lists_only_what_a_schedule_may_run() -> None:
    from motet.core.types import Principal

    client, create = _api(Principal(id="acme-user", roles=["user"], tenant_id="acme", project_id="default"))
    listed = {row["type"] for row in client.get(create.rstrip("/") + "/command-types").json()["command_types"]}
    assert {"core.agent_turn", "core.tool_execution", "core.workflow_execution"} <= listed
    assert not [name for name in listed if exposure.schedule_target_refusal(name)]
