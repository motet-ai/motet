"""
Motet - Schedule storage tests: the record, the due set, and who writes what

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    A schedule is a row in the record and, while active, a member of the
    Valkey due set: a read under another tenant finds nothing; suspend and
    cancel take it off the due set and resume puts it back; a run's result
    never undoes a pause that landed during the run; a one-time schedule
    completes on success and is due again after a failure until it fails,
    and a failure that is not retryable fails it at once; resume starts a
    schedule that ended failed again with no failed runs counted (a one-time
    one now, as a new fire), unless it is past its end or a schedule cap;
    the checks read only what is due; and a flushed due set is rebuilt from
    the record, each schedule due again from its last run. A sealed field
    envelope that does not open is RecordUnreadable; a KEK outage is itself.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis, tests.fixtures.memory_catalog.MemoryScheduleRecord (autouse)
    - motet.core.orchestration.scheduling: storage, manager, due, models

Usage:
    pytest tests/unit/core/test_schedule_storage.py -q

Notes:
    - The sensitive-field envelope is replaced by a plaintext stand-in:
      these tests are about rows and the due set.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict

import pytest

from motet.core.commands.distributed import ScheduleType
from motet.core.orchestration.scheduling import due
from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
from motet.core.orchestration.scheduling.models import (
    ScheduleExecutionResult,
    ScheduleFilter,
    ScheduleMetadata,
    ScheduleStatus,
)
from motet.core.orchestration.scheduling.storage import ScheduleStorage
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

NOW = datetime.now(timezone.utc)


def _seal(data: Dict[str, Any], schedule_id: str) -> Dict[str, Any]:
    payload = {name: data.get(name) for name in ("metadata", "last_error")}
    return {**data, "metadata": None, "last_error": None, "_sensitive_envelope": {"plain": payload}}


def _open(data: Dict[str, Any], schedule_id: str) -> Dict[str, Any]:
    envelope = data.pop("_sensitive_envelope")
    return {**data, **envelope["plain"]}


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
    return built


def _store(manager: ScheduledCommandManager, sid: str, tenant: str = "acme", **fields: Any) -> ScheduleMetadata:
    values: Dict[str, Any] = dict(schedule_id=sid, command_id=f"c-{sid}", command_type="core.agent_turn",
                                  schedule_type=ScheduleType.RECURRING, interval_seconds=60, tenant_id=tenant,
                                  project_id="prod", created_by=f"{tenant}-user",
                                  metadata={"original_command_data": {"x": 1}})
    values.update(fields)
    schedule = ScheduleMetadata(**values)
    schedule.next_execution_at = manager._calculate_next_execution(schedule)
    assert manager.storage.store_schedule(schedule)
    return schedule


def _result(sid: str, success: bool, error: str = "") -> ScheduleExecutionResult:
    return ScheduleExecutionResult(schedule_id=sid, execution_id="e", success=success, error=error or None,
                                   schedule_status=ScheduleStatus.ACTIVE, execution_count=0, consecutive_failures=0)


def test_a_schedule_is_a_row_and_a_due_member(manager, redis, memory_schedule_record) -> None:
    _store(manager, "s1")
    _store(manager, "s2", tenant="globex")
    row = memory_schedule_record.rows["s1"]
    assert (row.tenant_id, row.status, row.schedule_type) == ("acme", "active", "recurring")
    assert "status" not in row.fields and "next_execution_at" not in row.fields
    assert row.fields["_sensitive_envelope"]["plain"]["metadata"] == {"original_command_data": {"x": 1}}
    assert redis.zscore(due.DUE_KEY, "s1") is not None
    found = manager.storage.retrieve_schedule("s1", tenant_id="acme")
    assert found.metadata == {"original_command_data": {"x": 1}} and found.next_execution_at is not None
    assert manager.storage.retrieve_schedule("s1", tenant_id="globex") is None
    assert [s.schedule_id for s in manager.list_schedules(ScheduleFilter(tenant_id="acme"))] == ["s1"]
    assert not any(str(k).startswith("acme:schedules") for k in redis.scan_iter("*"))


def test_status_changes_move_the_due_set(manager, redis) -> None:
    _store(manager, "s1")
    assert manager.suspend_schedule("s1", tenant_id="acme")
    assert redis.zscore(due.DUE_KEY, "s1") is None
    assert not manager.suspend_schedule("s1", tenant_id="acme")  # only from active
    assert manager.resume_schedule("s1", tenant_id="acme")
    assert redis.zscore(due.DUE_KEY, "s1") is not None
    assert not manager.resume_schedule("s1", tenant_id="acme")  # only from paused
    assert manager.cancel_schedule("s1", tenant_id="acme")
    assert redis.zscore(due.DUE_KEY, "s1") is None
    assert not manager.suspend_schedule("s1", tenant_id="globex")  # another tenant's: not found
    assert manager.delete_schedule("s1", tenant_id="acme") and manager.get_schedule("s1") is None


def test_a_run_never_undoes_a_pause_that_landed_during_it(manager) -> None:
    _store(manager, "s1", schedule_type=ScheduleType.DELAYED, scheduled_at=NOW, interval_seconds=None)
    manager.suspend_schedule("s1", tenant_id="acme")
    assert manager.record_execution_result("s1", _result("s1", True), tenant_id="acme")
    after = manager.get_schedule("s1")
    assert after.status == ScheduleStatus.PAUSED and after.execution_count == 1


def test_a_one_time_schedule_completes_or_is_due_again(manager, redis) -> None:
    _store(manager, "ok", schedule_type=ScheduleType.DELAYED, scheduled_at=NOW, interval_seconds=None)
    redis.zrem(due.DUE_KEY, "ok")  # the check took it off before the fire
    manager.record_execution_result("ok", _result("ok", True), tenant_id="acme")
    done = manager.get_schedule("ok")
    assert (done.status, done.execution_count, done.next_execution_at) == (ScheduleStatus.COMPLETED, 1, None)

    _store(manager, "bad", schedule_type=ScheduleType.DELAYED, scheduled_at=NOW, interval_seconds=None,
           max_consecutive_failures=2)
    redis.zrem(due.DUE_KEY, "bad")
    manager.record_execution_result("bad", _result("bad", False, "boom"), tenant_id="acme")
    again = manager.get_schedule("bad")
    assert again.status == ScheduleStatus.ACTIVE and again.last_error == "boom"
    assert again.next_execution_at is not None  # due again
    manager.record_execution_result("bad", _result("bad", False, "boom"), tenant_id="acme")
    failed = manager.get_schedule("bad")
    assert failed.status == ScheduleStatus.FAILED and failed.consecutive_failures == 2
    assert redis.zscore(due.DUE_KEY, "bad") is None


def test_a_failure_that_is_not_retryable_ends_a_one_time_schedule_at_once(manager, redis) -> None:
    """A fire whose target ran but whose outcome does not decrypt is never due again."""
    _store(manager, "s1", schedule_type=ScheduleType.DELAYED, scheduled_at=NOW, interval_seconds=None,
           max_consecutive_failures=5)
    redis.zrem(due.DUE_KEY, "s1")
    final = _result("s1", False, "outcome could not be read (record_unreadable)").model_copy(update={"retryable": False})
    manager.record_execution_result("s1", final, tenant_id="acme")
    failed = manager.get_schedule("s1")
    assert failed.status == ScheduleStatus.FAILED and "record_unreadable" in failed.last_error
    assert failed.consecutive_failures == 1 and redis.zscore(due.DUE_KEY, "s1") is None


def test_the_run_that_ends_a_schedule_failed_tells_people_once(manager, monkeypatch) -> None:
    from motet.core.orchestration.scheduling import stop_notices

    told: list = []
    monkeypatch.setattr(stop_notices, "announce_stop", lambda schedule: told.append(schedule.schedule_id))
    _store(manager, "s1", max_consecutive_failures=2)
    _fail(manager, "s1", 1)
    assert told == []
    _fail(manager, "s1", 1)
    assert told == ["s1"] and manager.get_schedule("s1").status == ScheduleStatus.FAILED

    # A pause that landed during the run stands, and nobody is told the schedule stopped.
    _store(manager, "s2", max_consecutive_failures=1)
    running = manager.get_schedule("s2")
    assert manager.suspend_schedule("s2", tenant_id="acme")
    monkeypatch.setattr(manager.storage, "retrieve_schedule", lambda *a, **k: running.model_copy())
    _fail(manager, "s2", 1)
    assert told == ["s1"]


def _fail(manager: ScheduledCommandManager, sid: str, times: int, **changes: Any) -> None:
    for _ in range(times):
        manager.record_execution_result(sid, _result(sid, False, "boom").model_copy(update=changes), tenant_id="acme")


@pytest.fixture
def acme_caps(monkeypatch: pytest.MonkeyPatch) -> Any:
    """acme's schedule caps: two a person, five in all."""
    from motet.core.tenancy.tenant_domains import TenantDomainRecord

    domain = TenantDomainRecord(tenant_id="acme", schedules_per_person_limit=2, schedules_per_organization_limit=5)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.get_tenant_domain_or_raise", lambda _t: domain)
    return domain


