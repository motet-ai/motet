"""
Motet - MotetContext Composition Mixin

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-07

Description:
        Transport (_call / _gather / _map) and public composition
    (do / join / apply / maybe / dispatch) mixed into MotetContext.
    Authors use the public helpers; transport is internal. Continuation
    children enqueue in one kick-loop gather.

Dependencies:
    - DistributedCommand: instance / class composition targets
    - response_models: envelope parse and typed execution errors
    - GatherCommand / MapCommand / DispatchCommand: fan-out primitives

Usage:
    from motet.core.commands.motet_context import MotetContext, get_motet_context
    from motet.core.commands.decorator import MotetContext, get_motet_context

Notes:
    - Must not import decorator at module level (avoids circular imports).
    - Builtin command imports stay lazy inside Motet*Helper methods.
    - Continuation children collect routed jobs then enqueue in one gather.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple, Type, Union

import structlog

from motet.core.commands.distributed import DistributedCommand

logger = structlog.get_logger(__name__)

def _error_dict_from_envelope(envelope: Dict[str, Any]) -> Dict[str, Any]:
    """Extract a plain error dict from an ADR-0029 envelope dict or model dump."""
    error_info = envelope.get("error") or {}
    if not isinstance(error_info, dict):
        error_info = {}
    return {
        "type": error_info.get("type", "UnknownError"),
        "message": error_info.get("message", "Command execution failed"),
        "details": error_info.get("details", {}),
        "recoverable": error_info.get("recoverable", False),
        "retry_recommended": error_info.get("retry_recommended", False),
    }


def unwrap_child_envelope(result: Any) -> Any:
    """Unwrap one gather/map child: data on success, ``{_error: True, ...}`` on failure.

    Used by ``join`` and ``apply`` so authors never see child envelopes.
    ``join`` attaches the same unwrapped list to ``GatherExecutionError.partial_results``.
    """
    from motet.core.commands.response_models import parse_command_envelope
    from pydantic import ValidationError

    try:
        envelope = parse_command_envelope(result)
    except (ValidationError, TypeError, ValueError):
        return result
    if envelope.status == "success":
        return envelope.data
    error_info = _error_dict_from_envelope(
        envelope.model_dump(mode="json")
    )
    return {
        "_error": True,
        "error_type": error_info["type"],
        "message": error_info["message"],
        "details": error_info["details"],
    }


class MotetCompositionMixin:
    """Transport and public command composition for MotetContext."""

    def _transport_payload(self, execution_result: Any) -> Any:
        from motet.core.commands.response_models import strip_transport_envelope

        return strip_transport_envelope(execution_result)

    def _parse_envelope(self, payload: Any) -> Any:
        from motet.core.commands.response_models import (
            CommandExecutionError,
            parse_command_envelope,
        )
        from pydantic import ValidationError

        try:
            envelope = parse_command_envelope(payload)
        except (ValidationError, TypeError, ValueError) as exc:
            raise CommandExecutionError(
                error_type="EnvelopeValidationError",
                message=(
                    "Command result was not a BaseCommandResponse. "
                    f"{exc}"
                ),
                details={"payload_type": type(payload).__name__},
                recoverable=False,
                command_type="unknown",
                command_id="",
            ) from exc
        self._last_metadata = envelope.metadata
        return envelope

    # === Sequential Execution (transport; authors use do / join / apply) ===
    
    def _extract_from_instance(
        self,
        instance: 'DistributedCommand',
        data_override: Optional[Any] = None,
        **distributed_kwargs
    ) -> Tuple[Type['DistributedCommand'], Any, Dict[str, Any]]:
        """
        Extract command class, data, and context from a pre-configured instance.
        
        Priority order for context:
            distributed_kwargs > motet context > instance context
        Priority order for data:
            data_override > instance.data
            
        Returns:
            (command_class, command_data, merged_context_kwargs)
        """
        command_class = instance.__class__
        command_data = data_override if data_override is not None else instance.data
        
        # Build merged context with proper priority
        merged_context = {}
        
        # 1. Start with instance context (lowest priority)
        if hasattr(instance, 'distributed_context') and instance.distributed_context:
            ctx = instance.distributed_context
            merged_context.update({
                'task_id': ctx.task_id,
                'conversation_id': ctx.conversation_id,
                'tenant_id': ctx.tenant_id,
                'principal_id': ctx.principal_id,
                'motet_id': ctx.motet_id,
                'parent_command_id': ctx.parent_command_id,
                'cancel_scopes': list(getattr(ctx, 'cancel_scopes', None) or []),
                'metadata': ctx.metadata.copy() if ctx.metadata else {},
            })
            # DEBUG: Log what we extracted
            cmd_principal = self._command.distributed_context.principal_id if self._command else self._principal_id_fallback
            logger.debug(
                "extract_from_instance_principal",
                instance_principal_id=ctx.principal_id,
                motet_principal_id=cmd_principal,
            )
            # Include routing hints if present
            if hasattr(ctx, 'target_worker_id') and ctx.target_worker_id:
                merged_context['target_worker_id'] = ctx.target_worker_id
        
        # 2. Override with motet context (medium priority)
        # Only override if INSTANCE values are empty to preserve instance values (ADR-0046)
        motet_context = {
            'task_id': self.task_id,
            'parent_command_id': self.command_id,  # Always update parent
        }
        # Only override conversation_id, tenant_id, principal_id, motet_id if instance has empty values
        if not merged_context.get('conversation_id'):
            motet_context['conversation_id'] = self.conversation_id
        if not merged_context.get('tenant_id'):
            motet_context['tenant_id'] = self.tenant_id
        if not merged_context.get('principal_id'):
            motet_context['principal_id'] = self.principal_id
        if not merged_context.get('motet_id'):
            motet_context['motet_id'] = self.motet_id
        merged_context.update(motet_context)
        
        # 3. Override with explicit kwargs (highest priority)
        merged_context.update(distributed_kwargs)
        
        return command_class, command_data, merged_context

    def _sanitize_distributed_kwargs(self, distributed_kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """
        Validate identity overrides early for clear errors and argument hygiene.

        DistributedCommand enforces immutable identity as the canonical guardrail.
        This pre-check keeps error messages actionable and avoids duplicate keyword
        argument collisions in gather/dispatch tuple paths.
        """
        sanitized = dict(distributed_kwargs or {})
        immutable_fields = ("tenant_id", "motet_id", "principal_id")
        for field in immutable_fields:
            if field not in sanitized:
                continue
            requested_raw = sanitized.pop(field)
            current_raw = getattr(self, field, None)
            requested = str(requested_raw).strip() if requested_raw is not None else ""
            current = str(current_raw).strip() if current_raw is not None else ""
            if current and requested and requested != current:
                raise ValueError(
                    f"{field} override is not allowed in nested command composition "
                    f"(current={current!r}, requested={requested!r})"
                )
        return sanitized

    def _build_child_command(
        self,
        command_func_or_class_or_instance: Union[Callable, Type['DistributedCommand'], 'DistributedCommand'],
        data: Optional[Any] = None,
        **distributed_kwargs
    ) -> 'DistributedCommand':
        """Construct a child command instance with inherited context.

        Shared by the parked transport path (``_call``) and the suspend path
        (continuation children are enqueued without a parked wait).
        """
        distributed_kwargs = self._sanitize_distributed_kwargs(distributed_kwargs)
        
        # Check if it's a command instance
        if isinstance(command_func_or_class_or_instance, DistributedCommand):
            # ✅ Instance path - extract class, data, and merged context
            command_class, command_data, context_kwargs = self._extract_from_instance(
                command_func_or_class_or_instance,
                data_override=data,
                **distributed_kwargs
            )
        else:
            # Check if it's a decorated function (has __command_type__ attribute)
            command_type = getattr(command_func_or_class_or_instance, '__command_type__', None)
            
            if command_type:
                # ✅ Decorated command path - use new CommandTypeRegistry
                DistributedCommand._ensure_commands_registered()
                from motet.core.commands.command_type_registry import command_type_registry
                registration = command_type_registry.get(command_type)
                if not registration:
                    available_types = command_type_registry.get_command_types()
                    raise ValueError(f"Command type '{command_type}' not registered. Available: {', '.join(available_types)}")
                command_class = registration.implementation
            
            elif isinstance(command_func_or_class_or_instance, type) and issubclass(command_func_or_class_or_instance, DistributedCommand):
                # ✅ Class-based command path
                command_class = command_func_or_class_or_instance
            
            else:
                # ❌ Neither decorated function, class, nor instance
                raise ValueError(
                    f"Expected decorated command function, DistributedCommand class, or instance; "
                    f"got {type(command_func_or_class_or_instance).__name__}. "
                    f"Use @motet.command decorator or pass a DistributedCommand class/instance."
                )
            
            # For function/class paths, data is required
            if data is None:
                raise ValueError(f"data parameter is required when using decorated functions or command classes")
            
            # Get data class and create instance (decorated commands have _get_data_class on the class)
            data_class = getattr(command_class, "_get_data_class", lambda: None)()
            if data_class is None:
                raise ValueError(f"Command class {getattr(command_class, '__name__', command_class)} has no _get_data_class")
            if isinstance(data, dict):
                command_data = data_class(**data)
            elif isinstance(data, data_class):
                command_data = data
            elif type(data).__name__ == data_class.__name__:
                # Handle case where same class is imported from different paths
                # Just use it as-is since it has the right structure
                command_data = data
            else:
                raise ValueError(f"Expected {data_class.__name__} or dict, got {type(data).__name__}")
            
            # Build context for function/class paths (include motet_id for memory/encryption scope)
            context_kwargs = self._with_composition_timeout({
                'task_id': self.task_id,
                'conversation_id': self.conversation_id,
                'tenant_id': self.tenant_id,
                'principal_id': self.principal_id,
                'motet_id': self.motet_id,
                'parent_command_id': self.command_id,
                **self._composition_cancel_kwargs(),
                **distributed_kwargs
            })
            # Propagate metadata so child commands inherit model_provider/model_name (e.g. web_search LLM path)
            if self.metadata and 'metadata' not in distributed_kwargs:
                context_kwargs['metadata'] = self.metadata
        
        # Create command with proper context inheritance
        cmd = command_class(
            data=command_data,
            **context_kwargs
        )
        return cmd

    def _call(
        self,
        command_func_or_class_or_instance: Union[Callable, Type['DistributedCommand'], 'DistributedCommand'],
        data: Optional[Any] = None,
        **distributed_kwargs
    ) -> Any:
        """
        Transport: invoke a command and strip the invoker envelope (ADR-0133).

        Authors use ``motet.do()``. This method is the Redis/invoker primitive
        that ``do`` / ``maybe`` wrap with typed ``BaseCommandResponse`` unwrap.
        """
        from motet.core.workers.invoker_context import get_distributed_invoker

        cmd = self._build_child_command(
            command_func_or_class_or_instance, data=data, **distributed_kwargs
        )

        # Execute via distributed invoker (blocks)
        # Result is already fully rehydrated by the invoker
        invoker = get_distributed_invoker()
        execution_result = invoker.execute_command(cmd)
        return self._transport_payload(execution_result)

    # === Continuation (journaled re-entry) ===

    def _continuation_state(self):
        """Journal for a resumable body, or None (non-resumable: no change)."""
        return getattr(self, "_continuation_journal", None)

    @property
    def replaying(self) -> bool:
        """True while a resumable body is fast-forwarding its journal on re-entry.

        Glue between two journaled calls re-runs on every resume slice; its
        composition results replay from the journal, but raw side effects
        (event emission, telemetry) would duplicate. The runtime already gates
        ``stream_event`` / ``stream_token`` / ``publish_event`` on this
        property; bodies with other replay-unsafe effects can check it
        directly. Always False in non-resumable commands and on the first
        slice.
        """
        journal = self._continuation_state()
        return bool(journal is not None and getattr(journal, "replaying", False))

    @staticmethod
    def _journal_command_type(
        command_func_or_class_or_instance: Union[Callable, Type['DistributedCommand'], 'DistributedCommand'],
    ) -> str:
        """Stable command-type label for journal entries and mismatch checks."""
        ct = getattr(command_func_or_class_or_instance, "__command_type__", None)
        if ct:
            return str(ct)
        if isinstance(command_func_or_class_or_instance, DistributedCommand):
            try:
                return command_func_or_class_or_instance.get_command_type()
            except Exception:
                pass
        return getattr(command_func_or_class_or_instance, "__name__",
                       type(command_func_or_class_or_instance).__name__)

    def _suspend_enqueue_children(
        self,
        helper: str,
        child_commands: List['DistributedCommand'],
    ) -> List[str]:
        """Enqueue continuation children without a parked wait.

        Writes the provisional continuation node (barrier = N) before any
        child is enqueued so a fast child cannot decrement a missing node,
        tags each child with ``continuation_parent_id``, routes through the
        standard worker router, and enqueues onto ``worker.{id}``.
        """
        import time as _time
        import uuid as _uuid

        from motet.core.commands import continuation as cont
        from motet.core.workers.invoker_context import get_distributed_invoker
        from motet.core.workers.taskiq_app import enqueue_process_commands

        parent = getattr(self, "_command", None)
        parent_ctx = getattr(parent, "distributed_context", None) if parent else None
        try:
            timeout_s = float(getattr(parent_ctx, "timeout_seconds", 0) or 0)
        except (TypeError, ValueError):
            timeout_s = 0.0
        deadline_at = _time.time() + (timeout_s or cont.DEFAULT_DEADLINE_SECONDS)
        parent_type = ""
        if parent is not None:
            try:
                parent_type = parent.get_command_type()
            except Exception:
                parent_type = ""

        child_ids = [cmd.command_id for cmd in child_commands]
        cont.create_provisional_node(
            self.command_id,
            barrier=len(child_commands),
            child_command_ids=child_ids,
            tenant_id=self.tenant_id,
            motet_id=self.motet_id,
            cancel_scopes=list(getattr(self, "cancel_scopes", None) or []),
            command_type=parent_type,
            deadline_at=deadline_at,
        )

        invoker = get_distributed_invoker()
        if not getattr(invoker, "_initialized", False):
            invoker.initialize()
        router = invoker.command_executor.worker_router

        jobs: List[Dict[str, str]] = []
        for cmd in child_commands:
            cmd.distributed_context.continuation_parent_id = self.command_id
            target = getattr(cmd.distributed_context, "target_worker_id", None)
            decision = router.route_command(cmd, target, None)
            worker = decision.selected_worker
            if not worker or not worker.get("worker_id"):
                raise RuntimeError(
                    f"No suitable worker for suspended {helper} child "
                    f"{cmd.get_command_type()} ({decision.error or 'no workers'})"
                )
            queue_name = f"worker.{worker['worker_id']}"
            jobs.append(
                {
                    "command_data": cmd.serialize_for_transport(),
                    "queue_name": queue_name,
                    "task_id": str(_uuid.uuid4()),
                }
            )
            logger.debug(
                "continuation_child_enqueued",
                parent_command_id=self.command_id,
                child_command_id=cmd.command_id,
                child_command_type=cmd.get_command_type(),
                queue_name=queue_name,
                helper=helper,
            )
        enqueue_process_commands(jobs)
        return child_ids

    def _suspend_supported_here(self) -> bool:
        """Suspension needs a transport waiter (a real Taskiq slice)."""
        try:
            from motet.core.workers.taskiq_app import current_transport_task_id

            return bool(current_transport_task_id())
        except Exception:
            return False
    
    # === Parallel Execution ===
    
    def _gather(
        self,
        commands: List[Union[DistributedCommand, Tuple[Union[Callable, Type['DistributedCommand']], Any]]],
        aggregation_strategy: str = "all_results",
        fail_fast: bool = False,
        **distributed_kwargs
    ) -> Dict[str, Any]:
        """
        Execute multiple commands in parallel and gather results (blocking).
        
        Supports pre-created command instances and (function/class, data) tuples
        for convenient command creation with automatic context propagation.
        
        Args:
            commands: List of either:
                      - DistributedCommand instances (pre-created)
                      - (function, data) tuples for decorated commands
                      - (DistributedCommand class, data) tuples for class-based commands
            aggregation_strategy: How to aggregate results
            fail_fast: Stop on first failure
            **distributed_kwargs: Additional parameters for tuple syntax
            
        Returns:
            Aggregated results from all commands
            
        Example 1: Tuple syntax with decorated functions
            results = motet._gather([
                (fetch_weather, {"city": "NYC"}),
                (fetch_stock, {"symbol": "AAPL"}),
                (fetch_news, {"topic": "tech"})
            ])
            
        Example 2: Tuple syntax with decorator commands
            from motet.core.commands.builtin.tool import tool_execution
            from motet.core.commands.builtin.model import model_inference
            from motet.core.commands.command_data_classes import ToolExecutionData, ModelInferenceData
            results = motet._gather([
                (tool_execution, ToolExecutionData(tool_name="search", ...)),
                (model_inference, ModelInferenceData(...))
            ])
            
        Example 3: Mixed usage
            results = motet._gather([
                my_decorated_cmd_instance,  # Pre-created
                (fetch_data, {"source": "api"}),  # Decorated function tuple
                (tool_execution, ToolExecutionData(...))  # Decorator-based tuple
            ])
        """
        from motet.core.commands.concurrency import GatherCommand
        from motet.core.workers.invoker_context import get_distributed_invoker
        distributed_kwargs = self._sanitize_distributed_kwargs(distributed_kwargs)
        
        # Convert tuples to command instances
        command_instances = []
        for item in commands:
            if isinstance(item, DistributedCommand):
                # ✅ Pass through pre-created DistributedCommand instances
                # Re-parent them to this command for proper hierarchy
                command_class, command_data, context_kwargs = self._extract_from_instance(
                    item,
                    **distributed_kwargs
                )
                cmd = command_class(
                    data=command_data,
                    **context_kwargs
                )
                command_instances.append(cmd)
            elif isinstance(item, tuple):
                func_or_class, data = item
                
                # Check if it's a decorated function (has __command_type__ attribute)
                command_type = getattr(func_or_class, '__command_type__', None)
                
                if command_type:
                    # ✅ Decorated command path - use new CommandTypeRegistry
                    DistributedCommand._ensure_commands_registered()
                    from motet.core.commands.command_type_registry import command_type_registry
                    registration = command_type_registry.get(command_type)
                    if not registration:
                        available_types = command_type_registry.get_command_types()
                        raise ValueError(f"Command type '{command_type}' not registered. Available: {', '.join(available_types)}")
                    command_class = registration.implementation
                
                elif isinstance(func_or_class, type) and issubclass(func_or_class, DistributedCommand):
                    # ✅ Class-based command path
                    command_class = func_or_class
                
                else:
                    # ❌ Neither - raise clear error
                    raise ValueError(
                        f"Expected decorated command function or DistributedCommand class in tuple, "
                        f"got {type(func_or_class).__name__}"
                    )
                
                # Create command instance with proper context (decorated commands have _get_data_class on the class)
                data_class = getattr(command_class, "_get_data_class", lambda: None)()
                if not data_class:
                    raise ValueError(f"Command class has no _get_data_class")
                if isinstance(data, dict):
                    command_data = data_class(**data)
                elif isinstance(data, data_class):
                    command_data = data
                else:
                    raise ValueError(f"Expected {data_class.__name__} or dict, got {type(data).__name__}")
                
                # Propagate metadata so children inherit model/chat context
                # (e.g., model_provider/model_name/model_profile_name).
                child_kwargs = self._with_composition_timeout(dict(distributed_kwargs))
                if self.metadata and 'metadata' not in child_kwargs:
                    child_kwargs['metadata'] = self.metadata

                cmd = command_class(
                    task_id=self.task_id,
                    data=command_data,
                    conversation_id=self.conversation_id,
                    tenant_id=self.tenant_id,
                    principal_id=self.principal_id,
                    motet_id=self.motet_id,
                    parent_command_id=self.command_id,
                    **self._composition_cancel_kwargs(),
                    **child_kwargs
                )
                command_instances.append(cmd)
            else:
                raise ValueError(
                    f"Expected DistributedCommand instance or (function/class, data) tuple, "
                    f"got {type(item).__name__}"
                )
        
        # Create GatherCommand
        gather_cmd = GatherCommand.create(
            commands=command_instances,
            aggregation_strategy=aggregation_strategy,
            fail_fast=fail_fast,
            task_id=self.task_id,
            conversation_id=self.conversation_id,
            tenant_id=self.tenant_id,
            principal_id=self.principal_id,
            parent_command_id=self.command_id,
            metadata=self.metadata or {},
            **self._with_composition_timeout(self._composition_cancel_kwargs()),
        )
        
        # Execute via distributed invoker (blocks until all complete)
        invoker = get_distributed_invoker()
        execution_result = invoker.execute_command(gather_cmd)
        return self._transport_payload(execution_result)
    
    def _group(self, commands: List[DistributedCommand], **kwargs) -> Dict[str, Any]:
        """Transport alias for ``_gather`` (parallel fan-out naming)."""
        return self._gather(commands, **kwargs)  # type: ignore[arg-type]
    
    def dispatch(
        self,
        commands: List[Union[DistributedCommand, Tuple[Union[Callable, Type['DistributedCommand']], Any]]],
        max_parallel: Optional[int] = None,
        **distributed_kwargs
    ) -> List[str]:
        """
        Dispatch multiple commands without waiting (fire-and-forget).
        
        Uses DispatchCommand under the hood. Returns immediately with command IDs.
        
        Args:
            commands: List of either:
                      - DistributedCommand instances (pre-created)
                      - (function, data) tuples for decorated commands
                      - (DistributedCommand class, data) tuples for class-based commands
            max_parallel: Limit concurrent execution
            **distributed_kwargs: Additional parameters for tuple syntax
            
        Returns:
            List of dispatched command IDs
            
        Example 1: Tuple syntax with decorated functions
            task_ids = motet.dispatch([
                (send_email, {"to": "user@example.com"}),
                (update_cache, {"key": "results"})
            ])
            
        Example 2: Tuple syntax with class-based commands
            from motet.core.commands.builtin.tool import ToolExecutionCommand
            task_ids = motet.dispatch([
                (ToolExecutionCommand, ToolExecutionData(tool_name="search", ...)),
                (ModelInferenceCommand, ModelInferenceData(...))
            ])
            
        Example 3: Mixed usage
            task_ids = motet.dispatch([
                my_cmd_instance,  # Pre-created
                (send_notification, {"msg": "..."}),  # Decorated function
                (ToolExecutionCommand, ToolExecutionData(...))  # Class-based
            ])
        """
        from motet.core.commands.concurrency import DispatchCommand
        from motet.core.workers.invoker_context import get_distributed_invoker
        distributed_kwargs = self._sanitize_distributed_kwargs(distributed_kwargs)

        # Resumable bodies journal dispatch too: fire-and-forget must not
        # re-fire when the body replays after a suspend. The recorded entry
        # returns the original command ids without enqueueing anything.
        journal = self._continuation_state()
        journal_index = None
        if journal is not None:
            journal_index = journal.next_index()
            hit = journal.lookup(journal_index, "dispatch", "core.dispatch")
            if hit is not None:
                payload = hit.get("payload") or {}
                return list(payload.get("dispatched") or [])

        # Convert tuples to commands (same dual-path logic as gather)
        command_instances = []
        for item in commands:
            if isinstance(item, DistributedCommand):
                # ✅ Pass through pre-created DistributedCommand instances
                # Re-parent them to this command for proper hierarchy
                command_class, command_data, context_kwargs = self._extract_from_instance(
                    item,
                    **distributed_kwargs
                )
                cmd = command_class(
                    data=command_data,
                    **context_kwargs
                )
                command_instances.append(cmd)
            elif isinstance(item, tuple):
                func_or_class, data = item
                
                # Check if it's a decorated function (has __command_type__ attribute)
                command_type = getattr(func_or_class, '__command_type__', None)
                
                if command_type:
                    # ✅ Decorated command path - use new CommandTypeRegistry
                    DistributedCommand._ensure_commands_registered()
                    from motet.core.commands.command_type_registry import command_type_registry
                    registration = command_type_registry.get(command_type)
                    if not registration:
                        available_types = command_type_registry.get_command_types()
                        raise ValueError(f"Command type '{command_type}' not registered. Available: {', '.join(available_types)}")
                    command_class = registration.implementation
                
                elif isinstance(func_or_class, type) and issubclass(func_or_class, DistributedCommand):
                    # ✅ Class-based command path
                    command_class = func_or_class
                
                else:
                    # ❌ Neither - raise clear error
                    raise ValueError(
                        f"Expected decorated command function or DistributedCommand class in tuple, "
                        f"got {type(func_or_class).__name__}"
                    )
                
                # Create command instance with proper context (decorated commands have _get_data_class on the class)
                data_class = getattr(command_class, "_get_data_class", lambda: None)()
                if not data_class:
                    raise ValueError(f"Command class has no _get_data_class")
                if isinstance(data, dict):
                    command_data = data_class(**data)
                elif isinstance(data, data_class):
                    command_data = data
                else:
                    raise ValueError(f"Expected {data_class.__name__} or dict, got {type(data).__name__}")
                
                # Propagate metadata so children inherit model/chat context
                # (e.g., model_provider/model_name/model_profile_name).
                child_kwargs = self._with_composition_timeout(dict(distributed_kwargs))
                if self.metadata and 'metadata' not in child_kwargs:
                    child_kwargs['metadata'] = self.metadata

                cmd = command_class(
                    task_id=self.task_id,
                    data=command_data,
                    conversation_id=self.conversation_id,
                    tenant_id=self.tenant_id,
                    principal_id=self.principal_id,
                    motet_id=self.motet_id,
                    parent_command_id=self.command_id,
                    **self._composition_cancel_kwargs(),
                    **child_kwargs
                )
                command_instances.append(cmd)
            else:
                raise ValueError(
                    f"Expected DistributedCommand instance or (function/class, data) tuple, "
                    f"got {type(item).__name__}"
                )
        
        # Create DispatchCommand
        dispatch_cmd = DispatchCommand.create(
            commands=command_instances,
            max_parallel=max_parallel,
            task_id=self.task_id,
            conversation_id=self.conversation_id,
            tenant_id=self.tenant_id,
            principal_id=self.principal_id,
            parent_command_id=self.command_id,
            metadata=self.metadata or {},
            **self._with_composition_timeout(self._composition_cancel_kwargs()),
        )
        
        # Execute via distributed invoker (returns immediately)
        invoker = get_distributed_invoker()
        result = invoker.execute_command(dispatch_cmd)
        payload = self._transport_payload(result)
        dispatched: List[str] = []
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            dispatched = payload["data"].get("dispatched", [])
        if journal is not None:
            journal.record_completed(
                journal_index, "dispatch", "core.dispatch",
                {"dispatched": list(dispatched)},
            )
        return dispatched
    
    def _map(
        self,
        command_func_or_class_or_instance: Union[Callable, Type['DistributedCommand'], 'DistributedCommand'],
        inputs: List[Dict[str, Any]],
        command_template: Optional[Dict[str, Any]] = None,
        batch_size: Optional[int] = None,
        **distributed_kwargs
    ) -> Dict[str, Any]:
        """
        Apply the same command to multiple inputs (batch processing).
        
        Uses MapCommand under the hood for efficient bulk operations.
        Supports decorated functions, DistributedCommand classes, and instances as templates.
        
        Args:
            command_func_or_class_or_instance: Either:
                - Decorated command function to apply
                - DistributedCommand class to instantiate
                - DistributedCommand instance (as template for routing/config)
            inputs: List of input variations
            command_template: Base parameters shared across all instances
            batch_size: Limit concurrent execution
            **distributed_kwargs: Additional parameters
            
        Returns:
            Batch results with statistics (success rate, failures, etc.)
            
        Example 1: Decorated command
            results = motet._map(
                extract_text,
                inputs=[{"file": f"doc{i}.pdf"} for i in range(100)],
                command_template={"format": "markdown"},
                batch_size=10
            )
            
        Example 2: Class-based command
            results = motet._map(
                ToolExecutionCommand,
                inputs=[
                    {"tool_name": "extract", "file": "doc1.pdf"},
                    {"tool_name": "extract", "file": "doc2.pdf"},
                ],
                batch_size=10
            )
            
        Example 3: Instance as template (NEW)
            # Pre-configure routing, priority, timeout for entire batch
            template_cmd = ToolExecutionCommand(
                data=None,  # Will be replaced per-input
                target_worker_id="worker_123",
                priority=10
            )
            results = motet._map(
                template_cmd,
                inputs=[{"tool_name": "extract", "file": f"doc{i}.pdf"} for i in range(100)],
                batch_size=10
            )
        """
        from motet.core.commands.concurrency import MapCommand
        from motet.core.workers.invoker_context import get_distributed_invoker
        distributed_kwargs = self._sanitize_distributed_kwargs(distributed_kwargs)
        
        # Check if it's an instance (use as template)
        if isinstance(command_func_or_class_or_instance, DistributedCommand):
            # ✅ Instance path - extract command type and template config
            # Find the command type from the instance's class
            instance_class = command_func_or_class_or_instance.__class__
            
            DistributedCommand._ensure_commands_registered()
            from motet.core.commands.command_type_registry import command_type_registry
            
            # Find the command type by checking the registry
            all_registrations = command_type_registry.get_all_registrations()
            command_type = None
            for cmd_type, registration in all_registrations.items():
                if registration.implementation == instance_class:
                    command_type = cmd_type
                    break
            
            if not command_type:
                raise ValueError(
                    f"Command class {instance_class.__name__} not found in registry. "
                    f"Make sure the command is properly registered."
                )
            
            # Extract template config from instance (routing hints, priorities, etc.)
            # Note: data is ignored - it will be replaced per-input
            if command_template is None:
                command_template = {}
            
            # Merge instance's context into template
            if hasattr(command_func_or_class_or_instance, 'distributed_context') and command_func_or_class_or_instance.distributed_context:
                ctx = command_func_or_class_or_instance.distributed_context
                if hasattr(ctx, 'target_worker_id') and ctx.target_worker_id:
                    command_template.setdefault('target_worker_id', ctx.target_worker_id)
                if hasattr(ctx, 'metadata') and ctx.metadata:
                    command_template.setdefault('metadata', ctx.metadata)
        else:
            # Check if it's a decorated function (has __command_type__ attribute)
            command_type = getattr(command_func_or_class_or_instance, '__command_type__', None)
            
            if command_type:
                # ✅ Decorated command path
                pass  # command_type already extracted
            
            elif isinstance(command_func_or_class_or_instance, type) and issubclass(command_func_or_class_or_instance, DistributedCommand):
                # ✅ Class-based command path - use new CommandTypeRegistry
                DistributedCommand._ensure_commands_registered()
                from motet.core.commands.command_type_registry import command_type_registry
                
                # Find the command type by checking the registry
                all_registrations = command_type_registry.get_all_registrations()
                command_type = None
                for cmd_type, registration in all_registrations.items():
                    if registration.implementation == command_func_or_class_or_instance:
                        command_type = cmd_type
                        break
                
                if not command_type:
                    raise ValueError(
                        f"Command class {command_func_or_class_or_instance.__name__} not found in registry. "
                        f"Make sure the command is properly registered."
                    )
            
            else:
                # ❌ Neither - raise clear error
                raise ValueError(
                    f"Expected decorated command function, DistributedCommand class, or instance; "
                    f"got {type(command_func_or_class_or_instance).__name__}. "
                    f"Use @motet.command decorator or pass a DistributedCommand class/instance."
                )
        
        # Create MapCommand
        map_kwargs = self._with_composition_timeout(dict(distributed_kwargs))
        if self.metadata and "metadata" not in map_kwargs:
            map_kwargs["metadata"] = self.metadata

        map_cmd = MapCommand.create(
            command_type=command_type,
            inputs=inputs,
            command_template=command_template or {},
            batch_size=batch_size,
            task_id=self.task_id,
            conversation_id=self.conversation_id,
            tenant_id=self.tenant_id,
            principal_id=self.principal_id,
            parent_command_id=self.command_id,
            **self._composition_cancel_kwargs(),
            **map_kwargs
        )
        
        # Execute via distributed invoker (blocks until all complete)
        invoker = get_distributed_invoker()
        execution_result = invoker.execute_command(map_cmd)
        return self._transport_payload(execution_result)
    
    # === Concise Command Composition Helpers (ADR-0052) ===
    
    def do(
        self,
        command_func_or_class_or_instance: Union[Callable, Type['DistributedCommand'], 'DistributedCommand'],
        data: Optional[Any] = None,
        suspend: bool = False,
        **distributed_kwargs
    ) -> Any:
        """
        Execute command and unwrap data or raise (ADR-0133).

        Returns domain data on success. Raises CommandExecutionError on failure.
        ``suspend=True`` (resumable commands only) releases the worker slot
        for the wait: the child is enqueued, the slice ends, and the body
        re-enters when the child completes.

        Example:
            data = motet.do(fetch_data, FetchData(source="api"))
        """
        from motet.core.commands.response_models import CommandExecutionError

        journal = self._continuation_state()
        if suspend and journal is None:
            raise ValueError(
                "suspend=True requires @motet.command(resumable=True) on the "
                "calling command"
            )

        journal_index = None
        journal_ctype = None
        if journal is not None:
            journal_ctype = self._journal_command_type(command_func_or_class_or_instance)
            journal_index = journal.next_index()
            hit = journal.lookup(journal_index, "do", journal_ctype)
            if hit is not None:
                envelope = self._parse_envelope(hit["payload"])
                return self._unwrap_do_envelope(envelope, CommandExecutionError)

        if suspend and journal is not None:
            if not self._suspend_supported_here():
                logger.warning(
                    "continuation_suspend_unavailable_falling_back_to_park",
                    command_id=self.command_id,
                )
            else:
                from motet.core.commands.continuation import CommandSuspended

                child = self._build_child_command(
                    command_func_or_class_or_instance, data=data, **distributed_kwargs
                )
                child_ids = self._suspend_enqueue_children("do", [child])
                journal.record_awaiting(journal_index, "do", journal_ctype, child_ids)
                raise CommandSuspended()

        response = self._call(command_func_or_class_or_instance, data=data, **distributed_kwargs)
        envelope = self._parse_envelope(response)
        if journal is not None:
            journal.record_completed(
                journal_index, "do", journal_ctype,
                envelope.model_dump(mode="json"),
            )
        return self._unwrap_do_envelope(envelope, CommandExecutionError)

    @staticmethod
    def _unwrap_do_envelope(envelope, error_cls) -> Any:
        """ADR-0133 unwrap: domain data on success, typed raise otherwise."""
        if envelope.status == "success":
            return envelope.data

        error_info = _error_dict_from_envelope(envelope.model_dump(mode="json"))
        metadata = envelope.metadata
        raise error_cls(
            error_type=error_info["type"],
            message=error_info["message"],
            details=error_info["details"],
            recoverable=error_info["recoverable"],
            command_type=metadata.command_type if metadata else "unknown",
            command_id=metadata.command_id if metadata else "",
        )
    
    def join(
        self,
        commands: List[Union[DistributedCommand, Tuple[Union[Callable, Type['DistributedCommand']], Any]]],
        fail_fast: bool = False,
        suspend: bool = False,
        **distributed_kwargs
    ) -> List[Any]:
        """
        Execute commands in parallel and unwrap all results or raise (ADR-0133).

        Returns domain data in submission order. Raises GatherExecutionError
        on failure, with ``partial_results`` already unwrapped to the same
        shape as a successful join (domain data or ``{_error: True, ...}``).
        ``suspend=True`` (resumable commands only) releases the worker slot
        for the whole barrier: children are enqueued, the slice ends, and
        the body re-enters once every child has completed.

        Example:
            weather, stock = motet.join([
                (fetch_weather, {"city": "NYC"}),
                (fetch_stock, {"symbol": "AAPL"})
            ])
        """
        journal = self._continuation_state()
        if suspend and journal is None:
            raise ValueError(
                "suspend=True requires @motet.command(resumable=True) on the "
                "calling command"
            )

        journal_index = None
        if journal is not None:
            journal_index = journal.next_index()
            hit = journal.lookup(journal_index, "join", "core.gather")
            if hit is not None:
                return self._unwrap_join_envelope(self._parse_envelope(hit["payload"]))

        if suspend and journal is not None and self._suspend_supported_here():
            from motet.core.commands.continuation import CommandSuspended

            children = self._build_join_children(commands, **distributed_kwargs)
            child_ids = self._suspend_enqueue_children("join", children)
            journal.record_awaiting(journal_index, "join", "core.gather", child_ids)
            raise CommandSuspended()

        response = self._gather(commands, fail_fast=fail_fast, **distributed_kwargs)
        envelope = self._parse_envelope(response)
        if journal is not None:
            journal.record_completed(
                journal_index, "join", "core.gather",
                envelope.model_dump(mode="json"),
            )
        return self._unwrap_join_envelope(envelope)

    def _unwrap_join_envelope(self, envelope) -> List[Any]:
        """ADR-0133 join unwrap shared by live and journaled replay paths."""
        from motet.core.commands.response_models import GatherExecutionError

        results_data = envelope.data or {}
        results = results_data.get("results", []) if isinstance(results_data, dict) else []

        unwrapped = [unwrap_child_envelope(result) for result in results]
        if envelope.status == "success":
            return unwrapped

        error_info = _error_dict_from_envelope(envelope.model_dump(mode="json"))
        metadata = envelope.metadata
        raise GatherExecutionError(
            error_type=error_info["type"],
            message=error_info["message"],
            details=error_info["details"],
            recoverable=error_info["recoverable"],
            command_type=metadata.command_type if metadata else "core.gather",
            command_id=metadata.command_id if metadata else "",
            partial_results=unwrapped,
        )

    def _build_join_children(
        self,
        commands: List[Union[DistributedCommand, Tuple[Union[Callable, Type['DistributedCommand']], Any]]],
        **distributed_kwargs
    ) -> List['DistributedCommand']:
        """Construct join children (instances or tuples) for the suspend path."""
        children: List['DistributedCommand'] = []
        for item in commands:
            if isinstance(item, DistributedCommand):
                children.append(self._build_child_command(item, **distributed_kwargs))
            elif isinstance(item, tuple):
                func_or_class, data = item
                children.append(
                    self._build_child_command(func_or_class, data=data, **distributed_kwargs)
                )
            else:
                raise ValueError(
                    f"Expected DistributedCommand instance or (function/class, data) tuple, "
                    f"got {type(item).__name__}"
                )
        return children
    
    def apply(
        self,
        command_func_or_class_or_instance: Union[Callable, Type['DistributedCommand'], 'DistributedCommand'],
        inputs: List[Dict[str, Any]],
        command_template: Optional[Dict[str, Any]] = None,
        batch_size: Optional[int] = None,
        suspend: bool = False,
        **distributed_kwargs
    ) -> List[Any]:
        """
        Apply a command to many inputs and unwrap results (ADR-0133).

        Returns domain data from successful items. Raises ApplyExecutionError
        if every item fails. ``suspend=True`` (resumable commands only)
        releases the worker slot while the batch runs and re-enters the body
        when every item has completed (``batch_size`` is not applied on the
        suspend path; all items are enqueued at once).

        Example:
            data_list = motet.apply(
                extract_text, inputs=[{"file": f"doc{i}.pdf"} for i in range(10)]
            )
        """
        from motet.core.commands.response_models import ApplyExecutionError

        journal = self._continuation_state()
        if suspend and journal is None:
            raise ValueError(
                "suspend=True requires @motet.command(resumable=True) on the "
                "calling command"
            )

        journal_index = None
        journal_ctype = None
        if journal is not None:
            journal_ctype = self._journal_command_type(command_func_or_class_or_instance)
            journal_index = journal.next_index()
            hit = journal.lookup(journal_index, "apply", journal_ctype)
            if hit is not None:
                return self._unwrap_apply_envelope(
                    self._parse_envelope(hit["payload"]), len(inputs)
                )

        if suspend and journal is not None and self._suspend_supported_here():
            from motet.core.commands.continuation import CommandSuspended

            template = command_template or {}
            children = [
                self._build_child_command(
                    command_func_or_class_or_instance,
                    data={**template, **item},
                    **distributed_kwargs,
                )
                for item in inputs
            ]
            child_ids = self._suspend_enqueue_children("apply", children)
            journal.record_awaiting(journal_index, "apply", journal_ctype, child_ids)
            raise CommandSuspended()

        response = self._map(
            command_func_or_class_or_instance,
            inputs=inputs,
            command_template=command_template,
            batch_size=batch_size,
            **distributed_kwargs
        )
        envelope = self._parse_envelope(response)
        if journal is not None:
            journal.record_completed(
                journal_index, "apply", journal_ctype,
                envelope.model_dump(mode="json"),
            )
        return self._unwrap_apply_envelope(envelope, len(inputs))

    def _unwrap_apply_envelope(self, envelope, total_inputs: int) -> List[Any]:
        """ADR-0133 apply unwrap shared by live and journaled replay paths."""
        from motet.core.commands.response_models import ApplyExecutionError

        status = envelope.status
        results_data = envelope.data or {}
        results = results_data.get("results", []) if isinstance(results_data, dict) else []
        metadata = envelope.metadata
        error_info = _error_dict_from_envelope(envelope.model_dump(mode="json"))
        command_type = metadata.command_type if metadata else "core.map"
        command_id = metadata.command_id if metadata else ""

        if status in ("success", "partial_success"):
            unwrapped = []
            successful = 0
            failed = 0
            for result in results:
                child = unwrap_child_envelope(result)
                unwrapped.append(child)
                if isinstance(child, dict) and child.get("_error"):
                    failed += 1
                else:
                    successful += 1

            if successful == 0 and failed > 0:
                raise ApplyExecutionError(
                    error_type=error_info.get("type") or "BatchExecutionError",
                    message=error_info.get("message") or "All commands in batch failed",
                    details=error_info.get("details") or {},
                    recoverable=error_info.get("recoverable", False),
                    command_type=command_type,
                    command_id=command_id,
                    total_inputs=total_inputs,
                    successful=successful,
                    failed=failed,
                )
            return unwrapped

        successful = sum(
            1
            for r in results
            if not (
                isinstance((child := unwrap_child_envelope(r)), dict) and child.get("_error")
            )
        )
        failed = len(results) - successful
        raise ApplyExecutionError(
            error_type=error_info.get("type") or "BatchExecutionError",
            message=error_info.get("message") or "All commands in batch failed",
            details=error_info.get("details") or {},
            recoverable=error_info.get("recoverable", False),
            command_type=command_type,
            command_id=command_id,
            total_inputs=total_inputs,
            successful=successful,
            failed=failed,
        )
    
    def maybe(
        self,
        command_func_or_class_or_instance: Union[Callable, Type['DistributedCommand'], 'DistributedCommand'],
        data: Optional[Any] = None,
        suspend: bool = False,
        **distributed_kwargs
    ) -> tuple[Any, Optional[Dict[str, Any]]]:
        """
        Execute command and return (data, error) tuple (ADR-0052).
        
        Convenience wrapper for optional error handling that returns errors as values
        instead of raising exceptions. Useful for graceful degradation patterns.
        Delegates to ``do`` so resumable bodies journal the call: on replay a
        recorded error surfaces as the same (None, error) tuple, and
        ``suspend=True`` releases the worker slot exactly as it does for ``do``.
        
        Args:
            command_func_or_class_or_instance: Command function, class, or instance
            data: Command data (optional for instances)
            suspend: Release the worker slot for the wait (resumable commands only)
            **distributed_kwargs: Additional parameters
            
        Returns:
            Tuple of (data, error) where:
            - data: Unwrapped data on success, None on failure
            - error: None on success, error dict on failure
            
        Example:
            data, error = motet.maybe(fetch_data, FetchData(source="api"))
            if error:
                # Handle error gracefully
                return fallback_value
            return data
        """
        from motet.core.commands.response_models import CommandExecutionError

        try:
            result = self.do(
                command_func_or_class_or_instance,
                data=data,
                suspend=suspend,
                **distributed_kwargs,
            )
        except CommandExecutionError as exc:
            return None, {
                "type": exc.error_type,
                "message": exc.message,
                "details": exc.details,
                "recoverable": exc.recoverable,
                "retry_recommended": False,
            }
        return result, None

