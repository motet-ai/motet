"""
Motet - Circuit Breaker Implementation

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    Implements a distributed circuit breaker pattern for resilience in the Motet
    distributed architecture. Provides fault tolerance and graceful degradation for
    distributed operations with configurable failure thresholds and timeouts.

Dependencies:
    - pydantic: For data validation and serialization
    - structlog: the open and close log lines
    - typing: For type hints and generic types
    - datetime: For time-based operations
    - collections: For deque-based sliding window

Usage:
    from motet.core.resilience.breaker import CircuitBreaker
    
    breaker = CircuitBreaker(failure_threshold=5, timeout=60)
    result = await breaker.call_async(some_operation)

Notes:
    - Thread-safe implementation with distributed lock support
    - Integrates with WorkerLock for distributed coordination
    - Supports both sync and async operations
    - Configurable failure thresholds and recovery timeouts
    - An opening breaker logs ``circuit_breaker_opened`` at warning (``circuit_breaker_closed``
      at info when it closes). The calls it refuses fail, so on ``/metrics`` they count as
      that tool group's ``motet_tool_call_errors_total``
"""

from __future__ import annotations

import asyncio
import time
from typing import Callable, Dict, Optional, TypeVar, Any, TYPE_CHECKING
from pydantic import BaseModel, Field
from datetime import datetime
from collections import deque

import structlog

if TYPE_CHECKING:
    pass


logger = structlog.get_logger(__name__)

T = TypeVar("T")

# Prometheus counters (optional); initialized lazily so imports without prometheus_client still work.
def _get_worker_lock():
    """Lazy import of WorkerLock to avoid circular dependencies."""
    from ..workers.concurrency_primitives import WorkerLock
    return WorkerLock()


class CircuitState:
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"
class CircuitBreakerOpenException(RuntimeError):
    """Raised when a circuit breaker rejects a call due to OPEN state."""
    pass


class CallResult(BaseModel):
    """Result of a circuit breaker call"""
    success: bool
    result: Any = None
    error: Optional[Exception] = None
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    duration_ms: float = 0.0
    
    model_config = {"arbitrary_types_allowed": True}


