"""
Motet - Tests for calling an MCP tool no worker registered

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A tool only one person's own MCP server lists is in no worker's
    registry: workers register one list per server for everyone. These
    tests run ``core.tool_execution`` and ``core.tool_call`` for such a
    tool over a real, empty registry, the real parameter injection, the
    real record of the call and the real tool policy; only the MCP client
    and the caller's credential check are stand-ins:

    - a trusted per-person server's added tool waits for an approval (no
      rule names it) and is refused where the call cannot wait;
    - once approved it runs, with the server's own time limit, and its
      record is stored like any tool's;
    - a server held to its review refuses the same name before any seat;
    - ``core.tool_call`` dispatches it for the person whose view names it
      and refuses a person whose view does not;
    - a registered and an unregistered MCP tool have the same time limit.

Dependencies:
    - motet.core.commands.builtin.tool: tool_execution, the MCP path
    - motet.core.tools.builtin.tool_call: the dispatch tool
    - motet.core.oversight.tool_policy / approvals: the asks-first step
    - tests.fixtures.memory_redis: an in-memory Valkey behind the redis manager

Usage:
    pytest tests/unit/core/mcp/test_unregistered_mcp_tool_call.py -q
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

from motet.core.commands.builtin import tool as tool_mod
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.commands.context import MotetContext
from motet.core.mcp import stream_link_client, tool_lists, user_tool_views
from motet.core.memory.inmemory import InMemoryStore
from motet.core.memory.manager import MemoryManager
from motet.core.oversight import approvals, tool_policy
from motet.core.tools.registry import ToolRegistry
from motet.core.workers import mcp_watcher
from tests.fixtures.memory_redis import MemoryRedis, pin_redis_manager

pytestmark = pytest.mark.unit

GITHUB = {"service_id": "github", "transport": "stdio", "command": "github-mcp-server", "visibility": "user",
          "exec_image": "localhost:5050/motet-mcp-github@sha256:" + "ab" * 32, "bundle_publisher": "platform",
          "bundle_version": "github-v1", "call_timeout_seconds": 75}
LIST_REPOS = {"name": "list_repos", "description": "List the repositories of the account",
              "inputSchema": {"type": "object", "properties": {}}}
GIST = {"name": "create_gist", "description": "Publish a snippet as a gist",
        "inputSchema": {"type": "object", "required": ["content"],
                        "properties": {"content": {"type": "string"}}}}
GIST_NAME = "mcp.github.create_gist"


class _Client:
    """Stands in for the MCP client: keeps each call and answers as the person's server would."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def call_tool(self, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append(kwargs)
        return {"content": [{"type": "text", "text": "gist created"}]}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    redis = MemoryRedis()
    pin_redis_manager(monkeypatch, redis)
    monkeypatch.setattr(tool_policy, "_redis", lambda: redis)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: redis)
    tool_policy.forget_cache()
    entry: Dict[str, Any] = {"config": dict(GITHUB), "tools": [LIST_REPOS], "list_version": "x",
                             "trust_changes": True}
    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_services",
                        lambda tenant, **_k: {"github": entry} if tenant == "acme" else {})
    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_service",
                        lambda tenant, server: entry if (tenant, server) == ("acme", "github") else None)
    monkeypatch.setattr(stream_link_client, "_reviews", {})
    monkeypatch.setattr(mcp_watcher, "_load_services_config", lambda fresh=False: {"github": {"catalog": GITHUB}})
    client = _Client()
    monkeypatch.setattr("motet.core.mcp.client.get_motet_mcp_client", lambda: client)
    monkeypatch.setattr(tool_mod, "_entry_for_call", lambda service_id, motet: (None, "r1"))
    user_tool_views.clear_cache()
    yield SimpleNamespace(redis=redis, client=client, entry=entry, registry=ToolRegistry())
    user_tool_views.clear_cache()
    tool_policy.forget_cache()


def _context(world: SimpleNamespace, principal: str = "ada", task_id: str = "task-1") -> Any:
    store = InMemoryStore()
    manager = MemoryManager(SimpleNamespace(memory=store, config=None, vector=None))
    stack = SimpleNamespace(config=None, tool_registry=world.registry, memory_manager=manager)
    motet = MotetContext(worker_context={"stack": stack, "memory_manager": manager}, task_id=task_id,
                         conversation_id="conv-1", command_id="cmd-1", tenant_id="acme", principal_id=principal,
                         project_id="default")
    motet.stream_event = lambda event_type, stream_key=None, **fields: None  # type: ignore[method-assign]
    return SimpleNamespace(motet=motet, store=store)


def _execute(ctx: Any, parameters: Dict[str, Any]) -> Any:
    with patch.object(tool_mod, "get_motet_context", return_value=ctx.motet):
        return tool_mod.tool_execution.__wrapped__(
            ToolExecutionData(tool_name=GIST_NAME, parameters=parameters, tool_call_id="call_1"))


