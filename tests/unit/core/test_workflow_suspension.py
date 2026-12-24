"""
Motet - Workflow Suspension and Resume Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Unit tests for workflow step ownership and suspension (issue #149):
    - WorkflowCheckpoint Redis store (a sealed hash with a TTL, no step
      text in clear; index, non-consuming load; a non-v1 or unsealed row
      raises RecordUnreadable and is skipped by listing; a write is one
      transaction with its change-log entries (the sealed mapping), the
      paused set under the tenant, and a Valkey loss rebuilds the run and
      its paused listing from the record; a run without a tenant is refused)
    - ownership=handback pause + resume_workflow observations
    - confirmation / elicitation / oauth suspend reasons
    - parallel multi-handback (Phase E)
    - principal / forged id rejection
    - nested turn checkpoint fields
    - claim / resume_epoch / terminal idempotency
    - bounded nesting (#189) depth + parent/child suspend
    - agent-path fail-fast for non-handback nested suspends
    - operator pause/cancel (control signals + cooperative honor)
    - operator resume, cancel cascade, cancel-over-pause precedence
    - ADR-0131 workflow push wake + task→workflow bridge index

Dependencies:
    - tests.fixtures.memory_redis: ``MemoryRedis``, pinned as every Redis the
      redis_manager hands out for a test (``_stack``), so the store, its
      indexes and its change stream are read back as written

Usage:
    pytest tests/unit/core/test_workflow_suspension.py
"""

from __future__ import annotations

import json

from contextlib import contextmanager
from typing import Any, Dict, Iterator, List
from unittest.mock import MagicMock, patch

import pytest

# Ensure core.tool_execution is registered for executor step dispatch.
from motet.core.commands.builtin import tool as _builtin_tool, workflow as _builtin_workflow  # noqa: F401

from motet.core.workflow import (
    Workflow,
    WorkflowStep,
    WorkflowStatus,
    validate_workflow,
)
from motet.core.workflow.checkpoint import (
    WORKFLOW_CHECKPOINT_TTL_SECONDS,
    PendingInteraction,
    WorkflowCheckpoint,
    WorkflowResumeConflict,
    WorkflowRunControlConflict,
    WorkflowRunStatus,
    WorkflowSuspendNotConsumable,
    WorkflowSuspendReason,
    claim_workflow_run_for_resume,
    find_workflow_run_id_by_interaction,
    list_workflow_runs_for_task,
    load_workflow_checkpoint,
    peek_workflow_run_control,
    request_workflow_run_control,
    store_workflow_checkpoint,
)
from motet.core.workflow.executor import WorkflowExecutor
from motet.core.checkpoints import TurnCheckpoint
from motet.core.reasoning.react.agentic_loop import _suspend_for_nested_workflow
from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData

from tests.fixtures.memory_redis import MemoryRedis

REDIS_MANAGER = "motet.core.distributed.redis_manager"


@pytest.fixture(autouse=True)
def _no_approval_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """A confirmation pause opens an approval request; these tests are about the pause itself."""
    from datetime import datetime, timezone

    from motet.core.oversight.approvals import Approval

    def stub(motet: Any, *, checkpoint_id: str, calls: Any, **_kw: Any) -> Approval:
        now = datetime.now(timezone.utc)
        return Approval(approval_id="approval-stub", tenant_id=str(motet.tenant_id), principal_id="user-1",
                        checkpoint_id=checkpoint_id, created_at=now, expires_at=now,
                        tool_names=tuple(c.get("tool_name") or "" for c in calls))

    monkeypatch.setattr("motet.core.oversight.approvals.request_approval", stub)


@contextmanager
def _stack() -> Iterator[MemoryRedis]:
    """One MemoryRedis as the only Redis the redis_manager hands out: the checkpoint store, its indexes and change log."""
    from motet.core.distributed import redis_manager
    from tests.fixtures.memory_redis import AsyncMemoryRedis

    redis = MemoryRedis()
    async_redis = AsyncMemoryRedis(redis)
    with patch.object(redis_manager.UnifiedRedisManager, "get_sync_client", lambda self, client_id="default": redis), \
         patch.object(redis_manager.UnifiedRedisManager, "get_client", lambda self, client_id="default": async_redis), \
         patch(f"{REDIS_MANAGER}.get_sync_redis_client", lambda client_id="default": redis), \
         patch(f"{REDIS_MANAGER}.get_redis_client", lambda client_id="default": async_redis):
        yield redis


@contextmanager
def _stack_redis(redis: MemoryRedis) -> Iterator[MemoryRedis]:
    """``_stack`` over an existing MemoryRedis (to read back what a store wrote after its own stack closed)."""
    from motet.core.distributed import redis_manager
    from tests.fixtures.memory_redis import AsyncMemoryRedis

    async_redis = AsyncMemoryRedis(redis)
    with patch.object(redis_manager.UnifiedRedisManager, "get_sync_client", lambda self, client_id="default": redis), \
         patch.object(redis_manager.UnifiedRedisManager, "get_client", lambda self, client_id="default": async_redis), \
         patch(f"{REDIS_MANAGER}.get_sync_redis_client", lambda client_id="default": redis), \
         patch(f"{REDIS_MANAGER}.get_redis_client", lambda client_id="default": async_redis):
        yield redis


def _changes(redis: MemoryRedis, tenant: str = "tenant-a") -> List[Dict[str, str]]:
    from motet.core.records import change_log

    return [fields for _id, fields in redis.xrange(change_log.stream_key(tenant))]


def _mock_motet(**overrides: Any) -> MagicMock:
    motet = MagicMock()
    motet.project_id = overrides.get("project_id", "default")
    motet.tenant_id = overrides.get("tenant_id", "tenant-a")
    motet.principal_id = overrides.get("principal_id", "user-1")
    motet.task_id = overrides.get("task_id", "task-1")
    motet.conversation_id = overrides.get("conversation_id", "conv-1")
    motet.metadata = {}
    motet.stream_key = None
    return motet


def _checkpoint(**overrides: Any) -> WorkflowCheckpoint:
    defaults: Dict[str, Any] = dict(
        project_id="default",
        tenant_id="tenant-a",
        principal_id="user-1",
        conversation_id="conv-1",
        workflow_id="demo_wf",
        workflow_name="Demo",
        workflow_steps=[
            {
                "step_id": "read",
                "name": "read",
                "command_type": "tool_execution",
                "command_data": {"tool_name": "ReadFile", "parameters": {"path": "a.py"}},
                "ownership": "handback",
                "dependencies": [],
            }
        ],
        execution_order=[["read"]],
        completed_step_ids=[],
        pending_step_ids=["read"],
        context={},
        step_results={},
        suspend_reason=WorkflowSuspendReason.HANDBACK_TOOLS,
        pending_interactions=[
            PendingInteraction(
                interaction_id="call_1",
                kind=WorkflowSuspendReason.HANDBACK_TOOLS,
                step_id="read",
                tool_name="ReadFile",
                parameters={"path": "a.py"},
            )
        ],
    )
    defaults.update(overrides)
    return WorkflowCheckpoint(**defaults)


# --- Store --------------------------------------------------------------------


