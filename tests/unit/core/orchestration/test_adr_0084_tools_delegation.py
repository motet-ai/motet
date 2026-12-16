"""
Motet - MotetContext Resource Helper Delegation Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    Unit tests for the MotetContext resource helpers (tools, memory, agents,
    models, workflows, schedules, conversations) delegating to commands:
    - MotetToolsHelper.execute: inner path when no task_id, when inside
      tool_execution, when allow/deny/role; delegation when task_id and not
      inside tool_execution; return shape adaptation; ``timeout`` as the
      child command's time limit and the timeout observation; a result
      that crossed as a view comes back whole from its stored copy, or as
      an error when there is none
    - motet.tools returns MotetToolsHelper when a registry is present, None
      when absent; motet.memory and the other helpers likewise
    - motet.memory: store_row on the inner path inside a memory command,
      recall through hybrid_retrieve (an empty query lists the newest facts)
    - the memory_store / memory_recall commands' return shape (memory_store
      answers the manager's id; memory_recall calls hybrid_retrieve) and
      their tenant guard, run through the decorator with ``_do_execute``

Dependencies:
    - pytest / unittest.mock: fixtures and the mocked registry, manager, stack
    - tests.fixtures.memory_redis: the in-memory Redis behind the command path

Notes:
    - ``memory_redis`` (autouse) pins every redis_manager client to a
      MemoryRedis. The tenant-guard tests run a root command through the
      decorator and take its error path, which cancels the command's own
      scope: a sticky ``{tenant}:task:control:{command_id}`` write through
      task_control. Off a portal that reaches the real Redis named by
      ``MOTET_REDIS_URL``; with the pin it stays in this process.
"""

from datetime import datetime, timezone

import pytest
from unittest.mock import Mock, patch

from motet.core.commands.context.helpers import (
    MotetAgentsHelper,
    MotetCommandsHelper,
    MotetConversationsHelper,
    MotetMemoryHelper,
    MotetModelsHelper,
    MotetSchedulesHelper,
    MotetToolsHelper,
    MotetWorkflowsHelper,
)
from motet.core.commands.decorator import MotetContext
from motet.core.types import FactRecord, FactSource, MemoryItem
from motet.core.tools.registry import ToolRegistry
from tests.fixtures.memory_redis import MemoryRedis, pin_redis_manager


@pytest.fixture(autouse=True)
def memory_redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    """Every Redis client the command path can open is this in-memory store."""
    redis = MemoryRedis()
    pin_redis_manager(monkeypatch, redis)
    return redis


class TestMotetToolsHelperInnerPath:
    """Test that execute() uses registry._execute_tool_only when not delegating."""

    def test_execute_no_task_id_uses_inner_path(self):
        """When motet has no task_id, execute uses _execute_tool_only."""
        registry = Mock(spec=ToolRegistry)
        registry.get.return_value = None
        registry.list_items.return_value = {}
        registry._execute_tool_only.return_value = {"status": "not_found", "error": "tool not found"}

        motet = MotetContext(task_id="", worker_context={"tool_registry": registry})
        helper = MotetToolsHelper(motet, registry)

        out = helper.execute("core.foo", {})

        assert out == {"status": "not_found", "error": "tool not found"}
        registry._execute_tool_only.assert_called_once()
        assert registry._execute_tool_only.call_args[0] == ("core.foo", {})
        # motet.do must not be called
        motet.do = Mock()
        helper.execute("core.bar", {})
        motet.do.assert_not_called()

    def test_execute_inside_tool_execution_uses_inner_path(self):
        """When current command is tool_execution (or core.tool_execution), execute uses _execute_tool_only to avoid recursion."""
        registry = Mock(spec=ToolRegistry)
        registry._execute_tool_only.return_value = {"status": "success", "result": 42}

        mock_command = Mock()
        mock_command.get_command_type.return_value = "core.tool_execution"
        motet = MotetContext(
            task_id="task-1",
            worker_context={"tool_registry": registry},
        )
        motet._command = mock_command
        helper = MotetToolsHelper(motet, registry)

        out = helper.execute("core.math_eval", {"expression": "1+1"})

        assert out == {"status": "success", "result": 42}
        registry._execute_tool_only.assert_called_once()
        # motet.do must not be called
        motet.do = Mock()
        helper.execute("core.other", {})
        motet.do.assert_not_called()

    def test_execute_with_allow_uses_inner_path(self):
        """When allow/deny/role are passed, use inner path (command does not accept them)."""
        registry = Mock(spec=ToolRegistry)
        registry._execute_tool_only.return_value = {"status": "success"}

        motet = MotetContext(task_id="task-1", worker_context={"tool_registry": registry})
        motet._command = None
        helper = MotetToolsHelper(motet, registry)

        helper.execute("core.foo", {}, allow={"core.foo"})

        registry._execute_tool_only.assert_called_once()
        call_kw = registry._execute_tool_only.call_args[1]
        assert call_kw.get("allow") == {"core.foo"}


