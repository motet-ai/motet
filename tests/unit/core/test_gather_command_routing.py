"""
Motet - Concurrency Routing Regression Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    Regression tests for concurrency command routing behavior. Validates that
    GatherCommand, MapCommand and dispatch's child routing respect WorkerRouter output
    and never fall back to a shared queue for strict-routing commands (a
    device tool's core.device component, an explicit target); the failure is
    that child's alone and
    its siblings still run. A gather's children run for whom the gather runs.

Dependencies:
    - pytest: Assertion framework and exception assertions
    - unittest.mock: Router/task signature mocking
    - motet.core.commands.concurrency: Commands under test
    - motet.core.commands.builtin.tool: Tool command factory

Usage:
    pytest -q tests/unit/core/test_gather_command_routing.py

Notes:
    - These tests mock WorkerRouter and do not require running workers.
    - Every test uses the in_memory_command_data fixture (tests/unit/core/conftest.py):
      building a gather serializes its children, which stores their command data,
      and that must not reach the process Redis or tenant vault.
    - Strict-routing guard prevents unsafe fallback to generic queue routing.
"""

import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock

from motet.core.commands.concurrency import (
    DEFAULT_JOIN_TIMEOUT_SECONDS,
    GatherCommand,
    MapCommand,
    join_timeout_seconds,
    join_wait_timeout_seconds,
)
from motet.core.commands.builtin.tool import tool_execution
from motet.core.commands.command_data_classes import ToolExecutionData

pytestmark = pytest.mark.usefixtures("in_memory_command_data")


def _make_device_tool_command(task_id: str = "task-1") -> object:
    """A device tool's command (the core.device component), which strict routing never sends to the shared queue."""
    child = tool_execution(
        data=ToolExecutionData(tool_name="core.device_clipboard_write", parameters={"text": "x"}),
        task_id=task_id,
        tenant_id="test-tenant-123",
        conversation_id="conv-1",
    )
    return child


def test_gather_routes_child_to_selected_worker_queue() -> None:
    """GatherCommand should honor WorkerRouter.route_command selected worker."""
    child = _make_device_tool_command()
    gather = GatherCommand.create(
        commands=[child],
        task_id="task-1",
        tenant_id="test-tenant-123",
        conversation_id="conv-1",
    )

    mock_router = MagicMock()
    mock_router.route_command.return_value = SimpleNamespace(
        selected_worker={"worker_id": "broker_123"},
        strategy_used="least_loaded",
        error=None,
    )

    routed = gather._create_routed_tasks([child], mock_router)

    assert len(routed) == 1
    assert routed[0]["queue_name"] == "test-tenant-123:worker.broker_123"
    assert routed[0]["command_data"]


def test_gather_strict_routing_fails_the_child_when_no_worker_selected() -> None:
    """A strict-routing child with no eligible worker fails on its own; it never falls back to a shared queue."""
    child = _make_device_tool_command(task_id="task-2")
    gather = GatherCommand.create(
        commands=[child],
        task_id="task-2",
        tenant_id="test-tenant-123",
        conversation_id="conv-1",
    )
    mock_router = MagicMock()
    mock_router.route_command.return_value = SimpleNamespace(
        selected_worker=None,
        strategy_used="least_loaded",
        error="No workers passed filtering",
    )

    (task,) = gather._create_routed_tasks([child], mock_router)
    assert "Strict routing required" in task["routing_error"] and "queue_name" not in task


