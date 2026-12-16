"""
Motet - Scheduling Models

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Comprehensive scheduling models for the Motet distributed framework.
    Provides data structures for schedule metadata, execution tracking,
    and comprehensive schedule management. Includes status tracking,
    worker targeting, and error handling.

Dependencies:
    - datetime: Time and date handling for scheduling
    - enum: Schedule status enumeration
    - pydantic: Data validation and model definitions
    - typing: Type hints and annotations
    - Distributed command system

Usage:
    from motet.core.orchestration.scheduling.models import (
        ScheduleMetadata, ScheduleStatus, ScheduleFilter
    )
    
    # Create schedule metadata
    schedule = ScheduleMetadata(
        schedule_id="schedule_123",
        command_id="cmd_123",
        command_type="core.agent_turn",
        schedule_type=ScheduleType.DELAYED,
        scheduled_at=datetime.now(timezone.utc)
    )
    
    # Check schedule status
    if schedule.status == ScheduleStatus.ACTIVE:
        # Handle active schedule
        pass

Notes:
    - Provides comprehensive schedule metadata and tracking
    - Includes schedule status management and execution tracking
    - Supports worker targeting and affinity management
    - Includes error tracking and retry management; a
      ``ScheduleExecutionResult`` with ``retryable=False`` ends a one-time
      schedule as failed
    - Schedule types are immediate, delayed (one time) and recurring (cron or interval)
    - Integrates with distributed command system
    - Includes comprehensive schedule lifecycle management
    - ``target_digest`` is a short digest of what a schedule runs (its
      command type and data). A fire carries it in its mark and a person's
      approval of the schedule names it (``lockbox_uses.schedule_use``).
"""


import hashlib
import json
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from motet.core.commands.distributed import ScheduleType


def _utc_now() -> datetime:
    """Return current UTC time as timezone-aware datetime"""
    return datetime.now(timezone.utc)


class ScheduleStatus(str, Enum):
    """Status of a scheduled command"""
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    EXPIRED = "expired"


def target_digest(command_type: Any, command_data: Any) -> str:
    """A short digest of what a schedule runs: its command type and the command's data.

    A person's approval of a schedule names this digest, and each fire
    carries the digest of what it is about to run, so an approval holds
    only for the target it was given for. The same type and data always
    give the same digest, whatever the order of the data's keys.
    """
    body = json.dumps({"command_type": str(getattr(command_type, "value", command_type) or ""),
                       "command_data": command_data}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:20]


def schedule_target_digest(schedule: "ScheduleMetadata") -> str:
    """``target_digest`` of a stored schedule: the type and data its fires are built from."""
    return target_digest(schedule.command_type, (schedule.metadata or {}).get("original_command_data", {}))


class ScheduleMetadata(BaseModel):
    """Metadata for a scheduled command execution"""
    
    # Core identifiers
    schedule_id: str
    command_id: str
    command_type: str
    name: Optional[str] = None  # Optional human-readable name for the schedule
    
    # Schedule configuration
    schedule_type: ScheduleType
    created_at: datetime = Field(default_factory=_utc_now)
    scheduled_at: Optional[datetime] = None
    cron_expression: Optional[str] = None
    timezone: Optional[str] = None  # The IANA time zone the cron expression is read in; UTC when None
    recurring_until: Optional[datetime] = None
    
    # Execution tracking
    status: ScheduleStatus = ScheduleStatus.ACTIVE
    execution_count: int = 0
    max_executions: Optional[int] = None
    last_execution_at: Optional[datetime] = None
    next_execution_at: Optional[datetime] = None
    
    # Metadata and context
    created_by: Optional[str] = None  # Whose schedule it is: its runs run as this principal (its owner)
    #: Who made it: the owner, or a platform admin who made it for them. A schedule whose maker is not its owner
    #: runs without the owner's Lockbox entries; one that names no maker does not fire.
    made_by: str = ""
    #: Whether it counts toward the schedule caps (``scheduling.caps``): False for a bundle's declared schedule.
    counted: bool = True
    tenant_id: Optional[str] = None   # For multi-tenancy
    project_id: Optional[str] = None   # For multi-project isolation (ADR-0056)
    metadata: Dict[str, Any] = Field(default_factory=dict)
    
    # Worker targeting (ADR-0025 enhancement)
    target_worker_id: Optional[str] = None  # Force execution on specific worker
    preferred_worker_ids: List[str] = Field(default_factory=list)  # Preferred workers in order
    worker_affinity: Optional[str] = None  # Affinity key for consistent worker selection
    avoid_worker_ids: List[str] = Field(default_factory=list)  # Workers to avoid
    
    # Error tracking
    last_error: Optional[str] = None
    consecutive_failures: int = 0
    max_consecutive_failures: int = 3
    
    # Additional scheduling parameters
    interval_seconds: Optional[int] = None  # For RECURRING schedules
    max_retries: int = 3  # Maximum retry attempts
    timeout_seconds: int = 300  # Command timeout in seconds
    priority: int = 5  # Command priority (1-10, higher is more important)
    
    def is_expired(self) -> bool:
        """Check if the schedule has expired"""
        if self.recurring_until and datetime.now(timezone.utc) > self.recurring_until:
            return True
        if self.max_executions and self.execution_count >= self.max_executions:
            return True
        return False
    
    def should_execute(self) -> bool:
        """Check if the schedule should execute now"""
        if self.status != ScheduleStatus.ACTIVE:
            return False
        if self.is_expired():
            return False
        if self.max_consecutive_failures and self.consecutive_failures >= self.max_consecutive_failures:
            return False
        return True
    
    def increment_execution_count(self, update_last_execution: bool = True) -> None:
        """
        Increment the execution count and optionally update last execution time.
        
        Args:
            update_last_execution: If True, sets last_execution_at to current time.
                                  For RECURRING schedules, this should be False since
                                  last_execution_at is set BEFORE execution to maintain
                                  accurate interval timing.
        """
        self.execution_count += 1
        if update_last_execution:
            self.last_execution_at = datetime.now(timezone.utc)
        self.consecutive_failures = 0  # Reset on successful execution
    
    def record_failure(self, error: str) -> None:
        """Record a failed execution"""
        self.consecutive_failures += 1
        self.last_error = error
        self.last_execution_at = datetime.now(timezone.utc)


class ScheduleExecutionResult(BaseModel):
    """Result of a scheduled command execution"""
    
    schedule_id: str
    execution_id: str
    executed_at: datetime = Field(default_factory=_utc_now)
    success: bool
    result: Optional[Any] = None
    error: Optional[str] = None
    execution_time_ms: Optional[float] = None
    worker_id: Optional[str] = None
    
    # Schedule state after execution
    schedule_status: ScheduleStatus
    next_execution_at: Optional[datetime] = None
    execution_count: int
    consecutive_failures: int
    retryable: bool = Field(
        default=True,
        description=(
            "False when the failure must not be tried again: a one-time schedule ends FAILED instead "
            "of falling due again (its target ran, but its outcome could not be read)"
        ),
    )


class ScheduleFilter(BaseModel):
    """Filter criteria for listing schedules"""
    
    status: Optional[ScheduleStatus] = None
    schedule_type: Optional[ScheduleType] = None
    tenant_id: Optional[str] = None
    project_id: Optional[str] = None  # For multi-project isolation (ADR-0056)
    created_by: Optional[str] = None  # Principal ID who created the schedule
    limit: Optional[int] = 100  # None: every matching schedule
    offset: int = 0
