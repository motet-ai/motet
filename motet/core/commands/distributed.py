"""
Motet - Distributed Command System

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    Enhanced command system for distributed execution across worker pools with
    serialization, routing, and result aggregation. Extends the base Command
    system to support distributed execution across worker pools.

    Types and mixins live in sibling modules (issue #158):
    ``distributed_types``, ``distributed_serialization``,
    ``distributed_streaming``, ``distributed_responses``.

Dependencies:
    - pydantic: Data validation and serialization
    - msgpack: Efficient binary serialization
    - uuid: Unique identifier generation

Usage:
    from motet.core.commands.distributed import DistributedCommand
    
    class MyCommand(DistributedCommand):
        async def execute(self, context):
            return {"result": "success"}

Notes:
    - Supports distributed execution across worker pools
    - Provides serialization and routing mechanisms
    - Integrates with command context and status tracking
    - Mechanical mixin split; public import path unchanged
    - Nested composition keeps the parent's tenant, project and principal. The
      one exception: a platform command on a worker that serves the whole
      fleet, sent by a platform process, may compose a child under a
      product tenant (``_platform_may_act_for``); a claim reaches a
      tenant's seat that way.
    - A child takes its parent's identity, user grant, command and worker
      ids and cancel scopes from the executing command's context. With no
      executing command it is a root; an error reading that context raises
      instead of building a child without them.
    - ``execute`` runs the body and returns its result; it writes no
      ``cmd:meta`` row and stores nothing. The task layer
      (``motet.core.workers.command_tasks``) writes the row before and after
      and stores the outcome, which holds the result.
    - ``_ensure_commands_registered`` imports ``command_modules.COMMAND_MODULES``
      one module at a time; a module that fails is logged at error and
      costs only its own commands.
"""

from __future__ import annotations

import traceback
import uuid
from abc import abstractmethod
from typing import Any, Dict, Optional, Type, cast

import structlog
from pydantic import BaseModel

from motet.core.commands.base import Command
from motet.core.commands.distributed_types import (
    ScheduleType,
    DistributedCommandContext,
)
from motet.core.commands.distributed_serialization import DistributedCommandSerializationMixin
from motet.core.commands.distributed_streaming import DistributedCommandStreamingMixin
from motet.core.commands.distributed_responses import DistributedCommandResponseMixin
from motet.core.distributed.tenant_keys import normalize_tenant_id
# Note: Cannot import EventPriority here due to circular import with eventing.command_invoker
# EventPriority values: LOW=1, NORMAL=5, HIGH=10, CRITICAL=15

logger = structlog.get_logger(__name__)


def _log_tenantless_dispatch(command: Any, task_id: str) -> None:
    """Log a tenant-less dispatch loudly, so the caller can be found and fixed.

    Strict tenancy (``strict-tenant-assignment-design-2026-09-21.md``) makes
    ``tenant_id`` required at dispatch. Reading the tree found no recurring
    producer of a tenant-less dispatch, so this logs for one release instead
    of raising: an error here names the *caller*, where the eventual
    routing-time failure would only say "no eligible worker" and name the
    victim.

    When this stays silent, it becomes a raise, and the ``tenant is None``
    branch in ``worker_eligible_for_tenant`` goes with the ADR-0151 rule
    collapse. Platform work is unaffected — it carries ``tenant_id`` of
    ``platform`` (``SYSTEM_TENANT_ID``), not an empty one.
    """
    try:
        command_type = command.get_command_type()
    except Exception:
        command_type = type(command).__name__
    logger.error(
        "command_dispatched_without_tenant",
        command_type=command_type,
        task_id=task_id,
        # Drop this frame; keep enough to name the originating caller.
        stack="".join(traceback.format_stack(limit=12)[:-1]),
        note=(
            "tenant_id is empty. This routes to the platform pool today and "
            "will raise once strict tenancy lands. Stamp the caller's tenant."
        ),
    )




