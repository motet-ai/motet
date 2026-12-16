"""
Motet - MCP Watcher Readiness Publishing Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-23

Description:
    Verifies pool-aware rules for pushing MCP tool counts to WorkerReadinessService,
    plus the watcher's parallel-discovery pool sizing (default min(4, cpu_count),
    env override uncapped) and per-service fan-out.

Dependencies:
    - pytest
    - motet.core.workers.mcp_watcher: _should_publish_mcp_readiness_to_redis,
      _mcp_watcher_parallel_max_workers, _discover_services_parallel
    - motet.core.workers.worker_utils.detect_worker_pool_type and
      motet.core.workers.parent_coordinator.is_worker_parent_process,
      monkeypatched to select the pool and process role

Usage:
    pytest tests/unit/workers/test_mcp_readiness_publish.py -q

Notes:
    - mcp_watcher is imported inside each test after the monkeypatches, so
      the pool detection is read at call time.
    - Pool sizing reads os.cpu_count (patched to 2 and None) and
      MOTET_MCP_WATCHER_DISCOVERY_MAX_WORKERS; the service count still caps.
    - _discover_and_register_tools_for_service is faked, so the parallel
      discovery runs without MCP servers; registered and configured sets
      are checked afterwards.
"""

from __future__ import annotations

import pytest


def test_should_publish_asyncio_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import worker_utils

    monkeypatch.setattr(worker_utils, "detect_worker_pool_type", lambda: "asyncio")

    from motet.core.workers.mcp_watcher import _should_publish_mcp_readiness_to_redis

    assert _should_publish_mcp_readiness_to_redis() is True


def test_should_publish_fork_child(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import parent_coordinator
    from motet.core.workers import worker_utils

    monkeypatch.setattr(worker_utils, "detect_worker_pool_type", lambda: "fork")
    monkeypatch.setattr(parent_coordinator, "is_worker_parent_process", lambda: False)

    from motet.core.workers.mcp_watcher import _should_publish_mcp_readiness_to_redis

    assert _should_publish_mcp_readiness_to_redis() is True


def test_should_not_publish_fork_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import parent_coordinator
    from motet.core.workers import worker_utils

    monkeypatch.setattr(worker_utils, "detect_worker_pool_type", lambda: "fork")
    monkeypatch.setattr(parent_coordinator, "is_worker_parent_process", lambda: True)

    from motet.core.workers.mcp_watcher import _should_publish_mcp_readiness_to_redis

    assert _should_publish_mcp_readiness_to_redis() is False


def test_mcp_watcher_parallel_max_workers_default(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from motet.core.workers import mcp_watcher as wms

    monkeypatch.delenv("MOTET_MCP_WATCHER_DISCOVERY_MAX_WORKERS", raising=False)

    # Default caps at min(4, cpu_count, num_services).
    expected_cap = min(4, os.cpu_count() or 1)
    assert wms._mcp_watcher_parallel_max_workers(100) == expected_cap
    assert wms._mcp_watcher_parallel_max_workers(1) == 1

    # On a small host the cpu count bounds the pool below 4.
    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    assert wms._mcp_watcher_parallel_max_workers(100) == 2
    monkeypatch.setattr(os, "cpu_count", lambda: None)
    assert wms._mcp_watcher_parallel_max_workers(100) == 1


def test_mcp_watcher_parallel_max_workers_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_MCP_WATCHER_DISCOVERY_MAX_WORKERS", "3")
    from motet.core.workers.mcp_watcher import _mcp_watcher_parallel_max_workers

    assert _mcp_watcher_parallel_max_workers(10) == 3
    assert _mcp_watcher_parallel_max_workers(2) == 2


def test_discover_services_parallel_invokes_discover_per_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_discover(
        sid: str, _registry: object, _wid: str, generation: int | None = None
    ) -> int:
        calls.append(sid)
        return 1 if sid == "b" else 0

    monkeypatch.setattr(
        "motet.core.workers.mcp_watcher._discover_and_register_tools_for_service",
        fake_discover,
    )
    from motet.core.workers.mcp_watcher import _discover_services_parallel

    reg: set[str] = set()
    cfg: set[str] = set()
    _discover_services_parallel(["a", "b", "c"], object(), "worker1", reg, cfg, phase="catchup")

    assert set(calls) == {"a", "b", "c"}
    assert reg == {"b"}
    assert cfg == {"a", "b", "c"}
