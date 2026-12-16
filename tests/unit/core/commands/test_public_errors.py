"""
Motet - Public error contract tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    The errors a client sees carry a code, a user-safe message and a retry
    hint; internal routing and breaker text never reaches them. Covers the
    classifier, the envelope reader, the per-tenant dispatch breaker and the
    invoker's tenant-waking code.

Dependencies:
    - motet.core.commands.public_errors: classification and bodies
    - motet.core.workers.command_executor: TenantCircuitBreakers, CommandExecutor
    - motet.core.workers.command_invoker: DistributedInvokerNode

Usage:
    pytest tests/unit/core/commands/test_public_errors.py -q

Notes:
    - Executor and invoker run with fake routers and communicators; nothing
      touches Redis.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.commands.public_errors import (
    CommandDispatchError,
    DispatchErrorCode,
    PublicErrorCode,
    command_failed_error,
    envelope_error,
    is_cancellation,
    public_error_for,
)
from motet.core.workers.command_executor import CIRCUIT_OPEN_MESSAGE, CommandExecutor, TenantCircuitBreakers

INTERNAL = (
    "ComponentFilter",
    "Circuit breaker",
    "TenantDomainFilter",
    "Command execution failed",
)


@pytest.mark.parametrize(
    ("raw", "code", "status", "retryable"),
    [
        ("Command execution failed: No workers passed filtering (killer: ComponentFilter)",
         PublicErrorCode.NO_WORKER_AVAILABLE, 503, True),
        ("Command execution failed: Circuit breaker is open - system is recovering from failures",
         PublicErrorCode.SERVICE_RECOVERING, 503, True),
        ("Command timed out after 210s", PublicErrorCode.TIMEOUT, 504, True),
        ("Command execution failed: Task cancelled (wait)", PublicErrorCode.CANCELLED, 409, False),
        ("RuntimeError: Unknown agent: audit-b.nope", PublicErrorCode.AGENT_NOT_FOUND, 404, False),
        ("Conversation access denied", PublicErrorCode.ACCESS_DENIED, 403, False),
        ("Conversation not found", PublicErrorCode.CONVERSATION_NOT_FOUND, 404, False),
        ("Tenant 'acme' is disabled; dispatch of core.agent_turn refused", PublicErrorCode.TENANT_DISABLED, 403, False),
        ("Command execution failed: AgentNotOnSurfaceError: Agent acme.reviewer is not allowed on surface demo_chat.",
         PublicErrorCode.INVALID_REQUEST, 400, False),
        ("Command execution failed: SurfaceNotFoundError: Surface not found: cursor.cursor_ide",
         PublicErrorCode.INVALID_REQUEST, 400, False),
        ("KeyError: 'x' in some provider adapter", PublicErrorCode.TURN_FAILED, 500, False),
    ],
)
def test_text_is_classified_into_a_user_safe_error(raw: str, code: PublicErrorCode, status: int, retryable: bool) -> None:
    err = public_error_for(RuntimeError(raw), default=PublicErrorCode.TURN_FAILED)
    assert err.code is code
    assert err.http_status == status
    assert err.retryable is retryable
    for fragment in INTERNAL:
        assert fragment not in err.message
    if code is not PublicErrorCode.AGENT_NOT_FOUND:
        assert "KeyError" not in err.message


def test_a_surface_refusal_keeps_the_catalogs_message() -> None:
    refused = public_error_for(RuntimeError(
        "Command execution failed: AgentNotOnSurfaceError: Agent acme.reviewer is not allowed on surface demo_chat."
    ))
    assert refused.message == "Agent acme.reviewer is not allowed on surface demo_chat."
    gone = public_error_for("SurfaceNotFoundError: Surface not found: cursor.cursor_ide")
    assert gone.message == "Surface not found: cursor.cursor_ide"


def test_a_refused_prefilled_tool_call_keeps_its_reason() -> None:
    """The caller named the tool call, so the reason it was refused is theirs: invalid_request, not turn_failed."""
    from motet.core.commands.public_errors import PREFILLED_REFUSED_PREFIX
    from motet.core.orchestration.stream_entries import entry_event, public_error_from_event

    reason = "Tool 'core.no_such_tool' not found. Use tools_search to find a tool."
    refused = public_error_for(f"{PREFILLED_REFUSED_PREFIX}{reason}", default=PublicErrorCode.TURN_FAILED)
    assert refused.code is PublicErrorCode.INVALID_REQUEST and refused.http_status == 400
    assert refused.message == f"Prefilled tool call rejected: {reason}" and refused.retryable is False

    # As the agent loop reports it on the turn's stream, and as the route that does not stream reads that frame.
    frame = entry_event("agentic_loop_error", {"phase": "prefilled_tool_call", "error": f"{PREFILLED_REFUSED_PREFIX}{reason}"},
                        {}, task_id="t-1")
    assert (frame["event"], frame["code"], frame["error"]) == ("error", "invalid_request", refused.message)
    assert public_error_from_event(frame).code is PublicErrorCode.INVALID_REQUEST

    # Any other failure of the loop stays generic.
    other = entry_event("agentic_loop_error", {"phase": "llm_inference", "error": "KeyError: 'x'"}, {}, task_id="t-1")
    assert other["code"] == "turn_failed" and "KeyError" not in other["error"]


def test_a_command_type_the_worker_lacks_is_command_not_found() -> None:
    coded = CommandDispatchError("ValueError: Unknown command type: notes.add", code="command_failed",
                                 error_type="ValueError")
    for failure in (coded, RuntimeError("Unknown command type: notes.add. Available types: ")):
        err = public_error_for(failure)
        assert err.code is PublicErrorCode.COMMAND_NOT_FOUND
        assert err.http_status == 404
        assert "Available types" not in err.message


def test_unknown_agent_names_the_agent_the_caller_sent() -> None:
    err = public_error_for("Unknown agent: audit-b.nope")
    assert err.message == "Agent 'audit-b.nope' was not found."


@pytest.mark.parametrize(
    ("code", "public"),
    [
        (DispatchErrorCode.TENANT_WAKING, PublicErrorCode.TENANT_WAKING),
        (DispatchErrorCode.NO_WORKER_ROUTE, PublicErrorCode.NO_WORKER_AVAILABLE),
        (DispatchErrorCode.CIRCUIT_OPEN, PublicErrorCode.SERVICE_RECOVERING),
        (DispatchErrorCode.COMMAND_TIMEOUT, PublicErrorCode.TIMEOUT),
        (DispatchErrorCode.TASK_CANCELLED, PublicErrorCode.CANCELLED),
        (DispatchErrorCode.COMMUNICATION_ERROR, PublicErrorCode.NO_WORKER_AVAILABLE),
    ],
)
def test_dispatch_codes_map_to_public_codes(code: DispatchErrorCode, public: PublicErrorCode) -> None:
    exc = CommandDispatchError("internal reason", code=code.value)
    assert str(exc) == "Command execution failed: internal reason"
    assert public_error_for(exc).code is public


def test_tenant_waking_tells_the_client_to_retry_soon() -> None:
    err = public_error_for(CommandDispatchError("No workers passed filtering", code="tenant_waking"))
    assert err.retryable is True
    assert err.retry_after_seconds == 10
    assert err.http_headers() == {"Retry-After": "10"}
    assert err.http_body() == {
        "detail": err.message,
        "code": "tenant_waking",
        "retryable": True,
        "retry_after_seconds": 10,
    }
    body = err.sse_body()
    assert body["error"] == err.message
    assert "message" not in body and "detail" not in body
    assert body["code"] == "tenant_waking"


def test_a_command_failure_keeps_the_commands_type_and_message() -> None:
    exc = CommandDispatchError("ValueError: Note body cannot be empty", code="command_failed", error_type="ValueError")
    err = public_error_for(exc)
    assert err.code is PublicErrorCode.COMMAND_FAILED
    assert err.message == "ValueError: Note body cannot be empty"
    assert err.error_type == "ValueError"
    assert err.http_status == 422
    assert command_failed_error("RuntimeError", "boom").http_status == 500


def test_envelope_error_reads_the_envelope_and_the_wait_outcome_wrapper() -> None:
    envelope = {"status": "error", "error": {"type": "RuntimeError", "message": "Unknown agent: x.y"}}
    assert envelope_error(envelope) == ("RuntimeError", "Unknown agent: x.y")
    assert envelope_error({"status": "completed", "result": envelope}) == ("RuntimeError", "Unknown agent: x.y")
    assert envelope_error({"status": "completed", "result": {"status": "success", "data": {}}}) is None
    assert envelope_error({"status": "error", "error": "plain"}) == (None, "plain")


def test_cancellation_is_recognised_by_code_and_text() -> None:
    assert is_cancellation(CommandDispatchError("Task cancelled (wait)", code="task_cancelled"))
    assert is_cancellation(RuntimeError("Command execution failed: Task cancelled (wait)"))
    assert not is_cancellation(CommandDispatchError("x", code="no_worker_route"))


# --- Per-tenant dispatch breaker -------------------------------------------------


def test_one_tenants_failures_do_not_open_another_tenants_breaker() -> None:
    breakers = TenantCircuitBreakers(failure_threshold=3, recovery_timeout=60)
    for _ in range(3):
        breakers.record_failure("acme")
    assert breakers.allow("acme") is False
    assert breakers.allow("globex") is True


def test_an_open_breaker_lets_one_through_after_recovery_and_closes_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    import motet.core.workers.command_executor as ce

    now = [1000.0]
    monkeypatch.setattr(ce.time, "time", lambda: now[0])
    breakers = TenantCircuitBreakers(failure_threshold=2, recovery_timeout=15)
    breakers.record_failure("acme")
    breakers.record_failure("acme")
    assert breakers.allow("acme") is False
    now[0] += 16
    assert breakers.allow("acme") is True  # half-open
    breakers.record_success("acme")
    assert breakers.snapshot()["acme"]["state"] == "closed"


def test_a_half_open_failure_opens_the_breaker_again(monkeypatch: pytest.MonkeyPatch) -> None:
    import motet.core.workers.command_executor as ce

    now = [1000.0]
    monkeypatch.setattr(ce.time, "time", lambda: now[0])
    breakers = TenantCircuitBreakers(failure_threshold=2, recovery_timeout=15)
    breakers.record_failure("acme")
    breakers.record_failure("acme")
    now[0] += 16
    assert breakers.allow("acme") is True
    breakers.record_failure("acme")
    assert breakers.allow("acme") is False


class _Router:
    def __init__(self, worker: Any = "w1") -> None:
        self.worker = worker

    def route_command(self, command: Any, target: Any = None, strategy: Any = None) -> Any:
        if self.worker is None:
            return SimpleNamespace(selected_worker=None, error="No workers passed filtering (killer: ComponentFilter)")
        return SimpleNamespace(selected_worker={"worker_id": self.worker}, strategy_used="s", error=None,
                               selection_reason="test", decision_time_ms=0, available_workers=1,
                               filtered_workers=1)


class _Communicator:
    def __init__(self, result: Dict[str, Any]) -> None:
        self.result = result
        self.sent = 0

    def send_command(self, worker: Dict[str, Any], command: Any) -> Dict[str, Any]:
        self.sent += 1
        return dict(self.result)


def _command(tenant: str) -> Any:
    return SimpleNamespace(
        command_id=f"cmd-{tenant}", status=None, get_command_type=lambda: "core.agent_turn",
        distributed_context=SimpleNamespace(avoid_worker_ids=[], target_worker_id=None, tenant_id=tenant, priority=5,
                                            component="core"),
    )


def _executor(router: Any, communicator: Any) -> CommandExecutor:
    executor = CommandExecutor(router, communicator, enable_metrics=False)  # type: ignore[arg-type]
    executor._add_to_history = lambda *a, **k: None  # type: ignore[method-assign]
    executor.circuit_breakers = TenantCircuitBreakers(failure_threshold=2, recovery_timeout=60)
    return executor


def test_the_executor_refuses_only_the_failing_tenant() -> None:
    failing = _Communicator({"status": "error", "error": "Command timed out after 5s", "error_code": "command_timeout"})
    executor = _executor(_Router(), failing)
    for _ in range(2):
        assert executor.execute_command(_command("acme"))["error_code"] == "command_timeout"
    refused = executor.execute_command(_command("acme"))
    assert refused["error"] == CIRCUIT_OPEN_MESSAGE
    assert refused["error_code"] == DispatchErrorCode.CIRCUIT_OPEN.value
    assert failing.sent == 2

    executor.worker_communicator = _Communicator({"status": "completed", "result": {"status": "success"}})
    assert executor.execute_command(_command("globex"))["status"] == "completed"


def test_routing_refusals_and_command_errors_do_not_trip_the_breaker() -> None:
    executor = _executor(_Router(worker=None), _Communicator({}))
    for _ in range(5):
        result = executor.execute_command(_command("acme"))
        assert result["error_code"] == DispatchErrorCode.NO_WORKER_ROUTE.value
    assert executor.circuit_breakers.allow("acme") is True

    raised = _Communicator({"status": "error", "error": "Task failed: boom", "error_code": "command_failed",
                            "error_type": "ValueError"})
    executor = _executor(_Router(), raised)
    for _ in range(5):
        result = executor.execute_command(_command("acme"))
        assert result["error_code"] == "command_failed"
        assert result["error_type"] == "ValueError"
    assert executor.circuit_breakers.allow("acme") is True


# --- Invoker: tenant waking ------------------------------------------------------


class _Executor:
    def __init__(self, results: List[Dict[str, Any]]) -> None:
        self.results = list(results)

    def execute_command(self, **_: Any) -> Dict[str, Any]:
        return self.results.pop(0)


def _invoker(monkeypatch: pytest.MonkeyPatch, results: List[Dict[str, Any]], wakes: bool) -> Any:
    from motet.core.workers import command_invoker as ci

    monkeypatch.setattr(ci, "_require_tenant_for_dispatch", lambda c: None)
    monkeypatch.setattr(ci, "_refuse_disabled_tenant", lambda c, t: None)
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.ensure_root_grant", lambda c: None)
    node = ci.DistributedInvokerNode.__new__(ci.DistributedInvokerNode)
    node.command_executor = _Executor(results)
    node.local_stats = {k: 0 for k in ("total_commands", "distributed_commands", "routed_commands",
                                       "worker_to_worker_commands", "successful_commands", "failed_commands",
                                       "total_execution_time_ms")}
    node._execution_stack = set()
    node._add_to_history = lambda c: None
    node._wake_tenant_for = lambda *a: wakes
    return node


def _no_route() -> Dict[str, Any]:
    return {"status": "error", "error": "No workers passed filtering (killer: TenantDomainFilter)",
            "error_code": "no_worker_route"}


def test_a_wake_that_has_not_landed_yet_is_tenant_waking(monkeypatch: pytest.MonkeyPatch) -> None:
    node = _invoker(monkeypatch, [_no_route(), _no_route()], wakes=True)
    command = _command("acme")
    command.distributed_context.project_id = "default"
    command.distributed_context.principal_id = "p"
    with pytest.raises(CommandDispatchError) as info:
        node.execute_command(command)
    assert info.value.code == "tenant_waking"
    assert public_error_for(info.value).code is PublicErrorCode.TENANT_WAKING


def test_no_route_without_a_wake_is_no_worker_available(monkeypatch: pytest.MonkeyPatch) -> None:
    node = _invoker(monkeypatch, [_no_route()], wakes=False)
    command = _command("acme")
    command.distributed_context.project_id = "default"
    command.distributed_context.principal_id = "p"
    with pytest.raises(CommandDispatchError) as info:
        node.execute_command(command)
    assert info.value.code == "no_worker_route"
    assert isinstance(info.value, RuntimeError)


def test_a_cancel_reason_names_the_error_type_never_its_message() -> None:
    """The reason is stored and streamed in clear; a message can quote the command's input."""
    from motet.core.commands.public_errors import command_error_cancel_reason, command_error_from_cancel_reason

    reason = command_error_cancel_reason(ValueError("card 4111-1111-1111-1111 rejected"))

    assert reason == "command_error: ValueError" and "4111" not in reason
    assert command_error_from_cancel_reason(reason) == "ValueError"
    assert command_error_from_cancel_reason("user requested") is None