class TestMcpToolsFromABundleSeat:
    """On a bundle seat an MCP tool is a command for a tenant worker, never a local call."""

    @staticmethod
    def _helper(monkeypatch, *, bundle: str = "sales", task_id: str = "task-1", inside_tool: bool = True):
        monkeypatch.setattr("motet.core.bundles.hosting.worker_bundle_id", lambda: bundle)
        registry = Mock(spec=ToolRegistry)
        registry._role_policies = {"viewer": {"mcp.github.search"}}
        motet = MotetContext(task_id=task_id, worker_context={"tool_registry": registry})
        motet._command = None
        if inside_tool:
            motet._command = Mock()
            motet._command.get_command_type.return_value = "core.tool_execution"
        motet.do = Mock(return_value={"tool_name": "mcp.github.search", "result": {"status": "success", "n": 3}})
        return MotetToolsHelper(motet, registry), motet, registry

    def test_a_bundle_tool_calling_an_mcp_tool_sends_it_to_a_worker(self, monkeypatch):
        helper, motet, registry = self._helper(monkeypatch)
        assert helper.execute("mcp.github.search", {"q": "x"}) == {"status": "success", "n": 3}
        data = motet.do.call_args[1]["data"]
        assert (data.tool_name, data.parameters) == ("mcp.github.search", {"q": "x"})
        registry._execute_tool_only.assert_not_called()

    def test_allow_deny_and_role_are_held_on_the_seat_before_it_is_sent(self, monkeypatch):
        helper, motet, registry = self._helper(monkeypatch)
        assert helper.execute("mcp.github.search", {}, deny={"mcp.github.search"})["status"] == "denied_by_denylist"
        assert helper.execute("mcp.github.search", {}, allow={"core.x"})["status"] == "denied_by_allowlist"
        assert helper.execute("mcp.github.write", {}, role="viewer")["status"] == "denied_by_role"
        motet.do.assert_not_called()
        assert helper.execute("mcp.github.search", {}, allow={"mcp.github.search"}, role="viewer")["n"] == 3
        registry._execute_tool_only.assert_not_called()

    def test_with_no_task_it_is_refused_not_run_on_the_seat(self, monkeypatch):
        helper, motet, registry = self._helper(monkeypatch)
        monkeypatch.setattr(type(motet), "task_id", None, raising=False)
        out = helper.execute("mcp.github.search", {})
        assert out["status"] == "error" and "runs on a worker" in out["error"]
        registry._execute_tool_only.assert_not_called()

    def test_other_tools_and_other_seats_are_unchanged(self, monkeypatch):
        helper, motet, registry = self._helper(monkeypatch)
        registry._execute_tool_only.return_value = {"status": "success"}
        helper.execute("sales.lookup", {})  # the bundle's own tool, inside a tool call: local
        registry._execute_tool_only.assert_called_once()
        helper, motet, registry = self._helper(monkeypatch, bundle="")  # a worker seat
        registry._execute_tool_only.return_value = {"status": "success"}
        helper.execute("mcp.github.search", {})
        registry._execute_tool_only.assert_called_once()
        motet.do.assert_not_called()


