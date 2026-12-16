"""
Motet - Continuation Resume Integration Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    End-to-end journaled re-entry against live Taskiq workers. Executes the
    resumable ``test_continuation_command`` through the real invoker: the
    first slice suspends at a suspend=True wait, children run and decrement
    the barrier, resume slices re-enter the body, and the final slice wakes
    this test's parked wait (root-wait split: resume slices reuse the first
    slice's transport waiter id). Asserts result correctness and that the
    resume epoch proves suspension actually happened. Includes a parked
    control run (suspend=False) that must complete in one slice. Runs as
    ``test-tenant`` (provisioned by ``catalog_test_tenants``): a command
    with no tenant is refused at dispatch.

Dependencies:
    - pytest: test framework
    - redis: worker readiness probe
    - Live distributed stack (Docker): Redis + Taskiq workers

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \
        pytest tests/integration/test_continuation_resume.py -v
"""

from __future__ import annotations

import pytest

from tests.fixtures.commands.continuation_echo import (
    TestContinuationData,
    test_continuation_command,
)

# The tenant the stack's worker-1 / worker-2 serve.
TENANT = "test-tenant"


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
def invoker(worker_check, catalog_test_tenants):
    from motet.core.workers.command_invoker import new_global_invoker

    new_global_invoker.initialize()
    return new_global_invoker


def _run(invoker, *, suspend: bool, fanout: int, use_maybe: bool = False):
    cmd = test_continuation_command(
        task_id="continuation-it",
        data=TestContinuationData(
            message="e2e", fanout=fanout, suspend=suspend, use_maybe=use_maybe,
        ),
        tenant_id=TENANT,
    )
    outcome = invoker.execute_command(cmd)
    assert outcome["status"] == "completed", outcome
    envelope = outcome["result"]
    assert envelope["status"] == "success", envelope
    return envelope["data"]


@pytest.mark.integration
def test_suspend_resume_end_to_end(invoker):
    """Three suspend=True waits: correct result, three resume slices."""
    data = _run(invoker, suspend=True, fanout=3)

    assert data["first_message"] == "e2e"
    assert data["second_message"] == "e2e-2 e2e-2"
    assert data["batch_messages"] == ["item-0", "item-1", "item-2"]
    # do + do + apply — each suspension costs exactly one resume slice.
    assert data["final_resume_epoch"] == 3, data


@pytest.mark.integration
def test_suspend_resume_without_fanout(invoker):
    """Two sequential suspend=True waits only."""
    data = _run(invoker, suspend=True, fanout=0)
    assert data["first_message"] == "e2e"
    assert data["batch_messages"] == []
    assert data["final_resume_epoch"] == 2, data


@pytest.mark.integration
def test_maybe_suspend_wait(invoker):
    """maybe(suspend=True) journals through do: one extra resume slice."""
    data = _run(invoker, suspend=True, fanout=0, use_maybe=True)
    assert data["first_message"] == "e2e"
    assert data["maybe_message"] == "maybe"
    # do + do + maybe — three suspensions.
    assert data["final_resume_epoch"] == 3, data


@pytest.mark.integration
def test_parked_control_completes_in_one_slice(invoker):
    """suspend=False control: same body, parked waits, no resume slices."""
    data = _run(invoker, suspend=False, fanout=2)
    assert data["first_message"] == "e2e"
    assert data["second_message"] == "e2e-2 e2e-2"
    assert data["batch_messages"] == ["item-0", "item-1"]
    assert data["final_resume_epoch"] == 0, data
