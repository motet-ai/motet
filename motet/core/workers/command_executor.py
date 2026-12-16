"""
Motet - Command Executor

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    Command execution system for the Motet distributed framework.
    Provides distributed command execution with routing, monitoring, and error handling.
    All workers share the Valkey broker and use standard Taskiq routing.

Dependencies:
    - Worker router and communication
    - Routing strategies and filters
    - Command registry and management
    - Observability and metrics

Usage:
    from motet.core.workers.command_executor import CommandExecutor
    
    executor = CommandExecutor()
    result = await executor.execute(command)

Notes:
    - Supports distributed command execution
    - Includes intelligent worker routing
    - Provides comprehensive error handling
    - Integrates with observability system
    - A command the communicator reclaimed (its worker left routing before
      delivering it) is routed again away from that worker, up to
      ``MAX_RECLAIM_REROUTES`` times; a pinned one fails instead. When no
      worker remains, the routing error lets the invoker wake the tenant.
    - A tenant's breaker, once open and past its timeout, lets one probe
      through; the others are refused until the probe reports (a probe that
      never reports frees the slot after another timeout). Only a transport
      fault counts as a breaker failure; a programming error in the dispatch
      path is ``command_failed`` with its type and trips nothing.
    - Every error result carries ``error_code`` (``DispatchErrorCode``):
      ``no_worker_route``, ``circuit_open``, ``task_cancelled``, the
      communicator's ``command_timeout`` / ``command_failed`` /
      ``communication_error``. The invoker raises ``CommandDispatchError``
      with it, and the API turns that into a public error.
    - The circuit breaker is per tenant (``TenantCircuitBreakers``): one
      tenant's failing workers refuse only that tenant's dispatches for the
      recovery window. Routing refusals (no worker passed filtering) and
      cooperative cancels do not count as failures; nothing ran on a worker.
"""

import time
from typing import Dict, Optional, Any
from datetime import datetime

import structlog

from .concurrency_primitives import WorkerLock
from .routing import WorkerRouter
from .routing.worker_communicator import WorkerCommunicator
from motet.core.commands.distributed import DistributedCommand
from motet.core.commands.base import CommandStatus
from motet.core.commands.public_errors import (
    BREAKER_RETRY_SECONDS,
    CANCELLED_DISPATCH_CODES,
    DispatchErrorCode,
)
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

# A reclaimed command is routed again at most this many times.
MAX_RECLAIM_REROUTES = 3

CIRCUIT_OPEN_MESSAGE = "Circuit breaker is open - system is recovering from failures"
BREAKER_FAILURE_THRESHOLD = 10


def _is_transport_error(exc: BaseException) -> bool:
    """True for a fault of the transport (Valkey, sockets, timeouts), the only kind a breaker should count."""
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    try:
        from redis.exceptions import RedisError
    except ImportError:  # pragma: no cover - redis is a runtime dependency
        return False
    return isinstance(exc, RedisError)


