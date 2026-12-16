"""
Motet - Workflow step approval tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    A workflow step whose tool needs approval:

    - pauses its run as a confirmation and opens an approval request
      (``waits: workflow``); approved for the resumed task, it runs and is
      not paused again;
    - a step its author marked ``requires_confirmation`` may be confirmed
      by the person running the workflow as well as the approvers;
    - a decision resumes the run on its own, or the chat turn that waits
      on it (found by the paused steps' ids), with the decision;
    - a chat turn waits on its workflow's approval; a sub-agent's does not.

Dependencies:
    - motet.core.workflow (executor, checkpoint); motet.core.oversight
    - tests.fixtures (MemoryRedis, KeyService, memory records)

Usage:
    pytest tests/unit/core/oversight/test_workflow_approvals.py -q
"""

from __future__ import annotations

import importlib
import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.commands.builtin import tool as _tool_commands  # noqa: F401  (registers core.tool_execution)
from motet.core.oversight import approvals, tool_policy
from motet.core.oversight.tool_policy import Effect, ToolRule
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from motet.core.workflow import Workflow, WorkflowStep
from motet.core.workflow.checkpoint import load_workflow_checkpoint
from motet.core.workflow.executor import WorkflowExecutor
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    from motet.core.distributed import redis_manager
    from tests.fixtures.memory_redis import AsyncMemoryRedis

    client = MemoryRedis()
    sealer = SyncEncryptedPayloadStore(service_name="sealed_record", redis_client=client, encryption_service=KeyService())
    monkeypatch.setattr("motet.core.privacy.sealed_record._store", lambda: sealer)
    monkeypatch.setattr(redis_manager.UnifiedRedisManager, "get_sync_client", lambda self, client_id="default": client)
    monkeypatch.setattr(redis_manager.UnifiedRedisManager, "get_client",
                        lambda self, client_id="default": AsyncMemoryRedis(client))
    for name in ("get_sync_redis_client", "get_portal_redis_client"):
        monkeypatch.setattr(f"motet.core.distributed.redis_manager.{name}", lambda *_a, **_k: client)
    monkeypatch.setattr(tool_policy, "_redis", lambda: client)
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda envelope, strict=False: None)
    monkeypatch.setattr("motet.core.workers.core_events.publish_core_event", lambda *a, **k: None)
    tool_policy.forget_cache()
    client.hset(tool_policy.policy_key("acme"), mapping={"rules": json.dumps([ToolRule(
        rule_id="r", tenant_id="acme", tool="mcp.github.*", effect=Effect.APPROVE).to_json()])})
    return client


def _motet(task_id: str = "t1") -> Any:
    from unittest.mock import MagicMock

    motet = MagicMock()
    motet.tenant_id, motet.project_id, motet.principal_id = "acme", "default", "ada"
    motet.task_id, motet.conversation_id, motet.metadata, motet.stream_key = task_id, "", {}, None
    motet._command = SimpleNamespace(distributed_context=SimpleNamespace(metadata={}))
    motet.do = MagicMock(return_value={"status": "success", "data": {"ok": True}})
    return motet


def _workflow(**step: Any) -> Workflow:
    return Workflow(workflow_id="issues", name="Issues", steps={"open": WorkflowStep(
        step_id="open", name="open", command_type="core.tool_execution",
        command_data={"tool_name": "mcp.github.create_issue", "parameters": {"title": "Broken"}}, **step)})


def _ingested(redis: MemoryRedis) -> approvals.Approval:
    entry = redis.xrange(approvals.stream_key("acme"))[-1]
    fields = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
              for k, v in entry[1].items()}
    approvals.write_requests(None, [approvals.row_from_request_event(entry[0], fields)])
    approval_id = fields["approval_id"]
    found = approvals.get_approval_record().get("acme", approval_id)
    assert found is not None
    return found


