"""
Motet - Periodic job pass reports (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Every pass of a periodic platform job is reported by its wrapper
    (``platform_job``, or ``reported_job`` for the audit ingest): one
    ``platform_job_pass`` line with the job, its time, how it ended and the
    counts it returned; ``platform_job_pass_over_interval`` past the
    interval on the task's ``schedule`` label and
    ``platform_job_pass_over_lock`` past its lock TTL, both raised as alarms; a skipped firing
    with its reason; a failure reported and re-raised; no line for a fast
    pass that did nothing; and a ``platform_job_summary`` per job every
    ``SUMMARY_SECONDS``. Every scheduled task is reported under its own
    task name and its interval resolves from its label.

Dependencies:
    - motet.core.workers.job_passes: job_pass, reported_job, the windows
    - motet.core.workers.schedule_tasks: platform_job and the periodic tasks
    - structlog.testing.capture_logs: the lines written

Usage:
    pytest tests/unit/workers/test_platform_job_passes.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from structlog.testing import capture_logs

from motet.core.workers import job_passes, schedule_tasks

pytestmark = pytest.mark.unit

PASS_EVENTS = ("platform_job_pass", "platform_job_pass_over_interval", "platform_job_pass_over_lock")


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Dict[str, float]:
    """A fresh set of windows, a fake clock, and an interval of 60 s for the test jobs."""
    job_passes.reset_for_tests()
    clock = {"now": 1000.0}
    monkeypatch.setattr(job_passes.time, "monotonic", lambda: clock["now"])
    real = job_passes.job_interval_seconds
    monkeypatch.setattr(job_passes, "job_interval_seconds",
                        lambda name: 60.0 if name.startswith("imf.test.") else real(name))
    yield clock
    job_passes.reset_for_tests()


@pytest.fixture
def clock(_clean: Dict[str, float]) -> Dict[str, float]:
    return _clean


def _lock(monkeypatch: pytest.MonkeyPatch, held: bool = False) -> List[str]:
    released: List[str] = []

    def _acquire(**kw: Any) -> Any:
        return None if held else SimpleNamespace(release_sync=lambda: released.append(kw["lock_key"]))

    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync", _acquire)
    return released


def _passes(logs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [entry for entry in logs if entry["event"] in PASS_EVENTS]


def _job(clock: Dict[str, float], seconds: float, result: Any, **kw: Any) -> Any:
    def _body() -> Any:
        clock["now"] += seconds
        return result

    return schedule_tasks.platform_job("imf.test.job", ttl_seconds=300, **kw)(_body)


def test_a_pass_that_did_work_writes_one_line_with_its_fields(monkeypatch: pytest.MonkeyPatch,
                                                               clock: Dict[str, float]) -> None:
    _lock(monkeypatch)
    result = {"status": "success", "checked": 7, "released": 2, "waiting": ["a", "b", "c"], "errors": {},
              "execution_time_ms": 1234}
    job = _job(clock, 1.5, result, saw=("checked",), deferred=("waiting",))
    with capture_logs() as logs:
        assert job() is result  # the task's result is the job's, unchanged
    [line] = _passes(logs)
    assert line == {
        "event": "platform_job_pass", "log_level": "info", "job": "imf.test.job", "outcome": "ran",
        "duration_ms": 1500.0, "interval_s": 60.0, "lock_ttl_s": 300,
        "counts": {"checked": 7, "released": 2, "waiting": 3},  # a count of 0 (``errors``) is left out
        "saw": 7, "deferred": 3, "did": 2,
    }


@pytest.mark.parametrize("seconds, event, level, alarm", [
    (61.0, "platform_job_pass_over_interval", "warning", "platform_job_over_interval"),  # the next firing skips
    (301.0, "platform_job_pass_over_lock", "error", "platform_job_over_lock"),  # a second pass can start beside it
])
def test_a_pass_that_outlives_its_interval_or_its_lease_is_an_alarm(monkeypatch: pytest.MonkeyPatch,
                                                                    clock: Dict[str, float], seconds: float,
                                                                    event: str, level: str, alarm: str) -> None:
    from motet.core.distributed import alarms
    from tests.fixtures.memory_redis import MemoryRedis

    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: redis)
    _lock(monkeypatch)
    with capture_logs() as logs:
        _job(clock, seconds, {"status": "success", "checked": 0})()  # slow even when it did nothing
    [line] = _passes(logs)
    assert (line["event"], line["log_level"], line["outcome"]) == (event, level, "ran")
    assert line["duration_ms"] == seconds * 1000
    assert (line["alarm"], line["label"]) == (alarm, "imf.test.job")
    assert alarms.read_alarms(redis=redis)[alarm] == {"imf.test.job": 1}  # counted for /metrics and the alert mail


def test_a_firing_that_finds_the_lease_held_is_reported_skipped(monkeypatch: pytest.MonkeyPatch,
                                                               clock: Dict[str, float]) -> None:
    _lock(monkeypatch, held=True)
    ran: List[bool] = []
    job = schedule_tasks.platform_job("imf.test.job", ttl_seconds=300)(lambda: ran.append(True) or {})
    with capture_logs() as logs:
        assert job()["status"] == "skipped"
    [line] = _passes(logs)
    assert ran == []
    assert (line["event"], line["outcome"], line["reason"]) == (
        "platform_job_pass", "skipped", "another run holds the job lock")


def test_a_job_that_raises_is_reported_failed_and_the_error_re_raised(monkeypatch: pytest.MonkeyPatch,
                                                                     clock: Dict[str, float]) -> None:
    released = _lock(monkeypatch)

    def _boom() -> Dict[str, Any]:
        clock["now"] += 0.25
        raise KeyError("tenant gone")

    with capture_logs() as logs, pytest.raises(KeyError, match="tenant gone"):
        schedule_tasks.platform_job("imf.test.job", ttl_seconds=300)(_boom)()
    [line] = _passes(logs)
    assert (line["event"], line["log_level"], line["outcome"], line["error_type"]) == (
        "platform_job_pass", "error", "failed", "KeyError")
    assert "tenant gone" in line["error"] and line["duration_ms"] == 250.0
    assert released == ["lock:platform:job:imf.test.job"]


def test_a_job_that_returns_an_error_status_is_reported_failed(monkeypatch: pytest.MonkeyPatch,
                                                              clock: Dict[str, float]) -> None:
    _lock(monkeypatch)
    with capture_logs() as logs:
        _job(clock, 0.01, {"status": "error", "error": "Valkey down"})()
    [line] = _passes(logs)
    assert (line["log_level"], line["outcome"], line["error_type"], line["error"]) == (
        "error", "failed", "error_status", "Valkey down")


@pytest.mark.parametrize("result", [
    {"status": "success", "checked": 12, "released": 0, "waiting": []},  # looked, did nothing
    {"status": "success"},
    {"status": "skipped", "reason": "this lifecycle backend observes no host"},  # the job's own configuration
    None,
])
def test_a_fast_pass_that_did_nothing_writes_no_line(monkeypatch: pytest.MonkeyPatch, clock: Dict[str, float],
                                                     result: Any) -> None:
    _lock(monkeypatch)
    with capture_logs() as logs:
        _job(clock, 0.05, result, saw=("checked",), deferred=("waiting",))()
    assert logs == []


def test_each_job_writes_a_summary_of_its_passes_every_window(monkeypatch: pytest.MonkeyPatch,
                                                             clock: Dict[str, float]) -> None:
    _lock(monkeypatch)
    durations = iter([0.01, 0.03, 0.02, 0.5, 0.01])
    results = iter([{"released": 0}, {"released": 2}, {"released": 0}, {"status": "error", "error": "x"}, {}])

    def _body() -> Any:
        clock["now"] += next(durations)
        return next(results)

    job = schedule_tasks.platform_job("imf.test.job", ttl_seconds=300)(_body)
    with capture_logs() as logs:
        for _ in range(3):
            job()
            clock["now"] += 2
        assert not [e for e in logs if e["event"] == "platform_job_summary"]
        clock["now"] += job_passes.SUMMARY_SECONDS
        job()
    [summary] = [e for e in logs if e["event"] == "platform_job_summary"]
    assert {k: summary[k] for k in ("job", "passes", "ran", "skipped", "failed", "worked", "median_ms",
                                    "worst_ms", "over_interval", "over_lock", "counts")} == {
        "job": "imf.test.job", "passes": 4, "ran": 3, "skipped": 0, "failed": 1, "worked": 1,
        "median_ms": 25.0, "worst_ms": 500.0, "over_interval": 0, "over_lock": 0, "counts": {"released": 2},
    }
    job()  # a new window
    assert len([e for e in logs if e["event"] == "platform_job_summary"]) == 1


def test_a_report_that_fails_never_changes_the_jobs_outcome(monkeypatch: pytest.MonkeyPatch,
                                                           clock: Dict[str, float]) -> None:
    _lock(monkeypatch)
    monkeypatch.setattr(job_passes, "job_interval_seconds", lambda name: 1 / 0)
    with capture_logs() as logs:
        assert _job(clock, 0.01, {"released": 1})() == {"released": 1}
    assert [e["event"] for e in logs] == ["platform_job_pass_unreported"]


def _scheduled_tasks() -> List[Any]:
    return [task for task in vars(schedule_tasks).values()
            if getattr(task, "labels", None) and (task.labels or {}).get("schedule")]


def test_every_periodic_task_reports_its_passes_under_its_own_name_and_interval() -> None:
    job_passes.reset_for_tests()
    tasks = _scheduled_tasks()
    assert len(tasks) == 31
    for task in tasks:
        wrapper = task.original_func
        assert getattr(wrapper, "report_job_name", None) == task.task_name, f"{task.task_name} is not reported"
        interval = task.labels["schedule"][0]["interval"].total_seconds()
        assert job_passes.job_interval_seconds(task.task_name) == interval
        assert (wrapper.lock_ttl_seconds is None) == (task.task_name == "imf.audit.ingest")


def test_the_audit_ingest_is_reported_without_a_lease(monkeypatch: pytest.MonkeyPatch,
                                                      clock: Dict[str, float]) -> None:
    monkeypatch.setattr("motet.core.audit.ingest.scheduled_pass",
                        lambda **_kw: clock.__setitem__("now", clock["now"] + 3) or {"status": "success"})
    with capture_logs() as logs:
        schedule_tasks.ingest_audit_events.original_func()
    [line] = _passes(logs)
    assert (line["event"], line["job"], line["interval_s"], line["lock_ttl_s"]) == (
        "platform_job_pass_over_interval", "imf.audit.ingest", 2.0, None)


@pytest.mark.parametrize("result, counts", [
    ({"status": "success", "hosts": [{"h": 1}, {"h": 2}], "written": {"audit": 3, "cost": 1},
      "tenants": {"acme": [1], "beta": []}, "ok": True, "reason": "x"},
     {"hosts": 2, "written": 4, "tenants": 2}),
    ("not a dict", {}),
])
def test_counts_come_from_the_jobs_own_result(result: Any, counts: Dict[str, float]) -> None:
    assert job_passes.job_counts(result) == counts


# What each job that fires more often than once a minute returns on an idle pass.
IDLE_RESULTS = {
    "imf.schedules.recurring_check": {"status": "success", "checked_count": 0, "executed_count": 0,
                                      "skipped_count": 0, "execution_time_ms": 3},
    "imf.schedules.delayed_check": {"status": "success", "checked_count": 0, "executed_count": 0,
                                    "skipped_count": 0, "execution_time_ms": 2},
    "imf.audit.ingest": {"status": "success", "written": {}, "dropped": {}, "failed": {}, "streams": 0,
                         "housekeeping": True},
    "imf.events.match": {"status": "success", "tenants": 40, "matched": 0, "dropped_depth": 0, "held": 2,
                         "duplicates": 0, "started": 0, "removed": 0, "failed": {}},
    "imf.seats.observe": {"status": "success", "hosts": {"host-a": True, "host-b": True}},
    "imf.catalog.project": {
        "tenant_valkeys": {"provisioned": [], "errors": {}},
        "tenant_valkey_asleep": {"asleep": 31, "added": [], "removed": [], "falling_asleep": ["t1"], "deferred": []},
        "tenant": {"status": "skipped"}, "bundle": {"status": "ok", "owners": 4, "rebuilt": [], "after_flush": False},
        "seat_hosts": {"status": "current"}, "seat_snapshots": {"status": "current"},
        "platform_copies": {"refreshed": {}, "refused": {}},
    },
    "imf.tenant_valkeys.answer": {"status": "success", "checked": 12, "not_running": 31, "silent": {}, "restarted": [],
                                  "restart_failed": {}, "errors": {}},
    "imf.seats.roll": {"status": "success", "stale": 0, "tenants": {}, "waiting": {}},
    "imf.seats.keep_awake_renew": {"status": "success", "kept": 2, "outcomes": {"s1": "not_due", "s2": "not_due"},
                                   "errors": {}, "deferred": []},
}


@pytest.mark.parametrize("name", sorted(IDLE_RESULTS))
def test_an_idle_pass_of_a_frequent_job_writes_no_line(name: str) -> None:
    [task] = [t for t in _scheduled_tasks() if t.task_name == name]
    saw, deferred = task.original_func.report_counts
    with capture_logs() as logs:
        with job_passes.job_pass(name, lock_ttl_seconds=task.original_func.lock_ttl_seconds, saw=saw,
                                 deferred=deferred) as current:
            current.ran(IDLE_RESULTS[name])
    assert logs == []
    assert {t.task_name for t in _scheduled_tasks()
            if t.labels["schedule"][0]["interval"].total_seconds() < 60} == set(IDLE_RESULTS)


def test_a_count_named_by_size_counts_entries_not_their_values() -> None:
    """The idle sweep's ``idle`` is tenant to seconds idle: named ``idle:size`` it counts the tenants."""
    result = {"status": "success", "checked": 4, "idle": {"acme": 1700, "globex": 1300}, "released": ["initech"]}
    assert job_passes.job_counts(result)["idle"] == 3000
    assert job_passes.job_counts(result, sized={"idle"})["idle"] == 2
    with job_passes.job_pass("imf.seats.idle_release", saw=("checked", "idle:size")) as current:
        current.ran(result)
    assert current.saw == ("checked", "idle") and current.sized == frozenset({"idle"})
    fields = job_passes._fields(current, 0.1, 60.0)
    assert fields["saw"] == 6 and fields["counts"]["idle"] == 2 and fields["did"] == 1