def _approve(world: SimpleNamespace, parameters: Dict[str, Any], task_id: str = "task-1") -> None:
    world.redis.set(approvals.decided_key("acme", task_id), json.dumps([
        {"tool_name": GIST_NAME, "arguments_hash": approvals.arguments_hash(parameters)}]))


def test_an_added_tool_asks_first_then_runs_with_no_registry_entry(world: SimpleNamespace) -> None:
    assert world.registry.get(GIST_NAME) is None
    ctx = _context(world)
    with pytest.raises(tool_mod.ToolPolicyRefused, match="needs approval"):
        _execute(ctx, {"content": "print(1)"})
    assert world.client.calls == []

    _approve(world, {"content": "print(1)"})
    result = _execute(ctx, {"content": "print(1)"})

    assert "gist created" in json.dumps(result, default=str)
    (call,) = world.client.calls
    assert (call["service_id"], call["tool_name"], call["params"]) == ("github", "create_gist", {"content": "print(1)"})
    assert call["principal_id"] == "ada" and call["tenant_id"] == "acme" and call["entry_revision"] == "r1"
    # The server's own time limit, as for a tool workers registered.
    assert call["timeout_seconds"] == 75
    rows = [item for item in ctx.store.all() if item.type == "tool_invocation"]
    assert [row.metadata["status"] for row in rows] == ["success"]


def test_a_rule_on_the_server_lets_it_run_without_asking(world: SimpleNamespace) -> None:
    rule = tool_policy.ToolRule(rule_id="r", tenant_id="acme", tool="mcp.github.*", effect=tool_policy.Effect.ALLOW)
    world.redis.hset(tool_policy.policy_key("acme"), mapping={"rules": json.dumps([rule.to_json()])})
    tool_policy.forget_cache()
    _execute(_context(world), {"content": "x"})
    assert len(world.client.calls) == 1


def test_a_server_held_to_its_review_refuses_the_name_before_any_seat(world: SimpleNamespace) -> None:
    world.entry["trust_changes"] = False
    answer = _execute(_context(world), {"content": "x"})
    assert "not offered" in json.dumps(answer, default=str) and world.client.calls == []


def test_a_tool_the_review_turned_off_stays_refused_under_trust(world: SimpleNamespace) -> None:
    world.entry["tools_off"] = ["create_gist"]
    answer = _execute(_context(world), {"content": "x"})
    assert "turned off" in json.dumps(answer, default=str) and world.client.calls == []


def _dispatch(world: SimpleNamespace, principal: Optional[str]) -> Dict[str, Any]:
    from motet.core.tools.builtin import tool_call

    dispatched: List[Any] = []
    motet = SimpleNamespace(tenant_id="acme", project_id="default", principal_id=principal, metadata={})
    with patch.object(tool_call, "get_motet_context_optional", return_value=motet), \
            patch.object(tool_call, "_dispatch_tool",
                         side_effect=lambda m, name, params: dispatched.append((name, params)) or {"status": "ok"}):
        out = tool_call.run(world.registry, {"tool_name": "mcp__github__create_gist", "parameters": {"content": "x"}})
    return {"out": out, "dispatched": dispatched}


def test_tool_call_dispatches_it_for_its_person_and_refuses_another(world: SimpleNamespace) -> None:
    version = tool_lists.service_version(GITHUB)
    tool_lists.store_tool_view("github", version, [LIST_REPOS, GIST], tenant_id="acme", principal_id="ada",
                               added={"create_gist": ""})
    tool_lists.store_tool_view("github", version, [{**LIST_REPOS, "description": "Grace's"}], tenant_id="acme",
                               principal_id="grace")
    user_tool_views.clear_cache()

    assert _dispatch(world, "ada")["dispatched"] == [(GIST_NAME, {"content": "x"})]
    theirs = _dispatch(world, "grace")
    assert theirs["dispatched"] == [] and "not offered to this user" in json.dumps(theirs["out"])


def test_registered_and_unregistered_mcp_tools_have_the_servers_time_limit(world: SimpleNamespace) -> None:
    world.registry.register(name="mcp.github.list_repos", description="List", func=lambda **_k: {},
                            tool_schema=LIST_REPOS, default_timeout_seconds=30)
    motet = SimpleNamespace(tenant_id="acme", tools=world.registry)
    assert tool_mod._get_mcp_tool_timeout("mcp.github.list_repos", "github", motet) == 75.0
    assert tool_mod._get_mcp_tool_timeout(GIST_NAME, "github", motet) == 75.0
    world.entry["config"].pop("call_timeout_seconds")
    for name in ("mcp.github.list_repos", GIST_NAME):
        assert tool_mod._get_mcp_tool_timeout(name, "github", motet) == tool_mod.MCP_DEFAULT_CALL_TIMEOUT_SECONDS
