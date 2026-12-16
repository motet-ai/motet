"""
Motet - Fan-Out Wake Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    A gather, dispatch or map child whose seat is released (a product
    tenant's child the router found no worker for) wakes that seat with the
    invoker's ``_wake_tenant_for``, the wake a parked dispatch runs, and is
    routed again. Children waiting on one seat share one wake; children of
    two bundles wake each bundle's seat once, the two wakes side by side.
    A child still unroutable after the wake, or whose wake failed, fails on
    its own and its siblings run. A product tenant's device tool with no
    broker running wakes the tenant's device broker seat. A child that
    routes, or a strict child no seat could serve (a device tool of a tenant
    that has no seats), never wakes anything.

Dependencies:
    - pytest: fixtures and monkeypatch
    - motet.core.commands.concurrency: GatherCommand, MapCommand and the
      ``_seat_waker`` hook the tests replace
    - motet.core.commands.context: MotetContext.dispatch, which routes its
      children in the caller
    - motet.core.commands.builtin.tool: real tool_execution children
    - motet.core.commands.public_errors: the wake's CommandDispatchError

Usage:
    pytest tests/unit/core/test_fan_out_wake.py -q

Notes:
    - Every test uses ``in_memory_command_data`` (tests/unit/core/conftest.py):
      serializing a child stores its data, which must not reach Redis.
    - ``tenant_domain_is_enforced`` is patched so only acme is a product
      tenant; ``seat_to_wake`` reads the bundle from the tool name.
    - The router is scripted: a child routes only once its seat has woken.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set

import pytest

from motet.core.commands import concurrency
from motet.core.commands.builtin.tool import tool_execution
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.commands.concurrency import GatherCommand, MapCommand
from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode

pytestmark = pytest.mark.usefixtures("in_memory_command_data")

NO_ROUTE = "No workers passed filtering (killer: ComponentFilter)"


def _bundle_of(cmd: Any) -> Optional[str]:
    data = getattr(cmd, "data", None)
    tool = data.get("tool_name") if isinstance(data, dict) else getattr(data, "tool_name", "")
    prefix = str(tool or "").split(".", 1)[0]
    return None if prefix == "core" else prefix


@pytest.fixture(autouse=True)
def _installed_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each bundle in these tests serves its own tools."""
    from motet.core.bundles import bundle_names
    from motet_sdk.bundle_types import namespace_of

    monkeypatch.setattr(bundle_names, "serving_bundle", lambda name, tenant_id=None: namespace_of(name) or None)


@pytest.fixture(autouse=True)
def _acme_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.tenant_domain_is_enforced", lambda tid: tid == "acme")


class _Seats:
    """A router and a waker over a set of released bundle seats."""

    def __init__(self, parked: Set[str], *, wake_fixes: bool = True, wake_error: Optional[Exception] = None) -> None:
        self.parked = set(parked)
        self.wake_fixes = wake_fixes
        self.wake_error = wake_error
        self.wakes: List[Dict[str, Any]] = []
        self.routes: List[str] = []
        self.router = SimpleNamespace(route_command=self.route_command)

    def route_command(self, cmd: Any) -> Any:
        bundle = _bundle_of(cmd) or "tenant"
        self.routes.append(str(cmd.command_id))
        if bundle in self.parked:
            return SimpleNamespace(selected_worker=None, strategy_used="least_loaded", error=NO_ROUTE)
        return SimpleNamespace(selected_worker={"worker_id": f"core_{bundle}"}, strategy_used="least_loaded", error=None)

    def _wake_tenant_for(self, cmd: Any, target: Any, error: str) -> bool:
        self.wakes.append({"bundle": _bundle_of(cmd), "target": target, "error": error})
        if self.wake_error is not None:
            raise self.wake_error
        if self.wake_fixes:
            self.parked.discard(_bundle_of(cmd) or "tenant")
        return True


def _install(monkeypatch: pytest.MonkeyPatch, seats: _Seats) -> None:
    monkeypatch.setattr(concurrency, "_seat_waker", lambda: seats)


