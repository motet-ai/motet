"""
Motet - Distributed Scheduling Commands

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    Distributed scheduling command system for the Motet distributed framework.
    Provides unified distributed commands for scheduling other distributed commands
    for future execution. Includes cron-based scheduling, worker targeting,
    and comprehensive schedule management with proper command registration.

Dependencies:
    - datetime: Time and date handling for scheduling
    - time: Timestamp management
    - typing: Type hints and annotations
    - Distributed command system
    - Scheduled command manager
    - motet.core.bundles.installed_commands / hosted_proxies: a bundle
      target's descriptor from the tenant's install, and the proxy built from it
    - motet.core.commands.api_exposure: which core commands a schedule may run
    - jsonschema: a bundle target's data against its descriptor's schema

Usage:
    from motet.core.commands.builtin.schedule import ScheduleCommand
    from motet.core.commands.command_data_classes import ScheduleData
    from motet.core.workers import global_invoker

    # Run an agent turn every morning at 09:00
    command = ScheduleCommand(
        task_id="schedule_123",
        data=ScheduleData(
            target_command_type="core.agent_turn",
            target_command_data={"messages": [{"role": "user", "content": "Daily summary"}]},
            schedule_type="recurring",
            cron_expression="0 9 * * *",
        ),
    )
    result = global_invoker.execute_command(command)

Notes:
    - The command answers a ``BaseCommandResponse``: ``data`` carries
      ``schedule_id``, ``target_command_type``, ``schedule_type`` and
      ``message`` (and ``execution`` for an immediate schedule), so
      ``motet.do`` and ``motet.schedules.create`` return that dict; a failure
      is an error envelope, which they raise as ``CommandExecutionError``
    - ``schedule_context`` goes on the run's metadata without Motet's turn
      stamps (``strip_turn_stamps``): roles, approvals, the handoff chain,
      the tool filter, the memory policy, the transcript primary. A surface
      stays; the turn checks it.
    - A schedule stores no roles: ``principal_roles`` and ``role`` in
      ``schedule_context`` are dropped, and each fire carries the roles its
      owner holds then, read from the identity provider
      (``scheduling.owner_roles``)
    - The schedule's owner (``created_by``) is the principal it runs as; its
      maker (``made_by``, ``schedule_maker``) is who asked for it, which only
      the API sets apart from the owner: a platform admin's schedule for
      another person, whose fires get none of that person's Lockbox entries
    - Runs on the platform worker (it holds the schedule record): the
      command pins itself there, and a tenant seat's request is accepted
      for the seat's own tenant only (``require_platform_or_seat_of``)
    - The target is resolved for the schedule's tenant
      (``resolve_schedule_target``): a bare name is a core command, a
      ``core.`` name must be a member command (``schedule_target_refusal``:
      the platform worker sends the target with no gateway stamp, so a
      platform or runtime command would run as if the platform had asked)
      and comes from the registry, and a ``<bundle>.<command>``
      must be a command of the version the tenant's install of the bundle
      runs, its data checked against the command's JSON Schema when the
      catalog holds one, and is stored as a proxy the fire rebuilds;
      anything else raises ``ScheduleTargetError`` naming it
    - Immediate schedules dispatch the target fire-and-forget (issue #129):
      the create call returns the schedule_id promptly instead of blocking on
      target completion (long targets such as core.workflow_execution)
    - An immediate target with no worker because its tenant or hosted bundle
      seat is parked is handed to its fire (``imf.commands.schedule``,
      enqueued at once with ``enqueue_one_time_fire``), whose dispatch wakes
      the seat and routes again; the create call never waits on the wake.
      A routing failure no wake can serve still fails the call
    - Includes cron-based scheduling with flexible time expressions
    - Provides worker targeting and affinity management
    - Supports command registration and type validation
    - Includes comprehensive schedule management and monitoring
    - The platform component: every create routes to the platform role
    - Supports schedule persistence and execution coordination
"""