class CircuitBreaker:
    def __init__(self, 
                 *, 
                 failure_threshold: int = 5, 
                 reset_timeout_seconds: float = 30.0,
                 success_threshold: int = 1,
                 monitor_window_seconds: int = 300,
                 failure_rate_threshold: float = 0.5,
                 name: str = "unnamed") -> None:
        # Consecutive-failure trip parameters
        self.failure_threshold = max(1, int(failure_threshold))
        self.reset_timeout_seconds = max(1.0, float(reset_timeout_seconds))
        
        # Recovery and failure-rate parameters
        self.success_threshold = max(1, int(success_threshold))
        self.monitor_window_seconds = max(60, int(monitor_window_seconds))
        self.failure_rate_threshold = max(0.0, min(1.0, float(failure_rate_threshold)))
        self.name = name
        
        # State management
        self._state: str = CircuitState.CLOSED
        self._failure_count: int = 0
        self._success_count: int = 0
        self._opened_at: Optional[float] = None
        self._half_open_probe_in_flight: bool = False
        # Pool-agnostic lock (WorkerLock from concurrency_primitives) for asyncio/threads/fork
        self._lock = _get_worker_lock()
        
        # Enhanced tracking
        self.recent_calls: deque = deque(maxlen=100)
        self.total_calls = 0
        self.total_failures = 0
        self.total_successes = 0
        self.last_failure_time: Optional[float] = None
        self.last_success_time: Optional[float] = None
        self.state_changed_at = time.time()


    @property
    def state(self) -> str:
        return self._state

    def call(self, func: Callable[[], T]) -> T:
        """Enhanced call method with failure rate monitoring and detailed tracking"""
        with self._lock:
            self.total_calls += 1
            
            # Check failure rate
            self._check_failure_rate()
            
            now = time.monotonic()
            if self._state == CircuitState.OPEN:
                if self._opened_at is not None and (now - self._opened_at) >= self.reset_timeout_seconds:
                    self._state = CircuitState.HALF_OPEN
                    self._half_open_probe_in_flight = False
                    self.state_changed_at = now
                    self._emit_state_change_event("half_open")
                else:
                    self._emit_circuit_event("call_rejected")
                    raise CircuitBreakerOpenException("circuit_open")

            if self._state == CircuitState.HALF_OPEN:
                if self._half_open_probe_in_flight:
                    raise RuntimeError("circuit_half_open_probe_in_flight")
                self._half_open_probe_in_flight = True

        # Execute function with timing
        start_time = time.time()
        call_result = self._execute_with_tracking(func)
        duration_ms = (time.time() - start_time) * 1000
        
        call_result.duration_ms = duration_ms
        self.recent_calls.append(call_result)

        # Handle result
        if call_result.success:
            self._handle_success()
            return call_result.result
        else:
            err = call_result.error
            if err is None:
                err = RuntimeError("circuit_call_failed_unknown_error")
            self._handle_failure(err)
            raise err

    async def call_async(self, func: Callable[[], T]) -> T:
        """Async variant of call(); use for async callables so failures are observed by the breaker.
        Uses same WorkerLock (concurrency_primitives) as call(); lock released before awaiting."""
        with self._lock:
            self.total_calls += 1
            self._check_failure_rate()
            now = time.monotonic()
            if self._state == CircuitState.OPEN:
                if self._opened_at is not None and (now - self._opened_at) >= self.reset_timeout_seconds:
                    self._state = CircuitState.HALF_OPEN
                    self._half_open_probe_in_flight = False
                    self.state_changed_at = now
                    self._emit_state_change_event("half_open")
                else:
                    self._emit_circuit_event("call_rejected")
                    raise RuntimeError("circuit_open")
            if self._state == CircuitState.HALF_OPEN:
                if self._half_open_probe_in_flight:
                    raise RuntimeError("circuit_half_open_probe_in_flight")
                self._half_open_probe_in_flight = True

        start_time = time.time()
        try:
            result = func()
            # We're already in async context (call_async); await coroutines directly.
            # Do not use run_async_safe here—that is for sync callers running async code.
            if asyncio.iscoroutine(result):
                result = await result
            call_result = CallResult(success=True, result=result)
        except Exception as e:
            call_result = CallResult(success=False, error=e)
        duration_ms = (time.time() - start_time) * 1000
        call_result.duration_ms = duration_ms
        self.recent_calls.append(call_result)

        if call_result.success:
            self._handle_success()
            if self._state == CircuitState.HALF_OPEN:
                with self._lock:
                    self._half_open_probe_in_flight = False
            return call_result.result
        else:
            if self._state == CircuitState.HALF_OPEN:
                with self._lock:
                    self._half_open_probe_in_flight = False
            err = call_result.error
            if err is None:
                err = RuntimeError("circuit_async_call_failed_unknown_error")
            self._handle_failure(err)
            raise err

    def _execute_with_tracking(self, func: Callable[[], T]) -> CallResult:
        """Execute function and track the result"""
        try:
            result = func()
            return CallResult(success=True, result=result)
        except Exception as e:
            return CallResult(success=False, error=e)

    def _handle_success(self):
        """Handle a successful call"""
        with self._lock:
            self.total_successes += 1
            self.last_success_time = time.time()
            
            if self._state == CircuitState.HALF_OPEN:
                self._success_count += 1
                if self._success_count >= self.success_threshold:
                    self._transition_to_closed()
            elif self._state == CircuitState.CLOSED:
                # Reset failure count on success
                self._failure_count = 0

    def _handle_failure(self, error: Exception):
        """Handle a failed call"""
        with self._lock:
            self.total_failures += 1
            self._failure_count += 1
            self.last_failure_time = time.time()
            
            # Reset success count
            self._success_count = 0
            
            # Check if we should open the circuit
            if (self._state in [CircuitState.CLOSED, CircuitState.HALF_OPEN] and
                self._failure_count >= self.failure_threshold):
                self._transition_to_open()
            
            self._emit_circuit_event("call_failed", {"error": str(error)})

    def _check_failure_rate(self):
        """Check if failure rate exceeds threshold"""
        if len(self.recent_calls) < 10:  # Need minimum calls to calculate rate
            return
        
        current_time = time.time()
        window_start = current_time - self.monitor_window_seconds
        
        # Filter calls within the monitoring window
        recent_calls_in_window = [
            call for call in self.recent_calls
            if call.timestamp.timestamp() >= window_start
        ]
        
        if len(recent_calls_in_window) < 5:  # Need minimum calls
            return
        
        failure_rate = sum(1 for call in recent_calls_in_window if not call.success) / len(recent_calls_in_window)
        
        if (failure_rate >= self.failure_rate_threshold and 
            self._state == CircuitState.CLOSED):
            self._transition_to_open()
            self._emit_circuit_event("opened_by_failure_rate", {"failure_rate": failure_rate})

    def _transition_to_open(self):
        """Transition circuit to OPEN state"""
        old_state = self._state
        self._state = CircuitState.OPEN
        self._opened_at = time.monotonic()
        self.state_changed_at = time.time()
        self._success_count = 0
        
        self._emit_state_change_event("open", old_state)
        logger.warning("circuit_breaker_opened", circuit_name=self.name, previous_state=old_state,
                       failure_count=self._failure_count, reset_timeout_seconds=self.reset_timeout_seconds)

    def _transition_to_closed(self):
        """Transition circuit to CLOSED state"""
        old_state = self._state
        self._state = CircuitState.CLOSED
        self.state_changed_at = time.time()
        self._success_count = 0
        self._failure_count = 0
        self._half_open_probe_in_flight = False
        
        self._emit_state_change_event("closed", old_state)
        logger.info("circuit_breaker_closed", circuit_name=self.name, previous_state=old_state)

    def _emit_state_change_event(
        self, new_state: str, old_state: Optional[str] = None
    ) -> None:
        """Emit state change event"""
        self._emit_circuit_event("state_changed", {
            "old_state": old_state or "unknown",
            "new_state": new_state,
            "failure_count": self._failure_count
        })

    def _emit_circuit_event(
        self, event_type: str, data: Optional[Dict[str, Any]] = None
    ) -> None:
        """Emit circuit breaker events"""
        try:
            from ..workers import global_bus
            global_bus.publish({
                "kind": f"circuit_breaker_{event_type}",
                "circuit_name": self.name,
                "state": self._state,
                "failure_count": self._failure_count,
                "success_count": self._success_count,
                **(data or {})
            })
        except Exception:
            pass  # Don't fail on event emission

    def get_stats(self) -> Dict[str, Any]:
        """Get comprehensive circuit breaker statistics"""
        current_time = time.time()
        time_in_current_state = current_time - self.state_changed_at
        
        # Calculate recent failure rate
        recent_failures = sum(1 for call in self.recent_calls if not call.success)
        recent_failure_rate = recent_failures / len(self.recent_calls) if self.recent_calls else 0.0
        
        # Calculate average response time
        recent_durations = [call.duration_ms for call in self.recent_calls if call.success]
        avg_response_time = sum(recent_durations) / len(recent_durations) if recent_durations else 0.0
        
        return {
            "name": self.name,
            "state": self._state,
            "time_in_current_state_seconds": time_in_current_state,
            "failure_count": self._failure_count,
            "success_count": self._success_count,
            "total_calls": self.total_calls,
            "total_failures": self.total_failures,
            "total_successes": self.total_successes,
            "recent_failure_rate": recent_failure_rate,
            "avg_response_time_ms": avg_response_time,
            "last_failure_time": self.last_failure_time,
            "last_success_time": self.last_success_time,
            "config": {
                "failure_threshold": self.failure_threshold,
                "reset_timeout_seconds": self.reset_timeout_seconds,
                "success_threshold": self.success_threshold,
                "failure_rate_threshold": self.failure_rate_threshold
            }
        }

    def reset(self):
        """Reset circuit breaker statistics"""
        with self._lock:
            self._failure_count = 0
            self._success_count = 0
            self.last_failure_time = None
            self.last_success_time = None
            self.recent_calls.clear()
            self.total_calls = 0
            self.total_failures = 0
            self.total_successes = 0
            
            if self._state != CircuitState.CLOSED:
                self._transition_to_closed()
            
            self._emit_circuit_event("reset")


