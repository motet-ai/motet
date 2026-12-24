"""
Motet - Decorator-Based Commands

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Decorator-based command system for the Motet distributed framework.
    ``motet_command`` is the implementation bound as ``@motet.command``
    (``from motet import motet``); call sites use ``@motet.command``.
    Provides unified distributed commands using function decorators for simplified
    command creation. Implements automatic command lifecycle events
    (command_start, command_complete, command_error) and unified task-level streaming.
    All commands in a task write to the same unified task stream
    (``{tenant}:task:{task_id}:response`` when tenant is usable).
    A command declared ``activity="..."`` also gets its row in a client's
    activity view: an ``activity`` frame when the body first starts and when
    it returns or raises (``motet.core.commands.activity``).

    Registration stores a first-class ``description`` on ``CommandRegistration``
    (from an explicit decorator ``description=`` or the function docstring) for
    function discovery / ``core.help`` (#194). ``open_to=`` says who can use a core
    command (``motet.core.commands.open_to``); without it
    the command is ``OpenTo.INTERNAL``.

Dependencies:
    - functools: Function decorators and wrapping
    - inspect: Function introspection and metadata
    - pydantic: Data validation and model definitions
    - typing: Type hints and annotations
    - Distributed command system
    - Event observation and management

Usage:
    from motet import motet
    
    # Basic decorator-based command
    @motet.command(timeout_seconds=30)
    def my_command(data: MyCommandData, motet: MotetContext) -> Dict[str, Any]:
        # Command implementation
        return {"result": "success"}

Notes:
    - Supports decorator-based command creation with minimal boilerplate
    - Includes automatic event observation and lifecycle management
    - Where a command runs follows from its name: its component
      (``motet.core.workers.components.component_of``), not from the decorator
    - Supports comprehensive distributed execution and coordination
    - MotetContext / helpers live in motet.core.commands.context; re-exported here
    - Calling a decorated command inside another builds a child instance that
      inherits the caller's ids and a copy of its metadata, so an instance
      passed to ``motet.join`` carries the same context as a
      ``(command, data)`` tuple; ``metadata=`` replaces it
    - Includes temporary observer management for event capture
    - Integrates with distributed command system and worker routing
    - Supports both sync and async command implementations
    - A non-core command (a bundle seat's forwarding stub, a proxy) runs on
      a dedicated thread pool; core commands run on the Taskiq portal
    - A body that raises returns the error envelope and defers its own-scope
      cancel (``defer_own_scope_cancel``); the task layer cancels the scope
      after the error outcome is stored and the waiter signalled. On a seat it
      also writes a tenant-channel log line with the error's type and message
      (``tenant_log.emit_command_failure``)
"""


from __future__ import annotations

import inspect
import structlog
from typing import Any, Callable, Dict, Optional, Type, cast, get_type_hints

from pydantic import BaseModel, ConfigDict


from motet.core.commands.activity import write_activity
from motet.core.commands.distributed import DistributedCommand
from motet.core.commands.open_to import OpenTo

from motet.core.commands.command_data_classes import BaseCommandData

# Lazy imports for tool execution delegation (ADR-0084) to avoid circular import
# tool_execution and ToolExecutionData imported inside MotetToolsHelper.execute
from motet.core.types import PoolType

logger = structlog.get_logger(__name__)


def _continuation_suspended_type() -> Type[BaseException]:
    """Lazy CommandSuspended lookup (avoids a decorator↔continuation cycle)."""
    from motet.core.commands.continuation import CommandSuspended

    return CommandSuspended

class DecoratedCommandConfig(BaseModel):
    """Configuration for decorated command behavior."""
    timeout_seconds: Optional[int] = None
    streaming_enabled: bool = False
    stream_key: Optional[str] = None  # Stream key pattern: None=unified task stream, "auto"=command-specific, or custom pattern
    preferred_pool_type: Optional[PoolType] = None  # ADR-0033: PoolType.HIGH_CONCURRENCY or PoolType.PROCESS
    resumable: bool = False  # May suspend at suspend=True composition calls
    rerun_safe: bool = False  # A second run, after a first that died midway, does no harm
    activity: Optional[str] = None  # The command's row in a client's activity view (``activity`` frames)
    
    model_config = ConfigDict(arbitrary_types_allowed=True)  # Allow Callable type