def test_resume_starts_a_recurring_schedule_that_ended_failed_again(manager, redis, acme_caps) -> None:
    _store(manager, "s1")
    _fail(manager, "s1", 3)
    failed = manager.get_schedule("s1")
    assert (failed.status, failed.consecutive_failures) == (ScheduleStatus.FAILED, 3)
    assert redis.zscore(due.DUE_KEY, "s1") is None

    assert manager.resume_schedule("s1", tenant_id="acme")
    again = manager.get_schedule("s1")
    assert (again.status, again.consecutive_failures, again.last_error) == (ScheduleStatus.ACTIVE, 0, "boom")
    assert redis.zscore(due.DUE_KEY, "s1") is not None and again.should_execute()
    assert again.next_execution_at == failed.last_execution_at + timedelta(seconds=60)  # from its last run
    assert not manager.resume_schedule("s1", tenant_id="acme")  # active: nothing to resume

    _fail(manager, "s1", 1)  # the count starts over
    one = manager.get_schedule("s1")
    assert (one.status, one.consecutive_failures) == (ScheduleStatus.ACTIVE, 1)
    assert not manager.resume_schedule("s1", tenant_id="globex")  # another tenant's: not found


def test_resume_runs_a_failed_one_time_schedule_now_as_a_new_fire(manager, redis, acme_caps) -> None:
    from motet.core.workers.schedule_tasks import fire_command_id

    then = NOW - timedelta(hours=3)
    _store(manager, "s1", schedule_type=ScheduleType.DELAYED, scheduled_at=then, interval_seconds=None)
    redis.zrem(due.DUE_KEY, "s1")
    _fail(manager, "s1", 1, retryable=False)
    assert manager.get_schedule("s1").status == ScheduleStatus.FAILED

    assert manager.resume_schedule("s1", tenant_id="acme")
    again = manager.get_schedule("s1")
    assert (again.status, again.consecutive_failures) == (ScheduleStatus.ACTIVE, 0)
    assert again.next_execution_at is not None and again.next_execution_at > then + timedelta(hours=2)
    assert fire_command_id("s1", again.next_execution_at.isoformat()) != fire_command_id("s1", then.isoformat())


