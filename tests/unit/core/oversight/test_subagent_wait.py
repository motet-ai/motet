"""
Motet - Sub-agent approval wait tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    A parent turn waiting on its sub-agents' approvals:

    - the fan-in so far and each sub-agent's result are sealed (no answer
      text in Valkey);
    - whichever finishes first (the parent suspending, or a decided
      sub-agent), exactly one side resumes the parent, once, and only after
      every waiting sub-agent finished;
    - the parent's resume rebuilds the spawn call's result from the kept
      results, in task order, and appends it to the history;
    - a decision on a sub-agent's request resumes the sub-agent (as the
      person, in its own conversation, held to its parent agent's rules).

Dependencies:
    - motet.core.orchestration.turn.subagent_wait; motet.core.oversight.approvals
    - tests.fixtures (MemoryRedis, KeyService, memory records)

Usage:
    pytest tests/unit/core/oversight/test_subagent_wait.py -q
"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import Any, List

import pytest

from motet.core.commands.builtin.tool import record_awaited_result
from motet.core.orchestration.turn import subagent_wait
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from motet.core.tools.tool_transcripts import ToolInvocation
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

PARENT = SimpleNamespace(tenant_id="acme", project_id="default", principal_id="ada", conversation_id="parent-c",
                         task_id="t1")


def _child(cid: str) -> SimpleNamespace:
    return SimpleNamespace(tenant_id="acme", project_id="default", principal_id="ada", conversation_id=cid)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    sealer = SyncEncryptedPayloadStore(service_name="sealed_record", redis_client=client, encryption_service=KeyService())
    monkeypatch.setattr("motet.core.privacy.sealed_record._store", lambda: sealer)
    monkeypatch.setattr(subagent_wait, "_redis", lambda: client)
    return client


def test_the_fan_in_and_results_are_sealed(redis: MemoryRedis) -> None:
    wait_id = subagent_wait.store_wait(PARENT, state={"results": [{"final_response": "Prices are 12 EUR"}, None],
                                                      "waiting": [{"index": 1, "child_conversation_id": "c2"}]})
    subagent_wait.record_child_result(_child("c2"), "c2", {"final_response": "Issue #7 opened",
                                                           "conversation_history": ["dropped"]})
    dump = json.dumps({k: str(v) for k, v in redis._data.items()})
    assert "12 EUR" not in dump and "Issue #7" not in dump
    assert subagent_wait.load_wait(PARENT, wait_id)["results"][0]["final_response"] == "Prices are 12 EUR"
    assert subagent_wait.child_results(PARENT, ["c2"]) == {"c2": {"final_response": "Issue #7 opened"}}


def test_the_parent_suspends_first_then_the_last_sub_agent_resumes_it(redis: MemoryRedis) -> None:
    assert subagent_wait.link_children(PARENT, wait_id="w1", parent_checkpoint_id="cp", child_cids=["c1", "c2"]) is False
    assert subagent_wait.record_child_result(_child("c1"), "c1", {"final_response": "a"}) is None  # c2 still waits
    link = subagent_wait.record_child_result(_child("c2"), "c2", {"final_response": "b"})
    assert link is not None and link["parent_checkpoint_id"] == "cp" and link["conversation_id"] == "parent-c"
    assert subagent_wait.record_child_result(_child("c2"), "c2", {"final_response": "b"}) is None  # never twice


def test_a_sub_agent_finishing_first_leaves_the_resume_to_the_parent(redis: MemoryRedis) -> None:
    assert subagent_wait.record_child_result(_child("c1"), "c1", {"final_response": "a"}) is None  # no link yet
    assert subagent_wait.link_children(PARENT, wait_id="w2", parent_checkpoint_id="cp", child_cids=["c1"]) is True


def test_the_resume_rebuilds_the_spawn_result_in_task_order(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.checkpoints import CheckpointKind, TurnCheckpoint
    from motet.core.orchestration.turn.runtime import resume
    from motet.core.types import Message, ToolCallRequest

    monkeypatch.setattr("motet.core.reasoning.reasoning_events.emit_reasoning_event", lambda *a, **k: None)
    wait_id = subagent_wait.store_wait(PARENT, state={
        "tasks": [{"instruction": "Find prices", "tools": []}, {"instruction": "Open an issue", "tools": []}],
        "results": [{"final_response": "Prices are 12 EUR", "stop_reason": "stop"}, {"suspended": True}],
        "child_cids": ["c1", "c2"], "child_ids": ["core.default.spawn-1", "core.default.spawn-2"], "brief_written": [], "parent_agent_id": "core.default", "undeclared": 0,
        "waiting": [{"index": 1, "child_conversation_id": "c2", "approval_id": "a1", "tool_names": ["x"]}],
    })
    subagent_wait.record_child_result(_child("c2"), "c2", {"final_response": "Issue #7 opened", "stop_reason": "stop"})
    checkpoint = TurnCheckpoint(checkpoint_kind=CheckpointKind.APPROVAL, tenant_id="acme", principal_id="ada",
                                project_id="default", spawn_wait_id=wait_id, spawn_tool_call_id="call_spawn")
    loop_data = SimpleNamespace(conversation_history=[], spawn_children=[], stream_key=None, tool_summaries=[],
                                current_iteration=2)
    memory = _Records(_waited())
    motet = SimpleNamespace(**vars(PARENT), artifact_store=None, stream_event=lambda *a, **k: None, memory=memory,
                            stack=SimpleNamespace(config=None), command_id="cmd")
    (obs,) = resume._finish_spawn_wait(motet, loop_data, checkpoint)
    assert obs["tool_call_id"] == "call_spawn" and obs["name"] == "core.spawn_agents"
    assert obs["content"].index("Prices are 12 EUR") < obs["content"].index("Issue #7 opened")
    assert loop_data.conversation_history[-1].content == obs["content"]
    # The call's record, which later turns' history is built from, holds the outcome in place of the wait.
    assert "spawn_waiting" not in memory.held["call_spawn"]["preview_observation"]
    assert memory.held["call_spawn"]["sub_agent_ids"] == ["c1", "c2"]

    # The result answers the call the model made, also one that named core.ask_agent.
    loop_data.conversation_history = [Message(role="assistant", content="", tool_calls_canonical=[
        ToolCallRequest(call_id="call_spawn", tool_name="core.ask_agent", arguments_json="{}")])]
    (obs,) = resume._finish_spawn_wait(motet, loop_data, checkpoint)
    assert obs["name"] == loop_data.conversation_history[-1].name == "core.ask_agent"
    # The step skipped the waiting call, so its display row is written when the answer arrives.
    row = loop_data.tool_summaries[-1]
    assert (row["tool_name"], row["status"], row["step"]) == ("core.ask_agent", "success", 2)
    assert "preview" not in row  # the result's text is the model's: a notice from Motet is not shown to the person


class _Records:
    """A conversation's tool records, one a call."""

    def __init__(self, *records: Any) -> None:
        self.held = {r.tool_call_id: r.model_dump(mode="json", exclude_none=True) for r in records}

    def recall_conversation(self, **_kwargs: Any) -> List[Any]:
        return [SimpleNamespace(id=key, metadata=value) for key, value in self.held.items()]

    def store_memory(self, *, metadata: Any, **_kwargs: Any) -> Any:
        self.held[metadata["tool_call_id"]] = metadata
        return {"id": metadata["tool_call_id"]}


