"""
Motet - Schedule Tasks

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Worker schedule tasks for the Motet distributed framework.
    Taskiq scheduler ticks (delayed every 5 s, recurring every 2 s,
    cleanup every hour) run on the platform
    role's control stream (``worker.platform``), read by every platform
    member, each of which holds the schedule record's login: a check reads the
    schedules due now from the due set and enqueues
    ``imf.commands.schedule`` for each onto the same stream. A job that must
    not overlap itself takes a job lock (``platform_job``) and skips a
    firing another run holds.

Dependencies:
    - typing: Type hints and annotations
    - Taskiq broker tasks and ``enqueue_named_task``
    - ScheduledCommandManager for schedule metadata and locking
    - job_passes: each periodic pass's report (time, outcome, counts)

Usage:
    from motet.core.workers.schedule_tasks import check_delayed_schedules

Notes:
    - A fire records its run from the target's own envelope
      (``_target_error``): the transport's ``completed`` says only that the
      command was delivered and ended. A target that ended in an error is a
      failed run; a one-time schedule then ends failed, since a fire's
      target is never run twice.
    - A fire's grant marks a bundle's service-principal work (``runas``):
      a schedule its code created that runs as a principal in its namespace
      (``_run_as_bundle``). Nothing else is marked.
    - Job locks (``lock:platform:job:<name>``, ``platform_job``): every
      periodic job but ``imf.audit.ingest`` (safe in parallel) runs one at a
      time; a firing that finds the lock held skips and returns
      ``{"status": "skipped"}``. The lock is released when the run ends; a
      lost platform member's is dropped by the others' sweep, and any other
      crashed run holds it for its TTL.
    - Every pass of every periodic job, the ingest included
      (``reported_job``), is measured and reported (``job_passes``): a line
      when it did work, was skipped by its lock or gap, failed or outlived
      its interval or lock TTL, and a summary per job every 5 minutes.
    - No ``platform_job`` is tenant work, nor is the ingest: a tenant's
      sleeping Valkey answers them ``ASLEEP`` and stays asleep. A schedule's
      fire (``imf.commands.schedule``) is its tenant's work and runs in
      ``tenant_valkey_sleep.waking(tenant)``: it wakes that tenant only.
    - ``imf.audit.ingest`` (every 2 s, platform worker queue) folds tenant
      audit and cost streams into the Postgres record, then brings a
      tenant's budget counters up to the cost record when Valkey lost them
      and, when the tenant's ``{T}:kv:built`` marker is gone, rebuilds its
      live data (its artifact listing from the S3 sidecars, then the change
      log) under a per-tenant lock
      (``lock:platform:kv_rebuild:<tenant>``, held under the member's token
      so a lost member's lock is dropped within seconds), so two members'
      passes never rebuild one tenant at once; ``imf.streams.trim``
      (every 10 min, same queue) drops command stream entries older than
      the retention window where the audit record is ingested.
    - ``imf.schedules.mail_stopped`` (every minute, platform worker queue)
      mails people about their schedules that ended failed, at most once
      every 10 minutes a person, from the platform Valkey's queue
      (``scheduling.stop_notices.mail_due``); it reads no tenant's Valkey.
    - ``imf.artifacts.reindex_lost`` (every minute, platform worker queue)
      reindexes the artifacts a tenant's rebuild queued because their
      chunks were lost with Valkey: a few per tenant a pass, two at a time,
      each as the artifact's owner (``motet.core.rag.reindex_queue``).
    - ``imf.docs.index`` (every minute, platform worker queue) builds the
      documentation's meaning index: it embeds up to 32 sections a pass
      until every section has a vector, then stores the index and copies it
      into each tenant (``motet.core.developer_docs.vector_index``). Once
      the index is this release's documentation it reads one key a pass.
    - ``imf.catalog.project`` (every 15 s, platform worker queue) first
      maps a Valkey for each tenant the record knows that has none
      (``tenant_valkeys.provision_missing``) and rebuilds the asleep set
      from the Valkey seats' records
      (``tenant_valkey_sleep.reconcile_asleep_hint``), then rebuilds
      the Valkey projections of the catalog record (tenant compute domains
      and the tenant index, the bundle registries, budget limits, provider
      and memory policies) when
      Valkey lost them or
      holds them behind the record; between full passes (every 2 min) it is
      one GET per family.
    - ``imf.memory.summaries`` (every 5 min, platform worker queue)
      summarizes conversations an hour past quiet that no turn of their
      person picked up, a few per tenant, as each owner
      (``motet.core.memory.summaries``).
    - ``imf.seat_logs.retention`` (every 6 h, platform worker queue)
      deletes seat log day prefixes in S3 older than each tenant's seat log
      retention, and the operator channel's (``motet.core.observability.seat_logs``).
    - ``imf.mcp.drafts.sweep`` (hourly, platform worker queue) deletes
      tenants' MCP server drafts older than ``MOTET_MCP_DRAFT_MAX_AGE_HOURS``
      that no install names (``tenant_server_admin.sweep_drafts``).
    - ``imf.seats.bundle_disks`` (hourly, platform worker queue) writes
      every bundle disk a package version or a pinned image stack names to
      the runtime bucket (``retention/bundle-disks.json``), which the bake
      publisher's bucket retention reads before it removes a disk
      (``motet.core.bundles.disk_retention``). It reads the bundle record
      and wakes no tenant.
    - ``imf.bundles.registry_images`` (daily, platform worker queue) removes
      the images in the stack's build registry that nothing has named for a
      week, and frees their layers (``motet.core.bundles.registry_images``).
      It reads the bundle record and wakes no tenant.
    - ``imf.bundles.reaudit`` (every ``MOTET_BUNDLE_REAUDIT_HOURS``, default
      24, platform worker queue) audits every publisher's pinned hosted
      bundle images against OSV and records the findings on the image
      index entries (``motet.core.bundles.reaudit``). It reads each
      publisher from the bundle record and wakes no sleeping tenant. It
      keeps a minimum gap (its interval less 5 minutes) since its last
      run: the scheduler's start at a deploy does not run it again early
      (``platform_job(min_gap_seconds=...)``).
    - ``imf.seats.observe`` (every ``MOTET_SEAT_OBSERVE_SECONDS``, default
      3 s, platform worker queue) records what each seat host runs, so
      the roster publisher leaves out a seat that died within seconds and a
      waiting caller pulls back a command sent to one; ``imf.seats.reconcile``
      (every 2 min) retires its record and roster row; ``imf.seats.roll``
      (every 15 s) replaces running seats a host reports on an older build
      than its own (``motet.core.distributed.seats.roll``).
    - ``imf.seats.keep_awake_renew`` (every 30 s, platform worker queue,
      job lock) renews the sign-ins kept-awake workspaces hold, about
      240 s before each expires: an in-process read through the Lockbox
      and a push over the workspace's running link
      (``motet.core.distributed.seats.keep_awake_renewal``). It reads a
      sleeping tenant's next renewal time from the seat registry and wakes
      that tenant's Valkey only for a renewal that is due, putting it back
      to sleep after (cause ``keep_awake_renewal``).
    - ``imf.tenant_valkeys.answer`` (every 30 s, platform worker queue)
      asks each running tenant Valkey for an answer and restarts one that
      is silent on two passes in a row
      (``tenant_valkeys.check_tenant_valkeys_answer``).
    - ``imf.tenant_valkeys.check`` (every 5 min, platform worker queue)
      steps each tenant Valkey up a class
      before it fills (``motet.core.distributed.tenant_valkeys``).
    - ``imf.tenant_valkeys.migrate_asleep`` (every minute, platform worker
      queue, job lock) catches up to K tenants whose Valkey slept through
      a stored-data migration run: each wakes, runs what it missed and goes
      back to sleep at once (``motet.core.data_migrations.catch_up``). It is
      the tenants' own upkeep, so each tenant's catch-up runs in
      ``waking(tenant)``; a pass with sleep off does nothing.
    - A recurring schedule's fire holds its run lock
      (``due.acquire_run_lock``) while its target runs; a fire that finds
      it held is skipped (``last_run_still_running``), counted as neither a
      run nor a failure, so a schedule's runs never overlap
    - A fire runs with the roles its owner holds now, read from the
      identity provider (``scheduling.owner_roles``), never roles stored
      with the schedule; while they cannot be read the fire is not run and
      the schedule is due again in ``ROLES_RETRY_SECONDS`` (no failure is
      counted), and an owner who is no enabled member is refused
      (``not_a_member``)
    - A fire mints a fresh user grant for the schedule's owner
      (``user_grant_dispatch.mint_for``) when grants are on; a stored
      schedule never holds one. A schedule whose maker (``made_by``) is not
      its owner puts the maker in the grant (``maker``), which refuses the
      run the owner's Lockbox entries; such a fire does not run without
      that grant, and a schedule that names no maker does not fire.
    - A fire is a root command: it drops the parent and the cancel scopes
      its schedule was stored with (``_STORED_LINEAGE``), so its own id is a
      cancel scope and its grant holds on the commands it dispatches.
    - A fire's command also carries ``schedule:<schedule_id>:<digest>``
      among its cancel scopes (``task_control.carry_schedule_fire``), which
      every command it dispatches inherits: the mark that a schedule, not
      a person's own turn, started the work, with the digest of what the
      fire runs (``scheduling.models.target_digest``).
    - A recurring fire records its start on the schedule and its next time
      in the due set before it is enqueued; a one-time fire leaves the due
      set until its result: counted and completed, or due again after a
      failure. A run is counted once, by ``record_execution_result``.
    - A fire whose core target is not a member command does not run it
      (``open_to.schedule_target_refusal``, the rule the create holds
      to): recorded failed with ``target_not_schedulable``, not retried.
    - A fire runs its target through the invoker's ``execute_command``,
      which wakes a parked tenant or hosted bundle seat once and routes
      again; the wake holds that fire's control-lane slot, never a check's.
      A fire that fails on dispatch records the error with its code
      (``... [tenant_waking]``). ``enqueue_one_time_fire`` is the one-time
      fire's enqueue, shared by the delayed check and ``core.schedule``'s
      immediate dispatch of a target whose seat is parked.
    - Before a fire runs its target it reads the target's stored outcome
      (one command id per due time): a stored outcome records that run and
      the target never runs twice. An outcome that is stored but does not
      decrypt (``RecordUnreadable``) means the target ran: the fire is
      recorded failed (``record_unreadable`` and the reason), not retried, so
      a one-time schedule ends FAILED. An outage on that read records a
      retryable failure and does not run the target either.
    - ``imf.events.match`` (every 2 s, platform worker queue, job lock)
      matches tenants' event streams to their bundles' event handlers,
      settles finished deliveries and sends new ones as
      ``core.event_handler_invoke`` without waiting
      (``motet.core.event_handlers.delivery``).
    - A fire of a bundle command the consuming worker does not hold (a
      tenant's bundle on the platform worker) is built from the tenant's
      discovery catalog as a proxy and routed like any call to that bundle;
      a name the catalog does not list fails the fire.
"""


