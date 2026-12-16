"""
Motet - Worker Communicator

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    Routing worker communicator for the Motet distributed framework.

    All workers communicate via the shared Valkey broker.

    honors sticky cancel via inherited ``cancel_scopes`` (one
    variadic EXISTS) before enqueue and waits for child completion via
    sticky control + per-waiter ``BLPOP`` wakes (cancel and result) — no
    pub/sub and no broker-result poll. After the result wake the parent
    loads SUCCESS/FAILURE from Motet ``cmd:outcome:{command_id}`` (issue
    #229), which holds the command's result. Wait timeouts auto-cancel the waiting parent's own cancel scope
    when it pushed one (root command_id or workflow_run_id). Nested leaves
    that did not push a scope do not cancel the tree.

Dependencies:
    - typing: Type hints and annotations
    - motet.core.distributed.task_control: Scope cancel sticky + BLPOP wake
    - motet.core.distributed.redis_command_data_manager: ``cmd:outcome`` wait envelope
    - motet.core.distributed.command_reclaim: pull an undelivered command back from a worker that left routing

Usage:
    from motet.core.workers.routing.worker_communicator import WorkerCommunicator

Notes:
    - All command dispatch uses Taskiq enqueue onto per-worker queues
    - Per-command ``timeout_seconds`` is passed through to the child
      communicator wait so long workflows (e.g. builder implement_cycle)
      are not killed by a short parent wait
    - While it waits, the caller checks every
      ``MOTET_COMMAND_TARGET_CHECK_SECONDS`` (3) that the worker still
      routes; when it has left (parked, hibernating, terminating, unhealthy,
      dead) and its group had not delivered the command, the caller pulls
      the command back and answers ``error_code`` ``command_reclaimed``, and
      the executor routes it again. A delivered command is left to its
      worker, the worker's hibernate or the platform (worker lost).
    - A command that raises stores its error outcome before it cancels its
      own scope. When the wait wakes on a cancel whose reason records a
      command error (``command_error: Type: message``) for this command's
      own scope, the caller gives the outcome up to
      ``COMMAND_ERROR_OUTCOME_GRACE_SECONDS`` to land and reads it; if it
      never lands, the answer is ``error_code`` ``command_failed`` with the
      type and message from the reason, not a cancellation.
    - Only a wait that timed out answers ``command_timeout`` ("Command timed
      out after Ns"); a wake with no stored outcome answers
      ``communication_error`` with what was missing. A stored outcome that
      does not decrypt answers ``command_failed`` with ``error_type``
      ``RecordUnreadable`` (``record_unreadable`` to a client), never "not
      found"; an outage reading it is a ``communication_error``.
    - Every error answer carries ``error_code`` (``DispatchErrorCode``):
      ``task_cancelled`` / ``workflow_cancelled``, ``command_reclaimed``,
      ``command_timeout``, ``command_failed`` (with ``error_type``) or
      ``communication_error``.
"""


import time
from typing import Dict, Any, Optional

import structlog

from motet.core.commands.distributed import DistributedCommand
from motet.core.commands.public_errors import DispatchErrorCode, command_error_from_cancel_reason
from motet.core.distributed.command_reclaim import reclaim_if_unroutable, target_check_seconds

logger = structlog.get_logger(__name__)



# How long a caller woken by a command-error cancel waits for that command's
# stored outcome before answering from the cancel reason.
COMMAND_ERROR_OUTCOME_GRACE_SECONDS = 2.0
_GRACE_POLL_SECONDS = 0.05


def _own_scopes(command: DistributedCommand) -> set:
    """Scope ids a cancel of which means this command itself gave up."""
    ctx = getattr(command, "distributed_context", None)
    own = {str(getattr(command, "command_id", "") or "").strip()}
    own.add(str(getattr(ctx, "own_cancel_scope", "") or "").strip())
    if not str(getattr(ctx, "parent_command_id", "") or "").strip():
        # A root's give-up also writes the task_id sticky.
        own.add(str(getattr(ctx, "task_id", "") or "").strip())
    own.discard("")
    return own


def _command_error_cancel(
    command: DistributedCommand, scope: Optional[str], tenant_id: Optional[str]
) -> Optional[str]:
    """The error type when ``scope``'s cancel was this command raising, else None."""
    if not scope or str(scope) not in _own_scopes(command):
        return None
    try:
        from motet.core.distributed.task_control import peek_task_control

        control = peek_task_control(scope, tenant_id=tenant_id) or {}
    except Exception as e:
        logger.warning("worker_communicator_cancel_reason_read_failed", scope=scope, error=str(e))
        return None
    if str(control.get("source") or "") != "command_error":
        return None
    return command_error_from_cancel_reason(control.get("reason"))


