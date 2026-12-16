"""
Motet - Stopped Schedule Notice Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    Unit tests for ``scheduling.stop_notices``: who is mailed about a
    schedule that ended failed (its owner, else the organization's admins,
    never a person an organization's own identity provider signs in), the
    ``core.schedule_stopped`` event, and the mail pass: one mail a person
    every 10 minutes listing every schedule of theirs still stopped, with a
    link and no error, put back when the server could not take it and
    dropped when it refused the address for good.

Dependencies:
    - pytest: fixtures and monkeypatch
    - tests.fixtures.memory_redis.MemoryRedis: the platform Valkey's queue

Usage:
    pytest tests/unit/core/test_schedule_stop_notices.py -q

Notes:
    - The directory, the schedule storage and the mail server are fakes;
      nothing is sent.
"""

from __future__ import annotations

import smtplib
from typing import Any, Dict, List, Optional, Sequence

import pytest

from motet.core.commands.distributed import ScheduleType
from motet.core.orchestration.scheduling import stop_notices
from motet.core.orchestration.scheduling.models import ScheduleMetadata, ScheduleStatus
from motet.core.security.principal_directory import PrincipalEntry
from tests.fixtures.memory_redis import MemoryRedis


class Directory:
    def __init__(self, *entries: PrincipalEntry) -> None:
        self.entries = {e.principal_id: e for e in entries}

    def lookup(self, tenant_ids: Optional[Sequence[str]], ids: Any) -> Dict[str, PrincipalEntry]:
        return {i: self.entries[i] for i in ids if i in self.entries and self.entries[i].tenant_id in tenant_ids}

    def people(self, tenant_id: str, *, limit: int = 500) -> List[PrincipalEntry]:
        return [e for e in self.entries.values() if e.tenant_id == tenant_id and e.kind == "person" and not e.provider]


class Storage:
    def __init__(self, *schedules: ScheduleMetadata) -> None:
        self.schedules = {s.schedule_id: s for s in schedules}

    def retrieve_schedule(self, schedule_id: str, *, decrypt_sensitive: bool = True,
                          tenant_id: Optional[str] = None) -> Optional[ScheduleMetadata]:
        found = self.schedules.get(schedule_id)
        return found if found is not None and found.tenant_id == tenant_id else None


ALICE = PrincipalEntry("acme", "alice", "Alice", "alice@acme.test", roles=("member",))
ADMIN = PrincipalEntry("acme", "boss", "Boss", "boss@acme.test", roles=("tenant-admin",))
NO_MAIL = PrincipalEntry("acme", "nomail", "No Mail", "", roles=("member",))


def _schedule(sid: str, owner: str, *, name: Optional[str] = None, failures: int = 3,
              status: ScheduleStatus = ScheduleStatus.FAILED, **fields: Any) -> ScheduleMetadata:
    return ScheduleMetadata(schedule_id=sid, command_id=f"c-{sid}", command_type="core.agent_turn",
                            schedule_type=fields.pop("schedule_type", ScheduleType.RECURRING), interval_seconds=60,
                            tenant_id="acme", project_id="prod", created_by=owner, name=name, status=status,
                            consecutive_failures=failures, last_error="RuntimeError: secret customer text", **fields)


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    from motet.core.workers import core_events

    seen: List[Dict[str, Any]] = []
    monkeypatch.setattr(core_events, "publish_core_event",
                        lambda kind, data, **kw: seen.append({"kind": kind, "data": data, **kw}))
    return seen


class Mailer:
    def __init__(self, error: Optional[BaseException] = None) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.error = error

    def settings_for(self, address: str) -> Dict[str, str]:
        return {"to": address}

    def send(self, settings: Dict[str, str], subject: str, body: str) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append({"to": settings["to"], "subject": subject, "body": body})


def _pass(redis: MemoryRedis, directory: Directory, storage: Storage, mailer: Mailer) -> Dict[str, Any]:
    return stop_notices.mail_due(redis=redis, directory=directory, storage=storage, send=mailer.send,
                                 settings_for=mailer.settings_for, app_url="https://motet.example")


