"""
Motet - Alarm Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    An alarm is an error log line and a counter by label; the counters read
    back as fixed Prometheus series; a budget check that cannot read its
    counters lets the call through and raises the fail-open alarm; an
    ingest that finds entries trimmed before it read them, or read and
    trimmed before it could write them, raises the lost-entries alarm
    once, with their number, and drains on.

Dependencies:
    - motet.core.distributed.alarms
    - motet.core.cost.budget_enforcer: the fail-open path
    - motet.core.audit.ingest: ``drain_tenant`` over MemoryRedis streams
    - tests.fixtures.memory_redis: MemoryRedis, whose streams and groups keep Valkey's counts across a trim

Usage:
    pytest tests/unit/core/test_alarms.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
from structlog.testing import capture_logs

from motet.core.distributed import alarms
from tests.fixtures.memory_redis import MemoryRedis


def test_an_alarm_is_a_log_line_and_a_count_by_label() -> None:
    redis = MemoryRedis()
    with capture_logs() as logs:
        alarms.raise_alarm(alarms.BUDGET_CHECK_FAILED_OPEN, "acme", redis=redis, error="connection refused")
        alarms.raise_alarm(alarms.BUDGET_CHECK_FAILED_OPEN, "acme", redis=redis)
        alarms.raise_alarm(alarms.INGEST_ENTRIES_LOST, "cost", redis=redis, tenant_id="acme")
    assert [(e["event"], e["log_level"], e["label"]) for e in logs] == [
        ("alarm_budget_check_failed_open", "error", "acme"), ("alarm_budget_check_failed_open", "error", "acme"),
        ("alarm_ingest_entries_lost", "error", "cost")]
    assert alarms.read_alarms(redis=redis) == {"ingest_entries_lost": {"cost": 1}, "budget_check_failed_open": {"acme": 2},
                                               "ingest_lagging": {}, "tenant_valkey_stale_copy": {}, "tenant_valkey_not_answering": {},
                                               "people_sweep_truncated": {}, "platform_job_over_interval": {},
                                               "platform_job_over_lock": {}}
    with pytest.raises(ValueError):
        alarms.raise_alarm("not_an_alarm", redis=redis)


def test_a_counting_failure_keeps_the_log_line_and_never_raises() -> None:
    class _Down:
        def hincrby(self, *a: Any) -> None:
            raise ConnectionError("valkey away")

    with capture_logs() as logs:
        alarms.raise_alarm(alarms.INGEST_ENTRIES_LOST, "audit", redis=_Down())
    assert [e["event"] for e in logs] == ["alarm_ingest_entries_lost", "alarm_count_failed"]


def test_the_metrics_lines_are_a_fixed_set_of_series() -> None:
    text = alarms.metrics_lines({"budget_check_failed_open": {"acme": 3, 'we"ird': 1}})
    assert 'motet_alarm_total{alarm="ingest_entries_lost",label=""} 0' in text
    assert 'motet_alarm_total{alarm="budget_check_failed_open",label="acme"} 3' in text
    assert 'motet_alarm_total{alarm="budget_check_failed_open",label="we\\"ird"} 1' in text
    assert text.startswith("# HELP motet_alarm_total")


def test_a_budget_check_that_cannot_read_its_counters_allows_and_alarms(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.cost.budget_enforcer import BudgetEnforcer, EnforcementAction

    class _Down:
        def __getattr__(self, name: str) -> Any:
            def _fail(*a: Any, **k: Any) -> None:
                raise ConnectionError("valkey away")
            return _fail

    raised: List[Any] = []
    monkeypatch.setattr("motet.core.cost.budget_enforcer.get_sync_redis_client", lambda *a, **k: _Down())
    monkeypatch.setattr(alarms, "raise_alarm", lambda name, label="", **facts: raised.append((name, label, facts)))
    assert BudgetEnforcer().check_budget("acme").action == EnforcementAction.ALLOW
    assert [(n, l) for n, l, _ in raised] == [(alarms.BUDGET_CHECK_FAILED_OPEN, "acme")]
    assert raised[0][2]["error_type"] == "ConnectionError"


def _lost(redis: Any, key: str) -> int:
    """``ingest._lost_unread`` over the stream's and the group's rows, read now."""
    from motet.core.audit import ingest

    return ingest._lost_unread(ingest._stream_row(redis.xinfo_stream(key)), ingest._group_row(redis.xinfo_groups(key)))


def test_entries_trimmed_before_the_ingest_read_them_raise_the_alarm_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.audit import ingest
    from motet.core.audit.events import audit_stream_key, dispatched_event

    redis = MemoryRedis()
    key = audit_stream_key("acme")
    envelope = {"command_id": "cmd-1", "command_type": "core.agent_turn", "tenant_id": "acme",
                "principal_id": "user-1", "created_at": "2026-10-19T12:00:00"}
    for n in range(4):
        redis.xadd(key, dispatched_event({**envelope, "command_id": f"cmd-{n}"}, queue_name="worker.w1"))
    ingest._ensure_group(redis, key)
    first_two = redis.xreadgroup(ingest.GROUP, "c1", {key: ">"}, count=2)[0][1]
    redis.xack(key, ingest.GROUP, *[eid for eid, _ in first_two])
    redis.xdel(key, *[eid for eid, _ in first_two])
    assert _lost(redis, key) == 0  # the ingest's own deletes are no loss
    redis.xtrim(key, maxlen=1)  # the third entry, never delivered, is gone
    assert redis.xinfo_groups(key)[0]["lag"] == 1  # a number still, as a server answers: the lag does not show it
    assert _lost(redis, key) == 1

    raised: List[Any] = []
    monkeypatch.setattr(alarms, "raise_alarm", lambda name, label="", **facts: raised.append((name, label, facts)))
    written: List[Dict[str, Any]] = []

    class _Conn:
        pass

    spec = ingest.StreamSpec("audit", audit_stream_key, ingest._audit_row, lambda conn, rows: written.extend(rows) or len(rows))
    counts = ingest.drain_tenant(redis, _Conn(), "acme", consumer="c1", spec=spec)
    assert counts["written"] == 1 and len(written) == 1
    assert [(n, l, f["tenant_id"], f["entries"]) for n, l, f in raised] == [(alarms.INGEST_ENTRIES_LOST, "audit", "acme", 1)]
    # The read put the group's count right: a second pass is quiet, with new entries or without.
    assert _lost(redis, key) == 0
    redis.xadd(key, dispatched_event({**envelope, "command_id": "cmd-9"}, queue_name="worker.w1"))
    assert _lost(redis, key) == 0
    ingest.drain_tenant(redis, _Conn(), "acme", consumer="c1", spec=spec)
    assert len(raised) == 1 and len(written) == 2


def test_entries_read_and_trimmed_before_they_were_written_raise_the_alarm_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.audit import ingest
    from motet.core.audit.events import audit_stream_key, dispatched_event

    redis = MemoryRedis()
    key = audit_stream_key("acme")
    envelope = {"command_type": "core.agent_turn", "tenant_id": "acme", "principal_id": "user-1",
                "created_at": "2026-12-01T12:00:00"}
    for n in range(4):
        redis.xadd(key, dispatched_event({**envelope, "command_id": f"cmd-{n}"}, queue_name="worker.w1"))
    raised: List[Any] = []
    monkeypatch.setattr(alarms, "raise_alarm", lambda name, label="", **facts: raised.append((name, label, facts)))
    written: List[Dict[str, Any]] = []
    away = {"database": True}

    def _write(conn: Any, rows: List[Dict[str, Any]]) -> int:
        if away["database"]:
            raise RuntimeError("database unavailable")
        written.extend(rows)
        return len(rows)

    spec = ingest.StreamSpec("audit", audit_stream_key, ingest._audit_row, _write)
    (drain,) = ingest.drain_streams(redis, None, "acme", [spec], consumer="c1")  # all four read, none written
    assert drain.error is not None and raised == []
    redis.xtrim(key, maxlen=2)  # the cap takes two of them while they wait
    # Still away: the two are told and acknowledged; the two the stream holds wait on.
    (drain,) = ingest.drain_streams(redis, None, "acme", [spec], consumer="c1")
    assert [(n, l, f["entries"], f["unread"], f["pending"]) for n, l, f in raised] == [
        (alarms.INGEST_ENTRIES_LOST, "audit", 2, 0, 2)]
    assert drain.error is not None and redis.xinfo_groups(key)[0]["pending"] == 2
    # Idle for the takeover time and trimmed again: the takeover's reply is what names the next one.
    redis.xtrim(key, maxlen=1)
    monkeypatch.setattr(ingest, "RECLAIM_IDLE_MS", 0)
    away["database"] = False
    (drain,) = ingest.drain_streams(redis, None, "acme", [spec], consumer="c1")
    assert [(f["entries"], f["unread"], f["pending"]) for _n, _l, f in raised[1:]] == [(1, 0, 1)]
    assert drain.error is None and [row["command_id"] for row in written] == ["cmd-3"]
    assert redis.xlen(key) == 0 and redis.xinfo_groups(key)[0]["pending"] == 0
    ingest.drain_streams(redis, None, "acme", [spec], consumer="c1")
    assert len(raised) == 2


def test_the_loss_is_told_from_the_counts_and_from_nothing_less() -> None:
    from motet.core.audit import ingest

    def lost(stream: Optional[Dict[str, Any]], group: Optional[Dict[str, Any]]) -> int:
        return ingest._lost_unread(stream, group)

    stream = {"entries-added": 9, "length": 2, "recorded-first-entry-id": "8-0"}
    group = {"name": ingest.GROUP, "entries-read": 4, "last-delivered-id": "4-0", "pending": 0}
    assert lost(stream, group) == 3  # five added since the group's last read, two of them left
    assert lost({**stream, "length": 5, "recorded-first-entry-id": "5-0"}, group) == 0  # all five still there
    # A batch read and not yet written sits at or before the last delivered id: nothing past it was trimmed.
    assert lost({**stream, "recorded-first-entry-id": "4-0"}, group) == 0
    # A group that has delivered nothing has no count; an empty stream is read by no visit that could set one right.
    assert lost(stream, {**group, "entries-read": None}) == 0
    assert lost({**stream, "length": 0, "recorded-first-entry-id": "0-0"}, group) == 0
    # A read that failed (the stream is not there, Valkey is away) is no alarm.
    assert lost(None, group) == 0 and lost(stream, None) == 0
    assert ingest._stream_row(ConnectionError("valkey away")) is None and ingest._group_row(ConnectionError("away")) is None