class TenantCircuitBreakers:
    """One closed / open / half-open breaker per tenant.

    A tenant's breaker opens after ``failure_threshold`` failures and stays
    open for ``recovery_timeout`` seconds, then lets one dispatch through
    (half-open); the others are refused until that probe reports. A success
    closes it, a failure reopens it, and a probe that never reports frees
    the slot after another ``recovery_timeout``. Other tenants are not
    affected.
    """

    def __init__(self, failure_threshold: int = BREAKER_FAILURE_THRESHOLD,
                 recovery_timeout: float = BREAKER_RETRY_SECONDS) -> None:
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self._states: Dict[str, Dict[str, Any]] = {}
        self._lock = WorkerLock()

    def _state(self, tenant: str) -> Dict[str, Any]:
        state = self._states.get(tenant)
        if state is None:
            state = {'state': 'closed', 'failure_count': 0, 'last_failure_time': 0.0, 'probe_started_at': 0.0}
            self._states[tenant] = state
        return state

    def allow(self, tenant: str) -> bool:
        with self._lock:
            state = self._state(tenant)
            now = time.time()
            if state['state'] == 'closed':
                return True
            if state['state'] == 'half-open':
                # One probe at a time; a probe that never reported frees the slot after the timeout.
                if now - state['probe_started_at'] > self.recovery_timeout:
                    state['probe_started_at'] = now
                    return True
                return False
            if now - state['last_failure_time'] > self.recovery_timeout:
                state['state'] = 'half-open'
                state['probe_started_at'] = now
                return True
            return False

    def record_success(self, tenant: str) -> None:
        with self._lock:
            state = self._state(tenant)
            state['state'] = 'closed'
            state['failure_count'] = 0
            state['probe_started_at'] = 0.0

    def record_failure(self, tenant: str) -> None:
        with self._lock:
            state = self._state(tenant)
            state['failure_count'] += 1
            state['last_failure_time'] = time.time()
            state['probe_started_at'] = 0.0
            if state['state'] == 'half-open' or state['failure_count'] >= self.failure_threshold:
                if state['state'] != 'open':
                    logger.warning("dispatch_circuit_breaker_opened", tenant_id=tenant,
                                   failure_count=state['failure_count'],
                                   recovery_timeout_seconds=self.recovery_timeout)
                state['state'] = 'open'

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {tenant: dict(state) for tenant, state in self._states.items()}


def _command_tenant(command: DistributedCommand) -> str:
    ctx = getattr(command, 'distributed_context', None)
    return normalize_tenant_id(getattr(ctx, 'tenant_id', ''))


