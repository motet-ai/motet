"""
Motet - Worker Lifecycle

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    Worker lifecycle management for the Motet distributed framework.
    Handles health monitoring, start/stop/restart, and termination of workers.
    Start/stop/restart delegate to a pluggable backend: Docker (same
    host) or Firecracker (hibernated KVM seats).
    Successful start/restart stamps ``lifecycle_backend`` (and shelf /
    snapshot / slot when the backend returns them) onto the readiness row.
    ``running_workspace_link`` answers a running workspace seat's link (the
    address the platform dials and this life's secret) from the host its
    record names, without waking it.

Dependencies:
    - typing: Type hints and annotations
    - motet.core.distributed.seats.backends: get_lifecycle_backend
    - Base interfaces and implementations

Usage:
    from motet.core.distributed.seats.lifecycle import (
        SeatLifecycleService,
        get_lifecycle_service,
        TerminationReason,
        TerminationMethod,
        WorkerHealthMetrics,
        running_workspace_link,
    )

    link = running_workspace_link("acme", "workspace_ab12cd34")   # None unless it runs now
    if link is not None and link["proof"] == "tls-psk":           # "" for a seat from before the link's proof
        answer, _ = _exchange(link, {"type": "process", "action": "list"}, (), timeout_s=60)

Notes:
    - Provides core lifecycle functionality (start, stop, restart, terminate).
    - Readiness state updates (STOPPED/STARTING/RESTARTING) are done here;
      backends only perform the physical action. A Firecracker start already
      waited for listen-ready and the guest marks itself ready — do not
      pull that row back to STARTING or pinned claim cannot route.
"""


import time
import signal
from enum import Enum
from typing import Dict, List, Optional, Any, TypedDict
from pydantic import BaseModel
from datetime import datetime

import structlog

from ..worker_readiness import get_readiness_service, WorkerState
from ..redis_manager import retrieve_structured_data_sync
from ..tenant_keys import worker_utilization_key
from motet.core.constants import DEFAULT_REDIS_URL
from motet.core.workers.concurrency_primitives import worker_sleep
from motet.core.distributed.seats.backends import Capability, SeatStart
from motet.core.distributed.seats.roles import WORKER_ROLE

logger = structlog.get_logger(__name__)


def gate_tenant_records(tenant_id: Optional[str]) -> None:
    """Restore a product tenant's working state when its Valkey lost it (one ``EXISTS`` when nothing was lost)."""
    from motet.core.distributed.tenant_keys import is_platform_tenant_id, is_usable_tenant_id
    from motet.core.records.tenant_restore import gate_tenant

    if is_usable_tenant_id(tenant_id) and not is_platform_tenant_id(tenant_id):
        gate_tenant(str(tenant_id))


def start_gated(backend: Any, start: SeatStart) -> Dict[str, Any]:
    """Start a seat; a tenant's seat only once its working state is whole.

    Every start of a tenant's seat goes through here (``seats/tenant.py``
    for every role, and a claimed worker's restart), so no seat comes up
    over a Valkey whose records are not restored. A tenant's own Valkey is
    where those records are restored to, so its start waits for nothing.
    """
    from motet.core.distributed.seats.roles import VALKEY_SEAT_ROLE

    if start.role != VALKEY_SEAT_ROLE:
        gate_tenant_records(start.tenant_id)
    started: Dict[str, Any] = backend.start_seat(start)
    return started


class WorkspaceLink(TypedDict):
    """Where the platform reaches a running workspace seat, and this life's link secret."""

    host: str
    port: int
    secret: str
    # The protocol the seat's link speaks ("tls-psk", ``motet.core.seat.link.LINK_PROOF``); "" for a seat from before
    # it, which an owner never dials.
    proof: str
    # The seat host the registry places it on ("" on a Docker host's record that names none).
    host_id: str