def _child(tool: str, tenant: str = "acme") -> Any:
    return tool_execution(
        data=ToolExecutionData(tool_name=tool, parameters={"rows": [["g87", 1]]}),
        task_id="task-g87", tenant_id=tenant, conversation_id="conv-g87",
    )


def _gather(children: List[Any]) -> GatherCommand:
    return GatherCommand.create(commands=children, task_id="task-g87", tenant_id="acme", conversation_id="conv-g87")


def _dispatch(monkeypatch: pytest.MonkeyPatch, seats: "_Seats", children: List[Any]) -> Any:
    """``motet.dispatch`` on a worker whose router is ``seats``': (ids, enqueued queue names, the context)."""
    from motet.core.commands.context import MotetContext

    motet = MotetContext(worker_context={"worker_router": seats.router}, task_id="task-g87", command_id="parent-g87",
                         tenant_id="acme", conversation_id="conv-g87")
    enqueued: List[str] = []
    monkeypatch.setattr("motet.core.workers.taskiq_app.enqueue_process_commands",
                        lambda jobs: enqueued.extend(j["queue_name"] for j in jobs) or [])
    return motet.dispatch(children), enqueued, motet


def _succeed_children(monkeypatch: pytest.MonkeyPatch, dispatched: List[str]) -> None:
    monkeypatch.setattr(concurrency, "_dispatch_signatures",
                        lambda tasks: dispatched.extend(t["queue_name"] for t in tasks) or [f"w{i}" for i in range(len(tasks))])
    monkeypatch.setattr(concurrency, "collect_child_wait_results", lambda **kw: [
        {"command_id": str(c.command_id), "command_type": "core.tool_execution", "status": "success",
         "result": {"status": "success", "data": {"ok": True}, "metadata": {}}}
        for c in kw["child_commands"]])


# --- gather ---------------------------------------------------------------


def test_gather_wakes_a_parked_bundle_seat_once_and_routes_its_children(monkeypatch: pytest.MonkeyPatch) -> None:
    """The G87 turn: a tool batch naming a hosted bundle's tool while the bundle's seat is parked."""
    seats = _Seats({"hosted-demo"})
    _install(monkeypatch, seats)
    first, second, sibling = _child("hosted-demo.table_tool"), _child("hosted-demo.table_tool"), _child("core.echo")
    gather = _gather([first, second, sibling])

    routed = gather._create_routed_tasks([first, second, sibling], seats.router)

    assert seats.wakes == [{"bundle": "hosted-demo", "target": None, "error": NO_ROUTE}]
    assert [t["queue_name"] for t in routed] == ["acme:worker.core_hosted-demo", "acme:worker.core_hosted-demo", "acme:worker.core_tenant"]
    assert all("routing_error" not in t and "wake_on" not in t for t in routed)


def test_gather_wakes_each_bundle_seat_once(monkeypatch: pytest.MonkeyPatch) -> None:
    seats = _Seats({"alpha", "beta"})
    _install(monkeypatch, seats)
    children = [_child("alpha.one"), _child("beta.one"), _child("alpha.two")]

    routed = _gather(children)._create_routed_tasks(children, seats.router)

    assert sorted(w["bundle"] for w in seats.wakes) == ["alpha", "beta"]
    assert [t["queue_name"] for t in routed] == ["acme:worker.core_alpha", "acme:worker.core_beta", "acme:worker.core_alpha"]