def _await_result_done(waiter_id: Optional[str], seconds: float, tenant_id: Optional[str]) -> bool:
    """Poll the waiter's result-done marker (the command's tenant's) for up to ``seconds``."""
    from motet.core.distributed.task_control import probe_command_result_done
    from motet.core.workers.concurrency_primitives import worker_sleep

    deadline = time.time() + max(0.0, seconds)
    while True:
        if probe_command_result_done(waiter_id, tenant_id) == "done":
            return True
        if time.time() >= deadline:
            return False
        worker_sleep(_GRACE_POLL_SECONDS)

class WorkerCommunicator:
    """
    Clean interface for worker communication.
    
    This component handles:
    - Taskiq task dispatch
    - Result polling and retrieval
    - Error handling and retries
    - Communication metrics
    """
    
    def __init__(self, 
                 default_timeout: int = 60,
                 enable_retries: bool = True,
                 max_retries: int = 3):
        self.default_timeout = default_timeout
        self.enable_retries = enable_retries
        self.max_retries = max_retries
        
        self.comm_stats = {
            'total_commands_sent': 0,
            'successful_commands': 0,
            'failed_commands': 0,
            'timeout_commands': 0,
            'cancelled_commands': 0,
            'retry_attempts': 0,
            'avg_response_time_ms': 0.0
        }

    @staticmethod
    def _motet_task_id(command: DistributedCommand) -> str:
        ctx = getattr(command, "distributed_context", None)
        if not ctx:
            return ""
        return (getattr(ctx, "task_id", None) or "").strip()

    @staticmethod
    def _cancel_scopes(command: DistributedCommand) -> list:
        ctx = getattr(command, "distributed_context", None)
        if not ctx:
            return []
        from motet.core.distributed.task_control import append_cancel_scope

        scopes = list(getattr(ctx, "cancel_scopes", None) or [])
        task_id = (getattr(ctx, "task_id", None) or "").strip()
        return append_cancel_scope(scopes, task_id)

    @staticmethod
    def _follows_its_stream(command: Any, motet_task_id: str, tenant_id: Optional[str], timeout: int) -> Optional[Any]:
        """For a resumable command waited for from outside any command: whether its task stream moved within ``timeout``.

        A resumable command (an agent turn, a workflow run) suspends between
        its steps, so its ``timeout_seconds`` bounds one step, not the run.
        The API's wait for it follows the run: it goes on while the task's
        response stream has an entry newer than ``timeout`` seconds. A wait
        made inside a command keeps its fixed limit (the parent's budget), and
        so does a command that is not resumable. None when the wait is fixed.
        """
        if not motet_task_id or not tenant_id or not getattr(command.distributed_context, "resumable", False):
            return None
        from motet.core.commands.context.core import get_motet_context_optional

        if getattr(get_motet_context_optional(), "_command", None) is not None:
            return None

        def _stream_moved() -> bool:
            from motet.core.distributed.redis_manager import get_sync_redis_client
            from motet.core.distributed.tenant_keys import task_response_stream

            newest = get_sync_redis_client().xrevrange(task_response_stream(tenant_id, motet_task_id), count=1)
            if not newest:
                return False
            entry_id = newest[0][0]
            entry_ms = int((entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)).split("-")[0])
            moved = (time.time() * 1000 - entry_ms) < timeout * 1000
            if moved:
                logger.info("worker_communicator_wait_follows_stream", task_id=motet_task_id,
                            command_id=command.command_id, timeout=timeout)
            return moved

        return _stream_moved

    @staticmethod
    def _cancel_waiter_own_scope(*, reason: str, source: str) -> None:
        """Cancel the waiting parent's own scope, if it pushed one."""
        try:
            from motet.core.commands.context import get_motet_context
            from motet.core.distributed.task_control import cancel_own_scope_for_command

            motet = get_motet_context()
            command = getattr(motet, "_command", None)
            if command is None:
                return
            cancel_own_scope_for_command(
                command, reason=reason, source=source
            )
        except Exception as e:
            # Best effort on a failure path: the original failure is being reported; this one must still be seen,
            # because the failed command's children keep running when its scope is not cancelled.
            logger.error("worker_communicator_own_scope_cancel_failed", reason=reason, source=source,
                         error=str(e), error_type=type(e).__name__, exc_info=True)
            return

    def _cancelled_result(
        self,
        *,
        command: DistributedCommand,
        worker_id: Optional[str],
        start_time: float,
        transport_task_id: Optional[str] = None,
        reason: str = "Task cancelled",
        error_code: str = "task_cancelled",
    ) -> Dict[str, Any]:
        self.comm_stats['cancelled_commands'] += 1
        response_time = int((time.time() - start_time) * 1000)
        motet_task_id = self._motet_task_id(command)
        logger.info(
            "worker_communicator_command_cancelled",
            command_id=command.command_id,
            command_type=command.get_command_type(),
            worker_id=worker_id,
            task_id=motet_task_id,
            reason=reason,
            error_code=error_code,
        )
        out: Dict[str, Any] = {
            'status': 'error',
            'error': reason,
            'error_code': error_code,
            'worker_id': worker_id,
            'response_time_ms': response_time,
            'motet_task_id': motet_task_id,
        }
        if transport_task_id:
            out['task_id'] = transport_task_id
        return out

    def send_command(self, 
                         worker: Dict[str, Any], 
                         command: DistributedCommand) -> Dict[str, Any]:
        """
        Send command to a specific worker via Taskiq.
        
        Args:
            worker: Worker information dict
            command: Command to execute
            
        Returns:
            Execution result from worker
        """
        start_time = time.time()
        worker_id = worker.get('worker_id')
        motet_task_id = self._motet_task_id(command)
        cancel_scopes = self._cancel_scopes(command)
        
        try:
            self.comm_stats['total_commands_sent'] += 1

            from motet.core.distributed.task_control import is_cancelled

            # The command's tenant names its cancel keys: the sender (the API,
            # a worker composing children) may have no bound task tenant.
            command_tenant = str(getattr(command.distributed_context, "tenant_id", "") or "") or None
            # ADR-0131: refuse enqueue if any inherited cancel scope is sticky.
            if cancel_scopes and is_cancelled(cancel_scopes, tenant_id=command_tenant):
                hit = None
                try:
                    from motet.core.distributed.task_control import first_cancelled_scope

                    hit = first_cancelled_scope(cancel_scopes, tenant_id=command_tenant)
                except Exception as exc:
                    logger.warning(
                        "cancelled_scope_lookup_failed",
                        command_id=getattr(command, "command_id", None),
                        error=str(exc),
                        error_type=type(exc).__name__,
                    )
                    hit = None
                workflow_hit = bool(hit and str(hit).startswith("wfrun-"))
                return self._cancelled_result(
                    command=command,
                    worker_id=worker_id,
                    start_time=start_time,
                    reason=(
                        "Workflow cancelled (pre-send)"
                        if workflow_hit
                        else "Task cancelled (pre-send)"
                    ),
                    error_code=(
                        "workflow_cancelled" if workflow_hit else "task_cancelled"
                    ),
                )
            
            from motet.core.workers.taskiq_app import enqueue_process_command
            
            command_data = command.serialize_for_transport(target_worker_id=worker_id)
            
            if not worker_id:
                raise ValueError(
                    f"WorkerCommunicator.send_command requires worker_id but got None. "
                    f"Router must select a specific worker before sending command {command.command_id}"
                )

            from motet.core.distributed.worker_readiness import command_stream_for

            queue_name = command_stream_for(command, worker_id)

            timeout = getattr(
                command.distributed_context, "timeout_seconds", self.default_timeout
            )
            try:
                timeout = int(timeout) if timeout is not None else self.default_timeout
            except (TypeError, ValueError):
                timeout = self.default_timeout
            if timeout < 1:
                timeout = self.default_timeout

            transport_task_id = enqueue_process_command(
                command_data,
                queue_name=queue_name,
            )

            logger.debug(
                "worker_communicator_command_sent",
                command_id=command.command_id,
                command_type=command.get_command_type(),
                worker_id=worker_id,
                queue_name=queue_name,
                transport_task_id=transport_task_id,
                time_limit=timeout,
            )
            
            result = None

            try:
                from motet.core.distributed.task_control import wait_for_command_outcome

                # ADR-0131: BLPOP cancel + result wakes. Payload is Motet
                # ``cmd:outcome`` (#229), not a broker result backend.
                outcome = wait_for_command_outcome(
                    motet_task_id or None,
                    transport_task_id,
                    timeout_seconds=float(timeout),
                    cancel_scopes=cancel_scopes,
                    # The waiter registry is the command's tenant's keys; a
                    # process with no bound task tenant would
                    # otherwise write it without the prefix.
                    tenant_id=command_tenant,
                    watch=lambda: reclaim_if_unroutable(worker_id, transport_task_id),
                    still_running=self._follows_its_stream(command, motet_task_id, command_tenant, timeout),
                    watch_every_seconds=target_check_seconds(),
                )
                outcome_name = getattr(outcome, "outcome", outcome)
                if outcome_name == "reclaimed":
                    # The worker left routing before its group delivered the
                    # command; the caller routes it again (it never ran).
                    self.comm_stats['reclaimed_commands'] = self.comm_stats.get('reclaimed_commands', 0) + 1
                    logger.info(
                        "worker_communicator_command_reclaimed",
                        command_id=command.command_id,
                        command_type=command.get_command_type(),
                        worker_id=worker_id,
                    )
                    return {
                        'status': 'error',
                        'error': f"Worker {worker_id} left routing before the command was delivered",
                        'error_code': DispatchErrorCode.COMMAND_RECLAIMED.value,
                        'worker_id': worker_id,
                        'response_time_ms': int((time.time() - start_time) * 1000),
                        'task_id': transport_task_id,
                    }
                if outcome_name == "cancelled":
                    hit = getattr(outcome, "cancelled_scope", None)
                    gave_up = _command_error_cancel(command, hit, command_tenant)
                    if gave_up is not None:
                        if _await_result_done(transport_task_id, COMMAND_ERROR_OUTCOME_GRACE_SECONDS, command_tenant):
                            outcome_name = "completed"
                        else:
                            self.comm_stats['failed_commands'] += 1
                            logger.warning(
                                "worker_communicator_command_error_without_outcome",
                                command_id=command.command_id,
                                command_type=command.get_command_type(),
                                worker_id=worker_id,
                                error_type=gave_up,
                            )
                            return {
                                'status': 'error',
                                'error': f"The command failed ({gave_up}); its result did not arrive in time",
                                'error_code': DispatchErrorCode.COMMAND_FAILED.value,
                                'error_type': gave_up,
                                'worker_id': worker_id,
                                'response_time_ms': int((time.time() - start_time) * 1000),
                                'task_id': transport_task_id,
                            }
                if outcome_name == "cancelled":
                    workflow_hit = bool(hit and str(hit).startswith("wfrun-"))
                    if workflow_hit:
                        reason = "Workflow cancelled (wait)"
                        error_code = "workflow_cancelled"
                    else:
                        reason = "Task cancelled (wait)"
                        error_code = "task_cancelled"
                    return self._cancelled_result(
                        command=command,
                        worker_id=worker_id,
                        start_time=start_time,
                        transport_task_id=transport_task_id,
                        reason=reason,
                        error_code=error_code,
                    )
                if outcome_name == "timeout":
                    raise Exception(f"Task timed out after {timeout}s")

                from motet.core.distributed.redis_command_data_manager import (
                    CommandResultMissing,
                    get_redis_command_data_manager,
                )
                from motet.core.security.record_errors import RecordUnreadable

                ctx = command.distributed_context
                try:
                    result = get_redis_command_data_manager().retrieve_command_wait_outcome(
                        command.command_id,
                        tenant_id=getattr(ctx, "tenant_id", None) if ctx else None,
                        project_id=getattr(ctx, "project_id", None) if ctx else None,
                    )
                except CommandResultMissing as retrieve_error:
                    raise Exception(
                        f"Task result wake received but Motet wait outcome "
                        f"not found for command {command.command_id}"
                    ) from retrieve_error
                except RecordUnreadable as unreadable:
                    # The command ran; what it returned does not open. Never "not
                    # found": the caller fails with record_unreadable.
                    self.comm_stats['failed_commands'] += 1
                    return {
                        'status': 'error',
                        'error': f"RecordUnreadable: {unreadable}",
                        'error_code': DispatchErrorCode.COMMAND_FAILED.value,
                        'error_type': type(unreadable).__name__,
                        'worker_id': worker_id,
                        'response_time_ms': int((time.time() - start_time) * 1000),
                        'task_id': transport_task_id,
                    }
                if not isinstance(result, dict):
                    raise Exception(
                        f"Task result wake received but Motet wait outcome "
                        f"was not an envelope for command {command.command_id}"
                    )
                if result.get("status") == "error":
                    # The worker could not run the command (it raised outside
                    # the command body: unknown type, refused, undecodable).
                    self.comm_stats['failed_commands'] += 1
                    error_type = str(result.get("error_type") or "") or None
                    logger.warning(
                        "worker_communicator_command_failed",
                        command_id=command.command_id,
                        command_type=command.get_command_type(),
                        worker_id=worker_id,
                        error_type=error_type,
                        error=str(result.get("error")),
                    )
                    return {
                        'status': 'error',
                        'error': f"{error_type}: {result.get('error')}" if error_type else str(result.get('error')),
                        'error_code': DispatchErrorCode.COMMAND_FAILED.value,
                        'error_type': error_type,
                        'worker_id': worker_id,
                        'response_time_ms': int((time.time() - start_time) * 1000),
                        'task_id': transport_task_id,
                    }

                response_time = int((time.time() - start_time) * 1000)
                self.comm_stats['successful_commands'] += 1
                self._update_response_time(response_time)

                logger.debug(
                    "worker_communicator_command_completed",
                    command_id=command.command_id,
                    command_type=command.get_command_type(),
                    worker_id=worker_id,
                    response_time_ms=response_time,
                )

                return {
                    'status': 'completed',
                    'result': result,
                    'timing': result.get('result', {}).get('timing', {}) if isinstance(result, dict) and 'result' in result else {},
                    'worker_id': worker_id,
                    'response_time_ms': response_time,
                    'task_id': transport_task_id
                }

            except Exception as e:
                response_time = int((time.time() - start_time) * 1000)

                err_l = str(e).lower()
                # Only a real timeout is called one; a missing or lost
                # outcome keeps its own text below.
                if (
                    "timeout" in err_l
                    or "timed out" in err_l
                    or "time limit" in err_l
                ):
                    self.comm_stats['timeout_commands'] += 1
                    error_code = DispatchErrorCode.COMMAND_TIMEOUT.value
                    error_msg = f"Command timed out after {timeout}s"
                    # Cancel the waiting parent's own scope if it pushed one
                    # (root command_id / workflow_run_id). Nested leaves are a no-op.
                    try:
                        self._cancel_waiter_own_scope(
                            reason=error_msg,
                            source="communicator_timeout",
                        )
                    except Exception as cancel_err:
                        logger.warning(
                            "worker_communicator_timeout_cancel_failed",
                            task_id=motet_task_id,
                            error=str(cancel_err),
                            exc_info=True,
                        )
                else:
                    self.comm_stats['failed_commands'] += 1
                    error_code = DispatchErrorCode.COMMUNICATION_ERROR.value
                    error_msg = f"Command execution failed: {str(e)}"

                logger.warning(
                    "worker_communicator_command_failed",
                    command_id=command.command_id,
                    command_type=command.get_command_type(),
                    worker_id=worker_id,
                    error=error_msg,
                )

                return {
                    'status': 'error',
                    'error': error_msg,
                    'error_code': error_code,
                    'worker_id': worker_id,
                    'response_time_ms': response_time,
                    'task_id': transport_task_id
                }
                
        except Exception as e:
            response_time = int((time.time() - start_time) * 1000)
            self.comm_stats['failed_commands'] += 1
            
            cause = e.__cause__ or e.__context__
            error_msg = f"Communication error: {e}"
            if cause is not None:
                error_msg = f"{error_msg}: {cause}"
            logger.error(
                "worker_communicator_send_failed",
                command_id=command.command_id,
                command_type=command.get_command_type(),
                worker_id=worker_id,
                error=error_msg,
                exc_info=True,
            )
            
            return {
                'status': 'error',
                'error': error_msg,
                'error_code': DispatchErrorCode.COMMUNICATION_ERROR.value,
                'worker_id': worker_id,
                'response_time_ms': response_time
            }

    def get_communication_stats(self) -> Dict[str, Any]:
        """Get communication statistics"""
        return self.comm_stats.copy()
    
    def _update_response_time(self, response_time_ms: int):
        """Update average response time"""
        current_avg = self.comm_stats['avg_response_time_ms']
        total_successful = self.comm_stats['successful_commands']
        
        if total_successful == 1:
            self.comm_stats['avg_response_time_ms'] = response_time_ms
        else:
            self.comm_stats['avg_response_time_ms'] = (
                (current_avg * (total_successful - 1) + response_time_ms) / total_successful
            )
