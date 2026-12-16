"""
Motet - Command Invoker

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    Command invocation system for the Motet distributed framework.
    Provides high-level command invocation with routing, coordination, and state management.

Dependencies:
    - asyncio: Asynchronous I/O
    - json: JSON serialization
    - Worker routing and communication
    - Command execution and management
    - State management and persistence

Usage:
    from motet.core.workers.command_invoker import new_global_invoker

    # Route, send and wait for the outcome
    result = new_global_invoker.execute_command(command)
    # Route and enqueue without waiting
    task_id = new_global_invoker.send(command)
    worker_id = new_global_invoker.start(command)   # a root the API does not wait for
    data = run_on_platform(command)                 # a platform script's command: its data, or PlatformCommandRefused

Notes:
    - Supports high-level command invocation
    - Includes state management and coordination
    - Provides comprehensive routing capabilities
    - Integrates with distributed architecture
    - A command that returns no result raises ``CommandDispatchError`` whose
      ``code`` is the executor's ``error_code``. When routing found no worker
      for a released tenant, the invoker wakes the tenant and dispatches once
      more; if that retry still finds no worker the code is
      ``tenant_waking`` (the seat is still coming up; a retry will land). A
      wake that fails raises ``tenant_wake_failed`` with the wake's own
      error (for example the platform worker's "Unknown command type").
    - ``send`` routes and enqueues without waiting and never wakes: a
      routing failure raises ``no_worker_route`` with the router's reason,
      and the caller decides whether to ask for a wake
      (``tenant_wake.request_wake``). The worker stores the outcome as for
      any command.
    - ``_wake_tenant_for`` is also the wake that composition runs for a
      child it routes itself (a suspended wait's ``route_waking``, a
      gather/dispatch/map child); the process-wide facade delegates it to
      its node.
"""

import asyncio
import json
import os
from typing import Any, Dict, List, Optional
from datetime import datetime
from uuid import uuid4

import structlog

from motet.core.commands.distributed import DistributedCommand
from motet.core.commands.base import CommandStatus
from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode
from motet.core.distributed.tenant_keys import normalize_tenant_id
from ..constants import DEFAULT_REDIS_URL
from .routing import WorkerRouter
from .command_executor import CommandExecutor
from .routing.worker_communicator import WorkerCommunicator
from ..distributed.worker_readiness import command_stream_for, get_readiness_service

logger = structlog.get_logger(__name__)




def _refuse_disabled_tenant(command, target_worker_id: Optional[str]) -> None:
    """A disabled tenant's work is refused here; commands addressed to the platform (its control work) still run."""
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    ctx = getattr(command, "distributed_context", None)
    if (target_worker_id or getattr(ctx, "target_worker_id", None)) == PLATFORM_TARGET:
        return
    from motet.core.tenancy.tenant_status import require_tenant_enabled

    try:
        command_type = command.get_command_type()
    except Exception:
        command_type = type(command).__name__
    require_tenant_enabled(getattr(ctx, "tenant_id", None), f"dispatch of {command_type}")


def _require_tenant_for_dispatch(command) -> None:
    """Reject dispatching a command that carries no tenant (strict tenancy).

    A tenant-less command cannot complete anyway: command data always goes to
    Redis (``redis_command_size_threshold_bytes`` defaults to 0 = always
    store) and that store is
    encrypted by default, which rejects an empty tenant. Checking here fails
    at dispatch with the command type and the caller's stack, instead of
    later with an error naming the storage layer — or, once the tenant-is-None
    arm of ``worker_eligible_for_tenant`` is gone, with a bare
    "no eligible worker".

    Deliberately at dispatch rather than at context construction: building a
    command object to inspect its envelope or serialization is legitimate and
    harmless. Dispatching one is not.

    Platform and system work is unaffected — it carries ``tenant_id`` of
    ``platform`` (``SYSTEM_TENANT_ID``), not an empty string.
    """
    ctx = getattr(command, "distributed_context", None)
    tenant = normalize_tenant_id(getattr(ctx, "tenant_id", ""))
    if tenant:
        return
    try:
        command_type = command.get_command_type()
    except Exception:
        command_type = type(command).__name__
    task_id = str(getattr(ctx, "task_id", "") or "")
    raise ValueError(
        f"tenant_id is required to dispatch {command_type!r} (task_id={task_id!r}). "
        "Stamp the caller's tenant: the API sets it from the JWT, nested "
        "motet.do inherits it, and platform/system work uses 'platform'."
    )