def test_resume_refuses_a_failed_schedule_past_a_cap(manager, redis, acme_caps) -> None:
    from motet.core.orchestration.scheduling import caps

    _store(manager, "s1")
    _fail(manager, "s1", 3)
    _store(manager, "live1")
    _store(manager, "live2")  # the person's two since it failed
    with pytest.raises(caps.ScheduleCapReached, match="acme-user has 2"):
        manager.resume_schedule("s1", tenant_id="acme")
    assert manager.get_schedule("s1").status == ScheduleStatus.FAILED and redis.zscore(due.DUE_KEY, "s1") is None

    _store(manager, "declared", counted=False)  # a bundle's declared schedule counts toward no cap
    _fail(manager, "declared", 3)
    assert manager.resume_schedule("declared", tenant_id="acme")

    assert manager.delete_schedule("live1", tenant_id="acme")
    assert manager.resume_schedule("s1", tenant_id="acme")  # room again


def test_a_failed_schedule_past_its_end_is_not_resumed(manager, redis, acme_caps) -> None:
    _store(manager, "s1", max_executions=1, execution_count=1)
    _fail(manager, "s1", 3)
    assert manager.get_schedule("s1").status == ScheduleStatus.FAILED
    assert not manager.resume_schedule("s1", tenant_id="acme")
    assert manager.get_schedule("s1").status == ScheduleStatus.FAILED and redis.zscore(due.DUE_KEY, "s1") is None