def test_one_unroutable_child_does_not_fail_its_siblings(monkeypatch) -> None:
    """A bundle reload pinned to an unreachable worker: the other workers' reloads still run."""
    from motet.core.commands import concurrency

    stranded, reachable = _make_device_tool_command("task-5"), _make_device_tool_command("task-5")
    gather = GatherCommand.create(commands=[stranded, reachable], task_id="task-5",
                                  tenant_id="test-tenant-123", conversation_id="conv-1")
    picks = iter([None, {"worker_id": "broker_ok"}])
    router = MagicMock()
    router.route_command.side_effect = lambda cmd: SimpleNamespace(
        selected_worker=next(picks), strategy_used="specific_worker", error="Target worker gone")
    dispatched = []
    monkeypatch.setattr(concurrency, "_dispatch_signatures",
                        lambda tasks: dispatched.extend(t["queue_name"] for t in tasks) or [f"w{i}" for i in range(len(tasks))])
    monkeypatch.setattr(concurrency, "collect_child_wait_results", lambda **kw: [
        {"command_id": str(c.command_id), "command_type": "tool_execution", "status": "success",
         "result": {"status": "success", "data": {"ok": True}, "metadata": {}}}
        for c in kw["child_commands"]])
    monkeypatch.setattr(gather, "_deserialize_child_commands", lambda ctx: [stranded, reachable])
    out = gather._do_execute({"worker_id": "platform_a", "worker_router": router})
    assert dispatched == ["test-tenant-123:worker.broker_ok"]
    assert out["status"] != "error" and out["data"]["successful"] == 1 and out["data"]["failed"] == 1
    (failed,) = out["error"]["details"]["failed_commands"]
    assert failed["metadata"]["command_id"] == str(stranded.command_id)
    assert failed["error"]["type"] == "RoutingError"


def test_dispatch_strict_routing_fails_the_child_when_no_worker_selected() -> None:
    """A strict-routing dispatch child with no eligible worker is not enqueued; it never falls back."""
    from motet.core.commands.concurrency import _route_children

    child = _make_device_tool_command(task_id="task-3")
    mock_router = MagicMock()
    mock_router.route_command.return_value = SimpleNamespace(
        selected_worker=None, strategy_used="least_loaded", error="No workers passed filtering")

    (task,) = _route_children([child], mock_router, log_prefix="dispatch")
    assert "Strict routing required" in task["routing_error"] and "queue_name" not in task


def test_map_strict_routing_fails_the_instance_when_no_worker_selected() -> None:
    """A strict-routing map instance with no eligible worker fails on its own; it never falls back."""
    child = _make_device_tool_command(task_id="task-4")
    map_cmd = MapCommand.create(
        command_type="tool_execution",
        inputs=[{"tool_name": "core.device_clipboard_write", "parameters": {"text": "x"}}],
        task_id="task-4",
        tenant_id="test-tenant-123",
        conversation_id="conv-1",
    )
    mock_router = MagicMock()
    mock_router.route_command.return_value = SimpleNamespace(
        selected_worker=None, strategy_used="least_loaded", error="No workers passed filtering")

    (task,) = map_cmd._create_routed_tasks([child], mock_router)
    assert "Strict routing required" in task["routing_error"] and "queue_name" not in task


def test_map_aggregate_uses_nested_adr_status_for_failure() -> None:
    """MapCommand counts nested ADR error as failed even if event status is success."""
    map_cmd = MapCommand.create(
        command_type="core.claim_tenant_worker",
        inputs=[{"bundle_id": "expert-panel"}],
        task_id="task-map-aggregate-1",
        tenant_id="test-tenant-123",
        conversation_id="conv-1",
    )

    completed_commands = {
        "cmd-1": {
            "command_id": "cmd-1",
            "status": "success",  # event transport status
            "result": {
                "status": "error",  # nested ADR-0029 command status (authoritative)
                "error": {
                    "type": "CommandExecutionError",
                    "message": "reload failed",
                    "details": {"bundle_id": "expert-panel"},
                },
            },
        }
    }

    aggregated = map_cmd._aggregate_batch_results(completed_commands, ordered_command_ids=["cmd-1"])

    assert aggregated["status"] == "error"
    assert aggregated["data"]["successful"] == 0
    assert aggregated["data"]["failed"] == 1
    assert aggregated["data"]["results"][0]["status"] == "error"
    assert aggregated["data"]["results"][0]["error"]["message"] == "reload failed"


