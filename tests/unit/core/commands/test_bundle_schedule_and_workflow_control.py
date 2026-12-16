"""
Motet - Bundle control of schedules and workflow runs: tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    ``motet.schedules`` lists, gets, suspends, resumes, cancels and deletes
    as the caller (or its ``run_as`` service principal), every request
    carrying the running bundle as ``owner_bundle``; the runtime refuses a
    schedule request from bundle code that names another owner.
    ``motet.workflows.start`` dispatches a run with a cancel scope of its
    own and records who started it; ``status`` and ``cancel`` act only on
    the caller's own runs. ``status`` reports a finished run's result or
    error from the outcome the worker stored, and raises when that outcome
    does not open or cannot be read. ``LocalRuntime`` answers the same
    upcalls.

Dependencies:
    - motet.core.commands.context (MotetContext and its helpers)
    - motet.core.bundles.permissions.require_command
    - motet_sdk.local_runtime.LocalRuntime
    - tests.fixtures.sealed_command_store: real command outcomes over an in-memory store

Usage:
    pytest tests/unit/core/commands/test_bundle_schedule_and_workflow_control.py -q

Notes:
    - ``motet.do`` / ``motet.dispatch`` are mocked; the platform side is
      covered in test_schedule_platform_requests.py.
    - Run outcomes are real sealed envelopes in ``SealedCommandStore``, so
      ``status`` reads them by the key the worker writes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List
from unittest.mock import Mock

import pytest

from motet.core.bundles.permissions import BundlePermissionRefused, require_command
from motet.core.commands.decorator import MotetContext
from motet.core.commands.response_models import child_command_envelope
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import SealedCommandStore

pytestmark = pytest.mark.unit


@pytest.fixture
def as_bundle(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Code running as bundle ``sales`` (None: runtime code)."""
    state = {"bundle": "sales"}
    monkeypatch.setattr("motet.core.commands.context.state.running_bundle_id", lambda motet: state["bundle"])
    monkeypatch.setattr("motet.core.bundles.run_as.check_run_as", lambda bundle, run_as: None)
    return state


def _motet(principal: str = "acme-user") -> MotetContext:
    return MotetContext(worker_context={}, task_id="t1", conversation_id="conv-1", tenant_id="acme",
                        principal_id=principal, project_id="prod", redis=MemoryRedis())


def _outcomes(monkeypatch: pytest.MonkeyPatch) -> SealedCommandStore:
    """Command outcomes in a real sealed store the workflows helper reads."""
    store = SealedCommandStore()
    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
                        lambda: store.manager)
    return store


def _completed(command_id: str, *, data: Any = None, error: Any = None) -> dict:
    """The outcome the worker stores for a command it ran: its response under ``result``."""
    return {"status": "completed", "command_id": command_id, "command_type": "core.workflow_execution",
            "result": child_command_envelope(command_id=command_id, command_type="core.workflow_execution",
                                             data=data, error=error)}


def _started_run(motet: MotetContext, command_id: str) -> str:
    motet.dispatch = Mock(return_value=[command_id])
    return motet.workflows.start("daily_report", {"day": "today"})


def test_bundle_code_sends_schedule_requests_only_as_itself(as_bundle, monkeypatch) -> None:
    from motet_sdk import permissions as policy

    monkeypatch.setattr(policy, "command_refusal", lambda *a, **k: None)
    motet = _motet()
    require_command(motet, "core.schedule_change", {"schedule_id": "s1", "action": "cancel", "owner_bundle": "sales"})
    for data in ({"schedule_id": "s1", "action": "cancel", "owner_bundle": "crm"}, {"schedule_id": "s1"}):
        with pytest.raises(BundlePermissionRefused, match="use motet.schedules"):
            require_command(motet, "core.schedule_change", data)
    with pytest.raises(BundlePermissionRefused):
        require_command(motet, "core.schedule_list", {})
    as_bundle["bundle"] = None  # runtime code (the schedule tools, the API) is never stamped
    require_command(motet, "core.schedule_change", {"schedule_id": "s1"})