def _waited(tool_name: str = "core.spawn_agents", arguments: str = "{}") -> ToolInvocation:
    return ToolInvocation(tool_name=tool_name, tool_call_id="call_spawn", status="success", task_id="t0",
                          arguments_json=arguments, conversation_id="parent-c", result_cut=True,
                          preview_observation='{"spawn_waiting": ...')


def _record_after(record: ToolInvocation, result: Any) -> Any:
    memory = _Records(record)
    motet = SimpleNamespace(**vars(PARENT), memory=memory, stack=SimpleNamespace(config=None), command_id="cmd")
    record_awaited_result(motet, tool_call_id="call_spawn", result=result)
    return ToolInvocation.model_validate(memory.held["call_spawn"])


@pytest.mark.parametrize("through_dispatcher", [False, True])
def test_a_waited_spawn_keeps_its_sub_agents_ids_for_later_turns(through_dispatcher: bool) -> None:
    rows = [{"task": "Read the reports. " * 30, "status": "success", "response": "ok", "child_conversation_id": cid}
            for cid in ("c1", "c2")]
    envelope = {"status": "success", "result": {"results": rows, "artifact_id": "art-1"}, "text": "1. " + "x" * 400}
    record = _waited()
    if through_dispatcher:
        record = _waited("core.tool_call", json.dumps({"tool_name": "core.spawn_agents", "parameters": {}}))
        envelope = {"status": "success", "result": envelope}
    after = _record_after(record, envelope)
    assert after.sub_agent_ids == ["c1", "c2"] and after.artifact_id == "art-1"
    assert "spawn_waiting" not in after.preview_observation
    assert after.task_id == "t0"  # still the call of the slice that made it, which the turn's row reads


def test_a_waited_ask_that_failed_is_recorded_as_an_error() -> None:
    after = _record_after(_waited("core.ask_agent"), {"status": "error", "error": "They declined.", "meta": {}})
    assert after.status.value == "error" and "They declined." in after.error_summary


def test_an_answer_to_a_call_with_no_record_changes_nothing() -> None:
    memory = _Records()
    record_awaited_result(SimpleNamespace(**vars(PARENT), memory=memory), tool_call_id="call_spawn", result={})
    assert memory.held == {}