def test_a_gated_step_pauses_its_run_and_runs_once_approved(redis: MemoryRedis) -> None:
    executor = WorkflowExecutor()
    motet = _motet()
    paused = executor.execute_workflow(_workflow(), motet)
    assert paused["suspend_reason"] == "confirmation" and motet.do.call_count == 0
    assert paused["approval"]["tool_names"] == ["mcp.github.create_issue"]
    approval = _ingested(redis)
    assert (approval.waits, approval.workflow_run_id, approval.deciders) == (
        "workflow", paused["workflow_run_id"], approvals.Deciders.APPROVERS.value)
    assert not approvals.can_decide(approval, principal_id="ada", own_tenant_admin=False)

    started: List[Any] = []
    decided = approvals.decide("acme", approval.approval_id, approvals.Decision.APPROVE, actor="lead", redis=redis,
                               start=started.append)
    (command,) = started
    assert command.get_command_type() == "core.resume_workflow"
    assert (command.data.kind, command.data.decision, command.data.workflow_run_id) == (
        "confirmation", "approve", paused["workflow_run_id"])
    checkpoint = load_workflow_checkpoint(tenant_id="acme", project_id="default",
                                          workflow_run_id=paused["workflow_run_id"])
    resumed = _motet(task_id=str(decided.resume_task_id))
    result = executor.resume_from_checkpoint(checkpoint, resumed, kind="confirmation", decision="approve")
    assert result.get("status") == "completed" and resumed.do.call_count == 1  # approved: not paused again