def child_for_tenant(motet: Any, command: Any, tenant_id: str, data: Any, **kwargs: Any) -> Any:
    """A child of the running command, built under ``tenant_id`` instead of the caller's tenant.

    How the platform sends a tenant's seat a command (a claim): the seat
    can decrypt only its own tenant's payloads, and the
    platform may compose under a product tenant (``_platform_may_act_for``).
    A child built under another tenant than the caller's is the platform's
    work, not the calling user's: it carries that tenant's service
    principal, which expects no user grant. The parent command id names
    who asked. Pass the result to ``motet.do`` / ``motet.join``.
    """
    target_tenant = tenant_id or motet.tenant_id
    principal_id = motet.principal_id
    if target_tenant and normalize_tenant_id(target_tenant) != normalize_tenant_id(motet.tenant_id):
        from motet.core.security.user_grant_dispatch import tenant_service_principal

        principal_id = tenant_service_principal(target_tenant)
    return command(
        task_id=motet.task_id,
        conversation_id=motet.conversation_id,
        tenant_id=target_tenant,
        principal_id=principal_id,
        project_id=motet.project_id,
        parent_command_id=motet.command_id,
        data=data,
        **kwargs,
    )


def _inherited_user_grant(tenant_id: Optional[str], principal_id: Optional[str]) -> Any:
    """The executing command's user grant, when the child is for the same tenant and principal.

    A grant names who the work is for; a child the platform runs for another
    tenant, or for another principal, does not carry it.
    """
    from motet.core.workers.invoker_context import get_current_user_grant

    grant = get_current_user_grant()
    if grant is None:
        return None
    from motet.core.security.user_grant_token import unverified_claims

    claims = unverified_claims(grant)
    if (tenant_id and str(tenant_id) != claims.get("tid")) or (principal_id and str(principal_id) != claims.get("sub")):
        return None
    return grant


def _platform_may_act_for(parent_tenant: str, requested_tenant: str) -> bool:
    """A platform command on a fleet worker may compose a child under a product tenant.

    The platform sends a tenant's seats their commands (a claim) under
    that tenant, so payloads and answers use the tenant's key. Only
    a process that serves the whole fleet, running a command a platform
    process sent it (no gateway stamp), may do this; a seat running a
    platform command never hops to a tenant.
    """
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    if not is_platform_tenant_id(parent_tenant) or is_platform_tenant_id(requested_tenant):
        return False
    from motet.core.distributed.dispatch_stamp import current_stamp
    from motet.core.workers.worker_assignment import serves_whole_fleet

    return current_stamp() is None and serves_whole_fleet()

