"""
Motet - MotetContext Resource Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-04

Description:
        Resource helpers on MotetContext: tools, memory, agents, models,
    workflows, schedules, commands, conversations, and vault. Single
    operations delegate to the matching command when task context exists.
    Vault binds tenant, principal, and motet from MotetContext — callers
    do not pass a context argument.
    Absence is data; failure is not — helpers raise on infrastructure
    errors except tools.execute (tool observation dict) and agents.list
    (local-discovery fallback).

Dependencies:
    - MotetContext: parent context (quoted type, no decorator import)
    - serialize_memory_items: inner-path recall serialization
    - structlog: agents.list fallback warning
    - Builtin commands: lazy-imported from helper methods

Usage:
    from motet.core.commands.motet_context import MotetContext, get_motet_context
    from motet.core.commands.decorator import MotetContext, get_motet_context

Notes:
    - Must not import decorator at module level (avoids circular imports).
    - Builtin command imports stay lazy inside Motet*Helper methods.
    - Package split of the former single-file MotetContext runtime.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import structlog

from motet.core.commands.response_models import CommandExecutionError
from motet.core.commands.utils import require_context_identity
from motet.core.types import serialize_memory_items

logger = structlog.get_logger(__name__)


def _is_lookup_miss(exc: BaseException) -> bool:
    """True when *exc* means the named item is absent, not that lookup failed."""
    if isinstance(exc, (KeyError, LookupError)):
        return True
    if isinstance(exc, ValueError) and "not found" in str(exc).lower():
        return True
    return False

class MotetToolsHelper:
    """
    Helper that delegates motet.tools.execute to tool_execution command when context exists (ADR-0084).

    When MotetContext has task_id and the current command is not tool_execution, execute()
    delegates via motet.do(tool_execution, data=...). Otherwise uses registry._execute_tool_only.
    Proxies get, list, and other registry methods to the underlying registry.
    """

    __slots__ = ("_motet", "_registry")

    def __init__(self, motet: "MotetContext", registry: Any) -> None:
        self._motet = motet
        self._registry = registry

    def get(self, name: str) -> Any:
        """Return registered tool by name (delegates to registry)."""
        return self._registry.get(name)

    def list(self) -> Dict[str, Any]:
        """Return all registered tools (delegates to registry.list_items)."""
        return self._registry.list_items()

    def execute(
        self,
        name: str,
        params: Dict[str, Any],
        *,
        allow: Optional[set] = None,
        deny: Optional[set] = None,
        timeout: Optional[float] = None,
        role: Optional[str] = None,
        persist_observation: bool = True,
    ) -> Dict[str, Any]:
        """
        Execute a tool. Delegates to tool_execution command when context exists.

        Tool-level failure is returned as ``{"status": "error", "error": ...}``
        so the agentic loop can feed it back to the model. Transport and other
        infrastructure errors raise.

        When allow/deny/role are provided, uses inner path only (registry._execute_tool_only)
        since ToolExecutionData does not carry those; otherwise delegates when not inside
        tool_execution and task_id is set.
        """
        kwargs = dict(
            allow=allow, deny=deny, timeout=timeout, role=role,
            persist_observation=persist_observation,
        )
        # Inner path when policy args are passed (command does not accept them)
        if allow is not None or deny is not None or role is not None:
            return self._registry._execute_tool_only(name, params, **kwargs)
        # Inside tool_execution: use inner path to avoid recursion (accept bare or core.*)
        cmd = getattr(self._motet, "_command", None)
        if cmd and getattr(cmd, "get_command_type", None):
            ct = cmd.get_command_type()
            if ct == "tool_execution" or ct == "core.tool_execution":
                return self._registry._execute_tool_only(name, params, **kwargs)
        # Delegate to command when we have task context
        if getattr(self._motet, "task_id", None):
            from motet.core.commands.builtin.tool import tool_execution
            from motet.core.commands.command_data_classes import ToolExecutionData
            data = ToolExecutionData(tool_name=name, parameters=params)
            try:
                result = self._motet.do(tool_execution, data=data)
            except CommandExecutionError as e:
                # Tool failures are model-visible observations, not infra errors.
                return {"status": "error", "error": e.message or str(e)}
            # Unwrap: tool_execution returns { tool_name, result, executed }
            if isinstance(result, dict) and "result" in result:
                return result["result"]
            return result if isinstance(result, dict) else {"status": "success", "data": result}
        return self._registry._execute_tool_only(name, params, **kwargs)

    def __getattr__(self, name: str) -> Any:
        """Proxy other registry attributes (e.g. describe, parse_line, estimate)."""
        return getattr(self._registry, name)


# Memory command types for inner-path detection (ADR-0084)
_MEMORY_COMMAND_TYPES = frozenset(
    {
        "memory_store",
        "memory_vector_index",
        "memory_search",
        "memory_recall",
        "memory_tag",
        "memory_forget",
    }
)


def _is_memory_command_type(command_type: str) -> bool:
    """True if command_type is a memory command (bare or namespaced, e.g. core.memory_store)."""
    if command_type in _MEMORY_COMMAND_TYPES:
        return True
    if "." in command_type:
        return command_type.split(".")[-1] in _MEMORY_COMMAND_TYPES
    return False


class MotetMemoryHelper:
    """
    Helper that delegates motet.memory.store/recall/tag/forget to memory commands when context exists (ADR-0084).
    When inside a memory command or no task_id, uses manager methods directly (inner path).
    """

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    @property
    def _worker_context(self) -> Dict[str, Any]:
        return getattr(self._motet, "_worker_context", {}) or {}

    def _inside_memory_command(self) -> bool:
        cmd = getattr(self._motet, "_command", None)
        if cmd and getattr(cmd, "get_command_type", None):
            return _is_memory_command_type(cmd.get_command_type())
        return False

    def _should_delegate(self) -> bool:
        if self._inside_memory_command():
            return False
        return bool(getattr(self._motet, "task_id", None))

    def store(self, content: str, type: str = "note", tags: Optional[List[str]] = None, metadata: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Dict[str, Any]:
        """Store memory. Delegates to memory_store command when context exists (ADR-0084)."""
        manager = self._worker_context.get("memory_manager")
        if not manager:
            raise ValueError("Memory manager not available")
        if self._should_delegate():
            from motet.core.commands.builtin.memory import memory_store
            from motet.core.commands.command_data_classes import MemoryStoreData
            scope_type = kwargs.get("scope_type") or kwargs.get("scope")
            if scope_type is not None and hasattr(scope_type, "value"):
                scope_type = scope_type.value  # type: ignore[union-attr]
            long_term = kwargs.get("long_term")
            target_conversation_id = None
            if isinstance(metadata, dict):
                raw_cid = metadata.get("conversation_id")
                if raw_cid:
                    target_conversation_id = str(raw_cid).strip() or None
            if not target_conversation_id:
                raw_cid = kwargs.get("conversation_id")
                if raw_cid:
                    target_conversation_id = str(raw_cid).strip() or None
            data = MemoryStoreData.model_validate({
                "content": content,
                "type": type,
                "tags": tags or [],
                "metadata": metadata or {},
                "scope_type": scope_type,
                "long_term": long_term,
                "conversation_id": target_conversation_id,
            })
            result = self._motet.do(memory_store, data=data)
            return result if isinstance(result, dict) else {"memory_id": result, "stored": True}
        result = manager.store_memory(content=content, type=type, tags=tags or [], metadata=metadata or {}, **kwargs)
        return {"memory_id": result.get("id"), "stored": True}

    def recall(self, query: str = "", limit: int = 10, tags: Optional[List[str]] = None, **kwargs: Any) -> Any:
        """Recall memories. Delegates to memory_recall command when context exists (ADR-0084)."""
        manager = self._worker_context.get("memory_manager")
        if not manager:
            raise ValueError("Memory manager not available")
        min_relevance = float(kwargs.get("min_relevance", 0.5))
        if self._should_delegate():
            from motet.core.commands.builtin.memory import memory_recall
            from motet.core.commands.command_data_classes import MemoryRecallData
            data = MemoryRecallData(
                query=query,
                limit=limit,
                tags=tags or [],
                min_relevance=min_relevance,
                conversation_id=kwargs.get("conversation_id"),
            )
            result = self._motet.do(memory_recall, data=data)
            return result.get("items", result) if isinstance(result, dict) else result
        if query and hasattr(manager, "hybrid_retrieve"):
            # Do not implicitly force current conversation when searching by query.
            # Only scope by conversation when caller explicitly requests it.
            explicit_conversation_id = kwargs.get("conversation_id")
            # Keyword relevance is query coverage (head-biased), so the default
            # floor is meaningful for tagged long reports as well as untagged ones.
            items = manager.hybrid_retrieve(
                query=query,
                limit=limit,
                min_relevance=min_relevance,
                conversation_id=explicit_conversation_id,
                tags=tags or [],
                motet_context=self._motet,
            )
            return serialize_memory_items(items)
        items = manager.recall(tags=tags or [], limit=limit, **kwargs)
        return serialize_memory_items(items)

    def tag(self, tags: Optional[List[str]] = None, op: str = "add", memory_ids: Optional[List[str]] = None, conversation_id: Optional[str] = None, filter_tag: Optional[str] = None, **kwargs: Any) -> Dict[str, Any]:
        """Tag memory. Delegates to memory_tag command when context exists (ADR-0084)."""
        manager = self._worker_context.get("memory_manager")
        if not manager:
            raise ValueError("Memory manager not available")
        if self._should_delegate():
            from motet.core.commands.builtin.memory import memory_tag
            from motet.core.commands.command_data_classes import MemoryTagData
            data = MemoryTagData(
                memory_id=memory_ids[0] if memory_ids else "",
                memory_ids=memory_ids,
                tags=tags or [],
                operation=op,
                filter_tag=filter_tag,
                conversation_id=conversation_id,
            )
            result = self._motet.do(memory_tag, data=data)
            return result if isinstance(result, dict) else {"updated": 0, "ids": []}
        result = manager.retag(
            tags=tags or [],
            op=op,
            memory_ids=memory_ids,
            conversation_id=conversation_id,
            filter_tag=filter_tag,
            motet_context=kwargs.get("motet_context"),
        )
        return {"updated": result.get("updated", 0), "ids": result.get("ids", [])}

    def forget(self, memory_ids: Optional[List[str]] = None, conversation_id: Optional[str] = None, filter_tag: Optional[str] = None, **kwargs: Any) -> Dict[str, Any]:
        """Delete targeted memories. Delegates to memory_forget when context exists (ADR-0084)."""
        manager = self._worker_context.get("memory_manager")
        if not manager:
            raise ValueError("Memory manager not available")
        if self._should_delegate():
            from motet.core.commands.builtin.memory import memory_forget
            from motet.core.commands.command_data_classes import MemoryForgetData
            data = MemoryForgetData(
                memory_ids=memory_ids,
                conversation_id=conversation_id,
                filter_tag=filter_tag,
            )
            result = self._motet.do(memory_forget, data=data)
            if isinstance(result, dict):
                return {
                    "deleted": result.get("deleted", 0),
                    "ids": result.get("ids", []),
                    "vector_deleted": result.get("vector_deleted", 0),
                }
            return {"deleted": 0, "ids": [], "vector_deleted": 0}
        result = manager.forget(
            memory_ids=memory_ids,
            conversation_id=conversation_id,
            filter_tag=filter_tag,
            **kwargs,
        )
        return {
            "deleted": result.get("deleted", 0),
            "ids": result.get("ids", []),
            "vector_deleted": result.get("vector_deleted", 0),
        }

    def __getattr__(self, name: str) -> Any:
        """Proxy other memory manager attributes (e.g. hybrid_retrieve)."""
        manager = self._worker_context.get("memory_manager")
        if manager is None:
            raise AttributeError(f"Memory manager not available (no attribute {name})")
        return getattr(manager, name)


class MotetAgentsHelper:
    """Facade over agent config and agent_turn command (list/get/turn)."""

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    def list(self, principal_roles: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """List visible agents. Delegates to agent_list when task_id set.

        Command-transport failure falls back to in-process discovery and logs
        a warning. Other exceptions propagate.
        """
        if getattr(self._motet, "task_id", None):
            from motet.core.commands.builtin.agents import agent_list
            from motet.core.commands.command_data_classes import AgentListData
            data = AgentListData(principal_roles=principal_roles or [])
            try:
                result = self._motet.do(agent_list, data=data)
                return result.get("agents", [])
            except CommandExecutionError as exc:
                logger.warning(
                    "agents_list_fallback_local",
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
        from motet.core.agents.discovery import list_visible_agents
        return list_visible_agents(principal_roles=principal_roles)

    def get(self, agent_id: str) -> Optional[Any]:
        """Resolve agent config by id. Returns None only when the agent is absent."""
        from motet.core.agents import get_agent_registry, resolve_agent_id

        try:
            reg = get_agent_registry()
            qid = resolve_agent_id(agent_id)
            return reg.get(qid)
        except Exception as exc:
            if _is_lookup_miss(exc):
                return None
            raise

    def turn(self, agent_id: str, messages: List[Any], **kwargs: Any) -> Any:
        """Run a turn with the named agent. Delegates to agent_turn command (ADR-0084)."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError("motet.agents.turn requires task context; use motet.do(agent_turn, data=...) when outside a command")
        from motet.core.orchestration.turn import agent_turn
        from motet.core.commands.command_data_classes import AgentTurnData
        data = AgentTurnData(agent_id=agent_id, messages=messages, context=kwargs.get("context"))
        return self._motet.do(agent_turn, data=data)


