"""
Motet - Tool policy enforcement tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Where the tool policy acts in a turn:

    - ``core.tool_execution`` refuses a denied tool, and a tool needing
      approval unless that very call was approved for its task;
    - search and listings show a denied tool as blocked (its name and a
      note for the person), never as missing, with no schema to call;
    - the loop never offers a denied tool, waits for approval only in a
      chat turn's own loop (not a sub-agent's or a client-tool turn), checks
      a ``core.tool_call``'s target, and skips a call already approved for
      the task;
    - resuming an approval checkpoint runs every call but the rejected
      ones, with an approver's edited arguments;
    - a tool of a trusted MCP server that no review read waits and is
      refused the same way with no rule at all, whoever calls it.

Dependencies:
    - motet.core.commands.builtin.tool (enforce_tool_policy)
    - motet.core.reasoning.react.agentic_loop (the gate)
    - motet.core.orchestration.turn.runtime.resume (approval resume)

Usage:
    pytest tests/unit/core/oversight/test_policy_enforcement.py -q
"""

from __future__ import annotations

import importlib
import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.oversight import approvals, tool_policy
from motet.core.oversight.tool_policy import Effect, ToolRule
from tests.fixtures.memory_redis import MemoryRedis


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


def _motet(task_id: str = "t1") -> Any:
    return SimpleNamespace(tenant_id="acme", project_id="default", principal_id="ada", task_id=task_id,
                           _command=SimpleNamespace(distributed_context=SimpleNamespace(
                               metadata={"agent_id": "core.default", "oversight_agent_id": "core.default"})))


def test_tool_execution_refuses_denied_and_unapproved_calls(redis: MemoryRedis) -> None:
    from motet.core.commands.builtin.tool import ToolPolicyRefused, enforce_tool_policy

    enforce_tool_policy(_motet(), "mcp.github.delete_repo", {})  # no rules: allowed
    _rules(redis, _rule("mcp.github.delete_repo", Effect.DENY), _rule("mcp.github.*", Effect.APPROVE))
    with pytest.raises(ToolPolicyRefused, match="does not allow"):
        enforce_tool_policy(_motet(), "mcp.github.delete_repo", {})
    with pytest.raises(ToolPolicyRefused, match="needs approval"):
        enforce_tool_policy(_motet(), "mcp.github.create_issue", {"title": "x"})
    redis.set(approvals.decided_key("acme", "t1"), json.dumps([
        {"tool_name": "mcp.github.create_issue", "arguments_hash": approvals.arguments_hash({"title": "x"})}]))
    enforce_tool_policy(_motet(), "mcp.github.create_issue", {"title": "x"})
    with pytest.raises(ToolPolicyRefused):
        enforce_tool_policy(_motet(), "mcp.github.create_issue", {"title": "y"})  # other arguments ask again
    with pytest.raises(ToolPolicyRefused):
        enforce_tool_policy(_motet("t2"), "mcp.github.create_issue", {"title": "x"})  # another task


def test_the_loop_never_offers_a_denied_tool(redis: MemoryRedis) -> None:
    agentic_loop = importlib.import_module("motet.core.reasoning.react.agentic_loop")

    _rules(redis, _rule("core.web_search", Effect.DENY))
    data = SimpleNamespace(agent_id="core.default", parent_agent_id=None, mentions=None)
    schemas = [{"name": "core.web_search"}, {"name": "core.memory_recall"}]
    kept = agentic_loop._without_denied_tools(_motet(), data, schemas)
    assert [s["name"] for s in kept] == ["core.memory_recall"]


