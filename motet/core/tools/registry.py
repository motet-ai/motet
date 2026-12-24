"""
Motet - Tool Registry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Comprehensive tool registry system for the Motet distributed framework.
    Provides centralized tool registration, discovery, and execution with
    comprehensive observability, resilience patterns, and performance monitoring.
    Includes tool validation, error handling, and distributed coordination.

Dependencies:
    - pydantic: Data validation and model definitions
    - motet_sdk.motet_namespace: checked_tool_params, the one check of a call's parameters against a tool's schema model
    - motet.core.bundles.bundle_names: serving_bundle, the installed bundle that serves a tool
    - structlog: Structured logging and observability
    - typing: Type hints and annotations
    - Observability and metrics system
    - Resilience patterns and circuit breakers

Usage:
    from motet.core.tools.registry import ToolRegistry

    def my_tool(params: Dict[str, Any]) -> Dict[str, Any]:
        return {"result": "success"}

    registry = ToolRegistry()
    registry.register(name="my_tool", description="Description of my tool", func=my_tool)
    names = registry.get_all_tool_names()

    # Register a batch (one lock, one log line)
    registry.register_many([
        {"name": "mcp.weather.forecast", "description": "Forecast", "func": forecast},
    ])

Notes:
    - Provides centralized tool registration and discovery
    - Includes comprehensive observability and metrics
    - Supports resilience patterns and circuit breakers
    - Includes tool validation and error handling
    - Supports distributed tool execution
    - Integrates with observability and tracing systems
    - Includes performance monitoring and latency tracking
    - Per-execution conversation/task/schedule fields come from
      ``get_tool_execution_context()`` (MotetContext), not MotetStack attrs
    - ``set_runtime_stack(None)`` is cosmetic; the getter falls through to
      the process MotetStack
    - A bundle's tool runs marked with its bundle
      (``bundle_names.serving_bundle`` its registered name, from the installed catalog), which is
      whose ``motet.state`` it reads; it runs through ``run_blocking_io``. Core, MCP and the other reserved namespaces are
      not a bundle's and run inline.
    - ``asks_person=True`` at registration makes every call of the tool ask
      the person first (``oversight.call_gate.asks_person``); a predicate
      over the call's arguments makes the calls it names ask
      (``RegisteredTool.asks_person_for``)
    - ``describe_call`` gives a waiting call in words for the approval card
      (``oversight.call_summary``)
    - ``register_many`` and ``unregister_by_prefix`` log one line per batch,
      not per tool: a seat's console drains at serial speed and blocks the
      process when it falls behind
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from pydantic import BaseModel, Field
from typing import Any, Callable, Coroutine, Dict, Optional, List, Set, Tuple, Union, cast, get_args

import structlog
from motet_sdk.motet_namespace import ToolInputError, checked_tool_params
from motet.core.bundles.bundle_names import serving_bundle
from motet_sdk.bundle_types import namespace_of

from ..config import Config, get_config
from ..observability.metrics import observe_tool_latency, increment_tool_errors, increment_tool_requests
from ..observability.tracing import get_tracer
from ..registry import RegistryScope, ScopeFilter, RegistryEntry, ScopedRegistry, scope_from_qualified_name
from ..resilience import get_breaker
from ..workers.concurrency_primitives import worker_sleep, WorkerLocal


ToolFunc = Callable[[Dict[str, Any]], Dict[str, Any]]  # ADR-0033: Synchronous tools


# One MotetStack per process (set at worker boot). A task-local pointer
# lets a command temporarily publish the same stack without hiding it
# from sibling tasks whose ContextVar was never set on the boot task.
_runtime_stack: Optional[Any] = None
_runtime_stack_task = WorkerLocal()


def set_runtime_stack(stack: Any) -> None:
    """
    Publish the process MotetStack and store the pointer for this task.

    A non-None stack becomes the process default so later Taskiq tasks
    can still resolve it. This task also stores the pointer. Storing
    None is cosmetic: ``get_runtime_stack`` ignores a task-local None
    and returns the process default, so one command's ``finally`` cannot
    hide the stack from siblings.

    Args:
        stack: MotetStack instance with memory, tools, etc.
    """
    global _runtime_stack
    if stack is not None:
        _runtime_stack = stack
    _runtime_stack_task.stack = stack


def get_runtime_stack() -> Optional[Any]:
    """
    Return this task's stack pointer when it is a real stack, else the
    process MotetStack.

    A task-local None is ignored. ``set_runtime_stack(None)`` after a
    tool run does not hide the process default.

    Returns:
        MotetStack instance if set, None otherwise
    """
    if _runtime_stack_task.has("stack"):
        local = _runtime_stack_task.stack
        if local is not None:
            return local
    return _runtime_stack


def get_tool_execution_context() -> Dict[str, Any]:
    """Conversation, task, and schedule fields for this command.

    Reads MotetContext (task-local). Do not stamp these onto the process
    MotetStack — concurrent tool_execution commands share that object.
    """
    try:
        from motet.core.commands.context import get_motet_context

        motet = get_motet_context()
    except RuntimeError:
        return {}
    from motet.core.commands.command_data_classes import SCHEDULE_CONTEXT_KEYS

    metadata = getattr(motet, "metadata", None) or {}
    out: Dict[str, Any] = {
        "conversation_id": motet.conversation_id or "",
        "task_id": motet.task_id or "",
    }
    for key in SCHEDULE_CONTEXT_KEYS:
        val = metadata.get(key)
        if key == "principal_roles":
            out[key] = val or []
        elif key == "enable_thinking":
            out[key] = val
        else:
            out[key] = val or ""
    return out


def _coerce_boolean_null_params(
    schema: type[BaseModel], params: Dict[str, Any]
) -> Tuple[Dict[str, Any], List[str]]:
    """Coerce boolean arguments to ``None`` for ``string | null`` schema fields.

    Small local models occasionally emit ``false``/``true`` for optional string
    parameters (e.g. ``execute_js: false`` where the schema is ``string | null``,
    ADR-0115), which fails Pydantic validation and burns a reasoning iteration on
    the retry. When a field's annotation accepts ``None`` and ``str`` but no
    boolean or numeric type, a boolean argument can only mean "not provided", so
    it is coerced to ``None`` instead of rejecting the whole call.

    Returns the (possibly copied) params and the list of coerced field names.
    """
    coerced: Optional[Dict[str, Any]] = None
    changed: List[str] = []
    for field_name, field in schema.model_fields.items():
        if not isinstance(params.get(field_name), bool):
            continue
        args = get_args(field.annotation)
        if not args or type(None) not in args or str not in args:
            continue
        if any(t in args for t in (bool, int, float)):
            continue
        if coerced is None:
            coerced = dict(params)
        coerced[field_name] = None
        changed.append(field_name)
    return (coerced if coerced is not None else params), changed


def _should_offload_bundle_tool(reg: "RegisteredTool") -> bool:
    """True when a bundle's tool (an installed bundle serves its name) should run via run_blocking_io."""
    return bool(serving_bundle(getattr(reg, "name", "") or ""))


