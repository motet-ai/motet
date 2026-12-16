"""
Motet - Pinned Routing Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    A command pinned to a worker reaches that worker or fails. The router
    reads the workers of the command's scope (its tenant's, the platform's
    and the shared roster groups); a pinned command routes on its target's
    live row, inside the scope or not (a blank seat being claimed is in no
    tenant's group; a roster copy can lag). When the target has no row the
    router answers with an error naming the worker instead of falling back
    to its default strategy. A command addressed to the platform role
    is refused when no member runs, or when every live member reports it
    missing from its registry.

Dependencies:
    - motet.core.workers.routing.worker_router: WorkerRouter.route_command,
      RoutingContext.from_command (patched to a fixed context)
    - a SimpleNamespace readiness service: routing_workers serves the
      scoped list, get_worker_info the direct reads

Usage:
    pytest tests/unit/workers/test_pinned_routing.py -q

Notes:
    - The router fixture disables filters, so the tests are about what
      happens to a pin, not about eligibility; every row implements ``core``,
      the context's component, as a pin's strategy requires.
    - The failing decision has selected_worker None and an error that names
      the worker id and says "not rerouted".
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import List

import pytest

from motet.core.distributed.worker_readiness import WorkerInfo, WorkerState
from motet.core.workers.routing import worker_router as wr


def _info(worker_id: str, assigned: str = "acme") -> WorkerInfo:
    return WorkerInfo(worker_id=worker_id, state=WorkerState.READY, serves=["core", "mcp"],
                      implements=["runtime", "core", "mcp"], assigned_tenant_id=assigned,
                      last_heartbeat=0.0, warmup_completed=True)


@pytest.fixture()
def reads() -> List[str]:
    return []


@pytest.fixture()
def router(monkeypatch, reads):
    rows = {"platform_a": _info("platform_a", "platform"),
            "core_worker1": _info("core_worker1")}
    blanks = {"core_blank": _info("core_blank", "unassigned")}
    readiness = SimpleNamespace(
        routing_workers=lambda tenant_id: (dict(rows), True),
        get_worker_info=lambda wid: reads.append(wid) or blanks.get(wid),
    )
    router = wr.WorkerRouter(readiness)
    monkeypatch.setattr("motet.core.distributed.worker_tenancy.apply_trusted_identity", lambda workers, **_k: None)
    # No filtering here: this is about what happens to a pin, not about eligibility.
    monkeypatch.setattr(router, "_apply_filters", lambda workers, context: (list(workers), SimpleNamespace(get_killer_filter=lambda: None)))
    context = SimpleNamespace(
        target_worker_id=None, require_specific_worker=False, tenant_id="acme", component="core",
        session_id=None, avoid_worker_ids=None, preferred_worker_ids=None,
    )
    monkeypatch.setattr(wr.RoutingContext, "from_command", staticmethod(lambda command: context))
    return router


def test_a_pin_inside_the_scope_routes_on_the_live_row_not_the_copy(router, reads, monkeypatch) -> None:
    """The copy says the seat is still starting; its live row says ready."""
    stale = _info("core_worker1")
    stale.state = WorkerState.STARTING
    router.readiness_service.routing_workers = lambda tenant_id: ({"core_worker1": stale}, True)
    router.readiness_service.get_worker_info = lambda wid: reads.append(wid) or _info(wid)
    ready_only = lambda workers, context: ([w for w in workers if w["state"] == "ready"],  # noqa: E731
                                           SimpleNamespace(get_killer_filter=lambda: "ReadinessFilter"))
    monkeypatch.setattr(router, "_apply_filters", ready_only)
    decision = router.route_command(SimpleNamespace(), target_worker_id="core_worker1")
    assert decision.selected_worker["worker_id"] == "core_worker1" and reads == ["core_worker1"]


def test_a_pin_uses_the_copy_only_when_the_live_read_fails(router) -> None:
    def _down(wid):
        raise ConnectionError("redis down")

    router.readiness_service.get_worker_info = _down
    decision = router.route_command(SimpleNamespace(), target_worker_id="core_worker1")
    assert decision.selected_worker["worker_id"] == "core_worker1"


def test_a_pinned_target_outside_the_scope_is_read_directly(router, reads) -> None:
    decision = router.route_command(SimpleNamespace(), target_worker_id="core_blank")
    assert decision.selected_worker["worker_id"] == "core_blank"
    assert reads == ["core_blank"]


def test_a_pinned_command_fails_rather_than_go_to_another_worker(router) -> None:
    decision = router.route_command(SimpleNamespace(), target_worker_id="core_gone")
    assert decision.selected_worker is None
    assert "core_gone" in (decision.error or "") and "not rerouted" in (decision.error or "")


def test_a_claim_reaches_a_blank_seat_the_scope_filters_would_otherwise_empty(router, reads, monkeypatch) -> None:
    """On dev the scoped list held no worker a claim may use, so filtering emptied it before the pin was looked up."""
    only_blank = lambda workers, context: ([w for w in workers if w["worker_id"] == "core_blank"],  # noqa: E731
                                           SimpleNamespace(get_killer_filter=lambda: "LifecycleWorkerFilter"))
    monkeypatch.setattr(router, "_apply_filters", only_blank)
    decision = router.route_command(SimpleNamespace(), target_worker_id="core_blank")
    assert decision.selected_worker["worker_id"] == "core_blank" and reads == ["core_blank"]


def _platform(monkeypatch, status: str) -> None:
    monkeypatch.setattr("motet.core.workers.platform_member.platform_status", lambda *a, **k: {"status": status})


def test_a_command_addressed_to_the_platform_role_goes_to_the_role(router, reads, monkeypatch) -> None:
    """No member is chosen and no roster row is read: the role's lane stream takes it."""
    _platform(monkeypatch, "ok")
    router_context = wr.RoutingContext.from_command(None)
    router_context.tenant_id, router_context.command_type = "platform", "core.release_tenant_seats"
    decision = router.route_command(SimpleNamespace(), target_worker_id="platform")
    assert decision.selected_worker == {"worker_id": "platform", "selection_reason": "platform role"}
    assert reads == []