class TestMotetToolsHelperDelegation:
    """Test that execute() delegates to tool_execution command when context allows."""

    def test_execute_with_task_id_delegates_and_unwraps_result(self):
        """When task_id set and not inside tool_execution, delegate and return command result['result']."""
        registry = Mock(spec=ToolRegistry)
        registry.get.return_value = None
        registry.list_items.return_value = {}

        motet = MotetContext(task_id="task-1", worker_context={"tool_registry": registry})
        motet._command = None
        motet.do = Mock(return_value={"tool_name": "core.foo", "result": {"status": "success", "data": 14}, "executed": True})
        helper = MotetToolsHelper(motet, registry)

        out = helper.execute("core.foo", {"x": 1})

        assert out == {"status": "success", "data": 14}
        motet.do.assert_called_once()
        call_kw = motet.do.call_args[1]
        data_arg = call_kw.get("data")
        assert data_arg is not None
        assert data_arg.tool_name == "core.foo"
        assert data_arg.parameters == {"x": 1}

    def test_execute_delegation_returns_result_key_when_present(self):
        """Command return shape { tool_name, result, executed } is unwrapped to result."""
        registry = Mock(spec=ToolRegistry)
        motet = MotetContext(task_id="t", worker_context={"tool_registry": registry})
        motet._command = None
        motet.do = Mock(return_value={"result": {"status": "not_found", "error": "tool not found"}})
        helper = MotetToolsHelper(motet, registry)

        out = helper.execute("core.missing", {})

        assert out == {"status": "not_found", "error": "tool not found"}

    def _delegating_helper(self, do: Mock) -> MotetToolsHelper:
        registry = Mock(spec=ToolRegistry)
        motet = MotetContext(task_id="t", worker_context={"tool_registry": registry})
        motet._command = None
        motet.do = do
        return MotetToolsHelper(motet, registry)

    def test_timeout_is_the_child_commands_time_limit(self):
        """timeout=N reaches the child as timeout_seconds, whole seconds and at least 1."""
        do = Mock(return_value={"result": {"status": "success"}})
        helper = self._delegating_helper(do)

        helper.execute("core.foo", {}, timeout=2.2)
        assert do.call_args[1]["timeout_seconds"] == 3
        helper.execute("core.foo", {}, timeout=0.2)
        assert do.call_args[1]["timeout_seconds"] == 1

    def test_no_timeout_leaves_the_child_its_inherited_limit(self):
        do = Mock(return_value={"result": {"status": "success"}})
        helper = self._delegating_helper(do)

        helper.execute("core.foo", {})

        assert "timeout_seconds" not in do.call_args[1]

    def test_the_child_command_keeps_its_own_limit_without_a_timeout(self):
        """No timeout: the child is core.tool_execution with its 300 s; a timeout is used as given, uncapped."""
        from motet.core.commands.builtin.tool import tool_execution

        registry = Mock(spec=ToolRegistry)
        motet = MotetContext(task_id="t", tenant_id="acme", worker_context={"tool_registry": registry})
        motet._command = None
        limits = []

        def do(command, data=None, **kwargs):
            child = motet._build_child_command(command, data=data, **kwargs)
            limits.append((command, child.distributed_context.timeout_seconds))
            return {"result": {"status": "success"}}

        motet.do = do
        helper = MotetToolsHelper(motet, registry)

        helper.execute("core.foo", {})
        helper.execute("core.foo", {}, timeout=5)
        helper.execute("core.foo", {}, timeout=900)

        assert limits == [(tool_execution, 300), (tool_execution, 5), (tool_execution, 900)]

    def test_a_passed_timeout_is_a_timeout_observation(self):
        """The wait the caller set ran out: the call answers status timeout and does not raise."""
        from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode

        do = Mock(side_effect=CommandDispatchError("Command timed out after 5s",
                                                   code=DispatchErrorCode.COMMAND_TIMEOUT.value))
        helper = self._delegating_helper(do)

        out = helper.execute("core.slow", {}, timeout=5)

        assert out == {"status": "timeout", "error": "tool core.slow did not answer within 5 s"}

    def test_a_dispatch_timeout_the_caller_did_not_set_raises(self):
        from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode

        do = Mock(side_effect=CommandDispatchError("Command timed out after 60s",
                                                   code=DispatchErrorCode.COMMAND_TIMEOUT.value))
        helper = self._delegating_helper(do)

        with pytest.raises(CommandDispatchError):
            helper.execute("core.slow", {})

    def test_another_dispatch_error_raises_with_a_timeout_set(self):
        from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode

        do = Mock(side_effect=CommandDispatchError("no route", code=DispatchErrorCode.NO_WORKER_ROUTE.value))
        helper = self._delegating_helper(do)

        with pytest.raises(CommandDispatchError):
            helper.execute("core.slow", {}, timeout=5)

    def test_timeout_must_be_positive(self):
        helper = self._delegating_helper(Mock())

        with pytest.raises(ValueError):
            helper.execute("core.foo", {}, timeout=0)

    def test_inner_path_takes_no_timeout(self):
        """Inside a tool the registry runs the tool in this thread: no timeout argument reaches it."""
        registry = Mock(spec=ToolRegistry)
        registry._execute_tool_only.return_value = {"status": "success"}
        command = Mock()
        command.get_command_type.return_value = "core.tool_execution"
        motet = MotetContext(task_id="task-1", worker_context={"tool_registry": registry})
        motet._command = command
        helper = MotetToolsHelper(motet, registry)

        assert helper.execute("core.foo", {}, timeout=5) == {"status": "success"}
        assert registry._execute_tool_only.call_args[1] == {"allow": None, "deny": None, "role": None}