import functools
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence

import structlog

from .job_passes import job_pass, reported_job
from .taskiq_app import broker, current_transport_task_id, enqueue_named_task
from motet.core.commands.distributed import DistributedCommand
from motet.core.commands.public_errors import PublicErrorCode, envelope_error
from motet.core.security.record_errors import RecordUnreadable, describe
from ..orchestration.scheduling import ScheduledCommandManager, ScheduleExecutionResult, ScheduleStatus
from ..utils.env import env_float

logger = structlog.get_logger(__name__)


def _lifecycle_queue() -> str:
    """The platform role's control stream: the tasks that need its database logins run on a platform member."""
    from motet.core.workers.platform_lanes import CONTROL_LANE, lane_stream
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    return lane_stream(PLATFORM_TARGET, CONTROL_LANE)


# When a job with a minimum gap last started a run that finished (epoch seconds), per job.
JOB_LAST_RUN_PREFIX = "motet:platform_job:last_run:"


def _job_too_soon(name: str, min_gap_seconds: float, now: float) -> str:
    """Why a run of ``name`` now is too soon after its last one ("" when it is due); fails closed when unread."""
    from ..distributed.redis_manager import get_sync_redis_client

    try:
        raw = get_sync_redis_client("platform_jobs").get(f"{JOB_LAST_RUN_PREFIX}{name}")
    except Exception as exc:
        logger.warning("platform_job_last_run_unreadable", job=name, error=str(exc))
        return f"its last run could not be read: {exc}"
    if raw is None:
        return ""
    try:
        since = now - float(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
    except ValueError:
        return ""
    return f"it ran {since:.0f} s ago (minimum gap {min_gap_seconds:.0f} s)" if since < min_gap_seconds else ""


def _record_job_run(name: str, started: float) -> None:
    from ..distributed.redis_manager import get_sync_redis_client

    try:
        get_sync_redis_client("platform_jobs").set(f"{JOB_LAST_RUN_PREFIX}{name}", f"{started:.3f}")
    except Exception as exc:
        logger.warning("platform_job_last_run_unrecorded", job=name, error=str(exc))


def platform_job(name: str, ttl_seconds: int, *, min_gap_seconds: float = 0.0, saw: Sequence[str] = (),
                 deferred: Sequence[str] = ()
                 ) -> Callable[[Callable[..., Dict[str, Any]]], Callable[..., Dict[str, Any]]]:
    """Run a periodic job one at a time: take ``lock:platform:job:<name>`` or skip the firing.

    Overlap comes from a run longer than the job's interval, a second
    scheduler, or two platform members reading the role's stream. The lock
    TTL outlives the interval; the run releases it when it ends. It carries
    the platform member's token, so when the member is lost the others drop
    it within seconds (``platform_member.sweep``).

    A job is not tenant work: a tenant whose own Valkey sleeps answers it
    ``ASLEEP`` and is not woken by it, so a job that reads every tenant on a
    schedule keeps no tenant awake. A job that does one tenant's work names
    that tenant around it (``tenant_valkey_sleep.waking(tenant)``).

    ``min_gap_seconds`` skips a firing that comes sooner than that after the
    start of the job's last run that finished: the scheduler fires every
    interval job once when it starts, so without it each deploy (a
    scheduler restart) runs a daily job again (the bundle reaudit's OSV
    pass over every publisher's images). A last run that cannot
    be read skips the firing (fails closed). A firing skipped this way
    waits for the scheduler's next one, so the longest time between runs
    is under twice the interval.

    Every pass is measured and reported (``job_passes.job_pass``): its time,
    how it ended and the counts the job returned, with a warning when it
    outlives the job's interval (read from the task's ``schedule`` label)
    and an error when it outlives ``ttl_seconds``. ``saw`` and ``deferred``
    name the result's counts of items only looked at and of items left for
    a later pass.
    """

    def wrap(fn: Callable[..., Dict[str, Any]]) -> Callable[..., Dict[str, Any]]:
        @functools.wraps(fn)
        def run(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            from ..distributed.redis_manager import acquire_distributed_lock_sync
            from .platform_member import JOB_LOCK_PREFIX, member_lock_holder

            with job_pass(name, lock_ttl_seconds=ttl_seconds, saw=saw, deferred=deferred) as current:
                lock = acquire_distributed_lock_sync(
                    client_id="platform_jobs", lock_key=f"{JOB_LOCK_PREFIX}{name}", lock_value=member_lock_holder(),
                    ttl_seconds=ttl_seconds,
                )
                if lock is None:
                    return current.skipped("another run holds the job lock")
                try:
                    started = time.time()
                    if min_gap_seconds:
                        too_soon = _job_too_soon(name, min_gap_seconds, started)
                        if too_soon:
                            return current.skipped(too_soon)
                    result = current.ran(fn(*args, **kwargs))
                    if min_gap_seconds:
                        _record_job_run(name, started)
                    return result
                finally:
                    try:
                        lock.release_sync()
                    except Exception as exc:
                        logger.warning("platform_job_lock_release_failed", job=name, error=str(exc))

        run.min_gap_seconds = min_gap_seconds  # type: ignore[attr-defined]
        run.report_job_name = name  # type: ignore[attr-defined]
        run.lock_ttl_seconds = ttl_seconds  # type: ignore[attr-defined]
        run.report_counts = (tuple(saw), tuple(deferred))  # type: ignore[attr-defined]
        return run

    return wrap


def _run_as_bundle(schedule: Any, principal: str) -> str:
    """The bundle whose service-principal work a fire is, or "": the schedule was created by that bundle's code
    (``created_by_bundle``, stamped by the runtime) and runs as a principal in that bundle's namespace (its
    ``run_as``, or a declared schedule's). The fire's grant carries it (``runas``). Read from the installed version;
    anything that cannot be read marks nothing."""
    from motet.core.orchestration.scheduling.requests import schedule_owner_bundle

    try:
        owner = schedule_owner_bundle(schedule)
        if not owner or not principal:
            return ""
        from motet.core.bundles.run_as import in_namespace, installed_run_as

        declared = installed_run_as(str(getattr(schedule, "tenant_id", "") or "")).get(owner)
        return owner if declared is not None and in_namespace(declared.namespace, principal) else ""
    except Exception as exc:
        logger.warning("schedule_run_as_mark_unread", schedule_id=getattr(schedule, "schedule_id", ""),
                       error=str(exc), error_type=type(exc).__name__)
        return ""


def _resolve_scheduled_identity(
    schedule_created_by: Optional[str],
    distributed_context: Optional[Dict[str, Any]],
) -> Optional[str]:
    """
    Resolve principal identity for scheduled execution.

    Scheduled runs execute as the principal that created the schedule.
    We treat schedule metadata (`created_by`) as authoritative and require it.
    """
    created_by = (schedule_created_by or "").strip()
    if created_by:
        return created_by
    raise ValueError("Schedule is missing created_by principal_id")



def _deserialize_scheduled(command_data_json: str, command_type: str, tenant_id: str) -> DistributedCommand:
    """The scheduled command from its transport JSON (``{"envelope", "payload"}``).

    A bundle command this process does not hold is built as a proxy from the
    tenant's install of the bundle (``installed_command_proxy``); the router
    sends it to the worker that runs the bundle. Any other name goes through
    the registry.
    """
    from motet.core.commands.command_type_registry import command_type_registry

    DistributedCommand._ensure_commands_registered()
    if command_type_registry.get(command_type) is None:
        from motet.core.bundles.installed_commands import installed_command_proxy

        proxy = installed_command_proxy(tenant_id, command_type)
        if proxy is not None:
            logger.info("scheduled_bundle_command_proxied", command_type=command_type, tenant_id=tenant_id)
            command: DistributedCommand = getattr(proxy, "_deserialize_from_data")(json.loads(command_data_json))
            return command
    return DistributedCommand.deserialize_from_transport(command_data_json)

# What a stored schedule's context says of the command that stored it, never of a fire.
_STORED_LINEAGE = ("parent_command_id", "parent_worker_id", "cancel_scopes", "own_cancel_scope")
#: How long a fire whose owner's roles could not be read waits before it is tried again.
ROLES_RETRY_SECONDS = 60


def fire_command_id(schedule_id: str, due_at: Optional[str]) -> Optional[str]:
    """The target command id of one schedule's fire at one due time, or None without a due time."""
    if not schedule_id or not due_at:
        return None
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"motet:schedule-fire:{schedule_id}:{due_at}"))