class CommandExecutor:
    """
    Simplified command executor focused on command lifecycle management.
    
    This executor provides:
    - Clean command execution orchestration
    - Performance tracking and metrics
    - Circuit breaker integration
    - Event publishing
    - Error handling and recovery
    
    All routing logic is delegated to WorkerRouter for clean separation.
    """
    
    def __init__(self, 
                 worker_router: WorkerRouter,
                 worker_communicator: WorkerCommunicator,
                 enable_circuit_breaker: bool = True,
                 enable_metrics: bool = True):
        """
        Initialize the command executor.
        
        Args:
            worker_router: Router for worker selection
            worker_communicator: Communicator for worker interaction
            enable_circuit_breaker: Enable circuit breaker pattern
            enable_metrics: Enable performance metrics collection
        """
        self.worker_router = worker_router
        self.worker_communicator = worker_communicator
        self.enable_circuit_breaker = enable_circuit_breaker
        self.enable_metrics = enable_metrics
        
        # Execution statistics
        self.execution_stats = {
            'total_executions': 0,
            'successful_executions': 0,
            'failed_executions': 0,
            'total_execution_time_ms': 0,
            'avg_execution_time_ms': 0.0,
            'command_type_stats': {},
            'tenant_stats': {},
            'worker_stats': {},
            'error_stats': {}
        }
        
        # Per-tenant circuit breakers (recovery is quick: workers restart fast)
        self.circuit_breakers = TenantCircuitBreakers()
        
        # Command history for debugging
        self.command_history = []
        self.max_history_size = 100
    
    def execute_command(self, 
                            command: DistributedCommand,
                            target_worker_id: Optional[str] = None,
                            strategy_override: Optional[str] = None) -> Dict[str, Any]:
        """
        Execute a distributed command.
        
        This is the main entry point for command execution. It handles:
        - Command lifecycle management
        - Worker routing (delegated to WorkerRouter)
        - Performance tracking
        - Error handling and recovery
        
        Args:
            command: Command to execute
            target_worker_id: Optional specific worker to target
            strategy_override: Optional routing strategy override
            
        Returns:
            Execution result with comprehensive metadata
        """
        start_time = time.time()
        execution_id = f"exec-{int(start_time * 1000)}"
        
        # Update command status
        command.status = CommandStatus.EXECUTING
        
        tenant = _command_tenant(command)
        try:
            # Check this tenant's circuit breaker
            if self.enable_circuit_breaker and not self.circuit_breakers.allow(tenant):
                command.status = CommandStatus.FAILED
                return self._create_error_result(
                    command, start_time, execution_id, CIRCUIT_OPEN_MESSAGE,
                    error_code=DispatchErrorCode.CIRCUIT_OPEN.value,
                )

            # Route command to optimal worker
            routing_decision = self.worker_router.route_command(
                command, target_worker_id, strategy_override
            )

            if not routing_decision.selected_worker:
                error_msg = routing_decision.error or "No suitable workers available"
                command.status = CommandStatus.FAILED
                return self._create_error_result(
                    command, start_time, execution_id, error_msg,
                    error_code=DispatchErrorCode.NO_WORKER_ROUTE.value,
                )

            execution_result = self.worker_communicator.send_command(
                routing_decision.selected_worker, command
            )
            reroutes = 0
            while execution_result.get('error_code') == DispatchErrorCode.COMMAND_RECLAIMED.value and reroutes < MAX_RECLAIM_REROUTES:
                # The worker left routing before it was handed the command, so
                # the command never ran: route it again, away from that worker.
                reroutes += 1
                gone = execution_result.get('worker_id')
                if target_worker_id or getattr(command.distributed_context, 'target_worker_id', None):
                    execution_result = {**execution_result, 'error': (
                        f"Target worker {gone} left routing before the command was delivered; "
                        "a pinned command is not rerouted")}
                    break
                routing_decision = self._route_avoiding(command, gone, strategy_override)
                if not routing_decision.selected_worker:
                    # "No workers passed filtering": the invoker may wake the tenant and retry.
                    error_msg = routing_decision.error or "No suitable workers available"
                    command.status = CommandStatus.FAILED
                    return self._create_error_result(
                        command, start_time, execution_id, error_msg,
                        error_code=DispatchErrorCode.NO_WORKER_ROUTE.value,
                    )
                execution_result = self.worker_communicator.send_command(
                    routing_decision.selected_worker, command
                )

            if execution_result.get('status') == 'completed':
                command.status = CommandStatus.COMPLETED
                result = self._create_success_result(
                    command, start_time, execution_id, execution_result, routing_decision
                )
                if self.enable_circuit_breaker:
                    self.circuit_breakers.record_success(tenant)
            else:
                error_code = execution_result.get('error_code')
                if error_code in CANCELLED_DISPATCH_CODES:
                    command.status = CommandStatus.CANCELLED
                else:
                    command.status = CommandStatus.FAILED
                error_msg = execution_result.get('error', 'Command execution failed')
                result = self._create_error_result(
                    command, start_time, execution_id, error_msg, error_code=error_code,
                    error_type=execution_result.get('error_type'),
                )
                # A cooperative cancel or a command that raised is not a worker
                # fault — do not trip the breaker.
                if self.enable_circuit_breaker and error_code not in CANCELLED_DISPATCH_CODES \
                        and error_code != DispatchErrorCode.COMMAND_FAILED.value:
                    self.circuit_breakers.record_failure(tenant)

            if self.enable_metrics:
                self._update_execution_stats(command, result, routing_decision)
            self._add_to_history(command, result, routing_decision)
            
            # Result is already rehydrated by worker_communicator
            return result
            
        except Exception as e:
            # A failure of the dispatch itself (not of the command): a transport fault is a
            # communication_error that counts against the tenant's breaker; a programming error
            # in the dispatch path is a command_failed with its type, and trips nothing, since a
            # breaker would only hide it.
            command.status = CommandStatus.FAILED
            transport_fault = _is_transport_error(e)
            error_result = self._create_error_result(
                command, start_time, execution_id, f"Execution error: {str(e)}",
                error_code=(DispatchErrorCode.COMMUNICATION_ERROR.value if transport_fault
                            else DispatchErrorCode.COMMAND_FAILED.value),
                error_type=type(e).__name__,
            )
            logger.error("command_executor_execute_failed", command_id=command.command_id,
                         tenant_id=tenant, error=str(e), error_type=type(e).__name__,
                         transport_fault=transport_fault, exc_info=True)

            if self.enable_circuit_breaker and transport_fault:
                self.circuit_breakers.record_failure(tenant)
            
            # Update statistics
            if self.enable_metrics:
                self._update_execution_stats(command, error_result, None)
            
            # Error result is already rehydrated by worker_communicator (if applicable)
            return error_result
    
    def _route_avoiding(self, command: DistributedCommand, worker_id: Optional[str], strategy_override: Optional[str]) -> Any:
        """Route once with ``worker_id`` avoided (``command_reclaim.avoiding``)."""
        from motet.core.distributed.command_reclaim import avoiding

        with avoiding(command, worker_id):
            return self.worker_router.route_command(command, None, strategy_override)

    def get_execution_stats(self) -> Dict[str, Any]:
        """Get comprehensive execution statistics"""
        return {
            **self.execution_stats,
            'circuit_breakers': self.circuit_breakers.snapshot(),
            'command_history_size': len(self.command_history),
            'uptime_seconds': time.time() - getattr(self, '_start_time', time.time())
        }
    
    # Private methods
    
    def _create_success_result(self, 
                             command: DistributedCommand,
                             start_time: float,
                             execution_id: str,
                             execution_result: Dict[str, Any],
                             routing_decision) -> Dict[str, Any]:
        """Create successful execution result"""
        execution_time = int((time.time() - start_time) * 1000)
        
        return {
            'status': 'completed',
            'execution_id': execution_id,
            'command_id': command.command_id,
            'command_type': command.get_command_type(),
            'result': execution_result.get('result'),
            'timing': execution_result.get('result', {}).get('timing', {}) if execution_result.get('result') else {},
            'execution_time_ms': execution_time,
            'routing_info': {
                'selected_worker_id': routing_decision.selected_worker.get('worker_id') if routing_decision else 'upstream',
                'strategy_used': routing_decision.strategy_used if routing_decision else 'unknown',
                'selection_reason': routing_decision.selection_reason if routing_decision else 'no_routing_decision',
                'decision_time_ms': routing_decision.decision_time_ms if routing_decision else 0,
                'available_workers': routing_decision.available_workers if routing_decision else 0,
                'filtered_workers': routing_decision.filtered_workers if routing_decision else 0,
            },
            'metadata': {
                'tenant_id': getattr(command, 'tenant_id', None),
                'session_id': getattr(command, 'session_id', None),
                'priority': getattr(command.distributed_context, 'priority', None),
                'timestamp': datetime.now().isoformat()
            }
        }
    
    def _create_error_result(self, 
                           command: DistributedCommand,
                           start_time: float,
                           execution_id: str,
                           error: str,
                           error_code: Optional[str] = None,
                           error_type: Optional[str] = None) -> Dict[str, Any]:
        """Create error execution result (``error_code`` is a ``DispatchErrorCode`` value)."""
        execution_time = int((time.time() - start_time) * 1000)
        
        return {
            'status': 'error',
            'error_code': error_code,
            'error_type': error_type,
            'execution_id': execution_id,
            'command_id': command.command_id,
            'command_type': command.get_command_type(),
            'error': error,
            'execution_time_ms': execution_time,
            'metadata': {
                'tenant_id': getattr(command, 'tenant_id', None),
                'session_id': getattr(command, 'session_id', None),
                'priority': getattr(command.distributed_context, 'priority', None),
                'timestamp': datetime.now().isoformat()
            }
        }
    
    def _update_execution_stats(self, 
                              command: DistributedCommand,
                              result: Dict[str, Any],
                              routing_decision) -> None:
        """Update execution statistics"""
        # Basic stats
        self.execution_stats['total_executions'] += 1
        execution_time = result['execution_time_ms']
        self.execution_stats['total_execution_time_ms'] += execution_time
        
        if result['status'] == 'completed':
            self.execution_stats['successful_executions'] += 1
        else:
            self.execution_stats['failed_executions'] += 1
            
            # Track error types
            error = result.get('error', 'Unknown error')
            if error not in self.execution_stats['error_stats']:
                self.execution_stats['error_stats'][error] = 0
            self.execution_stats['error_stats'][error] += 1
        
        # Calculate average execution time
        total_execs = self.execution_stats['total_executions']
        total_time = self.execution_stats['total_execution_time_ms']
        self.execution_stats['avg_execution_time_ms'] = total_time / total_execs if total_execs > 0 else 0
        
        # Command type stats
        command_type = command.get_command_type()
        if command_type not in self.execution_stats['command_type_stats']:
            self.execution_stats['command_type_stats'][command_type] = {
                'count': 0,
                'success_count': 0,
                'total_time_ms': 0,
                'avg_time_ms': 0.0
            }
        
        type_stats = self.execution_stats['command_type_stats'][command_type]
        type_stats['count'] += 1
        type_stats['total_time_ms'] += execution_time
        type_stats['avg_time_ms'] = type_stats['total_time_ms'] / type_stats['count']
        
        if result['status'] == 'completed':
            type_stats['success_count'] += 1
        
        # Tenant stats
        tenant_id = getattr(command, 'tenant_id', None)
        if tenant_id:
            if tenant_id not in self.execution_stats['tenant_stats']:
                self.execution_stats['tenant_stats'][tenant_id] = {
                    'count': 0,
                    'success_count': 0,
                    'total_time_ms': 0,
                    'avg_time_ms': 0.0
                }
            
            tenant_stats = self.execution_stats['tenant_stats'][tenant_id]
            tenant_stats['count'] += 1
            tenant_stats['total_time_ms'] += execution_time
            tenant_stats['avg_time_ms'] = tenant_stats['total_time_ms'] / tenant_stats['count']
            
            if result['status'] == 'completed':
                tenant_stats['success_count'] += 1
        
        # Worker stats
        if routing_decision and routing_decision.selected_worker:
            worker_id = routing_decision.selected_worker.get('worker_id')
            if worker_id:
                if worker_id not in self.execution_stats['worker_stats']:
                    self.execution_stats['worker_stats'][worker_id] = {
                        'count': 0,
                        'success_count': 0,
                        'total_time_ms': 0,
                        'avg_time_ms': 0.0
                    }
                
                worker_stats = self.execution_stats['worker_stats'][worker_id]
                worker_stats['count'] += 1
                worker_stats['total_time_ms'] += execution_time
                worker_stats['avg_time_ms'] = worker_stats['total_time_ms'] / worker_stats['count']
                
                if result['status'] == 'completed':
                    worker_stats['success_count'] += 1
    
    def _add_to_history(self, 
                       command: DistributedCommand,
                       result: Dict[str, Any],
                       routing_decision) -> None:
        """Add execution to command history"""
        history_entry = {
            'timestamp': datetime.now().isoformat(),
            'execution_id': result['execution_id'],
            'command_id': command.command_id,
            'command_type': command.get_command_type(),
            'status': result['status'],
            'execution_time_ms': result['execution_time_ms'],
            'worker_id': routing_decision.selected_worker.get('worker_id') if routing_decision and routing_decision.selected_worker else None,
            'strategy_used': routing_decision.strategy_used if routing_decision else None,
            'tenant_id': getattr(command, 'tenant_id', None),
            'error': result.get('error')
        }
        
        self.command_history.append(history_entry)
        
        # Limit history size
        if len(self.command_history) > self.max_history_size:
            self.command_history = self.command_history[-self.max_history_size:]
