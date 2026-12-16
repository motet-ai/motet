"""
Motet - "Records changed" publish tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Every writer of a record a page watches says so: ``records_changed``
    publishes one message on ``{tenant}:records:changed`` (never without a
    tenant or a record, never raising; a sleeping tenant's ``ASLEEP``
    answer is logged at info, any other failure as a warning); the schedule record publishes
    ``schedules`` after each write that lands and nothing for one that does
    not; an API write route with the ``publishes`` dependency publishes
    after it succeeds and nothing when it is refused.

Dependencies:
    - motet.core.records.changed; motet.core.orchestration.scheduling.schedule_record
    - motet.interfaces.api.shared.records_changed (through a check settings route)

Usage:
    pytest tests/unit/core/test_records_changed.py -q
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterator, List, Tuple

import pytest

from motet.core.records import changed


class _Publisher:
    def __init__(self, fail: bool = False) -> None:
        self.fail, self.sent = fail, []

    def publish(self, channel: str, message: str) -> int:
        if self.fail:
            raise ConnectionError("valkey down")
        self.sent.append((channel, json.loads(message)))
        return 1


def test_one_message_names_the_records_and_task_ids() -> None:
    pub = _Publisher()
    changed.records_changed("Acme", ["runs", "cost", "runs"], task_ids=["t1", "t1", "t2"], redis=pub)
    ((channel, body),) = pub.sent
    assert channel == "acme:records:changed"
    assert body["records"] == ["cost", "runs"] and body["task_ids"] == ["t1", "t2"]


def test_nothing_is_published_without_a_tenant_or_a_record_and_a_failure_never_raises() -> None:
    pub = _Publisher()
    changed.records_changed("", {"runs"}, redis=pub)
    changed.records_changed("acme", set(), redis=pub)
    assert pub.sent == []
    changed.records_changed("acme", {"runs"}, redis=_Publisher(fail=True))  # logged, not raised


class _TenantPublishers:
    """One client for every tenant's channel, as the portal client is: a sleeping tenant's answers ``ASLEEP``."""

    def __init__(self, asleep: set) -> None:
        self.asleep, self.sent = asleep, []

    def publish(self, channel: str, message: str) -> int:
        from redis.exceptions import ResponseError

        tenant = channel.split(":", 1)[0]
        if tenant in self.asleep:
            raise ResponseError(f"ASLEEP tenant '{tenant}''s Valkey is asleep")
        self.sent.append(channel)
        return 1


def test_a_sleeping_tenants_notice_logs_at_info_beside_an_awake_one() -> None:
    from structlog.testing import capture_logs

    pub = _TenantPublishers({"acme"})
    with capture_logs() as logs:
        changed.records_changed("acme", {"seat_usage"}, redis=pub)
        changed.records_changed("globex", {"seat_usage"}, redis=pub)
    assert pub.sent == ["globex:records:changed"]
    assert [(e["event"], e["log_level"], e["tenant_id"]) for e in logs] == [
        ("records_changed_publish_asleep", "info", "acme")]


def test_any_other_publish_failure_still_warns() -> None:
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        changed.records_changed("acme", {"seat_usage"}, redis=_Publisher(fail=True))
    assert [(e["event"], e["log_level"]) for e in logs] == [("records_changed_publish_failed", "warning")]


def test_task_ids_are_capped() -> None:
    pub = _Publisher()
    changed.records_changed("acme", {"runs"}, task_ids=[f"t{i}" for i in range(80)], redis=pub)
    assert len(pub.sent[0][1]["task_ids"]) == changed.MAX_TASK_IDS


class _Cur:
    """A cursor that answers each UPDATE / DELETE with its tenant, or with no row."""

    def __init__(self, found: bool) -> None:
        self.found, self.rowcount, self.sql = found, 0, []
        self.connection = self

    def transaction(self) -> Any:
        from contextlib import nullcontext

        return nullcontext()

    def execute(self, sql: str, params: Any = None) -> None:
        self.sql.append(sql)
        self.rowcount = 1 if self.found else 0

    def fetchone(self) -> Any:
        return ("acme",) if self.found else None


class _Pool:
    def __init__(self, cur: _Cur) -> None:
        self.cur = cur

    def run(self, _name: str, fn: Any) -> Any:
        return fn(self.cur)


@pytest.mark.parametrize("found", [True, False])
def test_the_schedule_record_publishes_after_a_write_that_lands(monkeypatch: pytest.MonkeyPatch, found: bool) -> None:
    from motet.core.orchestration.scheduling.schedule_record import PostgresScheduleRecord

    told: List[Tuple[str, set]] = []
    monkeypatch.setattr(changed, "records_changed", lambda tid, records, **kw: told.append((tid, set(records))))
    record = PostgresScheduleRecord.__new__(PostgresScheduleRecord)
    monkeypatch.setattr(PostgresScheduleRecord, "pool", property(lambda self: _Pool(_Cur(found))))
    assert record.set_status("s1", "paused", only_from=("active",)) is found
    assert record.update_fields("s1", {"last_execution_at": "now"}) is found
    assert record.delete("s1") is found
    assert told == ([("acme", {"schedules"})] * 3 if found else [])


ADA = {"X-Principal-Id": "ada", "X-Tenant-Id": "acme", "X-Project-Id": "default"}
ADMIN = {**ADA, "X-Principal-Id": "admin", "X-Roles": "tenant-admin"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> Iterator[Any]:
    from fastapi.testclient import TestClient

    from tests.fixtures.memory_redis import MemoryRedis

    redis = MemoryRedis()
    for name in ("get_portal_redis_client", "get_sync_redis_client"):
        monkeypatch.setattr(f"motet.core.distributed.redis_manager.{name}", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda envelope, strict=False: None)
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    memory_records["tenant"].seed("acme", "research")
    from motet.interfaces.http import create_app

    yield TestClient(create_app())


def test_a_write_route_publishes_after_it_succeeds_and_not_when_refused(client: Any,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    told: List[Tuple[str, set]] = []
    monkeypatch.setattr(changed, "records_changed", lambda tid, records, **kw: told.append((tid, set(records))))
    body = {"check": "secrets", "mode": "block"}
    assert client.put("/api/v1/checks/settings", headers=ADA, json=body).status_code == 403
    assert told == []
    assert client.put("/api/v1/checks/settings", headers=ADMIN, json=body).status_code == 200
    assert told == [("acme", {"policy"})]