# MotetContext surface, also importable from this module
from motet.core.commands.context import (  # noqa: E402, F401
    MotetContext,
    get_motet_context,
    _set_motet_context,
    _clear_motet_context,
)

_RERUN_SAFE_COMMAND_TYPES: set = set()


def is_rerun_safe(command_type: str) -> bool:
    """Whether a command registered in this process was declared ``rerun_safe``."""
    return str(command_type or "") in _RERUN_SAFE_COMMAND_TYPES


def motet_command(
    timeout_seconds: Optional[int] = None,
    streaming_enabled: bool = False,
    stream_key: Optional[str] = None,
    preferred_pool_type: Optional[PoolType] = None,
    resumable: bool = False,
    description: Optional[str] = None,
    namespace: Optional[str] = None,
    bundle_id: Optional[str] = None,
    rerun_safe: bool = False,
    activity: Optional[str] = None,
    open_to: OpenTo = OpenTo.INTERNAL,
) -> Callable[[Callable[..., Any]], Callable[..., DistributedCommand]]:
    """
    Decorator for creating distributed commands from functions.
    
    Transforms a simple function into a full-fledged DistributedCommand with:
    - Automatic command registration
    - MotetContext injection
    - ADR-0029 response standardization
    - Concurrency helper methods
    - Smart context-aware defaults (auto-fills params from parent context)
    
    ADR-0030: Decorator-Based Command Pattern
    
    Args:
        timeout_seconds: Command timeout (default: 60)
        streaming_enabled: Enable streaming support
        stream_key: Stream key pattern. None=unified task stream (default, recommended),
                   "auto"=command-specific stream ({tenant}:stream:{command_type}_stream:{task_id}:events),
                   or custom pattern string, put under the command's tenant
                   ({tenant}:stream:{key}). Only used if streaming_enabled=True.
        preferred_pool_type: Preferred worker pool type (ADR-0033): PoolType.HIGH_CONCURRENCY for I/O-heavy,
                           PoolType.PROCESS for CPU-heavy, or None for no preference (default)
        resumable: Opt-in to journaled re-entry. The body may suspend at
                 composition calls with suspend=True (slot released, resumed
                 when children complete). The body must route side effects
                 through child commands and keep composition-call order
                 stable across re-entry.
        rerun_safe: The command may run again after a run that died midway
                 (its worker lost) and while that run's caller still waits:
                 every step is idempotent (by seat id, version or upsert).
                 A platform member that reclaims a lost member's entry runs
                 it again only when this is set, and fails it otherwise.
        activity: The command's row in a client's activity view ("Calling the
                 model"): the runtime writes an ``activity`` frame when the body
                 first starts and when it returns or raises
                 (``motet.core.commands.activity``). Plain text, at most 80
                 characters; None writes nothing.
        open_to: Who can use a core command, outside Motet's own code
                 (``motet.core.commands.open_to``): ``OpenTo.MEMBERS`` for the execute route
                 and schedules too, ``OpenTo.AUTHORS`` for workflow steps, turn hooks and
                 bundle code, ``OpenTo.INTERNAL`` (the default) for a command only Motet's
                 own code sends.
        description: Discovery prose for help/search (#194). Defaults to the first
                   non-empty line of the function docstring (then data-class docstring).
        namespace: Explicit namespace prefix (e.g. "core" → "core.func_name"). When None (default),
                   auto-detected in this order: (1) functions in "motet.core.*" use "core",
                   (2) command modules loaded under bundle context use the active bundle_id,
                   (3) otherwise no namespace. Pass empty string "" to suppress auto-detection
                   and register with no prefix.
        bundle_id: The bundle whose code the command runs (a bundle's forwarding stub
                   passes it); the command's context reports it as ``motet.bundle_id``.
                   None: the resolved namespace, so a runtime command reports ``core``.
        
    Returns:
        Decorated function that creates a DistributedCommand
        
    Example:
        # Pattern 1 (preferred): Get MotetContext internally
        @motet.command(timeout_seconds=120)
        def process_document(data: DocData) -> Dict[str, Any]:
            motet = get_motet_context()
            # Extract text from document
            text = extract_text(data.file)
            return {"text": text, "pages": data.pages}
        
        # Pattern 2 (optional): Explicit motet parameter
        @motet.command(timeout_seconds=120)
        def process_document(data: DocData, motet: MotetContext) -> Dict[str, Any]:
            # Extract text from document
            text = extract_text(data.file)
            return {"text": text, "pages": data.pages}
        
        # Pattern 3: Smart context-aware defaults (inside decorated commands)
        @motet.command()
        def parent_command(data: ParentData, motet: MotetContext) -> Dict[str, Any]:
            # Call child command - context auto-filled (task_id, conversation_id, etc.)
            child_result = motet.do(tool_execution, data=ToolData(...))
            
            # Or create command directly - still auto-fills context
            command = tool_execution(data=ToolData(...))  # No need to pass task_id, etc.
            result = motet.do(command)
            
            return {"result": result}
        
        # Pattern 4: Command-specific streams (for isolated debugging/testing)
        @motet.command(
            streaming_enabled=True,
            stream_key="auto"  # Uses {tenant}:stream:{command_type}_stream:{task_id}:events
        )
        def isolated_command(data: IsolatedData) -> Dict[str, Any]:
            motet = get_motet_context()
            # Events go to command-specific stream, not unified task stream
            motet.stream_event("debug", info="isolated")
            return {"result": "success"}
        
        # Pattern 5: Custom stream pattern
        @motet.command(
            streaming_enabled=True,
            stream_key="custom:stream:{task_id}:events"  # Written to {tenant}:stream:custom:stream:{task_id}:events
        )
        def custom_stream_command(data: CustomData) -> Dict[str, Any]:
            motet = get_motet_context()
            # Events go to custom stream
            motet.stream_event("event", data="value")
            return {"result": "success"}
    """
    def decorator(func: Callable[..., Any]) -> Callable[..., DistributedCommand]:
        # Extract function signature for validation
        sig = inspect.signature(func)
        params = list(sig.parameters.keys())
        
        # Validate function signature (must have at least data parameter)
        if len(params) < 1:
            raise ValueError("Decorated function must have at least 1 parameter: data")
        
        data_param = params[0]
        
        # Get data type hint (resolve string annotations from __future__ annotations)
        data_type_hint = sig.parameters[data_param].annotation
        if data_type_hint == inspect.Parameter.empty:
            raise ValueError(f"Data parameter '{data_param}' must have a type hint")
        
        # Resolve string annotations (from __future__ import annotations)
        if isinstance(data_type_hint, str):
            # Resolve from function's module globals
            type_hints = get_type_hints(func, globalns=func.__globals__)
            data_type_hint = type_hints.get(data_param, data_type_hint)
        
        # Ensure data type is a Pydantic model
        if not (isinstance(data_type_hint, type) and issubclass(data_type_hint, BaseModel)):
            raise ValueError(f"Data parameter must be a Pydantic BaseModel, got {data_type_hint}")
        
        # Generate command type name from function name, with optional namespace prefix.
        # motet.core.* modules get the "core" namespace; a bundle seat's
        # forwarding stub passes its bundle id. Otherwise no namespace.
        # Pass namespace="" to force a bare name.
        resolved_namespace: Optional[str] = namespace
        if resolved_namespace is None and func.__module__.startswith("motet.core."):
            resolved_namespace = "core"
        command_type = f"{resolved_namespace}.{func.__name__}" if resolved_namespace else func.__name__
        
        # Create configuration
        config = DecoratedCommandConfig(
            timeout_seconds=timeout_seconds,
            streaming_enabled=streaming_enabled,
            stream_key=stream_key,
            preferred_pool_type=preferred_pool_type,
            resumable=resumable,
            rerun_safe=rerun_safe,
            activity=(activity or "").strip() or None,
        )
        if rerun_safe:
            _RERUN_SAFE_COMMAND_TYPES.add(command_type)
        
        # Create a DistributedCommand class dynamically
        class DecoratedCommand(DistributedCommand):
            """Dynamically generated command from decorated function."""
            
            # Store reference to original function as staticmethod to prevent binding
            _original_function = staticmethod(func)
            _data_type = data_type_hint
            _config = config
            # The type without an instance: the journal labels a call to this class by it.
            command_type_name = command_type
            
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                
                # The stream: data.stream_key, then the decorator's stream_key, then the task's unified stream.
                self._apply_stream_config(streaming_enabled=config.streaming_enabled, stream_key=config.stream_key)
            
            @classmethod
            def _get_data_class(cls) -> Type[BaseCommandData]:
                """Return the Pydantic data class for this command."""
                return cast(Type[BaseCommandData], cls._data_type)
            
            def get_command_type(self) -> str:
                """Return the command type identifier."""
                return command_type
            
            def _get_default_timeout(self) -> int:
                """Return configured timeout."""
                return config.timeout_seconds if config.timeout_seconds is not None else 60
            
            def _get_preferred_pool_type(self) -> Optional[str]:
                """Return preferred worker pool type for optimal execution (ADR-0033)."""
                return config.preferred_pool_type.value if config.preferred_pool_type else None

            def _get_resumable(self) -> bool:
                """Return whether this command opted into journaled re-entry."""
                return bool(config.resumable)

            def _handle_command_suspended(self, motet, journal, start_time) -> Dict[str, Any]:
                """Persist continuation state and end the slice as suspended.

                Flushes the journal, stores the resume transport on the node,
                and — when every awaited child already finished during the
                suspend — enqueues the resume slice itself (barrier raced to
                zero before the node was finalized).
                """
                import time as _time

                from motet.core.commands import continuation as cont

                ctx = self.distributed_context
                tenant_id = getattr(ctx, "tenant_id", None)
                resume_epoch = int(getattr(ctx, "resume_epoch", 0) or 0)
                node_before = cont.load_node(self.command_id, tenant_id)
                deadline_at = None
                if node_before:
                    try:
                        deadline_at = float(node_before.get("deadline_at") or 0) or None
                    except (TypeError, ValueError):
                        deadline_at = None
                if journal is not None:
                    journal.flush(deadline_at=deadline_at)

                try:
                    from motet.core.workers.taskiq_app import current_transport_task_id

                    waiter_id = current_transport_task_id()
                except Exception as lookup_error:
                    logger.warning("command_suspend_waiter_unknown", command_id=self.command_id,
                                   error=str(lookup_error), error_type=type(lookup_error).__name__)
                    waiter_id = ""

                transport_json = self.serialize_for_transport()
                must_enqueue = cont.finalize_suspension(
                    self.command_id,
                    transport_json=transport_json,
                    waiter_id=waiter_id,
                    resume_epoch=resume_epoch,
                    tenant_id=tenant_id,
                )
                if must_enqueue:
                    node = cont.load_node(self.command_id, tenant_id)
                    if node:
                        job = cont.claim_resume(self.command_id, node, tenant_id=tenant_id)
                        if job:
                            cont.enqueue_resume_slice(job)

                try:
                    motet.stream_event(
                        "command_suspended",
                        command_type=command_type,
                        resume_epoch=resume_epoch,
                    )
                except Exception as stream_error:
                    logger.warning("command_suspended_event_failed",
                                 command_id=self.command_id,
                                 error=str(stream_error))

                logger.info(
                    "command_suspended",
                    command_id=self.command_id,
                    command_type=command_type,
                    resume_epoch=resume_epoch,
                )
                return {
                    "status": "suspended",
                    "command_id": self.command_id,
                    "command_type": command_type,
                    "resume_epoch": resume_epoch,
                    "execution_time_ms": (_time.time() - start_time) * 1000,
                }
            
            def _do_execute(self, worker_context: Dict[str, Any]) -> Dict[str, Any]:
                """
                Execute the decorated function with automatic lifecycle events (ADR-0050).
                
                Emits lifecycle events to task-level stream:
                - command_start: When command execution begins
                - command_complete: When command succeeds
                - command_error: When command fails
                
                Creates MotetContext and makes it available via both:
                1. Context variable (get_motet_context())
                2. Explicit ``motet`` parameter, when the function declares one
                
                Supports both patterns:
                - Pattern 1 (preferred): def my_command(data: MyData) - uses get_motet_context()
                - Pattern 2 (optional): def my_command(data: MyData, motet: MotetContext) - auto-injected
                """
                import time

                start_time = time.time()
                
                # Create MotetContext (delegates to command instance for all context)
                motet = MotetContext(
                    command_instance=self,
                    redis=worker_context.get('redis'),
                    worker_context=worker_context,
                    bundle_id=bundle_id if bundle_id is not None else resolved_namespace,
                    namespace=resolved_namespace,
                )

                # Nested in-process ``motet.do`` / ``motet.join`` (ADR-0134 serial
                # turn work) must restore the parent context. Clearing always
                # left ``run_agentic_loop``'s second iteration without MotetContext.
                try:
                    previous_motet = get_motet_context()
                except RuntimeError:
                    previous_motet = None
                _set_motet_context(motet)

                # Journaled re-entry (resumable commands): load the journal on
                # a resume slice, start empty on the first slice. Composition
                # helpers consume it by call index.
                continuation_journal = None
                if config.resumable:
                    from motet.core.commands.continuation import (
                        ContinuationJournal,
                        claim_resume_slice_start,
                    )

                    ctx = self.distributed_context
                    resume_epoch = int(getattr(ctx, "resume_epoch", 0) or 0)
                    if resume_epoch > 0:
                        # Epoch guard: only the slice named by the node's
                        # resume_epoch may run. A duplicate delivery (sweeper
                        # re-enqueue racing a late original) drops here
                        # without executing the body — the task layer treats
                        # "suspended" as no-persist / no-wake.
                        if not claim_resume_slice_start(
                            self.command_id, resume_epoch,
                            getattr(ctx, "tenant_id", None),
                        ):
                            if previous_motet is None:
                                _clear_motet_context()
                            else:
                                _set_motet_context(previous_motet)
                            return {
                                "status": "suspended",
                                "stale": True,
                                "command_id": self.command_id,
                                "command_type": command_type,
                                "resume_epoch": resume_epoch,
                                "execution_time_ms": (time.time() - start_time) * 1000,
                            }
                        continuation_journal = ContinuationJournal.load(
                            self.command_id,
                            tenant_id=getattr(ctx, "tenant_id", None),
                            project_id=getattr(ctx, "project_id", None),
                        )
                    else:
                        continuation_journal = ContinuationJournal(
                            self.command_id, [],
                            tenant_id=getattr(ctx, "tenant_id", None),
                            project_id=getattr(ctx, "project_id", None),
                        )
                    motet._continuation_journal = continuation_journal
                
                # The command's activity row: running on the body's first entry, not on a resumed slice.
                resumed = int(getattr(self.distributed_context, "resume_epoch", 0) or 0) > 0
                activity_source = "motet" if resolved_namespace in (None, "core") else str(resolved_namespace)
                data_stream_key = (self.data.get("stream_key") if isinstance(self.data, dict)
                                   else getattr(self.data, "stream_key", None))
                if config.activity and not resumed:
                    write_activity(motet, label=config.activity, status="running", source=activity_source,
                                   stream_key=data_stream_key)

                # Emit command_start event (ADR-0050)
                try:
                    motet.stream_event(
                        "command_start",
                        command_type=command_type,
                        parent_command_id=self.distributed_context.parent_command_id if self.distributed_context else None
                    )
                except Exception as e:
                    logger.warning("command_start_event_failed",
                                  command_type=command_type,
                                  command_id=self.command_id,
                                  error=str(e))
                
                try:
                    # Check function signature to support both patterns
                    sig = inspect.signature(self._original_function)
                    params = list(sig.parameters.keys())
                    
                    # Determine if function expects motet as explicit parameter
                    # Pattern 1 (preferred): def my_command(data: MyData)
                    # Pattern 2 (optional): def my_command(data: MyData, motet: MotetContext)
                    expects_motet_param = (
                        len(params) >= 2 and 
                        params[1] in ('motet', 'context', 'motet_context')
                    )
                    
                    if expects_motet_param:
                        # Old style: explicit parameter injection
                        result = self._original_function(self.data, motet)
                    else:
                        # New style: context variable only
                        result = self._original_function(self.data)
                    
                    execution_time_ms = (time.time() - start_time) * 1000
                    
                    # Emit command_complete event (ADR-0050)
                    try:
                        motet.stream_event(
                            "command_complete",
                            command_type=command_type,
                            execution_time_ms=execution_time_ms,
                            status="success"
                        )
                    except Exception as e:
                        logger.warning("command_complete_event_failed",
                                      command_type=command_type,
                                      command_id=self.command_id,
                                      error=str(e))
                    
                    if config.activity:
                        write_activity(motet, label=config.activity, status="done", source=activity_source,
                                       stream_key=data_stream_key, duration_ms=execution_time_ms)

                    # Always wrap. Domain payloads may contain a `status` key
                    # (workflow `completed`, HTTP 200, tool `ok`); that is data,
                    # not an ADR-0029 envelope. Do not sniff `'status' in result`.
                    warnings = list(getattr(motet, "_warnings", None) or [])
                    if continuation_journal is not None:
                        continuation_journal.clear()
                    return self._create_success_response(
                        data=result,
                        execution_time_ms=execution_time_ms,
                        warnings=warnings or None,
                    )

                except _continuation_suspended_type():
                    # Suspend, not failure: persist journal + node, end the
                    # slice without completing the command. The task layer
                    # sees status "suspended" and skips outcome persist/wake.
                    return self._handle_command_suspended(
                        motet, continuation_journal, start_time
                    )

                except Exception as e:
                    execution_time_ms = (time.time() - start_time) * 1000

                    if config.activity:
                        write_activity(motet, label=config.activity, status="failed", source=activity_source,
                                       stream_key=data_stream_key, duration_ms=execution_time_ms, error=e)

                    # Emit command_error event (ADR-0050)
                    try:
                        motet.stream_event(
                            "command_error",
                            command_type=command_type,
                            execution_time_ms=execution_time_ms,
                            error_type=type(e).__name__,
                            error_message=str(e)
                        )
                    except Exception as stream_error:
                        logger.warning("command_error_event_failed",
                                      command_type=command_type,
                                      command_id=self.command_id,
                                      error=str(stream_error))

                    # The tenant's seat log gets the error too (no-op off a seat).
                    try:
                        from motet.core.seat import tenant_log

                        tenant_log.emit_command_failure(command_type, e, command_id=self.command_id)
                    except Exception as log_err:
                        logger.warning("command_error_tenant_log_failed", command_id=self.command_id,
                                       error=str(log_err))

                    # ADR-0131: a command that gives up cancels its own scope.
                    # Roots pushed command_id (and sync task_id); workflow pushed
                    # workflow_run_id; nested leaves that pushed nothing are a no-op.
                    # The task layer runs the cancel after it stores this error
                    # outcome and signals the waiter, so the caller woken by the
                    # cancel reads the error rather than a cancellation.
                    try:
                        from motet.core.commands.public_errors import command_error_cancel_reason
                        from motet.core.distributed.task_control import (
                            defer_own_scope_cancel,
                        )

                        defer_own_scope_cancel(
                            self,
                            reason=command_error_cancel_reason(e),
                            source="command_error",
                        )
                    except Exception as cancel_err:
                        logger.warning(
                            "command_error_scope_cancel_failed",
                            command_type=command_type,
                            command_id=self.command_id,
                            error=str(cancel_err),
                        )

                    return self._create_error_response(
                        error=e,
                        execution_time_ms=execution_time_ms
                    )
                finally:
                    if previous_motet is None:
                        _clear_motet_context()
                    else:
                        _set_motet_context(previous_motet)
        
        # Set command type attribute on function for composition helpers to use
        setattr(func, "__command_type__", command_type)
        
        # Wrapper must not use @wraps(func): that copies __annotations__ from the
        # user function (only ``data``), so call sites passing task_id/conversation_id
        # fail pyright. Preserve identity metadata without inheriting the narrow signature.
        def wrapper(*args: Any, **kwargs: Any) -> DistributedCommand:
            """
            Wrapper that creates command instances with smart context-aware defaults.
            
            When called from within another decorated command, automatically inherits:
            - task_id (unless explicitly overridden)
            - conversation_id (unless explicitly overridden)
            - tenant_id (unless explicitly overridden)
            - principal_id (unless explicitly overridden)
            - project_id (unless explicitly overridden)
            - parent_command_id (set to parent's command_id)
            - trace_id (unless explicitly overridden)
            - metadata (a copy of the parent's; an explicit ``metadata=``
              replaces it, the same rule ``motet.do`` / ``join`` apply to
              ``(command, data)`` children)

            Example (inside decorated command):
                # Minimal - context auto-filled
                command = tool_execution(data=tool_data)
                
                # With override
                command = tool_execution(data=tool_data, timeout_seconds=60)
            
            Example (outside decorated command):
                # Explicit params required
                command = tool_execution(
                    task_id="...",
                    conversation_id="...",
                    data=tool_data
                )
            """
            # Try to get current motet context for smart defaults
            parent_motet = None
            try:
                parent_motet = get_motet_context()
            except RuntimeError:
                # Not inside a decorated command - explicit params required
                pass
            
            # Apply smart defaults from parent context
            if parent_motet:
                # Auto-fill distributed context from parent if not explicitly provided
                context_defaults = {
                    'task_id': parent_motet.task_id,
                    'conversation_id': parent_motet.conversation_id,
                    'tenant_id': parent_motet.tenant_id,
                    'principal_id': parent_motet.principal_id,
                    'project_id': parent_motet.project_id,
                    'parent_command_id': parent_motet.command_id,  # Parent's command_id becomes child's parent_command_id
                    'trace_id': getattr(parent_motet, 'trace_id', None),
                    'cancel_scopes': list(getattr(parent_motet, 'cancel_scopes', None) or []),
                }
                
                # Only apply defaults for keys not explicitly provided
                for key, value in context_defaults.items():
                    if key not in kwargs and value:  # Skip None/empty values
                        kwargs[key] = value
                # A copy: the child stamps its own agent_id into its metadata,
                # which must not retag the parent.
                parent_metadata = getattr(parent_motet, 'metadata', None)
                if 'metadata' not in kwargs and isinstance(parent_metadata, dict) and parent_metadata:
                    kwargs['metadata'] = dict(parent_metadata)

            # This allows: cmd = my_decorated_function(task_id="...", data=...)
            return DecoratedCommand(*args, **kwargs)

        # Introspection metadata: keep explicit wrapper typing for pyright, but restore
        # ``__wrapped__`` compatibility for tests and SDK helpers that call the underlying
        # function directly.
        wrapper.__module__ = func.__module__
        wrapper.__name__ = func.__name__
        wrapper.__qualname__ = getattr(func, "__qualname__", func.__name__)
        wrapper.__doc__ = func.__doc__
        setattr(wrapper, "__wrapped__", func)
        
        # Preserve attributes for introspection (dynamic attrs on wrapper)
        setattr(wrapper, "__command_type__", command_type)
        setattr(wrapper, "__command_class__", DecoratedCommand)
        setattr(wrapper, "__original_function__", func)
        
        # Register with new unified CommandTypeRegistry (Phase 2)
        from motet.core.commands.command_type_registry import (
            command_type_registry,
            CommandImplementationType,
            first_docstring_line,
        )
        # Prefer explicit decorator description, then authoring function docstring.
        # register_command also derives from DecoratedCommand._original_function if needed.
        resolved_description = (description or "").strip() or first_docstring_line(func)
        command_type_registry.register_command(
            command_type=command_type,
            implementation=DecoratedCommand,  # Register the command class, not the wrapper
            implementation_type=CommandImplementationType.DECORATOR_BASED,
            data_class=data_type_hint,
            description=resolved_description,
            metadata={
                "timeout_seconds": config.timeout_seconds or 60,
                "streaming_enabled": config.streaming_enabled,
            },
            version="1.0.0",
            open_to=open_to,
        )
        
        # CRITICAL: Also register the data class in CommandDataRegistry
        # This enables proper serialization/deserialization via CommandDataManager
        # Use overwrite=True since decorator registration is authoritative
        from motet.core.commands.command_data_registry import register_command_data
        register_command_data(command_type, data_type_hint, overwrite=True)
        
        return wrapper
    
    return decorator


__all__ = [
    "MotetContext",
    "DecoratedCommandConfig",
    "get_motet_context",
]
