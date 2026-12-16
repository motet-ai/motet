"""
Motet - Tenant Wake-On-Demand Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    The wake side of the tenant idle policy: which dispatch failures count
    as demand, what never wakes (pinned dispatches, reserved tenants,
    tenants without a domain, execution errors, the lifecycle commands
    themselves), the envelope the wake rides to the lifecycle worker, the
    wake timeout floor, and the invoker's retry-once loop (the platform
    publishes the woken seat's roster before the wake returns). A wake is built outside the failed command's
    identity context and retries while the lifecycle worker is busy.

Dependencies:
    - motet.core.workers.tenant_wake: should_wake_for, wake_enabled,
      wake_timeout_seconds, wake_tenant, request_wake, SeatWake, seat_to_wake
      (the seat a command's component wakes), WAKE_ENV, WAKE_TIMEOUT_ENV
    - motet.core.workers.command_invoker.DistributedInvokerNode, built with
      __new__ over a _Executor whose scripted outcomes answer each dispatch
    - tenant_domain_is_enforced, monkeypatched so only acme is enforced

Usage:
    pytest tests/unit/workers/test_tenant_wake.py -q

Notes:
    - An autouse fixture clears WAKE_ENV.
    - The invoker tests patch _require_tenant_for_dispatch and wake_tenant;
      a wake that raises, or an ensure that answers an error envelope,
      answers ``tenant_wake_failed`` with the wake's own error.
    - WAKE_DISPATCH_RETRY_SECONDS is set to 0 for the busy-worker retry.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.workers import tenant_wake as tw

ROUTING = "Command execution failed: No workers passed filtering (killer: TenantDomainFilter)"


@pytest.fixture(autouse=True)
def _enforced(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(tw.WAKE_ENV, raising=False)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.tenant_domain_is_enforced", lambda tid: tid == "acme")


def test_a_routing_failure_for_an_enforced_product_tenant_is_demand() -> None:
    assert tw.should_wake_for(tenant_id="acme", target_worker_id=None, error=ROUTING, command_type="core.agent_turn")
    assert tw.should_wake_for(tenant_id="ACME ", target_worker_id=None, error="No workers available")


def test_what_never_wakes() -> None:
    # pinned dispatches, reserved tenants, non-domain tenants, execution errors, the lifecycle commands themselves
    assert not tw.should_wake_for(tenant_id="acme", target_worker_id="core_abc", error=ROUTING)
    assert not tw.should_wake_for(tenant_id="platform", target_worker_id=None, error=ROUTING)
    assert not tw.should_wake_for(tenant_id="unassigned", target_worker_id=None, error=ROUTING)
    assert not tw.should_wake_for(tenant_id="", target_worker_id=None, error=ROUTING)
    assert not tw.should_wake_for(tenant_id="globex", target_worker_id=None, error=ROUTING)  # no domain record
    assert not tw.should_wake_for(tenant_id="acme", target_worker_id=None, error="Timeout waiting for result")
    for ct in ("core.ensure_tenant_seat", "core.ensure_mcp_server_seat", "core.release_mcp_server_seat", "core.claim_tenant_worker", "core.provision_tenant"):
        assert not tw.should_wake_for(tenant_id="acme", target_worker_id=None, error=ROUTING, command_type=ct)


def test_the_hook_can_be_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(tw.WAKE_ENV, "0")
    assert not tw.should_wake_for(tenant_id="acme", target_worker_id=None, error=ROUTING)
    assert not tw.wake_enabled()


def test_wake_timeout_has_a_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(tw.WAKE_TIMEOUT_ENV, raising=False)
    assert tw.wake_timeout_seconds() == 180
    monkeypatch.setenv(tw.WAKE_TIMEOUT_ENV, "5")
    assert tw.wake_timeout_seconds() == 30
    monkeypatch.setenv(tw.WAKE_TIMEOUT_ENV, "junk")
    assert tw.wake_timeout_seconds() == 180


@pytest.mark.parametrize("sender_assignment,envelope", [(None, "platform"), ("acme", "acme")],
                         ids=["fleet_process", "seat"])
def test_the_wake_goes_to_the_lifecycle_worker_under_its_senders_plane(
    monkeypatch: pytest.MonkeyPatch, sender_assignment: Any, envelope: str
) -> None:
    built: Dict[str, Any] = {}

    def _factory(**kwargs: Any) -> Any:
        built.update(kwargs)
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr("motet.core.commands.builtin.tenancy.ensure_tenant_seat", _factory)
    monkeypatch.setattr("motet.core.workers.worker_assignment.assigned_product_tenant_id", lambda: sender_assignment)
    monkeypatch.setenv(tw.WAKE_TIMEOUT_ENV, "120")
    dispatched: List[Any] = []
    outcome = tw.wake_tenant("Acme", dispatch=lambda cmd, target: dispatched.append((cmd, target)) or {"ok": True},
                             seat=tw.SeatWake("core"))
    assert outcome == {"ok": True}
    (cmd, target), = dispatched
    assert target == "platform"
    # A fleet process's wake is the platform's (the tenant may be asleep); a seat's stays its tenant's.
    assert built["tenant_id"] == envelope and built["target_worker_id"] == "platform"
    assert built["data"].tenant_id == "acme" and built["data"].timeout_seconds == 120
    assert built["data"].requested_by == "wake_on_demand"
    assert built["timeout_seconds"] == 150 and built["conversation_id"].startswith("tenant-wake-")


def test_the_wake_is_built_outside_the_failed_commands_identity_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real factory, built outside the failed command's identity context and put back after (dev-ec2, 2026-09-22)."""
    from motet.core.workers.invoker_context import IdentityContext, get_current_identity_context, set_current_identity_context

    acme = IdentityContext(tenant_id="acme", project_id="m1", principal_id="user-1")
    set_current_identity_context(acme)
    seen: List[Any] = []
    try:
        tw.wake_tenant("acme", dispatch=lambda cmd, target: seen.append(cmd) or {"ok": True}, seat=tw.SeatWake("core"))
        assert get_current_identity_context() == acme  # put back for the retry
    finally:
        from motet.core.workers.invoker_context import clear_current_identity_context

        clear_current_identity_context()
    (cmd,) = seen
    assert cmd.distributed_context.tenant_id == "platform" and cmd.data.tenant_id == "acme"
    assert cmd.get_command_type() == "core.ensure_tenant_seat"


