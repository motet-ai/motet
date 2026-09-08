"""
Motet - Workflow Suspend/Resume Integration Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-08

Description:
    End-to-end workflow_execution with suspended step waits against live
    Taskiq workers. With MOTET_WORKFLOW_SUSPEND_WAITS on, the first step
    runs suspend=True: the first slice releases its slot, the child
    completes, a resume slice re-enters the executor through the journal,
    and the second step runs. Asserts the workflow completes, that a
    continuation node existed mid-run, and that node + journal are cleared.

    Skips unless MOTET_WORKFLOW_SUSPEND_WAITS is set: the flag must be on
    for the workers (compose passes it through), so the suspend lane is
    opt-in:

        MOTET_WORKFLOW_SUSPEND_WAITS=1 docker compose -f tests/docker-compose.test.yml \
            --profile workers up -d worker-1
        MOTET_WORKFLOW_SUSPEND_WAITS=1 docker compose -f tests/docker-compose.test.yml \
            run --rm test-runner pytest tests/integration/test_workflow_suspend_resume.py -v

Usage:
    See the compose invocation above; the parked control test runs in the
    default lane too (flag unset) since suspend never activates there.
"""

from __future__ import annotations

import os
import threading
import time

import pytest

from motet.core.commands.builtin.workflow import workflow_execution
from motet.core.commands.command_data_classes import WorkflowExecutionData


def _flag_on() -> bool:
    return (os.getenv("MOTET_WORKFLOW_SUSPEND_WAITS", "") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


@pytest.fixture
def worker_check():
    """Skip when no live Taskiq workers are ready."""
    try:
        from motet.core.distributed.worker_readiness import WorkerReadinessService

        service = WorkerReadinessService()
        workers = service.get_ready_workers()
    except Exception as e:
        pytest.skip(f"Worker readiness unavailable: {e}")
    if not workers:
        pytest.skip("No Taskiq workers available")
    return workers


@pytest.fixture
def invoker(worker_check):
    from motet.core.workers.command_invoker import new_global_invoker

    new_global_invoker.initialize()
    return new_global_invoker


def _workflow_steps() -> list:
    return [
        {
            "step_id": "one",
            "name": "One",
            "command_type": "test_decorator_command",
            "command_data": {"message": "alpha", "count": 1, "delay_seconds": 0.2},
            "dependencies": [],
        },
        {
            "step_id": "two",
            "name": "Two",
            "command_type": "test_decorator_command",
            "command_data": {"message": "beta", "count": 1},
            "dependencies": ["one"],
        },
    ]


def _run_workflow(invoker, *, task_id: str, watch_node: bool = False):
    """Execute one workflow_execution; optionally watch for its continuation node."""
    from motet.core.commands import continuation as cont
    from motet.core.distributed.redis_manager import get_sync_redis_client

    cmd = workflow_execution(
        task_id=task_id,
        data=WorkflowExecutionData(
            workflow_id="wf-suspend-smoke",
            workflow_name="Suspend smoke",
            workflow_steps=_workflow_steps(),
        ),
        conversation_id=task_id,
    )
    node_keys = [
        cont.node_key(cmd.command_id, None),
        cont.node_key(cmd.command_id, "default"),
    ]

    node_seen = threading.Event()
    stop = threading.Event()

    def _watch() -> None:
        client = get_sync_redis_client()
        while not stop.is_set():
            try:
                if client.exists(*node_keys):
                    node_seen.set()
                    return
            except Exception:
                pass
            time.sleep(0.02)

    watcher = None
    if watch_node:
        watcher = threading.Thread(target=_watch, daemon=True)
        watcher.start()

    try:
        outcome = invoker.execute_command(cmd)
    finally:
        stop.set()
        if watcher is not None:
            watcher.join(timeout=2)

    assert outcome["status"] == "completed", outcome
    envelope = outcome["result"]
    assert envelope["status"] == "success", envelope
    return envelope["data"], node_seen.is_set(), node_keys


@pytest.mark.integration
@pytest.mark.timeout(60, method="signal")
def test_workflow_completes_with_suspended_step_wait(invoker):
    """Flag on: the DAG survives a real suspend/resume cycle end to end."""
    if not _flag_on():
        pytest.skip("MOTET_WORKFLOW_SUSPEND_WAITS not set for this stack")

    from motet.core.distributed.redis_manager import get_sync_redis_client

    data, node_seen, node_keys = _run_workflow(
        invoker, task_id="wf-suspend-e2e", watch_node=True
    )

    assert data.get("status") == "completed", data
    one = (data.get("step_results") or {}).get("one") or {}
    two = (data.get("step_results") or {}).get("two") or {}
    assert one.get("status") == "success", one
    assert two.get("status") == "success", two
    assert node_seen, "workflow never wrote a continuation node — did not suspend"

    client = get_sync_redis_client()
    assert not client.exists(*node_keys)


@pytest.mark.integration
def test_workflow_parked_control_still_completes(invoker):
    """Flag off (default lane): resumable workflow with parked waits, no node."""
    if _flag_on():
        pytest.skip("control run requires MOTET_WORKFLOW_SUSPEND_WAITS unset")

    data, node_seen, _ = _run_workflow(
        invoker, task_id="wf-parked-control", watch_node=True
    )
    assert data.get("status") == "completed", data
    one = (data.get("step_results") or {}).get("one") or {}
    two = (data.get("step_results") or {}).get("two") or {}
    assert one.get("status") == "success", one
    assert two.get("status") == "success", two
    assert not node_seen, "parked control must not write a continuation node"
