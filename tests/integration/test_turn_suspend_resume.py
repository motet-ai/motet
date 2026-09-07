"""
Motet - Agent Turn Suspend/Resume Integration Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-04

Description:
    End-to-end agent_turn with suspended waits against live Taskiq workers
    and the mock model provider. With MOTET_TURN_SUSPEND_WAITS on, the
    loop's model call runs suspend=True: the first slice releases its slot,
    the model_stream child completes, a resume slice re-enters the turn body
    through the journal, and finalize runs live. Asserts the turn result is
    the normal mock echo, that a continuation node existed mid-turn (proof
    the turn actually suspended rather than parked), and that node + journal
    are cleared after completion.

    Skips unless MOTET_TURN_SUSPEND_WAITS is set: the flag must be on for
    the workers (compose passes it through), so the suspend lane is opt-in:

        MOTET_TURN_SUSPEND_WAITS=1 docker-compose -f tests/docker-compose.test.yml \
            run --rm test-runner pytest tests/integration/test_turn_suspend_resume.py -v

Dependencies:
    - pytest: test framework
    - Live distributed stack (Docker): Redis + Taskiq workers, mock provider

Usage:
    See the compose invocation above; the parked control test runs in the
    default lane too (flag unset) since suspend never activates there.
"""

from __future__ import annotations

import os
import threading
import time

import pytest

from motet.core.commands.command_data_classes import AgentTurnData
from motet.core.orchestration.turn.agent_turn import agent_turn


def _flag_on() -> bool:
    return (os.getenv("MOTET_TURN_SUSPEND_WAITS", "") or "").strip().lower() in {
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


def _run_turn(invoker, *, conversation_id: str, watch_node: bool = False):
    """Execute one agent_turn; optionally watch for its continuation node."""
    from motet.core.commands import continuation as cont
    from motet.core.distributed.redis_manager import get_sync_redis_client

    cmd = agent_turn(
        task_id=f"turn-suspend-it-{conversation_id}",
        data=AgentTurnData(
            agent_id="core.default",
            messages=[{"role": "user", "content": "suspend smoke ping"}],
        ),
        conversation_id=conversation_id,
    )
    # The worker writes the node under its own tenant (the stack defaults to
    # "default"), so watch both the bare and tenant-prefixed candidates.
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
def test_turn_completes_with_suspended_model_wait(invoker):
    """Flag on: the turn survives a real suspend/resume cycle end to end."""
    if not _flag_on():
        pytest.skip("MOTET_TURN_SUSPEND_WAITS not set for this stack")

    from motet.core.distributed.redis_manager import get_sync_redis_client

    data, node_seen, node_keys = _run_turn(
        invoker, conversation_id="turn-suspend-e2e", watch_node=True
    )

    # Normal turn result via the mock provider (echo).
    response = str(data.get("final_response") or data.get("response") or "")
    assert "suspend smoke ping" in response, data

    # The continuation node existed while the turn was in flight — the model
    # wait suspended instead of parking.
    assert node_seen, "turn never wrote a continuation node — did not suspend"

    # Node and journal are cleared once the final slice completes.
    client = get_sync_redis_client()
    assert not client.exists(*node_keys)


@pytest.mark.integration
def test_turn_parked_control_still_completes(invoker):
    """Flag off (default lane): resumable turn with parked waits, no node."""
    if _flag_on():
        pytest.skip("control run requires MOTET_TURN_SUSPEND_WAITS unset")

    data, node_seen, _ = _run_turn(
        invoker, conversation_id="turn-parked-control", watch_node=True
    )
    response = str(data.get("final_response") or data.get("response") or "")
    assert "suspend smoke ping" in response, data
    assert not node_seen, "parked control must not write a continuation node"