def test_the_schedules_helper_changes_and_reads_as_the_caller_or_its_service_principal(as_bundle) -> None:
    motet = _motet()
    motet.do = Mock(return_value={"schedule_id": "s1", "status": "success",
                                  "schedules": [{"schedule_id": "s1", "created_by_bundle": "sales"}]})
    for verb in ("suspend", "resume", "cancel", "delete"):
        getattr(motet.schedules, verb)("s1")
        (command,), kwargs = motet.do.call_args
        assert command.get_command_type() == "core.schedule_change" and kwargs["target_worker_id"] == "platform"
        assert (command.data.action, command.data.schedule_id, command.data.owner_bundle) == (verb, "s1", "sales")
        assert command.distributed_context.principal_id == "acme-user"
    motet.schedules.cancel("s1", run_as="sales")
    (command,), _ = motet.do.call_args
    assert command.distributed_context.principal_id == "sales"
    assert motet.schedules.get("s1") == {"schedule_id": "s1", "created_by_bundle": "sales"}
    (command,), _ = motet.do.call_args
    assert command.get_command_type() == "core.schedule_list" and command.data.schedule_id == "s1"
    motet.do = Mock(return_value={"schedules": []})
    assert motet.schedules.get("nope") is None
    motet.schedules.list(status="paused")
    (command,), _ = motet.do.call_args
    assert command.data.status == "paused" and command.data.owner_bundle == "sales"


def test_a_started_workflow_has_its_own_cancel_scope_and_only_its_starter_controls_it(as_bundle, monkeypatch) -> None:
    motet = _motet()
    dispatched: List[Any] = []
    motet.dispatch = Mock(side_effect=lambda items, **kw: dispatched.extend(items) or ["cmd-9"])
    run_id = motet.workflows.start("daily_report", {"day": "today"})
    assert run_id.startswith("wfstart-")
    (command,) = dispatched
    assert command.get_command_type() == "core.workflow_execution" and command.data.workflow_id == "daily_report"
    assert run_id in command.distributed_context.cancel_scopes
    record = json.loads(motet.redis.get(f"acme:workflow_runs:started:{run_id}"))
    assert record == {"run_id": run_id, "workflow_id": "daily_report", "command_id": "cmd-9",
                      "principal_id": "acme-user", "bundle_id": "sales"}

    store = _outcomes(monkeypatch)
    motet.redis.hset("acme:cmd:meta:cmd-9", mapping={"status": "executing"})
    assert motet.workflows.status(run_id) == {"run_id": run_id, "workflow_id": "daily_report", "status": "executing"}
    store.put_outcome("cmd-9", _completed("cmd-9", data={"report": "ok"}), project="prod")
    assert motet.workflows.status(run_id)["result"] == {"report": "ok"}
    assert motet.workflows.status(run_id)["status"] == "completed"

    cancels: List[Any] = []
    import motet.core.distributed.task_control as task_control
    monkeypatch.setattr(task_control, "request_scope_cancel", lambda scope, **kw: cancels.append((scope, kw)) or {"ok": True})
    assert motet.workflows.cancel(run_id) == {"ok": True}
    assert cancels[0][0] == run_id and cancels[0][1]["tenant_id"] == "acme"

    other_user = _motet(principal="someone-else")
    other_user.redis = motet.redis
    as_bundle["bundle"] = "crm"
    for caller in (motet, other_user):
        with pytest.raises(LookupError):
            caller.workflows.cancel(run_id)
    with pytest.raises(LookupError):
        motet.workflows.status("wfstart-unknown")