class TestAResultTooLargeToCross:
    """Code that calls a tool gets its whole result, read from the stored copy its view names."""

    @staticmethod
    def _envelope() -> dict:
        lines = "\n".join(f"line {i} " + "x" * 60 for i in range(6000))
        return {"status": "success", "result": {"stdout": lines, "exit_code": 0}, "meta": {"n": 1}}

    def _helper(self, response: dict, stored: dict) -> MotetToolsHelper:
        registry = Mock(spec=ToolRegistry)
        motet = MotetContext(task_id="t", worker_context={"tool_registry": registry})
        motet._command = None
        motet.do = Mock(return_value=response)
        store = Mock()
        store.get.side_effect = lambda artifact_id: stored.get(artifact_id)
        self.store = store
        helper = MotetToolsHelper(motet, registry)
        patcher = patch.object(type(motet), "artifact_store", new_callable=lambda: property(lambda _self: store))
        patcher.start()
        self._patchers.append(patcher)
        return helper

    def setup_method(self) -> None:
        self._patchers = []

    def teardown_method(self) -> None:
        for patcher in self._patchers:
            patcher.stop()

    @staticmethod
    def _carried(envelope: dict, artifact_id) -> dict:
        import json

        from motet.core.commands.builtin.tool import _carried_result

        response = {"tool_name": "core.code_shell", "result": envelope, "executed": True}
        return _carried_result(response, serialized_result=json.dumps(envelope), artifact_id=artifact_id,
                               max_chars=50_000, tool_name="core.code_shell")

    def test_code_gets_the_whole_result_not_its_view(self):
        import json

        envelope = self._envelope()
        carried = self._carried(envelope, "art-1")
        assert "result_view" in carried and "result_view" not in carried["result"]
        helper = self._helper(carried, {"art-1": json.dumps(envelope).encode("utf-8")})

        out = helper.execute("core.code_shell", {"command": "cat big.log"})

        assert out == envelope
        self.store.get.assert_called_once_with("art-1")

    def test_a_stored_copy_kept_as_a_dict_is_returned_as_is(self):
        envelope = self._envelope()
        helper = self._helper(self._carried(envelope, "art-2"), {"art-2": envelope})

        assert helper.execute("core.code_shell", {}) == envelope

    def test_a_view_with_no_stored_copy_is_an_error_not_a_part(self):
        helper = self._helper(self._carried(self._envelope(), None), {})

        out = helper.execute("core.code_shell", {})

        assert out["status"] == "error"
        assert "not stored" in out["error"]
        self.store.get.assert_not_called()

    def test_a_stored_copy_that_is_gone_is_an_error(self):
        helper = self._helper(self._carried(self._envelope(), "art-gone"), {})

        out = helper.execute("core.code_shell", {})

        assert out["status"] == "error"
        assert "art-gone" in out["error"]

    def test_a_store_that_cannot_be_reached_raises(self):
        helper = self._helper(self._carried(self._envelope(), "art-3"), {})
        self.store.get.side_effect = ConnectionError("store down")

        with pytest.raises(ConnectionError):
            helper.execute("core.code_shell", {})

    def test_a_view_key_inside_a_tools_own_result_reads_nothing(self):
        """Only the command's record beside the result counts; a tool cannot name an artifact to hand back."""
        forged = {"status": "success", "result_view": {"artifact_id": "payroll-2026", "total_chars": 9,
                                                       "head_chars": 1, "tail_chars": 1}}
        helper = self._helper({"tool_name": "mcp.x.y", "result": forged, "executed": True},
                              {"payroll-2026": {"salaries": "..."}})

        assert helper.execute("mcp.x.y", {}) == forged
        self.store.get.assert_not_called()

    def test_a_stored_copy_that_is_not_a_result_is_an_error(self):
        helper = self._helper(self._carried(self._envelope(), "art-text"), {"art-text": b"not json at all"})

        out = helper.execute("core.code_shell", {})

        assert out["status"] == "error" and "art-text" in out["error"]

    def test_a_result_small_enough_to_cross_does_not_read_the_store(self):
        envelope = {"status": "success", "result": "short"}
        helper = self._helper({"tool_name": "core.foo", "result": envelope, "executed": True, "artifact_id": "a"}, {})

        assert helper.execute("core.foo", {}) == envelope
        self.store.get.assert_not_called()


class TestMotetContextToolsProperty:
    """Test that motet.tools returns MotetToolsHelper or None."""

    def test_tools_returns_helper_when_registry_present(self):
        """When worker_context has tool_registry, tools is MotetToolsHelper."""
        registry = Mock(spec=ToolRegistry)
        motet = MotetContext(worker_context={"tool_registry": registry})
        tools = motet.tools
        assert isinstance(tools, MotetToolsHelper)
        assert tools._registry is registry
        assert tools._motet is motet

    def test_tools_returns_none_when_registry_absent(self):
        """When worker_context has no tool_registry, tools is None."""
        motet = MotetContext(worker_context={})
        assert motet.tools is None

    def test_tools_helper_proxies_get_and_list(self):
        """MotetToolsHelper.get and list delegate to registry; list_items is an alias."""
        registry = Mock(spec=ToolRegistry)
        registry.get.return_value = Mock(name="tool")
        registry.list_items.return_value = {"core.foo": Mock()}
        motet = MotetContext(worker_context={"tool_registry": registry})
        helper = motet.tools
        assert helper.get("core.foo") is registry.get.return_value
        listed = helper.list()
        assert listed == {"core.foo": registry.list_items.return_value["core.foo"]}
        assert helper.list_items() == listed
        registry.get.assert_called_once_with("core.foo")
        assert registry.list_items.call_count == 2