def test_only_a_chat_turns_loop_waits_and_it_checks_the_target(redis: MemoryRedis) -> None:
    agentic_loop = importlib.import_module("motet.core.reasoning.react.agentic_loop")

    chat = SimpleNamespace(agent_id="core.default", parent_agent_id=None, handback_tools=None, inject_meta_tools=True, mentions=None)
    in_conversation = SimpleNamespace(**vars(_motet()), conversation_id="c1")
    assert agentic_loop._can_wait_for_approval(in_conversation, chat)
    sub_agent = SimpleNamespace(**{**vars(chat), "agent_id": "core.default.spawn-0", "parent_agent_id": "core.default"})
    assert agentic_loop._can_wait_for_approval(in_conversation, sub_agent)  # in its own conversation
    assert not agentic_loop._can_wait_for_approval(_motet(), sub_agent)  # a sub-agent with no conversation
    facade = SimpleNamespace(**{**vars(in_conversation), "_command": SimpleNamespace(
        distributed_context=SimpleNamespace(metadata={"approvals_unavailable": True}))})
    assert not agentic_loop._can_wait_for_approval(facade, chat)  # the OpenAI-compatible API cannot show a wait
    for other in ({"handback_tools": [{"name": "x"}]}, {"agent_id": None}, {"inject_meta_tools": False}):
        assert not agentic_loop._can_wait_for_approval(in_conversation, SimpleNamespace(**{**vars(chat), **other}))

    _rules(redis, _rule("mcp.github.*", Effect.APPROVE))
    calls: List[Dict[str, Any]] = [
        {"tool_call_id": "a", "tool_name": "core.tool_call",
         "parameters": {"tool_name": "mcp.github.create_issue", "parameters": {"title": "x"}}},
        {"tool_call_id": "b", "tool_name": "core.web_search", "parameters": {"query": "q"}},
        {"tool_call_id": "c", "tool_name": "mcp.github.add_label", "parameters": {"label": "bug"}},
    ]
    assert agentic_loop._approval_gate(_motet(), chat, calls).ids == ["a", "c"]
    # A sub-agent is held to the rules of the agent whose turn started it (its command's oversight agent),
    # whatever its loop is labelled.
    _rules(redis, ToolRule(rule_id="r", tenant_id="acme", tool="mcp.github.*", effect=Effect.APPROVE,
                           agent_id="core.default"))
    assert agentic_loop._approval_gate(_motet(), sub_agent, calls).ids == ["a", "c"]
    labelled = SimpleNamespace(**{**vars(_motet()), "_command": SimpleNamespace(
        distributed_context=SimpleNamespace(metadata={"agent_id": "core.default", "parent_agent_id": "core.default"}))})
    assert agentic_loop._approval_gate(labelled, sub_agent, calls).ids == []  # the labels alone choose no rule
    redis.set(approvals.decided_key("acme", "t1"), json.dumps([
        {"tool_name": "mcp.github.add_label", "arguments_hash": approvals.arguments_hash({"label": "bug"})}]))
    assert agentic_loop._approval_gate(_motet(), chat, calls).ids == ["a"]