class MotetModelsHelper:
    """Facade over model registry and model_inference/model_stream commands."""

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    def list(self, provider: Optional[str] = None) -> List[Any]:
        """List configured model specs. Empty list means none exist."""
        from motet.core.models.registry import model_registry

        return model_registry.list(provider=provider)

    def get(self, provider: str, name: str) -> Optional[Any]:
        """Resolve model spec by provider and name. None only when the spec is absent."""
        from motet.core.models.registry import get_model_spec

        try:
            return get_model_spec(provider, name)
        except Exception as exc:
            if _is_lookup_miss(exc):
                return None
            raise

    def infer(self, provider: str, model_name: str, messages: List[Any], **kwargs: Any) -> Any:
        """Run model inference. Delegates to model_inference command (ADR-0084)."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError("motet.models.infer requires task context; use motet.do(model_inference, data=...) when outside a command")
        from motet.core.commands.builtin.model import model_inference
        from motet.core.commands.command_data_classes import ModelInferenceData
        ms = dict(kwargs.get("model_settings") or {}, provider=provider, model_name=model_name)
        for k in ("temperature", "max_tokens", "stop", "enable_thinking", "reasoning_effort"):
            if k in kwargs:
                ms[k] = kwargs[k]
        data = ModelInferenceData(messages=messages, model_settings=ms, tools=kwargs.get("tools"), request_context=kwargs.get("request_context"), stream=kwargs.get("stream", False))
        return self._motet.do(model_inference, data=data)

    def stream(self, provider: str, model_name: str, messages: List[Any], **kwargs: Any) -> Any:
        """Run model streaming. Delegates to model_stream command (ADR-0084)."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError("motet.models.stream requires task context; use motet.do(model_stream, data=...) when outside a command")
        from motet.core.commands.builtin.model import model_stream
        from motet.core.commands.command_data_classes import ModelStreamData
        ms = dict(kwargs.get("model_settings") or {}, provider=provider, model_name=model_name)
        for k in ("temperature", "max_tokens", "stop", "enable_thinking", "reasoning_effort"):
            if k in kwargs:
                ms[k] = kwargs[k]
        data = ModelStreamData(messages=messages, model_settings=ms, stream_key=kwargs.get("stream_key", ""), tools=kwargs.get("tools"), request_context=kwargs.get("request_context"))
        return self._motet.do(model_stream, data=data)