class DistributedCommand(
    DistributedCommandSerializationMixin,
    DistributedCommandStreamingMixin,
    DistributedCommandResponseMixin,
    Command,
):
    """Simplified command class for distributed execution"""
    
    def __init__(
        self, 
        task_id: str,
        data: Any,  # Command-specific data dataclass
        command_id: Optional[str] = None,  # Optional - will be generated if not provided
        **distributed_kwargs  # Common distributed parameters
    ):
        # Generate command_id if not provided
        if command_id is None:
            command_id = str(uuid.uuid4())
        
        # NOTE: Intentionally no transport-level debug logging here. Command instantiation is
        # high-volume; prefer targeted logging at call sites when debugging.
        
        # Create context with sensible defaults
        context = self._create_context(task_id, **distributed_kwargs)
        super().__init__(command_id, context)
        
        # Store distributed context and command-specific data
        self.distributed_context = context
        self.data = data
        
        # NOTE: Intentionally no transport-level debug logging here (too noisy in production).
        
        # Set pool type preference in context (ADR-0033)
        self.distributed_context.preferred_pool_type = self._get_preferred_pool_type()
        if self._get_resumable():
            self.distributed_context.resumable = True
        
        # Streaming support (optional - only used by streaming commands)
        # Initialize BEFORE _setup_command_specifics() so it can be enabled
        self.stream_key: Optional[str] = distributed_kwargs.get('stream_key')
        self._stream_enabled: bool = False
        self._stream_event_counter: int = 0  # Track events written to stream (ADR-0029)
        self._stream_ttl: int = 3600  # Default TTL for streams (ADR-0029)
        
        # Setup command specifics (may enable streaming)
        self._setup_command_specifics()

        from motet.core.distributed.task_control import apply_command_cancel_scopes

        apply_command_cancel_scopes(self)
        
        # Reported in the response envelope's metadata (ADR-0029) and read by
        # the retry hint; nothing increments it since the in-object
        # multi-worker tracking went (2026-09-23).
        self.retry_count: int = 0

        # Performance metrics
        self.queue_time_ms: Optional[float] = None
        self.execution_time_ms: Optional[float] = None
        self.network_time_ms: Optional[float] = None
        
        # Worker context (set during execution for helper methods) (ADR-0029)
        self._worker_id: Optional[str] = None


    def _create_context(self, task_id: str, **kwargs) -> DistributedCommandContext:
        """Create context with sensible defaults and automatic parent command ID injection"""
        kwargs = dict(kwargs or {})

        # Enforce immutable identity context when nested under an executing parent command.
        # These are contextvar reads; an error raises rather than skipping the checks.
        from motet.core.workers.invoker_context import (
            get_current_command_id,
            get_current_identity_context,
            get_worker_context,
        )

        parent_identity = get_current_identity_context()
        if parent_identity:
            for field in ("tenant_id", "project_id", "principal_id"):
                parent_value = str(getattr(parent_identity, field, "") or "").strip()
                requested_raw = kwargs.get(field)
                requested_value = str(requested_raw).strip() if requested_raw is not None else ""
                # Allow explicit same-value input; reject value hopping, except
                # the platform acting for a tenant (below).
                if parent_value and requested_value and requested_value != parent_value \
                        and not (field == "tenant_id" and _platform_may_act_for(parent_value, requested_value)):
                    raise ValueError(
                        f"{field} override is not allowed in nested command composition "
                        f"(current={parent_value!r}, requested={requested_value!r})"
                    )
                # Backfill from parent when missing to keep propagation deterministic.
                if parent_value and not requested_value:
                    kwargs[field] = parent_value
        
        # The parent's user grant goes with a child for the same user (ADR-0158).
        if kwargs.get("user_grant") is None:
            inherited = _inherited_user_grant(kwargs.get("tenant_id"), kwargs.get("principal_id"))
            if inherited is not None:
                kwargs["user_grant"] = inherited

        # Automatically inject parent command ID if not explicitly provided
        # Check if parent_command_id was explicitly passed with a non-None value
        if 'parent_command_id' in kwargs and kwargs.get('parent_command_id') is not None:
            # Use the explicitly provided value
            parent_command_id = kwargs.get('parent_command_id')
        else:
            # Not explicitly provided (or was None): the executing command, if any.
            parent_command_id = get_current_command_id()
        
        # Automatically inject parent worker ID when invoking from a worker (so child can know if parent ran on same worker)
        if 'parent_worker_id' in kwargs and kwargs.get('parent_worker_id') is not None:
            parent_worker_id = kwargs.get('parent_worker_id')
        else:
            ctx = get_worker_context()
            parent_worker_id = ctx.get('worker_id') if isinstance(ctx, dict) else None
        
        cancel_scopes = kwargs.get("cancel_scopes")
        if cancel_scopes is None:
            # No executing command (None) is a root: no inherited scopes. Any
            # other error raises, so a child never loses its parent's scopes.
            from motet.core.commands.context import get_motet_context_optional

            parent_motet = get_motet_context_optional()
            cancel_scopes = list(getattr(parent_motet, "cancel_scopes", None) or []) if parent_motet else []

        # Strict tenancy: an empty tenant_id is a caller that forgot to stamp
        # one, not a legitimate mode. Logged now, fatal later — see
        # _log_tenantless_dispatch. Platform work carries 'platform', not ''.
        tenant_id = kwargs.get('tenant_id') or ''
        if not tenant_id:
            _log_tenantless_dispatch(self, task_id)

        return DistributedCommandContext(
            task_id=task_id,
            conversation_id=kwargs.get('conversation_id') or '',
            tenant_id=tenant_id,
            principal_id=kwargs.get('principal_id') or '',
            # Stream encryption keys need a non-empty project_id; a caller that
            # names no motet runs in the "default" motet.
            project_id=kwargs.get('project_id') or 'default',
            metadata=kwargs.get('metadata', {}),
            trace_id=kwargs.get('trace_id'),
            parent_command_id=parent_command_id,  # Automatically injected
            parent_worker_id=parent_worker_id,    # Automatically injected when on a worker
            user_grant=kwargs.get("user_grant"),   # Inherited above, or given by the caller
            cancel_scopes=list(cancel_scopes or []),
            own_cancel_scope=kwargs.get("own_cancel_scope"),
            timeout_seconds=kwargs.get('timeout_seconds', self._get_default_timeout()),
            priority=kwargs.get('priority', self._get_default_priority()),
            max_retries=kwargs.get('max_retries', 3),
            # Worker targeting fields (ADR-0025)
            target_worker_id=kwargs.get('target_worker_id'),
            preferred_worker_ids=kwargs.get('preferred_worker_ids', []),
            worker_affinity=kwargs.get('worker_affinity'),
            avoid_worker_ids=kwargs.get('avoid_worker_ids', []),
            # Schedule configuration
            schedule_name=kwargs.get('schedule_name'),
            # Continuation (journaled re-entry)
            resumable=bool(kwargs.get("resumable", False)),
            resume_epoch=int(kwargs.get("resume_epoch", 0) or 0),
            continuation_parent_id=kwargs.get("continuation_parent_id"),
        )


    def _get_default_timeout(self) -> int:
        """Return default timeout for this command type - override in subclasses"""
        return 60


    def _get_default_priority(self) -> int:
        """Return default priority for this command type - override in subclasses.
        
        Priority values (EventPriority): LOW=1, NORMAL=5, HIGH=10, CRITICAL=15
        """
        return 5  # EventPriority.NORMAL


    def _get_preferred_pool_type(self) -> Optional[str]:
        """
        Return preferred worker pool type for optimal execution (ADR-0033).
        
        This is an OPTIONAL hint for the router - commands work on ALL pool types!
        The router will prefer matching workers when available but always falls back
        to any capable worker. This ensures no command ever fails due to pool type.
        
        Pool types:
        - "high_concurrency": asyncio/threads pools (50-100+ concurrent I/O ops)
        - "process": fork pool (process isolation, better for CPU-heavy operations)
        - None: No preference (default) - works equally well on any pool
        
        Override in subclasses to express performance preferences:
        - I/O-heavy commands (model inference, memory ops): "high_concurrency"
        - Generic commands: None (no preference)
        
        Returns:
            Optional pool type hint: "high_concurrency", "process", or None
        """
        return None  # Default: no preference, works on any pool


    def _get_resumable(self) -> bool:
        """True when this command may suspend at suspend=True composition calls."""
        return False


    @classmethod
    def _get_data_class(cls) -> Type[BaseModel]:
        """Return the Pydantic model for this command's payload; subclasses must override."""
        raise NotImplementedError(f"{cls.__qualname__} must implement _get_data_class()")


    def _setup_command_specifics(self):
        """Set up command-specific attributes - override in subclasses"""
        pass


    def get_vault_client(self):
        """Get synchronous vault client for secure credential access."""
        if not self.distributed_context.vault_enabled:
            return None
        
        if self.distributed_context.vault_client is None:
            try:
                # In lease mode (a seat) this is the seat's HttpVaultClient.
                from motet.core.security.vault_client import get_vault_client

                self.distributed_context.vault_client = get_vault_client()
            except Exception as e:
                logger.warning(
                    "vault_client_init_failed",
                    command_id=self.command_id,
                    command_type=self.get_command_type(),
                    error=str(e),
                    exc_info=True,
                )
                return None
        
        return self.distributed_context.vault_client


    def execute(self, stack: Dict[str, Any]) -> Any:
        """
        Run the command's body and return its result.

        The task layer that calls this (``motet.core.workers.command_tasks``)
        writes the command's ``cmd:meta`` row before and after, and stores
        the outcome (``cmd:outcome``), which holds the result. This method
        writes neither.

        Args:
            stack: Worker execution context dict (tools, models, etc.); name matches Command.execute.

        Returns:
            The result of the command execution; a suspended slice's marker as the body returned it.
        """
        return self._do_execute(stack)


    @abstractmethod
    def _do_execute(self, worker_context: Dict[str, Any]) -> Any:
        """
        Implement the actual command execution logic.
        
        This method contains the actual work to be done by workers,
        without dependencies on the main stack object.
        
        Args:
            worker_context: Context provided by the worker (tools, models, etc.)
            
        Returns:
            The result of the command execution
        """
        pass


    @classmethod
    def register_command_type(cls, command_class: Type['DistributedCommand']) -> None:
        """
        Register a command class with the unified CommandTypeRegistry.
        
        This should be called by each command subclass to register itself.
        
        Args:
            command_class: The command class to register
        """
        try:
            # Try to get the command type without creating an instance
            # Use a mock data object to avoid abstract method issues
            from motet.core.commands.command_data_classes import BaseCommandData
            mock_data = BaseCommandData()
            temp_instance = command_class.__new__(command_class)
            # Set minimal required attributes to avoid abstract method errors.
            # distributed_context is intentionally unset; cast for the stub only.
            temp_instance.data = mock_data
            temp_instance.distributed_context = cast(Any, None)
            command_type = temp_instance.get_command_type()
            
            # Register with unified CommandTypeRegistry
            from motet.core.commands.command_type_registry import (
                command_type_registry,
                CommandImplementationType,
                first_docstring_line,
            )
            
            # Get data class for this command
            try:
                data_class = command_class._get_data_class()
            except Exception:
                data_class = None
            
            # Extract metadata from command instance if possible
            metadata = {}
            try:
                if hasattr(temp_instance, '_get_default_timeout'):
                    metadata['timeout_seconds'] = temp_instance._get_default_timeout()
                if hasattr(temp_instance, '_get_default_priority'):
                    metadata['priority'] = temp_instance._get_default_priority()
            except Exception:
                pass  # metadata extraction is best-effort for registration
            
            command_type_registry.register_command(
                command_type=command_type,
                implementation=command_class,
                implementation_type=CommandImplementationType.CLASS_BASED,
                data_class=data_class,
                description=first_docstring_line(command_class),
                metadata=metadata,
                version="1.0.0"
            )
            
            logger.debug(
                "command_type_registered",
                command_class=command_class.__name__,
                command_type=command_type,
            )
            
        except Exception as e:
            logger.warning(
                "command_type_registration_failed",
                command_class=command_class.__name__,
                error=str(e),
                exc_info=True,
            )


    @classmethod
    def _ensure_commands_registered(cls) -> None:
        """
        Ensure all command types are registered by importing the command modules.

        This is called lazily to avoid circular imports during module initialization.
        Each module in ``command_modules.COMMAND_MODULES`` is imported on its
        own: a module that fails costs only its own commands, is logged at
        error and is tried again on the next call.
        """
        from motet.core.commands.command_modules import import_command_modules

        import_command_modules()


__all__ = [
    'DistributedCommand',
    'DistributedCommandContext',
    'ScheduleType',
]