def _target_error(outcome: Dict[str, Any]) -> Optional[str]:
    """The error a fire's target ended with, or None when it succeeded.

    ``outcome`` is the invoker's answer or a stored wait outcome: the
    worker's transport (``{"status": "completed", "result": <envelope>}``)
    or the command's own envelope. The transport's status says only that the
    command was delivered and ended; whether it failed is in its envelope.
    """
    failed = envelope_error(outcome)
    if failed is not None:
        error_type, message = failed
        return f"{error_type}: {message}" if error_type and error_type not in message else message
    if outcome.get("status") in ("completed", "success", "partial_success"):
        return None
    return str(outcome.get("error") or "the target failed")


def _fire_outcome(command_id: str, tenant_id: Optional[str], project_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """The stored outcome of a fire's target when an earlier run of the fire got that far, else None.

    Read under the target's tenant and project (the identity its command
    carries), the binding its outcome was sealed with. None means only that
    nothing is stored. An outcome that is stored but
    does not open raises ``RecordUnreadable`` (the target ran); an outage
    raises as itself (whether it ran is unknown).
    """
    from motet.core.distributed.redis_command_data_manager import get_redis_command_data_manager

    outcome = get_redis_command_data_manager().find_command_wait_outcome(
        command_id, tenant_id=tenant_id, project_id=project_id,
    )
    if outcome is None:
        return None
    return outcome if isinstance(outcome, dict) else {"status": "completed", "result": outcome}


def refire_lost_fire(message: Dict[str, Any]) -> Optional[str]:
    """Put a one-time schedule whose fire was lost with its platform member back on its due set; its id, or None.

    The delayed check takes a one-time schedule off the due set when it
    sends the fire, so a fire nobody finishes would never be sent again.
    Only a schedule that is still due to run (active, not yet run, not due
    again) goes back; the refire's target has the same command id, so a
    target that had finished is recorded, not run again.
    """
    try:
        args = message.get("args") or []
        info = json.loads(args[0]) if args and isinstance(args[0], str) else (args[0] if args else {})
        if not isinstance(info, dict) or not info.get("one_time") or not info.get("due_at"):
            return None
        schedule_id = str(info.get("schedule_id") or "")
        manager = ScheduledCommandManager()
        schedule = manager.get_schedule(schedule_id, tenant_id=info.get("tenant_id"))
        if schedule is None or not schedule.should_execute() or schedule.next_execution_at is not None:
            return None
        manager.storage.set_next(schedule_id, datetime.fromisoformat(str(info["due_at"])))
        logger.warning("scheduled_fire_lost_refired", schedule_id=schedule_id, due_at=info["due_at"])
        return schedule_id
    except Exception as exc:
        logger.error("scheduled_fire_refire_failed", error=str(exc), exc_info=True)
        return None


def _schedule_tenant(schedule_data: Any) -> str:
    """The tenant a fire's schedule belongs to (its ``tenant_id``); "" when it names none."""
    try:
        info = json.loads(schedule_data) if isinstance(schedule_data, (str, bytes)) else schedule_data
    except ValueError:
        return ""
    return str(info.get("tenant_id") or "") if isinstance(info, dict) else ""


@broker.task(task_name="imf.commands.schedule", labels={"queue_name": _lifecycle_queue()})
def schedule_distributed_command(schedule_data: str) -> Dict[str, Any]:
    """A schedule's fire: its tenant's work (``tenant_valkey_sleep.waking``), so it reaches that tenant's sleeping
    Valkey and no other tenant's."""
    from ..distributed.tenant_valkey_sleep import waking

    with waking(_schedule_tenant(schedule_data)):
        return _schedule_distributed_command(schedule_data)


def _schedule_distributed_command(schedule_data: str) -> Dict[str, Any]:
    """
    Execute a scheduled command with schedule tracking.
    
    This task is kicked by the Taskiq scheduler for scheduled executions.
    """
    start_time = time.time()
    transport_task_id = current_transport_task_id()
    from .worker_utils import get_worker_id
    worker_id = get_worker_id()
    
    # Generate a NEW task_id for each scheduled command execution
    # This ensures each execution has a unique task_id for proper tracking and isolation
    execution_task_id = str(uuid.uuid4())
    
    try:
        logger.info("Executing scheduled command",
                   transport_task_id=transport_task_id,
                   execution_task_id=execution_task_id,
                   worker_id=worker_id)
        
        # Parse schedule data
        import json
        if isinstance(schedule_data, str):
            schedule_info = json.loads(schedule_data)
        else:
            schedule_info = schedule_data
        schedule_id = schedule_info.get("schedule_id")
        original_command_data = schedule_info.get("command_data")  # This is actually original_command_data
        fire_id = fire_command_id(schedule_id, schedule_info.get("due_at")) if schedule_id else None
        distributed_context = schedule_info.get("distributed_context", {})
        
        if not schedule_id or not original_command_data:
            return {
                "status": "error",
                "error": "Invalid schedule data - missing schedule_id or command_data",
                "execution_time_ms": int((time.time() - start_time) * 1000),
                "worker_id": worker_id,
                "task_id": execution_task_id
            }
        
        # Get schedule manager
        schedule_manager = ScheduledCommandManager()
        
        # Retrieve the schedule
        schedule_tenant = schedule_info.get("tenant_id")
        if schedule_tenant:
            # A schedule's work is its tenant's: a sleeping tenant Valkey is woken (and waited for) first.
            from ..distributed.tenant_valkey_sleep import wake_cause, wake_if_asleep

            with wake_cause("schedule"):
                wake_if_asleep(str(schedule_tenant))
        schedule = schedule_manager.get_schedule(schedule_id, tenant_id=schedule_tenant)
        if not schedule:
            return {
                "status": "error",
                "error": f"Schedule not found: {schedule_id}",
                "execution_time_ms": int((time.time() - start_time) * 1000),
                "worker_id": worker_id,
                "task_id": execution_task_id
            }
        
        # Check if schedule should still execute
        if not schedule.should_execute():
            logger.info("Schedule should not execute, skipping",
                       schedule_id=schedule_id,
                       status=schedule.status)
            return {
                "status": "skipped",
                "reason": f"Schedule status: {schedule.status}",
                "execution_time_ms": int((time.time() - start_time) * 1000),
                "worker_id": worker_id,
                "task_id": execution_task_id
            }
        
        # Deserialize the command
        try:
            # Reconstruct the complete command transport object
            if isinstance(original_command_data, dict):
                # Option A transport format: envelope + payload.
                # - envelope: execution context (routing/identity/tracing)
                # - payload: command's Pydantic data model fields
                
                # Start with distributed_context to preserve original context
                envelope: Dict[str, Any] = {}
                if isinstance(distributed_context, dict):
                    envelope.update(distributed_context)
                
                # CRITICAL: Override with fresh values for this execution
                # Generate new task_id for each execution to ensure proper tracking
                envelope["command_type"] = schedule.command_type  # From schedule metadata
                envelope["task_id"] = execution_task_id  # NEW task_id for each execution
                # A fire is a root. The stored context names the command that
                # stored the schedule as its parent, with that command's cancel
                # scopes; kept, the fire would not push its own id as a scope,
                # and its grant (minted below, rooted in the fire) would be
                # refused on every child command (``root_mismatch``).
                for stored_lineage in _STORED_LINEAGE:
                    envelope.pop(stored_lineage, None)
                if fire_id:
                    # One target per due time: a refire of a lost fire finds the first run's outcome.
                    envelope["command_id"] = fire_id

                tenant_id_overwrite = (
                    (distributed_context.get("tenant_id") if isinstance(distributed_context, dict) else None)
                    or schedule.tenant_id
                )
                principal_id_overwrite = _resolve_scheduled_identity(
                    schedule.created_by,
                    distributed_context if isinstance(distributed_context, dict) else None,
                )
                if tenant_id_overwrite:
                    envelope["tenant_id"] = tenant_id_overwrite
                if principal_id_overwrite:
                    envelope["principal_id"] = principal_id_overwrite
                # Ensure a non-empty project_id for ADR-0056 isolation
                envelope["project_id"] = (envelope.get("project_id") or "default")
                
                # CRITICAL: Ensure conversation_id is preserved from distributed_context
                # This is essential for workflows and tools that require conversation_id (e.g., MCP Playwright)
                # If conversation_id is missing from distributed_context, generate one for scheduled commands
                if not envelope.get("conversation_id"):
                    envelope["conversation_id"] = str(uuid.uuid4())
                    logger.info("Generated conversation_id for scheduled command",
                               schedule_id=schedule_id,
                               conversation_id=envelope["conversation_id"])

                command_data_json = json.dumps(
                    {
                        "envelope": envelope,
                        "payload": original_command_data,
                    }
                )
                command = _deserialize_scheduled(command_data_json, schedule.command_type, envelope.get("tenant_id") or "")
            else:
                command_data_json = original_command_data
                command = DistributedCommand.deserialize_from_transport(command_data_json)
            logger.info("Deserialized scheduled command",
                       schedule_id=schedule_id,
                       command_type=command.get_command_type(),
                       command_id=command.command_id)
        except Exception as e:
            error_msg = f"Failed to deserialize command: {str(e)}"
            logger.error(error_msg, schedule_id=schedule_id, exc_info=True)
            
            # Record the failure
            execution_result = ScheduleExecutionResult(
                schedule_id=schedule_id,
                execution_id=str(uuid.uuid4()),
                success=False,
                error=error_msg,
                execution_time_ms=int((time.time() - start_time) * 1000),
                worker_id=worker_id,
                schedule_status=schedule.status,
                execution_count=schedule.execution_count,
                consecutive_failures=schedule.consecutive_failures + 1
            )
            schedule_manager.record_execution_result(schedule_id, execution_result, tenant_id=schedule.tenant_id)
            
            return {
                "status": "error",
                "error": error_msg,
                "execution_time_ms": int((time.time() - start_time) * 1000),
                "worker_id": worker_id,
                "task_id": execution_task_id
            }

        # A fire is a command made now: rebuilt from the stored schedule, it would keep the time the schedule
        # was stored, which keys its audit row.
        command.distributed_context.created_at = datetime.utcnow()

        # Everything a fire dispatches inherits its cancel scopes, so this one says a schedule started the
        # work: the agent's own code in it uses no account of a person (``workspace_entries.held_entries``).
        # The mark names the schedule and a digest of what this fire runs: a person's approval of the schedule
        # holds only for the target it was given for.
        from motet.core.distributed.task_control import carry_schedule_fire, fire_mark
        from motet.core.orchestration.scheduling.models import target_digest

        carry_schedule_fire(getattr(command, "distributed_context", None),
                            fire_mark(schedule_id, target_digest(schedule.command_type, original_command_data)))
        
        def _not_run(error: str, *, retryable: bool, reason: str) -> Dict[str, Any]:
            """Record this fire as failed without running its target."""
            logger.error("scheduled_fire_not_run", schedule_id=schedule_id, command_id=fire_id, reason=reason,
                         retryable=retryable, error=error)
            schedule_manager.record_execution_result(schedule_id, ScheduleExecutionResult(
                schedule_id=schedule_id, execution_id=str(uuid.uuid4()), success=False, error=error,
                execution_time_ms=int((time.time() - start_time) * 1000), worker_id=worker_id,
                schedule_status=schedule.status, execution_count=schedule.execution_count,
                consecutive_failures=schedule.consecutive_failures + 1, retryable=retryable,
            ), tenant_id=schedule.tenant_id)
            return {"status": "error", "reason": reason, "error": error, "schedule_id": schedule_id,
                    "command_id": fire_id, "execution_time_ms": int((time.time() - start_time) * 1000),
                    "worker_id": worker_id, "task_id": execution_task_id}

        # What the create refuses, a fire refuses too: this dispatch carries no gateway stamp, so a platform or
        # runtime command as the target would run as if the platform had asked for it.
        from motet.core.commands.open_to import schedule_target_refusal

        not_schedulable = schedule_target_refusal(schedule.command_type)
        if not_schedulable:
            return _not_run(not_schedulable, retryable=False, reason="target_not_schedulable")

        maker = (schedule.made_by or "").strip()
        if not maker:
            # Whose accounts its runs may use depends on who made it: a schedule that does not say is not run.
            return _not_run("This schedule does not name who made it, so it does not run: delete it and make it "
                            "again", retryable=False, reason="no_maker")

        try:
            earlier = _fire_outcome(
                fire_id,
                command.distributed_context.tenant_id or schedule.tenant_id,
                command.distributed_context.project_id,
            ) if fire_id else None
        except RecordUnreadable as exc:
            # The target ran (its outcome is stored) and what it did cannot be
            # read: never "never ran", so it is not run again, and a one-time
            # schedule ends failed rather than falling due again.
            return _not_run(f"The target ran but its outcome could not be read "
                            f"({PublicErrorCode.RECORD_UNREADABLE.value}): {exc.reason}",
                            retryable=False, reason="outcome_unreadable")
        except Exception as exc:
            # An outage: whether the target ran is unknown, so it is not run
            # now. A delayed fire falls due again at its own time (the same
            # command id), so its retry checks again.
            return _not_run(f"Could not check whether this fire already ran: {describe(exc)}",
                            retryable=True, reason="outcome_check_failed")
        if earlier is not None:
            # A refire of a fire lost with its member, whose target had finished: record what it did, never run it twice.
            earlier_error = _target_error(earlier)
            ran_ok = earlier_error is None
            logger.warning("scheduled_fire_already_ran", schedule_id=schedule_id, command_id=fire_id, success=ran_ok)
            schedule_manager.record_execution_result(schedule_id, ScheduleExecutionResult(
                schedule_id=schedule_id, execution_id=str(uuid.uuid4()), success=ran_ok,
                result={**earlier, "note": "ran before its platform member was lost"},
                error=earlier_error,
                execution_time_ms=0, worker_id=worker_id, schedule_status=schedule.status,
                execution_count=schedule.execution_count + 1,
                consecutive_failures=0 if ran_ok else schedule.consecutive_failures + 1,
                retryable=False,
            ), tenant_id=schedule.tenant_id)
            return {"status": "skipped", "reason": "already_ran", "schedule_id": schedule_id, "command_id": fire_id,
                    "execution_time_ms": int((time.time() - start_time) * 1000), "worker_id": worker_id,
                    "task_id": execution_task_id}

        # Execute the command using the distributed invoker
        try:
            from .tasks import _create_worker_context
            from .invoker_context import set_worker_context, get_distributed_invoker, set_current_command_id, clear_current_command_id
            
            # Get worker context for command execution
            worker_context = _create_worker_context()
            
            # Set the worker context for this execution thread
            set_worker_context(worker_context)

            # The run carries the roles its owner holds now, read from the
            # identity provider, never roles stored with the schedule. While
            # they cannot be read the fire waits and is tried again.
            from motet.core.orchestration.scheduling.owner_roles import NotAMember, RolesUnreadable, owner_roles
            from motet.core.security.user_grant_check import replace_roles

            owner = str(getattr(command.distributed_context, "principal_id", "") or "")
            try:
                replace_roles(command, owner_roles(command.distributed_context.tenant_id, owner))
            except RolesUnreadable as exc:
                retry_at = datetime.now(timezone.utc) + timedelta(seconds=ROLES_RETRY_SECONDS)
                schedule_manager.storage.set_next(schedule_id, retry_at)
                logger.warning("scheduled_fire_waits_for_roles", schedule_id=schedule_id, command_id=fire_id,
                               retry_at=retry_at.isoformat(), error=str(exc))
                return {"status": "deferred", "reason": "roles_unreadable", "error": str(exc),
                        "schedule_id": schedule_id, "retry_at": retry_at.isoformat(),
                        "execution_time_ms": int((time.time() - start_time) * 1000), "worker_id": worker_id,
                        "task_id": execution_task_id}
            except NotAMember as exc:
                return _not_run(f"The schedule's owner cannot run it: {exc}", retryable=False, reason="not_a_member")

            # Every fire mints a fresh grant for the schedule's owner (the
            # envelope's principal); a stored schedule never holds one. A
            # schedule someone else made for the owner carries its maker in the
            # grant, which refuses the run the owner's Lockbox entries.
            from motet.core.security.user_grant_dispatch import grant_expected, mint_for

            command.distributed_context.user_grant = None
            minted = mint_for(command, run_as_bundle=_run_as_bundle(schedule, owner), maker=maker)
            if maker != owner and not minted and grant_expected(command.distributed_context.tenant_id, owner):
                # Without a grant naming its maker the run could read the owner's entries: it does not run.
                return _not_run(f"This schedule was made for {owner} by {maker}, and its run could not carry who "
                                f"made it (no user grant was minted), so it does not run", retryable=True,
                                reason="maker_not_carried")

            # A recurring schedule's runs never overlap: while its last run still
            # holds the run lock this fire is skipped (its next time is already
            # set), counted as neither a run nor a failure.
            from motet.core.commands.distributed import ScheduleType
            from motet.core.orchestration.scheduling import due as due_set

            run_lock = None
            if schedule.schedule_type == ScheduleType.RECURRING:
                run_lock = due_set.acquire_run_lock(schedule_id, timeout_seconds=schedule.timeout_seconds)
                if run_lock is None:
                    logger.info("scheduled_fire_skipped_running", schedule_id=schedule_id, command_id=fire_id)
                    return {"status": "skipped", "reason": "last_run_still_running", "schedule_id": schedule_id,
                            "command_id": fire_id, "execution_time_ms": int((time.time() - start_time) * 1000),
                            "worker_id": worker_id, "task_id": execution_task_id}

            # Set the current command ID for parent tracking
            set_current_command_id(command.command_id)

            try:
                # Get the distributed invoker from worker context
                invoker = get_distributed_invoker()
                
                # Execute the command
                execution_start = time.time()
                result = invoker.execute_command(command=command)
                execution_time_ms = int((time.time() - execution_start) * 1000)
            finally:
                # Always clear the command context when done
                clear_current_command_id()
                if run_lock is not None:
                    run_lock.release_sync()
            
            # Convert result to expected format
            if isinstance(result, dict):
                execution_result_dict = result
            else:
                execution_result_dict = {
                    "status": "success",
                    "result": result,
                    "worker_id": "unknown"
                }
            
            # The target ran: whether it failed is in its own envelope, not in the transport's status.
            # A fire's target is never run twice, so a one-time schedule whose target failed ends failed.
            target_error = _target_error(execution_result_dict)
            is_successful = target_error is None

            execution_result = ScheduleExecutionResult(
                schedule_id=schedule_id,
                execution_id=str(uuid.uuid4()),
                success=is_successful,
                result=execution_result_dict,
                error=target_error,
                execution_time_ms=execution_time_ms,
                worker_id=execution_result_dict.get("worker_id", worker_id),
                schedule_status=schedule.status,
                execution_count=schedule.execution_count + 1,
                consecutive_failures=0 if is_successful else schedule.consecutive_failures + 1,
                retryable=False,
            )
            
            # Record execution result - this handles all updates (count, status, next_execution, etc.)
            # NOTE: Do NOT manually update schedule here - record_execution_result does everything
            schedule_manager.record_execution_result(schedule_id, execution_result, tenant_id=schedule.tenant_id)
            
            if is_successful:
                logger.info("scheduled_command_ran", schedule_id=schedule_id, command_id=command.command_id,
                            execution_count=schedule.execution_count)
            else:
                logger.warning("scheduled_command_target_failed", schedule_id=schedule_id,
                               command_id=command.command_id, error=target_error,
                               consecutive_failures=schedule.consecutive_failures)

            return {
                "status": "success" if is_successful else "error",
                "schedule_id": schedule_id,
                "command_id": command.command_id,
                "execution_result": execution_result_dict,
                "execution_time_ms": execution_time_ms,
                "total_time_ms": int((time.time() - start_time) * 1000),
                "worker_id": execution_result_dict.get("worker_id", worker_id),
                "task_id": execution_task_id,
                "next_execution_at": schedule.next_execution_at.isoformat() if schedule.next_execution_at else None
            }
            
        except Exception as e:
            error_msg = f"Failed to execute scheduled command: {str(e)}"
            # A dispatch failure names why (e.g. tenant_waking: the seat woke but could not be routed yet).
            code = getattr(e, "code", None)
            if code:
                error_msg = f"{error_msg} [{code}]"
            logger.error(error_msg, schedule_id=schedule_id, exc_info=True)
            
            # Record the failure
            schedule.record_failure(error_msg)
            if schedule.consecutive_failures >= schedule.max_consecutive_failures:
                schedule.status = ScheduleStatus.FAILED
            
            # Create execution result for failure
            failure_execution_result = ScheduleExecutionResult(
                schedule_id=schedule_id,
                execution_id=str(uuid.uuid4()),
                success=False,
                error=error_msg,
                execution_time_ms=int((time.time() - start_time) * 1000),
                worker_id=worker_id,
                schedule_status=schedule.status,
                execution_count=schedule.execution_count,
                consecutive_failures=schedule.consecutive_failures
            )
            schedule_manager.record_execution_result(schedule_id, failure_execution_result, tenant_id=schedule.tenant_id)
            
            return {
                "status": "error",
                "error": error_msg,
                "execution_time_ms": int((time.time() - start_time) * 1000),
                "worker_id": worker_id,
                "task_id": execution_task_id
            }
    
    except Exception as e:
        error_msg = f"Unexpected error in scheduled command execution: {str(e)}"
        logger.error(error_msg, execution_task_id=execution_task_id, transport_task_id=transport_task_id, exc_info=True)
        
        return {
            "status": "error",
            "error": error_msg,
            "execution_time_ms": int((time.time() - start_time) * 1000),
            "worker_id": worker_id,
            "task_id": execution_task_id
        }


@broker.task(
    task_name="imf.schedules.cleanup",
    schedule=[{"interval": timedelta(hours=1), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.schedules.cleanup", ttl_seconds=600)
def cleanup_expired_schedules() -> Dict[str, Any]:
    """Periodic cleanup of expired schedules"""
    start_time = time.time()
    
    try:
        logger.info("Starting schedule cleanup")
        
        schedule_manager = ScheduledCommandManager()
        
        # Get all active schedules
        from ..orchestration.scheduling.models import ScheduleFilter, ScheduleStatus
        # Every active schedule of every tenant, not one page of them.
        filters = ScheduleFilter(status=ScheduleStatus.ACTIVE, limit=None)
        schedules = schedule_manager.storage.list_schedules(filters, decrypt_sensitive=False)
        
        cleaned_count = 0
        for schedule in schedules:
            if schedule.is_expired() and schedule_manager.storage.set_status(
                schedule.schedule_id, ScheduleStatus.EXPIRED, only_from=(ScheduleStatus.ACTIVE,)
            ):
                cleaned_count += 1
                
                logger.info("Marked expired schedule",
                           schedule_id=schedule.schedule_id,
                           schedule_type=schedule.schedule_type)
        
        execution_time_ms = int((time.time() - start_time) * 1000)
        
        logger.info("Schedule cleanup completed",
                   cleaned_count=cleaned_count,
                   execution_time_ms=execution_time_ms)
        
        return {
            "status": "success",
            "cleaned_count": cleaned_count,
            "execution_time_ms": execution_time_ms
        }
        
    except Exception as e:
        error_msg = f"Failed to cleanup expired schedules: {str(e)}"
        logger.error(error_msg, exc_info=True)
        
        return {
            "status": "error",
            "error": error_msg,
            "execution_time_ms": int((time.time() - start_time) * 1000)
        }


@broker.task(
    task_name="imf.schedules.recurring_check",
    schedule=[{"interval": timedelta(seconds=2), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.schedules.recurring_check", ttl_seconds=30,
              saw=("checked_count",), deferred=("skipped_count",))
def check_recurring_schedules() -> Dict[str, Any]:
    """Fire every recurring schedule that is due.

    One check runs at a time (its ``@platform_job`` lock), and recurring
    schedules fire nowhere else, so no per-schedule lock is taken: the run's
    start and next time are recorded before the fire is enqueued, and the
    next check reads the moved due time.
    """
    start_time = time.time()
    
    try:
        schedule_manager = ScheduledCommandManager()
        ready_schedules = schedule_manager.get_schedules_ready_for_execution()
        
        executed_count = 0
        skipped_count = 0
        
        for schedule in ready_schedules:
            if schedule.schedule_type.value != "recurring":
                continue
            try:
                old_next_execution = schedule.next_execution_at
                current_time = datetime.now(timezone.utc)
                # The next time counts from this run's start.
                schedule.last_execution_at = current_time
                new_next_execution = schedule_manager._calculate_next_execution(schedule)
                if not new_next_execution:
                    logger.warning("Skipped recurring schedule - could not calculate next execution",
                                   schedule_id=schedule.schedule_id)
                    skipped_count += 1
                    continue

                # The run's start is the record's (its next time counts from it);
                # when it is due next is the due set's. Both land before the fire.
                schedule.next_execution_at = new_next_execution
                schedule_manager.storage.set_last_run(schedule.schedule_id, current_time)
                schedule_manager.storage.set_next(schedule.schedule_id, new_next_execution)

                logger.info("Executing recurring schedule",
                            schedule_id=schedule.schedule_id,
                            interval_seconds=schedule.interval_seconds,
                            old_next_execution=old_next_execution.isoformat() if old_next_execution else None,
                            new_next_execution=new_next_execution.isoformat())

                schedule_data = {
                    "schedule_id": schedule.schedule_id,
                    "tenant_id": schedule.tenant_id,
                    "command_data": schedule.metadata.get("original_command_data", {}),
                    "distributed_context": schedule.metadata.get("distributed_context", {}),
                    "due_at": old_next_execution.isoformat() if old_next_execution else None,
                }
                # The fire takes its data as a JSON string.
                waiter_id = enqueue_named_task(
                    schedule_distributed_command,
                    json.dumps(schedule_data),
                    queue_name=_lifecycle_queue(),
                )
                logger.debug("Scheduled command task sent",
                             schedule_id=schedule.schedule_id,
                             task_id=waiter_id)
                executed_count += 1
            except Exception as e:
                logger.error("Failed to execute recurring schedule",
                             schedule_id=schedule.schedule_id,
                             error=str(e), exc_info=True)
        
        execution_time_ms = int((time.time() - start_time) * 1000)
        
        return {
            "status": "success",
            "checked_count": len(ready_schedules),
            "executed_count": executed_count,
            "skipped_count": skipped_count,
            "execution_time_ms": execution_time_ms
        }
        
    except Exception as e:
        logger.error("Failed to check recurring schedules",
                   error=str(e), exc_info=True)
        return {
            "status": "error",
            "error": str(e),
            "execution_time_ms": int((time.time() - start_time) * 1000)
        }


def enqueue_one_time_fire(schedule_manager: Any, schedule: Any) -> str:
    """Take a due one-time schedule off its due set and enqueue its fire; the fire's waiter id.

    The caller holds the schedule's lock (``lock:schedule:<id>``). The
    status stays ACTIVE: the fire task skips a schedule that is not, and
    ``record_execution_result`` counts the run and marks it COMPLETED (or
    due again after a failure). A fire that is not sent is due again at
    the next check.
    """
    due_at = schedule.next_execution_at
    # No longer due, so the next check does not fire it again.
    schedule_manager.storage.set_next(schedule.schedule_id, None)
    schedule_data = {
        "schedule_id": schedule.schedule_id,
        "tenant_id": schedule.tenant_id,
        "command_data": schedule.metadata.get("original_command_data", {}),
        "distributed_context": schedule.metadata.get("distributed_context", {}),
        "due_at": due_at.isoformat() if due_at else None,
        # Off the due set until it runs: a fire lost with its member goes back on it.
        "one_time": True,
    }
    try:
        return enqueue_named_task(
            schedule_distributed_command,
            json.dumps(schedule_data),
            queue_name=_lifecycle_queue(),
        )
    except Exception:
        schedule_manager.storage.set_next(schedule.schedule_id, due_at)
        raise


@broker.task(
    task_name="imf.schedules.delayed_check",
    schedule=[{"interval": timedelta(seconds=5), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.schedules.delayed_check", ttl_seconds=30,
              saw=("checked_count",), deferred=("skipped_count",))
def check_delayed_schedules() -> Dict[str, Any]:
    """Check and execute delayed and immediate schedules (one-time scheduled commands)"""
    start_time = time.time()
    
    # Import lock utilities
    from motet.core.orchestration.scheduling import due
    
    try:
        schedule_manager = ScheduledCommandManager()
        
        # Get all delayed/immediate schedules that are ready for execution
        ready_schedules = schedule_manager.get_schedules_ready_for_execution()
        
        executed_count = 0
        skipped_count = 0
        
        for schedule in ready_schedules:
            # Handle both delayed and immediate schedules (one-time executions)
            if schedule.schedule_type.value in ["delayed", "immediate"]:
                try:
                    # Acquire per-schedule lock to prevent duplicate execution
                    schedule_lock = due.acquire_schedule_lock(schedule.schedule_id)
                    
                    if not schedule_lock:
                        # Another worker is executing this schedule right now, skip
                        logger.debug("Skipping schedule - already executing",
                                   schedule_id=schedule.schedule_id)
                        skipped_count += 1
                        continue
                    
                    try:
                        logger.info("Executing one-time schedule",
                                   schedule_id=schedule.schedule_id,
                                   schedule_type=schedule.schedule_type.value,
                                   scheduled_at=schedule.scheduled_at.isoformat() if schedule.scheduled_at else None,
                                   execution_count=schedule.execution_count)
                        
                        waiter_id = enqueue_one_time_fire(schedule_manager, schedule)

                        logger.debug("Scheduled command task sent",
                                   schedule_id=schedule.schedule_id,
                                   task_id=waiter_id)

                        executed_count += 1
                        
                    finally:
                        # Release the per-schedule lock
                        if schedule_lock:
                            schedule_lock.release_sync()
                            
                except Exception as e:
                    logger.error("Failed to execute one-time schedule",
                               schedule_id=schedule.schedule_id,
                               schedule_type=schedule.schedule_type.value,
                               error=str(e), exc_info=True)
                    skipped_count += 1
                    continue
        
        execution_time_ms = int((time.time() - start_time) * 1000)
        
        return {
            "status": "success",
            "checked_count": len([s for s in ready_schedules if s.schedule_type.value in ["delayed", "immediate"]]),
            "executed_count": executed_count,
            "skipped_count": skipped_count,
            "execution_time_ms": execution_time_ms
        }
        
    except Exception as e:
        logger.error("Failed to check delayed/immediate schedules",
                   error=str(e), exc_info=True)
        return {
            "status": "error",
            "error": str(e),
            "execution_time_ms": int((time.time() - start_time) * 1000)
        }


@broker.task(
    task_name="imf.seats.idle_release",
    # The idle policy (ADR-0154): pinned to the lifecycle worker like the
    # reconcile; a no-op on a backend that can neither hibernate nor park.
    schedule=[{"interval": timedelta(minutes=1), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.seats.idle_release", ttl_seconds=300,
              saw=("checked", "idle:size"), deferred=("skipped",))
def release_idle_tenants() -> Dict[str, Any]:
    """Release every provisioned tenant that has been quiet for its idle TTL (``tenant_idle.sweep_idle_tenants``)."""
    try:
        from motet.core.distributed.tenant_idle import sweep_idle_tenants

        report = sweep_idle_tenants()
        if report.get("released"):
            logger.info("idle_tenants_released", released=report["released"], checked=report.get("checked"))
        return report
    except Exception as e:
        logger.error("idle_tenant_sweep_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.seats.keep_awake_renew",
    # The platform renews the sign-ins kept-awake workspaces hold; it reads the vault in-process.
    schedule=[{"interval": timedelta(seconds=30), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.seats.keep_awake_renew", ttl_seconds=600,
              saw=("kept", "outcomes"), deferred=("deferred",))
def renew_kept_awake_workspaces() -> Dict[str, Any]:
    """Renew the held sign-ins of kept-awake workspaces that are due (``seats.keep_awake_renewal.renew_pass``)."""
    try:
        from motet.core.distributed.seats.keep_awake_renewal import renew_pass

        return {"status": "success", **renew_pass()}
    except Exception as e:
        logger.error("keep_awake_renewal_pass_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.workspaces.storage_meter",
    # Pinned to the lifecycle worker, which holds the audit database URL.
    schedule=[{"interval": timedelta(minutes=5), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.workspaces.storage_meter", ttl_seconds=240,
              saw=("held",), deferred=("asleep",))
def meter_workspace_storage() -> Dict[str, Any]:
    """Charge each tenant's parked workspaces' held volumes in GiB-days (``workspace_storage_record``)."""
    try:
        from motet.core.cost.workspace_storage_record import meter_held_storage
        from motet.core.distributed.seats.registry import get_seat_registry

        report = meter_held_storage(get_seat_registry())
        if report.get("errors"):
            logger.warning("workspace_storage_meter_partial", errors=report["errors"])
        return report
    except Exception as e:
        logger.error("workspace_storage_meter_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.people.sweep",
    # The platform workers hold the Keycloak account that may manage users; the API never does.
    schedule=[{"interval": timedelta(minutes=5), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.people.sweep", ttl_seconds=240,
              saw=("organizations",))
def sweep_people_memberships() -> Dict[str, Any]:
    """Make invited members unmanaged, and end removed memberships where the stack asks (``people_sweep``)."""
    try:
        from motet.core.security.people_sweep import run_people_sweep

        report = run_people_sweep()
        if report.get("errors"):
            logger.warning("people_sweep_partial", errors=report["errors"])
        return report
    except Exception as e:
        logger.error("people_sweep_task_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.artifacts.reindex_lost",
    # Low priority: one control slot, a few artifacts a pass, two at a time.
    schedule=[{"interval": timedelta(minutes=1), "labels": {"queue_name": _lifecycle_queue()}}],
)
# A pass runs at most 8 reindexes, 2 at a time, each up to 300 s.
@platform_job("imf.artifacts.reindex_lost", ttl_seconds=1500,
              deferred=("remaining",))
def reindex_lost_artifacts() -> Dict[str, Any]:
    """Reindex artifacts whose chunks a lost Valkey took (``motet.core.rag.reindex_queue``)."""
    try:
        from motet.core.distributed.redis_manager import get_sync_redis_client
        from motet.core.rag.reindex_queue import drain_once

        return drain_once(get_sync_redis_client("artifact_reindex"))
    except Exception as e:
        logger.error("artifact_reindex_pass_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.docs.index",
    # Low priority: one control slot, a few sections a pass, so a first build shares the embedding service.
    schedule=[{"interval": timedelta(minutes=1), "labels": {"queue_name": _lifecycle_queue()}}],
)
# A pass embeds at most 32 sections in requests of 8; the lock outlives a slow embedding service.
@platform_job("imf.docs.index", ttl_seconds=600, deferred=("remaining",))
def build_docs_index() -> Dict[str, Any]:
    """Build the documentation's meaning index (``motet.core.developer_docs.vector_index``) and copy it to tenants.

    A no-op read of one key once the published index is this release's
    documentation under the stack's embedding model.
    """
    try:
        from motet.core.config import get_config
        from motet.core.developer_docs.vector_index import build_pass
        from motet.core.tenancy.search_indexes import model_dimension

        model = str(get_config().embedding_model)

        def embed_batch(texts: List[str]) -> Any:
            from motet.core.embedding import create_embedding_service

            return create_embedding_service(default_model=model).embed_batch(texts, kind="document")

        return build_pass(embed_batch, model=model, dim=model_dimension())
    except Exception as e:
        logger.error("docs_index_pass_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.audit.ingest",
    # The platform worker holds the audit database URL; pinned to its queue.
    schedule=[{"interval": timedelta(seconds=2), "labels": {"queue_name": _lifecycle_queue()}}],
)
# Safe in parallel: no job lock, its passes reported all the same.
@reported_job("imf.audit.ingest", saw=("streams",))
def ingest_audit_events() -> Dict[str, Any]:
    """Fold every tenant's non-empty streams into Postgres and tell their pages (ADR-0156).

    Every 2 seconds; a pass that finds nothing costs one Valkey round trip,
    and a member skips a tick while its previous pass runs. Without an
    audit database URL on this worker the run is a no-op; the streams keep
    their capped backlog until a worker that has one runs.
    """
    try:
        from motet.core.audit.ingest import scheduled_pass
        from motet.core.records.tenant_restore import restore_tenant_records

        indexes_ensured: List[bool] = []

        def _ensure_indexes() -> None:
            # Once a pass: a lost Valkey lost its search indexes too.
            if not indexes_ensured:
                from motet.core.tenancy.search_indexes import ensure_tenant_search_indexes

                ensure_tenant_search_indexes()
                indexes_ensured.append(True)

        def _after_drain(redis: Any, conn: Any, tenant_id: str) -> None:
            # The tenant's streams are drained: what Valkey lost while its seats run is restored from
            # the record, the same restore the wake gate runs (one member, under the same locks).
            restore_tenant_records(redis, conn, tenant_id, ensure_indexes=_ensure_indexes)

        report = scheduled_pass(after_tenant=_after_drain)
        if report.get("housekeeping"):
            from motet.core.devices.registry import reconcile_device_locators
            from motet.core.distributed.redis_manager import get_sync_redis_client

            reconcile_device_locators(get_sync_redis_client("device_registry"))
        return report
    except Exception as e:
        logger.error("audit_ingest_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.catalog.project",
    # The catalog login is on the platform worker; a cheap no-op between full
    # passes unless Valkey lost a projection's sentinel.
    schedule=[{"interval": timedelta(seconds=15), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.catalog.project", ttl_seconds=120,
              saw=("*.owners", "tenant_valkey_asleep.asleep"),
              deferred=("tenant_valkey_asleep.falling_asleep", "tenant_valkey_asleep.deferred", "seat_snapshots.skipped",
                        "platform_copies.refused"))
def project_catalogs() -> Dict[str, Any]:
    """Rebuild the catalog projections Valkey lost or holds behind the record."""
    from motet.core.bundles.bundle_projection import reconcile_bundle_projection
    from motet.core.bundles.bundle_record import get_bundle_record
    from motet.core.cost.budget_record import get_budget_record, reconcile_budget_projection
    from motet.core.models.provider_policy import get_provider_policy_record, reconcile_policy_projection
    from motet.core.memory.policy import get_memory_policy_record, reconcile_memory_policy_projection
    from motet.core.oversight.action_record import get_action_scope_record, reconcile_action_record_projection
    from motet.core.oversight.tool_policy import get_tool_rule_record, reconcile_tool_policy_projection
    from motet.core.surfaces.record import get_surface_record, reconcile_surfaces_projection
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.seats.host_record import get_seat_host_record, rebuild_seat_hosts
    from motet.core.distributed.seats.snapshot_record import get_seat_snapshot_record, rebuild_hibernated
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.tenancy.tenant_catalog_record import get_tenant_catalog_record
    from motet.core.tenancy.platform_copies import reconcile_copies
    from motet.core.tenancy.tenant_projection import reconcile_tenant_projection

    redis = get_sync_redis_client()

    from motet.core.distributed.tenant_valkey_sleep import reconcile_asleep_hint
    from motet.core.distributed.tenant_valkeys import provision_missing

    families = {
        # First: a tenant's projections go into its own Valkey, which a tenant the map does not name lacks.
        "tenant_valkeys": lambda: provision_missing(get_tenant_catalog_record().indexed_ids()),
        # The asleep set, the copy passes over every tenant read, from the Valkey seats' records.
        "tenant_valkey_asleep": reconcile_asleep_hint,
        "tenant": lambda: reconcile_tenant_projection(redis, get_tenant_catalog_record()),
        "bundle": lambda: reconcile_bundle_projection(redis, get_bundle_record()),
        "budget": lambda: reconcile_budget_projection(redis, get_budget_record()),
        "provider_policy": lambda: reconcile_policy_projection(redis, get_provider_policy_record()),
        "memory_policy": lambda: reconcile_memory_policy_projection(redis, get_memory_policy_record()),
        "tool_policy": lambda: reconcile_tool_policy_projection(redis, get_tool_rule_record()),
        "oversight": lambda: reconcile_action_record_projection(redis, get_action_scope_record()),
        "surfaces": lambda: reconcile_surfaces_projection(redis, get_surface_record()),
        # Not a revision projection: the hosts Valkey lost, from catalog.seat_hosts.
        "seat_hosts": lambda: rebuild_seat_hosts(redis, get_seat_registry(), get_seat_host_record()),
        # After the hosts: the hibernated records Valkey lost, from catalog.seat_snapshots.
        "seat_snapshots": lambda: rebuild_hibernated(redis, get_seat_registry(), get_seat_snapshot_record()),
        # Every tenant's copy of the platform data its seats read, where it is behind. A family a
        # tenant's gateway refuses (a seat host still on the build before this one) waits for a later pass.
        "platform_copies": lambda: reconcile_copies(redis=redis),
    }
    report: Dict[str, Any] = {}
    for family, reconcile in families.items():
        try:
            report[family] = reconcile()
        except Exception as e:
            logger.error("catalog_projection_failed", family=family, error=str(e), error_type=type(e).__name__,
                         exc_info=True)
            report[family] = {"status": "error", "error": str(e)}
    return report


@broker.task(
    task_name="imf.memory.summaries",
    # The fallback for conversation summaries no turn of their person picked up.
    schedule=[{"interval": timedelta(minutes=5), "labels": {"queue_name": _lifecycle_queue()}}],
)
# A pass runs at most 32 summaries, 2 at a time, each up to 120 s.
@platform_job("imf.memory.summaries", ttl_seconds=2400,
              deferred=("skipped",))
def summarize_quiet_conversations() -> Dict[str, Any]:
    """Summarize conversations long past quiet that no turn of their person picked up (``motet.core.memory.summaries``)."""
    try:
        from motet.core.distributed.redis_manager import get_sync_redis_client
        from motet.core.distributed.tenant_keys import is_platform_tenant_id
        from motet.core.memory.summaries import summarize_overdue
        from motet.core.tenancy.tenant_registry import TenantRegistry

        # ``platform`` has no people, so no conversations to summarize.
        tenants = sorted(t.id for t in TenantRegistry().list_tenants() if not is_platform_tenant_id(t.id))
        return summarize_overdue(get_sync_redis_client("memory_summaries"), tenants)
    except Exception as e:
        logger.error("memory_summary_pass_task_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
        return {"status": "error", "error": str(e)}


def _record_connect() -> Any:
    """A connection to ``records.kv`` per use (autocommit), or None on a worker without the record."""
    from motet.core.audit.ingest import audit_database_url

    url = audit_database_url()
    if not url:
        return None
    import psycopg

    return lambda: psycopg.connect(url, autocommit=True)


@broker.task(
    task_name="imf.conversations.shelve",
    # Conversations with no turn for the shelving period leave the tenant's Valkey (their rows stay in Postgres).
    schedule=[{"interval": timedelta(hours=6), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.conversations.shelve", ttl_seconds=1800, saw=("conversations",))
def shelve_idle_conversations_task() -> Dict[str, Any]:
    """Shelve idle conversations in every awake tenant (``motet.core.records.conversation_shelf``)."""
    try:
        from motet.core.audit.ingest import CHANGES, drain_tenant
        from motet.core.conversations.shelf import shelve_days
        from motet.core.distributed.redis_manager import get_redis_manager, get_sync_redis_client
        from motet.core.distributed.tenant_keys import is_platform_tenant_id
        from motet.core.records.conversation_shelf import shelve_idle_conversations
        from motet.core.tenancy.tenant_registry import TenantRegistry
        from motet.core.workers.worker_utils import get_worker_id

        connect = _record_connect()
        if connect is None:
            return {"status": "skipped", "reason": "no audit database on this worker"}
        tenants = sorted(t.id for t in TenantRegistry().list_tenants() if not is_platform_tenant_id(t.id))
        return shelve_idle_conversations(
            get_redis_manager().get_sync_binary_client("conversation_shelf"), connect, tenants, days=shelve_days(),
            # The ingest reads the stream as text (the shelving pass compares bytes).
            drain=lambda _redis, conn, tenant: drain_tenant(get_sync_redis_client("conversation_shelf_drain"), conn,
                                                            tenant, consumer=get_worker_id(), spec=CHANGES))
    except Exception as e:
        logger.error("conversation_shelving_task_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.memory.retention",
    # Transcript records and facts past each project's keep; a bounded batch per project.
    schedule=[{"interval": timedelta(hours=6), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.memory.retention", ttl_seconds=1800,
              saw=("projects",))
def prune_memory_records_task() -> Dict[str, Any]:
    """Delete transcript records and facts past each project's periods (``motet.core.memory.retention``)."""
    try:
        from motet.core.distributed.redis_manager import get_redis_manager, get_sync_redis_client
        from motet.core.distributed.tenant_keys import is_platform_tenant_id
        from motet.core.memory.retention import platform_memory_manager, prune_memory_records
        from motet.core.memory.valkey_vector_store import delete_only_store
        from motet.core.tenancy.tenant_registry import TenantRegistry

        # The platform worker runs no stack's memory manager or embedding service: the pass builds its own.
        vector = delete_only_store()
        manager = platform_memory_manager(get_redis_manager().get_sync_binary_client("memory_retention"), vector)
        tenants = sorted(t.id for t in TenantRegistry().list_tenants() if not is_platform_tenant_id(t.id))
        return prune_memory_records(get_sync_redis_client("memory_retention"), tenants, manager=manager,
                                    vector_store=vector, connect=_record_connect())
    except Exception as e:
        logger.error("memory_retention_task_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.audit.retention",
    # Partitions ahead, each tenant's expired rows, partitions past the
    # operator maximum; the retention login is on the platform worker.
    schedule=[{"interval": timedelta(hours=6), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.audit.retention", ttl_seconds=1800, deferred=("unknown",))
def apply_audit_retention() -> Dict[str, Any]:
    """Apply the command audit record's retention policy (ADR-0156)."""
    try:
        from motet.core.audit.retention import run_retention

        return run_retention()
    except Exception as e:
        logger.error("audit_retention_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.approvals.expire",
    # Pending approval requests past their 24 hours expire as refusals and their turns resume;
    # the catalog login is on the platform worker.
    schedule=[{"interval": timedelta(minutes=5), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.approvals.expire", ttl_seconds=600)
def expire_approvals() -> Dict[str, Any]:
    """Expire pending approval requests past their end (ADR-0194)."""
    try:
        from motet.core.oversight.approvals import expire_due

        return expire_due()
    except Exception as e:
        logger.error("approvals_expire_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.approvals.notify",
    # A command waiting for its person that no client of theirs showed: a notice on their device.
    schedule=[{"interval": timedelta(minutes=1), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.approvals.notify", ttl_seconds=120,
              deferred=("skipped",))
def notify_approvals() -> Dict[str, Any]:
    """Tell people on their device about commands of theirs that wait for them unseen."""
    try:
        from motet.core.oversight.approvals import notify_unseen

        return notify_unseen()
    except Exception as e:
        logger.error("approvals_notify_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.schedules.mail_stopped",
    # A schedule that ended failed: a mail to its owner or the organization's admins, one a person every 10 min.
    schedule=[{"interval": timedelta(minutes=1), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.schedules.mail_stopped", ttl_seconds=120, deferred=("waiting",))
def mail_stopped_schedules() -> Dict[str, Any]:
    """Mail people about their schedules that stopped after failed runs."""
    try:
        from motet.core.orchestration.scheduling.stop_notices import mail_due

        return mail_due()
    except Exception as e:
        logger.error("stopped_schedules_mail_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.seat_logs.retention",
    # Seat log day prefixes in S3 past each tenant's retention (ADR-0160);
    # needs only the bucket, not the audit retention login.
    schedule=[{"interval": timedelta(hours=6), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.seat_logs.retention", ttl_seconds=1800)
def apply_seat_log_retention() -> Dict[str, Any]:
    """Delete seat logs older than each tenant's seat log retention, and the operator channel's."""
    try:
        from motet.core.observability.seat_logs import apply_retention, stored_retention_days, tenant_retention_days

        return apply_retention(tenant_retention_days(), missing=stored_retention_days)
    except Exception as e:
        logger.error("seat_log_retention_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.mcp.drafts.sweep",
    # Tenants' MCP server drafts an admin walked away from; reads the bundle record, wakes no tenant.
    schedule=[{"interval": timedelta(hours=1), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.mcp.drafts.sweep", ttl_seconds=1800)
def sweep_mcp_drafts() -> Dict[str, Any]:
    """Delete tenants' MCP server drafts older than ``MOTET_MCP_DRAFT_MAX_AGE_HOURS`` that no install names."""
    try:
        from motet.core.mcp.tenant_server_admin import sweep_drafts

        return sweep_drafts()
    except Exception as e:
        logger.error("mcp_draft_sweep_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.seats.bundle_disks",
    # The bundle disks in use, for the runtime bucket's retention; reads the bundle record, wakes no tenant.
    schedule=[{"interval": timedelta(hours=1), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.seats.bundle_disks", ttl_seconds=900,
              saw=("versions",))
def publish_bundle_disks_in_use() -> Dict[str, Any]:
    """Write the bundle disks every package version and pinned stack names to ``retention/bundle-disks.json``."""
    try:
        from motet.core.bundles.disk_retention import publish_bundle_disks_in_use as publish

        return publish()
    except Exception as e:
        logger.error("bundle_disks_in_use_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.bundles.registry_images",
    # The build registry's images nothing names; reads the bundle record, wakes no tenant.
    schedule=[{"interval": timedelta(hours=24), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.bundles.registry_images", ttl_seconds=3600,
              # A scheduler's start (each deploy) must not read the whole registry again.
              min_gap_seconds=24 * 3600 - 300.0, saw=("images", "unused"), deferred=("waiting",))
def remove_unused_registry_images() -> Dict[str, Any]:
    """Remove the build registry's images no package version, index entry or pinned stack has named for a week."""
    try:
        from motet.core.bundles.registry_images import remove_unused_images

        return remove_unused_images()
    except Exception as e:
        logger.error("build_registry_cleanup_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
        return {"status": "error", "error": str(e)}


def _bundle_reaudit_interval() -> timedelta:
    from motet.core.bundles.reaudit import interval_hours

    return timedelta(hours=interval_hours())


@broker.task(
    task_name="imf.bundles.reaudit",
    # Pinned dependency sets against fresh vulnerability data; the platform
    # worker reads every publisher's registry and reaches OSV.
    schedule=[{"interval": _bundle_reaudit_interval(), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.bundles.reaudit", ttl_seconds=7200,
              # A daily pass over every publisher's images: a scheduler's start (each deploy) must not rerun it.
              min_gap_seconds=max(_bundle_reaudit_interval().total_seconds() - 300.0, 0.0), saw=("images",))
def reaudit_bundle_images() -> Dict[str, Any]:
    """Audit every publisher's pinned hosted bundle images again and record the findings."""
    try:
        from motet.core.bundles.reaudit import reaudit_images
        from motet.core.distributed.redis_manager import get_sync_redis_client

        return reaudit_images(get_sync_redis_client())
    except Exception as e:
        logger.error("bundle_reaudit_task_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.streams.trim",
    # Alongside the audit ingest: transport keeps only a recent window once
    # the audit record is the history.
    schedule=[{"interval": timedelta(minutes=10), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.streams.trim", ttl_seconds=600,
              saw=("streams",))
def trim_command_streams_task() -> Dict[str, Any]:
    """Drop Taskiq command stream entries older than the retention window."""
    try:
        from motet.core.workers.stream_retention import trim_command_streams

        return trim_command_streams()
    except Exception as e:
        logger.error("command_stream_trim_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}


def _seat_observe_interval() -> timedelta:
    return timedelta(seconds=max(1.0, env_float("MOTET_SEAT_OBSERVE_SECONDS", 3.0)))


@broker.task(
    task_name="imf.seats.observe",
    # Only the lifecycle worker holds the hosts' agent tokens; pinned to its queue.
    schedule=[{"interval": _seat_observe_interval(), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.seats.observe", ttl_seconds=30,
              saw=("hosts",))
def observe_seat_hosts() -> Dict[str, Any]:
    """Record what every seat host runs now, so routing skips a seat that died within seconds.

    Routing drops the roster row of a minted seat that the latest fresh host
    observation does not list; the reconcile (every two minutes) retires the
    records and rows themselves. This keeps the observation seconds old.
    """
    try:
        from motet.core.distributed.seats.lifecycle import get_lifecycle_service

        from motet.core.distributed.seats.backends import Capability

        backend = get_lifecycle_service()._backend
        if Capability.HOST_OBSERVATION not in backend.capabilities:
            return {"status": "skipped", "reason": "this lifecycle backend observes no host"}
        return {"status": "success", "hosts": backend.observe_seat_hosts()}
    except Exception as e:
        logger.error("seat_observe_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.seats.reconcile",
    # Only the lifecycle worker holds the Firecracker backend (and the host
    # agent's token); pin the run to its queue. Anywhere else this is a no-op.
    schedule=[{"interval": timedelta(minutes=2), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.seats.reconcile", ttl_seconds=300,
              saw=("hosts", "host_count", "running_on_host", "missing_on_host", "unknown_to_registry", "orphans",
                   "inventory", "usage"), deferred=("unanswered",))
def reconcile_seat_registry() -> Dict[str, Any]:
    """Make the seat registry true to what the host runs (ADR-0154 §4).

    An agent restart kills every seat without telling the control plane. The
    reconcile retires their records, removes their roster rows (routing would
    otherwise send a command into a timeout instead of waking the tenant),
    and terminates MCP server seats left without an owner.
    """
    try:
        from motet.core.distributed.seats.lifecycle import get_lifecycle_service

        from motet.core.distributed.seats.backends import Capability

        backend = get_lifecycle_service()._backend
        if Capability.HOST_OBSERVATION not in backend.capabilities:
            return {"status": "skipped", "reason": "this lifecycle backend observes no host"}
        report = backend.reconcile_seat_registry(act=True)
        if report is None:
            return {"status": "unknown", "reason": "the host did not answer"}  # never "nothing is running"
        return {"status": "success", **report}
    except Exception as e:
        logger.error("seat_registry_reconcile_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.seats.roll",
    # The lifecycle worker drives seats; a pass with nothing stale is one read per host.
    schedule=[{"interval": timedelta(seconds=15), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.seats.roll", ttl_seconds=600,
              saw=("stale",), deferred=("waiting",))
def roll_seats() -> Dict[str, Any]:
    """Replace the running seats a deploy left on an older build, without cutting their work.

    Workers surge then drain, MCP server seats are released at a quiet
    moment, bundle seats drain and wake, blanks go
    (``motet.core.distributed.seats.roll``).
    """
    try:
        from motet.core.distributed.seats.lifecycle import get_lifecycle_service
        from motet.core.distributed.seats.roll import roll_pass

        from motet.core.distributed.seats.backends import Capability

        if Capability.HOST_OBSERVATION not in get_lifecycle_service()._backend.capabilities:
            return {"status": "skipped", "reason": "this lifecycle backend observes no host"}
        return {"status": "success", **roll_pass()}
    except Exception as e:
        logger.error("seat_roll_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}



@broker.task(
    task_name="imf.tenant_valkeys.answer",
    # A Valkey that stops answering stops its tenant's work: found inside a minute, restarted on the pass after.
    schedule=[{"interval": timedelta(seconds=30), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.tenant_valkeys.answer", ttl_seconds=900, saw=("checked", "not_running"))
def check_tenant_valkeys_answer() -> Dict[str, Any]:
    """Restart a running tenant Valkey that stopped answering (``tenant_valkeys.check_tenant_valkeys_answer``)."""
    try:
        from motet.core.distributed import tenant_valkeys

        return {"status": "success", **tenant_valkeys.check_tenant_valkeys_answer()}
    except Exception as e:
        logger.error("tenant_valkey_answer_check_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.tenant_valkeys.check",
    # A tenant Valkey's fill grows with its tenant's data: minutes, never seconds.
    schedule=[{"interval": timedelta(minutes=5), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.tenant_valkeys.check", ttl_seconds=1800,
              saw=("checked",), deferred=("waiting", "asleep"))
def check_tenant_valkeys() -> Dict[str, Any]:
    """Step each tenant Valkey up a class before it fills (``tenant_valkeys.check_tenant_valkeys``)."""
    try:
        from motet.core.distributed import tenant_valkeys

        return {"status": "success", **tenant_valkeys.check_tenant_valkeys()}
    except Exception as e:
        logger.error("tenant_valkey_check_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.tenant_valkeys.migrate_asleep",
    # A pass with no pending tenant is one read of the record; one with some holds up to K Valkeys awake.
    schedule=[{"interval": timedelta(minutes=1), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.tenant_valkeys.migrate_asleep", ttl_seconds=1800,
              saw=("tenants",), deferred=("skipped", "pending_tenants"))
def migrate_asleep_tenant_valkeys() -> Dict[str, Any]:
    """Catch up tenants whose Valkey slept through a stored-data migration run (``data_migrations.catch_up``)."""
    try:
        from motet.core.data_migrations.catch_up import migrate_asleep_pass
        from motet.core.data_migrations.record import PostgresDataMigrationRecord
        from motet.core.data_migrations.runner import stack_context
        from motet.core.distributed.tenant_valkey_sleep import sleep_enabled

        if not sleep_enabled():
            return {"status": "skipped", "reason": "tenant Valkeys do not sleep"}
        return migrate_asleep_pass(stack_context(), PostgresDataMigrationRecord())
    except Exception as e:
        logger.error("tenant_valkey_migrate_asleep_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}


@broker.task(
    task_name="imf.events.match",
    # The platform alone reads tenants' event streams and delivery state.
    schedule=[{"interval": timedelta(seconds=2), "labels": {"queue_name": _lifecycle_queue()}}],
)
@platform_job("imf.events.match", ttl_seconds=30,
              saw=("tenants",), deferred=("held",))
def match_events() -> Dict[str, Any]:
    """Match every tenant's new events to its bundles' event handlers and start the deliveries that may start."""
    try:
        from motet.core.event_handlers.delivery import match_once

        return match_once()
    except Exception as e:
        logger.error("event_match_failed", error=str(e), exc_info=True)
        return {"status": "error", "error": str(e)}