class DistributedInvokerNode:
    """
    Distributed command invoker built on the routing architecture:
    - WorkerRouter for routing decisions
    - CommandExecutor for command lifecycle management
    - WorkerCommunicator for Taskiq integration
    """
    
    def __init__(self, 
                 node_id: Optional[str] = None,
                 redis_url: Optional[str] = None,
                 max_local_history: int = 100,
                 enable_circuit_breakers: bool = True,
                 default_routing_strategy: str = "least_loaded"):
        
        self.node_id = node_id or f"new-invoker-{uuid4().hex[:8]}"
        self.redis_url = (redis_url or 
                         os.getenv('MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL') or 
                         os.getenv('MOTET_REDIS_URL', DEFAULT_REDIS_URL))
        self.max_local_history = max_local_history
        self.enable_circuit_breakers = enable_circuit_breakers
        self.default_routing_strategy = default_routing_strategy
        
        # Local state tracking
        self.command_history: List[DistributedCommand] = []
        self.local_stats = {
            'total_commands': 0,
            'successful_commands': 0,
            'failed_commands': 0,
            'distributed_commands': 0,
            'worker_to_worker_commands': 0,
            'routed_commands': 0,
            'total_execution_time_ms': 0.0
        }
        
        # New routing components (initialized in initialize())
        self.readiness_service = None
        self.worker_router: Optional[WorkerRouter] = None
        self.command_executor: Optional[CommandExecutor] = None
        self.worker_communicator: Optional[WorkerCommunicator] = None
        
        # Redis connection
        self._redis_client = None
        self._lock = asyncio.Lock()
        self._execution_stack: set[str] = set()
        
        # Node health tracking
        self.last_heartbeat = datetime.now()
        self.node_load = 0.0
        
        print(f"🚀 New distributed invoker node created: {self.node_id}")
        
        # Track initialization mode to avoid double init ('none' | 'sync' | 'async')
        self._init_mode: str = 'none'
    
    def initialize(self):
        """Initialize the new distributed invoker with consolidated routing."""
        # Guard against double-initialization
        if self._init_mode != 'none':
            print(f"ℹ️ Invoker already initialized ({self._init_mode}); skipping initialize")
            return

        self._connect_redis()
        
        # Initialize readiness service
        self.readiness_service = get_readiness_service()
        print("✅ Readiness service initialized")
        
        # Initialize worker communicator
        self.worker_communicator = WorkerCommunicator(
            default_timeout=60,
            enable_retries=True,
            max_retries=3
        )
        print("✅ Worker communicator initialized")
        
        # Initialize worker router with all strategies
        self.worker_router = WorkerRouter(
            readiness_service=self.readiness_service,
            default_strategy=self.default_routing_strategy,
        )
        print(f"✅ Worker router initialized with strategy: {self.default_routing_strategy}")
        
        # Initialize command executor
        self.command_executor = CommandExecutor(
            worker_router=self.worker_router,
            worker_communicator=self.worker_communicator,
            enable_circuit_breaker=self.enable_circuit_breakers,
            enable_metrics=True
        )
        print("✅ Command executor initialized")
        
        # Register node with readiness service
        self._register_node()
        
        print(f"🎯 New distributed invoker fully initialized: {self.node_id}")
        self._init_mode = 'sync'
    
    
    
    def _wake_tenant_for(self, command: DistributedCommand, target_worker_id: Optional[str], error: str) -> bool:
        """Wake a released tenant's seats when routing found none (ADR-0154 idle policy, wake side).

        Returns True when a wake ran and the dispatch should be retried, and
        raises ``CommandDispatchError`` (``tenant_wake_failed``, the wake's
        own error) when the wake failed. The
        wake is the ensure of the seat that serves the command's component
        (``tenant_wake.seat_to_wake``), sent to the lifecycle worker through
        this same invoker; it never recurses because ensure commands never
        wake. A component no seat serves on demand wakes nothing.
        """
        from .tenant_wake import seat_to_wake, should_wake_for, wake_tenant

        tenant_id = str(getattr(command.distributed_context, "tenant_id", "") or "")
        try:
            command_type = command.get_command_type()
        except Exception:
            command_type = ""
        if not should_wake_for(
            tenant_id=tenant_id, target_worker_id=target_worker_id, error=str(error), command_type=str(command_type),
        ):
            return False
        seat = seat_to_wake(command)
        if seat is None:
            return False
        try:
            wake_tenant(tenant_id, dispatch=lambda cmd, target: self.execute_command(cmd, target_worker_id=target),
                        seat=seat)
        except Exception as exc:
            logger.error("tenant_wake_on_demand_failed", tenant_id=tenant_id, command_type=str(command_type),
                         error=str(exc), error_type=type(exc).__name__, exc_info=True)
            # The caller gets the wake's own failure, not the routing error that asked for it.
            detail = getattr(exc, "detail", None) or str(exc)
            raise CommandDispatchError(
                f"waking tenant {tenant_id!r} failed: {detail}",
                code=DispatchErrorCode.TENANT_WAKE_FAILED.value,
                error_type=getattr(exc, "error_type", None) or type(exc).__name__,
                command_type=str(command_type),
            ) from exc
        # The platform publishes the woken seat's roster before the ensure
        # returns, so the retry's version check sees it.
        return True

    def route(self, command: DistributedCommand, target_worker_id: Optional[str] = None) -> str:
        """The worker routing picks for ``command``.

        Raises ``CommandDispatchError`` (``no_worker_route``) carrying the
        router's reason, which a caller can treat as demand
        (``tenant_wake.should_wake_for``), or ``communication_error`` when
        the roster could not be read (never demand).
        """
        from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode

        if self.command_executor is None:
            self.initialize()
        try:
            decision = self.command_executor.worker_router.route_command(command, target_worker_id, None)
        except Exception as e:
            raise CommandDispatchError(
                f"Routing failed: {e}",
                code=DispatchErrorCode.COMMUNICATION_ERROR.value,
                command_type=str(command.get_command_type()),
            ) from e
        worker = decision.selected_worker
        if not worker or not worker.get("worker_id"):
            raise CommandDispatchError(
                str(decision.error or "No workers passed filtering"),
                code=DispatchErrorCode.NO_WORKER_ROUTE.value,
                command_type=str(command.get_command_type()),
            )
        return str(worker["worker_id"])

    def route_waking(self, command: DistributedCommand, target_worker_id: Optional[str] = None) -> str:
        """``route``, waking a released seat once on a routing failure and routing again.

        The wake is the one a parked dispatch runs (``_wake_tenant_for``) and
        waits for the seat. Raises ``CommandDispatchError``: the wake's own
        ``tenant_wake_failed``, ``tenant_waking`` when the seat still cannot
        be routed after it, or ``no_worker_route`` when no wake applies.
        """
        from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode

        try:
            return self.route(command, target_worker_id)
        except CommandDispatchError as exc:
            # Only "no worker" is demand; an outage while routing never wakes.
            if exc.code != DispatchErrorCode.NO_WORKER_ROUTE.value or not self._wake_tenant_for(
                command, target_worker_id, exc.detail
            ):
                raise
        try:
            return self.route(command, target_worker_id)
        except CommandDispatchError as exc:
            raise CommandDispatchError(
                exc.detail, code=DispatchErrorCode.TENANT_WAKING.value, command_type=exc.command_type,
            ) from exc

    def send(self, command: DistributedCommand, target_worker_id: Optional[str] = None) -> str:
        """Route ``command`` and enqueue it on the chosen worker's stream without waiting; the worker id.

        The worker stores the command's outcome as for any command
        (``find_command_wait_outcome``), so a caller that never waits reads
        it later. Never wakes a released seat: a routing failure raises as
        ``route`` does.
        """
        from motet.core.workers.taskiq_app import enqueue_process_command

        worker_id = self.route(command, target_worker_id)
        enqueue_process_command(
            command.serialize_for_transport(target_worker_id=worker_id), queue_name=command_stream_for(command, worker_id),
        )
        logger.debug("command_sent_without_wait", command_id=command.command_id,
                     command_type=command.get_command_type(), worker_id=worker_id)
        return worker_id

    def start(self, command: DistributedCommand, target_worker_id: Optional[str] = None) -> str:
        """Dispatch a root command no one waits for; the worker id.

        The same checks as ``execute_command`` (a tenant, not disabled) and the
        root's user grant, then route, waking a released seat once
        (``route_waking``), and enqueue. The worker stores the outcome and
        writes the task stream's ``task_end`` frame, which is how the caller learns
        the result.
        """
        from motet.core.security.user_grant_dispatch import ensure_root_grant
        from motet.core.workers.taskiq_app import enqueue_process_command

        _require_tenant_for_dispatch(command)
        _refuse_disabled_tenant(command, target_worker_id)
        ensure_root_grant(command)
        worker_id = self.route_waking(command, target_worker_id)
        enqueue_process_command(
            command.serialize_for_transport(target_worker_id=worker_id), queue_name=command_stream_for(command, worker_id),
        )
        logger.info("command_started_without_wait", command_id=command.command_id,
                    command_type=command.get_command_type(), worker_id=worker_id,
                    task_id=getattr(command.distributed_context, "task_id", None))
        return worker_id

    def execute_command(self,
                                       command: DistributedCommand,
                                       target_worker_id: Optional[str] = None,
                                       strategy_override: Optional[str] = None) -> Any:
        """
        Main command invocation method: route through WorkerRouter and execute.
        """
        _require_tenant_for_dispatch(command)
        _refuse_disabled_tenant(command, target_worker_id)
        # A root command dispatched here for a user gets its grant (ADR-0158).
        from motet.core.security.user_grant_dispatch import ensure_root_grant

        ensure_root_grant(command)

        # Auto-initialize if not already initialized (lazy initialization)
        if not self.command_executor:
            self.initialize()
        executor = self.command_executor
        if executor is None:
            raise RuntimeError("Command executor not available after initialize")
        
        start_time = datetime.now().timestamp()
        
        try:
            # Update local stats
            self.local_stats['total_commands'] += 1
            self.local_stats['distributed_commands'] += 1
            
            if target_worker_id:
                self.local_stats['routed_commands'] += 1
            
            # Check if this is a worker-to-worker call
            if self._execution_stack:
                self.local_stats['worker_to_worker_commands'] += 1
            
            # Add to execution stack for cycle detection
            command_id = command.command_id
            if command_id in self._execution_stack:
                raise RuntimeError(f"Circular command execution detected: {command_id}")
            
            self._execution_stack.add(command_id)
            
            # Save current command context and set new one for parent tracking
            from .invoker_context import (
                set_current_command_id,
                get_current_command_id,
                set_current_identity_context,
                get_current_identity_context,
                clear_current_identity_context,
                IdentityContext,
            )
            saved_parent_id = get_current_command_id()  # Save parent context
            saved_identity_context = get_current_identity_context()  # Save parent identity context
            set_current_command_id(command_id)  # Set current command as context
            set_current_identity_context(
                IdentityContext(
                    tenant_id=normalize_tenant_id(command.distributed_context.tenant_id),
                    project_id=str(command.distributed_context.project_id or "").strip(),
                    principal_id=str(command.distributed_context.principal_id or "").strip(),
                )
            )
            
            try:
                # Execute using new command executor (sync version). A
                # routing failure for a released product tenant is demand:
                # wake its seats once and dispatch again (tenant_wake).
                woke = False
                for attempt in (1, 2):
                    result = executor.execute_command(
                        command=command,
                        target_worker_id=target_worker_id,
                        strategy_override=strategy_override
                    )
                    if result['status'] == 'completed' or attempt == 2:
                        break
                    if not self._wake_tenant_for(command, target_worker_id, result.get('error') or ''):
                        break
                    woke = True

                # Process result
                if result['status'] == 'completed':
                    self.local_stats['successful_commands'] += 1
                    command_result = result['result']
                    
                    # Add to command history
                    self._add_to_history(command)
                    
                    # Events are published by process_distributed_command task
                    
                    return command_result
                else:
                    # Command failed
                    self.local_stats['failed_commands'] += 1
                    error_msg = result.get('error', 'Command execution failed')
                    error_code = result.get('error_code')
                    if woke and error_code == DispatchErrorCode.NO_WORKER_ROUTE.value:
                        error_code = DispatchErrorCode.TENANT_WAKING.value
                    
                    # Add to command history
                    command.status = CommandStatus.FAILED
                    self._add_to_history(command)
                    
                    # Events are published by process_distributed_command task
                    
                    raise CommandDispatchError(
                        str(error_msg),
                        code=error_code,
                        error_type=result.get('error_type'),
                        command_type=command.get_command_type(),
                    )
                
            finally:
                # Restore parent command context (instead of clearing)
                if saved_parent_id is not None:
                    set_current_command_id(saved_parent_id)
                else:
                    # Only clear if there was no parent
                    from .invoker_context import clear_current_command_id
                    clear_current_command_id()
                if saved_identity_context is not None:
                    set_current_identity_context(saved_identity_context)
                else:
                    clear_current_identity_context()
                
                # Remove from execution stack
                self._execution_stack.discard(command_id)
                
                # Update execution time
                execution_time = (datetime.now().timestamp() - start_time) * 1000
                self.local_stats['total_execution_time_ms'] += execution_time
                
        except Exception:
            self.local_stats['failed_commands'] += 1
            command.status = CommandStatus.FAILED
            self._add_to_history(command)
            
            # Events are published by process_distributed_command task
            
            raise
    
    def get_routing_stats(self) -> Dict[str, Any]:
        """Get routing statistics from the router and executor."""
        if (
            not self.worker_router
            or not self.command_executor
            or not self.worker_communicator
        ):
            return {"error": "Invoker not initialized"}
        
        # Get stats from new components
        routing_stats = self.worker_router.get_routing_stats()
        execution_stats = self.command_executor.get_execution_stats()
        communication_stats = self.worker_communicator.get_communication_stats()
        
        return {
            "node_id": self.node_id,
            "node_stats": self.local_stats.copy(),
            "routing_stats": routing_stats,
            "execution_stats": execution_stats,
            "communication_stats": communication_stats,
            "command_history_size": len(self.command_history),
            "execution_stack_depth": len(self._execution_stack),
            "last_heartbeat": self.last_heartbeat.isoformat(),
            "node_load": self.node_load
        }
    
    def get_available_workers(self,
                                  component: str = "core",
                                  tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """The ready workers that serve ``component`` for ``tenant_id``."""
        if not self.worker_router:
            return []
        
        return self.worker_router.get_available_workers(
            component=component,
            tenant_id=tenant_id,
            include_readiness_check=True
        )
    
    def route_to_specific_worker(self, command: DistributedCommand, target_worker_id: str) -> Any:
        """Route command to a specific worker."""
        return self.execute_command(
            command=command,
            target_worker_id=target_worker_id
        )
    
    def get_tenant_routing_info(self, tenant_id: str) -> Dict[str, Any]:
        """Get tenant-specific routing information."""
        if not self.worker_router:
            return {"error": "Router not initialized"}
        
        return self.worker_router.get_tenant_routing_info(tenant_id)
    
    # Private methods
    
    def _connect_redis(self):
        """Connect to Redis for distributed state management."""
        try:
            # Use sync Redis client for sync contexts
            from ..distributed.redis_manager import get_sync_redis_client
            self._redis_client = get_sync_redis_client("new_command_invoker")
            self._redis_client.ping()
            from motet.core.distributed.redis_manager import redacted_url

            print(f"✅ Connected to Redis via sync client: {redacted_url(self.redis_url)}")
        except Exception as e:
            print(f"⚠️ Redis connection failed: {e}")
            self._redis_client = None
    
    
    def _register_node(self):
        """Register this node with the readiness service."""
        from motet.core.workers.worker_assignment import serves_whole_fleet

        if self.readiness_service and self._redis_client and serves_whole_fleet():
            try:
                # Register as a command invoker node (sync version); the
                # node table is fleet-wide, so seats do not write it.
                self._redis_client.hset(
                    "invoker_nodes",
                    self.node_id,
                    json.dumps({
                        "node_id": self.node_id,
                        "registered_at": datetime.now().isoformat(),
                        "routing_strategy": self.default_routing_strategy,
                        "circuit_breakers_enabled": self.enable_circuit_breakers
                    })
                )
                print(f"✅ Node registered: {self.node_id}")
            except Exception as e:
                print(f"⚠️ Node registration failed: {e}")
    
    
    def _add_to_history(self, command: DistributedCommand):
        """Add command to local history."""
        self.command_history.append(command)
        
        # Limit history size
        if len(self.command_history) > self.max_local_history:
            self.command_history = self.command_history[-self.max_local_history:]
    
class DistributedCommandInvoker:
    """
    Distributed command invoker that manages multiple nodes.
    
    It owns one primary node, initialized on first use.
    """
    
    def __init__(self):
        self.primary_node: Optional[DistributedInvokerNode] = None
        self._initialized = False
        self._init_mode: str = 'none'

    def drop_node_for_snapshot(self) -> bool:
        """Forget the node (a Redis client under a minted id); the next dispatch rebuilds it."""
        had = self.primary_node is not None or self._initialized
        self.primary_node = None
        self._initialized = False
        return had

    def _require_primary_node(self) -> DistributedInvokerNode:
        """Return the initialized primary node (initializes on first use)."""
        if not self._initialized:
            self.initialize()
        node = self.primary_node
        if node is None:
            raise RuntimeError("Primary invoker node not available after initialize")
        return node
    
    def initialize(self):
        """Initialize the command invoker."""
        if self._initialized:
            return
        
        self.primary_node = DistributedInvokerNode()
        self.primary_node.initialize()
        self._initialized = True
        self._init_mode = 'sync'
        
        print("🎯 New distributed command invoker fully initialized")
    
    def execute_command(self, 
                                       command: DistributedCommand,
                                       target_worker_id: Optional[str] = None,
                                       strategy_override: Optional[str] = None) -> Any:
        """Invoke distributed command using new routing system."""
        return self._require_primary_node().execute_command(
            command=command,
            target_worker_id=target_worker_id,
            strategy_override=strategy_override
        )

    def _node(self) -> DistributedInvokerNode:
        if not self._initialized:
            self.initialize()
        return self._require_primary_node()

    def route(self, command: DistributedCommand, target_worker_id: Optional[str] = None) -> str:
        """``DistributedInvokerNode.route``."""
        return self._node().route(command, target_worker_id)

    def route_waking(self, command: DistributedCommand, target_worker_id: Optional[str] = None) -> str:
        """``DistributedInvokerNode.route_waking``."""
        return self._node().route_waking(command, target_worker_id)

    def _wake_tenant_for(self, command: DistributedCommand, target_worker_id: Optional[str], error: str) -> bool:
        """``DistributedInvokerNode._wake_tenant_for``."""
        return self._node()._wake_tenant_for(command, target_worker_id, error)

    def send(self, command: DistributedCommand, target_worker_id: Optional[str] = None) -> str:
        """``DistributedInvokerNode.send``."""
        return self._node().send(command, target_worker_id)

    def start(self, command: DistributedCommand, target_worker_id: Optional[str] = None) -> str:
        """``DistributedInvokerNode.start``."""
        return self._node().start(command, target_worker_id)

    # Delegate all other methods to primary node
    def get_routing_stats(self) -> Dict[str, Any]:
        return self._require_primary_node().get_routing_stats()
    
    def get_available_workers(self, **kwargs) -> List[Dict[str, Any]]:
        return self._require_primary_node().get_available_workers(**kwargs)
    
    def route_to_specific_worker(self, **kwargs) -> Any:
        return self._require_primary_node().route_to_specific_worker(**kwargs)
    
    def get_tenant_routing_info(self, tenant_id: str) -> Dict[str, Any]:
        return self._require_primary_node().get_tenant_routing_info(tenant_id)



# Create new global invoker instance (lazy initialization)
new_global_invoker = DistributedCommandInvoker()


class PlatformCommandRefused(RuntimeError):
    """A command run on the platform worker answered with an error; the message is its own."""


def run_on_platform(command: Any) -> Dict[str, Any]:
    """Run ``command`` on the platform worker and wait: its data, or ``PlatformCommandRefused`` with its message.

    For a platform process's own scripts (the deploy's operator publish, a stored-data migration); the command is
    built with ``tenant_id="platform"`` and ``target_worker_id=PLATFORM_TARGET``.
    """
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    new_global_invoker.initialize()
    out = new_global_invoker.execute_command(command, target_worker_id=PLATFORM_TARGET)
    inner = out.get("result") if isinstance(out, dict) and isinstance(out.get("result"), dict) else out
    if isinstance(inner, dict) and inner.get("status") in ("success", "completed"):
        return dict(inner.get("data") or {})
    error = (inner or {}).get("error") if isinstance(inner, dict) else inner
    raise PlatformCommandRefused(str(error.get("message") if isinstance(error, dict) else error))


__all__ = [
    "DistributedInvokerNode",
    "DistributedCommandInvoker",
    "PlatformCommandRefused",
    "new_global_invoker",
    "run_on_platform",
]


# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402

register_snapshot_unsafe("invoker_node", lambda: new_global_invoker.drop_node_for_snapshot())