from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple, Type
from datetime import datetime, timedelta, timezone

import structlog

from motet.core.commands.distributed import DistributedCommand

from motet import motet
from motet.core.commands.command_data_classes import ScheduleChangeData, ScheduleData, ScheduleListData
from motet.core.workers.observers import EventPriority
from motet.core.distributed.tenant_keys import is_platform_tenant_id, normalize_tenant_id
from motet.core.orchestration.turn.turn_context import strip_turn_stamps

logger = structlog.get_logger(__name__)

#: Context keys a schedule never stores: a run's roles are read when it fires.
_ROLE_KEYS = ("principal_roles", "role")


def resolve_delayed_scheduled_at(
    scheduled_at: Optional[datetime],
    delay_seconds: Optional[int],
    *,
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    """Resolve absolute ``scheduled_at`` for delayed schedules.

    ``scheduled_at`` wins when already provided. Otherwise ``delay_seconds`` is
    applied relative to ``now`` (UTC). Raises ValueError for non-positive delays.
    """
    if scheduled_at is not None:
        return scheduled_at
    if delay_seconds is None:
        return None
    if delay_seconds <= 0:
        raise ValueError("delay_seconds must be a positive integer for delayed schedules")
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current + timedelta(seconds=int(delay_seconds))


class ScheduleTargetError(ValueError):
    """A schedule's target is not a command the schedule's tenant can run, or its data does not fit it."""


def resolve_schedule_target(
    target_command_type: str, target_command_data: Dict[str, Any], tenant_id: str,
) -> Tuple[str, type, Any]:
    """The target's command type, command class and data, for a schedule of ``tenant_id``.

    - A bare name (no dot) is a core command: ``agent_turn`` is ``core.agent_turn``.
    - A ``core.`` name must be a command any member may run
      (``api_exposure.schedule_target_refusal``), and is looked up in this
      process's command registry.
    - A ``<namespace>.<command>`` name must be a command of the version the
      tenant runs of the installed bundle that serves it
      (``bundle_names``, ``installed_commands``), whether or not this
      process holds the bundle. Its data is checked against the
      command's JSON Schema from the bundle's describe, and the target is a
      proxy built from the descriptor, which the
      router sends to the worker that runs the bundle and the scheduler
      rebuilds the same way when the schedule fires.

    Raises ``ScheduleTargetError`` naming the target otherwise; a name is
    never rewritten into another.
    """
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.core.commands.distributed import DistributedCommand

    name = str(target_command_type or "").strip()
    if not name:
        raise ScheduleTargetError("A schedule needs a target_command_type")
    if "." not in name:
        name = f"core.{name}"
    bundle, _, command = name.partition(".")
    if bundle == "core":
        DistributedCommand._ensure_commands_registered()
        registration = command_type_registry.get(name)
        if registration is None:
            raise ScheduleTargetError(f"Unknown core command: {name}")
        # The platform worker sends the target with no gateway stamp: only what any member may run.
        from motet.core.commands.api_exposure import schedule_target_refusal

        refused = schedule_target_refusal(name)
        if refused:
            raise ScheduleTargetError(refused)
        from motet.core.commands.command_data_classes import create_command_data

        return name, registration.implementation, create_command_data(name, **target_command_data)

    from motet.core.bundles.installed_commands import command_descriptor_from_catalog, installed_bundle_catalog
    from motet.core.bundles.bundle_names import serving_bundle

    if not command or "." in command:
        raise ScheduleTargetError(f"Unknown command: {name} (a schedule targets core.<command> or <namespace>.<command>)")
    serving = serving_bundle(name, tenant_id=tenant_id)
    catalog = installed_bundle_catalog(None, tenant_id, serving) if serving else None
    if catalog is None:
        raise ScheduleTargetError(f"Cannot schedule {name}: no bundle tenant {tenant_id!r} installed serves it")
    desc = command_descriptor_from_catalog(catalog, name)
    if desc is None:
        raise ScheduleTargetError(
            f"Cannot schedule {name}: bundle {serving!r} has no command {command!r} "
            f"in the version tenant {tenant_id!r} runs"
        )
    _check_descriptor_data(name, desc.get("schema") or {}, target_command_data)
    from motet.core.bundles.hosted_proxies import proxy_command_class

    command_class = proxy_command_class(desc)
    return name, command_class, command_class._get_data_class()(**target_command_data)


def _check_descriptor_data(command_type: str, schema: Dict[str, Any], data: Dict[str, Any]) -> None:
    """Raise ``ScheduleTargetError`` when ``data`` (as JSON) does not fit the descriptor's schema."""
    if not schema:
        return
    from jsonschema import Draft202012Validator
    from pydantic_core import to_jsonable_python

    errors = sorted(
        Draft202012Validator(schema).iter_errors(to_jsonable_python(data)), key=lambda e: list(e.absolute_path),
    )
    if errors:
        detail = "; ".join(
            f"{'.'.join(str(p) for p in e.absolute_path) or '(data)'}: {e.message}" for e in errors[:5]
        )
        raise ScheduleTargetError(f"target_command_data does not fit {command_type}: {detail}")


class ScheduleCommand(DistributedCommand):
    """Schedule a Motet command for later or recurring execution: once now, once after a delay, or on a cron or interval recurrence; list and manage schedules."""

    #: Whether the schedule counts toward the person's and the organization's caps. Only the platform's own
    #: reconcile of a bundle's declared schedules, which runs this command in-process, sets it False; nothing a
    #: request carries does.
    counts_toward_caps: bool = True
    
    def __init__(self, task_id: str, data: Any, **distributed_kwargs):
        super().__init__(task_id, data, **distributed_kwargs)
    
    def _get_default_timeout(self) -> int:
        return 30  # Schedule operations should be fast
    
    def _get_default_priority(self) -> int:
        return EventPriority.NORMAL
    
    def _setup_command_specifics(self):
        """Set up command-specific configuration"""
        # The platform worker holds the schedule record: ``core.schedule`` is
        # the platform component, so every create routes to the platform role.
        # Set schedule type from data (needed for proper scheduling)
        if hasattr(self.data, 'schedule_type') and self.data.schedule_type:
            from motet.core.commands.distributed_types import parse_schedule_type
            self.distributed_context.schedule_type = parse_schedule_type(self.data.schedule_type)
        # Worker targeting on ScheduleData applies to the scheduled target
        # command (applied in _do_execute), not to this ScheduleCommand itself.
    
    def _do_execute(self, worker_context: Dict[str, Any]) -> Dict[str, Any]:
        """Store the schedule; a ``BaseCommandResponse`` whose data names the schedule id."""
        import time

        start_time = time.time()
        try:
            # The platform, or a tenant's seat scheduling for its own tenant.
            from types import SimpleNamespace

            from motet.core.tenancy.caller import require_platform_or_seat_of

            tenant_id = normalize_tenant_id(self.distributed_context.tenant_id)
            if is_platform_tenant_id(tenant_id):
                # A schedule runs its target as its tenant, and ``platform`` runs no agent or tool work.
                raise PermissionError("core.schedule: a schedule belongs to an organization, not to 'platform'")
            require_platform_or_seat_of(SimpleNamespace(tenant_id=tenant_id), "core.schedule", tenant_id)

            from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
            from uuid import uuid4

            schedule_context = self.data.schedule_context or {}
            target_command_type, command_class, target_command_data = resolve_schedule_target(
                self.data.target_command_type, dict(self.data.target_command_data or {}), tenant_id,
            )

            # Create the target command using the specific command class
            target_command = command_class(
                task_id=str(uuid4()),
                data=target_command_data,
                conversation_id=self.distributed_context.conversation_id,
                tenant_id=self.distributed_context.tenant_id,
                principal_id=self.distributed_context.principal_id,
                # The schedule runs in the project its request names.
                project_id=self.distributed_context.project_id,
                trace_id=self.distributed_context.trace_id,
                timeout_seconds=self.data.timeout_seconds,
                priority=self.data.priority,
                max_retries=self.data.max_retries,
                # Worker targeting
                target_worker_id=self.data.target_worker_id,
                preferred_worker_ids=self.data.preferred_worker_ids,
                worker_affinity=self.data.worker_affinity,
                avoid_worker_ids=self.data.avoid_worker_ids
            )

            # Write schedule_context into envelope metadata so scheduled runs retain
            # agent_id, surface_id, model_*, enable_thinking, etc. Roles are never
            # stored: each fire carries the roles its owner holds then.
            target_meta = {k: v for k, v in (target_command.distributed_context.metadata or {}).items()
                           if k not in _ROLE_KEYS}
            # Never roles or another of Motet's turn stamps; the surface stays (the turn checks it).
            target_meta.update(strip_turn_stamps(schedule_context, source="schedule", keep=("surface_id",)))
            # The bundle whose code created it (stamped by the runtime): only that bundle manages it.
            target_meta.pop("created_by_bundle", None)
            if self.data.owner_bundle:
                target_meta["created_by_bundle"] = self.data.owner_bundle
            target_command.distributed_context.metadata = target_meta
            
            # Set scheduling parameters on the target command context
            target_command.distributed_context.schedule_type = self.data.schedule_type
            # Use name from ScheduleData if available, otherwise fall back to context
            schedule_name = self.data.name if self.data.name else self.distributed_context.schedule_name
            target_command.distributed_context.schedule_name = schedule_name
            delay_seconds = getattr(self.data, "delay_seconds", None)
            scheduled_at = resolve_delayed_scheduled_at(
                self.data.scheduled_at,
                delay_seconds,
            )
            if scheduled_at is not None and self.data.scheduled_at is None and delay_seconds is not None:
                logger.info(
                    "schedule_command_resolved_delay_seconds",
                    delay_seconds=delay_seconds,
                    scheduled_at=scheduled_at.isoformat(),
                )
            if scheduled_at:
                target_command.distributed_context.scheduled_at = scheduled_at
            if self.data.cron_expression:
                target_command.distributed_context.cron_expression = self.data.cron_expression
                target_command.distributed_context.schedule_timezone = self.data.timezone
            if self.data.interval_seconds:
                target_command.distributed_context.interval_seconds = self.data.interval_seconds
            if self.data.max_executions:
                target_command.distributed_context.max_executions = self.data.max_executions
            if self.data.recurring_until:
                target_command.distributed_context.recurring_until = self.data.recurring_until
            
            # Schedule the command. Its owner is the principal it runs as; its maker is who asked, which only the
            # API sets apart from the owner (a platform admin making a schedule for another person).
            schedule_manager = ScheduledCommandManager()
            schedule_id = schedule_manager.schedule_command(
                target_command, made_by=schedule_maker(self.distributed_context), counted=self.counts_toward_caps)
            
            # If immediate execution, execute the command right away
            # Check if schedule_type is "immediate" (either enum or string)
            is_immediate = False
            if isinstance(self.data.schedule_type, str):
                is_immediate = self.data.schedule_type.lower() == "immediate"
            else:
                from motet.core.commands.distributed import ScheduleType
                is_immediate = self.data.schedule_type == ScheduleType.IMMEDIATE
            
            execution_info: Optional[Dict[str, Any]] = None
            if is_immediate:
                # Fire-and-forget dispatch (issue #129). The previous behavior
                # executed the target synchronously via
                # global_invoker.execute_command(), blocking this 30s-limited
                # core.schedule task until the target finished — long targets
                # (e.g. core.workflow_execution build cycles) hit
                # TimeLimitExceeded(30,) even though the target succeeded.
                execution_info = self._dispatch_immediate(target_command, schedule_id)

            result: Dict[str, Any] = {
                "schedule_id": schedule_id,
                "target_command_type": target_command_type,
                "schedule_type": getattr(self.data.schedule_type, "value", self.data.schedule_type),
                "message": f"Command scheduled successfully with ID: {schedule_id}"
            }
            if execution_info is not None:
                result["execution"] = execution_info
            return self._create_success_response(
                data=result, execution_time_ms=(time.time() - start_time) * 1000
            )

        except Exception as e:
            logger.error(
                "schedule_command_failed",
                command_id=self.command_id,
                target_command_type=self.data.target_command_type,
                error=str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )
            return self._create_error_response(
                error=e, execution_time_ms=(time.time() - start_time) * 1000
            )

    def _dispatch_immediate(
        self, target_command: DistributedCommand, schedule_id: str
    ) -> Dict[str, Any]:
        """Dispatch an immediate schedule's target fire-and-forget (issue #129).

        Routes the target through the worker router (honoring
        ``target_worker_id`` and ``worker_affinity``), enqueues it
        with its own per-command time limits, and returns dispatch info
        without waiting for completion. The schedule record is then marked
        COMPLETED — matching ``check_delayed_schedules`` semantics — so the
        beat's delayed/immediate check does not dispatch it a second time.

        When no worker is up because the target's tenant or hosted bundle
        seat is parked, the target goes to its fire (``imf.commands.schedule``,
        ``_hand_immediate_to_fire``): the fire's dispatch wakes the seat and
        routes again, on its own platform slot, so neither this 30 s call
        nor any other schedule waits on the wake.

        Raises RuntimeError (failing the schedule call loudly) when no
        eligible worker exists and no wake applies: an immediate schedule
        whose target cannot be enqueued has not done its job.
        """
        from motet.core.workers import global_invoker

        global_invoker.initialize()
        # The router lives on the invoker's primary node (facade delegates).
        node = getattr(global_invoker, "primary_node", None) or global_invoker
        router = getattr(node, "worker_router", None)
        if router is None:
            raise RuntimeError(
                f"Immediate schedule {schedule_id}: worker router unavailable for dispatch"
            )

        routing_decision = router.route_command(
            target_command, target_worker_id=self.data.target_worker_id
        )
        selected_worker = routing_decision.selected_worker
        if not selected_worker or not selected_worker.get("worker_id"):
            reason = str(routing_decision.error or "no suitable workers available")
            if self._target_waits_on_a_parked_seat(target_command, reason):
                return self._hand_immediate_to_fire(target_command, schedule_id, reason)
            raise RuntimeError(
                f"Immediate schedule {schedule_id}: no eligible worker for "
                f"{target_command.get_command_type()} ({reason})"
            )
        worker_id = selected_worker["worker_id"]

        # The target's own time limit (default 300 s), logged with the dispatch.
        timeout = getattr(target_command.distributed_context, "timeout_seconds", None)
        try:
            timeout = int(timeout) if timeout is not None else 300
        except (TypeError, ValueError):
            timeout = 300
        if timeout < 1:
            timeout = 300

        # Hold the same per-schedule lock check_delayed_schedules uses: the
        # record was just stored ACTIVE with next_execution_at=now, so a beat
        # tick in this window would dispatch the target a second time.
        from motet.core.orchestration.scheduling import due

        schedule_lock = due.acquire_schedule_lock(schedule_id)
        if not schedule_lock:
            # The beat's delayed/immediate check claimed the schedule first;
            # it will dispatch and mark it COMPLETED. Do not dispatch twice.
            logger.info(
                "immediate_schedule_claimed_by_scheduler",
                schedule_id=schedule_id,
                command_type=target_command.get_command_type(),
            )
            return {
                "dispatched": True,
                "target_command_id": target_command.command_id,
                "worker_id": None,
                "note": "Target claimed by the scheduler beat tick (dispatching via check_delayed_schedules)",
            }

        try:
            from motet.core.workers.taskiq_app import enqueue_process_command

            from motet.core.distributed.worker_readiness import command_stream_for

            queue_name = command_stream_for(target_command, worker_id)
            transport_task_id = enqueue_process_command(
                target_command.serialize_for_transport(),
                queue_name=queue_name,
            )

            self._mark_immediate_schedule_dispatched(schedule_id)
        finally:
            schedule_lock.release_sync()

        logger.info(
            "immediate_schedule_dispatched",
            schedule_id=schedule_id,
            command_type=target_command.get_command_type(),
            target_command_id=target_command.command_id,
            worker_id=worker_id,
            queue=queue_name,
            transport_task_id=transport_task_id,
            time_limit=timeout,
        )

        return {
            "dispatched": True,
            "target_command_id": target_command.command_id,
            "worker_id": worker_id,
            "queue": queue_name,
            "transport_task_id": transport_task_id,
            "time_limit": timeout,
            "note": "Target dispatched without waiting for completion (fire-and-forget)",
        }

    def _target_waits_on_a_parked_seat(self, target_command: DistributedCommand, reason: str) -> bool:
        """Whether the routing failure is demand for a released seat (the wake's own test, ``should_wake_for``)."""
        from motet.core.workers.tenant_wake import should_wake_for

        return should_wake_for(
            tenant_id=str(getattr(target_command.distributed_context, "tenant_id", "") or ""),
            target_worker_id=self.data.target_worker_id,
            error=reason,
            command_type=str(target_command.get_command_type()),
        )

    def _hand_immediate_to_fire(
        self, target_command: DistributedCommand, schedule_id: str, reason: str
    ) -> Dict[str, Any]:
        """Enqueue the schedule's fire now: its dispatch wakes the parked seat once and routes again.

        The fire runs the target through the invoker's ``execute_command``,
        whose ``_wake_tenant_for`` sends ``core.ensure_tenant_seat`` (or
        ``core.ensure_bundle_seat`` for a hosted bundle's command) and
        routes once more; a target still unroutable after the wake fails
        the fire with ``tenant_waking``, recorded on the schedule. The fire
        holds one control-lane slot through the wake; the ensure itself
        runs on the platform's wake lane.
        """
        from motet.core.orchestration.scheduling import due
        from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
        from motet.core.workers.schedule_tasks import enqueue_one_time_fire, fire_command_id

        claimed = {
            "dispatched": True,
            "target_command_id": target_command.command_id,
            "worker_id": None,
            "note": "Target claimed by the scheduler beat tick (dispatching via check_delayed_schedules)",
        }
        schedule_lock = due.acquire_schedule_lock(schedule_id)
        if not schedule_lock:
            return claimed
        try:
            manager = ScheduledCommandManager()
            schedule = manager.storage.retrieve_schedule(schedule_id)
            if schedule is None or schedule.next_execution_at is None:
                # The delayed check already took it off the due set and fired it.
                return claimed
            due_at = schedule.next_execution_at.isoformat()
            transport_task_id = enqueue_one_time_fire(manager, schedule)
        finally:
            schedule_lock.release_sync()

        target_id = fire_command_id(schedule_id, due_at) or target_command.command_id
        logger.info(
            "immediate_schedule_handed_to_fire_for_wake",
            schedule_id=schedule_id,
            command_type=target_command.get_command_type(),
            tenant_id=target_command.distributed_context.tenant_id,
            target_command_id=target_id,
            transport_task_id=transport_task_id,
            routing_error=reason,
        )
        return {
            "dispatched": True,
            "waking": True,
            "target_command_id": target_id,
            "worker_id": None,
            "transport_task_id": transport_task_id,
            "note": "No seat is up for the target: its fire wakes the seat, then routes the target",
        }

    def _mark_immediate_schedule_dispatched(self, schedule_id: str) -> None:
        """Mark a dispatched immediate schedule COMPLETED (one-shot semantics).

        Without this, the schedule stays ACTIVE with ``next_execution_at``
        already due, and ``check_delayed_schedules`` (beat, every 5s) would
        execute the target a second time.
        """
        from datetime import timezone

        from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
        from motet.core.orchestration.scheduling.models import ScheduleStatus

        manager = ScheduledCommandManager()
        schedule = manager.storage.retrieve_schedule(schedule_id)
        if not schedule:
            logger.warning(
                "immediate_schedule_missing_after_dispatch", schedule_id=schedule_id
            )
            return
        schedule.last_execution_at = datetime.now(timezone.utc)
        schedule.execution_count += 1
        if not manager.storage.record_run(schedule, status=ScheduleStatus.COMPLETED):
            logger.error(
                "immediate_schedule_completion_update_failed", schedule_id=schedule_id
            )

    def get_command_type(self) -> str:
        """Return the command type identifier"""
        return "core.schedule"
    
    @classmethod
    def _get_data_class(cls) -> Type[ScheduleData]:
        """Return the data dataclass for this command"""
        return ScheduleData
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert command to dictionary for serialization"""
        base_dict = super().to_dict()
        base_dict.update({
            "target_command_type": self.data.target_command_type,
            "target_command_data": self.data.target_command_data,
            "name": self.data.name,  # Include name in serialization
            "schedule_type": self.data.schedule_type,
            "scheduled_at": (
                self.data.scheduled_at.isoformat() if self.data.scheduled_at else None
            ),
            "delay_seconds": getattr(self.data, "delay_seconds", None),
            "cron_expression": self.data.cron_expression,
            "timezone": self.data.timezone,
            "interval_seconds": self.data.interval_seconds,
            "timeout_seconds": self.data.timeout_seconds,
            "priority": self.data.priority,
            "max_retries": self.data.max_retries,
            "target_worker_id": self.data.target_worker_id,
            "preferred_worker_ids": self.data.preferred_worker_ids,
            "worker_affinity": self.data.worker_affinity,
            "avoid_worker_ids": self.data.avoid_worker_ids
        })
        return base_dict


def schedule_maker(context: Any) -> str:
    """Who made a schedule: ``made_by`` on the scheduling command's own context metadata (the API names the caller
    there), else the principal it runs as."""
    named = (getattr(context, "metadata", None) or {}).get("made_by")
    return str(named).strip() if isinstance(named, str) and named.strip() else str(
        getattr(context, "principal_id", "") or "").strip()


class ScheduleCommandService:
    """Service for creating schedule commands with the new simplified pattern"""
    
    @staticmethod
    def create_schedule(
        task_id: str,
        target_command_type: str,
        target_command_data: Dict[str, Any],
        schedule_type: str,
        name: Optional[str] = None,
        scheduled_at: Optional[datetime] = None,
        delay_seconds: Optional[int] = None,
        cron_expression: Optional[str] = None,
        interval_seconds: Optional[int] = None,
        max_executions: Optional[int] = None,
        recurring_until: Optional[Any] = None,
        timeout_seconds: int = 300,
        timezone: Optional[str] = None,
        priority: int = 5,
        max_retries: int = 3,
        target_worker_id: Optional[str] = None,
        preferred_worker_ids: Optional[List[str]] = None,
        worker_affinity: Optional[str] = None,
        avoid_worker_ids: Optional[List[str]] = None,
        schedule_context: Optional[Dict[str, Any]] = None,
        **distributed_params
    ) -> ScheduleCommand:
        """Create a schedule command with the new simplified pattern.
        
        schedule_context: Full execution context dict (agent_id, surface_id,
        model_provider, model_name, model_profile_name, enable_thinking, reasoning_effort, etc.)
        Written to the target command's distributed_context.metadata.
        """
        command_data = ScheduleData(
            target_command_type=target_command_type,
            target_command_data=target_command_data,
            name=name,
            schedule_type=schedule_type,
            scheduled_at=scheduled_at,
            delay_seconds=delay_seconds,
            cron_expression=cron_expression,
            interval_seconds=interval_seconds,
            timezone=timezone,
            max_executions=max_executions,
            recurring_until=recurring_until,
            timeout_seconds=timeout_seconds,
            priority=priority,
            max_retries=max_retries,
            target_worker_id=target_worker_id,
            preferred_worker_ids=preferred_worker_ids or [],
            worker_affinity=worker_affinity,
            avoid_worker_ids=avoid_worker_ids or [],
            schedule_context=schedule_context,
        )
        
        return ScheduleCommand(
            task_id=task_id,
            data=command_data,
            schedule_name=name,  # This will be passed to _create_context via **distributed_kwargs
            **distributed_params
        )


def _requester(motet: Any, command: str) -> Optional[str]:
    """The tenant a schedule request is scoped to: None for a platform caller, else the requesting seat's own."""
    from motet.core.tenancy.caller import require_platform_or_seat_of

    tenant = normalize_tenant_id(getattr(motet, "tenant_id", ""))
    stamp = require_platform_or_seat_of(motet, command, tenant)
    from motet.core.tenancy.caller import is_platform_caller

    return None if stamp is None and is_platform_caller(motet) else tenant


