"""
Motet - Schedule requests run on the platform worker, for the requesting seat's tenant

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    ``core.schedule`` is ``platform`` work the router sends to the platform
    role; the platform
    worker takes ``core.schedule``, ``core.schedule_change`` and
    ``core.schedule_list`` from a seat; a seat's change or listing reaches
    only its own tenant's schedules (the gateway stamp names the tenant), a
    seat that asks under another tenant is refused, and a platform caller
    may change any tenant's schedule by id.

Dependencies:
    - motet.core.commands.builtin.schedule: ScheduleCommand, schedule_change, schedule_list
    - motet.core.distributed.dispatch_stamp: the gateway's stamp
    - tests.fixtures.memory_catalog.MemoryScheduleRecord (autouse), tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/core/commands/test_schedule_platform_requests.py -q
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Iterator, List

import pytest

from motet.core.commands.builtin import schedule as schedule_mod
from motet.core.commands.command_data_classes import ScheduleChangeData, ScheduleData, ScheduleListData
from motet.core.commands.distributed import ScheduleType
from motet.core.distributed import dispatch_stamp as ds
from motet.core.orchestration.scheduling.models import ScheduleMetadata, ScheduleStatus
from motet.core.orchestration.scheduling.storage import ScheduleStorage
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

ACME_SEAT = ds.DispatchStamp(tenant_id="acme", seat_id="core_a1", role="worker")


def _seal(data: Any, schedule_id: str) -> Any:
    payload = {k: data.get(k) for k in ("metadata", "last_error")}
    return {**data, "metadata": None, "last_error": None, "_sensitive_envelope": {"plain": payload}}


def _open(data: Any, schedule_id: str) -> Any:
    return {**data, **data.pop("_sensitive_envelope")["plain"]}


@pytest.fixture(autouse=True)
def storage(monkeypatch: pytest.MonkeyPatch) -> Iterator[ScheduleStorage]:
    built = ScheduleStorage.__new__(ScheduleStorage)
    built._record, built._redis, built._encryption_service = None, MemoryRedis(), None
    built._encrypt_sensitive_fields, built._decrypt_sensitive_fields = _seal, _open
    monkeypatch.setattr("motet.core.orchestration.scheduling.manager.ScheduleStorage", lambda *a, **k: built)
    yield built
    ds.set_current_stamp(None)


def _store(storage: ScheduleStorage, sid: str, tenant: str) -> None:
    storage.store_schedule(ScheduleMetadata(
        schedule_id=sid, command_id=f"c-{sid}", command_type="core.agent_turn", schedule_type=ScheduleType.RECURRING,
        interval_seconds=60, tenant_id=tenant, project_id="prod", created_by=f"{tenant}-user", made_by=f"{tenant}-user",
        next_execution_at=datetime.now(timezone.utc), metadata={},
    ))


def _ctx(tenant: str, principal: str = "") -> Any:
    return SimpleNamespace(tenant_id=tenant, project_id="prod", principal_id=principal)


def _call(command: Any, data: Any, ctx: Any) -> Any:
    return getattr(command, "__wrapped__", command)(data, ctx)


def test_core_schedule_is_platform_work_the_router_sends_to_the_platform_role(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import platform_member
    from motet.core.workers.components import PLATFORM, component_of
    from motet.core.workers.routing.worker_router import WorkerRouter

    command = schedule_mod.ScheduleCommand(
        task_id="t", tenant_id="acme", principal_id="u",
        data=ScheduleData(target_command_type="core.agent_turn", target_command_data={}, schedule_type="recurring",
                          interval_seconds=60),
    )
    # The command carries no pin of its own: its component is what sends it to the platform.
    assert command.distributed_context.target_worker_id is None
    assert component_of(command.get_command_type(), command.data) == PLATFORM

    monkeypatch.setattr(platform_member, "platform_status", lambda: {"status": "up"})
    monkeypatch.setattr(platform_member, "platform_members_lacking", lambda command_type, status: [])
    decision = WorkerRouter(readiness_service=SimpleNamespace()).route_command(command)
    assert decision.error is None, decision.error
    assert decision.selected_worker["worker_id"] == "platform" and decision.strategy_used == "platform_role"


def test_the_platform_worker_takes_the_schedule_commands_from_a_seat() -> None:
    from motet.core.workers.routing.filters.tenant import SEAT_REQUEST_COMMANDS, is_platform_seat_request

    assert {"core.schedule", "core.schedule_change", "core.schedule_list"} <= SEAT_REQUEST_COMMANDS
    assert is_platform_seat_request("core.schedule_list", "platform")


def test_a_seat_lists_and_changes_only_its_own_tenant(storage) -> None:
    _store(storage, "a1", "acme")
    _store(storage, "g1", "globex")
    ds.set_current_stamp(ACME_SEAT)

    listing = _call(schedule_mod.schedule_list, ScheduleListData(), _ctx("acme", "acme-user"))
    assert [row["schedule_id"] for row in listing["schedules"]] == ["a1"]

    answer = _call(schedule_mod.schedule_change, ScheduleChangeData(schedule_id="a1", action="suspend"),
                   _ctx("acme", "acme-user"))
    assert answer["current_status"] == "paused"
    with pytest.raises(LookupError):  # another tenant's schedule is not found for this seat
        _call(schedule_mod.schedule_change, ScheduleChangeData(schedule_id="g1", action="cancel"),
              _ctx("acme", "acme-user"))
    with pytest.raises(PermissionError):  # an acme seat asking under globex
        _call(schedule_mod.schedule_list, ScheduleListData(), _ctx("globex"))
    assert storage.retrieve_schedule("g1").status == ScheduleStatus.ACTIVE


def test_a_seat_changes_only_the_schedules_its_principal_created(storage) -> None:
    _store(storage, "a1", "acme")
    ds.set_current_stamp(ACME_SEAT)
    with pytest.raises(PermissionError, match="different user"):
        _call(schedule_mod.schedule_change, ScheduleChangeData(schedule_id="a1", action="delete"),
              _ctx("acme", "someone-else"))


def test_a_platform_caller_changes_any_tenants_schedule_by_id(storage) -> None:
    _store(storage, "g1", "globex")
    answer = _call(schedule_mod.schedule_change, ScheduleChangeData(schedule_id="g1", action="cancel"),
                   _ctx("platform"))
    assert answer["current_status"] == "cancelled"


def _store_owned(storage: ScheduleStorage, sid: str, owner: Any) -> None:
    meta = {"distributed_context": {"metadata": {"created_by_bundle": owner} if owner else {}}}
    storage.store_schedule(ScheduleMetadata(
        schedule_id=sid, command_id=f"c-{sid}", command_type="core.agent_turn", schedule_type=ScheduleType.RECURRING,
        interval_seconds=60, tenant_id="acme", project_id="prod", created_by="acme-user", made_by="acme-user",
        next_execution_at=datetime.now(timezone.utc), metadata=meta,
    ))


def test_a_bundle_lists_gets_and_changes_only_the_schedules_it_created(storage) -> None:
    ds.set_current_stamp(ACME_SEAT)
    _store_owned(storage, "mine", "sales")
    _store_owned(storage, "other-bundle", "crm")
    _store_owned(storage, "users", None)
    ctx = _ctx("acme", "acme-user")
    listing = _call(schedule_mod.schedule_list, ScheduleListData(owner_bundle="sales"), ctx)
    assert [s["schedule_id"] for s in listing["schedules"]] == ["mine"]
    assert listing["schedules"][0]["created_by_bundle"] == "sales"
    everything = _call(schedule_mod.schedule_list, ScheduleListData(), ctx)  # the user (a tool, the API): all of theirs
    assert sorted(s["schedule_id"] for s in everything["schedules"]) == ["mine", "other-bundle", "users"]
    one = _call(schedule_mod.schedule_list, ScheduleListData(schedule_id="mine", owner_bundle="sales"), ctx)
    assert [s["schedule_id"] for s in one["schedules"]] == ["mine"]
    assert _call(schedule_mod.schedule_list, ScheduleListData(schedule_id="users", owner_bundle="sales"), ctx)[
        "schedules"] == []
    done = _call(schedule_mod.schedule_change, ScheduleChangeData(schedule_id="mine", action="suspend",
                                                                  owner_bundle="sales"), ctx)
    assert done["status"] == "success"
    for sid in ("other-bundle", "users"):
        with pytest.raises(PermissionError, match="a bundle manages only its own"):
            _call(schedule_mod.schedule_change, ScheduleChangeData(schedule_id=sid, action="cancel",
                                                                   owner_bundle="sales"), ctx)
    # The user (no owner_bundle) still manages a schedule a bundle created as them.
    assert _call(schedule_mod.schedule_change, ScheduleChangeData(schedule_id="mine", action="resume"), ctx)[
        "status"] == "success"


def test_a_schedule_records_the_bundle_that_created_it_and_nothing_else_can_claim_it() -> None:
    from motet.core.commands.builtin.schedule import ScheduleCommand

    captured: List[Any] = []

    class _Manager:
        def schedule_command(self, command: Any, **_k: Any) -> str:
            captured.append(command)
            return "sch-1"

    def _schedule(owner: Any, context: Any) -> Any:
        command = ScheduleCommand(task_id="t", tenant_id="acme", principal_id="acme-user", project_id="prod", data=ScheduleData(
            target_command_type="core.agent_turn", target_command_data={"message": "hi"}, schedule_type="recurring",
            interval_seconds=60, owner_bundle=owner, schedule_context=context))
        command.distributed_context.metadata = {"created_by_bundle": "inherited"}
        return command

    import motet.core.orchestration.scheduling.manager as manager_mod
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(manager_mod, "ScheduledCommandManager", lambda *a, **k: _Manager())
        for owner, context in (("sales", None), (None, {"created_by_bundle": "crm"})):
            try:
                _schedule(owner, context)._do_execute({})
            except Exception:
                pass  # what follows the stored schedule is not under test
    owners = [c.distributed_context.metadata.get("created_by_bundle") for c in captured]
    assert owners == ["sales", None]