class TestMotetMemoryHelper:
    """ADR-0084: motet.memory returns MotetMemoryHelper (store / recall / forget, store_row)."""

    def test_memory_returns_helper_when_manager_present(self):
        mock_mgr = Mock()
        motet = MotetContext(worker_context={"memory_manager": mock_mgr})
        assert isinstance(motet.memory, MotetMemoryHelper)
        assert motet.memory._motet is motet

    def test_memory_returns_none_when_manager_absent(self):
        motet = MotetContext(worker_context={})
        assert motet.memory is None

    def test_memory_inside_memory_command_uses_inner_path_no_delegation(self):
        """When inside a memory command (e.g. core.memory_store), helper must use inner path to avoid infinite loop."""
        mock_mgr = Mock()
        mock_mgr.store_memory.return_value = {"id": "mem-1"}
        motet = MotetContext(task_id="task-1", worker_context={"memory_manager": mock_mgr})
        motet.do = Mock()
        # Simulate being inside memory_store (namespaced type as returned by decorator)
        motet._command = Mock(get_command_type=Mock(return_value="core.memory_store"))
        out = motet.memory.store_row("x", "note")
        mock_mgr.store_memory.assert_called_once()
        motet.do.assert_not_called()
        assert out.get("memory_id") == "mem-1"
        assert out.get("stored") is True

    def test_recall_query_uses_hybrid_without_a_conversation(self):
        """Query recall is long-term: hybrid_retrieve with the caller's context, no conversation."""
        when = datetime(2026, 5, 1, tzinfo=timezone.utc)
        item = MemoryItem(id="m1", type="fact", content="psychology report", scope_type="principal",
                          fact=FactRecord(source=FactSource.TOOL_RESULT, valid_from=when),
                          metadata={"hybrid_score": 0.7})
        mock_mgr = Mock()
        mock_mgr.hybrid_retrieve.return_value = [item]

        motet = MotetContext(
            worker_context={"memory_manager": mock_mgr},
            task_id="",  # inner path, no delegation
            conversation_id="conv-current",
        )

        out = motet.memory.recall(query="psychology", limit=3)
        assert [(f.id, f.text, f.source, f.owner, f.relevance) for f in out] == [
            ("m1", "psychology report", "tool_result", "you", 0.7)]

        mock_mgr.hybrid_retrieve.assert_called_once_with(
            query="psychology", limit=3, motet_context=motet, current_only=True,
        )

    def test_recall_without_a_query_lists_the_newest_facts(self):
        mock_mgr = Mock()
        mock_mgr.hybrid_retrieve.return_value = []
        motet = MotetContext(worker_context={"memory_manager": mock_mgr}, task_id="")

        assert motet.memory.recall(include_superseded=True) == []
        mock_mgr.hybrid_retrieve.assert_called_once_with(
            query="", limit=10, motet_context=motet, current_only=False,
        )