class RegisteredTool(BaseModel):
    name: str
    description: str
    func: ToolFunc
    tool_schema: Optional[Union[type[BaseModel], Dict[str, Any]]] = Field(
        default=None,
        alias="schema",
    )  # Pydantic model or MCP JSON Schema dict
    
    model_config = {"arbitrary_types_allowed": True, "populate_by_name": True}
    triggers: List[str] = Field(default_factory=list)
    priority: int = 10
    estimate_tokens: Optional[Callable[[Dict[str, Any]], int]] = None
    observation_formatter: Optional[Callable[[Dict[str, Any]], str]] = None
    breaker_failure_threshold: Optional[int] = None
    breaker_reset_timeout_seconds: Optional[float] = None
    max_retries: int = 0
    retry_backoff_seconds: float = 0.5
    category: str = "general"
    # Optional planner hints
    default_timeout_seconds: Optional[float] = None
    suggested_max_calls: Optional[int] = None
    cost_class: Optional[str] = None  # "low"|"medium"|"high" or custom

    # Presentation hints (used by higher-level reasoning to decide if an additional
    # post-processing LLM call is required, how to clip the live observation, and
    # how to render outputs deterministically). Kept as a dict so MCP YAML and
    # bundle @motet.tool can supply the same keys.
    #
    # Example:
    # {
    #   "user_facing": true,
    #   "requires_llm": false,
    #   "content_kind": "list",
    #   "observation_clip": "tail",  # or "head" (default)
    #   "observation_max_chars": 120000,  # own live-observation ceiling (default: clip-side budget)
    #   "observation_media": "image",  # attach artifact-backed vision sidecar
    #   "drop_arguments": ["filename"],  # hide and strip last-mile
    #   "activity": "Searching your files",  # the call's row in a client's activity rail
    # }
    presentation: Optional[Dict[str, Any]] = None
    
    @property
    def json_schema(self) -> Dict[str, Any]:
        """The tool's parameters as JSON Schema; empty when it declares none."""
        from motet.core.commands.context.descriptors import tool_json_schema

        return tool_json_schema(self)

    # Data capabilities for trace-based reasoning
    data_types: List[str] = Field(default_factory=list)  # Types of data this tool can provide
    keywords: List[str] = Field(default_factory=list)    # Keywords that indicate this tool should be used


    # ADR-0110 artifact preparation manifest. Tools with a prep manifest are
    # hidden from ordinary agent tool export by default while remaining
    # available to the preparation selector/planner surface.
    prep_manifest: Optional[Any] = None
    expose_to_agents: bool = True

    # A call asks the person first: the approval gate (``oversight.call_gate``) waits for their yes, and a call
    # nothing can wait for them on is refused where it runs, unless the organization's tool policy allows the tool
    # by name. True asks on every call; a predicate over the call's arguments asks on the calls it names.
    asks_person: Union[bool, Callable[[Dict[str, Any]], bool]] = False

    # A call in words, for its approval card: built from the arguments by the tool's own code
    # (``oversight.call_summary.CallSummary``), or None.
    describe_call: Optional[Callable[[Dict[str, Any]], Any]] = None

    def asks_person_for(self, params: Dict[str, Any]) -> bool:
        """Whether a call with ``params`` asks the person first (``asks_person``)."""
        return bool(self.asks_person(params) if callable(self.asks_person) else self.asks_person)