def test_the_owner_is_mailed_else_the_admins_and_never_an_identity_providers_person() -> None:
    directory = Directory(ALICE, ADMIN, NO_MAIL)
    assert stop_notices.mail_recipients("acme", "alice", directory=directory) == ["alice"]
    assert stop_notices.mail_recipients("acme", "service:shop:sync", directory=directory) == ["boss"]
    assert stop_notices.mail_recipients("acme", "nomail", directory=directory) == ["boss"]
    assert stop_notices.mail_recipients("acme", "someone-gone", directory=directory) == ["boss"]
    assert stop_notices.mail_recipients("acme", "", directory=directory) == ["boss"]
    assert stop_notices.mail_recipients("acme", "idp:shopapp:customer-7", directory=directory) == []


def test_a_stop_publishes_its_event_and_queues_its_owner(events: List[Dict[str, Any]]) -> None:
    redis = MemoryRedis()
    schedule = _schedule("s1", "alice", name="Daily report")

    assert stop_notices.announce_stop(schedule, redis=redis, directory=Directory(ALICE, ADMIN)) == ["alice"]

    assert len(events) == 1
    event = events[0]
    assert event["kind"] == "core.schedule_stopped" and event["tenant_id"] == "acme"
    assert event["project_id"] == "prod"
    assert event["data"] == {"schedule_id": "s1", "status": "failed", "name": "Daily report",
                             "command_type": "core.agent_turn", "principal_id": "alice", "project_id": "prod",
                             "failed_runs": 3, "recurring": True}
    assert "last_error" not in event["data"]
    assert redis.lrange("motet:schedule_stops:queue:acme:alice", 0, -1) in (["s1"], [b"s1"])


def test_the_event_names_a_kind_the_sdk_delivers_to_handlers() -> None:
    from motet_sdk.event_catalog import ScheduleStopped, is_triggerable, model_for_kind

    assert model_for_kind("core.schedule_stopped") is ScheduleStopped
    assert is_triggerable({"kind": "core.schedule_stopped", "provenance": {"publisher": "core"}})
    ScheduleStopped.model_validate({"event_id": "e", "kind": "core.schedule_stopped", "source": "scheduler",
                                    "data": {"schedule_id": "s1", "failed_runs": 3}})


def test_one_mail_lists_every_stopped_schedule_with_a_link_and_no_error(events: List[Dict[str, Any]]) -> None:
    redis, directory, mailer = MemoryRedis(), Directory(ALICE, ADMIN), Mailer()
    first = _schedule("s1", "alice", name="Daily report")
    second = _schedule("s2", "alice", failures=1, schedule_type=ScheduleType.DELAYED)
    for schedule in (first, second):
        stop_notices.announce_stop(schedule, redis=redis, directory=directory)

    counts = _pass(redis, directory, Storage(first, second), mailer)

    assert counts["mailed"] == 1 and counts["schedules"] == 2
    [mail] = mailer.sent
    assert mail["to"] == "alice@acme.test"
    assert mail["subject"] == "2 schedules in acme stopped"
    assert "- Daily report (3 failed runs in a row)" in mail["body"]
    assert "- core.agent_turn schedule s2 (1 failed run in a row)" in mail["body"]
    assert "https://motet.example/chat/acme" in mail["body"]
    assert "They do not run again until someone resumes them." in mail["body"]
    assert "secret customer text" not in mail["body"] and "RuntimeError" not in mail["body"]
    assert not redis.smembers("motet:schedule_stops:waiting")


def test_a_person_mailed_in_the_last_ten_minutes_waits(events: List[Dict[str, Any]]) -> None:
    redis, directory, mailer = MemoryRedis(), Directory(ALICE), Mailer()
    first, later = _schedule("s1", "alice"), _schedule("s2", "alice")
    storage = Storage(first, later)
    stop_notices.announce_stop(first, redis=redis, directory=directory)
    _pass(redis, directory, storage, mailer)
    stop_notices.announce_stop(later, redis=redis, directory=directory)

    counts = _pass(redis, directory, storage, mailer)

    assert counts["mailed"] == 0 and counts["waiting"] == 1
    assert len(mailer.sent) == 1
    redis.delete("motet:schedule_stops:mailed:acme:alice")  # ten minutes later
    assert _pass(redis, directory, storage, mailer)["mailed"] == 1
    assert "A schedule in acme stopped" == mailer.sent[1]["subject"]
    assert "It does not run again until someone resumes it." in mailer.sent[1]["body"]


