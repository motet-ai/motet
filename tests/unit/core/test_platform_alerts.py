"""
Motet - Platform Alerts Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    The alerts service mails an alarm counter that rose (one message per
    alarm, its labels listed; nothing for counts it found at its first
    pass), a platform line that is not ``ok``, fewer members live than the
    stack runs for two minutes (a deploy replaces them one at a time and
    mails nothing), and a platform Valkey that does not answer, which
    keeps every other condition open.

Dependencies:
    - motet.core.observability.platform_alerts
    - tests.fixtures.memory_redis: MemoryRedis standing in for the platform Valkey

Usage:
    pytest tests/unit/core/test_platform_alerts.py -q
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, List, Tuple

import pytest

from motet.core.distributed import alarms
from motet.core.observability import platform_alerts
from motet.core.observability.alert_mail import AlertBook, MailSettings
from motet.core.workers.platform_member import MEMBERS_KEY
from tests.fixtures.memory_redis import MemoryRedis

SETTINGS = MailSettings(host="mail.example.test", port=25, sender="alerts@example.test", recipients=("ops@example.test",))


@pytest.fixture
def mails(monkeypatch: pytest.MonkeyPatch) -> List[Tuple[str, str]]:
    sent: List[Tuple[str, str]] = []
    monkeypatch.setattr("motet.core.observability.alert_mail.send_alert",
                        lambda settings, subject, body: sent.append((subject, body)))
    return sent


def _member(redis: MemoryRedis, name: str, *, age: float = 1.0, **row: Any) -> None:
    redis.hset(MEMBERS_KEY, name, json.dumps({"updated_at": time.time() - age, **row}))


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> List[float]:
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    return now


def _pass(book: AlertBook, redis: Any, members: int = 2) -> int:
    return platform_alerts.run_pass(book, SETTINGS, source="stack", members=members, client=redis)


def test_an_alarm_that_rose_is_one_message_listing_its_labels(tmp_path: Path, mails: List[Tuple[str, str]]) -> None:
    redis = MemoryRedis()
    _member(redis, "platform_a")
    _member(redis, "platform_b")
    alarms.raise_alarm(alarms.INGEST_LAGGING, "audit", redis=redis)
    book = AlertBook(tmp_path / "state.json")
    assert _pass(book, redis) == 0 and mails == []  # the first pass only records the counts

    alarms.raise_alarm(alarms.BUDGET_CHECK_FAILED_OPEN, "acme", redis=redis)
    alarms.raise_alarm(alarms.BUDGET_CHECK_FAILED_OPEN, "globex", redis=redis)
    alarms.raise_alarm(alarms.PLATFORM_JOB_OVER_LOCK, "imf.seats.roll", redis=redis)
    _pass(book, redis)
    assert sorted(subject for subject, _ in mails) == [
        "[stack] opened: alarm budget_check_failed_open rose: acme +1 (1 in all), globex +1 (1 in all)",
        "[stack] opened: alarm platform_job_over_lock rose: imf.seats.roll +1 (1 in all)",
    ]
    mails.clear()
    _pass(book, redis)
    assert mails == []  # no new rise, not yet quiet for 10 minutes


def test_the_platform_line_and_its_members(tmp_path: Path, mails: List[Tuple[str, str]], clock: List[float]) -> None:
    redis = MemoryRedis()
    _member(redis, "platform_a", commands_ok=False, missing_commands=["core.ensure_tenant_seat"])
    _pass(AlertBook(tmp_path / "state.json"), redis)
    assert [subject for subject, _ in mails] == [
        "[stack] opened: platform degraded; freshest heartbeat 1.0 s old; missing commands core.ensure_tenant_seat",
    ]
    mails.clear()
    for _ in range(4):  # a restart of the alerts service on each pass: what it saw is on its volume
        assert mails == []
        clock[0] += 30
        _member(redis, "platform_a", commands_ok=False, missing_commands=["core.ensure_tenant_seat"])
        book = AlertBook(tmp_path / "state.json")
        _pass(book, redis)
    assert [subject for subject, _ in mails] == ["[stack] opened: 1 of 2 platform members live"]
    mails.clear()
    redis.delete(MEMBERS_KEY)
    _pass(book, redis)
    # down: the health condition stays open (mailed already), the member count is not checked while down
    assert mails == [] and "platform_members" in book.conditions


def test_a_deploy_that_replaces_the_members_in_turn_mails_nothing(
    tmp_path: Path, mails: List[Tuple[str, str]], clock: List[float]
) -> None:
    redis = MemoryRedis()
    book = AlertBook(tmp_path / "state.json")
    live = [("platform_a", "platform_b"), ("platform_b",), ("platform_a",), ("platform_a",), ("platform_a", "platform_b")]
    for members in [*live, *live]:  # two deploys: the second counts from its own first short pass
        redis.delete(MEMBERS_KEY)
        for name in members:
            _member(redis, name)
        _pass(book, redis)
        clock[0] += 30
    assert mails == [] and platform_alerts.MEMBERS not in book.conditions


def test_a_silent_valkey_is_mailed_and_holds_the_rest(tmp_path: Path, mails: List[Tuple[str, str]]) -> None:
    class _Down:
        def __getattr__(self, name: str) -> Any:
            def _fail(*a: Any, **k: Any) -> None:
                raise ConnectionError("valkey away")
            return _fail

    book = AlertBook(tmp_path / "state.json", clear_after=0)
    book.sent(book.observe({"platform_health": "platform stale"}, now=0)[0], now=0)
    _pass(book, _Down())
    assert [s for s, _ in mails] == ["[stack] opened: the platform Valkey does not answer: ConnectionError: valkey away"]
    assert "platform_health" in book.conditions  # not cleared for want of being seen


def test_a_lower_count_counts_from_zero() -> None:
    assert platform_alerts._alarm_rises({"a": {"x": 2}}, {"a": {"x": 5}}) == {"alarm:a": "alarm a rose: x +2 (2 in all)"}
    assert platform_alerts._alarm_rises({"a": {"x": 5}}, {"a": {"x": 5}}) == {}


def test_without_a_list_it_checks_and_sends_nothing(tmp_path: Path, mails: List[Tuple[str, str]]) -> None:
    redis = MemoryRedis()
    book = AlertBook(tmp_path / "state.json")
    assert platform_alerts.run_pass(book, None, source="stack", members=2, client=redis) == 0
    assert mails == []
    assert book.conditions["platform_health"]["notified_at"] is None  # mailed once a list is set
