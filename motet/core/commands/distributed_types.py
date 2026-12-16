"""
Motet - Distributed Command Types

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    Shared types for the distributed command system: the command context,
    schedule types and the agentic-loop iteration tag.

Dependencies:
    - pydantic / enum: Model and strategy definitions
    - motet.core.commands.base: CommandContext

Usage:
    from motet.core.commands.distributed_types import (
        ScheduleType, parse_schedule_type, DistributedCommandContext,
        AGENTIC_LOOP_ITERATION_META_KEY, parse_agentic_loop_iteration,
    )
    # Prefer re-export via distributed for existing call sites.

Notes:
    - ScheduleType is part of the public surface. Schedules are immediate,
      delayed or recurring; ``parse_schedule_type`` refuses ``conditional``
      with ``CONDITIONAL_SCHEDULES_REFUSED``.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import Field

from motet.core.commands.base import CommandContext
from motet.core.security.user_grant_token import UserGrantToken


class ScheduleType(str, Enum):
    """Types of scheduling supported"""
    IMMEDIATE = "immediate"           # Execute now (current behavior)
    DELAYED = "delayed"              # Execute at specific datetime
    RECURRING = "recurring"          # Execute on schedule (cron-like)


CONDITIONAL_SCHEDULES_REFUSED = (
    "conditional schedules are not supported: nothing evaluates a condition. Use a recurring schedule "
    "whose command checks the condition and returns early when it does not hold."
)


def parse_schedule_type(value: Any) -> ScheduleType:
    """``value`` (a ScheduleType, or its value in any case) as a ScheduleType; ValueError otherwise.

    ``conditional`` is refused with ``CONDITIONAL_SCHEDULES_REFUSED``. Every
    place a schedule is created parses its type here.
    """
    if isinstance(value, ScheduleType):
        return value
    text = str(getattr(value, "value", value) or "").strip().lower()
    if text == "conditional":
        raise ValueError(CONDITIONAL_SCHEDULES_REFUSED)
    try:
        return ScheduleType(text)
    except ValueError:
        raise ValueError(
            f"invalid schedule_type {value!r}: use one of {', '.join(t.value for t in ScheduleType)}"
        ) from None


class DistributedCommandContext(CommandContext):
    """Enhanced context for distributed command execution"""
    
    # Distribution settings
    timeout_seconds: int = 60
    
    # Routing and priority
    preferred_worker_ids: List[str] = Field(default_factory=list)
    priority: int = 5  # EventPriority.NORMAL
    preferred_pool_type: Optional[str] = None  # ADR-0033: "high_concurrency", "process", or None

    # Continuation (journaled re-entry). resumable commands may suspend at
    # suspend=True composition calls; resume_epoch > 0 marks a resume slice;
    # continuation_parent_id tags a child whose completion decrements the
    # suspended parent's barrier.
    resumable: bool = False
    resume_epoch: int = 0
    continuation_parent_id: Optional[str] = None
    target_worker_id: Optional[str] = None  # Force execution on specific worker
    worker_affinity: Optional[str] = None  # Affinity key for consistent worker selection
    avoid_worker_ids: List[str] = Field(default_factory=list)  # Workers to avoid
    
    # Retry and resilience
    max_retries: int = 3
    
    # Tracing and observability
    trace_id: Optional[str] = None
    parent_command_id: Optional[str] = None  # Automatically injected by invoker
    parent_worker_id: Optional[str] = None   # Worker that executed the parent (injected when invoking from a worker)
    # ADR-0131 amendment: opt-in cancel scopes checked upward (task_id, root
    # command_id, workflow_run_id). Not full ancestry — nested leaves inherit.
    cancel_scopes: List[str] = Field(default_factory=list)
    own_cancel_scope: Optional[str] = None
    
    # Security and isolation
    tenant_isolation_required: bool = True
    worker_security_level: str = "standard"  # standard, high, isolated
    
    # Result handling
    
    # Redis storage control
    
    # The signed statement of which user this work is for (ADR-0158). It is
    # carried in the encrypted command payload, never the transport envelope,
    # and is excluded from every dump and repr.
    user_grant: Optional[UserGrantToken] = Field(default=None, exclude=True, repr=False)

    # Vault integration for secure credential access
    vault_enabled: bool = True  # Enable vault integration for credential access
    vault_client: Optional[Any] = None  # Vault client instance (lazy-loaded)
    
    # Scheduling configuration (ADR-0025)
    schedule_type: ScheduleType = ScheduleType.IMMEDIATE
    schedule_name: Optional[str] = None              # Optional human-readable name for the schedule
    scheduled_at: Optional[datetime] = None          # For DELAYED execution
    cron_expression: Optional[str] = None            # For RECURRING execution
    schedule_timezone: Optional[str] = None          # The IANA zone cron_expression is read in (UTC when None)
    interval_seconds: Optional[int] = None           # For RECURRING execution (alternative to cron)
    recurring_until: Optional[datetime] = None       # End date for recurring
    
    # Schedule metadata
    schedule_id: Optional[str] = None                # Unique schedule identifier
    original_command_id: Optional[str] = None        # Link to original command
    execution_count: int = 0                         # Track recurring executions
    max_executions: Optional[int] = None             # Limit for recurring


# Stamped on child commands of the in-process agentic loop (ADR-0132) so task
# flow can group model/tool/workflow work by round without a command per iteration.
AGENTIC_LOOP_ITERATION_META_KEY = "agentic_loop_iteration"


def parse_agentic_loop_iteration(value: Any) -> Optional[int]:
    """Return a 1-based iteration number, or None if missing/invalid."""
    if value is None or isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n >= 1 else None


def agentic_loop_iteration_metadata_fields(metadata: Any) -> Dict[str, int]:
    """Kwargs to merge into cmd:meta when the parent stamped a loop round."""
    if not isinstance(metadata, dict):
        return {}
    n = parse_agentic_loop_iteration(metadata.get(AGENTIC_LOOP_ITERATION_META_KEY))
    if n is None:
        return {}
    return {AGENTIC_LOOP_ITERATION_META_KEY: n}


__all__ = [
    "CONDITIONAL_SCHEDULES_REFUSED",
    "ScheduleType",
    "parse_schedule_type",
    "DistributedCommandContext",
    "AGENTIC_LOOP_ITERATION_META_KEY",
    "parse_agentic_loop_iteration",
    "agentic_loop_iteration_metadata_fields",
]
