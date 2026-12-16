"""
Motet - Scheduled Command Manager

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    Comprehensive scheduled command manager for the Motet distributed framework.
    Manages command scheduling lifecycle, persistence, and execution coordination.
    Includes cron and interval recurrence, one-time schedules, worker targeting,
    and schedule management over ``ScheduleStorage`` (the record in
    Postgres, next-due times in Valkey). It runs in platform processes: the
    API and the platform worker.

Dependencies:
    - uuid: Unique identifier generation
    - datetime: Time and date handling for scheduling
    - structlog: Structured logging
    - typing: Type hints and annotations
    - Distributed command system
    - Schedule storage and models

Usage:
    from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
    
    # Create manager
    manager = ScheduledCommandManager()
    
    # Schedule command
    schedule_id = manager.schedule_command(command)
    
    # What is due now (the platform worker's checks)
    ready = manager.get_schedules_ready_for_execution()

Notes:
    - ``schedule_command`` holds every create to the cadence rule (at most
      once a minute: ``motet_sdk.schedule_files.cadence_problem``) and, but
      for a bundle's declared schedules, to the person's and the
      organization's caps (``scheduling.caps``)
    - Supports comprehensive command scheduling lifecycle management
    - Includes cron-based scheduling with expression validation
    - Schedule types are immediate, delayed and recurring (``parse_schedule_type``
      refuses conditional)
    - Includes worker targeting and affinity management
    - Status changes and a run's firing state are separate writes, so a
      pause that lands during a run stands
    - ``record_execution_result``: a failure that is not ``retryable`` ends a
      one-time schedule FAILED instead of making it due again
    - The run whose write ends a schedule FAILED publishes
      ``core.schedule_stopped`` and queues a mail to its owner or the
      organization's admins (``stop_notices.announce_stop``), once
    - ``resume_schedule`` also starts a schedule that ended FAILED again, with
      no failed runs counted: a recurring one at its next time, a one-time one
      now. It counts toward the caps again, so one past a cap is refused
      (``ScheduleCapReached``)
    - Integrates with distributed command system and execution
    - Includes comprehensive schedule monitoring and management
    - ``delete_schedule`` also deletes the Lockbox use records by which
      the schedule's person approved it to use their accounts
      (``lockbox_uses.forget_consumers``) and the runs of it that were
      refused an account (``accounts.forget_refused_runs``); a failure
      there is logged and the delete stands
"""


import uuid
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import structlog

from motet.core.commands.distributed import DistributedCommand, ScheduleType
from .models import ScheduleMetadata, ScheduleFilter, ScheduleStatus, ScheduleExecutionResult
from . import due
from .storage import ScheduleStorage
from . import caps
from motet_sdk.schedule_files import cadence_problem
from .cron_utils import (
    CronExpressionError, get_next_execution_from_cron, timezone_problem, validate_cron_expression,
)

logger = structlog.get_logger(__name__)