def running_workspace_link(tenant_id: str, seat_id: str, *, backend: Any = None) -> Optional[WorkspaceLink]:
    """The link of the tenant's workspace seat while it runs; None when it does not, or no one can say.

    The seat's registry record names its host (and must be the tenant's
    workspace seat); that host answers from what it runs now. A Firecracker
    host with a link port base answers ``routable``, its address on the
    host's link address, which is what the platform dials; without one the
    slot address, which only that host reaches. A Docker host answers the
    container's (or its gate's) address on the workspaces bridge. Asking
    never starts, wakes or restores the seat; a host that does not answer
    is None, logged.
    """
    from motet.core.distributed.seats.backends import get_lifecycle_backend
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.seats.roles import WORKSPACE_ROLE
    from motet.core.distributed.tenant_keys import normalize_tenant_id

    try:
        record = get_seat_registry().get(seat_id)
    except Exception as exc:
        logger.warning("running_workspace_link_record_unreadable", tenant_id=tenant_id, seat_id=seat_id, error=str(exc))
        return None
    if record is None or record.role != WORKSPACE_ROLE:
        return None
    if normalize_tenant_id(record.tenant_id) != normalize_tenant_id(tenant_id):
        logger.warning("running_workspace_link_other_tenant", tenant_id=tenant_id, seat_id=seat_id)
        return None
    try:
        link = (backend or get_lifecycle_backend()).running_link(seat_id)
    except Exception as exc:
        logger.warning("running_workspace_link_unavailable", tenant_id=tenant_id, seat_id=seat_id, error=str(exc),
                       error_type=type(exc).__name__)
        return None
    if not link:
        return None
    routable = link.get("routable")
    where = routable if isinstance(routable, dict) and routable.get("host") else link
    try:
        return WorkspaceLink(host=str(where["host"]), port=int(where["port"]), secret=str(link["secret"]),
                             proof=str(link.get("proof") or ""), host_id=record.host_id or "")
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("running_workspace_link_malformed", tenant_id=tenant_id, seat_id=seat_id, error=str(exc))
        return None


class TerminationReason(Enum):
    """Reasons for worker termination"""
    UNRESPONSIVE = "unresponsive"
    HIGH_ERROR_RATE = "high_error_rate"
    MEMORY_LEAK = "memory_leak"
    STUCK_TASKS = "stuck_tasks"
    MANUAL_REQUEST = "manual_request"
    HEALTH_CHECK_FAILED = "health_check_failed"
    TIMEOUT_EXCEEDED = "timeout_exceeded"


class TerminationMethod(Enum):
    """Methods for terminating workers"""
    GRACEFUL_SHUTDOWN = "graceful_shutdown"  # SIGTERM, allow cleanup
    FORCED_KILL = "forced_kill"              # SIGKILL, immediate termination
    DOCKER_RESTART = "docker_restart"        # Restart Docker container


class WorkerHealthMetrics(BaseModel):
    """Health metrics for a worker"""
    worker_id: str
    last_heartbeat: float
    active_tasks: int
    memory_usage_mb: float
    cpu_usage_percent: float
    uptime_seconds: float
    
    def is_healthy(self) -> bool:
        """A worker is healthy while its last heartbeat is under 5 minutes old."""
        return time.time() - self.last_heartbeat <= 300
    
    def get_termination_reason(self) -> Optional[TerminationReason]:
        """Get the reason this worker should be terminated, if any"""
        if not self.is_healthy():
            return TerminationReason.UNRESPONSIVE
        return None