class _Executor:
    """First dispatch fails on routing; after a wake the tenant has a seat."""

    def __init__(self, outcomes: List[Dict[str, Any]]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def execute_command(self, **_kw: Any) -> Dict[str, Any]:
        self.calls += 1
        return self.outcomes.pop(0)


def _invoker(monkeypatch: pytest.MonkeyPatch, executor: _Executor) -> Any:
    from motet.core.workers.command_invoker import DistributedInvokerNode

    node = DistributedInvokerNode.__new__(DistributedInvokerNode)
    node.command_executor = executor
    from collections import defaultdict

    node.local_stats = defaultdict(int)
    node._execution_stack = set()
    node._add_to_history = lambda _c: None
    return node


def _command(tenant_id: str = "acme") -> Any:
    return SimpleNamespace(
        command_id="cmd-1",
        distributed_context=SimpleNamespace(tenant_id=tenant_id, project_id="m", principal_id="p"),
        get_command_type=lambda: "core.agent_turn",
        status=None,
    )


def test_the_invoker_wakes_once_and_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _Executor([{"status": "failed", "error": ROUTING}, {"status": "completed", "result": "answer"}])
    node = _invoker(monkeypatch, executor)
    woken: List[str] = []
    monkeypatch.setattr(tw, "wake_tenant", lambda tid, dispatch, seat: woken.append((tid, seat)))
    monkeypatch.setattr("motet.core.workers.command_invoker._require_tenant_for_dispatch", lambda _c: None)
    assert node.execute_command(_command()) == "answer"
    assert woken == [("acme", tw.SeatWake("core"))] and executor.calls == 2


def test_the_invoker_does_not_wake_twice_and_surfaces_the_original_error(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _Executor([{"status": "failed", "error": ROUTING}, {"status": "failed", "error": ROUTING}, {"status": "completed"}])
    node = _invoker(monkeypatch, executor)
    woken: List[str] = []
    monkeypatch.setattr(tw, "wake_tenant", lambda tid, dispatch, seat: woken.append((tid, seat)))
    monkeypatch.setattr("motet.core.workers.command_invoker._require_tenant_for_dispatch", lambda _c: None)
    with pytest.raises(RuntimeError, match="No workers passed filtering"):
        node.execute_command(_command())
    assert woken == [("acme", tw.SeatWake("core"))] and executor.calls == 2


def test_a_failed_wake_answers_with_the_wakes_own_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """G35: the caller saw the routing error (or a timeout) while the wake had failed for a reason of its own."""
    from motet.core.commands.public_errors import CommandDispatchError

    executor = _Executor([{"status": "failed", "error": ROUTING}, {"status": "completed"}])
    node = _invoker(monkeypatch, executor)

    def _boom(tid: str, dispatch: Any, seat: Any) -> None:
        raise RuntimeError("lifecycle worker down")

    monkeypatch.setattr(tw, "wake_tenant", _boom)
    monkeypatch.setattr("motet.core.workers.command_invoker._require_tenant_for_dispatch", lambda _c: None)
    with pytest.raises(CommandDispatchError, match="waking tenant 'acme' failed: lifecycle worker down") as info:
        node.execute_command(_command())
    assert info.value.code == "tenant_wake_failed"
    assert executor.calls == 1


def test_an_ensure_that_answers_an_error_fails_the_wake_with_that_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ensure's transport completed but its envelope is an error: no seat came up, so the wake failed."""
    from motet.core.commands.public_errors import CommandDispatchError

    answered = {"status": "completed", "result": {
        "status": "error", "data": None,
        "error": {"type": "RuntimeError", "message": "No reference container for seat role 'worker'."}}}
    with pytest.raises(tw.WakeFailedError) as raised:
        tw.wake_tenant("acme", dispatch=lambda cmd, target: answered, seat=tw.SeatWake("core"))
    assert raised.value.detail == "core.ensure_tenant_seat failed: No reference container for seat role 'worker'."
    assert raised.value.error_type == "RuntimeError"
    # A successful ensure is returned as it came.
    ok = {"status": "completed", "result": {"status": "success", "data": {"worker_id": "core_acme_1"}}}
    assert tw.wake_tenant("acme", dispatch=lambda cmd, target: ok, seat=tw.SeatWake("core")) is ok

    # Through the invoker: the caller gets tenant_wake_failed with the ensure's error, and no second dispatch.
    executor = _Executor([{"status": "failed", "error": ROUTING}, {"status": "completed"}])
    node = _invoker(monkeypatch, executor)
    monkeypatch.setattr(tw, "wake_command", lambda tid, seat: SimpleNamespace(
        get_command_type=lambda: "core.ensure_tenant_seat"))
    monkeypatch.setattr("motet.core.workers.command_invoker._require_tenant_for_dispatch", lambda _c: None)
    real_wake = tw.wake_tenant
    monkeypatch.setattr(tw, "wake_tenant", lambda tid, dispatch, seat: real_wake(
        tid, dispatch=lambda cmd, target: answered, seat=seat))
    with pytest.raises(CommandDispatchError, match="waking tenant 'acme' failed: core.ensure_tenant_seat failed: "
                                                   "No reference container") as info:
        node.execute_command(_command())
    assert info.value.code == "tenant_wake_failed" and info.value.error_type == "RuntimeError"
    assert executor.calls == 1


def test_platform_and_pinned_dispatches_never_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.workers.command_invoker._require_tenant_for_dispatch", lambda _c: None)
    for cmd, target in ((_command("platform"), None), (_command("acme"), "core_pinned")):
        executor = _Executor([{"status": "failed", "error": ROUTING}, {"status": "completed"}])
        node = _invoker(monkeypatch, executor)
        monkeypatch.setattr(tw, "wake_tenant", lambda *_a, **_k: pytest.fail("must not wake"))
        with pytest.raises(RuntimeError):
            node.execute_command(cmd, target_worker_id=target)
        assert executor.calls == 1


def test_the_wake_dispatch_retries_while_the_lifecycle_worker_is_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    """dev-ec2 2026-09-22: a wake 0.1 s after the release died on the lifecycle worker's own ReadinessFilter."""
    monkeypatch.setattr(tw, "WAKE_DISPATCH_RETRY_SECONDS", 0.0)
    outcomes = [RuntimeError("Command execution failed: No workers passed filtering (killer: ReadinessFilter)")] * 2 + [{"ok": True}]

    def _dispatch(cmd: Any, target: str) -> Any:
        o = outcomes.pop(0)
        if isinstance(o, Exception):
            raise o
        return o

    assert tw.wake_tenant("acme", dispatch=_dispatch, seat=tw.SeatWake("core")) == {"ok": True}
    # A tenant-filter refusal on the wake itself is not "busy": it surfaces at once.
    outcomes[:] = [RuntimeError("Command execution failed: No workers passed filtering (killer: TenantDomainFilter)")]
    with pytest.raises(RuntimeError, match="TenantDomainFilter"):
        tw.wake_tenant("acme", dispatch=_dispatch, seat=tw.SeatWake("core"))
    # And busy forever gives up after the attempts.
    outcomes[:] = [RuntimeError("No workers passed filtering (killer: ReadinessFilter)")] * tw.WAKE_DISPATCH_ATTEMPTS
    with pytest.raises(RuntimeError, match="ReadinessFilter"):
        tw.wake_tenant("acme", dispatch=_dispatch, seat=tw.SeatWake("core"))


def test_a_wake_looks_the_bundle_up_in_the_commands_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform dispatches for every tenant: its own catalog serves none of their bundles."""
    from motet.core.bundles import bundle_names

    monkeypatch.setattr(bundle_names, "_read",
                        lambda tenant_id: {"hosted-demo.format_table": "hosted-demo"} if tenant_id == "acme" else {})
    bundle_names.invalidate()
    command = SimpleNamespace(get_command_type=lambda: "hosted-demo.format_table", data=None,
                              distributed_context=SimpleNamespace(tenant_id="acme"))

    assert tw.seat_to_wake(command) == tw.SeatWake("bundle", "hosted-demo")


def test_a_bundle_command_wakes_its_bundle_seat(monkeypatch: pytest.MonkeyPatch) -> None:
    def _command(command_type: str, data: Any = None) -> SimpleNamespace:
        return SimpleNamespace(get_command_type=lambda: command_type, data=data,
                               distributed_context=SimpleNamespace(tenant_id="acme"))

    bundle = tw.SeatWake("bundle", "sales")
    assert tw.seat_to_wake(_command("core.tool_execution", {"tool_name": "sales.lookup"})) == bundle
    assert tw.seat_to_wake(_command("sales.forecast")) == bundle
    assert tw.seat_to_wake(_command("core.event_handler_invoke", {"bundle_id": "sales"})) == bundle
    assert tw.seat_to_wake(_command("core.agent_turn")) == tw.SeatWake("core")
    assert tw.seat_to_wake(_command("core.tool_execution", {"tool_name": "sales.skill.run"})) == tw.SeatWake("core")
    assert tw.seat_to_wake(_command("core.tool_execution", {"tool_name": "mcp.github.list"})) == tw.SeatWake("core")
    assert bundle.key() == "bundle:sales" and tw.SeatWake("core").key() == "core"
    # Media work wakes the media seat, a device tool the device broker; platform and runtime work wakes nothing.
    assert tw.seat_to_wake(_command("core.derive_video_visuals")) == tw.SeatWake("media")
    assert tw.seat_to_wake(_command("core.tool_execution", {"tool_name": "core.device_file_read"})) == tw.SeatWake("device_broker")
    assert tw.seat_to_wake(_command("core.schedule")) is None
    assert tw.seat_to_wake(_command("core.gather")) is None

    dispatched: List[Any] = []
    tw.wake_tenant("acme", dispatch=lambda cmd, target: dispatched.append((cmd, target)) or {"ok": True},
                   seat=bundle)
    cmd, target = dispatched[0]
    assert cmd.get_command_type() == "core.ensure_bundle_seat" and target == "platform"
    assert cmd.data.bundle_id == "sales" and cmd.data.tenant_id == "acme"



def test_request_wake_sends_the_same_ensure_without_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    built: Dict[str, Any] = {}

    def _factory(**kwargs: Any) -> Any:
        built.update(kwargs)
        return SimpleNamespace(command_id="ensure-1", **kwargs)

    monkeypatch.setattr("motet.core.commands.builtin.tenancy.ensure_bundle_seat", _factory)
    sent: List[Any] = []
    command_id = tw.request_wake("Acme", send=lambda cmd, target: sent.append(target) or "platform",
                                 seat=tw.SeatWake("bundle", "shop"))
    assert command_id == "ensure-1" and sent == ["platform"]
    assert built["tenant_id"] == "platform" and built["data"].tenant_id == "acme" and built["data"].bundle_id == "shop"
    assert built["data"].requested_by == "wake_on_demand"


def _sending_node(*decisions: Any) -> Any:
    from motet.core.workers.command_invoker import DistributedInvokerNode

    answers = iter(decisions)
    node = DistributedInvokerNode.__new__(DistributedInvokerNode)
    node.command_executor = SimpleNamespace(worker_router=SimpleNamespace(route_command=lambda c, t, s: next(answers)))
    return node


_NO_ROUTE = SimpleNamespace(selected_worker=None, error="No workers passed filtering (killer: ComponentFilter)")
_ROUTED = SimpleNamespace(selected_worker={"worker_id": "bundle_1"}, error=None)


def _sendable() -> Any:
    return SimpleNamespace(command_id="cmd-1", get_command_type=lambda: "core.event_handler_invoke",
                           serialize_for_transport=lambda target_worker_id=None: f"payload-for-{target_worker_id}")


def test_send_routes_and_enqueues_without_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    enqueued: List[Any] = []
    monkeypatch.setattr("motet.core.workers.taskiq_app.enqueue_process_command",
                        lambda data, *, queue_name, task_id=None: enqueued.append((data, queue_name)) or "t1")
    node = _sending_node(_ROUTED)
    assert node.send(_sendable()) == "bundle_1"
    assert enqueued == [("payload-for-bundle_1", "worker.bundle_1")]


def test_send_with_no_worker_raises_the_routers_reason_and_never_wakes(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode

    monkeypatch.setattr("motet.core.workers.taskiq_app.enqueue_process_command",
                        lambda *a, **k: pytest.fail("enqueued with no worker"))
    node = _sending_node(_NO_ROUTE)
    node._wake_tenant_for = lambda *a: pytest.fail("send never wakes")
    with pytest.raises(CommandDispatchError) as raised:
        node.send(_sendable())
    assert raised.value.code == DispatchErrorCode.NO_WORKER_ROUTE.value
    assert tw.is_routing_failure(raised.value.detail)


def test_route_waking_wakes_once_and_routes_again() -> None:
    """The suspend path's routing: a parked seat is woken as a parked dispatch wakes it."""
    node = _sending_node(_NO_ROUTE, _ROUTED)
    wakes: List[Any] = []
    node._wake_tenant_for = lambda cmd, target, error: wakes.append(error) or True
    assert node.route_waking(_sendable()) == "bundle_1"
    assert wakes == ["No workers passed filtering (killer: ComponentFilter)"]


def test_route_waking_without_a_wake_is_no_worker_route() -> None:
    from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode

    node = _sending_node(_NO_ROUTE)
    node._wake_tenant_for = lambda *a: False
    with pytest.raises(CommandDispatchError) as raised:
        node.route_waking(_sendable())
    assert raised.value.code == DispatchErrorCode.NO_WORKER_ROUTE.value


def test_route_waking_still_unroutable_after_the_wake_is_tenant_waking() -> None:
    from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode

    node = _sending_node(_NO_ROUTE, _NO_ROUTE)
    node._wake_tenant_for = lambda *a: True
    with pytest.raises(CommandDispatchError) as raised:
        node.route_waking(_sendable())
    assert raised.value.code == DispatchErrorCode.TENANT_WAKING.value


def test_route_waking_surfaces_the_wakes_own_failure() -> None:
    from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode

    failed = CommandDispatchError("waking tenant 'acme' failed: no capacity", code=DispatchErrorCode.TENANT_WAKE_FAILED.value)
    node = _sending_node(_NO_ROUTE)

    def wake(*a: Any) -> bool:
        raise failed

    node._wake_tenant_for = wake
    with pytest.raises(CommandDispatchError) as raised:
        node.route_waking(_sendable())
    assert raised.value is failed


def test_a_roster_that_cannot_be_read_is_a_communication_error_and_never_wakes() -> None:
    """An outage while routing is not 'no worker': no wake is asked for it."""
    from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode
    from motet.core.workers.command_invoker import DistributedInvokerNode

    def down(*_a: Any) -> Any:
        raise ConnectionError("valkey unreachable")

    node = DistributedInvokerNode.__new__(DistributedInvokerNode)
    node.command_executor = SimpleNamespace(worker_router=SimpleNamespace(route_command=down))
    node._wake_tenant_for = lambda *a: pytest.fail("an outage never wakes")
    with pytest.raises(CommandDispatchError) as raised:
        node.route_waking(_sendable())
    assert raised.value.code == DispatchErrorCode.COMMUNICATION_ERROR.value


def test_the_router_raises_when_the_roster_cannot_be_read() -> None:
    from motet.core.workers.routing.worker_router import WorkerRouter

    class _Readiness:
        def routing_workers(self, tenant_id: Any) -> Any:
            raise ConnectionError("valkey unreachable")

    router = WorkerRouter.__new__(WorkerRouter)
    router.readiness_service = _Readiness()
    with pytest.raises(ConnectionError):
        router._get_all_workers(tenant_id="acme")


@pytest.fixture(autouse=True)
def _installed_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """The installed catalog these tests route by: which bundle serves each name."""
    from tests.fixtures.bundle_names import serve_names

    serve_names(monkeypatch, {'sales.lookup': 'sales', 'sales.forecast': 'sales'})