class ToolRegistry(ScopedRegistry[RegisteredTool]):
    """Thread-safe tool registry (ADR-0069: watcher thread mutates while tasks read)."""

    def __init__(self) -> None:
        super().__init__(registry_name="tool_registry")
        self._log = structlog.get_logger()
        self._cfg: Optional[Config] = None
        self._role_policies: Optional[Dict[str, Set[str]]] = None  # Cached role policies

    def set_config(self, cfg: Config) -> None:
        self._cfg = cfg
        # Parse and cache role policies at config time (performance optimization)
        if cfg.tool_role_policies_json:
            try:
                parsed = json.loads(cfg.tool_role_policies_json)
                self._role_policies = {role: set(tools) for role, tools in parsed.items()}
            except Exception as exc:
                self._log.warning("tool_policy_parse_error", error=str(exc), component="tool")
                self._role_policies = None
        else:
            self._role_policies = None

    def set_runtime_stack(self, stack: Any) -> None:
        """
        Set the runtime stack for the current worker/thread/greenlet.
        
        Delegates to the module-level set_runtime_stack() function.
        """
        try:
            set_runtime_stack(stack)
        except Exception as e:
            # best-effort set; stack may be unavailable in some contexts
            self._log.debug("set_runtime_stack_failed", error=str(e))

    def register(  # type: ignore[override]  # domain-specific signature (RegistryProtocol §152)
        self,
        name: str,
        item: Optional[RegisteredTool] = None,
        *,
        scope: Optional[RegistryScope] = None,
        metadata: Optional[Dict[str, Any]] = None,
        # Tool-specific registration args (ADR-0089)
        description: Optional[str] = None,
        func: Optional[ToolFunc] = None,
        tool_schema: Optional[type[BaseModel]] = None,
        triggers: Optional[List[str]] = None,
        priority: int = 10,
        estimate_tokens: Optional[Callable[[Dict[str, Any]], int]] = None,
        observation_formatter: Optional[Callable[[Dict[str, Any]], str]] = None,
        breaker_failure_threshold: Optional[int] = None,
        breaker_reset_timeout_seconds: Optional[float] = None,
        max_retries: int = 0,
        retry_backoff_seconds: float = 0.5,
        category: str = "general",
        default_timeout_seconds: Optional[float] = None,
        suggested_max_calls: Optional[int] = None,
        cost_class: Optional[str] = None,
        data_types: Optional[List[str]] = None,
        keywords: Optional[List[str]] = None,
        presentation: Optional[Dict[str, Any]] = None,
        prep_manifest: Optional[Any] = None,
        expose_to_agents: Optional[bool] = None,
        asks_person: Union[bool, Callable[[Dict[str, Any]], bool]] = False,
        describe_call: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> None:
        if item is None:
            item = self._build_tool(
                name,
                description=description,
                func=func,
                tool_schema=tool_schema,
                triggers=triggers,
                priority=priority,
                estimate_tokens=estimate_tokens,
                observation_formatter=observation_formatter,
                breaker_failure_threshold=breaker_failure_threshold,
                breaker_reset_timeout_seconds=breaker_reset_timeout_seconds,
                max_retries=max_retries,
                retry_backoff_seconds=retry_backoff_seconds,
                category=category,
                default_timeout_seconds=default_timeout_seconds,
                suggested_max_calls=suggested_max_calls,
                cost_class=cost_class,
                data_types=data_types,
                keywords=keywords,
                presentation=presentation,
                prep_manifest=prep_manifest,
                expose_to_agents=expose_to_agents,
                asks_person=asks_person,
                describe_call=describe_call,
            )

        super().register(name, item, scope=scope or scope_from_qualified_name(name), metadata=metadata)

    def register_many(self, specs: List[Dict[str, Any]]) -> List[str]:
        """
        Register many tools at once: one registry lock, one log line.

        Each spec is :meth:`register`'s keyword arguments, ``name`` included.
        A spec that cannot be built is logged and skipped; the rest register.
        Bulk callers use this (the MCP watcher registers a service's whole
        tool list) so a seat's serial console does not get a line per tool.
        Returns the names registered, in order.
        """
        built: List[Tuple[str, RegisteredTool, Optional[RegistryScope], Optional[Dict[str, Any]]]] = []
        for spec in specs:
            args = dict(spec)
            name = args.pop("name")
            scope = args.pop("scope", None)
            metadata = args.pop("metadata", None)
            item = args.pop("item", None)
            try:
                if item is None:
                    item = self._build_tool(name, **args)
            except Exception as exc:
                self._log.warning("tool_register_failed", tool_name=name, error=str(exc),
                                  error_type=type(exc).__name__, component="tool")
                continue
            built.append((name, item, scope or scope_from_qualified_name(name), metadata))
        if not built:
            return []
        return super().register_many(built)

    def _build_tool(
        self,
        name: str,
        *,
        description: Optional[str] = None,
        func: Optional[ToolFunc] = None,
        tool_schema: Optional[type[BaseModel]] = None,
        triggers: Optional[List[str]] = None,
        priority: int = 10,
        estimate_tokens: Optional[Callable[[Dict[str, Any]], int]] = None,
        observation_formatter: Optional[Callable[[Dict[str, Any]], str]] = None,
        breaker_failure_threshold: Optional[int] = None,
        breaker_reset_timeout_seconds: Optional[float] = None,
        max_retries: int = 0,
        retry_backoff_seconds: float = 0.5,
        category: str = "general",
        default_timeout_seconds: Optional[float] = None,
        suggested_max_calls: Optional[int] = None,
        cost_class: Optional[str] = None,
        data_types: Optional[List[str]] = None,
        keywords: Optional[List[str]] = None,
        presentation: Optional[Dict[str, Any]] = None,
        prep_manifest: Optional[Any] = None,
        expose_to_agents: Optional[bool] = None,
        asks_person: Union[bool, Callable[[Dict[str, Any]], bool]] = False,
        describe_call: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> RegisteredTool:
        """The ``RegisteredTool`` that :meth:`register`'s keyword arguments describe."""
        if description is None or func is None:
            raise ValueError("register requires either item or both description and func")

        resolved_expose_to_agents = bool(expose_to_agents) if expose_to_agents is not None else prep_manifest is None

        return RegisteredTool(
            name=name,
            description=description,
            func=func,
            schema=tool_schema,
            triggers=list(triggers or []),
            priority=priority,
            estimate_tokens=estimate_tokens,
            observation_formatter=observation_formatter,
            breaker_failure_threshold=breaker_failure_threshold,
            breaker_reset_timeout_seconds=breaker_reset_timeout_seconds,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
            category=category,
            default_timeout_seconds=default_timeout_seconds,
            suggested_max_calls=suggested_max_calls,
            cost_class=cost_class,
            data_types=list(data_types or []),
            keywords=list(keywords or []),
            presentation=presentation,
            prep_manifest=prep_manifest,
            expose_to_agents=resolved_expose_to_agents,
            asks_person=asks_person,
            describe_call=describe_call,
        )

    # get / get_entry / list_items / list_entries inherited from ScopedRegistry

    def supports(self, name: str) -> bool:
        return self.get(name) is not None

    def get_all_tool_names(self) -> List[str]:
        """Return a sorted list of all registered tool names."""
        return sorted(self.list_items().keys())

    def unregister(self, key: str) -> bool:
        """
        Remove a single tool by exact name (registry key).
        Returns True if the tool was found and removed, False otherwise.
        """
        return super().unregister(key)

    def unregister_by_prefix(self, prefix: str) -> int:
        """
        Remove all tools whose name starts with prefix (ADR-0069).
        Used to unregister all tools for an MCP service: prefix = f"mcp.{service_id}.".
        Returns the number of tools removed.
        """
        return len(super().unregister_many([n for n in self.list_items() if n.startswith(prefix)]))

    def get_scope(self, name: str) -> Optional[RegistryScope]:
        """Return scope metadata for a tool name."""
        entry = self.get_entry(name)
        return entry.scope if entry else None

    def list_visible(self, scope_filter: ScopeFilter) -> Dict[str, RegisteredTool]:
        """Return tools visible to the given request context."""
        return super().list_visible(scope_filter)

    def list_visible_entries(self, scope_filter: ScopeFilter) -> List[RegistryEntry[RegisteredTool]]:
        """Return visible entries with scope metadata."""
        return super().list_visible_entries(scope_filter)

    def unregister_bundle(self, bundle_id: str) -> List[str]:
        """Remove every tool the bundle ``bundle_id`` registered (its scope's ``bundle_id``) and return the keys."""
        removed_keys = sorted(entry.key for entry in self.list_entries() if entry.scope.bundle_id == bundle_id)
        super().unregister_many(removed_keys)
        return removed_keys

    def unregister_namespace(self, namespace: str) -> List[str]:
        """
        Remove all tools in a namespace and return removed keys.

        Matches entries whose visibility namespace is ``namespace`` and any key
        prefixed with ``{namespace}.``.
        """
        removed_keys = sorted(
            entry.key
            for entry in self.list_entries()
            if entry.scope.namespace == namespace or entry.key.startswith(f"{namespace}.")
        )
        super().unregister_many(removed_keys)
        return removed_keys

    def estimate(self, name: str, params: Dict[str, Any]) -> int:
        rt = self.get(name)
        if not rt or not rt.estimate_tokens:
            return 10
        try:
            return int(rt.estimate_tokens(params))
        except Exception as e:
            # fallback to default token estimate
            self._log.debug("estimate_tokens_failed", tool=name, error=str(e))
            return 10

    def format_observation(self, name: str, result: Dict[str, Any]) -> Optional[str]:
        rt = self.get(name)
        if not rt:
            return None
        if rt.observation_formatter:
            try:
                return rt.observation_formatter(result)
            except Exception as e:
                # fallback when formatter raises; caller handles None
                self._log.debug("observation_formatter_failed", tool=name, error=str(e))
                return None
        if "status" in result and "error" in result:
            return f"{name}(status={result['status']}, error={result['error']})"
        if "status" in result:
            return f"{name}(status={result['status']})"
        if "result" in result:
            return f"{name}(result={result['result']})"
        if "error" in result:
            return f"{name}(error={result['error']})"
        return f"{name}(ok)"

    def describe(self, *, audience: str = "agent") -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for rt in self.list_items().values():
            if audience == "agent" and not rt.expose_to_agents:
                continue
            if audience == "prep_planner" and rt.prep_manifest is None:
                continue
            schema_json = None
            try:
                if isinstance(rt.tool_schema, type) and issubclass(rt.tool_schema, BaseModel):
                    schema_json = rt.tool_schema.model_json_schema()
                elif isinstance(rt.tool_schema, dict):
                    schema_json = dict(rt.tool_schema)
                else:
                    schema_json = None
            except Exception as e:
                # best-effort schema extraction; fallback to None for describe output
                self._log.debug("schema_extraction_failed", tool=rt.name, error=str(e))
                schema_json = None
            if schema_json is not None and rt.presentation:
                try:
                    from motet.core.tools.presentation import (
                        apply_drop_arguments_to_schema,
                        drop_arguments_from_presentation,
                    )

                    schema_json = apply_drop_arguments_to_schema(
                        schema_json,
                        drop_arguments_from_presentation(rt.presentation),
                    )
                except Exception as e:
                    self._log.debug(
                        "schema_drop_arguments_failed", tool=rt.name, error=str(e)
                    )
            item = {
                "name": rt.name,
                "description": rt.description,
                "category": rt.category,
                "triggers": list(rt.triggers or []),
                "priority": rt.priority,
                "schema": schema_json,
                "data_types": list(rt.data_types or []),
                "keywords": list(rt.keywords or []),
                "expose_to_agents": rt.expose_to_agents,
            }
            # Attach x-extensions for non-standard metadata (for MCP/other consumers)
            try:
                x = {
                    "planner_hints": {
                        "default_timeout_seconds": rt.default_timeout_seconds,
                        "suggested_max_calls": rt.suggested_max_calls,
                        "cost_class": rt.cost_class,
                    },
                    "resilience": {
                        "max_retries": rt.max_retries,
                        "retry_backoff_seconds": rt.retry_backoff_seconds,
                    },
                }
                if rt.presentation is not None:
                    x["presentation"] = rt.presentation
                if rt.prep_manifest is not None:
                    manifest = rt.prep_manifest
                    x["prep_manifest"] = (
                        manifest.model_dump(mode="json")
                        if hasattr(manifest, "model_dump")
                        else manifest
                    )
                    from motet.core.workers.components import tool_component

                    x["component"] = tool_component(rt.name)
                item["x-imf"] = x
            except Exception as e:
                # non-critical x-extensions enrichment
                self._log.debug("x_extensions_build_failed", tool=rt.name, error=str(e))
            out.append(item)
        return out

    def _execute_tool_only(
        self,
        name: str,
        params: Dict[str, Any],
        *,
        allow: Optional[set[str]] = None,
        deny: Optional[set[str]] = None,
        role: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Execute a tool in-process only (no command delegation). ADR-0084 inner path.

        Used by tool_execution command and by motet.tools.execute when not delegating
        (no context or already inside tool_execution). Same contract as execute().
        """
        reg = self.get(name)
        status = "success"
        if not reg:
            status = "not_found"
            return {"status": status, "error": "tool not found"}
        if deny and name in deny:
            status = "denied_by_denylist"
            return {"status": status, "error": "tool denied"}
        if allow is not None and name not in allow:
            status = "denied_by_allowlist"
            return {"status": status, "error": "tool not allowed"}

        if self._role_policies and role:
            allowed_for_role = self._role_policies.get(role)
            if allowed_for_role and name not in allowed_for_role:
                status = "denied_by_role"
                return {"status": status, "error": "tool not allowed for role"}

        if isinstance(reg.tool_schema, type) and issubclass(reg.tool_schema, BaseModel):
            params, coerced_fields = _coerce_boolean_null_params(reg.tool_schema, params)
            if coerced_fields:
                self._log.info(
                    "tool_params_boolean_coerced_to_null",
                    tool=reg.name,
                    fields=coerced_fields,
                )
            try:
                # The SDK's check, so a mismatch reads the same here, on a seat and in LocalRuntime.
                params = checked_tool_params(reg.name, reg.tool_schema, params)
            except ToolInputError as exc:
                return {"status": "validation_error", "error": str(exc)}
        elif isinstance(reg.tool_schema, dict):
            # JSON Schema dict is exported metadata; runtime validator remains optional.
            params = dict(params)

        tracer = get_tracer("imf.tools")
        start = time.perf_counter()

        try:
            increment_tool_requests(reg.name)
        except Exception as e:
            # best-effort metrics; don't fail tool execution for observability
            self._log.debug("increment_tool_requests_failed", tool=reg.name, error=str(e))

        with tracer.start_as_current_span(f"tool:{reg.name}") as span:
            try:
                use_breaker = (
                    reg.breaker_failure_threshold is not None
                    or reg.category in {"http", "mcp", "external"}
                )

                def _invoke() -> Any:
                    # motet.state inside a tool belongs to the tool's bundle.
                    from motet.core.commands.context.state import running_bundle_tool

                    with running_bundle_tool(serving_bundle(reg.name), namespace_of(reg.name)):
                        return _invoke_tool()

                def _invoke_tool() -> Any:
                    out = reg.func(params)
                    if asyncio.iscoroutine(out):
                        from ..utils.async_helpers import run_async_safe
                        return run_async_safe(cast(Coroutine[Any, Any, Any], out))
                    if inspect.isawaitable(out):
                        from ..utils.async_helpers import run_async_safe

                        async def _await_any() -> Any:
                            return await cast(Any, out)

                        return run_async_safe(_await_any())
                    return out

                def _call_once() -> Any:
                    if _should_offload_bundle_tool(reg):
                        from motet.core.utils.async_helpers import run_blocking_io

                        self._log.debug("tool_offload_thread", tool=reg.name)
                        return run_blocking_io(_invoke)
                    return _invoke()

                if use_breaker:
                    cfg = self._cfg or get_config()
                    failure_threshold = reg.breaker_failure_threshold or int(
                        getattr(cfg, "breaker_tool_failure_threshold", 5) or 5
                    )
                    reset_timeout = reg.breaker_reset_timeout_seconds or float(
                        getattr(cfg, "breaker_tool_reset_timeout_seconds", 30.0) or 30.0
                    )
                    br = get_breaker(
                        f"tool:{name}",
                        failure_threshold=failure_threshold,
                        reset_timeout_seconds=reset_timeout,
                    )
                    attempt = 0
                    while True:
                        try:
                            result = br.call(_call_once)
                            break
                        except Exception:
                            if attempt >= max(0, reg.max_retries):
                                raise
                            attempt += 1
                            worker_sleep(max(0.0, reg.retry_backoff_seconds))
                    if hasattr(span, "set_attribute"):
                        span.set_attribute("imf.tool.breaker_state", br.state)
                else:
                    attempt = 0
                    while True:
                        try:
                            result = _call_once()
                            break
                        except Exception:
                            if attempt >= max(0, reg.max_retries):
                                raise
                            attempt += 1
                            worker_sleep(max(0.0, reg.retry_backoff_seconds))

                if isinstance(result, dict):
                    if "status" not in result and (
                        "error" in result or "result" in result or "path" in result or "text" in result
                    ):
                        result = {"status": status, **result}
                    return result

                return {"status": status, "data": result}
            except RuntimeError as exc:
                if str(exc) in {"circuit_open", "circuit_half_open_probe_in_flight"}:
                    status = str(exc)
                    if hasattr(span, "set_attribute"):
                        span.set_attribute("imf.tool.breaker_blocked", True)
                    try:
                        increment_tool_errors(reg.name, status)
                    except Exception as e:
                        # best-effort metrics; don't fail on observability
                        self._log.debug("increment_tool_errors_failed", tool=reg.name, error=str(e))
                    return {"status": status, "error": status}
                raise
            finally:
                duration = time.perf_counter() - start
                try:
                    observe_tool_latency(reg.name, duration)
                except Exception as e:
                    # best-effort observability; don't fail tool execution
                    self._log.debug("observe_tool_latency_failed", tool=reg.name, error=str(e))
                try:
                    self._log.info(
                        "tool_exec", name=reg.name, status=status, role=role,
                        duration=duration, component="tool"
                    )
                except Exception:
                    # best-effort execution log; don't fail tool for log failure
                    pass  # avoid recursive log if structlog itself fails

    def execute(
        self,
        name: str,
        params: Dict[str, Any],
        *,
        allow: Optional[set[str]] = None,
        deny: Optional[set[str]] = None,
        role: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute a tool. When called directly on the registry, uses inner path only (ADR-0084)."""
        return self._execute_tool_only(
            name, params,
            allow=allow, deny=deny, role=role,
        )


registry = ToolRegistry()

__all__ = [
    "registry",
    "ToolRegistry",
    "RegisteredTool",
    "set_runtime_stack",
    "get_runtime_stack",
    "get_tool_execution_context",
]