def test_map_aggregate_reports_partial_success_from_nested_status() -> None:
    """MapCommand reports partial_success when nested ADR statuses are mixed."""
    map_cmd = MapCommand.create(
        command_type="core.claim_tenant_worker",
        inputs=[{"bundle_id": "a"}, {"bundle_id": "b"}],
        task_id="task-map-aggregate-2",
        tenant_id="test-tenant-123",
        conversation_id="conv-1",
    )

    completed_commands = {
        "cmd-ok": {
            "command_id": "cmd-ok",
            "status": "success",
            "result": {"status": "success", "data": {"registered_tools": ["a.tool"]}},
        },
        "cmd-fail": {
            "command_id": "cmd-fail",
            "status": "success",
            "result": {
                "status": "error",
                "error": {"type": "RuntimeError", "message": "import failed", "details": {}},
            },
        },
    }

    aggregated = map_cmd._aggregate_batch_results(
        completed_commands,
        ordered_command_ids=["cmd-ok", "cmd-fail"],
    )

    assert aggregated["status"] == "partial_success"
    assert aggregated["data"]["successful"] == 1
    assert aggregated["data"]["failed"] == 1
    assert aggregated["data"]["results"][0]["status"] == "success"
    assert aggregated["data"]["results"][0]["data"] == {"registered_tools": ["a.tool"]}
    assert aggregated["data"]["results"][0]["metadata"]["command_id"] == "cmd-ok"
    assert aggregated["data"]["results"][1]["status"] == "error"


def test_join_timeout_covers_child_plus_overhead() -> None:
    assert join_timeout_seconds(requested=None, child_timeouts=[]) == DEFAULT_JOIN_TIMEOUT_SECONDS
    assert join_timeout_seconds(requested=366, child_timeouts=[366]) == 396
    assert join_timeout_seconds(requested=600, child_timeouts=[300]) == 600


def test_join_wait_timeout_leaves_persist_slack() -> None:
    assert join_wait_timeout_seconds(own_timeout=396, child_max=366) == 381.0


def test_gather_create_sets_timeout_from_children() -> None:
    child = _make_device_tool_command()
    child.distributed_context.timeout_seconds = 300
    gather = GatherCommand.create(
        commands=[child],
        task_id="task-timeout",
        tenant_id="test-tenant-123",
        conversation_id="conv-1",
    )
    assert gather.distributed_context.timeout_seconds == 330


def test_a_product_tenant_command_never_falls_back_to_the_shared_queue(monkeypatch) -> None:
    """Only the platform worker reads the shared queue: every product tenant's command is strictly routed."""
    from types import SimpleNamespace

    from motet.core.commands import concurrency

    monkeypatch.setattr("motet.core.tenancy.tenant_domains.tenant_domain_is_enforced",
                        lambda t: pytest.fail("strict routing does not read the domain"))
    cmd = lambda tenant: SimpleNamespace(get_command_type=lambda: "core.agent_turn", data=None,
                                         distributed_context=SimpleNamespace(target_worker_id=None, tenant_id=tenant))
    assert concurrency._get_strict_routing_reason(cmd("acme")) == "tenant_id=acme"
    assert concurrency._get_strict_routing_reason(cmd("no-domain-yet")) == "tenant_id=no-domain-yet"
    assert concurrency._get_strict_routing_reason(cmd("platform")) is None
    assert concurrency._get_strict_routing_reason(cmd(None)) is None


@pytest.mark.parametrize("tenant_id, child_runs_as", [
    ("acme", ("acme", "bob")),          # whatever the child's serialized form says
    ("platform", ("other", "alice")),   # the platform's own gather, for several tenants' seats
])
def test_a_gathers_children_run_as_the_gather(tenant_id: str, child_runs_as: tuple) -> None:
    child = tool_execution(
        data=ToolExecutionData(tool_name="core.current_time", parameters={}), task_id="task-6",
        tenant_id="other", principal_id="alice", conversation_id="conv-1",
    )
    gather = GatherCommand.create(commands=[child], task_id="task-6", tenant_id=tenant_id, principal_id="bob",
                                  conversation_id="conv-2")
    (rebuilt,) = gather._deserialize_child_commands({})
    ctx = rebuilt.distributed_context
    assert (ctx.tenant_id, ctx.principal_id) == child_runs_as
    assert ctx.parent_command_id == gather.command_id
    if tenant_id != "platform":
        assert ctx.user_grant is gather.distributed_context.user_grant
        assert ctx.project_id == gather.distributed_context.project_id
