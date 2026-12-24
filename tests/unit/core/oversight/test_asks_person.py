"""
Motet - A tool that asks the person: the approval gate and core.tool_execution

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    A tool registered with ``asks_person`` (``core.schedule_command``):

    - the gate holds every call for the person (``Deciders.PERSON``), and
      for the person then the approvers when a rule says ``approve``;
    - a rule that names the tool and allows it turns the ask off; a group
      or ``*`` rule does not;
    - in a schedule's fire nobody is asked: the call does not wait, and
      ``core.tool_execution`` refuses it, even with an approval;
    - elsewhere ``core.tool_execution`` runs it only with the person's
      approval of those very arguments in its task, read as the tool's
      schema reads them, so a call approved as the model wrote it runs
      when ``core.tool_call`` hands it over validated;
    - the card's notice for it is not a device command's.

Dependencies:
    - motet.core.oversight.call_gate (the gate and ``asks_person``)
    - motet.core.commands.builtin.tool (``enforce_tool_policy``)
    - motet.core.reasoning.react.agentic_loop (the loop's gate)

Usage:
    pytest tests/unit/core/oversight/test_asks_person.py -q
"""

from __future__ import annotations

import importlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.distributed.task_control import SCHEDULE_FIRE_SCOPE_PREFIX
from motet.core.oversight import approvals, tool_policy
from motet.core.oversight.approvals import Deciders
from motet.core.oversight.call_gate import CallContext, asks_person, gate_calls
from motet.core.oversight.tool_policy import Effect, ToolRule
from tests.fixtures.memory_redis import MemoryRedis

TOOL = "core.schedule_command"
PARAMS = {"command_type": "core.agent_turn", "schedule_type": "recurring", "cron_expression": "0 9 * * *",
          "command_data": {"messages": [{"role": "user", "content": "Daily summary"}]}}


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: client)
    monkeypatch.setattr(tool_policy, "_redis", lambda: client)
    tool_policy.forget_cache()
    return client


def _rules(redis: MemoryRedis, *rules: ToolRule) -> None:
    redis.hset(tool_policy.policy_key("acme"), mapping={"rules": json.dumps([r.to_json() for r in rules])})
    tool_policy.forget_cache()


def _rule(tool: str, effect: Effect) -> ToolRule:
    return ToolRule(rule_id=tool, tenant_id="acme", tool=tool, effect=effect)


def _ctx(**over: Any) -> CallContext:
    return CallContext(**{"tenant_id": "acme", "principal_id": "ada", "conversation_id": "c1",
                          "project_id": "default", "agent_id": "core.default", **over})


def _calls() -> List[Dict[str, Any]]:
    return [{"tool_call_id": "a", "tool_name": TOOL, "parameters": PARAMS},
            {"tool_call_id": "b", "tool_name": "core.web_search", "parameters": {"query": "q"}}]


def _motet(task_id: str = "t1", *, fire: bool = False) -> Any:
    scopes = [f"{SCHEDULE_FIRE_SCOPE_PREFIX}s1:abc"] if fire else []
    return SimpleNamespace(tenant_id="acme", project_id="default", principal_id="ada", task_id=task_id,
                           conversation_id="c1", cancel_scopes=scopes,
                           _command=SimpleNamespace(distributed_context=SimpleNamespace(metadata={"agent_id": "core.default"})))


def _approve(redis: MemoryRedis, task_id: str = "t1") -> None:
    redis.set(approvals.decided_key("acme", task_id), json.dumps([
        {"tool_name": TOOL, "arguments_hash": approvals.approval_arguments_hash(TOOL, PARAMS), "approval_id": "ap1"}]))


def test_schedule_command_is_registered_asking_the_person() -> None:
    import motet.core.tools  # noqa: F401
    from motet.core.tools.registry import registry

    assert registry.get(TOOL).asks_person
    assert not registry.get("core.web_search").asks_person


def test_the_gate_waits_for_the_person_then_the_approvers_when_a_rule_says_so(redis: MemoryRedis) -> None:
    never = lambda _tool, _params: False  # noqa: E731
    gated = gate_calls(_calls(), _ctx(), approved=never)
    assert gated.ids == ["a"] and gated.deciders() is Deciders.PERSON and gated.notes == {}
    _rules(redis, _rule(TOOL, Effect.APPROVE))
    assert gate_calls(_calls(), _ctx(), approved=never).deciders() is Deciders.PERSON_THEN_APPROVERS
    assert gate_calls(_calls(), _ctx(), approved=lambda tool, _p: tool == TOOL).ids == []  # approved for the task
    _rules(redis, _rule(TOOL, Effect.DENY))
    assert gate_calls(_calls(), _ctx(), approved=never).ids == []  # refused where it runs