class ScheduledCommandManager:
    """Manages command scheduling lifecycle and persistence"""
    
    def __init__(self) -> None:
        self.storage = ScheduleStorage()
    
    def schedule_command(self, command: DistributedCommand, *, made_by: str, counted: bool = True) -> str:
        """Schedule a command for future execution; ``made_by`` is who made it (its owner is the command's
        principal). A recurring schedule fires at most once a minute (``cadence_problem``), and one that
        ``counted`` is refused past the person's or the organization's cap (``caps.check``)."""
        if not (made_by or "").strip():
            raise ValueError("a schedule names who made it")
        try:
            # Generate unique schedule ID
            schedule_id = str(uuid.uuid4())
            
            # Create schedule metadata
            # Convert schedule_type string to enum if needed
            from motet.core.commands.distributed_types import parse_schedule_type
            schedule_type = parse_schedule_type(command.distributed_context.schedule_type)
            
            # Validate cron expression if provided
            cron_expression = command.distributed_context.cron_expression
            if cron_expression and not validate_cron_expression(cron_expression):
                raise ValueError(f"Invalid cron expression: {cron_expression}")
            cadence = cadence_problem(cron_expression or None, command.distributed_context.interval_seconds)
            if cadence:
                raise ValueError(cadence)
            if counted:
                caps.check(str(command.distributed_context.tenant_id or ""),
                           command.distributed_context.principal_id, self.storage)
            tz_name = command.distributed_context.schedule_timezone
            problem = timezone_problem(tz_name)
            if problem:
                raise ValueError(problem)
            
            # Serialize command data to dict to ensure proper JSON serialization
            # command.data is a Pydantic model that may contain datetime objects
            # Use mode='json' to automatically convert datetime objects to ISO strings
            command_data_dict = command.data.model_dump(mode='json') if hasattr(command.data, 'model_dump') else command.data
            
            schedule = ScheduleMetadata(
                schedule_id=schedule_id,
                command_id=command.command_id,
                command_type=command.get_command_type(),
                name=command.distributed_context.schedule_name,
                schedule_type=schedule_type,
                scheduled_at=command.distributed_context.scheduled_at,
                cron_expression=cron_expression,
                timezone=tz_name or None,
                recurring_until=command.distributed_context.recurring_until,
                max_executions=command.distributed_context.max_executions,
                tenant_id=command.distributed_context.tenant_id,
                project_id=command.distributed_context.project_id,
                created_by=command.distributed_context.principal_id,
                made_by=made_by.strip(),
                counted=counted,
                # Worker targeting (ADR-0025 enhancement)
                target_worker_id=command.distributed_context.target_worker_id,
                preferred_worker_ids=command.distributed_context.preferred_worker_ids.copy(),
                worker_affinity=command.distributed_context.worker_affinity,
                avoid_worker_ids=command.distributed_context.avoid_worker_ids.copy() if hasattr(command.distributed_context, 'avoid_worker_ids') else [],
                # Additional scheduling parameters
                interval_seconds=command.distributed_context.interval_seconds,
                max_retries=getattr(command.data, 'max_retries', 3) if hasattr(command.data, 'max_retries') else 3,
                timeout_seconds=getattr(command.data, 'timeout_seconds', 300) if hasattr(command.data, 'timeout_seconds') else 300,
                priority=getattr(command.data, 'priority', 5) if hasattr(command.data, 'priority') else 5,
                metadata={
                    "original_command_data": command_data_dict,  # Now properly serialized as dict
                    "distributed_context": command.distributed_context.model_dump(mode='json', exclude={'user_grant'})  # Serialize datetime objects to ISO strings
                }
            )
            
            # Calculate next execution time
            schedule.next_execution_at = self._calculate_next_execution(schedule)
            
            # Store the schedule
            success = self.storage.store_schedule(schedule)
            if not success:
                raise RuntimeError("Failed to store schedule in Redis")
            
            # Update command context with schedule ID
            command.distributed_context.schedule_id = schedule_id
            
            logger.info("Command scheduled successfully",
                       schedule_id=schedule_id,
                       command_id=command.command_id,
                       schedule_type=schedule.schedule_type,
                       next_execution_at=schedule.next_execution_at,
                       principal_id=schedule.created_by,
                       tenant_id=schedule.tenant_id,
                       project_id=schedule.project_id)
            
            return schedule_id
            
        except Exception as e:
            logger.error("Failed to schedule command",
                        command_id=command.command_id,
                        error=str(e), exc_info=True)
            raise RuntimeError(f"Failed to schedule command: {e}") from e
    
    
    def cancel_schedule(self, schedule_id: str, tenant_id: Optional[str] = None) -> bool:
        """Cancel a schedule: it keeps its row and never fires again."""
        if self.storage.retrieve_schedule(schedule_id, decrypt_sensitive=False, tenant_id=tenant_id) is None:
            logger.warning("schedule_cancel_not_found", schedule_id=schedule_id, tenant_id=tenant_id)
            return False
        cancelled = self.storage.set_status(schedule_id, ScheduleStatus.CANCELLED)
        logger.info("schedule_cancelled", schedule_id=schedule_id, cancelled=cancelled)
        return cancelled

    def delete_schedule(self, schedule_id: str, tenant_id: Optional[str] = None) -> bool:
        """Delete a schedule and its row, and what its person approved it to use."""
        row = self.storage.retrieve_schedule(schedule_id, decrypt_sensitive=False, tenant_id=tenant_id)
        deleted = self.storage.delete_schedule(schedule_id, tenant_id=tenant_id)
        if not deleted:
            logger.warning("schedule_delete_not_found", schedule_id=schedule_id, tenant_id=tenant_id)
            return deleted
        self._forget_approvals(schedule_id, tenant_id or (row.tenant_id if row is not None else None))
        return deleted

    @staticmethod
    def _forget_approvals(schedule_id: str, tenant_id: Optional[str]) -> None:
        """Delete the Lockbox use records that approved a deleted schedule (``schedule:{id}``), and its refused runs.

        A schedule's id is never used again, so a record left behind
        approves nothing; a failure here is logged and the delete stands.
        """
        if not tenant_id:
            return
        from motet.core.security import lockbox_uses

        from .accounts import forget_refused_runs

        try:
            lockbox_uses.forget_consumers(tenant_id, [lockbox_uses.schedule_consumer(schedule_id)])
            forget_refused_runs(tenant_id, schedule_id)
        except Exception as exc:
            logger.warning("schedule_approvals_not_forgotten", schedule_id=schedule_id, tenant_id=tenant_id,
                           error=str(exc), error_type=type(exc).__name__, exc_info=True)

    def suspend_schedule(self, schedule_id: str, tenant_id: Optional[str] = None) -> bool:
        """Pause an active schedule; False when it is missing or not active."""
        if self.storage.retrieve_schedule(schedule_id, decrypt_sensitive=False, tenant_id=tenant_id) is None:
            logger.warning("schedule_suspend_not_found", schedule_id=schedule_id, tenant_id=tenant_id)
            return False
        paused = self.storage.set_status(schedule_id, ScheduleStatus.PAUSED, only_from=(ScheduleStatus.ACTIVE,))
        logger.info("schedule_suspended", schedule_id=schedule_id, suspended=paused)
        return paused

    def resume_schedule(self, schedule_id: str, tenant_id: Optional[str] = None) -> bool:
        """Resume a paused schedule at its next time, or start one that ended failed again; False when it is
        missing, in another state, or past its end.

        A failed schedule starts with ``consecutive_failures`` at 0: a
        recurring one at its next time, a one-time one now (a new due
        time, so a new fire and not the one that failed). It counts toward
        the caps again, so one that would pass a cap is refused
        (``ScheduleCapReached``).
        """
        schedule = self.storage.retrieve_schedule(schedule_id, decrypt_sensitive=False, tenant_id=tenant_id)
        if schedule is None:
            logger.warning("schedule_resume_not_found", schedule_id=schedule_id, tenant_id=tenant_id)
            return False
        if schedule.status == ScheduleStatus.FAILED:
            return self._start_failed_again(schedule)
        resumed = self.storage.set_status(
            schedule_id, ScheduleStatus.ACTIVE, only_from=(ScheduleStatus.PAUSED,),
            next_execution_at=self._calculate_next_execution(schedule),
        )
        logger.info("schedule_resumed", schedule_id=schedule_id, resumed=resumed)
        return resumed

    def _start_failed_again(self, schedule: ScheduleMetadata) -> bool:
        """Make a schedule that ended failed active again; False when it is past its end or no longer failed."""
        from datetime import timezone

        if schedule.is_expired():
            logger.info("schedule_resume_past_its_end", schedule_id=schedule.schedule_id)
            return False
        if schedule.counted:
            caps.check(str(schedule.tenant_id or ""), schedule.created_by, self.storage)
        one_time = schedule.schedule_type in (ScheduleType.DELAYED, ScheduleType.IMMEDIATE)
        next_at = datetime.now(timezone.utc) if one_time else self._calculate_next_execution(schedule)
        resumed = self.storage.start_failed_again(schedule.schedule_id, next_at)
        logger.info("schedule_resumed", schedule_id=schedule.schedule_id, resumed=resumed, was="failed",
                    failed_runs=schedule.consecutive_failures)
        return resumed

    def list_schedules(self, filters: Optional[ScheduleFilter] = None) -> List[ScheduleMetadata]:
        """Schedules matching ``filters``."""
        return self.storage.list_schedules(filters)

    def get_schedule(self, schedule_id: str, tenant_id: Optional[str] = None) -> Optional[ScheduleMetadata]:
        """One schedule (only ``tenant_id``'s, when given), or None."""
        return self.storage.retrieve_schedule(schedule_id, tenant_id=tenant_id)

    def get_schedules_ready_for_execution(self) -> List[ScheduleMetadata]:
        """Schedules due now, read from the due set; a member that should no longer run is taken out of it.

        A disabled tenant's schedules stay due and fire on the first check after it is enabled again.
        """
        from motet.core.tenancy.tenant_status import tenant_disabled

        ready: List[ScheduleMetadata] = []
        for schedule_id in due.due_ids(self.storage.redis, rebuild=self._due_entries):
            schedule = self.storage.retrieve_schedule(schedule_id)
            if schedule is None or not schedule.should_execute():
                self.storage.set_next(schedule_id, None)
                continue
            if tenant_disabled(schedule.tenant_id):
                continue
            ready.append(schedule)
        return ready

    def _due_entries(self) -> Dict[str, Optional[datetime]]:
        """Each active schedule's next time from its last run: the due set rebuilt from the record."""
        filters = ScheduleFilter(status=ScheduleStatus.ACTIVE, limit=None)
        return {s.schedule_id: self._calculate_next_execution(s)
                for s in self.storage.list_schedules(filters, decrypt_sensitive=False) if s.should_execute()}

    def _calculate_next_execution(self, schedule: ScheduleMetadata) -> Optional[datetime]:
        """Calculate the next execution time for a schedule"""
        try:
            from datetime import timezone
            if schedule.schedule_type == ScheduleType.IMMEDIATE:
                return datetime.now(timezone.utc)
            
            elif schedule.schedule_type == ScheduleType.DELAYED:
                return schedule.scheduled_at
            
            elif schedule.schedule_type == ScheduleType.RECURRING:
                if schedule.cron_expression:
                    try:
                        # Use proper cron parsing to calculate next execution
                        base_time = schedule.last_execution_at or datetime.now(timezone.utc)
                        next_execution = get_next_execution_from_cron(schedule.cron_expression, base_time,
                                                                      schedule.timezone)
                        
                        logger.debug("Calculated next execution from cron",
                                   schedule_id=schedule.schedule_id,
                                   cron_expression=schedule.cron_expression,
                                   base_time=base_time.isoformat(),
                                   next_execution=next_execution.isoformat() if next_execution else None)
                        
                        return next_execution
                    except CronExpressionError as e:
                        logger.error("Invalid cron expression in schedule",
                                   schedule_id=schedule.schedule_id,
                                   cron_expression=schedule.cron_expression,
                                   error=str(e))
                        return None
                elif schedule.interval_seconds:
                    # For interval-based recurring schedules
                    if schedule.last_execution_at:
                        # Calculate next execution based on last execution + interval
                        return schedule.last_execution_at + timedelta(seconds=schedule.interval_seconds)
                    else:
                        # First execution - start immediately
                        return datetime.now(timezone.utc)
                return None
            
            return None
            
        except Exception as e:
            logger.error("Failed to calculate next execution time",
                        schedule_id=schedule.schedule_id,
                        error=str(e), exc_info=True)
            return None
    
    def record_execution_result(self, schedule_id: str, result: ScheduleExecutionResult, tenant_id: Optional[str] = None) -> bool:
        """Record a run: the count on success, the failure and its error otherwise, and any end it brings.

        A one-time schedule completes once it has run, and is due again
        after a failure until ``max_consecutive_failures`` marks it failed;
        a failure that is not ``retryable`` marks it failed at once. A
        recurring one's next time was set when it was fired. Ending
        statuses apply only to a schedule that is still active. The run
        that ends it ``failed`` tells people, once (``stop_notices``).
        """
        schedule = self.storage.retrieve_schedule(schedule_id, tenant_id=tenant_id)
        if schedule is None:
            logger.warning("schedule_result_not_found", schedule_id=schedule_id)
            return False
        one_time = schedule.schedule_type in (ScheduleType.DELAYED, ScheduleType.IMMEDIATE)
        ending: Optional[ScheduleStatus] = None
        if result.success:
            schedule.increment_execution_count(update_last_execution=one_time)
            if one_time or schedule.is_expired():
                ending = ScheduleStatus.COMPLETED
        else:
            schedule.record_failure(result.error or "Unknown error")
            if schedule.consecutive_failures >= schedule.max_consecutive_failures or (
                    one_time and not result.retryable):
                ending = ScheduleStatus.FAILED
            elif one_time and schedule.status == ScheduleStatus.ACTIVE:
                self.storage.set_next(schedule_id, self._calculate_next_execution(schedule))
        recorded = self.storage.record_run(schedule, status=ending)
        logger.info("schedule_result_recorded", schedule_id=schedule_id, success=result.success,
                    execution_count=schedule.execution_count, ending=_status_value(ending),
                    recorded=recorded.written, ended=recorded.ended)
        if ending == ScheduleStatus.FAILED and recorded.ended:
            from .stop_notices import announce_stop

            announce_stop(schedule)
        return recorded.written


def _status_value(status: Optional[ScheduleStatus]) -> Optional[str]:
    return status.value if status is not None else None
