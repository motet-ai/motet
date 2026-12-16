"""
Motet - A leaving seat takes what its own commands send

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    During a release the leaving worker seat (``terminating``) is often its
    tenant's only worker. A child its own commands send must come back to
    it, not ask for a wake that waits on the seat lock the release holds.
    The router offers the process's own leaving row when no other worker
    passes, the process finishes its own work when it leaves, and the
    command is not pinned elsewhere; never another worker's leaving row,
    and never over a ready worker. The command counter that the hibernate
    waits on counts each command for the duration of its body.

Dependencies:
    - motet.core.workers.routing.worker_router: WorkerRouter.route_command
      with a fixed RoutingContext and a filter that keeps ready rows
    - motet.core.workers.own_work: the process flag and the command count

Usage:
    pytest tests/unit/workers/test_own_leaving_seat_routing.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Dict

import pytest

from motet.core.distributed.worker_readiness import WorkerInfo, WorkerState
from motet.core.workers import own_work
from motet.core.workers.routing import worker_router as wr

pytestmark = pytest.mark.unit

OWN = "core_leaving"


def _info(worker_id: str, state: WorkerState = WorkerState.READY, assigned: str = "acme") -> WorkerInfo:
    return WorkerInfo(worker_id=worker_id, state=state, serves=[], implements=[], assigned_tenant_id=assigned,
                      last_heartbeat=0.0, warmup_completed=True)


@pytest.fixture()
def finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(own_work._state, "finishes_own_work", True)


@pytest.fixture()
def rows() -> Dict[str, WorkerInfo]:
    return {OWN: _info(OWN, WorkerState.TERMINATING), "platform_a": _info("platform_a", assigned="platform")}


@pytest.fixture()
def router(monkeypatch: pytest.MonkeyPatch, rows: Dict[str, WorkerInfo]) -> wr.WorkerRouter:
    readiness = SimpleNamespace(routing_workers=lambda tenant_id: (dict(rows), True), get_worker_info=rows.get)
    router = wr.WorkerRouter(readiness)
    monkeypatch.setattr("motet.core.distributed.worker_tenancy.apply_trusted_identity", lambda workers, **_k: None)
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: OWN)

    def _acme_ready(workers, context):
        kept = [w for w in workers if w["state"] in ("ready", "accepting") and w["worker_id"] != "platform_a"]
        return kept, SimpleNamespace(get_killer_filter=lambda: None if kept else "ComponentFilter")

    monkeypatch.setattr(router, "_apply_filters", _acme_ready)
    context = SimpleNamespace(
        target_worker_id=None, require_specific_worker=False, tenant_id="acme", component="core",
        session_id=None, avoid_worker_ids=None, preferred_worker_ids=None, command_type="core.memory_vector_index",
    )
    monkeypatch.setattr(wr.RoutingContext, "from_command", staticmethod(lambda command: context))
    return router


def test_a_leaving_seat_takes_its_own_child_when_no_other_worker_passes(router, finishes) -> None:
    decision = router.route_command(SimpleNamespace())
    assert decision.selected_worker["worker_id"] == OWN


def test_a_process_that_does_not_finish_its_own_work_is_not_offered(router, monkeypatch) -> None:
    """A Compose worker that stops never reads its stream again."""
    monkeypatch.setitem(own_work._state, "finishes_own_work", False)
    decision = router.route_command(SimpleNamespace())
    assert decision.selected_worker is None
    assert "No workers passed filtering" in (decision.error or "")


def test_a_ready_worker_wins_over_the_leaving_seat(router, rows, finishes) -> None:
    rows["core_replacement"] = _info("core_replacement")
    decision = router.route_command(SimpleNamespace())
    assert decision.selected_worker["worker_id"] == "core_replacement"


def test_another_seats_leaving_row_is_never_offered(router, rows, finishes, monkeypatch) -> None:
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "core_some_other")
    decision = router.route_command(SimpleNamespace())
    assert decision.selected_worker is None


def test_a_pinned_command_is_not_sent_to_the_leaving_seat(router, finishes) -> None:
    decision = router.route_command(SimpleNamespace(), target_worker_id="core_gone")
    assert decision.selected_worker is None


def test_the_leaving_row_must_pass_the_other_filters(router, finishes, monkeypatch) -> None:
    monkeypatch.setattr(router, "_apply_filters",
                        lambda workers, context: ([], SimpleNamespace(get_killer_filter=lambda: "ComponentFilter")))
    decision = router.route_command(SimpleNamespace())
    assert decision.selected_worker is None and "ComponentFilter" in (decision.error or "")


def test_the_count_covers_each_command_and_survives_a_raise(monkeypatch) -> None:
    monkeypatch.setitem(own_work._state, "running", 0)
    with own_work.counting():
        with own_work.counting():
            assert own_work.running_commands() == 2
        assert own_work.running_commands() == 1
    with pytest.raises(RuntimeError):
        with own_work.counting():
            raise RuntimeError("body failed")
    assert own_work.running_commands() == 0