def test_only_a_rule_naming_the_tool_turns_the_ask_off(redis: MemoryRedis) -> None:
    rules = lambda: tool_policy.tenant_rules("acme")  # noqa: E731
    for wide in ("*", "core.*"):
        _rules(redis, _rule(wide, Effect.ALLOW))
        assert asks_person(TOOL, rules(), params=PARAMS, project_id="default", agent_id="core.default")
    _rules(redis, _rule(TOOL, Effect.ALLOW))
    assert not asks_person(TOOL, rules(), params=PARAMS, project_id="default", agent_id="core.default")
    # A rule for another agent or project leaves the ask on here.
    _rules(redis, ToolRule(rule_id="r", tenant_id="acme", tool=TOOL, effect=Effect.ALLOW, agent_id="core.other"))
    assert asks_person(TOOL, rules(), params=PARAMS, project_id="default", agent_id="core.default")
    # An allow beside a stricter rule does not turn it off.
    _rules(redis, _rule(TOOL, Effect.ALLOW), ToolRule(rule_id="s", tenant_id="acme", tool="core.*", effect=Effect.APPROVE))
    assert asks_person(TOOL, rules(), params=PARAMS, project_id="default", agent_id="core.default")


def test_in_a_fire_the_call_does_not_wait(redis: MemoryRedis) -> None:
    assert gate_calls(_calls(), _ctx(person_can_wait=False), approved=lambda *_a: False).ids == []
    agentic_loop = importlib.import_module("motet.core.reasoning.react.agentic_loop")
    chat = SimpleNamespace(agent_id="core.default", parent_agent_id=None, handback_tools=None, inject_meta_tools=True, mentions=None)
    assert agentic_loop._approval_gate(_motet(), chat, _calls()).ids == ["a"]
    assert agentic_loop._approval_gate(_motet(fire=True), chat, _calls()).ids == []


def test_tool_execution_runs_it_only_with_the_persons_approval_and_never_in_a_fire(redis: MemoryRedis) -> None:
    from motet.core.commands.builtin.tool import ToolPolicyRefused, enforce_tool_policy

    with pytest.raises(ToolPolicyRefused, match="asks the person"):
        enforce_tool_policy(_motet(), TOOL, PARAMS)
    _approve(redis)
    enforce_tool_policy(_motet(), TOOL, PARAMS)
    with pytest.raises(ToolPolicyRefused, match="asks the person"):
        enforce_tool_policy(_motet(), TOOL, {**PARAMS, "cron_expression": "0 10 * * *"})  # other arguments
    with pytest.raises(ToolPolicyRefused, match="scheduled run"):
        enforce_tool_policy(_motet(fire=True), TOOL, PARAMS)  # a fire: nobody to ask, whatever was approved
    _rules(redis, _rule(TOOL, Effect.ALLOW))
    enforce_tool_policy(_motet("t9", fire=True), TOOL, PARAMS)  # allowed by name: no ask anywhere
    _rules(redis, _rule(TOOL, Effect.DENY))
    with pytest.raises(ToolPolicyRefused, match="does not allow"):
        enforce_tool_policy(_motet(), TOOL, PARAMS)


def test_a_call_approved_as_written_runs_through_core_tool_call(redis: MemoryRedis) -> None:
    """``core.tool_call`` hands its target the arguments its schema validated (defaults filled in); the person
    approved the ones the model wrote. Both are bound to the same hash, so the approved call runs."""
    import motet.core.tools  # noqa: F401  (registers the built-ins on the shared registry)
    from motet.core.commands.builtin.tool import ToolPolicyRefused, enforce_tool_policy
    from motet.core.tools.call_checks import schema_arguments
    from motet.core.tools.registry import registry

    tool = "core.workflow_builder"
    written = {"mode": "register", "workflow_id": "bing_search", "yaml": "workflow_id: bing_search\n",
               "replace": False, "shared": False}
    validated = schema_arguments(registry, tool, written)
    assert set(validated) > set(written)  # the schema fills in what the model left out
    approved, outer = approvals.call_target({"tool_name": "core.tool_call",
                                             "parameters": {"tool_name": tool, "parameters": written}})
    assert approved == tool
    redis.set(approvals.decided_key("acme", "t1"), json.dumps([
        {"tool_name": tool, "arguments_hash": approvals.approval_arguments_hash(tool, outer), "approval_id": "ap1"}]))

    enforce_tool_policy(_motet(), tool, validated)  # through core.tool_call
    enforce_tool_policy(_motet(), tool, written)  # called directly
    with pytest.raises(ToolPolicyRefused, match="asks the person"):
        enforce_tool_policy(_motet(), tool, {**validated, "workflow_id": "other"})  # other arguments


def test_the_card_does_not_call_it_a_command_on_the_device() -> None:
    now = datetime.now(timezone.utc)
    approval = approvals.Approval(approval_id="ap1", tenant_id="acme", principal_id="ada", checkpoint_id="k",
                                  created_at=now, expires_at=now, tool_names=(TOOL,), deciders=Deciders.PERSON.value)
    frame = approvals.approval_frame(approval, {})
    assert frame["notice"] == approvals.NOTICE_PERSON_CALL and frame["you_decide"]
    assert frame["choices"] == ["approve", "reject"]
    device = approvals.approval_frame(approval, {"a": {"device_id": "d1", "suggested_patterns": []}})
    assert device["notice"] == approvals.NOTICE_PERSON