class SeatLifecycleService:
    """
    Service for managing worker health monitoring and lifecycle (start/stop/restart/terminate).

    Start/stop/restart delegate to a pluggable backend (ADR-0067). This service
    drives readiness state; the backend performs the physical action (Docker or Firecracker).
    """

    def __init__(
        self,
        redis_url: str = DEFAULT_REDIS_URL,
        backend: Optional[Any] = None,
    ):
        self.redis_url = redis_url
        self._termination_history: List[Dict[str, Any]] = []

        if backend is None:
            from .backends import get_lifecycle_backend

            backend = get_lifecycle_backend()
        self._backend = backend

        # Configuration
        self.max_termination_history = 100
        
    def initialize(self):
        """
        Initialize the lifecycle service.
        
        NOTE (ADR-0038): Continuous health monitoring is now handled by parent_coordinator.py.
        This service provides termination coordination and policy enforcement only.
        """
        logger.info("seat_lifecycle_service_initialized", mode="coordination_only")
    
    def shutdown(self):
        """
        Shutdown the lifecycle service.
        
        NOTE (ADR-0038): Health monitoring is handled by parent_coordinator.py; no threads here.
        """
        logger.info("seat_lifecycle_service_shutdown_complete")
    
    def terminate_worker(self, 
                             worker_id: str, 
                             reason: TerminationReason,
                             method: TerminationMethod = TerminationMethod.GRACEFUL_SHUTDOWN,
                             timeout_seconds: int = 60) -> Dict[str, Any]:
        """
        Terminate a specific worker.
        
        Args:
            worker_id: ID of worker to terminate
            reason: Reason for termination
            method: Termination method to use
            timeout_seconds: Timeout for graceful shutdown
            
        Returns:
            Dictionary with termination result
        """
        start_time = time.time()
        
        logger.warning(
            "worker_termination_requested",
            worker_id=worker_id,
            reason=reason.value,
            method=method.value,
        )
        
        try:
            readiness_service = get_readiness_service()
            readiness_service.update_worker_state(worker_id, WorkerState.TERMINATING)

            # Execute termination based on method
            if method == TerminationMethod.GRACEFUL_SHUTDOWN:
                result = self._graceful_shutdown(worker_id, timeout_seconds)
            elif method == TerminationMethod.FORCED_KILL:
                result = self._forced_kill(worker_id)
            elif method == TerminationMethod.DOCKER_RESTART:
                result = self._docker_restart(worker_id)
            else:
                raise ValueError(f"Unknown termination method: {method}")
            
            # Record termination in history
            termination_record = {
                'timestamp': datetime.now().isoformat(),
                'worker_id': worker_id,
                'reason': reason.value,
                'method': method.value,
                'duration_seconds': time.time() - start_time,
                'success': result.get('success', False),
                'details': result
            }
            
            self._termination_history.append(termination_record)
            
            # Limit history size
            if len(self._termination_history) > self.max_termination_history:
                self._termination_history = self._termination_history[-self.max_termination_history:]
            
            # Remove from readiness service
            readiness_service.remove_worker(worker_id)
            
            logger.info(
                "worker_termination_completed",
                worker_id=worker_id,
                success=bool(result.get("success")),
                duration_seconds=(time.time() - start_time),
            )
            
            return termination_record
            
        except Exception as e:
            error_record = {
                'timestamp': datetime.now().isoformat(),
                'worker_id': worker_id,
                'reason': reason.value,
                'method': method.value,
                'duration_seconds': time.time() - start_time,
                'success': False,
                'error': str(e)
            }
            
            self._termination_history.append(error_record)
            logger.error(
                "worker_termination_failed",
                worker_id=worker_id,
                error=str(e),
                exc_info=True,
            )
            
            return error_record

    @staticmethod
    def _start_already_listening(result: Dict[str, Any]) -> bool:
        """True when the backend waited for the guest to accept commands."""
        method = str(result.get("method") or "").strip().lower()
        if method.startswith("firecracker"):
            return True
        return bool(result.get("shelf"))

    def _apply_start_readiness(self, worker_id: str, result: Dict[str, Any], tenant_id: str) -> None:
        """Stamp the seat without pulling a listening guest back to STARTING.

        ``tenant_id`` is the seat's assignment (``unassigned`` for a blank):
        a row written here before the seat registers is the seat's, in its scope.
        """
        readiness_service = get_readiness_service()
        existing = readiness_service.get_worker_info(worker_id)
        if existing is None:
            readiness_service.register_worker(worker_id, serves=[], implements=[], tenant_id=tenant_id)
        elif existing.state not in {
            WorkerState.READY,
            WorkerState.ACCEPTING,
            WorkerState.BUSY,
        }:
            if self._start_already_listening(result):
                readiness_service.update_worker_state(worker_id, WorkerState.READY)
            else:
                readiness_service.update_worker_state(
                    worker_id, WorkerState.STARTING
                )
        self._stamp_lifecycle(worker_id, result)

    def start_worker(self, worker_id: str, **start_options: Any) -> Dict[str, Any]:
        """
        Start a worker (delegates to backend).

        Docker start leaves the row STARTING until the process advertises
        ready. Firecracker start already waited for listen-ready; keep or
        promote READY so a pinned claim can route.

        Args:
            worker_id: ID of the worker to start

        Returns:
            Dictionary with start result (success, method, container?, error?)
        """
        try:
            # A blank for a tenant to claim (``ensure_tenant_seat``) or, with no
            # tenant, a worker's own container; ``concurrency``, ``cpu_weight``
            # and ``by_load`` are the blank's sizing and placement.
            result = self._backend.start_seat(SeatStart(role=WORKER_ROLE, seat_id=worker_id, blank=True, **start_options))
            if result.get("success"):
                self._apply_start_readiness(worker_id, result, "unassigned")
            return result
        except Exception as e:
            logger.warning("seat_lifecycle_start_worker_failed", worker_id=worker_id, error=str(e), error_type=type(e).__name__, exc_info=True)
            return {"success": False, "error": str(e)}

    def stop_worker(self, worker_id: str, timeout_seconds: int = 30) -> Dict[str, Any]:
        """
        Stop a worker (delegates to backend). Updates readiness to STOPPED first.

        Args:
            worker_id: ID of the worker to stop
            timeout_seconds: Timeout in seconds before force stop

        Returns:
            Dictionary with stop result
        """
        try:
            readiness_service = get_readiness_service()
            readiness_service.update_worker_state(worker_id, WorkerState.STOPPED)
            return self._backend.stop_seat(worker_id, timeout_seconds)
        except Exception as e:
            logger.warning("seat_lifecycle_stop_worker_failed", worker_id=worker_id, error=str(e), error_type=type(e).__name__, exc_info=True)
            return {"success": False, "error": str(e)}

    def restart_worker(self, worker_id: str) -> Dict[str, Any]:
        """
        Restart a worker (delegates to backend). Updates readiness RESTARTING then STARTING.

        Firecracker seats that still have a tenant shelf snapshot are
        stopped and restored from that snapshot (already claimed). A
        claimed seat without a snapshot is terminated and restored from
        the blank golden — agent in-memory restart would also lose the
        claim after an in-guest checkout.

        Args:
            worker_id: ID of the worker to restart

        Returns:
            Dictionary with restart result
        """
        try:
            readiness_service = get_readiness_service()
            info = readiness_service.get_worker_info(worker_id)
            assigned = (info.assigned_tenant_id if info else None) or "unassigned"
            readiness_service.update_worker_state(worker_id, WorkerState.RESTARTING)
            result = self._restart_via_backend(worker_id)
            if result.get("success"):
                self._apply_start_readiness(worker_id, result, assigned)
            return result
        except Exception as e:
            logger.warning("seat_lifecycle_restart_worker_failed", worker_id=worker_id, error=str(e), error_type=type(e).__name__, exc_info=True)
            return {"success": False, "error": str(e)}

    def _restart_via_backend(self, worker_id: str) -> Dict[str, Any]:
        backend = self._backend
        if Capability.HIBERNATE not in backend.seat_capabilities(worker_id):
            return backend.restart_seat(worker_id)

        info = get_readiness_service().get_worker_info(worker_id)
        assigned = getattr(info, "assigned_tenant_id", None) if info else None
        if not assigned or assigned in {"unassigned", "platform"}:
            return backend.restart_seat(worker_id)

        gate_tenant_records(assigned)
        snapshot_id = backend.tenant_snapshot_id(assigned)
        stop_result = backend.stop_seat(worker_id)
        if not stop_result.get("success"):
            return stop_result
        if snapshot_id:
            return start_gated(backend, SeatStart(role=WORKER_ROLE, seat_id=worker_id, tenant_id=assigned))
        result = backend.start_seat(SeatStart(role=WORKER_ROLE, seat_id=worker_id, blank=True))
        result["note"] = "blank_restore_after_claimed_restart_without_snapshot"
        return result

    def _stamp_lifecycle(self, worker_id: str, result: Dict[str, Any]) -> None:
        try:
            slot_raw = result.get("slot")
            slot: Optional[int]
            try:
                slot = int(slot_raw) if slot_raw is not None and slot_raw != "" else None
            except (TypeError, ValueError):
                slot = None
            get_readiness_service().update_worker_lifecycle_stamp(
                worker_id,
                lifecycle_backend=result.get("method"),
                lifecycle_shelf=result.get("shelf"),
                lifecycle_snapshot_id=result.get("snapshot_id"),
                lifecycle_slot=slot,
            )
        except Exception as e:
            logger.warning(
                "worker_lifecycle_stamp_failed",
                worker_id=worker_id,
                error=str(e),
            )
    
    def get_worker_health_metrics(self, worker_id: str) -> Optional[WorkerHealthMetrics]:
        """Get comprehensive health metrics for a worker"""
        try:
            # Get basic info from readiness service
            readiness_service = get_readiness_service()
            worker_info = readiness_service.get_worker_info(worker_id)
            
            if not worker_info:
                return None
            
            # Get additional metrics from Redis
            redis_metrics = self._get_redis_worker_metrics(worker_id)
            
            # Combine metrics
            return WorkerHealthMetrics(
                worker_id=worker_id,
                last_heartbeat=worker_info.last_heartbeat,
                active_tasks=worker_info.active_commands,
                memory_usage_mb=redis_metrics.get('memory_usage_mb', 0),
                cpu_usage_percent=redis_metrics.get('cpu_usage_percent', 0),
                uptime_seconds=time.time() - worker_info.startup_time if worker_info.startup_time > 0 else 0
            )
            
        except Exception as e:
            logger.warning(
                "worker_health_metrics_failed",
                worker_id=worker_id,
                error=str(e),
                exc_info=True,
            )
            return None
    
    def get_unhealthy_workers(self) -> List[str]:
        """Get list of workers that should be terminated.

        Excludes workers in STOPPED, TERMINATING, or RESTARTING state so we
        do not auto-terminate lifecycle-managed workers.
        """
        readiness_service = get_readiness_service()
        all_workers = readiness_service.get_all_workers()
        excluded_states = {
            WorkerState.STOPPED,
            WorkerState.TERMINATING,
            WorkerState.RESTARTING,
        }

        unhealthy_workers = []
        for worker_id, worker_info in all_workers.items():
            if worker_info.state in excluded_states:
                continue
            metrics = self.get_worker_health_metrics(worker_id)
            if metrics and not metrics.is_healthy():
                unhealthy_workers.append(worker_id)
        return unhealthy_workers
    
    def auto_terminate_unhealthy_workers(self) -> List[Dict[str, Any]]:
        """Automatically terminate all unhealthy workers"""
        unhealthy_workers = self.get_unhealthy_workers()
        termination_results = []
        
        for worker_id in unhealthy_workers:
            metrics = self.get_worker_health_metrics(worker_id)
            if metrics:
                reason = metrics.get_termination_reason()
                if reason:
                    # Choose termination method based on reason
                    if reason in [TerminationReason.UNRESPONSIVE, TerminationReason.STUCK_TASKS]:
                        method = TerminationMethod.FORCED_KILL
                    else:
                        method = TerminationMethod.GRACEFUL_SHUTDOWN
                    
                    result = self.terminate_worker(worker_id, reason, method)
                    termination_results.append(result)
        
        return termination_results
    
    def get_termination_history(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Get recent termination history"""
        return self._termination_history[-limit:]
    
    # Private methods for different termination strategies
    
    def _graceful_shutdown(self, worker_id: str, timeout_seconds: int) -> Dict[str, Any]:
        """Attempt graceful shutdown of worker"""
        try:
            # Send SIGTERM to worker process
            pid = self._get_worker_pid(worker_id)
            if pid:
                import os
                os.kill(pid, signal.SIGTERM)
                
                # Wait for graceful shutdown
                for _ in range(timeout_seconds):
                    if not self._is_worker_alive(worker_id):
                        return {'success': True, 'method': 'graceful_shutdown'}
                    worker_sleep(1)
                
                # If still alive, force kill
                logger.warning("worker_shutdown_not_graceful_forcing_kill", worker_id=worker_id)
                return self._forced_kill(worker_id)
            else:
                return {'success': False, 'error': 'Could not find worker PID'}
                
        except Exception as e:
            logger.warning("seat_lifecycle_graceful_shutdown_failed", worker_id=worker_id, error=str(e), error_type=type(e).__name__, exc_info=True)
            return {'success': False, 'error': str(e)}
    
    def _forced_kill(self, worker_id: str) -> Dict[str, Any]:
        """Force kill worker process"""
        try:
            pid = self._get_worker_pid(worker_id)
            if pid:
                import os
                os.kill(pid, signal.SIGKILL)
                
                # Verify termination
                worker_sleep(2)
                if not self._is_worker_alive(worker_id):
                    return {'success': True, 'method': 'forced_kill'}
                else:
                    return {'success': False, 'error': 'Worker still alive after SIGKILL'}
            else:
                return {'success': False, 'error': 'Could not find worker PID'}
                
        except Exception as e:
            logger.warning("seat_lifecycle_forced_kill_failed", worker_id=worker_id, error=str(e), error_type=type(e).__name__, exc_info=True)
            return {'success': False, 'error': str(e)}
    
    def _docker_restart(self, worker_id: str) -> Dict[str, Any]:
        """Restart worker via backend (used by terminate_worker for DOCKER_RESTART)."""
        readiness_service = get_readiness_service()
        readiness_service.update_worker_state(worker_id, WorkerState.RESTARTING)
        result = self._restart_via_backend(worker_id)
        if result.get("success"):
            readiness_service.update_worker_state(worker_id, WorkerState.STARTING)
            self._stamp_lifecycle(worker_id, result)
        return result
    
    def _get_worker_pid(self, worker_id: str) -> Optional[int]:
        """Get process ID for worker from Redis worker registry."""
        try:
            readiness = get_readiness_service()
            worker_data = retrieve_structured_data_sync(
                "worker_lifecycle",
                readiness.registration_key(worker_id, readiness.scope_of(worker_id)),
                format_type="json_string"
            )
            
            if worker_data:
                return worker_data.get('worker_pid')
        except Exception as e:
            logger.warning("worker_pid_lookup_failed", worker_id=worker_id, error=str(e), exc_info=True)
        
        return None
    
    def _is_worker_alive(self, worker_id: str) -> bool:
        """Check if worker process is still alive"""
        pid = self._get_worker_pid(worker_id)
        if pid:
            try:
                import os
                os.kill(pid, 0)  # Signal 0 just checks if process exists
                return True
            except OSError:
                return False
        return False
    
    def _get_redis_worker_metrics(self, worker_id: str) -> Dict[str, Any]:
        """Get worker metrics directly from Redis worker registry using UnifiedRedisManager."""
        try:
            readiness = get_readiness_service()
            scope = readiness.scope_of(worker_id)
            worker_data = retrieve_structured_data_sync(
                "worker_lifecycle", readiness.registration_key(worker_id, scope), format_type="hash"
            )
            
            # Also check utilization data for real-time health metrics
            utilization_data = retrieve_structured_data_sync(
                "worker_lifecycle", worker_utilization_key(scope, worker_id), format_type="hash"
            )
            
            # Start with worker registration data
            metrics = {
                'memory_usage_mb': worker_data.get('memory_usage_mb', 0) if worker_data else 0,
                'cpu_usage_percent': worker_data.get('cpu_usage_percent', 0) if worker_data else 0,
                'active_commands': worker_data.get('active_commands', 0) if worker_data else 0,
                'last_heartbeat': worker_data.get('last_heartbeat', 0) if worker_data else 0,
                'state': worker_data.get('state', 'unknown') if worker_data else 'unknown',
                'warmup_completed': worker_data.get('warmup_completed', False) if worker_data else False,
            }
            
            # Override with real-time utilization data if available
            if utilization_data:
                # ADR-0107 metric-fix: prefer the cgroup working set (matches
                # `docker stats` exactly) when available; otherwise fall back
                # to the sum-of-USS, which is the OOM-relevant per-process
                # accounting (no shared-page double counting). The
                # sum-of-RSS is intentionally NOT preferred — it counts
                # mmap'd library / model file pages that the kernel evicts
                # under pressure, inflating the dashboard reading vs. true
                # container memory consumption.
                cgroup_ws = float(utilization_data.get('cgroup_memory_working_set_mb', 0) or 0)
                uss_sum = float(utilization_data.get('total_memory_mb', 0) or 0)
                metrics['memory_usage_mb'] = cgroup_ws if cgroup_ws > 0 else uss_sum
                metrics['cpu_usage_percent'] = float(utilization_data.get('avg_cpu_percent', 0))
                metrics['overall_health_score'] = float(utilization_data.get('overall_health_score', 0))
                metrics['total_processes'] = int(utilization_data.get('total_processes', 0))
                metrics['healthy_processes'] = int(utilization_data.get('healthy_processes', 0))
                
            return metrics
            
        except Exception as e:
            logger.warning("worker_redis_metrics_failed", worker_id=worker_id, error=str(e), exc_info=True)
        
        return {}


# Global service instance
_lifecycle_service: Optional[SeatLifecycleService] = None


def get_lifecycle_service() -> SeatLifecycleService:
    """Get or create the global worker lifecycle service"""
    global _lifecycle_service
    
    if _lifecycle_service is None:
        import os
        redis_url = os.getenv('MOTET_REDIS_URL', DEFAULT_REDIS_URL)
        _lifecycle_service = SeatLifecycleService(redis_url)
        _lifecycle_service.initialize()
    
    return _lifecycle_service


# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


def _drop_for_snapshot() -> bool:
    global _lifecycle_service
    service, _lifecycle_service = _lifecycle_service, None
    return service is not None


register_snapshot_unsafe("seat_lifecycle_service", _drop_for_snapshot)