_breakers: Dict[str, CircuitBreaker] = {}


def get_breaker(name: str, *, failure_threshold: int, reset_timeout_seconds: float, **kwargs) -> CircuitBreaker:
    """Get or create the named circuit breaker; extra kwargs go to CircuitBreaker."""
    br = _breakers.get(name)
    if br is None:
        br = CircuitBreaker(
            failure_threshold=failure_threshold, 
            reset_timeout_seconds=reset_timeout_seconds,
            name=name,
            **kwargs
        )
        _breakers[name] = br
    return br


def get_breaker_configured(
    name: str,
    *,
    default_failure_threshold: int,
    default_reset_timeout_seconds: float,
    override_failure_threshold: Optional[int] = None,
    override_reset_timeout_seconds: Optional[float] = None,
    **kwargs
) -> CircuitBreaker:
    """Enhanced get_breaker_configured with additional options"""
    failure_threshold = int(override_failure_threshold if override_failure_threshold is not None else default_failure_threshold)
    reset_timeout = float(override_reset_timeout_seconds if override_reset_timeout_seconds is not None else default_reset_timeout_seconds)
    return get_breaker(
        name, 
        failure_threshold=failure_threshold, 
        reset_timeout_seconds=reset_timeout,
        **kwargs
    )


def get_all_breaker_stats() -> Dict[str, Dict[str, Any]]:
    """Get statistics for all circuit breakers"""
    return {name: breaker.get_stats() for name, breaker in _breakers.items()}


def reset_all_breakers():
    """Reset all circuit breakers"""
    for breaker in _breakers.values():
        breaker.reset()


__all__ = [
    "CircuitBreaker", 
    "CircuitState",
    "CircuitBreakerOpenException",
    "get_breaker", 
    "get_breaker_configured",
    "get_all_breaker_stats",
    "reset_all_breakers",
]


