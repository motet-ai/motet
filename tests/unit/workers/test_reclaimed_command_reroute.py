"""
Motet - Reclaimed Command Reroute Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-28

Description:
    A command whose worker left routing before delivering it comes back
    from the communicator as ``command_reclaimed``; the executor routes it
    again away from that worker and sends it, without keeping the avoid (a
    woken seat may return under the same id). A pinned command fails
    instead, and when no worker remains the routing error is returned so
    the invoker can wake the tenant.

Dependencies:
    - motet.core.workers.command_executor.CommandExecutor
    - stand-ins for the router (records each route's avoid list) and the
      communicator (scripted results)

Usage:
    pytest tests/unit/workers/test_reclaimed_command_reroute.py -q

Notes:
    - Circuit breaker and metrics are off: the tests are about the reroute.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

from motet.core.workers.command_executor import CommandExecutor
from motet.core.commands.public_errors import DispatchErrorCode

COMMAND_RECLAIMED = DispatchErrorCode.COMMAND_RECLAIMED.value


class _Router:
    def __init__(self, picks: List[Any]) -> None:
        self.picks = list(picks)
        self.avoids: List[List[str]] = []

    def route_command(self, command: Any, target: Any = None, strategy: Any = None) -> Any:
        self.avoids.append(list(command.distributed_context.avoid_worker_ids))
        pick = self.picks.pop(0)
        if pick is None:
            return SimpleNamespace(selected_worker=None, error="No workers passed filtering (killer: TenantDomainFilter)")
        return SimpleNamespace(selected_worker={"worker_id": pick}, strategy_used="least_loaded", error=None)


class _Communicator:
    def __init__(self, results: List[Dict[str, Any]]) -> None:
        self.results = list(results)
        self.sent: List[str] = []

    def send_command(self, worker: Dict[str, Any], command: Any) -> Dict[str, Any]:
        self.sent.append(worker["worker_id"])
        return self.results.pop(0)


def _reclaimed(worker: str) -> Dict[str, Any]:
    return {"status": "error", "error_code": COMMAND_RECLAIMED, "worker_id": worker, "error": "left routing"}


def _command(target: Any = None) -> Any:
    return SimpleNamespace(
        command_id="cmd-1", status=None, get_command_type=lambda: "core.tool_execution",
        distributed_context=SimpleNamespace(avoid_worker_ids=[], target_worker_id=target, tenant_id="acme"),
    )


def _executor(router: _Router, communicator: _Communicator) -> CommandExecutor:
    executor = CommandExecutor(router, communicator, enable_circuit_breaker=False, enable_metrics=False)  # type: ignore[arg-type]
    executor._add_to_history = lambda *a, **k: None  # type: ignore[method-assign]
    executor._create_success_result = lambda cmd, start, eid, result, decision: {"status": "completed", **result}  # type: ignore[method-assign]
    executor._create_error_result = lambda cmd, start, eid, error, **kw: {"status": "failed", "error": error, **kw}  # type: ignore[method-assign]
    return executor


def test_a_reclaimed_command_is_routed_again_away_from_the_worker_that_left() -> None:
    router = _Router(["bundle_parked", "core_w2"])
    communicator = _Communicator([_reclaimed("bundle_parked"), {"status": "completed", "result": "ok"}])
    command = _command()
    out = _executor(router, communicator).execute_command(command)
    assert out["status"] == "completed" and communicator.sent == ["bundle_parked", "core_w2"]
    assert router.avoids == [[], ["bundle_parked"]]
    assert command.distributed_context.avoid_worker_ids == []  # the avoid is not kept


def test_no_worker_left_returns_the_routing_error_for_the_invokers_wake() -> None:
    router = _Router(["bundle_parked", None])
    out = _executor(router, _Communicator([_reclaimed("bundle_parked")])).execute_command(_command())
    assert out["status"] == "failed" and "No workers passed filtering" in out["error"]


def test_a_pinned_command_is_not_rerouted() -> None:
    router = _Router(["core_blank"])
    communicator = _Communicator([_reclaimed("core_blank")])
    out = _executor(router, communicator).execute_command(_command(target="core_blank"), target_worker_id="core_blank")
    assert out["status"] == "failed" and "not rerouted" in out["error"] and communicator.sent == ["core_blank"]


def test_reroutes_are_bounded() -> None:
    router = _Router(["a", "b", "c", "d", "e"])
    communicator = _Communicator([_reclaimed(w) for w in "abcde"])
    out = _executor(router, communicator).execute_command(_command())
    assert out["status"] == "failed" and len(communicator.sent) == 4  # the send plus three reroutes