def test_a_change_request_resumes_a_failed_schedule_and_names_the_states_it_takes(manager, acme_caps) -> None:
    from motet.core.orchestration.scheduling import requests

    def change(sid: str) -> Dict[str, Any]:
        return requests.change_schedule_for(manager, schedule_id=sid, action="resume", tenant_id="acme",
                                            project_id="prod", principal_id="acme-user")

    _store(manager, "s1")
    _fail(manager, "s1", 3)
    answer = change("s1")
    assert (answer["status"], answer["current_status"]) == ("success", "active")
    with pytest.raises(ValueError, match="already active"):
        change("s1")
    manager.cancel_schedule("s1", tenant_id="acme")
    with pytest.raises(ValueError, match="must be paused or failed"):
        change("s1")
    _store(manager, "s2", max_executions=1, execution_count=1)
    _fail(manager, "s2", 3)
    with pytest.raises(ValueError, match="past its end"):
        change("s2")


def test_the_checks_read_only_what_is_due(manager, redis) -> None:
    _store(manager, "now", schedule_type=ScheduleType.DELAYED, scheduled_at=NOW - timedelta(seconds=1),
           interval_seconds=None)
    _store(manager, "later", schedule_type=ScheduleType.DELAYED, scheduled_at=NOW + timedelta(hours=1),
           interval_seconds=None)
    redis.set(due.BUILT_KEY, "1")
    assert [s.schedule_id for s in manager.get_schedules_ready_for_execution()] == ["now"]


def test_a_flushed_due_set_is_rebuilt_from_the_record(manager, redis) -> None:
    _store(manager, "rec", last_execution_at=NOW - timedelta(seconds=90))
    _store(manager, "paused")
    manager.suspend_schedule("paused", tenant_id="acme")
    redis.flushdb()

    ready = manager.get_schedules_ready_for_execution()

    assert [s.schedule_id for s in ready] == ["rec"]  # due 60 s after its last run, which has passed
    assert redis.exists(due.BUILT_KEY) and redis.zscore(due.DUE_KEY, "paused") is None


def _bare_storage() -> ScheduleStorage:
    storage = ScheduleStorage.__new__(ScheduleStorage)
    storage._encryption_service = None
    return storage


def test_a_schedule_envelope_that_does_not_open_is_unreadable_and_an_outage_is_itself(monkeypatch) -> None:
    from motet.core.security import envelope_helper
    from motet.core.security.encryption_service import EncryptionError, SealedDataMismatch
    from motet.core.security.record_errors import RecordUnreadable

    with pytest.raises(RecordUnreadable):
        _bare_storage()._decrypt_sensitive_fields({"tenant_id": "acme"}, "s1")

    def mismatch(*_a: Any, **_k: Any) -> Any:
        raise SealedDataMismatch("wrong key or AAD")

    monkeypatch.setattr(envelope_helper, "envelope_decrypt_bytes", mismatch)
    with pytest.raises(RecordUnreadable):
        _bare_storage()._decrypt_sensitive_fields({"tenant_id": "acme", "_sensitive_envelope": {"x": 1}}, "s1")

    def outage(*_a: Any, **_k: Any) -> Any:
        raise EncryptionError("KEK fetch failed")

    monkeypatch.setattr(envelope_helper, "envelope_decrypt_bytes", outage)
    with pytest.raises(EncryptionError) as raised:
        _bare_storage()._decrypt_sensitive_fields({"tenant_id": "acme", "_sensitive_envelope": {"x": 1}}, "s1")
    assert not isinstance(raised.value, RecordUnreadable)