@motet.command(
    description=(
        "Suspend, resume, cancel or delete one of the caller's schedules. Runs on the platform worker, "
        "which holds the schedule record."
    ),
    timeout_seconds=30,
)
def schedule_change(data: ScheduleChangeData, motet: Any = None) -> Dict[str, Any]:
    """Change a schedule of the caller's tenant (and motet and principal, when they are named)."""
    from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
    from motet.core.orchestration.scheduling.requests import change_schedule_for

    tenant = _requester(motet, "core.schedule_change")
    manager = ScheduledCommandManager()
    if tenant is None:
        found = manager.get_schedule(data.schedule_id)
        if found is None:
            raise LookupError(f"Schedule not found: {data.schedule_id}")
        tenant = found.tenant_id or ""
    return change_schedule_for(
        manager, schedule_id=data.schedule_id, action=data.action, tenant_id=tenant,
        project_id=getattr(motet, "project_id", None), principal_id=getattr(motet, "principal_id", None),
        owner_bundle=data.owner_bundle,
    )


@motet.command(
    description=(
        "List the caller's schedules (its tenant and project; its own when it names a principal). Runs on the "
        "platform worker, which holds the schedule record."
    ),
    timeout_seconds=30,
)
def schedule_list(data: ScheduleListData, motet: Any = None) -> Dict[str, Any]:
    """The caller's schedules, as ``core.scheduled_commands_list`` shows them."""
    from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
    from motet.core.orchestration.scheduling.requests import list_schedules_for

    tenant = _requester(motet, "core.schedule_list") or (getattr(motet, "tenant_id", "") or "")
    return list_schedules_for(
        ScheduledCommandManager(), tenant_id=tenant, project_id=getattr(motet, "project_id", None),
        principal_id=getattr(motet, "principal_id", None), status=data.status, schedule_type=data.schedule_type,
        limit=data.limit, offset=data.offset, include_metadata=data.include_metadata,
        schedule_id=data.schedule_id, owner_bundle=data.owner_bundle, own=data.own,
    )


__all__ = [
    "schedule_maker",
    "resolve_schedule_target",
    "schedule_change",
    "ScheduleTargetError",
    "schedule_list",
    "ScheduleCommand",
    "ScheduleCommandService",
    "resolve_delayed_scheduled_at",
]

# Register command types with the base class
from motet.core.commands.distributed import DistributedCommand
DistributedCommand.register_command_type(ScheduleCommand)