def test_status_reports_a_finished_runs_result_and_a_failed_runs_error(as_bundle, monkeypatch) -> None:
    store = _outcomes(monkeypatch)
    motet = _motet()

    done = _started_run(motet, "cmd-ok")
    motet.redis.hset("acme:cmd:meta:cmd-ok", mapping={"status": "completed"})
    store.put_outcome("cmd-ok", _completed("cmd-ok", data={"rows": 3}), project="prod")
    assert motet.workflows.status(done) == {"run_id": done, "workflow_id": "daily_report", "status": "completed",
                                           "result": {"rows": 3}}

    failed = _started_run(motet, "cmd-bad")
    motet.redis.hset("acme:cmd:meta:cmd-bad", mapping={"status": "failed"})
    store.put_outcome("cmd-bad", _completed("cmd-bad", error={"type": "WorkflowStepFailed",
                                                              "message": "step fetch failed"}), project="prod")
    answer = motet.workflows.status(failed)
    assert answer["status"] == "failed" and "result" not in answer
    assert (answer["error"]["type"], answer["error"]["message"]) == ("WorkflowStepFailed", "step fetch failed")

    cancelled = _started_run(motet, "cmd-stop")
    motet.redis.hset("acme:cmd:meta:cmd-stop", mapping={"status": "cancelled"})
    store.put_outcome("cmd-stop", _completed("cmd-stop", error={"type": "TaskCancelled", "message": "cancelled"}),
                      project="prod")
    assert motet.workflows.status(cancelled)["status"] == "cancelled"

    # The worker could not run the command at all: its error outcome has no command response.
    refused = _started_run(motet, "cmd-refused")
    store.put_outcome("cmd-refused", {"status": "error", "command_id": "cmd-refused", "error_type": "CommandNotFound",
                                      "error": "unknown command type"}, project="prod")
    assert motet.workflows.status(refused)["error"] == {"type": "CommandNotFound", "message": "unknown command type"}


def test_status_raises_when_the_outcome_does_not_open_or_cannot_be_read(as_bundle, monkeypatch) -> None:
    from motet.core.security.encryption_service import EncryptionError
    from motet.core.security.record_errors import RecordUnreadable

    store = _outcomes(monkeypatch)
    motet = _motet()
    run_id = _started_run(motet, "cmd-9")
    motet.redis.hset("acme:cmd:meta:cmd-9", mapping={"status": "completed"})
    store.put_outcome("cmd-9", _completed("cmd-9", data={"report": "ok"}), project="prod")
    store.corrupt("outcome", "cmd-9")
    with pytest.raises(RecordUnreadable):
        motet.workflows.status(run_id)

    store.put_outcome("cmd-9", _completed("cmd-9", data={"report": "ok"}), project="prod")
    store.outage()
    with pytest.raises(EncryptionError):
        motet.workflows.status(run_id)


def test_the_local_runtime_answers_the_same_upcalls(tmp_path: Path) -> None:
    import shutil

    from motet_sdk.local_runtime import LocalRuntime, _Failed

    bundle = tmp_path / "local-probe"
    shutil.copytree(Path(__file__).resolve().parents[3] / "bundles" / "local-probe", bundle)
    with LocalRuntime(bundle, launcher="in-process", fresh=True, stubs={"daily_report": {"report": "stub"}}) as rt:
        created = rt._answer("schedules.create", {"target_command_type": "local-probe.probe", "target_command_data": {},
                                                  "schedule_type": "recurring"}, "c1", "conv")
        sid = created["result"]["schedule_id"]
        assert rt._answer("schedules.suspend", {"schedule_id": sid}, "c1", "conv")["result"]["status"] == "success"
        assert rt._answer("schedules.list", {"status": "paused"}, "c1", "conv")["schedules"][0]["schedule_id"] == sid
        with pytest.raises(_Failed):
            rt._answer("schedules.suspend", {"schedule_id": sid}, "c1", "conv")  # already paused
        rt._answer("schedules.delete", {"schedule_id": sid}, "c1", "conv")
        assert rt._answer("schedules.get", {"schedule_id": sid}, "c1", "conv") == {"schedule": None}
        run = rt._answer("workflows.start", {"workflow_id": "daily_report"}, "c1", "conv")["run_id"]
        assert rt._answer("workflows.status", {"run_id": run}, "c1", "conv")["status"]["result"] == {"report": "stub"}
        with pytest.raises(_Failed):
            rt._answer("workflows.cancel", {"run_id": "local-run-99"}, "c1", "conv")