def test_a_schedule_resumed_or_deleted_before_the_mail_is_left_out(events: List[Dict[str, Any]]) -> None:
    redis, directory, mailer = MemoryRedis(), Directory(ALICE), Mailer()
    resumed = _schedule("s1", "alice", status=ScheduleStatus.ACTIVE)
    stop_notices.announce_stop(resumed, redis=redis, directory=directory)
    stop_notices.announce_stop(_schedule("gone", "alice"), redis=redis, directory=directory)

    _pass(redis, directory, Storage(resumed), mailer)

    assert mailer.sent == []
    assert not redis.smembers("motet:schedule_stops:waiting")


def test_a_bundles_schedule_mails_the_admins_with_the_manage_link(events: List[Dict[str, Any]]) -> None:
    redis, directory, mailer = MemoryRedis(), Directory(ALICE, ADMIN), Mailer()
    schedule = _schedule("s1", "service:shop:sync", name="Sync orders")
    stop_notices.announce_stop(schedule, redis=redis, directory=directory)

    _pass(redis, directory, Storage(schedule), mailer)

    [mail] = mailer.sent
    assert mail["to"] == "boss@acme.test"
    assert "as an admin of the organization" in mail["body"]
    assert "https://motet.example/manage/acme/automations/schedules" in mail["body"]


@pytest.mark.parametrize("error", [
    OSError("connection refused"),
    smtplib.SMTPRecipientsRefused({"alice@acme.test": (450, b"mailbox busy")}),
], ids=["server down", "address refused for now"])
def test_a_mail_the_server_could_not_take_is_queued_again(events: List[Dict[str, Any]],
                                                          error: BaseException) -> None:
    redis, directory = MemoryRedis(), Directory(ALICE)
    schedule = _schedule("s1", "alice")
    stop_notices.announce_stop(schedule, redis=redis, directory=directory)

    counts = _pass(redis, directory, Storage(schedule), Mailer(error=error))

    assert counts["failed"] == 1
    assert not redis.exists("motet:schedule_stops:mailed:acme:alice")
    mailer = Mailer()
    assert _pass(redis, directory, Storage(schedule), mailer)["mailed"] == 1
    assert len(mailer.sent) == 1


def test_an_address_the_server_refuses_for_good_is_dropped(events: List[Dict[str, Any]]) -> None:
    redis, directory = MemoryRedis(), Directory(ALICE)
    schedule = _schedule("s1", "alice")
    stop_notices.announce_stop(schedule, redis=redis, directory=directory)
    refused = smtplib.SMTPRecipientsRefused({"alice@acme.test": (550, b"no such mailbox")})

    counts = _pass(redis, directory, Storage(schedule), Mailer(error=refused))

    assert counts["dropped"] == 1 and counts["failed"] == 0
    assert not redis.smembers("motet:schedule_stops:waiting")
    mailer = Mailer()
    assert _pass(redis, directory, Storage(schedule), mailer)["mailed"] == 0
    assert mailer.sent == []


def test_without_a_mail_server_the_queue_is_dropped(events: List[Dict[str, Any]]) -> None:
    redis, directory = MemoryRedis(), Directory(ALICE)
    schedule = _schedule("s1", "alice")
    stop_notices.announce_stop(schedule, redis=redis, directory=directory)

    counts = stop_notices.mail_due(redis=redis, directory=directory, storage=Storage(schedule),
                                   send=Mailer().send, settings_for=lambda address: None, app_url="")

    assert counts["dropped"] == 1
    assert not redis.smembers("motet:schedule_stops:waiting")


def test_every_queue_key_lives_on_the_platform_valkey() -> None:
    from motet.core.valkey_gateway.planes import plane_of

    keys = [stop_notices.WAITING_KEY, f"{stop_notices.QUEUE_PREFIX}acme:alice",
            f"{stop_notices.MAILED_PREFIX}acme:alice"]
    assert {plane_of(key).name for key in keys} == {"platform"}