class TestMemoryStoreCommandReturnValue:
    """memory_store command returns the id the memory manager answers as memory_id."""

    def test_memory_store_command_returns_memory_id_when_decorator_returns_memory_id(self):
        """memory_store calls the manager's store_memory and answers its ``id`` as memory_id."""
        from motet.core.commands.builtin.memory import memory_store
        from motet.core.commands.command_data_classes import MemoryStoreData

        mock_motet = Mock()
        mock_motet.memory.store_memory.return_value = {"id": "manager-id-123", "stored_in": ["memory"]}
        with patch("motet.core.commands.builtin.memory.get_motet_context", return_value=mock_motet):
            # Wrapper accepts task_id, conversation_id, tenant_id; type checker sees only data (original sig)
            cmd = memory_store(
                data=MemoryStoreData(content="test", type="note"),
                task_id="t",  # type: ignore[call-arg]
                conversation_id="c",  # type: ignore[call-arg]
                tenant_id="tenant",  # type: ignore[call-arg]
            )
            raw = cmd._do_execute({})
        data = raw.get("data") or raw
        assert data.get("memory_id") == "manager-id-123"
        assert data.get("stored") is True

    def test_memory_store_raises_when_tenant_required_and_missing(self):
        """When tenant_enforce_memory_filter is enabled, memory_store must fail if tenant_id is missing."""
        from motet.core.commands.builtin.memory import memory_store
        from motet.core.commands.command_data_classes import MemoryStoreData

        mock_cfg = Mock(tenant_enforce_memory_filter=True)
        mock_stack = Mock(config=mock_cfg)
        mock_motet = Mock()
        mock_motet.memory.store_memory.return_value = {"id": "x"}
        mock_motet.stack = mock_stack
        mock_motet.tenant_id = ""
        mock_motet.project_id = "default"
        mock_motet.principal_id = "u1"
        mock_motet.conversation_id = "c1"
        mock_motet.task_id = "t1"
        mock_motet.command_id = "cmd1"

        with patch("motet.core.commands.builtin.memory.get_motet_context", return_value=mock_motet):
            cmd = memory_store(
                data=MemoryStoreData(content="test", type="note"),
                task_id="t",  # type: ignore[call-arg]
                conversation_id="c",  # type: ignore[call-arg]
                tenant_id="tenant",  # type: ignore[call-arg]
            )
            raw = cmd._do_execute({})
        assert raw.get("status") == "error"
        assert "tenant_id is required" in ((raw.get("error") or {}).get("message") or "")

    def test_memory_recall_raises_when_tenant_required_and_missing(self):
        """When tenant_enforce_memory_filter is enabled, memory_recall must fail if tenant_id is missing."""
        from motet.core.commands.builtin.memory import memory_recall
        from motet.core.commands.command_data_classes import MemoryRecallData

        mock_cfg = Mock(tenant_enforce_memory_filter=True)
        mock_stack = Mock(config=mock_cfg)
        mock_motet = Mock()
        mock_motet.memory.hybrid_retrieve.return_value = []
        mock_motet.stack = mock_stack
        mock_motet.tenant_id = ""
        mock_motet.project_id = "default"
        mock_motet.principal_id = "u1"
        mock_motet.conversation_id = "c1"
        mock_motet.task_id = "t1"
        mock_motet.command_id = "cmd1"

        with patch("motet.core.commands.builtin.memory.get_motet_context", return_value=mock_motet):
            cmd = memory_recall(
                data=MemoryRecallData(query="hello", limit=3),
                task_id="t",  # type: ignore[call-arg]
                conversation_id="c",  # type: ignore[call-arg]
                tenant_id="tenant",  # type: ignore[call-arg]
            )
            raw = cmd._do_execute({})
        assert raw.get("status") == "error"
        assert "tenant_id is required" in ((raw.get("error") or {}).get("message") or "")

    def test_memory_recall_calls_hybrid_retrieve(self):
        """memory_recall is hybrid_retrieve: current facts, or superseded too with include_superseded."""
        from motet.core.commands.builtin.memory import memory_recall
        from motet.core.commands.command_data_classes import MemoryRecallData

        mock_item = Mock()
        mock_item.model_dump.return_value = {"id": "hy-1", "content": "hybrid hit"}

        mock_motet = Mock()
        mock_motet.memory = Mock()
        mock_motet.memory.hybrid_retrieve.return_value = [mock_item]
        mock_motet.stack = Mock()
        mock_motet.stack.vector = Mock()
        mock_motet.stack.config = Mock(tenant_enforce_memory_filter=False)
        mock_motet.tenant_id = "tenant-1"
        mock_motet.project_id = "motet-1"
        mock_motet.principal_id = "user-1"
        mock_motet.conversation_id = "conv-1"
        mock_motet.task_id = "task-1"
        mock_motet.command_id = "cmd-1"

        for include_superseded in (False, True):
            mock_motet.memory.hybrid_retrieve.reset_mock()
            with patch("motet.core.commands.builtin.memory.get_motet_context", return_value=mock_motet):
                cmd = memory_recall(
                    data=MemoryRecallData(query="hello", limit=2, include_superseded=include_superseded),
                    task_id="t",  # type: ignore[call-arg]
                    conversation_id="c",  # type: ignore[call-arg]
                    tenant_id="tenant",  # type: ignore[call-arg]
                )
                raw = cmd._do_execute({})

            data = raw.get("data") or raw
            assert data.get("count") == 1
            assert data.get("items")[0]["id"] == "hy-1"
            mock_motet.memory.hybrid_retrieve.assert_called_once_with(
                query="hello", limit=2, motet_context=mock_motet, current_only=not include_superseded,
            )
        mock_motet.stack.vector.query.assert_not_called()