class TestWorkflowCheckpointStore:
    def test_store_writes_checkpoint_and_index_with_ttl(self) -> None:
        import json

        with _stack() as redis:
            cp = _checkpoint()
            returned = store_workflow_checkpoint(cp)

        assert returned == cp.workflow_run_id
        key = f"tenant-a:workflow_checkpoint:tenant-a:default:{cp.workflow_run_id}"
        row = redis.hgetall(key)
        assert "_envelope" in row and row["tenant_id"] == "tenant-a" and row["principal_id"] == "user-1"
        assert "ReadFile" not in json.dumps(row) and "schema_version" not in json.dumps(row)  # sealed, not in clear
        with _stack_redis(redis):
            blob = load_workflow_checkpoint(tenant_id="tenant-a", project_id="default", workflow_run_id=cp.workflow_run_id)
        assert blob is not None and blob.schema_version == 1 and blob.pending_interactions[0].tool_name == "ReadFile"
        idx = "tenant-a:workflow_checkpoint:index:tenant-a:default:call_1"
        assert json.loads(redis.get(idx))["workflow_run_id"] == cp.workflow_run_id
        assert redis.ttl(key) == WORKFLOW_CHECKPOINT_TTL_SECONDS and redis.ttl(idx) == WORKFLOW_CHECKPOINT_TTL_SECONDS
        paused = "tenant-a:workflow_checkpoint:paused:default"
        assert redis.zscore(paused, cp.workflow_run_id) == cp.updated_at

    def test_a_paused_checkpoint_is_one_transaction_with_its_change_log_entries(self) -> None:
        """The checkpoint (carrying its paused-set entry), the interaction index and the by-task membership each
        append a change the platform's record keeps, and a claim turns the index entries into tombstones."""
        import json

        with _stack() as redis, \
             patch(f"{REDIS_MANAGER}.acquire_distributed_lock_sync", return_value=_lock_mock()):
            cp = _checkpoint(task_id="task-1")
            store_workflow_checkpoint(cp)
            changes = _changes(redis)
            by_key = {(c["key"], c["member"]): c for c in changes}
            checkpoint_change = by_key[(f"workflow_checkpoint:tenant-a:default:{cp.workflow_run_id}", "")]
            assert (checkpoint_change["family"], checkpoint_change["kind"], checkpoint_change["op"]) == ("workflow", "hash", "put")
            logged = json.loads(checkpoint_change["value"])
            assert "_envelope" in logged and logged["tenant_id"] == "tenant-a" and "ReadFile" not in checkpoint_change["value"]
            assert json.loads(checkpoint_change["indexes"]) == [["workflow_checkpoint:paused:default", cp.workflow_run_id, cp.updated_at]]
            assert float(checkpoint_change["expires_at"]) >= cp.updated_at + WORKFLOW_CHECKPOINT_TTL_SECONDS - 1
            index_change = by_key[("workflow_checkpoint:index:tenant-a:default:call_1", "")]
            assert (index_change["kind"], json.loads(json.loads(index_change["value"]))) == ("string", {"workflow_run_id": cp.workflow_run_id})
            member = f"tenant-a|default|{cp.workflow_run_id}".replace("|", "\x1f")
            assert by_key[("workflow_runs:by_task:task-1", member)]["kind"] == "member"

            claim_workflow_run_for_resume(tenant_id="tenant-a", project_id="default", workflow_run_id=cp.workflow_run_id)
            later = _changes(redis)[len(changes):]
            kinds = {(c["key"], c["op"]) for c in later}
            assert (f"workflow_checkpoint:tenant-a:default:{cp.workflow_run_id}", "put") in kinds
            assert ("workflow_checkpoint:index:tenant-a:default:call_1", "delete") in kinds
            running = [c for c in later if c["key"] == f"workflow_checkpoint:tenant-a:default:{cp.workflow_run_id}"][-1]
            assert json.loads(running["indexes"]) == []  # no longer paused: the record carries no paused-set entry

    def test_a_run_without_a_tenant_is_refused(self) -> None:
        """The checkpoint is sealed under the tenant's key: no tenant, no checkpoint, and nothing is written."""
        with _stack() as redis:
            cp = _checkpoint(tenant_id=None)
            with pytest.raises(ValueError, match="needs a tenant"):
                store_workflow_checkpoint(cp)
            assert not list(redis.scan_iter("*"))

    def test_a_valkey_loss_rebuilds_the_paused_run_and_its_index_from_the_record(self) -> None:
        """What the record holds after a pause brings the run and the paused listing back on an empty Valkey."""
        import json
        from types import SimpleNamespace

        from motet.core.records import change_log
        from motet.core.workflow.checkpoint import list_paused_workflow_runs
        from tests.unit.core.test_change_log import _Conn

        with _stack() as redis:
            cp = _checkpoint()
            store_workflow_checkpoint(cp)
            rows = []
            for c in change_log.collapse([r for r in (change_log.row_from_change(f"{i}-0", f) for i, f in enumerate(_changes(redis), 1)) if r]):
                rows.append((c["key"], c["member"], c["kind"], json.loads(c["value"]) if c["value"] else c["value"],
                             c["b64"], json.loads(c["indexes"]) if c["indexes"] else None, None, c["family"],
                             c["embedding"]))
        with _stack() as lost, \
             patch(f"{REDIS_MANAGER}.acquire_distributed_lock_sync", lambda **kw: SimpleNamespace(release_sync=lambda: True)):
            assert change_log.rebuild_if_lost(lost, _Conn(rows, counters=[]), "tenant-a", before=lambda: None)["restored"] >= 2
            assert [r["workflow_run_id"] for r in list_paused_workflow_runs(tenant_id="tenant-a", project_id="default")] == [cp.workflow_run_id]
            assert find_workflow_run_id_by_interaction(tenant_id="tenant-a", project_id="default", interaction_id="call_1") == cp.workflow_run_id

    def test_load_round_trip_non_consuming(self) -> None:
        with _stack():
            cp = _checkpoint()
            store_workflow_checkpoint(cp)
            loaded1 = load_workflow_checkpoint(
                tenant_id="tenant-a", project_id="default", workflow_run_id=cp.workflow_run_id
            )
            loaded2 = load_workflow_checkpoint(
                tenant_id="tenant-a", project_id="default", workflow_run_id=cp.workflow_run_id
            )
            indexed = find_workflow_run_id_by_interaction(
                tenant_id="tenant-a", project_id="default", interaction_id="call_1"
            )

        assert loaded1 is not None and loaded2 is not None
        assert loaded1.workflow_run_id == cp.workflow_run_id
        assert loaded2.pending_interactions[0].interaction_id == "call_1"
        assert indexed == cp.workflow_run_id

    def test_load_missing_returns_none(self) -> None:
        with _stack():
            assert (
                load_workflow_checkpoint(
                    tenant_id="t", project_id="default", workflow_run_id="missing"
                )
                is None
            )

    def test_load_rejects_flat_blob(self) -> None:
        """A sealed row whose blob is not nested v1 is unreadable, not absent."""
        from motet.core.checkpoints.redis_store import queue_sealed_blob
        from motet.core.security.record_errors import RecordUnreadable

        cp = _checkpoint()
        key = f"tenant-a:workflow_checkpoint:tenant-a:default:{cp.workflow_run_id}"
        with _stack() as redis:
            pipe = redis.pipeline()
            queue_sealed_blob(pipe, "workflow_checkpoint", key, cp.model_dump(mode="json"), None, context="workflow_checkpoint",
                tenant_id="tenant-a", project_id="default", principal_id="user-1")
            pipe.execute()
            with pytest.raises(RecordUnreadable, match="'identity' section"):
                load_workflow_checkpoint(
                    tenant_id="tenant-a", project_id="default", workflow_run_id=cp.workflow_run_id
                )

    def test_a_row_sealed_under_another_key_or_left_as_a_string_is_unreadable(self) -> None:
        """What does not open is never absent: a wrong-AAD envelope and a string where the hash should be."""
        from motet.core.checkpoints.redis_store import queue_sealed_blob
        from motet.core.security.record_errors import RecordUnreadable

        cp = _checkpoint()
        key = f"tenant-a:workflow_checkpoint:tenant-a:default:{cp.workflow_run_id}"
        with _stack() as redis:
            # Sealed for a different key (a different AAD), then placed under this one.
            pipe = redis.pipeline()
            queue_sealed_blob(pipe, "workflow_checkpoint", key + "-other", cp.to_storage_dict(), None,
                              context="workflow_checkpoint", tenant_id="tenant-a", project_id="default", principal_id="user-1")
            pipe.execute()
            redis.hset(key, mapping=redis.hgetall(key + "-other"))
            with pytest.raises(RecordUnreadable):
                load_workflow_checkpoint(tenant_id="tenant-a", project_id="default", workflow_run_id=cp.workflow_run_id)
            redis.delete(key)
            redis.set(key, json.dumps(cp.to_storage_dict()))
            with pytest.raises(RecordUnreadable):
                load_workflow_checkpoint(tenant_id="tenant-a", project_id="default", workflow_run_id=cp.workflow_run_id)

    def test_list_paused_skips_unreadable_run(self) -> None:
        from motet.core.workflow.checkpoint import list_paused_workflow_runs

        import json

        good = _checkpoint(workflow_run_id="wfrun-good")
        with _stack() as redis:
            store_workflow_checkpoint(good)
            paused = "tenant-a:workflow_checkpoint:paused:default"
            redis.set("tenant-a:workflow_checkpoint:tenant-a:default:wfrun-bad",
                      json.dumps({**good.to_storage_dict(), "schema_version": 0}))
            redis.zadd(paused, {"wfrun-bad": good.updated_at + 1})
            runs = list_paused_workflow_runs(tenant_id="tenant-a", project_id="default")
            assert [r["workflow_run_id"] for r in runs] == ["wfrun-good"]
            assert redis.zcard(paused) == 2  # an unreadable run is skipped, not pruned

    def test_list_paused_for_one_person_is_their_own_runs_page_by_page(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Named a person, the list holds only their runs, and offset and limit count their runs: another
        person's runs between them neither show nor shorten a page."""
        from motet.core.workflow import checkpoint as store
        from motet.core.workflow.checkpoint import list_paused_workflow_runs

        monkeypatch.setattr(store, "_PAUSED_SCAN_BATCH", 2)  # several reads of the index
        owners = ["dana", "eli", "dana", "eli", "eli", "dana", "dana"]  # oldest first
        with _stack() as redis:
            paused = "tenant-a:workflow_checkpoint:paused:default"
            for n, owner in enumerate(owners):
                store_workflow_checkpoint(_checkpoint(workflow_run_id=f"run-{n}", principal_id=owner,
                                                      pending_interactions=[]))
                redis.zadd(paused, {f"run-{n}": 1000.0 + n})
            redis.zadd(paused, {"run-gone": 1003.5})  # its checkpoint expired: pruned on the way past

            def ids(**kw: Any) -> List[str]:
                return [r["workflow_run_id"] for r in list_paused_workflow_runs(
                    tenant_id="tenant-a", project_id="default", **kw)]

            assert ids(principal_id="dana") == ["run-6", "run-5", "run-2", "run-0"]
            assert redis.zscore(paused, "run-gone") is None
            assert ids(principal_id="dana", limit=2) == ["run-6", "run-5"]
            assert ids(principal_id="dana", limit=2, offset=1) == ["run-5", "run-2"]
            assert ids(principal_id="dana", limit=2, offset=3) == ["run-0"]
            assert ids(principal_id="eli") == ["run-4", "run-3", "run-1"]
            assert ids(principal_id="nobody") == []
            assert {r["principal_id"] for r in list_paused_workflow_runs(
                tenant_id="tenant-a", project_id="default", principal_id="eli")} == {"eli"}
            # No person named: every run, the index's own order and paging.
            assert ids() == [f"run-{n}" for n in (6, 5, 4, 3, 2, 1, 0)]
            assert ids(limit=3, offset=2) == ["run-4", "run-3", "run-2"]


# --- Whose runs a person lists and controls ------------------------------------


class TestOwnRunsAndTheAdmins:
    """``core.workflow_runs_list`` and ``core.workflow_run_control`` act on the caller's own runs; their
    internal twins, which the API sends for the organization's admin, act on any person's."""

    @staticmethod
    def _as(person: str) -> Any:
        from types import SimpleNamespace

        return patch("motet.core.commands.builtin.workflow.get_motet_context",
                     lambda: SimpleNamespace(tenant_id="tenant-a", project_id="default", principal_id=person))

    @staticmethod
    def _body(command: Any) -> Any:
        return getattr(command, "_original_function", None) or command.__wrapped__

    def _two_peoples_runs(self) -> None:
        store_workflow_checkpoint(_checkpoint(workflow_run_id="run-dana", principal_id="dana", pending_interactions=[]))
        store_workflow_checkpoint(_checkpoint(workflow_run_id="run-eli", principal_id="eli", pending_interactions=[]))

    def test_a_member_lists_only_their_own_runs_and_the_admins_list_has_everyones(self) -> None:
        from motet.core.commands.builtin.workflow import (
            WorkflowRunsListData, workflow_runs_list, workflow_runs_list_all,
        )

        with _stack():
            self._two_peoples_runs()
            with self._as("dana"):
                own = self._body(workflow_runs_list)(WorkflowRunsListData())
                everyone = self._body(workflow_runs_list_all)(WorkflowRunsListData())
            assert [r["workflow_run_id"] for r in own["runs"]] == ["run-dana"] and own["count"] == 1
            assert {r["workflow_run_id"] for r in everyone["runs"]} == {"run-dana", "run-eli"}
            with self._as(""), pytest.raises(PermissionError, match="need a caller"):
                self._body(workflow_runs_list)(WorkflowRunsListData())

    def test_a_member_cancels_only_their_own_run_and_the_admins_control_cancels_anyones(self) -> None:
        from motet.core.commands.builtin.workflow import (
            WorkflowRunControlData, workflow_run_control, workflow_run_control_any,
        )

        cancel = WorkflowRunControlData(workflow_run_id="run-eli", action="cancel", reason="runaway")
        with _stack(), patch(f"{REDIS_MANAGER}.acquire_distributed_lock_sync", return_value=_lock_mock()):
            self._two_peoples_runs()
            with self._as("dana"):
                with pytest.raises(PermissionError, match="different principal"):
                    self._body(workflow_run_control)(cancel)
                assert load_workflow_checkpoint(tenant_id="tenant-a", project_id="default",
                                                workflow_run_id="run-eli").status == WorkflowRunStatus.PAUSED
                done = self._body(workflow_run_control_any)(cancel)
            assert done["status"] == "cancelled"
            assert load_workflow_checkpoint(tenant_id="tenant-a", project_id="default",
                                            workflow_run_id="run-eli").status == WorkflowRunStatus.CANCELLED

    def test_only_the_runs_own_person_resumes_it(self) -> None:
        """There is no resume for the admin: ``core.resume_workflow`` refuses another person's run, and no
        internal twin skips that check."""
        from motet.core.commands.builtin import workflow as commands
        from motet.core.commands.builtin.workflow import ResumeWorkflowData, resume_workflow

        with _stack():
            self._two_peoples_runs()
            with self._as("dana"), pytest.raises(PermissionError, match="different principal"):
                self._body(resume_workflow)(ResumeWorkflowData(workflow_run_id="run-eli", kind="operator"))
        assert not [name for name in vars(commands) if name.startswith("resume_workflow_")]


# --- Ownership validation -----------------------------------------------------


class TestOwnershipValidation:
    def test_handback_on_non_tool_step_rejected(self) -> None:
        wf = Workflow(
            workflow_id="bad",
            name="bad",
            steps={
                "m": WorkflowStep(
                    step_id="m",
                    name="model",
                    command_type="model_inference",
                    command_data={},
                    ownership="handback",
                )
            },
        )
        with pytest.raises(ValueError, match="not tool-shaped"):
            validate_workflow(wf)

    def test_elicitation_requires_schema(self) -> None:
        wf = Workflow(
            workflow_id="bad",
            name="bad",
            steps={
                "e": WorkflowStep(
                    step_id="e",
                    name="ask",
                    step_type="elicitation",
                    command_type="",
                    ownership="motet",
                )
            },
        )
        with pytest.raises(ValueError, match="elicitation_schema"):
            validate_workflow(wf)

    def test_yaml_type_alias_maps_to_step_type(self) -> None:
        step = WorkflowStep.from_dict(
            {
                "step_id": "ask",
                "name": "ask",
                "type": "elicitation",
                "schema": {"type": "object", "properties": {"x": {"type": "string"}}},
            }
        )
        assert step.step_type == "elicitation"
        assert step.elicitation_schema is not None


# --- Executor handback / resume -----------------------------------------------


class TestExecutorSuspension:
    def _handback_workflow(self) -> Workflow:
        return Workflow(
            workflow_id="hb_wf",
            name="Handback Demo",
            steps={
                "prep": WorkflowStep(
                    step_id="prep",
                    name="prep",
                    command_type="core.tool_execution",
                    command_data={"tool_name": "core.echo", "parameters": {"text": "hi"}},
                    ownership="motet",
                    dependencies=[],
                ),
                "read": WorkflowStep(
                    step_id="read",
                    name="read",
                    command_type="core.tool_execution",
                    command_data={
                        "tool_name": "ReadFile",
                        "parameters": {"target_file": "x.py"},
                    },
                    ownership="handback",
                    dependencies=["prep"],
                ),
                "done": WorkflowStep(
                    step_id="done",
                    name="done",
                    command_type="core.tool_execution",
                    command_data={"tool_name": "core.echo", "parameters": {"text": "ok"}},
                    ownership="motet",
                    dependencies=["read"],
                ),
            },
            context={},
        )

    def test_handback_pauses_and_sets_paused(self) -> None:
        wf = self._handback_workflow()
        motet = _mock_motet()
        executor = WorkflowExecutor()
        def fake_call(cmd: Any, data: Any = None, **kwargs: Any) -> Dict[str, Any]:
            return {"status": "success", "data": {"echoed": True}}

        motet.do = MagicMock(side_effect=fake_call)

        with _stack():
            result = executor.execute_workflow(wf, motet)

        assert result["suspended"] is True
        assert result["suspend_reason"] == "handback_tools"
        assert wf.status == WorkflowStatus.PAUSED
        assert result["pending_tool_calls"]
        assert result["pending_tool_calls"][0]["tool_name"] == "ReadFile"
        assert "prep" in result["completed_step_ids"]
        assert motet.do.call_count == 1  # only prep ran

    def test_resume_handback_continues_on_new_invocation(self) -> None:
        wf = self._handback_workflow()
        motet = _mock_motet()
        executor = WorkflowExecutor()
        def fake_call(cmd: Any, data: Any = None, **kwargs: Any) -> Dict[str, Any]:
            return {"status": "success", "data": {"ok": True}}

        motet.do = MagicMock(side_effect=fake_call)

        with _stack():
            paused = executor.execute_workflow(wf, motet)
            run_id = paused["workflow_run_id"]
            call_id = paused["pending_tool_calls"][0]["tool_call_id"]
            cp = load_workflow_checkpoint(
                tenant_id="tenant-a", project_id="default", workflow_run_id=run_id
            )
            assert cp is not None
            # Simulate a different worker resuming.
            motet2 = _mock_motet()
            motet2.do = MagicMock(side_effect=fake_call)
            result = executor.resume_from_checkpoint(
                cp,
                motet2,
                kind="handback_tools",
                observations=[{"tool_call_id": call_id, "content": "file contents"}],
            )

        assert result.get("status") == "completed"
        assert "done" in result["step_results"]
        assert motet2.do.call_count == 1  # only remaining Motet step

    def test_forged_observation_rejected(self) -> None:
        cp = _checkpoint()
        executor = WorkflowExecutor()
        with pytest.raises(ValueError, match="unknown tool_call_id"):
            executor.resume_from_checkpoint(
                cp,
                _mock_motet(),
                kind="handback_tools",
                observations=[{"tool_call_id": "forged", "content": "x"}],
            )

    def test_missing_observation_rejected(self) -> None:
        cp = _checkpoint()
        executor = WorkflowExecutor()
        with pytest.raises(ValueError, match="missing observations"):
            executor.resume_from_checkpoint(
                cp,
                _mock_motet(),
                kind="handback_tools",
                observations=[],
            )


class TestConfirmationAndElicitation:
    def test_confirmation_pauses_then_motet_executes_on_approve(self) -> None:
        wf = Workflow(
            workflow_id="confirm_wf",
            name="Confirm",
            steps={
                "danger": WorkflowStep(
                    step_id="danger",
                    name="danger",
                    command_type="core.tool_execution",
                    command_data={
                        "tool_name": "core.delete",
                        "parameters": {"id": "1"},
                    },
                    ownership="motet",
                    requires_confirmation=True,
                )
            },
        )
        motet = _mock_motet()
        motet.do = MagicMock(return_value={"status": "success", "data": {"deleted": True}})
        executor = WorkflowExecutor()
        with _stack():
            paused = executor.execute_workflow(wf, motet)
            assert paused["suspend_reason"] == "confirmation"
            assert motet.do.call_count == 0
            cp = load_workflow_checkpoint(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=paused["workflow_run_id"],
            )
            assert cp is not None
            result = executor.resume_from_checkpoint(
                cp, motet, kind="confirmation", decision="approve"
            )

        assert result.get("status") == "completed"
        assert motet.do.call_count == 1

    def test_elicitation_resume_with_answers(self) -> None:
        wf = Workflow(
            workflow_id="elicit_wf",
            name="Elicit",
            steps={
                "ask": WorkflowStep(
                    step_id="ask",
                    name="ask",
                    step_type="elicitation",
                    command_type="",
                    elicitation_schema={
                        "type": "object",
                        "properties": {"section": {"type": "string"}},
                    },
                    elicitation_prompt="Which section of {{doc}}?",
                )
            },
            context={"doc": "the brief"},
        )
        # Skip command_type registry check for empty elicitation.
        motet = _mock_motet()
        executor = WorkflowExecutor()
        with _stack():
            paused = executor.execute_workflow(wf, motet)
            assert paused["suspend_reason"] == "elicitation"
            assert paused["pending_interactions"][0]["prompt"] == "Which section of the brief?"
            cp = load_workflow_checkpoint(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=paused["workflow_run_id"],
            )
            assert cp is not None
            result = executor.resume_from_checkpoint(
                cp, motet, kind="elicitation", answers={"section": "intro"}
            )

        assert result.get("status") == "completed"
        assert result["step_results"]["ask"]["data"]["answers"]["section"] == "intro"


class TestResumeAcrossSlices:
    """A resume whose step waits suspend it replays from where its first slice started."""

    @staticmethod
    def _workflow() -> Workflow:
        from motet.core.commands.builtin import transform as _builtin_transform  # noqa: F401

        return Workflow(
            workflow_id="confirm_then_shout",
            name="Confirm then shout",
            steps={
                "clock": WorkflowStep(
                    step_id="clock",
                    name="clock",
                    command_type="core.tool_execution",
                    command_data={"tool_name": "core.current_time", "parameters": {}},
                    requires_confirmation=True,
                ),
                "shout": WorkflowStep(
                    step_id="shout",
                    name="shout",
                    command_type="core.transform",
                    command_data={"input": "teal", "operations": [{"type": "upper", "output_key": "colour"}]},
                    dependencies=["clock"],
                ),
            },
        )

    def test_each_slice_replays_the_steps_the_first_slice_ran(self) -> None:
        from motet.core.commands.context.composition import MotetCompositionMixin
        from motet.core.commands.continuation import CommandSuspended

        clock_result = {"tool_name": "core.current_time", "result": {"iso_utc": "2026-12-11T20:55:18Z"}}
        shout_result = {"colour": "TEAL"}
        recorded: List[Any] = []  # what each slice's step calls returned, in journal order

        def slice_motet(replayed: int) -> MagicMock:
            """A slice's context: its first ``replayed`` step calls come back from the journal."""
            motet = _mock_motet()
            motet.replaying = replayed > 0
            calls: List[str] = []

            def do(impl: Any, *, data: Any = None, **_kw: Any) -> Any:
                calls.append(MotetCompositionMixin._journal_command_type(impl))
                index = len(calls) - 1
                if index < replayed:
                    motet.replaying = index + 1 < replayed
                    return recorded[index]
                recorded.append(clock_result if calls[-1] == "core.tool_execution" else shout_result)
                raise CommandSuspended()

            motet.do = MagicMock(side_effect=do)
            motet.calls = calls
            return motet

        executor = WorkflowExecutor()
        with _stack(), patch(f"{REDIS_MANAGER}.acquire_distributed_lock_sync", return_value=_lock_mock()):
            paused = executor.execute_workflow(self._workflow(), _mock_motet())
            run_id = paused["workflow_run_id"]
            claimed = claim_workflow_run_for_resume(
                tenant_id="tenant-a", project_id="default", workflow_run_id=run_id, task_id="task-1"
            )
            assert claimed is not None and claimed.start_step_ids is None

            # Slice 1: the approved step's call waits.
            first = slice_motet(replayed=0)
            with pytest.raises(CommandSuspended):
                executor.resume_from_checkpoint(claimed, first, kind="confirmation", decision="approve")
            assert first.calls == ["core.tool_execution"]

            # Slice 2: the clock call replays, the run's record moves past it, the next step waits.
            second = slice_motet(replayed=1)
            with pytest.raises(CommandSuspended):
                executor.resume_from_checkpoint(
                    load_workflow_checkpoint(tenant_id="tenant-a", project_id="default", workflow_run_id=run_id),
                    second, kind="confirmation", decision="approve",
                )
            record = load_workflow_checkpoint(tenant_id="tenant-a", project_id="default", workflow_run_id=run_id)
            assert record is not None
            assert record.completed_step_ids == ["clock"]
            assert record.start_step_ids == []

            # Slice 3: both calls replay in the order they were recorded.
            third = slice_motet(replayed=2)
            result = executor.resume_from_checkpoint(record, third, kind="confirmation", decision="approve")

        assert third.calls == ["core.tool_execution", "core.transform"]
        assert result["status"] == "completed"
        assert result["step_results"]["shout"] == shout_result
        assert result["step_results"]["clock"] == clock_result

    def test_a_step_call_is_journaled_under_its_command_type(self) -> None:
        """Two steps' calls have different journal labels, so a replay that lines up wrong fails."""
        from motet.core.commands.builtin import transform as _builtin_transform  # noqa: F401
        from motet.core.commands.context.composition import MotetCompositionMixin
        from motet.core.workflow.utils import lookup_command_registration

        labels = {
            ct: MotetCompositionMixin._journal_command_type(lookup_command_registration(ct).implementation)
            for ct in ("core.tool_execution", "core.transform")
        }
        assert labels == {"core.tool_execution": "core.tool_execution", "core.transform": "core.transform"}


class TestParallelMultiHandback:
    def test_parallel_handbacks_require_all_observations(self) -> None:
        wf = Workflow(
            workflow_id="parallel_hb",
            name="Parallel",
            steps={
                "a": WorkflowStep(
                    step_id="a",
                    name="a",
                    command_type="core.tool_execution",
                    command_data={"tool_name": "ReadFile", "parameters": {"path": "a"}},
                    ownership="handback",
                ),
                "b": WorkflowStep(
                    step_id="b",
                    name="b",
                    command_type="core.tool_execution",
                    command_data={"tool_name": "ReadFile", "parameters": {"path": "b"}},
                    ownership="handback",
                ),
            },
        )
        motet = _mock_motet()
        executor = WorkflowExecutor()
        with _stack():
            paused = executor.execute_workflow(wf, motet)
            assert len(paused["pending_tool_calls"]) == 2
            cp = load_workflow_checkpoint(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=paused["workflow_run_id"],
            )
            assert cp is not None
            only_one = paused["pending_tool_calls"][:1]
            with pytest.raises(ValueError, match="missing observations"):
                executor.resume_from_checkpoint(
                    cp,
                    motet,
                    kind="handback_tools",
                    observations=[
                        {"tool_call_id": only_one[0]["tool_call_id"], "content": "a"}
                    ],
                )
            # Reload fresh copy (previous call mutated checkpoint in memory).
            cp2 = load_workflow_checkpoint(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=paused["workflow_run_id"],
            )
            assert cp2 is not None
            result = executor.resume_from_checkpoint(
                cp2,
                motet,
                kind="handback_tools",
                observations=[
                    {"tool_call_id": c["tool_call_id"], "content": c["tool_name"]}
                    for c in paused["pending_tool_calls"]
                ],
            )
        assert result.get("status") == "completed"

    def test_mixed_motet_handback_suspends_before_motet_sibling(self) -> None:
        wf = Workflow(
            workflow_id="mixed",
            name="Mixed",
            steps={
                "hb": WorkflowStep(
                    step_id="hb",
                    name="hb",
                    command_type="core.tool_execution",
                    command_data={"tool_name": "ReadFile", "parameters": {}},
                    ownership="handback",
                ),
                "motet_step": WorkflowStep(
                    step_id="motet_step",
                    name="motet_step",
                    command_type="core.tool_execution",
                    command_data={"tool_name": "core.echo", "parameters": {"text": "x"}},
                    ownership="motet",
                ),
            },
        )
        motet = _mock_motet()
        motet.do = MagicMock(return_value={"status": "success", "data": {}})
        executor = WorkflowExecutor()
        with _stack():
            paused = executor.execute_workflow(wf, motet)
        assert paused["suspended"]
        assert motet.do.call_count == 0
        assert set(paused["pending_step_ids"]) == {"hb", "motet_step"}


class TestNestedTurnCheckpointFields:
    def test_turn_checkpoint_accepts_workflow_run_id(self) -> None:
        cp = TurnCheckpoint(
            workflow_run_id="wfrun-abc",
            suspend_reason="handback_tools",
            nested_workflow_tool_call_id="call_wf",
            nested_workflow_tool_name="workflow_demo",
            handed_back_tool_calls=[
                {"tool_call_id": "call_1", "tool_name": "ReadFile", "parameters": {}}
            ],
            nested_resume_history=[{"role": "user", "content": "go"}],
        )
        blob = cp.to_storage_dict()
        assert blob["handback"]["workflow_run_id"] == "wfrun-abc"
        restored = TurnCheckpoint.from_storage_dict(blob)
        assert restored.workflow_run_id == "wfrun-abc"
        assert restored.nested_workflow_tool_call_id == "call_wf"


class TestResumeWorkflowCommandPrincipal:
    def test_principal_mismatch_raises(self) -> None:
        from motet.core.commands.builtin.workflow import resume_workflow
        from motet.core.commands.command_data_classes import ResumeWorkflowData

        cp = _checkpoint()
        with _stack():
            store_workflow_checkpoint(cp)

            motet = _mock_motet(principal_id="other-user")
            with patch(
                "motet.core.commands.builtin.workflow.get_motet_context",
                return_value=motet,
            ):
                with pytest.raises(PermissionError, match="different principal"):
                    resume_workflow.__wrapped__(
                        ResumeWorkflowData(
                            workflow_run_id=cp.workflow_run_id,
                            kind="handback_tools",
                            observations=[
                                {"tool_call_id": "call_1", "content": "x"}
                            ],
                        )
                    )


    def test_a_later_slice_uses_its_own_claim(self) -> None:
        """Re-entered after a step's wait, the command does not claim the run it already claimed."""
        from motet.core.commands.builtin.workflow import resume_workflow
        from motet.core.commands.command_data_classes import ResumeWorkflowData
        from motet.core.workflow.checkpoint import WorkflowResumeConflict

        cp = _checkpoint(status=WorkflowRunStatus.RUNNING, task_id="task-1")
        with _stack():
            store_workflow_checkpoint(cp)
            motet = _mock_motet(task_id="task-1")
            motet.replaying = True
            data = ResumeWorkflowData(workflow_run_id=cp.workflow_run_id, kind="handback_tools",
                                      observations=[{"tool_call_id": "call_1", "content": "x"}])
            with patch("motet.core.commands.builtin.workflow.get_motet_context", return_value=motet), \
                    patch("motet.core.workflow.checkpoint.claim_workflow_run_for_resume") as claim, \
                    patch("motet.core.workflow.executor.WorkflowExecutor.resume_from_checkpoint",
                          return_value={"status": "completed"}):
                assert resume_workflow.__wrapped__(data)["status"] == "completed"
                claim.assert_not_called()
                motet.task_id = "task-2"  # another task claimed it meanwhile
                with pytest.raises(WorkflowResumeConflict):
                    resume_workflow.__wrapped__(data)


class TestAFiresRunAcrossAResume:
    def test_a_checkpoint_written_in_a_schedules_fire_names_it_and_keeps_it(self) -> None:
        """Read from the command that writes it, so no place that builds a checkpoint can leave it out."""
        from types import SimpleNamespace

        fire = SimpleNamespace(cancel_scopes=["task-1", "the-fire", "schedule:s1:9f2c"])
        with patch("motet.core.commands.context.get_motet_context_optional", return_value=fire):
            made = _checkpoint()
        assert made.fired_by == "s1:9f2c"
        assert WorkflowCheckpoint.from_storage_dict(made.to_storage_dict()).fired_by == "s1:9f2c"
        turn = SimpleNamespace(cancel_scopes=["task-1", "the-turn"])
        with patch("motet.core.commands.context.get_motet_context_optional", return_value=turn):
            assert _checkpoint().fired_by is None  # a person's own run
            # Loaded in another command, a stored checkpoint keeps what it was written with.
            assert WorkflowCheckpoint.from_storage_dict(made.to_storage_dict()).fired_by == "s1:9f2c"
        assert _checkpoint().fired_by is None  # no command at all

    def test_a_resumed_run_of_a_fire_carries_the_fires_scope_before_anything_runs(self) -> None:
        """A resume is a new root command; what it dispatches is still the schedule's work."""
        from types import SimpleNamespace

        from motet.core.commands.builtin.workflow import resume_workflow
        from motet.core.commands.command_data_classes import ResumeWorkflowData

        seen: List[Any] = []

        def run(context: Any, fired_by: Any) -> None:
            cp = _checkpoint(status=WorkflowRunStatus.RUNNING, task_id="task-1", fired_by=fired_by)
            with _stack():
                store_workflow_checkpoint(cp)
                motet = _mock_motet(task_id="task-1")
                motet.replaying = True
                motet._command = SimpleNamespace(distributed_context=context)
                data = ResumeWorkflowData(workflow_run_id=cp.workflow_run_id, kind="handback_tools",
                                          observations=[{"tool_call_id": "call_1", "content": "x"}])

                def resumed(*_a: Any, **_k: Any) -> Dict[str, Any]:
                    seen.append(list(context.cancel_scopes))
                    return {"status": "completed"}

                with patch("motet.core.commands.builtin.workflow.get_motet_context", return_value=motet), \
                        patch("motet.core.workflow.checkpoint.claim_workflow_run_for_resume"), \
                        patch("motet.core.workflow.executor.WorkflowExecutor.resume_from_checkpoint",
                              side_effect=resumed):
                    assert resume_workflow.__wrapped__(data)["status"] == "completed"

        run(SimpleNamespace(cancel_scopes=["task-9", "the-resume"]), "s1:9f2c")
        run(SimpleNamespace(cancel_scopes=["task-9", "the-resume"]), None)
        assert seen == [["task-9", "the-resume", "schedule:s1:9f2c"],  # the fire's, before the run goes on
                        ["task-9", "the-resume"]]                      # a person's own run, as it was


    def test_a_resumed_run_is_held_to_the_agent_whose_turn_started_it(self) -> None:
        """A resume is a new root command; the run's steps are held to the same agent's oversight settings."""
        from types import SimpleNamespace

        from motet.core.commands.builtin.workflow import resume_workflow
        from motet.core.commands.command_data_classes import ResumeWorkflowData

        seen: List[Any] = []

        def run(paused_under: Any, carried: Dict[str, Any]) -> None:
            context = SimpleNamespace(cancel_scopes=["task-9"], metadata=dict(carried))
            cp = _checkpoint(status=WorkflowRunStatus.RUNNING, task_id="task-1", oversight_agent_id=paused_under)
            with _stack():
                store_workflow_checkpoint(cp)
                motet = _mock_motet(task_id="task-1")
                motet.replaying = True
                motet._command = SimpleNamespace(distributed_context=context)
                data = ResumeWorkflowData(workflow_run_id=cp.workflow_run_id, kind="handback_tools",
                                          observations=[{"tool_call_id": "call_1", "content": "x"}])

                def resumed(*_a: Any, **_k: Any) -> Dict[str, Any]:
                    seen.append(context.metadata.get("oversight_agent_id"))
                    return {"status": "completed"}

                with patch("motet.core.commands.builtin.workflow.get_motet_context", return_value=motet), \
                        patch("motet.core.workflow.checkpoint.claim_workflow_run_for_resume"), \
                        patch("motet.core.workflow.executor.WorkflowExecutor.resume_from_checkpoint",
                              side_effect=resumed):
                    assert resume_workflow.__wrapped__(data)["status"] == "completed"

        run("finance.strict", {})
        run("finance.strict", {"oversight_agent_id": "billing.reconciler"})
        run(None, {"oversight_agent_id": "billing.reconciler"})  # a run no agent's turn started
        assert seen == ["finance.strict", "finance.strict", None]


def _lock_mock() -> MagicMock:
    lock = MagicMock()
    lock.release_sync = MagicMock()
    return lock


class TestClaimAndEpoch:
    def test_claim_increments_epoch_and_rejects_replay(self) -> None:
        with _stack(), \
             patch(
                 f"{REDIS_MANAGER}.acquire_distributed_lock_sync",
                 return_value=_lock_mock(),
             ):
            cp = _checkpoint()
            store_workflow_checkpoint(cp)
            claimed = claim_workflow_run_for_resume(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=cp.workflow_run_id,
                expected_epoch=0,
                task_id="task-resume",
            )
            assert claimed is not None
            assert claimed.resume_epoch == 1
            assert claimed.status == WorkflowRunStatus.RUNNING
            assert claimed.task_id == "task-resume"  # the run's task is the resume's now (the run stream follows it)
            with pytest.raises(WorkflowResumeConflict):
                claim_workflow_run_for_resume(
                    tenant_id="tenant-a",
                    project_id="default",
                    workflow_run_id=cp.workflow_run_id,
                    expected_epoch=0,
                )

    def test_wrong_epoch_rejected(self) -> None:
        with _stack(), \
             patch(
                 f"{REDIS_MANAGER}.acquire_distributed_lock_sync",
                 return_value=_lock_mock(),
             ):
            cp = _checkpoint(resume_epoch=2)
            store_workflow_checkpoint(cp)
            with pytest.raises(WorkflowResumeConflict, match="resume epoch"):
                claim_workflow_run_for_resume(
                    tenant_id="tenant-a",
                    project_id="default",
                    workflow_run_id=cp.workflow_run_id,
                    expected_epoch=0,
                )

    def test_terminal_blocks_resume(self) -> None:
        with _stack(), \
             patch(
                 f"{REDIS_MANAGER}.acquire_distributed_lock_sync",
                 return_value=_lock_mock(),
             ):
            cp = _checkpoint(status=WorkflowRunStatus.COMPLETED)
            store_workflow_checkpoint(cp)
            with pytest.raises(WorkflowResumeConflict, match="not awaiting resume"):
                claim_workflow_run_for_resume(
                    tenant_id="tenant-a",
                    project_id="default",
                    workflow_run_id=cp.workflow_run_id,
                )


class TestAgentPathFailFast:
    def test_non_handback_nested_suspend_raises(self) -> None:
        motet = _mock_motet()
        data = AgenticLoopData(
            input="hi",
            conversation_history=[],
            max_iterations=5,
            remaining_iterations=4,
        )
        with pytest.raises(WorkflowSuspendNotConsumable, match="elicitation"):
            _suspend_for_nested_workflow(
                motet,
                data,
                {
                    "workflow_run_id": "wfrun-x",
                    "suspend_reason": "elicitation",
                    "pending_tool_calls": [],
                    "pending_interactions": [
                        {
                            "interaction_id": "el-1",
                            "kind": "elicitation",
                            "step_id": "ask",
                        }
                    ],
                },
                "",
                1,
                {},
                [],
            )


class TestBoundedNesting:
    def test_depth_exceeded_raises(self) -> None:
        parent = Workflow(
            workflow_id="parent",
            name="Parent",
            max_nesting_depth=0,  # refuse any nested workflow_execution
            steps={
                "nested": WorkflowStep(
                    step_id="nested",
                    name="nested",
                    command_type="core.workflow_execution",
                    command_data={
                        "workflow_id": "leaf",
                        "workflow_name": "Leaf",
                        "workflow_steps": [
                            {
                                "step_id": "echo",
                                "name": "echo",
                                "command_type": "core.tool_execution",
                                "command_data": {
                                    "tool_name": "core.echo",
                                    "parameters": {"text": "x"},
                                },
                            }
                        ],
                    },
                )
            },
        )
        motet = _mock_motet()
        motet.metadata = {}
        motet.do = MagicMock()
        executor = WorkflowExecutor()
        with _stack():
            with pytest.raises(ValueError, match="nesting depth"):
                executor.execute_workflow(parent, motet)
        assert motet.do.call_count == 0

    def test_from_execution_data_isolates_steps(self) -> None:
        original = Workflow(
            workflow_id="self",
            name="Self",
            steps={
                "a": WorkflowStep(
                    step_id="a",
                    name="a",
                    command_type="core.tool_execution",
                    command_data={"tool_name": "core.echo", "parameters": {}},
                )
            },
        )
        data = original.to_execution_data()
        # Simulate registry fill-in path with workflow_steps=None
        data.workflow_steps = None
        frame1 = Workflow.from_execution_data(data, original_workflow=original)
        frame2 = Workflow.from_execution_data(data, original_workflow=original)
        assert frame1.steps["a"] is not frame2.steps["a"]
        assert frame1.steps["a"] is not original.steps["a"]
        frame1.steps["a"].requires_confirmation = True
        assert original.steps["a"].requires_confirmation is False


class TestOperatorPauseCancel:
    def test_cancel_paused_run_immediate(self) -> None:
        with _stack(), \
             patch(
                 f"{REDIS_MANAGER}.acquire_distributed_lock_sync",
                 return_value=_lock_mock(),
             ):
            cp = _checkpoint()
            store_workflow_checkpoint(cp)
            result = request_workflow_run_control(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=cp.workflow_run_id,
                action="cancel",
                principal_id="user-1",
            )
            assert result["status"] == "cancelled"
            assert result["applied"] is True
            loaded = load_workflow_checkpoint(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=cp.workflow_run_id,
            )
            assert loaded is not None
            assert loaded.status == WorkflowRunStatus.CANCELLED
            with pytest.raises(WorkflowResumeConflict):
                claim_workflow_run_for_resume(
                    tenant_id="tenant-a",
                    project_id="default",
                    workflow_run_id=cp.workflow_run_id,
                )

    def test_cancel_terminal_conflicts(self) -> None:
        with _stack():
            cp = _checkpoint(status=WorkflowRunStatus.COMPLETED)
            store_workflow_checkpoint(cp)
            with pytest.raises(WorkflowRunControlConflict, match="terminal"):
                request_workflow_run_control(
                    tenant_id="tenant-a",
                    project_id="default",
                    workflow_run_id=cp.workflow_run_id,
                    action="cancel",
                )

    def test_pause_running_writes_signal(self) -> None:
        with _stack():
            cp = _checkpoint(status=WorkflowRunStatus.RUNNING, pending_interactions=[])
            store_workflow_checkpoint(cp)
            result = request_workflow_run_control(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=cp.workflow_run_id,
                action="pause",
                reason="ops",
            )
            assert result["status"] == "pause_requested"
            signal = peek_workflow_run_control(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=cp.workflow_run_id,
            )
            assert signal is not None
            assert signal["action"] == "pause"
            assert signal["reason"] == "ops"

    def test_executor_honors_cancel_between_levels(self) -> None:
        call_count = {"n": 0}

        def fake_call(impl, data=None, **kwargs):
            call_count["n"] += 1
            # After first step, request cancel so level 2 never runs.
            if call_count["n"] == 1:
                request_workflow_run_control(
                    tenant_id="tenant-a",
                    project_id="default",
                    workflow_run_id=motet.metadata["workflow_run_id"],
                    action="cancel",
                )
            return {"status": "success", "data": {"n": call_count["n"]}}

        wf = Workflow(
            workflow_id="durable_demo",
            name="Durable",
            durable=True,
            steps={
                "a": WorkflowStep(
                    step_id="a",
                    name="a",
                    command_type="core.tool_execution",
                    command_data={"tool_name": "core.echo", "parameters": {"text": "a"}},
                ),
                "b": WorkflowStep(
                    step_id="b",
                    name="b",
                    command_type="core.tool_execution",
                    command_data={"tool_name": "core.echo", "parameters": {"text": "b"}},
                    dependencies=["a"],
                ),
            },
        )
        motet = _mock_motet()
        motet.metadata = {}
        motet.do = MagicMock(side_effect=fake_call)
        with _stack(), \
             patch(
                 f"{REDIS_MANAGER}.acquire_distributed_lock_sync",
                 return_value=_lock_mock(),
             ):
            result = WorkflowExecutor().execute_workflow(wf, motet)

        assert result["status"] == "cancelled"
        assert call_count["n"] == 1  # step b never executed
        assert "a" in result["completed_step_ids"]
        assert "b" in result["pending_step_ids"]

    def test_executor_honors_pause_as_operator_suspend(self) -> None:
        def fake_call(impl, data=None, **kwargs):
            request_workflow_run_control(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=motet.metadata["workflow_run_id"],
                action="pause",
            )
            return {"status": "success", "data": {"ok": True}}

        wf = Workflow(
            workflow_id="durable_pause",
            name="DurablePause",
            durable=True,
            steps={
                "a": WorkflowStep(
                    step_id="a",
                    name="a",
                    command_type="core.tool_execution",
                    command_data={"tool_name": "core.echo", "parameters": {"text": "a"}},
                ),
                "b": WorkflowStep(
                    step_id="b",
                    name="b",
                    command_type="core.tool_execution",
                    command_data={"tool_name": "core.echo", "parameters": {"text": "b"}},
                    dependencies=["a"],
                ),
            },
        )
        motet = _mock_motet()
        motet.metadata = {}
        motet.do = MagicMock(side_effect=fake_call)
        with _stack(), \
             patch(
                 f"{REDIS_MANAGER}.acquire_distributed_lock_sync",
                 return_value=_lock_mock(),
             ):
            result = WorkflowExecutor().execute_workflow(wf, motet)

        assert result["status"] == "suspended"
        assert result["suspend_reason"] == "operator"
        assert result["pending_interactions"] == []
        assert (
            peek_workflow_run_control(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=result["workflow_run_id"],
            )
            is None
        )

    def test_resume_operator_pause_continues(self) -> None:
        """Operator pause then kind=operator resume runs remaining Motet steps."""
        call_count = {"n": 0}
        def fake_call(impl, data=None, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                request_workflow_run_control(
                    tenant_id="tenant-a",
                    project_id="default",
                    workflow_run_id=motet.metadata["workflow_run_id"],
                    action="pause",
                )
            return {"status": "success", "data": {"n": call_count["n"]}}

        wf = Workflow(
            workflow_id="op_resume",
            name="OpResume",
            durable=True,
            steps={
                "a": WorkflowStep(
                    step_id="a",
                    name="a",
                    command_type="core.tool_execution",
                    command_data={"tool_name": "core.echo", "parameters": {"text": "a"}},
                ),
                "b": WorkflowStep(
                    step_id="b",
                    name="b",
                    command_type="core.tool_execution",
                    command_data={"tool_name": "core.echo", "parameters": {"text": "b"}},
                    dependencies=["a"],
                ),
            },
        )
        motet = _mock_motet()
        motet.metadata = {}
        motet.do = MagicMock(side_effect=fake_call)

        with _stack(), \
             patch(
                 f"{REDIS_MANAGER}.acquire_distributed_lock_sync",
                 return_value=_lock_mock(),
             ):
            paused = WorkflowExecutor().execute_workflow(wf, motet)
            assert paused["status"] == "suspended"
            assert paused["suspend_reason"] == "operator"
            run_id = paused["workflow_run_id"]
            # Control signal must be gone after the executor honors pause.
            assert (
                peek_workflow_run_control(
                    tenant_id="tenant-a", project_id="default", workflow_run_id=run_id
                )
                is None
            )
            claimed = claim_workflow_run_for_resume(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=run_id,
            )
            assert claimed is not None
            motet2 = _mock_motet()
            motet2.metadata = {}
            motet2.do = MagicMock(
                side_effect=lambda *a, **k: {"status": "success", "data": {"ok": True}}
            )
            result = WorkflowExecutor().resume_from_checkpoint(
                claimed, motet2, kind="operator"
            )

        assert result.get("status") == "completed"
        assert "b" in result["step_results"]
        assert motet2.do.call_count == 1

    def test_cancel_cascades_to_child(self) -> None:
        with _stack(), \
             patch(
                 f"{REDIS_MANAGER}.acquire_distributed_lock_sync",
                 return_value=_lock_mock(),
             ):
            child = _checkpoint(
                workflow_run_id="wfrun-child",
                parent_workflow_run_id="wfrun-parent",
            )
            parent = _checkpoint(
                workflow_run_id="wfrun-parent",
                child_workflow_run_id="wfrun-child",
                blocked_step_id="summarize",
                pending_interactions=[],
                suspend_reason=WorkflowSuspendReason.HANDBACK_TOOLS,
            )
            store_workflow_checkpoint(child)
            store_workflow_checkpoint(parent)
            result = request_workflow_run_control(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id="wfrun-parent",
                action="cancel",
            )
            assert result["status"] == "cancelled"
            assert result["child"]["status"] == "cancelled"
            loaded_child = load_workflow_checkpoint(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id="wfrun-child",
            )
            loaded_parent = load_workflow_checkpoint(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id="wfrun-parent",
            )
            assert loaded_child is not None
            assert loaded_parent is not None
            assert loaded_child.status == WorkflowRunStatus.CANCELLED
            assert loaded_parent.status == WorkflowRunStatus.CANCELLED

    def test_cancel_cascades_to_parent_blocked_on_child(self) -> None:
        with _stack(), \
             patch(
                 f"{REDIS_MANAGER}.acquire_distributed_lock_sync",
                 return_value=_lock_mock(),
             ):
            child = _checkpoint(
                workflow_run_id="wfrun-leaf",
                parent_workflow_run_id="wfrun-outer",
            )
            parent = _checkpoint(
                workflow_run_id="wfrun-outer",
                child_workflow_run_id="wfrun-leaf",
                blocked_step_id="nested",
                pending_interactions=[],
            )
            store_workflow_checkpoint(child)
            store_workflow_checkpoint(parent)
            result = request_workflow_run_control(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id="wfrun-leaf",
                action="cancel",
            )
            assert result["status"] == "cancelled"
            assert result["parent"]["status"] == "cancelled"
            loaded_parent = load_workflow_checkpoint(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id="wfrun-outer",
            )
            assert loaded_parent is not None
            assert loaded_parent.status == WorkflowRunStatus.CANCELLED

    def test_cancel_wins_over_prior_pause_signal(self) -> None:
        with _stack():
            cp = _checkpoint(status=WorkflowRunStatus.RUNNING, pending_interactions=[])
            store_workflow_checkpoint(cp)
            request_workflow_run_control(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=cp.workflow_run_id,
                action="pause",
            )
            request_workflow_run_control(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=cp.workflow_run_id,
                action="cancel",
            )
            # A later pause must not overwrite cancel.
            request_workflow_run_control(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=cp.workflow_run_id,
                action="pause",
            )
            signal = peek_workflow_run_control(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=cp.workflow_run_id,
            )
            assert signal is not None
            assert signal["action"] == "cancel"

    def test_cancel_running_wakes_registered_waiters(self) -> None:
        from motet.core.distributed.task_control import cancel_wake_key

        with _stack() as redis:
            cp = _checkpoint(
                status=WorkflowRunStatus.RUNNING,
                pending_interactions=[],
                task_id="task-wake",
            )
            store_workflow_checkpoint(cp)
            from motet.core.distributed.task_control import register_command_waiter

            # A waiter parked on the run (its cancel scope), under the run's tenant.
            register_command_waiter(cp.workflow_run_id, "transport-wf-1", tenant_id="tenant-a")
            result = request_workflow_run_control(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=cp.workflow_run_id,
                action="cancel",
            )
            assert result["status"] == "cancel_requested"
            assert peek_workflow_run_control(
                tenant_id="tenant-a",
                project_id="default",
                workflow_run_id=cp.workflow_run_id,
            )["action"] == "cancel"
            assert redis.lrange(cancel_wake_key("transport-wf-1", "tenant-a"), 0, -1)

    def test_by_task_index_lists_active_run(self) -> None:
        with _stack():
            cp = _checkpoint(
                status=WorkflowRunStatus.RUNNING,
                pending_interactions=[],
                task_id="task-bridge-1",
            )
            store_workflow_checkpoint(cp)
            listed = list_workflow_runs_for_task("task-bridge-1", cp.tenant_id)
            assert len(listed) == 1
            assert listed[0]["workflow_run_id"] == cp.workflow_run_id

            cp.status = WorkflowRunStatus.COMPLETED
            store_workflow_checkpoint(cp)
            assert list_workflow_runs_for_task("task-bridge-1", cp.tenant_id) == []


class TestWorkflowRunControlCommand:
    def test_control_command_pause_running(self) -> None:
        from motet.core.commands.builtin.workflow import workflow_run_control
        from motet.core.commands.command_data_classes import WorkflowRunControlData

        with _stack():
            cp = _checkpoint(status=WorkflowRunStatus.RUNNING, pending_interactions=[])
            store_workflow_checkpoint(cp)
            motet = _mock_motet()
            with patch(
                "motet.core.commands.builtin.workflow.get_motet_context",
                return_value=motet,
            ):
                result = workflow_run_control.__wrapped__(
                    WorkflowRunControlData(
                        workflow_run_id=cp.workflow_run_id,
                        action="pause",
                        reason="ops",
                    )
                )
            assert result["status"] == "pause_requested"
            assert result["action"] == "pause"

    def test_control_command_principal_mismatch(self) -> None:
        from motet.core.commands.builtin.workflow import workflow_run_control
        from motet.core.commands.command_data_classes import WorkflowRunControlData

        with _stack():
            cp = _checkpoint()
            store_workflow_checkpoint(cp)
            motet = _mock_motet(principal_id="other-user")
            with patch(
                "motet.core.commands.builtin.workflow.get_motet_context",
                return_value=motet,
            ):
                with pytest.raises(PermissionError, match="different principal"):
                    workflow_run_control.__wrapped__(
                        WorkflowRunControlData(
                            workflow_run_id=cp.workflow_run_id,
                            action="cancel",
                        )
                    )