def test_a_paused_level_checks_its_steps_once(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.oversight import call_gate

    checks: List[Any] = []
    real = call_gate.gate_calls

    def counted(*args: Any, **kwargs: Any) -> Any:
        checks.append(args[0])
        return real(*args, **kwargs)

    monkeypatch.setattr(call_gate, "gate_calls", counted)
    paused = WorkflowExecutor().execute_workflow(_workflow(), _motet())
    assert paused["suspend_reason"] == "confirmation" and len(checks) == 1  # the request reuses the level's check
    assert _ingested(redis).deciders == approvals.Deciders.APPROVERS.value


def test_a_step_its_author_asked_to_confirm_may_be_confirmed_by_the_person(redis: MemoryRedis) -> None:
    redis.delete(tool_policy.policy_key("acme"))
    tool_policy.forget_cache()
    paused = WorkflowExecutor().execute_workflow(_workflow(requires_confirmation=True), _motet())
    assert paused["suspend_reason"] == "confirmation"
    approval = _ingested(redis)
    assert approval.deciders == approvals.Deciders.PERSON_OR_APPROVERS.value
    assert approvals.can_decide(approval, principal_id="ada", own_tenant_admin=False)
    assert not approvals.can_decide(approval, principal_id="bob", own_tenant_admin=False)


def test_a_decision_resumes_the_turn_waiting_on_the_run(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    paused = WorkflowExecutor().execute_workflow(_workflow(), _motet())
    approval = _ingested(redis)
    interaction = paused["pending_interactions"][0]["interaction_id"]
    monkeypatch.setattr("motet.core.checkpoints.find_checkpoint_id_by_tool_call",
                        lambda **kw: "turn-cp" if kw["tool_call_id"] == interaction else None)
    started: List[Any] = []
    approvals.decide("acme", approval.approval_id, approvals.Decision.REJECT, actor="lead", note="Not now",
                     redis=redis, start=started.append)
    (command,) = started
    assert command.get_command_type() == "core.resume_agent_turn" and command.data.checkpoint_id == "turn-cp"
    (obs,) = command.data.observations
    assert (obs["tool_call_id"], obs["decision"]) == (interaction, "reject") and "Not now" in obs["content"]


def test_a_chat_turn_waits_on_its_workflows_approval_and_a_sub_agent_does_not() -> None:
    from motet.core.workflow.checkpoint import WorkflowSuspendNotConsumable

    agentic_loop = importlib.import_module("motet.core.reasoning.react.agentic_loop")
    nested = {"workflow_run_id": "wfrun-1", "suspend_reason": "confirmation", "pending_tool_calls": [],
              "approval": {"approval_id": "a1", "tool_names": ["mcp.github.create_issue"]},
              "pending_interactions": [{"interaction_id": "confirm-1", "kind": "confirmation", "step_id": "open",
                                        "tool_name": "mcp.github.create_issue", "parameters": {"title": "x"}}]}
    motet = SimpleNamespace(tenant_id="acme", project_id="default", conversation_id="c1")
    chat = SimpleNamespace(agent_id="core.default", parent_agent_id=None, handback_tools=None, inject_meta_tools=True)
    intent = agentic_loop._suspend_for_nested_workflow(motet, chat, nested, "", 1, {}, [])
    assert intent["nested"]["pending_tool_calls"] == [
        {"tool_call_id": "confirm-1", "tool_name": "mcp.github.create_issue", "parameters": {"title": "x"}}]
    sub_agent = SimpleNamespace(**{**vars(chat), "parent_agent_id": "core.default"})
    with pytest.raises(WorkflowSuspendNotConsumable):
        agentic_loop._suspend_for_nested_workflow(motet, sub_agent, nested, "", 1, {}, [])


def test_the_turn_resume_answers_the_workflows_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.orchestration.turn.runtime import resume

    seen: Dict[str, Any] = {}
    monkeypatch.setattr(resume, "_resume_nested_workflow_turn", lambda **kw: seen.update(kw) or "resumed")
    out = resume._resume_nested_workflow_confirmation(
        motet=None, data=None, checkpoint=SimpleNamespace(workflow_run_id="wfrun-1"), checkpoint_id="cp",
        observations_by_id={"confirm-1": {"content": "approved", "decision": "approve",
                                          "edited_parameters": {"title": "Fixed"}}})
    assert out == "resumed" and seen["confirmation"] is True
    assert seen["observations_by_id"]["confirm-1"]["edited_parameters"] == {"title": "Fixed"}


def test_a_workflow_paused_for_approval_is_found_through_core_tool_call() -> None:
    from motet.core.reasoning.react.loop_execution import paused_workflow_result

    paused = {"status": "suspended", "suspended": True, "workflow_run_id": "wfrun-1", "suspend_reason": "confirmation",
              "approval": {"approval_id": "a1"}}
    wrapped = {"result": {"status": "success", "result": paused, "meta": {"kind": "workflow"}}}
    assert paused_workflow_result("core.tool_call", wrapped) == paused
    assert paused_workflow_result("workflow_user.acme.x", paused) == paused
    elicit = {**paused, "suspend_reason": "elicitation", "approval": None}
    assert paused_workflow_result("core.tool_call", {"result": {"result": elicit}}) is None  # stays a plain result
    assert paused_workflow_result("core.web_search", wrapped) is None


def test_a_turn_waiting_on_its_workflows_approval_is_checkpointed(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.orchestration.turn.runtime import persist
    from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData

    stored: List[Any] = []
    monkeypatch.setattr("motet.core.checkpoints.store_turn_checkpoint", stored.append)
    data = AgenticLoopData(input="hi", conversation_history=[], max_iterations=5, remaining_iterations=4,
                           agent_id="core.default", handback_tool_names=["client.tool"])
    motet = SimpleNamespace(tenant_id="acme", project_id="default", principal_id="ada", task_id="t1",
                            conversation_id="c1", stream_event=lambda *a, **k: None, _command=None)
    nested = {"workflow_run_id": "wfrun-1", "suspend_reason": "confirmation",
              "approval": {"approval_id": "a1", "tool_names": ["mcp.github.create_issue"], "notice": "n"},
              "pending_tool_calls": [{"tool_call_id": "confirm-1", "tool_name": "mcp.github.create_issue",
                                      "parameters": {"title": "x"}}],
              "pending_interactions": [{"interaction_id": "confirm-1", "kind": "confirmation"}],
              "nested_workflow_tool_call_id": "call_wf", "nested_workflow_tool_name": "core.tool_call"}
    result = persist._materialize_nested_workflow(motet, data, {"nested": nested, "content": "", "iterations_used": 1})
    (checkpoint,) = stored
    assert result["suspended"] and result["approval"]["approval_id"] == "a1"
    assert checkpoint.suspend_reason == "confirmation" and checkpoint.workflow_run_id == "wfrun-1"
    assert "mcp.github.create_issue" in (checkpoint.handback_tool_names or [])


def test_a_resumed_runs_step_result_reads_as_its_outcome() -> None:
    from motet.core.reasoning.react.loop_observations import format_workflow_steps

    text = format_workflow_steps({"workflow_name": "Clock now", "step_results": {"time": {
        "tool_name": "core.current_time", "executed": True, "tool_outcome": {"status": "success"},
        "result": {"status": "success", "result": {"iso_utc": "2026-10-26T01:55:55Z"}}}}})
    assert "✅ **time**" in text and "Unknown error" not in text and "core.current_time" in text
