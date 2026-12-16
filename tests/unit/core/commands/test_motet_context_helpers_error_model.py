"""
Unit tests for MotetContext helper error model (ADR-0148).

Absence is data; failure is not. Helpers raise on infrastructure /
transport failure. tools.execute returns a tool observation dict.
agents.list logs and falls back to local discovery.
"""

from unittest.mock import Mock, patch

import pytest

from motet.core.commands.context.helpers import MotetAgentsHelper, MotetToolsHelper
from motet.core.commands.context import MotetContext
from motet.core.commands.response_models import CommandExecutionError


def _command_error(message: str = "transport failed") -> CommandExecutionError:
    return CommandExecutionError(
        error_type="CommandFailed",
        message=message,
        details={},
        recoverable=False,
        command_type="test",
        command_id="cmd-1",
    )


def _delegating_memory_motet() -> MotetContext:
    motet = MotetContext(
        task_id="task-1",
        worker_context={"memory_manager": Mock()},
    )
    motet.do = Mock(side_effect=_command_error())
    return motet


class TestMemoryHelperRaisesOnTransportFailure:
    def test_store_raises(self):
        motet = _delegating_memory_motet()
        with pytest.raises(CommandExecutionError, match="transport failed"):
            motet.memory.store("x")

    def test_recall_raises(self):
        motet = _delegating_memory_motet()
        with pytest.raises(CommandExecutionError, match="transport failed"):
            motet.memory.recall(query="x")

    def test_store_row_raises(self):
        motet = _delegating_memory_motet()
        motet._continuation_state = lambda: object()  # store_row is a command only inside a resumable body
        with pytest.raises(CommandExecutionError, match="transport failed"):
            motet.memory.store_row("x", "conversation_transcript")

    def test_forget_raises(self):
        motet = _delegating_memory_motet()
        with pytest.raises(CommandExecutionError, match="transport failed"):
            motet.memory.forget(memory_ids=["m1"])

    def test_recall_empty_list_is_absence(self):
        motet = MotetContext(
            task_id="task-1",
            worker_context={"memory_manager": Mock()},
        )
        motet.do = Mock(return_value={"items": []})
        assert motet.memory.recall(query="nothing") == []


class TestToolsExecuteKeepsObservationDict:
    def test_tool_failure_returns_error_dict(self):
        motet = MotetContext(task_id="task-1", worker_context={"tool_registry": Mock()})
        motet.do = Mock(side_effect=_command_error("tool blew up"))
        helper = MotetToolsHelper(motet, motet.tools._registry)
        out = helper.execute("core.web_search", {"query": "x"})
        assert out == {"status": "error", "error": "tool blew up"}

    def test_non_command_error_raises(self):
        motet = MotetContext(task_id="task-1", worker_context={"tool_registry": Mock()})
        motet.do = Mock(side_effect=RuntimeError("invoker down"))
        helper = MotetToolsHelper(motet, motet.tools._registry)
        with pytest.raises(RuntimeError, match="invoker down"):
            helper.execute("core.web_search", {"query": "x"})


class TestAgentsListFallback:
    def test_command_error_logs_and_falls_back(self):
        motet = MotetContext(task_id="task-1", worker_context={})
        motet.do = Mock(side_effect=_command_error())
        with patch(
            "motet.core.agents.discovery.list_visible_agents",
            return_value=[{"qualified_id": "core.default"}],
        ) as mock_list:
            with patch("motet.core.commands.context.helpers.logger.warning") as mock_warn:
                out = motet.agents.list()
        assert out == [{"qualified_id": "core.default"}]
        mock_list.assert_called_once()
        mock_warn.assert_called_once()
        assert mock_warn.call_args.args[0] == "agents_list_fallback_local"

    def test_other_errors_propagate(self):
        motet = MotetContext(task_id="task-1", worker_context={})
        motet.do = Mock(side_effect=ImportError("agents module missing"))
        with pytest.raises(ImportError, match="agents module missing"):
            motet.agents.list()


class TestGetAndListRaiseOnInfra:
    def test_models_list_propagates(self):
        motet = MotetContext(worker_context={})
        with patch(
            "motet.core.models.registry.model_registry.list",
            side_effect=RuntimeError("registry down"),
        ):
            with pytest.raises(RuntimeError, match="registry down"):
                motet.models.list()

    def test_models_get_none_on_lookup_miss_only(self):
        motet = MotetContext(worker_context={})
        with patch(
            "motet.core.models.registry.get_model_spec",
            side_effect=KeyError("openai/missing"),
        ):
            assert motet.models.get("openai", "missing") is None
        with patch(
            "motet.core.models.registry.get_model_spec",
            side_effect=ImportError("models package broken"),
        ):
            with pytest.raises(ImportError):
                motet.models.get("openai", "gpt-4o")

    def test_workflows_list_propagates(self):
        motet = MotetContext(worker_context={})
        with patch(
            "motet.core.workflow.user_catalog.list_visible_workflows",
            side_effect=RuntimeError("catalog down"),
        ):
            with pytest.raises(RuntimeError, match="catalog down"):
                motet.workflows.list()

    def test_workflows_get_none_on_not_found(self):
        motet = MotetContext(worker_context={})
        with patch(
            "motet.core.workflow.user_catalog.is_user_workflow_id",
            return_value=False,
        ), patch(
            "motet.core.workflow.WorkflowRegistry.get",
            side_effect=ValueError("Workflow 'gone' not found in registry"),
        ):
            assert motet.workflows.get("gone") is None

    def test_agents_get_none_on_lookup_miss_only(self):
        helper = MotetAgentsHelper(MotetContext(worker_context={}))
        with patch(
            "motet.core.agents.get_agent_registry",
            side_effect=ImportError("registry import failed"),
        ):
            with pytest.raises(ImportError):
                helper.get("core.default")


class TestSdkProtocolsSatisfied:
    def test_runtime_helpers_match_sdk_protocols(self):
        from motet_sdk.context import (
            AgentsHelper,
            CommandsHelper,
            ConversationsHelper,
            MemoryHelper,
            ModelsHelper,
            SchedulesHelper,
            ToolsHelper,
            VaultHelper,
            WorkflowsHelper,
        )

        motet = MotetContext(
            worker_context={
                "memory_manager": Mock(),
                "tool_registry": Mock(),
                "vault_client": Mock(),
            }
        )
        assert isinstance(motet.memory, MemoryHelper)
        assert isinstance(motet.tools, ToolsHelper)
        assert isinstance(motet.agents, AgentsHelper)
        assert isinstance(motet.models, ModelsHelper)
        assert isinstance(motet.workflows, WorkflowsHelper)
        assert isinstance(motet.schedules, SchedulesHelper)
        assert isinstance(motet.commands, CommandsHelper)
        assert isinstance(motet.conversations, ConversationsHelper)
        assert isinstance(motet.vault, VaultHelper)