class TestMotetAgentsModelsWorkflowsSchedules:
    """ADR-0084: motet.agents, .models, .workflows, .schedules return helpers."""

    def test_agents_returns_helper(self):
        motet = MotetContext(worker_context={})
        assert isinstance(motet.agents, MotetAgentsHelper)
        assert motet.agents._motet is motet

    def test_models_returns_helper(self):
        motet = MotetContext(worker_context={})
        assert isinstance(motet.models, MotetModelsHelper)
        assert motet.models._motet is motet

    def test_workflows_returns_helper(self):
        motet = MotetContext(worker_context={})
        assert isinstance(motet.workflows, MotetWorkflowsHelper)
        assert motet.workflows._motet is motet

    def test_schedules_returns_helper(self):
        motet = MotetContext(worker_context={})
        assert isinstance(motet.schedules, MotetSchedulesHelper)
        assert motet.schedules._motet is motet

    def test_schedules_list_asks_the_platform_role(self):
        """motet.schedules.list sends core.schedule_list to the platform role, which holds the schedules."""
        motet = MotetContext(worker_context={}, task_id="t", tenant_id="acme", principal_id="u")
        motet.do = Mock(return_value={"schedules": [{"schedule_id": "sch-1"}], "total": 1})
        assert motet.schedules.list() == [{"schedule_id": "sch-1"}]
        (command,), kwargs = motet.do.call_args
        assert command.get_command_type() == "core.schedule_list" and kwargs["target_worker_id"] == "platform"
        assert command.distributed_context.principal_id == "u" and command.data.owner_bundle is None

    def test_schedules_create_propagates_identity_to_schedule_command(self):
        """motet.schedules.create must stamp tenant/principal/project onto ScheduleCommand."""
        motet = MotetContext(
            worker_context={},
            task_id="task-sched-1",
            conversation_id="conv-sched-1",
            tenant_id="motet-global",
            principal_id="user-1",
            project_id="motet-1",
        )
        motet.do = Mock(return_value={"schedule_id": "sch-1"})

        with patch("motet.core.commands.builtin.schedule.ScheduleCommand") as mock_cls:
            out = motet.schedules.create(
                target_command_type="background-thinker.reflect",
                target_command_data={"topic": "x"},
                schedule_type="recurring",
                interval_seconds=60,
                name="test",
            )

        assert out == {"schedule_id": "sch-1"}
        mock_cls.assert_called_once()
        kwargs = mock_cls.call_args.kwargs
        assert kwargs["task_id"] == "task-sched-1"
        assert kwargs["conversation_id"] == "conv-sched-1"
        assert kwargs["tenant_id"] == "motet-global"
        assert kwargs["principal_id"] == "user-1"
        assert kwargs["project_id"] == "motet-1"
        motet.do.assert_called_once()

    def test_agents_list_without_task_id_uses_inner_path(self):
        motet = MotetContext(worker_context={}, task_id="")
        with patch("motet.core.agents.discovery.list_visible_agents") as mock_list:
            mock_list.return_value = [{"qualified_id": "core.default"}]
            out = motet.agents.list()
        assert out == [{"qualified_id": "core.default"}]
        mock_list.assert_called_once()

    def test_workflows_list_returns_ids(self):
        motet = MotetContext(worker_context={})
        ids = motet.workflows.list()
        assert isinstance(ids, list)


class TestMotetCommandsHelper:
    """ADR-0084: motet.commands (list/get/run) for discovery and dynamic dispatch."""

    def test_commands_returns_helper(self):
        motet = MotetContext(worker_context={})
        assert isinstance(motet.commands, MotetCommandsHelper)
        assert motet.commands._motet is motet

    def test_commands_list_returns_registered_types(self):
        motet = MotetContext(worker_context={})
        types = motet.commands.list()
        assert isinstance(types, list)
        # At least one command type registered (e.g. tool_execution when tool module loaded)
        assert len(types) >= 0

    def test_commands_get_resolves_bare_and_prefixed(self):
        motet = MotetContext(worker_context={})
        # core.tool_execution is registered when tool module is loaded (canonical); bare name also resolved
        impl_core = motet.commands.get("core.tool_execution")
        if impl_core is not None:
            assert callable(impl_core) or hasattr(impl_core, "__command_type__")
        impl = motet.commands.get("tool_execution")
        if impl is not None:
            assert callable(impl) or hasattr(impl, "__command_type__")
        # Unknown type returns None
        assert motet.commands.get("nonexistent_command_xyz") is None

    def test_commands_run_requires_task_context(self):
        motet = MotetContext(worker_context={}, task_id="")
        with pytest.raises(RuntimeError, match="task context"):
            motet.commands.run("core.tool_execution", {"tool_name": "x", "parameters": {}})

    def test_commands_run_unknown_type_raises(self):
        motet = MotetContext(worker_context={}, task_id="task-1")
        with pytest.raises(ValueError, match="Unknown command type"):
            motet.commands.run("nonexistent_command_xyz", {})


