"""
Motet - Scheduling System

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    Schedules for the platform: a command run once (immediate, or delayed
    to a time) or on an interval or cron (recurring). The record is Postgres (``catalog.schedules``,
    ``schedule_record``); when each active schedule is next due is the
    Valkey sorted set ``motet:schedules:due`` (``due``). The platform
    worker's periodic checks fire what is due.

Dependencies:
    - schedule_record: the Postgres record
    - due: the next-due set in Valkey
    - storage / manager: rows, status changes and runs
    - cron_utils: cron parsing and next times

Usage:
    from motet.core.orchestration.scheduling import ScheduledCommandManager, ScheduleFilter

    manager = ScheduledCommandManager()
    schedule_id = manager.schedule_command(command)   # a ScheduleCommand's target, with its schedule fields
    page = manager.list_schedules(ScheduleFilter(tenant_id="acme", limit=50))

Notes:
    - Only platform processes (the API and the platform worker) read or
      write schedules; a seat sends the schedule commands to the platform.
"""

from .manager import ScheduledCommandManager
from .models import ScheduleMetadata, ScheduleStatus, ScheduleFilter, ScheduleExecutionResult
from .storage import ScheduleStorage
from .cron_utils import (
    validate_cron_expression,
    get_next_execution_from_cron,
    get_previous_execution_from_cron,
    describe_cron_expression,
    is_time_for_cron_execution,
    timezone_problem,
    CronExpressionError
)

__all__ = [
    "ScheduledCommandManager",
    "ScheduleMetadata", 
    "ScheduleStatus",
    "ScheduleFilter",
    "ScheduleExecutionResult",
    "ScheduleStorage",
    "validate_cron_expression",
    "get_next_execution_from_cron",
    "get_previous_execution_from_cron",
    "describe_cron_expression",
    "is_time_for_cron_execution",
    "timezone_problem",
    "CronExpressionError"
]