class MotetWorkflowsHelper:
    """Facade over workflow registry and workflow_execution command."""

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    def list(self) -> List[Any]:
        """List workflow ids visible to the current tenant. Empty list means none exist."""
        from motet.core.workflow.user_catalog import list_visible_workflows

        tenant_id = str(getattr(self._motet, "tenant_id", "") or "").strip()
        return [w.workflow_id for w in list_visible_workflows(tenant_id)]

    def get(self, workflow_id: str) -> Optional[Any]:
        """Resolve workflow definition by id. None only when the workflow is absent."""
        from motet.core.workflow import WorkflowRegistry
        from motet.core.workflow.user_catalog import (
            is_user_workflow_id,
            resolve_user_workflow_for_tenant,
        )

        try:
            if is_user_workflow_id(workflow_id):
                tenant_id = str(getattr(self._motet, "tenant_id", "") or "").strip()
                return resolve_user_workflow_for_tenant(workflow_id, tenant_id)
            return WorkflowRegistry.get(workflow_id)
        except Exception as exc:
            if _is_lookup_miss(exc):
                return None
            raise

    def run(self, workflow_id: str, context: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Any:
        """Run a workflow. Delegates to workflow_execution command (ADR-0084)."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError("motet.workflows.run requires task context; use motet.do(workflow_execution, data=...) when outside a command")
        from motet.core.commands.builtin.workflow import workflow_execution
        from motet.core.commands.command_data_classes import WorkflowExecutionData
        data = WorkflowExecutionData(workflow_id=workflow_id, context=context or {}, **kwargs)
        return self._motet.do(workflow_execution, data=data)


class MotetSchedulesHelper:
    """Facade over schedule commands (create/list)."""

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    def create(self, target_command_type: str, target_command_data: Dict[str, Any], schedule_type: str, **kwargs: Any) -> Any:
        """Schedule a command. Uses ScheduleCommand (class-based) via motet.do()."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError("motet.schedules.create requires task context; use motet.do(ScheduleCommand, data=...) when outside a command")
        from motet.core.commands.builtin.schedule import ScheduleCommand
        from motet.core.commands.command_data_classes import ScheduleData
        data = ScheduleData(target_command_type=target_command_type, target_command_data=target_command_data, schedule_type=schedule_type, **kwargs)
        # Propagate identity so scheduled rows stamp the caller's tenant/principal
        # (otherwise DistributedCommand defaults tenant_id to "default" and
        # lifecycle tools reject cancel/suspend as cross-tenant).
        return self._motet.do(
            ScheduleCommand(
                task_id=self._motet.task_id,
                conversation_id=getattr(self._motet, "conversation_id", "") or "",
                tenant_id=getattr(self._motet, "tenant_id", "") or "",
                principal_id=getattr(self._motet, "principal_id", "") or "",
                motet_id=getattr(self._motet, "motet_id", "") or "",
                data=data,
            )
        )

    def list(self) -> List[Any]:
        """List schedules from worker context schedule manager if available."""
        manager = getattr(self._motet, "_worker_context", {}).get("schedule_manager")
        if manager and hasattr(manager, "list_schedules"):
            return manager.list_schedules()
        return []


class MotetCommandsHelper:
    """
    ADR-0084: Facade for command discovery and run-by-type (dynamic dispatch).

    Use when you have a command type string (e.g. from API or workflow config) and want to
    list available commands or execute by type without importing each command.
    """

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    def list(self, bundle_id: Optional[str] = None) -> List[str]:
        """List registered command type identifiers (optionally filtered by bundle_id)."""
        from motet.core.commands.command_type_registry import command_type_registry
        return command_type_registry.get_command_types(bundle_id=bundle_id)

    def get(self, command_type: str) -> Optional[Any]:
        """Resolve command type to implementation (function or class). Returns None if not registered."""
        from motet.core.commands.command_type_registry import command_type_registry
        from motet.core.commands.distributed import DistributedCommand
        DistributedCommand._ensure_commands_registered()
        # Accept bare name (e.g. "tool_execution") or qualified ("core.tool_execution")
        key = command_type
        if not key.startswith("core.") and command_type_registry.get(key) is None:
            key = "core." + key
        reg = command_type_registry.get(key)
        return reg.implementation if reg else None

    def run(self, command_type: str, data: Any, **kwargs: Any) -> Any:
        """Execute a command by type. Delegates to motet.do(implementation, data=...). Requires task context."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError("motet.commands.run requires task context; use motet.do(cmd, data=...) when outside a command")
        impl = self.get(command_type)
        if impl is None:
            available = self.list()
            raise ValueError(f"Unknown command type: {command_type}. Available: {available[:20]}{'...' if len(available) > 20 else ''}")
        return self._motet.do(impl, data=data, **kwargs)


class MotetConversationsHelper:
    """
    ADR-0084: Facade over conversation commands (list/get/clear/register/rename).

    Delegates to conversations_list, conversation_get, conversation_clear,
    conversation_register, conversation_rename when task context exists.
    list() uses inner path (list_conversations_sync) when no task_id; get/clear/register/rename
    require task context and raise if absent.
    """

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    def _require_identity(self) -> tuple[str, str, str]:
        """Require non-empty motet/tenant/principal identity in MotetContext."""
        motet_id, tenant_id, principal_id = require_context_identity(
            self._motet,
            operation="motet.conversations.list",
        )
        return motet_id, tenant_id, principal_id

    def list(
        self,
        limit: int = 100,
        agent_id: Optional[str] = None,
        surface_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List conversations. Delegates to conversations_list when task_id set; else uses list_conversations_sync."""
        if getattr(self._motet, "task_id", None):
            from motet.core.commands.builtin.conversation import conversations_list
            from motet.core.commands.command_data_classes import ListConversationsData
            result = self._motet.do(
                conversations_list,
                data=ListConversationsData.model_validate(
                    {
                        "limit": limit,
                        "agent_id": agent_id,
                        "surface_id": surface_id,
                    }
                ),
            )
            return result.get("conversations", [])
        from motet.core.agents import resolve_agent_id
        from motet.core.conversations.registry import list_conversations_sync
        motet_id, tenant_id, principal_id = self._require_identity()
        effective_agent_id = resolve_agent_id(agent_id)
        convs = list_conversations_sync(
            motet_id=motet_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            limit=limit,
            agent_id=effective_agent_id,
            surface_id=surface_id,
        )
        return convs

    def get(self, conversation_id: str) -> Dict[str, Any]:
        """Get one conversation (history + counts). Delegates to conversation_get. Requires task context."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError(
                "motet.conversations.get requires task context; use motet.do(conversation_get, data=...) when outside a command"
            )
        from motet.core.commands.builtin.conversation import conversation_get
        from motet.core.commands.command_data_classes import GetConversationData
        return self._motet.do(conversation_get, data=GetConversationData(conversation_id=conversation_id))

    def clear(self, conversation_id: str) -> Dict[str, Any]:
        """Clear a conversation and isolated descendants (registry + memory/vector). Delegates to conversation_clear. Requires task context."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError(
                "motet.conversations.clear requires task context; use motet.do(conversation_clear, data=...) when outside a command"
            )
        from motet.core.commands.builtin.conversation import conversation_clear
        from motet.core.commands.command_data_classes import ClearConversationData
        return self._motet.do(conversation_clear, data=ClearConversationData(conversation_id=conversation_id))

    def register(
        self,
        conversation_id: str,
        title: Optional[str] = None,
        agent_id: Optional[str] = None,
        surface_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Register or touch a conversation. Delegates to conversation_register. Requires task context."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError(
                "motet.conversations.register requires task context; use motet.do(conversation_register, data=...) when outside a command"
            )
        from motet.core.commands.builtin.conversation import conversation_register
        from motet.core.commands.command_data_classes import RegisterConversationData
        return self._motet.do(
            conversation_register,
            data=RegisterConversationData(
                conversation_id=conversation_id,
                title=title,
                agent_id=agent_id,
                surface_id=surface_id,
            ),
        )

    def rename(self, conversation_id: str, title: str) -> Dict[str, Any]:
        """Rename a conversation. Delegates to conversation_rename. Requires task context."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError(
                "motet.conversations.rename requires task context; use motet.do(conversation_rename, data=...) when outside a command"
            )
        from motet.core.commands.builtin.conversation import conversation_rename
        from motet.core.commands.command_data_classes import UpdateConversationTitleData
        return self._motet.do(
            conversation_rename,
            data=UpdateConversationTitleData(conversation_id=conversation_id, title=title),
        )


_VAULT_CONTEXT_ARG_ERROR = (
    "motet.vault.{method}() does not take context; "
    "identity comes from the current MotetContext"
)


class MotetVaultHelper:
    """
    Vault helper bound to the current MotetContext.

    Forwards to the process-wide vault client with this command's identity.
    Callers cannot supply a different principal or tenant.
    """

    __slots__ = ("_motet", "_client")

    def __init__(self, motet: "MotetContext", client: Any) -> None:
        self._motet = motet
        self._client = client

    def _bound_context(self) -> Any:
        require_context_identity(self._motet, operation="motet.vault")
        return self._motet

    @staticmethod
    def _reject_context_kwarg(kwargs: Dict[str, Any], method: str) -> None:
        if "context" in kwargs:
            raise TypeError(_VAULT_CONTEXT_ARG_ERROR.format(method=method))

    def get_credential(
        self, credential_key: str, **kwargs: Any
    ) -> Optional[Dict[str, Any]]:
        """Return the stored credential dict, or None when absent."""
        self._reject_context_kwarg(kwargs, "get_credential")
        return self._client.get_credential(
            credential_key, self._bound_context(), **kwargs
        )

    def store_credential(
        self,
        credential_key: str,
        credential_data: Dict[str, Any],
        **kwargs: Any,
    ) -> bool:
        """Store a credential scoped to this command's tenant and principal."""
        self._reject_context_kwarg(kwargs, "store_credential")
        return self._client.store_credential(
            credential_key,
            credential_data,
            self._bound_context(),
            **kwargs,
        )

    def delete_credential(self, credential_key: str, **kwargs: Any) -> bool:
        """Delete a credential for this command's tenant and principal."""
        self._reject_context_kwarg(kwargs, "delete_credential")
        return self._client.delete_credential(
            credential_key, self._bound_context(), **kwargs
        )

    def get_api_key(self, service_name: str, **kwargs: Any) -> Optional[str]:
        """Return the API key string for a provider, or None when absent."""
        self._reject_context_kwarg(kwargs, "get_api_key")
        return self._client.get_api_key(service_name, self._bound_context(), **kwargs)

    def get_bearer_token(self, service_name: str, **kwargs: Any) -> Optional[str]:
        """Return a bearer token for a service, or None when absent."""
        self._reject_context_kwarg(kwargs, "get_bearer_token")
        return self._client.get_bearer_token(
            service_name, self._bound_context(), **kwargs
        )

    def get_oauth_tokens(
        self, service_name: str, **kwargs: Any
    ) -> Optional[Dict[str, Any]]:
        """Return OAuth token data for a service, or None when absent."""
        self._reject_context_kwarg(kwargs, "get_oauth_tokens")
        return self._client.get_oauth_tokens(
            service_name, self._bound_context(), **kwargs
        )