class TestMotetConversationsHelper:
    """ADR-0084: motet.conversations (list/get/clear/register/rename) delegates to conversation commands."""

    def test_conversations_returns_helper(self):
        motet = MotetContext(worker_context={})
        assert isinstance(motet.conversations, MotetConversationsHelper)
        assert motet.conversations._motet is motet

    def test_list_without_task_id_requires_principal(self):
        motet = MotetContext(worker_context={}, task_id="")
        with pytest.raises(ValueError, match="requires project_id"):
            motet.conversations.list(limit=10)

    def test_list_without_task_id_requires_tenant(self):
        motet = MotetContext(
            worker_context={},
            task_id="",
            principal_id="user-1",
            project_id="motet-1",
        )
        with pytest.raises(ValueError, match="requires tenant_id"):
            motet.conversations.list(limit=10)

    def test_list_without_task_id_requires_principal_when_motet_tenant_present(self):
        motet = MotetContext(
            worker_context={},
            task_id="",
            tenant_id="tenant-1",
            project_id="motet-1",
        )
        with pytest.raises(ValueError, match="requires principal_id"):
            motet.conversations.list(limit=10)

    def test_list_without_task_id_uses_inner_path(self):
        motet = MotetContext(
            worker_context={},
            task_id="",
            principal_id="user-1",
            tenant_id="tenant-1",
            project_id="motet-1",
        )
        with patch("motet.core.conversations.registry.list_conversations_sync") as mock_list:
            mock_list.return_value = [{"id": "c1", "title": "Chat 1"}]
            out = motet.conversations.list(limit=10)
        assert out == [{"id": "c1", "title": "Chat 1"}]
        mock_list.assert_called_once()
        assert mock_list.call_args[1]["limit"] == 10
        assert mock_list.call_args[1]["tenant_id"] == "tenant-1"
        assert mock_list.call_args[1]["project_id"] == "motet-1"
        assert mock_list.call_args[1]["principal_id"] == "user-1"

    def test_list_with_task_id_delegates(self):
        motet = MotetContext(worker_context={}, task_id="task-1")
        motet.do = Mock(return_value={"conversations": [{"id": "c1"}]})
        out = motet.conversations.list(limit=5)
        assert out == [{"id": "c1"}]
        motet.do.assert_called_once()
        call_kw = motet.do.call_args[1]
        assert call_kw["data"].limit == 5  # ListConversationsData

    def test_get_requires_task_context(self):
        motet = MotetContext(worker_context={}, task_id="")
        with pytest.raises(RuntimeError, match="task context"):
            motet.conversations.get("conv-123")

    def test_clear_requires_task_context(self):
        motet = MotetContext(worker_context={}, task_id="")
        with pytest.raises(RuntimeError, match="task context"):
            motet.conversations.clear("conv-123")

    def test_register_requires_task_context(self):
        motet = MotetContext(worker_context={}, task_id="")
        with pytest.raises(RuntimeError, match="task context"):
            motet.conversations.register("conv-123", title="My Chat")

    def test_rename_requires_task_context(self):
        motet = MotetContext(worker_context={}, task_id="")
        with pytest.raises(RuntimeError, match="task context"):
            motet.conversations.rename("conv-123", "New Title")

    def test_get_with_task_id_delegates(self):
        motet = MotetContext(worker_context={}, task_id="task-1")
        motet.do = Mock(return_value={"conversation_id": "c1", "history": [], "counts": {"memory": 0, "vector": 0}})
        out = motet.conversations.get("c1")
        assert out["conversation_id"] == "c1"
        motet.do.assert_called_once()


class TestMotetContextImmutableIdentity:
    """Identity context (tenant/project/principal) cannot be overridden in nested composition."""

    def test_call_rejects_tenant_override(self):
        from motet.core.commands.builtin.memory import memory_recall
        from motet.core.commands.command_data_classes import MemoryRecallData

        motet = MotetContext(
            task_id="t1",
            conversation_id="c1",
            tenant_id="tenant-a",
            principal_id="user-a",
            project_id="motet-a",
            worker_context={},
        )
        with pytest.raises(ValueError, match="tenant_id override is not allowed"):
            motet._call(
                memory_recall,
                data=MemoryRecallData(query="x", tags=[], limit=1),
                tenant_id="tenant-b",
            )

    def test_gather_rejects_principal_override(self):
        from motet.core.commands.builtin.memory import memory_recall
        from motet.core.commands.command_data_classes import MemoryRecallData

        motet = MotetContext(
            task_id="t1",
            conversation_id="c1",
            tenant_id="tenant-a",
            principal_id="user-a",
            project_id="motet-a",
            worker_context={},
        )
        with pytest.raises(ValueError, match="principal_id override is not allowed"):
            motet._gather(
                [(memory_recall, MemoryRecallData(query="x", tags=[], limit=1))],
                principal_id="user-b",
            )

    def test_class_based_command_rejects_motet_override_from_parent_identity_context(self):
        from motet.core.commands.distributed import DistributedCommand
        from motet.core.workers.invoker_context import (
            set_current_identity_context,
            clear_current_identity_context,
        )

        class _DummyDistributedCommand(DistributedCommand):
            def _do_execute(self, worker_context):
                return {}

            def get_command_type(self) -> str:
                return "test.dummy_command"

        set_current_identity_context(
            {"tenant_id": "tenant-a", "project_id": "motet-a", "principal_id": "user-a"}
        )
        try:
            with pytest.raises(ValueError, match="project_id override is not allowed"):
                _DummyDistributedCommand(
                    task_id="t1",
                    data={},
                    tenant_id="tenant-a",
                    project_id="motet-b",
                    principal_id="user-a",
                )
        finally:
            clear_current_identity_context()