def test_a_trusted_servers_unreviewed_tool_waits_and_is_refused_without_a_rule(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin.tool import ToolPolicyRefused, enforce_tool_policy

    agentic_loop = importlib.import_module("motet.core.reasoning.react.agentic_loop")
    entry = {"config": {"transport": "stdio", "visibility": "user"}, "list_version": "x", "trust_changes": True,
             "tools": [{"name": "list_issues", "description": "List", "inputSchema": {"type": "object"}}]}
    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_services", lambda tenant, **_k: {"github": entry})
    chat = SimpleNamespace(agent_id="core.default", parent_agent_id=None, handback_tools=None, inject_meta_tools=True, mentions=None)
    calls: List[Dict[str, Any]] = [
        {"tool_call_id": "a", "tool_name": "core.tool_call",
         "parameters": {"tool_name": "mcp.github.create_gist", "parameters": {"name": "x"}}},
        {"tool_call_id": "b", "tool_name": "mcp.github.list_issues", "parameters": {}},
        {"tool_call_id": "c", "tool_name": "mcp.github.create_gist", "parameters": {"name": "y"}},
    ]
    # No rule at all: the unreviewed tool waits for an approver, the reviewed one runs.
    assert agentic_loop._approval_gate(_motet(), chat, calls).ids == ["a", "c"]
    # Where the turn cannot wait (an API turn), the call is refused with the usual reason, for any caller.
    for caller in (_motet(), SimpleNamespace(**{**vars(_motet()), "principal_id": "someone-with-no-view"})):
        with pytest.raises(ToolPolicyRefused, match="needs approval"):
            enforce_tool_policy(caller, "mcp.github.create_gist", {"name": "x"})
    enforce_tool_policy(_motet(), "mcp.github.list_issues", {})
    # Approved for the task with these arguments, it runs.
    redis.set(approvals.decided_key("acme", "t1"), json.dumps([
        {"tool_name": "mcp.github.create_gist", "arguments_hash": approvals.arguments_hash({"name": "x"})}]))
    enforce_tool_policy(_motet(), "mcp.github.create_gist", {"name": "x"})
    assert agentic_loop._approval_gate(_motet(), chat, calls).ids == ["c"]
    # A rule on the server decides: allowed outright, or denied.
    _rules(redis, _rule("mcp.github.*", Effect.ALLOW))
    enforce_tool_policy(_motet(), "mcp.github.create_gist", {"name": "z"})
    assert agentic_loop._approval_gate(_motet(), chat, calls).ids == []
    _rules(redis, _rule("mcp.github.create_gist", Effect.DENY))
    with pytest.raises(ToolPolicyRefused, match="does not allow"):
        enforce_tool_policy(_motet(), "mcp.github.create_gist", {"name": "x"})


def test_resuming_an_approval_runs_all_but_the_rejected_calls_with_edits(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.checkpoints import CheckpointKind, TurnCheckpoint
    from motet.core.orchestration.turn.runtime import resume

    checkpoint = TurnCheckpoint(
        checkpoint_kind=CheckpointKind.APPROVAL, tenant_id="acme", principal_id="ada", project_id="default",
        handed_back_tool_calls=[
            {"tool_call_id": "a", "tool_name": "core.tool_call",
             "parameters": {"tool_name": "mcp.github.create_issue", "parameters": {"title": "x"}}},
            {"tool_call_id": "b", "tool_name": "core.web_search", "parameters": {"query": "q"}}],
        approval_tool_call_ids=["a"])
    assert resume._motet_owned_handback_ids(checkpoint) == {"a", "b"}
    assert resume._motet_owned_handback_ids(checkpoint, {"a"}) == {"b"}
    assert set(resume._validate_observations(checkpoint, [{"tool_call_id": "a", "content": "refused"}])) == {"a"}

    ran: List[Dict[str, Any]] = []

    def fake_execute(calls: List[Dict[str, Any]], *_a: Any, **_k: Any) -> Any:
        ran.extend(calls)
        return SimpleNamespace(auth_response=None, early_return=None)

    monkeypatch.setattr("motet.core.reasoning.react.loop_execution.execute_tools_and_append_results", fake_execute)
    monkeypatch.setattr(resume, "stamp_agentic_loop_iteration", lambda *_a, **_k: None)
    loop_data = SimpleNamespace(conversation_history=[], current_iteration=1)
    resume._execute_motet_owned_calls_at_resume(SimpleNamespace(), loop_data, checkpoint, frozenset(),
                                                {"a": {"title": "Edited"}})
    assert [(c["tool_call_id"], c["parameters"]) for c in ran] == [
        ("a", {"tool_name": "mcp.github.create_issue", "parameters": {"title": "Edited"}}),
        ("b", {"query": "q"})]


def test_search_shows_a_denied_tool_as_blocked_not_missing(redis: MemoryRedis) -> None:
    _rules(redis, _rule("mcp.github.delete_repo", Effect.DENY))
    items = [{"name": "mcp.github.delete_repo", "description": "Delete a repository", "schema": {"type": "object"}},
             {"name": "mcp.github.create_issue", "description": "Create an issue", "schema": {}}]
    marked = tool_policy.mark_blocked(items, _motet())
    assert marked[0] == {"name": "mcp.github.delete_repo", "blocked": True, "note": tool_policy.BLOCKED_NOTE}
    assert marked[1] == items[1]
    assert "organization" in tool_policy.BLOCKED_NOTE and "Do not call it" in tool_policy.BLOCKED_NOTE
    assert tool_policy.mark_blocked(items, None) == items