def test_a_record_that_cannot_be_read_does_not_fail_the_resumed_turn() -> None:
    def unreachable(**_kwargs: Any) -> Any:
        raise ConnectionError("store unreachable")

    motet = SimpleNamespace(**vars(PARENT), memory=SimpleNamespace(recall_conversation=unreachable))
    record_awaited_result(motet, tool_call_id="call_spawn", result={})


def test_a_decision_on_a_sub_agents_request_resumes_the_sub_agent(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.oversight import approvals

    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda envelope, strict=False: None)
    monkeypatch.setattr("motet.core.workers.core_events.publish_core_event", lambda *a, **k: None)
    child = SimpleNamespace(tenant_id="acme", principal_id="ada", project_id="default", conversation_id="c2",
                            task_id="t1")
    calls = [{"tool_call_id": "call_1", "tool_name": "mcp.github.create_issue", "parameters": {"title": "x"}}]
    approval = approvals.request_approval(child, checkpoint_id="child-cp", calls=calls, gated_ids={"call_1"},
                                          agent_id="core.default", waits=approvals.Waits.SUBAGENT,
                                          root_conversation_id="parent-c")
    entry = redis.xrange(approvals.stream_key("acme"))[0]
    fields = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
              for k, v in entry[1].items()}
    approvals.write_requests(None, [approvals.row_from_request_event(entry[0], fields)])
    mine = approvals.get_approval_record().list("acme", principal_id="ada", conversation_id="parent-c")
    assert [a.approval_id for a in mine] == [approval.approval_id]  # the person sees it in the parent's chat
    started: List[Any] = []
    approvals.decide("acme", approval.approval_id, approvals.Decision.APPROVE, actor="lead", redis=redis,
                     start=started.append)
    (command,) = started
    assert command.get_command_type() == "core.resume_subagent"
    assert command.distributed_context.conversation_id == "c2" and command.data.checkpoint_id == "child-cp"
    assert command.distributed_context.metadata.get("parent_agent_id") == "core.default"


def test_the_parents_resume_is_a_root_command_even_inside_the_sub_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    started: List[Any] = []
    running = SimpleNamespace(task_id="child-task", conversation_id="c2", tenant_id="acme", principal_id="ada",
                              project_id="default", command_id="resume-subagent-cmd", trace_id="tr",
                              cancel_scopes=["child-task"])
    monkeypatch.setattr("motet.core.commands.decorator.get_motet_context", lambda: running)
    monkeypatch.setattr("motet.core.workers.invoker_context.get_current_command_id", lambda: "resume-subagent-cmd")
    monkeypatch.setattr("motet.core.distributed.task_control.register_live_task", lambda *a, **k: None)
    monkeypatch.setattr("motet.core.workers.command_invoker.new_global_invoker.start", started.append)
    task_id = subagent_wait.resume_parent({"wait_id": "w", "parent_checkpoint_id": "cp", "conversation_id": "parent-c",
                                           "tenant_id": "acme", "project_id": "default", "principal_id": "ada"})
    (command,) = started
    ctx = command.distributed_context
    assert ctx.parent_command_id is None and ctx.task_id == task_id != "child-task"
    assert ctx.conversation_id == "parent-c" and "child-task" not in (ctx.cancel_scopes or [])


def test_the_parents_resume_keeps_the_root_of_the_grant_it_carries(monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker refuses a command whose grant is rooted in none of its scopes (``root_mismatch``)."""
    from motet.core.security.user_grant_token import raw_grant
    from motet.core.workers.invoker_context import reset_current_user_grant, set_current_user_grant

    claims = {"tid": "acme", "sub": "ada", "root": "resume-subagent-cmd"}
    grant = "h." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".s"
    started: List[Any] = []
    monkeypatch.setattr("motet.core.distributed.task_control.register_live_task", lambda *a, **k: None)
    monkeypatch.setattr("motet.core.workers.command_invoker.new_global_invoker.start", started.append)
    token = set_current_user_grant(grant)
    try:
        subagent_wait.resume_parent({"parent_checkpoint_id": "cp", "conversation_id": "parent-c", "tenant_id": "acme",
                                     "project_id": "default", "principal_id": "ada"})
    finally:
        reset_current_user_grant(token)
    ctx = started[0].distributed_context
    assert raw_grant(ctx.user_grant) == grant and "resume-subagent-cmd" in ctx.cancel_scopes


def test_a_sub_agents_own_loop_resumes_as_a_sub_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    started: List[Any] = []
    monkeypatch.setattr("motet.core.distributed.task_control.register_live_task", lambda *a, **k: None)
    monkeypatch.setattr("motet.core.workers.command_invoker.new_global_invoker.start", started.append)
    subagent_wait.resume_parent({"parent_checkpoint_id": "cp", "conversation_id": "c2", "tenant_id": "acme",
                                 "project_id": "default", "principal_id": "ada", "subagent": "1"})
    assert started[0].get_command_type() == "core.resume_subagent" and started[0].data.checkpoint_id == "cp"
