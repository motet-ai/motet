"""
Motet - Local waits tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    The rule that decides whether a sequential wait runs in the caller's
    slice (every reason it keeps the queue, and the one case it does not),
    ``motet.do`` taking that path with no invoker call, and what the
    in-slice runner leaves behind for a command that completes and one that
    raises: the audit row, the command metadata, the lifecycle events, the
    sealed outcome, the restored parent command id, and the error envelope
    the caller reads.

Dependencies:
    - motet.core.commands.local_waits: the rule
    - motet.core.workers.command_tasks: ``run_command_in_slice``
    - motet.core.commands.context.composition: ``MotetContext._call``

Usage:
    pytest tests/unit/core/commands/test_local_waits.py -q
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List
from unittest.mock import MagicMock

import pytest

from motet.core.commands import local_waits
from motet.core.workers import command_tasks

pytestmark = pytest.mark.unit

WORKER = {"worker_id": "core_w1", "stack": SimpleNamespace()}
CACHED = {"worker_id": "core_w1", "serves": ["core", "mcp"], "implements": ["core", "mcp"]}


def _command(command_type: str = "core.current_time", *, tenant: str = "acme", pin: str = "", resumable: bool = False,
             data: Any = None) -> Any:
    ctx = SimpleNamespace(tenant_id=tenant, project_id="default", principal_id="user:ada", task_id="task-1",
                          conversation_id="conv-1", parent_command_id="parent-1", target_worker_id=pin,
                          user_grant=None, metadata={}, timeout_seconds=30, created_at="2026-10-20")
    cmd = SimpleNamespace(command_id="child-1", distributed_context=ctx, data=data,
                          get_command_type=lambda: command_type, _get_resumable=lambda: resumable)
    return cmd


@pytest.fixture()
def worker(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("motet.core.workers.tasks.get_usable_cached_worker_context", lambda pid=None: dict(CACHED))
    monkeypatch.setattr("motet.core.workers.worker_assignment.assigned_product_tenant_id", lambda: "acme")
    monkeypatch.setattr("motet.core.workers.components.component_of",
                        lambda command_type, data=None, tenant_id=None: {"core.media_x": "core.media", "core.platform_x": "platform"}.get(command_type, "core"))
    monkeypatch.setattr("motet.core.bundles.hosting.bundle_of_call",
                        lambda command_type, data, tenant_id=None: "demo" if command_type.startswith("demo.") else None)


def test_a_core_command_this_worker_serves_runs_in_the_slice(worker) -> None:
    assert local_waits.why_not_in_this_slice(_command(), worker_context=WORKER) == ""
    assert local_waits.runs_in_this_slice(_command(), worker_context=WORKER)


@pytest.mark.parametrize("command, context, reason", [
    (_command(), None, "not a worker slice"),
    (_command(), {"stack": None}, "not a worker slice"),
    (_command(pin="core_w9"), WORKER, "pinned"),
    (_command(resumable=True), WORKER, "resumable"),
    (_command("demo.report"), WORKER, "bundle"),
    (_command("core.media_x"), WORKER, "core.media component is not served"),
    (_command("core.platform_x"), WORKER, "platform component is not served"),
    (_command(tenant="globex"), WORKER, "not this worker's"),
])
def test_every_reason_a_wait_keeps_the_queue(worker, command, context, reason) -> None:
    assert reason in local_waits.why_not_in_this_slice(command, worker_context=context)


def test_a_process_that_serves_nothing_keeps_the_queue(monkeypatch) -> None:
    monkeypatch.setattr("motet.core.workers.tasks.get_usable_cached_worker_context", lambda pid=None: None)
    assert "serves nothing" in local_waits.why_not_in_this_slice(_command(), worker_context=WORKER)


def test_nesting_is_bounded(worker) -> None:
    tokens = [local_waits.enter_inline() for _ in range(local_waits.MAX_DEPTH)]
    try:
        assert "inlined waits deep" in local_waits.why_not_in_this_slice(_command(), worker_context=WORKER)
    finally:
        for token in reversed(tokens):
            local_waits.leave_inline(token)
    assert local_waits.inline_depth() == 0 and local_waits.runs_in_this_slice(_command(), worker_context=WORKER)


def test_do_takes_the_slice_path_and_never_reaches_the_invoker(monkeypatch) -> None:
    from motet.core.commands.context.composition import MotetCompositionMixin as _Composition

    child = _command()
    parent = SimpleNamespace(_worker_context=dict(WORKER), _build_child_command=lambda *a, **k: child,
                             _transport_payload=lambda env: _Composition._transport_payload(parent, env))
    monkeypatch.setattr(local_waits, "runs_in_this_slice", lambda cmd, worker_context: True)
    monkeypatch.setattr("motet.core.commands.local_waits.runs_in_this_slice", lambda cmd, worker_context: True)
    ran: List[Any] = []
    monkeypatch.setattr(command_tasks, "run_command_in_slice",
                        lambda cmd, worker_context: ran.append((cmd, worker_context)) or
                        {"status": "completed", "result": {"status": "success", "data": {"now": 1}}})
    invoker = MagicMock()
    monkeypatch.setattr("motet.core.workers.invoker_context.get_distributed_invoker", lambda: invoker)
    payload = _Composition._call(parent, object(), data={})  # type: ignore[arg-type]
    assert payload == {"status": "success", "data": {"now": 1}}
    assert ran and ran[0][0] is child and ran[0][1]["worker_id"] == "core_w1"
    invoker.execute_command.assert_not_called()


@pytest.fixture()
def parent_command_id():
    """The slice runs under a parent command id, cleared again when the test ends."""
    from motet.core.workers import invoker_context

    token = invoker_context._current_command_id.set("parent-1")
    try:
        yield "parent-1"
    finally:
        invoker_context._current_command_id.reset(token)


def _runner_doubles(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    seen: Dict[str, Any] = {"meta": [], "events": [], "outcomes": [], "audit": []}
    manager = SimpleNamespace(
        store_command_metadata=lambda **kw: seen["meta"].append(("store", kw)),
        update_command_metadata=lambda **kw: seen["meta"].append(("update", kw)),
    )
    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager", lambda: manager)
    monkeypatch.setattr(command_tasks, "_event_bus_for_worker",
                        lambda worker_id: SimpleNamespace(publish=lambda event: seen["events"].append(event["kind"])))
    monkeypatch.setattr(command_tasks, "persist_command_wait_outcome",
                        lambda command, envelope, *, waiter_id: seen["outcomes"].append((envelope, waiter_id)))
    monkeypatch.setattr(command_tasks, "_write_task_end", lambda *a, **k: None)
    monkeypatch.setattr(command_tasks, "_maybe_resume_continuation_parent", lambda command: None)
    monkeypatch.setattr(command_tasks, "_component_refusal", lambda command: "")
    monkeypatch.setattr("motet.core.security.user_grant_check.check_command_grant", lambda command: "")
    monkeypatch.setattr(command_tasks, "dispatch_cancel_gate_result", lambda command, **kw: None)
    monkeypatch.setattr(command_tasks, "current_transport_task_id", lambda: "transport-1")

    class _Audit:
        def __init__(self, envelope: Dict[str, Any], worker_id: str) -> None:
            self.envelope, self.worker_id = envelope, worker_id

        @classmethod
        def from_command(cls, command: Any, *, worker_id: str = "") -> "_Audit":
            return cls({"command_id": command.command_id}, worker_id)

        def started(self) -> None:
            seen["audit"].append("started")

        def note_user_grant(self, grant: Any) -> None:
            pass

        @contextmanager
        def active(self) -> Iterator["_Audit"]:
            seen["audit"].append("active")
            yield self

        def finished(self, outcome: Any) -> None:
            seen["audit"].append(("finished", (outcome or {}).get("status"), self.worker_id))

    monkeypatch.setattr("motet.core.audit.events.CommandAuditRecorder", _Audit)
    return seen


def test_the_runner_leaves_what_a_dequeued_command_leaves(monkeypatch, parent_command_id) -> None:
    from motet.core.workers import invoker_context

    seen = _runner_doubles(monkeypatch)
    cmd = _command()
    cmd.execute = lambda worker_context: {"status": "success", "data": {"now": 1}, "seen_stack": worker_context["worker_id"]}

    envelope = command_tasks.run_command_in_slice(cmd, worker_context=dict(WORKER))

    assert envelope["status"] == "completed" and envelope["in_slice"] is True
    assert envelope["result"]["seen_stack"] == "core_w1" and envelope["worker_id"] == "core_w1"
    assert envelope["command_id"] == "child-1" and envelope["task_id"] == "transport-1"
    assert [m[0] for m in seen["meta"]] == ["store", "update"]
    assert seen["meta"][0][1]["status"] == "executing" and seen["meta"][1][1]["status"] == "completed"
    assert seen["events"] == ["core.current_time_started", "core.current_time_completed"]
    assert seen["outcomes"] == [(envelope, None)]
    assert seen["audit"] == ["started", "active", ("finished", "completed", "core_w1")]
    assert invoker_context.get_current_command_id() == "parent-1"  # the parent's id is back
    assert local_waits.inline_depth() == 0


def test_a_body_that_raises_is_answered_as_an_error_envelope(monkeypatch, parent_command_id) -> None:
    from motet.core.workers import invoker_context

    seen = _runner_doubles(monkeypatch)
    cmd = _command()

    def _boom(worker_context: Any) -> Any:
        raise RuntimeError("tool exploded")

    cmd.execute = _boom

    envelope = command_tasks.run_command_in_slice(cmd, worker_context=dict(WORKER))

    assert envelope["status"] == "error" and envelope["error"] == "tool exploded" and envelope["error_type"] == "RuntimeError"
    assert seen["meta"][1][1]["status"] == "failed"
    assert seen["events"] == ["core.current_time_started", "core.current_time_failed"]
    assert seen["outcomes"][0][0] is envelope and seen["outcomes"][0][1] is None
    assert seen["audit"][-1] == ("finished", "error", "core_w1")
    assert invoker_context.get_current_command_id() == "parent-1"


def test_a_component_this_worker_does_not_implement_is_refused_before_the_body(monkeypatch) -> None:
    seen = _runner_doubles(monkeypatch)
    monkeypatch.setattr(command_tasks, "_component_refusal", lambda command: "core.media_x is the core.media component")
    cmd = _command("core.media_x")
    cmd.execute = lambda worker_context: pytest.fail("the body must not run")

    envelope = command_tasks.run_command_in_slice(cmd, worker_context=dict(WORKER))

    assert envelope["status"] == "error" and envelope["error_type"] == command_tasks.REFUSED_COMPONENT
    assert seen["meta"] == [] and seen["outcomes"][0][0] is envelope