def test_two_bundle_seats_wake_side_by_side(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each ensure takes its own seat's lock, so the caller does not wait for one seat before asking for the next."""
    import threading

    both_waking = threading.Barrier(2, timeout=5)
    seats = _Seats({"alpha", "beta"})
    wake = seats._wake_tenant_for

    def _overlapping(cmd: Any, target: Any, error: str) -> bool:
        both_waking.wait()  # breaks (and fails the wake) if the two wakes run one after the other
        return wake(cmd, target, error)

    seats._wake_tenant_for = _overlapping
    _install(monkeypatch, seats)
    children = [_child("alpha.one"), _child("beta.one")]

    routed = _gather(children)._create_routed_tasks(children, seats.router)

    assert sorted(w["bundle"] for w in seats.wakes) == ["alpha", "beta"]
    assert [t["queue_name"] for t in routed] == ["acme:worker.core_alpha", "acme:worker.core_beta"]


def test_gather_child_still_unroutable_after_the_wake_fails_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    seats = _Seats({"hosted-demo"}, wake_fixes=False)
    _install(monkeypatch, seats)
    stranded, sibling = _child("hosted-demo.table_tool"), _child("core.echo")
    gather = _gather([stranded, sibling])
    dispatched: List[str] = []
    _succeed_children(monkeypatch, dispatched)
    monkeypatch.setattr(gather, "_deserialize_child_commands", lambda ctx: [stranded, sibling])

    out = gather._do_execute({"worker_id": "core_acme_1", "worker_router": seats.router})

    assert len(seats.wakes) == 1
    assert dispatched == ["acme:worker.core_tenant"]
    assert out["data"]["successful"] == 1 and out["data"]["failed"] == 1
    (failed,) = out["error"]["details"]["failed_commands"]
    assert failed["metadata"]["command_id"] == str(stranded.command_id)
    assert failed["error"]["type"] == "RoutingError"
    assert "Strict routing required but no eligible worker found (reason=tenant_id=acme" in failed["error"]["message"]
    assert failed["error"]["details"]["dispatch_error_code"] == DispatchErrorCode.TENANT_WAKING.value


def test_gather_child_whose_wake_failed_fails_alone_with_the_wakes_error(monkeypatch: pytest.MonkeyPatch) -> None:
    failure = CommandDispatchError("waking tenant 'acme' failed: no capacity",
                                   code=DispatchErrorCode.TENANT_WAKE_FAILED.value)
    seats = _Seats({"hosted-demo"}, wake_error=failure)
    _install(monkeypatch, seats)
    first, second, sibling = _child("hosted-demo.table_tool"), _child("hosted-demo.table_tool"), _child("core.echo")

    routed = _gather([first, second, sibling])._create_routed_tasks([first, second, sibling], seats.router)

    assert len(seats.wakes) == 1
    for task in routed[:2]:
        assert "no capacity" in task["routing_error"]
        assert task["dispatch_error_code"] == DispatchErrorCode.TENANT_WAKE_FAILED.value
    assert routed[2]["queue_name"] == "acme:worker.core_tenant"


def test_gather_never_wakes_when_every_child_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    seats = _Seats(set())
    monkeypatch.setattr(concurrency, "_seat_waker", lambda: pytest.fail("no wake when routing succeeds"))
    children = [_child("hosted-demo.table_tool"), _child("core.echo")]

    routed = _gather(children)._create_routed_tasks(children, seats.router)

    assert [t["queue_name"] for t in routed] == ["acme:worker.core_hosted-demo", "acme:worker.core_tenant"]


def test_a_device_child_wakes_the_device_broker_seat_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A product tenant's device tools with no broker running: one wake of the tenant's device broker seat."""
    from motet.core.workers.tenant_wake import SeatWake

    seats = _Seats({"tenant"})
    _install(monkeypatch, seats)
    first, second = _child("core.device_clipboard_write"), _child("core.device_clipboard_write")
    assert concurrency._wake_key(first) == ("acme", SeatWake("device_broker").key())

    routed = _gather([first, second])._create_routed_tasks([first, second], seats.router)

    assert seats.wakes == [{"bundle": None, "target": None, "error": NO_ROUTE}]
    assert [t["queue_name"] for t in routed] == ["acme:worker.core_tenant", "acme:worker.core_tenant"]


def test_a_strict_child_no_seat_could_serve_never_wakes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A device tool for a tenant with no compute domain: it has no seats, so it fails strictly with no wake."""
    monkeypatch.setattr(concurrency, "_seat_waker", lambda: pytest.fail("a tenant with no seats wakes nothing"))
    child = _child("core.device_clipboard_write", tenant="test-tenant-123")
    seats = _Seats({"tenant"})

    (task,) = _gather([child])._create_routed_tasks([child], seats.router)

    assert "reason=tenant_id=test-tenant-123" in task["routing_error"] and "wake_on" not in task


# --- dispatch -------------------------------------------------------------


def test_dispatch_wakes_a_parked_seat_once_and_enqueues_its_children(monkeypatch: pytest.MonkeyPatch) -> None:
    seats = _Seats({"hosted-demo"})
    _install(monkeypatch, seats)

    ids, enqueued, motet = _dispatch(monkeypatch, seats, [_child("hosted-demo.table_tool"),
                                                         _child("hosted-demo.table_tool")])

    assert len(seats.wakes) == 1
    assert enqueued == ["acme:worker.core_hosted-demo", "acme:worker.core_hosted-demo"]
    assert len(ids) == 2 and motet._warnings == []


def test_dispatch_child_still_unroutable_after_the_wake_fails_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    seats = _Seats({"hosted-demo"}, wake_fixes=False)
    _install(monkeypatch, seats)

    ids, enqueued, motet = _dispatch(monkeypatch, seats, [_child("hosted-demo.table_tool"), _child("core.echo")])

    assert len(seats.wakes) == 1
    assert enqueued == ["acme:worker.core_tenant"]
    assert len(ids) == 1
    assert motet._warnings == ["1 of 2 dispatched commands could not be routed"]


def test_dispatch_with_no_child_routable_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    seats = _Seats({"hosted-demo"}, wake_fixes=False)
    _install(monkeypatch, seats)
    with pytest.raises(CommandDispatchError) as raised:
        _dispatch(monkeypatch, seats, [_child("hosted-demo.table_tool")])

    assert raised.value.code == DispatchErrorCode.NO_WORKER_ROUTE.value
    assert "Strict routing required" in raised.value.detail


def test_dispatch_never_wakes_when_every_child_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    seats = _Seats(set())
    monkeypatch.setattr(concurrency, "_seat_waker", lambda: pytest.fail("no wake when routing succeeds"))
    ids, enqueued, _motet = _dispatch(monkeypatch, seats, [_child("hosted-demo.table_tool")])

    assert enqueued == ["acme:worker.core_hosted-demo"] and len(ids) == 1


# --- map ------------------------------------------------------------------


def _map(count: int) -> MapCommand:
    return MapCommand.create(
        command_type="core.tool_execution",
        inputs=[{"tool_name": "hosted-demo.table_tool", "parameters": {"rows": [[str(i), i]]}} for i in range(count)],
        task_id="task-g87", tenant_id="acme", conversation_id="conv-g87",
    )


def test_map_wakes_a_parked_seat_once_and_routes_its_instances(monkeypatch: pytest.MonkeyPatch) -> None:
    seats = _Seats({"hosted-demo"})
    _install(monkeypatch, seats)
    map_cmd = _map(3)
    instances = map_cmd._create_command_instances()

    routed = map_cmd._create_routed_tasks(instances, seats.router)

    assert len(seats.wakes) == 1
    assert [t["queue_name"] for t in routed] == ["acme:worker.core_hosted-demo"] * 3


def test_map_instance_still_unroutable_fails_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    seats = _Seats({"hosted-demo"}, wake_fixes=False)
    _install(monkeypatch, seats)
    map_cmd = _map(2)
    stranded = map_cmd._create_command_instances()[0]
    sibling = _child("core.echo")
    monkeypatch.setattr(map_cmd, "_create_command_instances", lambda: [stranded, sibling])
    dispatched: List[str] = []
    _succeed_children(monkeypatch, dispatched)

    out = map_cmd._do_execute({"worker_id": "core_acme_1", "worker_router": seats.router})

    assert len(seats.wakes) == 1
    assert dispatched == ["acme:worker.core_tenant"]
    assert out["data"]["successful"] == 1 and out["data"]["failed"] == 1
    first, second = out["data"]["results"]
    assert first["status"] == "error" and first["error"]["type"] == "RoutingError"
    assert second["status"] == "success"
