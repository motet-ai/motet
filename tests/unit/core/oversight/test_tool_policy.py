"""
Motet - Tool policy tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    An organization's tool rules: a rule names a tool, a group or every
    tool, in a project or all, for an agent or all; the strictest matching
    rule wins and no rule is allow; the meta tools are never matched and a
    rule cannot name one; adding and removing a rule writes its Audit row
    first (nothing changes when it cannot be written) and projects the
    tenant's rules, which ``tenant_rules`` reads back. A tool of a trusted
    MCP server that no review read asks first unless a rule naming it or
    its server says otherwise (``effect_for_call``), also when the server's
    review cannot be read.

Dependencies:
    - motet.core.oversight.tool_policy; tests.fixtures (memory records, MemoryRedis)

Usage:
    pytest tests/unit/core/oversight/test_tool_policy.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.oversight import tool_policy
from motet.core.oversight.tool_policy import Effect, ToolPolicyError, ToolRule, effect_for, effect_for_call
from tests.fixtures.memory_redis import MemoryRedis


def _rule(tool: str, effect: Effect, project: str = "", agent: str = "") -> ToolRule:
    return ToolRule(rule_id=f"{tool}-{project}-{agent}", tenant_id="acme", tool=tool, effect=effect,
                    project_id=project, agent_id=agent)


def test_the_strictest_matching_rule_wins_and_no_rule_allows() -> None:
    rules = [_rule("mcp.github.*", Effect.APPROVE), _rule("mcp.github.delete_repo", Effect.DENY),
             _rule("*", Effect.ALLOW), _rule("core.web_search", Effect.DENY, project="sales")]

    def effect(name: str, project: str = "default", agent: str = "core.default") -> Effect:
        return effect_for(rules, name, project_id=project, agent_id=agent)

    assert effect("mcp.github.create_issue") is Effect.APPROVE
    assert effect("mcp.github.delete_repo") is Effect.DENY
    assert effect("mcp.githubber.x") is Effect.ALLOW  # a group is a dotted prefix, not a string prefix
    assert effect("core.web_search") is Effect.ALLOW and effect("core.web_search", project="sales") is Effect.DENY
    assert effect("core.tool_call") is Effect.ALLOW  # meta tools are checked on their target


REVIEWED = [{"name": "list_issues", "description": "List issues", "inputSchema": {"type": "object"}}]


def _installed(monkeypatch: pytest.MonkeyPatch, **entry: Any) -> None:
    """Organization acme has ``github`` installed with ``entry`` over a reviewed, shared server."""
    base = {"config": {"transport": "stdio", "visibility": "project", "tools": [
        {"name": "delete_repo", "state": "off"}]}, "tools": REVIEWED, "list_version": "x"}
    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_services",
                        lambda tenant, **_k: {"github": {**base, **entry}} if tenant == "acme" else {})


def _call(rules: List[ToolRule], name: str, tenant: str = "acme") -> Effect:
    return effect_for_call(rules, name, tenant_id=tenant, project_id="default", agent_id="core.default")


@pytest.mark.parametrize("visibility", ["project", "user"])
def test_a_trusted_servers_tool_no_review_read_asks_first(monkeypatch: pytest.MonkeyPatch, visibility: str) -> None:
    _installed(monkeypatch, trust_changes=True,
               config={"transport": "stdio", "visibility": visibility, "tools": [{"name": "delete_repo", "state": "off"}]})
    assert _call([], "mcp.github.new_tool") is Effect.APPROVE
    assert _call([], "mcp.github.list_issues") is Effect.ALLOW  # reviewed
    assert _call([], "mcp.github.delete_repo") is Effect.ALLOW  # turned off: its seat refuses it
    assert _call([], "mcp.other.new_tool") is Effect.ALLOW and _call([], "core.web_search") is Effect.ALLOW
    assert _call([], "mcp.github.new_tool", tenant="") is Effect.ALLOW  # no organization, no install to read
    # A wider rule never loosens it, and can make it stricter.
    assert _call([_rule("*", Effect.ALLOW), _rule("mcp.*", Effect.ALLOW)], "mcp.github.new_tool") is Effect.APPROVE
    assert _call([_rule("*", Effect.DENY)], "mcp.github.new_tool") is Effect.DENY
    assert _call([_rule("mcp.*", Effect.DENY)], "mcp.github.new_tool") is Effect.DENY
    # A rule that names the tool or its server decides, either way.
    assert _call([_rule("mcp.github.*", Effect.ALLOW)], "mcp.github.new_tool") is Effect.ALLOW
    assert _call([_rule("mcp.github.new_tool", Effect.ALLOW)], "mcp.github.new_tool") is Effect.ALLOW
    assert _call([_rule("mcp.github.new_tool", Effect.DENY)], "mcp.github.new_tool") is Effect.DENY
    assert _call([_rule("mcp.github.*", Effect.APPROVE)], "mcp.github.new_tool") is Effect.APPROVE
    # With a rule of its own the rules decide as for any tool: the strictest that matches.
    assert _call([_rule("mcp.github.*", Effect.ALLOW), _rule("*", Effect.APPROVE)],
                 "mcp.github.new_tool") is Effect.APPROVE
    # A rule for another project or agent is not a rule on this call.
    assert _call([_rule("mcp.github.*", Effect.ALLOW, project="sales")], "mcp.github.new_tool") is Effect.APPROVE
    assert _call([_rule("mcp.github.*", Effect.ALLOW, agent="other")], "mcp.github.new_tool") is Effect.APPROVE


def test_a_server_held_to_its_review_or_not_held_keeps_the_rules_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    _installed(monkeypatch)  # held to its review: the seat refuses an unreviewed tool
    assert _call([], "mcp.github.new_tool") is Effect.ALLOW
    _installed(monkeypatch, tools=[], list_version="", trust_changes=True)  # not held: no review to compare with
    assert _call([], "mcp.github.new_tool") is Effect.ALLOW


def test_a_review_that_cannot_be_read_asks_first(monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: List[str] = []
    monkeypatch.setattr(tool_policy.logger, "warning", lambda event, **_k: warnings.append(event))

    def _down(_tenant: Any, **_k: Any) -> Dict[str, Any]:
        raise ConnectionError("valkey is away")

    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_services", _down)
    assert _call([], "mcp.github.list_issues") is Effect.APPROVE
    assert _call([_rule("*", Effect.ALLOW)], "mcp.github.list_issues") is Effect.APPROVE
    assert _call([_rule("mcp.github.*", Effect.DENY)], "mcp.github.list_issues") is Effect.DENY
    assert _call([], "core.web_search") is Effect.ALLOW  # not an MCP tool: nothing to read
    assert set(warnings) == {"tool_policy_review_unreadable"}
    # An entry whose review is not one reads the same way.
    monkeypatch.setattr("motet.core.mcp.tool_review.review_for_installed", lambda entry: {"offered": "nonsense"})
    _installed(monkeypatch, trust_changes=True)
    assert _call([], "mcp.github.list_issues") is Effect.APPROVE


def test_a_rule_names_a_tool_a_group_or_every_tool_never_a_meta_tool() -> None:
    assert tool_policy.validate_pattern(" mcp.github.* ") == "mcp.github.*"
    for bad in ("", "mcp github", "mcp.*.x", "core.tool_call", "a..b"):
        with pytest.raises(ToolPolicyError):
            tool_policy.validate_pattern(bad)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    store = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: store)
    monkeypatch.setattr(tool_policy, "_redis", lambda: store)
    tool_policy.forget_cache()
    return store


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    written: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: written.append({**envelope, "strict": strict}))
    return written


def test_a_change_is_audited_first_projected_and_read_back(redis: MemoryRedis, rows: List[Dict[str, Any]]) -> None:
    rule = tool_policy.add_rule("acme", tool="mcp.github.*", effect=Effect.APPROVE, project_id="default",
                                actor="admin-1", redis=redis)
    assert [(r["command_type"], r["strict"]) for r in rows] == [("tool_policy.rule_added", True)]
    assert [(r.tool, r.effect) for r in tool_policy.tenant_rules("acme")] == [("mcp.github.*", Effect.APPROVE)]
    with pytest.raises(ToolPolicyError):
        tool_policy.add_rule("acme", tool="mcp.github.*", effect=Effect.DENY, project_id="default", actor="admin-1",
                             redis=redis)
    assert tool_policy.remove_rule("acme", rule.rule_id, actor="admin-1", redis=redis) is not None
    assert rows[-1]["command_type"] == "tool_policy.rule_removed" and tool_policy.tenant_rules("acme") == []
    assert tool_policy.remove_rule("acme", rule.rule_id, actor="admin-1", redis=redis) is None


def test_nothing_changes_when_the_audit_row_cannot_be_written(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(envelope: Dict[str, Any], strict: bool = False) -> None:
        raise RuntimeError("audit down")

    monkeypatch.setattr("motet.core.audit.events.record_api_action", refuse)
    with pytest.raises(RuntimeError):
        tool_policy.add_rule("acme", tool="core.web_search", effect=Effect.DENY, actor="admin-1", redis=redis)
    assert tool_policy.get_tool_rule_record().list("acme") == []


def test_a_lost_projection_is_rebuilt_from_the_record(redis: MemoryRedis, rows: List[Dict[str, Any]]) -> None:
    tool_policy.add_rule("acme", tool="core.web_search", effect=Effect.DENY, actor="admin-1", redis=redis)
    redis.delete(tool_policy.policy_key("acme"), tool_policy.revision_key("acme"), tool_policy.SENTINEL_KEY)
    tool_policy.forget_cache()
    assert tool_policy.tenant_rules("acme") == []
    tool_policy.reconcile_tool_policy_projection(redis, tool_policy.get_tool_rule_record(), force=True)
    assert [r.tool for r in tool_policy.tenant_rules("acme", fresh=True)] == ["core.web_search"]
