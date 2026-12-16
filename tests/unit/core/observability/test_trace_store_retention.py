"""
Motet - Trace store retention tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Request traces do not grow without bound: a trace older than
    MOTET_TRACE_RETENTION_HOURS is removed, beyond MOTET_TRACE_MAX_TRACES the
    oldest go first, and a write starts a background prune at most once a
    minute per process, never two at once, without waiting for it. Covers the
    file backend and the Redis backend.

Dependencies:
    - motet.core.observability.trace_store
    - tests.fixtures.memory_redis.MemoryRedis: the Redis backend

Usage:
    pytest tests/unit/core/observability/test_trace_store_retention.py -q

Notes:
    - File ages are set with os.utime; Redis ages are the index scores.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from motet.core.observability import trace_store as tracing
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture()
def trace_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("MOTET_TRACE_ENABLED", "true")
    monkeypatch.setenv("MOTET_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("MOTET_TRACE_BACKEND", "file")
    monkeypatch.setattr(tracing, "_last_prune", 0.0)
    monkeypatch.setattr(tracing, "_pruning", False)
    return tmp_path


def _trace_file(directory: Path, trace_id: str, age_seconds: float) -> Path:
    path = directory / f"{trace_id}.jsonl"
    path.write_text('{"kind": "start"}\n')
    stamp = time.time() - age_seconds
    os.utime(path, (stamp, stamp))
    return path


def test_traces_past_the_retention_window_are_removed(trace_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_TRACE_RETENTION_HOURS", "1")
    old = _trace_file(trace_dir, "old", age_seconds=2 * 3600)
    fresh = _trace_file(trace_dir, "fresh", age_seconds=60)

    assert tracing.prune_traces() == 1
    assert not old.exists() and fresh.exists()


def test_beyond_the_cap_the_oldest_traces_go_first(trace_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_TRACE_MAX_TRACES", "2")
    for age, trace_id in enumerate(["newest", "middle", "oldest"]):
        _trace_file(trace_dir, trace_id, age_seconds=10 * (age + 1))

    assert tracing.prune_traces() == 1
    assert sorted(p.stem for p in trace_dir.glob("*.jsonl")) == ["middle", "newest"]


def test_writes_prune_at_most_once_a_minute(trace_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_TRACE_RETENTION_HOURS", "1")
    calls: list[float] = []
    monkeypatch.setattr(tracing, "prune_traces", lambda now=None: calls.append(now) or 0)
    monkeypatch.setattr(tracing, "_start_prune", tracing._prune_in_background)

    tracing.start_trace("a", {})
    tracing.end_trace("a", {})
    tracing.start_trace("b", {})

    assert len(calls) == 1
    monkeypatch.setattr(tracing, "_last_prune", time.time() - 61)
    tracing.end_trace("b", {})
    assert len(calls) == 2


def test_a_write_removes_expired_traces(trace_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_TRACE_RETENTION_HOURS", "1")
    monkeypatch.setattr(tracing, "_start_prune", tracing._prune_in_background)
    old = _trace_file(trace_dir, "old", age_seconds=2 * 3600)

    tracing.start_trace("new", {"path": "/health"})

    assert not old.exists()
    assert [event["kind"] for event in tracing.load_trace("new")] == ["start"]


def test_a_write_never_waits_for_the_prune_and_prunes_never_overlap(
    trace_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = threading.Event(), threading.Event()
    calls: list[float] = []

    def slow_prune(now=None):
        calls.append(now)
        started.set()
        release.wait(5)
        return 0

    monkeypatch.setattr(tracing, "prune_traces", slow_prune)

    began = time.monotonic()
    tracing.start_trace("a", {})
    assert started.wait(5)
    assert time.monotonic() - began < 1.0
    monkeypatch.setattr(tracing, "_last_prune", 0.0)
    tracing.end_trace("a", {})
    assert len(calls) == 1

    release.set()
    for _ in range(50):
        if not tracing._pruning:
            break
        time.sleep(0.02)
    assert not tracing._pruning


def test_the_redis_backend_drops_expired_and_excess_traces(trace_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    monkeypatch.setenv("MOTET_TRACE_BACKEND", "redis")
    monkeypatch.setenv("MOTET_TRACE_RETENTION_HOURS", "1")
    monkeypatch.setenv("MOTET_TRACE_MAX_TRACES", "2")
    monkeypatch.setattr(tracing, "_get_redis", lambda: redis)
    now = time.time()
    idx = tracing._redis_prefix() + "idx"
    for trace_id, age in [("expired", 2 * 3600), ("oldest", 300), ("middle", 200), ("newest", 100)]:
        redis.rpush(tracing._redis_key(trace_id), '{"kind": "start"}')
        redis.zadd(idx, {trace_id: now - age})

    assert tracing.prune_traces(now) == 2
    assert [t["trace_id"] for t in tracing.list_traces(limit=10)] == ["newest", "middle"]
    assert not redis.exists(tracing._redis_key("expired"), tracing._redis_key("oldest"))
    assert tracing.load_trace("newest") == [{"kind": "start"}]
