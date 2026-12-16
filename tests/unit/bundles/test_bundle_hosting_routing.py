"""
Motet - Hosted Bundle Routing Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A bundle's commands, tool calls and handler batches go only to its
    bundle seat, and bundle seats take nothing else: the ``bundle:<id>``
    component by name (motet.core.workers.components, via
    motet.core.bundles.hosting), the component filter, and the bundle
    worker's components, assignment and load rules.

Dependencies:
    - pytest: test runner

Usage:
    pytest tests/unit/bundles/test_bundle_hosting_routing.py -q

Notes:
    - Reserved namespaces (``core``, ``mcp``, ``workflow``, ``user``,
      ``motet_admin``) never route to a bundle seat.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.bundles import hosting
from motet.core.workers.components import component_of
from motet.core.workers.routing.filters.component import ComponentFilter


def test_bundle_commands_tool_calls_and_handlers_are_the_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.fixtures.bundle_names import serve_names

    serve_names(monkeypatch, {"sales.forecast": "sales", "sales.lookup": "sales"})
    assert component_of("sales.forecast") == "bundle:sales"
    assert component_of("core.tool_execution", {"tool_name": "sales.lookup"}) == "bundle:sales"
    assert component_of("core.tool_execution", SimpleNamespace(tool_name="sales.lookup")) == "bundle:sales"
    assert component_of(hosting.EVENT_HANDLER_COMMAND, {"bundle_id": "sales"}) == "bundle:sales"
    # A name no installed bundle serves is no bundle's: it runs on Core seats.
    assert component_of("core.tool_execution", {"tool_name": "sales.skill.runner"}) == "core"
    assert component_of("core.tool_execution", {"tool_name": "core.http_get"}) == "core"
    assert component_of("core.tool_execution", {"tool_name": "mcp.github.list"}) == "mcp"
    assert component_of("core.tool_execution", {"tool_name": "workflow_research"}) == "core"
    assert component_of("core.agent_turn") == "core"
    assert component_of("motet_admin.tenant_list") == "core"


def test_a_reserved_namespace_never_routes_to_a_seat() -> None:
    assert component_of("core.tool_execution", {"tool_name": "user.brief"}) == "core"
    assert component_of("workflow.research") == "core"
    assert component_of(hosting.EVENT_HANDLER_COMMAND, {"bundle_id": "core"}) == "core"
    assert component_of(hosting.EVENT_HANDLER_COMMAND, {}) == "core"


def _workers() -> List[Dict[str, Any]]:
    return [
        {"worker_id": "standard", "serves": ["core", "mcp"], "implements": ["core", "mcp", "runtime"]},
        {"worker_id": "sales-1", "serves": ["bundle:sales"], "implements": ["runtime", "bundle:sales"]},
        {"worker_id": "crm-1", "serves": ["bundle:crm"], "implements": ["runtime", "bundle:crm"]},
    ]


@pytest.mark.parametrize("component,expected", [
    ("core", ["standard"]),
    ("mcp", ["standard"]),
    ("bundle:sales", ["sales-1"]),
])
def test_unpinned_work_goes_where_its_component_is_served(component: str, expected: List[str]) -> None:
    ctx = SimpleNamespace(component=component, require_specific_worker=False, target_worker_id=None)
    assert [w["worker_id"] for w in ComponentFilter().filter_workers(_workers(), ctx)] == expected


def test_only_the_runtime_reaches_a_bundle_seat_when_pinned() -> None:
    """A pinned command reaches a worker that implements it: the coordinators, not core work."""
    ctx = SimpleNamespace(component="runtime", require_specific_worker=True, target_worker_id="sales-1")
    assert "sales-1" in [w["worker_id"] for w in ComponentFilter().filter_workers(_workers(), ctx)]
    ctx = SimpleNamespace(component="core", require_specific_worker=True, target_worker_id="sales-1")
    assert "sales-1" not in [w["worker_id"] for w in ComponentFilter().filter_workers(_workers(), ctx)]


def test_bundle_worker_serves_only_its_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers.components import this_worker_components

    monkeypatch.setenv(hosting.ENV_WORKER_BUNDLE, "sales")
    monkeypatch.setenv("MOTET_IMAGE_TARGET", "worker-base")
    monkeypatch.setattr("motet.core.workers.worker_assignment.is_platform_worker", lambda: False)
    implements, served = this_worker_components()
    assert served == {"bundle:sales"}
    assert implements == {"runtime", "core.device", "bundle:sales"}  # worker-base also runs device broker seats


def test_bundle_worker_must_serve_a_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import worker_assignment as wa

    monkeypatch.setenv(hosting.ENV_WORKER_BUNDLE, "sales")
    with pytest.raises(RuntimeError, match="MOTET_WORKER_ASSIGNED_TENANT_ID"):
        wa._refuse_fleet_bundle_worker(None)
    with pytest.raises(RuntimeError):
        wa._refuse_fleet_bundle_worker(wa.ASSIGNMENT_PLATFORM)
    assert wa._refuse_fleet_bundle_worker("acme") == "acme"
    assert wa._refuse_fleet_bundle_worker(wa.ASSIGNMENT_UNASSIGNED) == wa.ASSIGNMENT_UNASSIGNED


def test_bundle_worker_loads_only_its_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles.bundle_reload import worker_may_load_bundle

    monkeypatch.setenv(hosting.ENV_WORKER_BUNDLE, "sales")
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "acme")
    allowed, reason = worker_may_load_bundle(None, bundle_id="crm", worker_id="sales-1")
    assert not allowed and "loads only that bundle" in reason
    assert worker_may_load_bundle({"tenant_ids": ["acme"]}, bundle_id="sales", worker_id="sales-1")[0]


def test_a_worker_that_cannot_read_its_assignment_loads_no_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    """An assignment read error refuses the load (a blank pool worker must not load tenant bundles)."""
    from motet.core.bundles.bundle_reload import worker_may_load_bundle

    monkeypatch.delenv(hosting.ENV_WORKER_BUNDLE, raising=False)

    def _unreadable() -> str:
        raise RuntimeError("assignment unreadable")

    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", _unreadable)
    allowed, reason = worker_may_load_bundle({"tenant_ids": ["acme"]}, bundle_id="sales", worker_id="w1")
    assert not allowed and "assignment unreadable" in reason
    assert not worker_may_load_bundle(None, bundle_id="notes", worker_id="w1")[0]


def test_a_bundle_whose_targeting_cannot_be_parsed_is_not_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles.bundle_reload import worker_may_load_bundle

    monkeypatch.delenv(hosting.ENV_WORKER_BUNDLE, raising=False)
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "acme")
    allowed, reason = worker_may_load_bundle({"tenant_ids": "not-a-list-of-ids", "bogus": object()},
                                             bundle_id="sales", worker_id="w1")
    assert not allowed and "targeting unreadable" in reason


def test_bundle_worker_starts_no_mcp_watcher(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import mcp_watcher

    monkeypatch.setenv("MOTET_MCP_ENABLED", "true")
    monkeypatch.setenv(hosting.ENV_WORKER_BUNDLE, "sales")
    monkeypatch.setattr("motet.core.workers.worker_assignment.is_blank_pool_worker", lambda: False)
    monkeypatch.setattr(mcp_watcher, "_mcp_watcher_started_pid", None)

    def _no_watcher(*_a: object, **_k: object) -> None:
        raise AssertionError("a bundle worker must not start the MCP watcher")

    monkeypatch.setattr(mcp_watcher, "_mcp_tool_watcher", _no_watcher)
    monkeypatch.setattr("motet.core.workers.worker_assignment.assigned_product_tenant_id", lambda: "acme")
    mcp_watcher.ensure_mcp_watcher_started("sales-1", object())
    assert mcp_watcher._mcp_watcher_started_pid is None