def test_a_product_tenant_reaches_the_role_only_with_its_own_seat_requests(router, monkeypatch) -> None:
    _platform(monkeypatch, "ok")
    context = wr.RoutingContext.from_command(None)
    context.tenant_id, context.command_type = "acme", "core.ensure_tenant_seat"
    assert router.route_command(SimpleNamespace(), target_worker_id="platform").selected_worker["worker_id"] == "platform"
    context.command_type = "core.deploy_bundle"
    refused = router.route_command(SimpleNamespace(), target_worker_id="platform")
    assert refused.selected_worker is None and "seat requests" in (refused.error or "")


def test_the_role_is_refused_only_when_no_platform_runs(router, monkeypatch) -> None:
    """A stale member row still counts for a minute (status stale): the entry waits on the stream for a live member."""
    context = wr.RoutingContext.from_command(None)
    context.tenant_id, context.command_type = "platform", "core.release_tenant_seats"
    _platform(monkeypatch, "stale")
    assert router.route_command(SimpleNamespace(), target_worker_id="platform").selected_worker["worker_id"] == "platform"
    _platform(monkeypatch, "down")
    down = router.route_command(SimpleNamespace(), target_worker_id="platform")
    assert down.selected_worker is None and "No platform member" in (down.error or "")


def test_a_seat_sends_its_seat_requests_without_reading_the_platform_members(router, monkeypatch) -> None:
    """The members' rows are a platform key a seat's gateway refuses: a seat never asks for them."""
    def refused(*_a, **_k):
        raise AssertionError("a seat read motet:platform:members")

    monkeypatch.setattr("motet.core.workers.platform_member.platform_status", refused)
    monkeypatch.setattr("motet.core.distributed.plane_router.resolves_tenants", lambda: False)
    context = wr.RoutingContext.from_command(None)
    context.tenant_id, context.command_type = "acme", "core.ensure_mcp_server_seat"
    assert router.route_command(SimpleNamespace(), target_worker_id="platform").selected_worker["worker_id"] == "platform"


def test_a_platform_command_every_live_member_lacks_is_refused_with_why(router, monkeypatch) -> None:
    """Every member would answer "Unknown command type": the router says so instead of queueing it."""
    from motet.core.workers import platform_member as pm

    lacking = {"worker_id": "platform_a", "boot_id": "b00t", "registry_size": 16, "heartbeat_age_seconds": 1.0,
               "commands_ok": False, "missing_commands": ["core.ensure_tenant_seat"]}
    healthy = {"worker_id": "platform_b", "boot_id": "f1ne", "registry_size": 87, "heartbeat_age_seconds": 1.0,
               "commands_ok": True, "missing_commands": []}
    members = [lacking]
    monkeypatch.setattr(pm, "platform_status", lambda *a, **k: {"status": "degraded", "members": members})
    context = wr.RoutingContext.from_command(None)
    context.tenant_id, context.command_type = "acme", "core.ensure_tenant_seat"
    refused = router.route_command(SimpleNamespace(), target_worker_id="platform")
    assert refused.selected_worker is None
    assert "missing the command 'core.ensure_tenant_seat'" in (refused.error or "")
    assert "boot b00t with 16 command types" in (refused.error or "")
    members.append(healthy)
    assert router.route_command(SimpleNamespace(), target_worker_id="platform").selected_worker["worker_id"] == "platform"
