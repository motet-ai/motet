"""
Motet - Platform job locks (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    A periodic platform job runs one at a time: it takes
    ``lock:platform:job:<name>``, a firing that finds the lock held skips,
    and the lock is released when the run ends, whatever its outcome.
    Every periodic job but audit ingest takes one; audit ingest runs on
    every member at once and takes a per-tenant lock
    (``lock:platform:kv_rebuild:<tenant>``) only to rebuild a tenant whose
    change-log marker is gone. A job with a minimum gap (the bundle
    reaudit, which wakes sleeping publishers) skips a firing too soon after
    its last finished run, as the scheduler's start at each deploy is, and
    skips when its last run cannot be read.

Dependencies:
    - motet.core.workers.schedule_tasks: platform_job and the periodic jobs

Usage:
    pytest tests/unit/workers/test_platform_job_lock.py -q
"""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.workers import schedule_tasks

pytestmark = pytest.mark.unit


def _locks(monkeypatch: pytest.MonkeyPatch, held: bool) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []

    def _acquire(**kw: Any) -> Any:
        calls.append(kw)
        if held:
            return None
        return SimpleNamespace(release_sync=lambda: calls.append({"released": kw["lock_key"]}))

    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync", _acquire)
    return calls


def test_a_job_runs_under_its_lease_and_releases_it(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _locks(monkeypatch, held=False)
    job = schedule_tasks.platform_job("imf.test.job", ttl_seconds=30)(lambda: {"status": "ok"})
    assert job() == {"status": "ok"}
    assert calls == [
        {"client_id": "platform_jobs", "lock_key": "lock:platform:job:imf.test.job", "lock_value": None,
         "ttl_seconds": 30},
        {"released": "lock:platform:job:imf.test.job"},
    ]


def test_a_firing_that_finds_the_lease_held_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    _locks(monkeypatch, held=True)
    ran: List[bool] = []
    job = schedule_tasks.platform_job("imf.test.job", ttl_seconds=30)(lambda: ran.append(True) or {"status": "ok"})
    assert job()["status"] == "skipped" and ran == []


def test_the_lease_is_released_when_the_run_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _locks(monkeypatch, held=False)

    def _boom() -> Dict[str, Any]:
        raise RuntimeError("job failed")

    with pytest.raises(RuntimeError):
        schedule_tasks.platform_job("imf.test.job", ttl_seconds=30)(_boom)()
    assert calls[-1] == {"released": "lock:platform:job:imf.test.job"}


@pytest.mark.parametrize(
    "task",
    [
        "cleanup_expired_schedules", "check_recurring_schedules", "check_delayed_schedules",
        "release_idle_tenants", "project_catalogs", "apply_audit_retention",
        "reaudit_bundle_images", "trim_command_streams_task", "observe_seat_hosts", "reconcile_seat_registry",
        "reindex_lost_artifacts", "build_docs_index", "mail_stopped_schedules",
    ],
)
def test_every_singleton_job_takes_a_lease(task: str) -> None:
    original = getattr(schedule_tasks, task).original_func
    assert original.lock_ttl_seconds, f"{task} runs without its job lock"


def test_audit_ingest_runs_without_a_lease() -> None:
    assert schedule_tasks.ingest_audit_events.original_func.lock_ttl_seconds is None


def _ingest_with(monkeypatch: pytest.MonkeyPatch, redis: Any) -> List[str]:
    """Run the ingest task over one drained tenant ``acme``; the tenants it rebuilt."""
    rebuilt: List[str] = []

    conn = SimpleNamespace(cursor=contextlib.nullcontext)

    def _ingest_once(*, after_tenant: Any) -> Dict[str, Any]:
        after_tenant(redis, conn, "acme")
        return {"status": "ok"}

    monkeypatch.setattr("motet.core.audit.ingest.ingest_once", _ingest_once)
    monkeypatch.setattr("motet.core.cost.budget_record.rebuild_budget_counters", lambda *a: None)
    monkeypatch.setattr("motet.core.tenancy.search_indexes.ensure_tenant_search_indexes", lambda: None)
    monkeypatch.setattr("motet.core.artifacts.s3_artifact_store.rebuild_artifact_indexes", lambda tenant_id: None)
    monkeypatch.setattr("motet.core.records.change_log.rebuild_tenant",
                        lambda _r, _c, tenant_id: rebuilt.append(tenant_id) or {})
    schedule_tasks.ingest_audit_events.original_func()
    return rebuilt


@pytest.mark.parametrize("marker, held, rebuilds", [(True, False, False), (False, True, False), (False, False, True)])
def test_a_lost_tenant_is_rebuilt_under_its_lease(monkeypatch: pytest.MonkeyPatch, marker: bool, held: bool,
                                                  rebuilds: bool) -> None:
    from motet.core.records.change_log import built_marker_key
    from tests.fixtures.memory_redis import MemoryRedis

    redis = MemoryRedis()
    if marker:
        redis.set(built_marker_key("acme"), "1")
    calls = _locks(monkeypatch, held=held)
    assert _ingest_with(monkeypatch, redis) == (["acme"] if rebuilds else [])
    if marker:
        assert calls == []  # a built tenant costs no lock
    elif not held:
        assert calls[0]["lock_key"] == "lock:platform:kv_rebuild:acme" and "lock_value" in calls[0]
        assert calls[-1] == {"released": "lock:platform:kv_rebuild:acme"}
        assert redis.exists(built_marker_key("acme"))


def _platform_valkey(monkeypatch: pytest.MonkeyPatch) -> Any:
    from tests.fixtures.memory_redis import MemoryRedis

    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    return redis


def test_a_job_with_a_minimum_gap_skips_a_firing_too_soon_after_its_last_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scheduler fires every interval job when it starts: a deploy must not rerun a daily job (the reaudit
    wakes sleeping publishers)."""
    _locks(monkeypatch, held=False)
    redis = _platform_valkey(monkeypatch)
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(schedule_tasks.time, "time", lambda: clock["now"])
    ran: List[float] = []
    job = schedule_tasks.platform_job("imf.test.daily", ttl_seconds=30, min_gap_seconds=3600)(
        lambda: ran.append(clock["now"]) or {"status": "ok"})
    assert job() == {"status": "ok"}  # never ran: due
    assert redis.get(f"{schedule_tasks.JOB_LAST_RUN_PREFIX}imf.test.daily") == "1000000.000"
    clock["now"] += 600  # a deploy restarts the scheduler ten minutes later
    skipped = job()
    assert skipped["status"] == "skipped" and "ran 600 s ago" in skipped["reason"] and len(ran) == 1
    clock["now"] += 3000
    assert job() == {"status": "ok"} and len(ran) == 2


def test_a_job_whose_last_run_cannot_be_read_skips_and_a_failed_run_is_not_recorded(
        monkeypatch: pytest.MonkeyPatch) -> None:
    _locks(monkeypatch, held=False)
    redis = _platform_valkey(monkeypatch)

    def _boom() -> Dict[str, Any]:
        raise RuntimeError("job failed")

    with pytest.raises(RuntimeError):
        schedule_tasks.platform_job("imf.test.daily", ttl_seconds=30, min_gap_seconds=3600)(_boom)()
    assert redis.get(f"{schedule_tasks.JOB_LAST_RUN_PREFIX}imf.test.daily") is None  # the next firing runs it
    monkeypatch.setattr(redis, "get", lambda key: (_ for _ in ()).throw(ConnectionError("platform down")))
    ran: List[bool] = []
    job = schedule_tasks.platform_job("imf.test.daily", ttl_seconds=30, min_gap_seconds=3600)(
        lambda: ran.append(True) or {"status": "ok"})
    assert job()["status"] == "skipped" and ran == []  # fails closed: it may wake tenants


def test_the_bundle_reaudit_keeps_a_gap_of_its_interval() -> None:
    from motet.core.bundles.reaudit import interval_hours

    assert schedule_tasks.reaudit_bundle_images.original_func.min_gap_seconds == interval_hours() * 3600 - 300


def test_a_platform_members_job_lock_names_the_member(monkeypatch: pytest.MonkeyPatch) -> None:
    """So the other members drop it within seconds of its loss, not at the end of its TTL."""
    calls = _locks(monkeypatch, held=False)
    monkeypatch.setattr("motet.core.workers.platform_member.member_lock_holder", lambda: "platform/member/a")
    schedule_tasks.platform_job("imf.test.job", ttl_seconds=1800)(lambda: {"status": "ok"})()
    assert calls[0]["lock_value"] == "platform/member/a"
