"""
Motet - Worker Pool Type Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Unit tests for worker pool types: how a worker detects its pool
    (asyncio, threads, fork), that gevent and eventlet are refused whether
    requested by MOTET_WORKER_POOL or monkeypatched in, that WorkerInfo
    carries the pool type through serialization, and that a command's pool
    preference reorders routing candidates without removing any.

Dependencies:
    - pytest: monkeypatch for env, argv and sys.modules
    - motet.core.workers.worker_utils: detect_worker_pool_type under test
    - motet.core.distributed.worker_readiness: WorkerInfo serialization
    - motet.core.workers.routing: RoutingContext and WorkerRouter preference

Usage:
    pytest tests/unit/workers/test_worker_pool_type.py -q

Notes:
    - Detection order: MOTET_WORKER_POOL, then a Taskiq worker command line
      (asyncio), then the greenlet monkeypatch check, then os.fork.
    - memory_store prefers "high_concurrency" (asyncio or threads); most
      commands state no preference. A preference only reorders workers.
"""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.commands.builtin.memory import memory_store
from motet.core.commands.builtin.tool import ToolExecutionData, tool_execution
from motet.core.commands.command_data_classes import MemoryStoreData
from motet.core.distributed.worker_readiness import WorkerInfo, WorkerState
from motet.core.workers.routing.strategies.base import RoutingContext, RoutingPriority
from motet.core.workers.routing.worker_router import WorkerRouter
from motet.core.workers.worker_utils import detect_worker_pool_type


@pytest.fixture
def plain_process(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """No pool env, no Taskiq argv, no greenlet modules loaded."""
    monkeypatch.delenv("MOTET_WORKER_POOL", raising=False)
    monkeypatch.setattr(sys, "argv", ["pytest"])
    for name in ("eventlet.patcher", "gevent.monkey"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    return monkeypatch


# --- detection -------------------------------------------------------------------


@pytest.mark.parametrize("pool", ["asyncio", "threads", "fork"])
def test_the_env_names_the_pool(plain_process: pytest.MonkeyPatch, pool: str) -> None:
    plain_process.setenv("MOTET_WORKER_POOL", pool.upper())
    assert detect_worker_pool_type() == pool


def test_a_taskiq_worker_is_asyncio(plain_process: pytest.MonkeyPatch) -> None:
    plain_process.setattr(sys, "argv", ["taskiq", "worker", "motet.core.workers.taskiq_app:broker"])
    assert detect_worker_pool_type() == "asyncio"


def test_without_a_hint_a_unix_process_is_fork(plain_process: pytest.MonkeyPatch) -> None:
    assert detect_worker_pool_type() == "fork"


def test_without_fork_the_pool_is_threads(plain_process: pytest.MonkeyPatch) -> None:
    import os

    plain_process.delattr(os, "fork")
    assert detect_worker_pool_type() == "threads"


@pytest.mark.parametrize("pool", ["gevent", "eventlet"])
def test_a_greenlet_pool_in_the_env_is_refused(plain_process: pytest.MonkeyPatch, pool: str) -> None:
    plain_process.setenv("MOTET_WORKER_POOL", pool)
    with pytest.raises(RuntimeError, match=f"{pool} worker pool is not supported"):
        detect_worker_pool_type()


@pytest.mark.parametrize(
    ("module", "check", "message"),
    [
        ("gevent.monkey", "is_module_patched", "Gevent monkeypatch"),
        ("eventlet.patcher", "is_monkey_patched", "Eventlet monkeypatch"),
    ],
)
def test_a_greenlet_monkeypatch_is_refused(
    plain_process: pytest.MonkeyPatch, module: str, check: str, message: str
) -> None:
    fake = ModuleType(module)
    setattr(fake, check, lambda name: name == "socket")
    plain_process.setitem(sys.modules, module, fake)
    with pytest.raises(RuntimeError, match=message):
        detect_worker_pool_type()


def test_a_loaded_but_unpatched_greenlet_library_is_fine(plain_process: pytest.MonkeyPatch) -> None:
    fake = ModuleType("gevent.monkey")
    fake.is_module_patched = lambda name: False  # type: ignore[attr-defined]
    plain_process.setitem(sys.modules, "gevent.monkey", fake)
    assert detect_worker_pool_type() == "fork"


# --- worker records ---------------------------------------------------------------


def test_worker_info_round_trips_its_pool_type() -> None:
    info = WorkerInfo(
        worker_id="w1",
        state=WorkerState.READY,
        serves=['core', 'mcp'], implements=['core', 'mcp', 'runtime'],
        last_heartbeat=1234567890.0,
        warmup_completed=True,
        pool_type="asyncio",
    )
    data = info.to_dict()
    assert data["pool_type"] == "asyncio"
    assert WorkerInfo.from_dict(data).pool_type == "asyncio"


# --- routing preference ------------------------------------------------------------


def _memory_store_command() -> Any:
    return memory_store(
        task_id="task-1",
        data=MemoryStoreData(content="remember this", metadata={"k": "v"}, tags=["t"]),
        conversation_id="conv-1",
    )


def _router() -> WorkerRouter:
    return WorkerRouter(SimpleNamespace(get_all_workers=lambda: {}))


def test_memory_store_prefers_high_concurrency_pools() -> None:
    context = RoutingContext.from_command(_memory_store_command())
    assert context.preferred_pool_type == "high_concurrency"


def test_tool_execution_states_no_pool_preference() -> None:
    command = tool_execution(
        task_id="task-1",
        data=ToolExecutionData(tool_name="core.math_eval", parameters={"expression": "1+1"}),
        conversation_id="conv-1",
    )
    assert RoutingContext.from_command(command).preferred_pool_type is None


def test_a_preference_reorders_workers_without_removing_any() -> None:
    workers: List[Dict[str, Any]] = [
        {"worker_id": "w1", "pool_type": "fork"},
        {"worker_id": "w2", "pool_type": "asyncio"},
        {"worker_id": "w3", "pool_type": "threads"},
    ]
    context = RoutingContext.from_command(_memory_store_command())

    result = _router()._apply_pool_type_preference(workers, context)

    assert [w["worker_id"] for w in result] == ["w2", "w3", "w1"]


def test_no_preference_leaves_the_order_alone() -> None:
    workers = [
        {"worker_id": "w1", "pool_type": "fork"},
        {"worker_id": "w2", "pool_type": "asyncio"},
    ]
    context = RoutingContext(
        command_type="test",
        component="core",
        priority=RoutingPriority.NORMAL,
        timeout_seconds=60,
        command=None,
    )
    assert _router()._apply_pool_type_preference(workers, context) == workers
