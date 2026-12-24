"""
Motet - Distributed Concurrency Commands

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    Distributed concurrency command system for the Motet distributed framework.
    Provides unified distributed commands for concurrent execution including gather,
    dispatch, and map operations, plus Motet ``cmd:outcome`` fan-in.
    Gather/join results are returned in submission order (not completion order).
    Fan-out enqueues process-command jobs on Taskiq. Fan-in waits Motet
    result wakes and loads ``cmd:outcome``, which holds each child's result.
    Fan-in reads ``cmd:outcome`` first and only BLPOP-waits leftovers, so a
    missed result wake (Redis socket timeout on BLPOP) cannot hang a join whose
    children already stored envelopes. Leftover waits and outcome hydrates run
    concurrently via ``portal_run_many``. Composition does not subscribe to
    completion events.

Dependencies:
    - time: Timestamp and performance tracking
    - typing: Type hints and annotations
    - Distributed command system
    - Concurrency primitives and event system

Usage:
    from motet.core.commands.concurrency import GatherCommand

    # Gather results from multiple commands
    gather_command = GatherCommand(
        child_commands=[command1, command2, command3]
    )
    results = await gather_command.execute()

Notes:
    - Supports gather operations for collecting results from multiple commands
    - ``_route_children`` routes ``motet.dispatch``'s children in the caller
      (there is no dispatch coordinator command)
    - Provides map operations for parallel execution of similar commands. A
      map child carries the map's cancel scopes and user grant (the caller's),
      so its grant's root holds and cancelling the caller reaches it.
    - Gather/map fan-in waits Motet result wakes and loads hydrated ``cmd:outcome``,
      each under the child's own tenant and project (a platform gather may hold
      children for several tenants' seats; every other gather runs its children
      as itself, ``_deserialize_children``)
    - A child whose body failed (its wait outcome ``success``, its envelope
      ``error``) keeps its own error in the gather's result
    - Leftover child waits and outcome hydrates run concurrently
      (``portal_run_many``: portal gather, ``WorkerExecutor`` otherwise).
    - A child's outcome that is stored but does not decrypt
      (``RecordUnreadable``) fails the gather or map with that error; it is
      never read as "not finished" (which would wait out the timeout). An
      outage reading an outcome fails it the same way, as itself.
    - A gather, dispatch or map child that cannot be routed (a strict-routing
      child with no eligible worker, e.g. a reload pinned to a worker that is
      gone) fails on its own with a ``RoutingError`` result; it never falls
      back to a shared queue, and its siblings still run. A dispatch with no
      routable child raises in the caller (``CommandDispatchError``).
    - A product tenant's child with no worker is demand for a released seat:
      before it fails, the invoker's ``_wake_tenant_for`` (the wake a parked
      dispatch runs: the ensure of the seat ``tenant_wake.seat_to_wake``
      names, a hosted bundle's seat, the media seat, the device broker seat,
      else a Core seat) runs once per tenant and seat, and the children
      waiting on that seat are routed again. The fan-out holds its own slot through the wake and no lock.
    - While a fan-in waits, each child's worker is checked like a unary
      wait's: a child whose worker left routing before delivering it is
      pulled back and routed again (``redispatch``), away from that worker.
    - EventBus completion events are observability, not the composition join
    - Integrates with distributed worker routing and coordination
    - Supports comprehensive distributed concurrency management
"""


from __future__ import annotations

import functools
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Type

import structlog

from motet.core.distributed.worker_readiness import command_stream_for
from motet.core.workers.taskiq_app import enqueue_process_commands

from motet.core.commands.distributed import DistributedCommand
from motet.core.commands.response_models import child_command_envelope

from motet.core.commands.command_data_classes import GatherCommandData, MapCommandData
from motet.core.distributed.tenant_keys import normalize_tenant_id


logger = structlog.get_logger(__name__)

DEFAULT_JOIN_TIMEOUT_SECONDS = 600
GATHER_CHILD_OVERHEAD_SECONDS = 30
GATHER_PERSIST_SLACK_SECONDS = 15


def _safe_timeout_seconds(raw: Any, default: int = 0) -> int:
    try:
        value = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def join_timeout_seconds(
    *,
    requested: Optional[int],
    child_timeouts: Sequence[int],
    default: int = DEFAULT_JOIN_TIMEOUT_SECONDS,
) -> int:
    """Communicator limit for a gather/map parent.

    Must cover the longest child plus overhead, or the caller's requested
    budget, whichever is larger. Falls back to ``default`` when neither is set.
    """
    child_max = max((_safe_timeout_seconds(item) for item in child_timeouts), default=0)
    derived = child_max + GATHER_CHILD_OVERHEAD_SECONDS if child_max else 0
    requested_i = _safe_timeout_seconds(requested)
    return max(requested_i, derived) or default


def join_wait_timeout_seconds(
    *,
    own_timeout: Optional[int],
    child_max: int,
    default: int = DEFAULT_JOIN_TIMEOUT_SECONDS,
) -> float:
    """In-process fan-in budget: child wait, but leave slack to persist."""
    derived = (
        _safe_timeout_seconds(child_max) + GATHER_CHILD_OVERHEAD_SECONDS
        if _safe_timeout_seconds(child_max)
        else default
    )
    own = _safe_timeout_seconds(own_timeout, default)
    capped = max(1, own - GATHER_PERSIST_SLACK_SECONDS)
    return float(min(derived, capped))


def _tenant_has_seats(strict_reason: str) -> bool:
    """Whether the tenant a ``tenant_id=`` strict reason names has a compute domain, so a wake could serve it."""
    from motet.core.tenancy.tenant_domains import tenant_domain_is_enforced

    return bool(tenant_domain_is_enforced(strict_reason.split("=", 1)[1]))


def _get_strict_routing_reason(cmd: DistributedCommand) -> Optional[str]:
    """
    Determine whether a command requires strict worker routing.

    Strict routing means we must not fall back to generic queue routing because
    doing so could violate hard placement constraints.
    """
    context = getattr(cmd, "distributed_context", None)
    if not context:
        return None

    target_worker_id = getattr(context, "target_worker_id", None)
    if target_worker_id:
        return f"target_worker_id={target_worker_id}"

    # A product tenant's command never falls back to the shared queue: only
    # the platform worker reads it, so a fallback would run tenant work
    # outside the tenant's seats. (Its wake follows this reason.)
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    tenant_id = normalize_tenant_id(getattr(context, "tenant_id", None))
    if tenant_id and not is_platform_tenant_id(tenant_id):
        return f"tenant_id={tenant_id}"

    # Only the platform's core and MCP work may fall back to the shared
    # queue, which the platform worker reads.
    from motet.core.workers.components import CORE, MCP, command_component

    component = command_component(cmd)
    if component not in (CORE, MCP):
        return f"component={component}"

    return None


def _dispatch_signatures(signatures: Sequence[Any]) -> List[str]:
    """Fan-out process-command jobs and return waiter ids aligned with ``signatures``."""
    if not signatures:
        return []
    jobs: List[Dict[str, str]] = []
    for item in signatures:
        if isinstance(item, dict):
            jobs.append(
                {
                    "command_data": item["command_data"],
                    "queue_name": item.get("queue_name") or "command_processing",
                }
            )
        else:
            logger.warning(
                "gather_map_unknown_signature_type",
                signature_type=type(item).__name__,
            )
    waiter_ids = enqueue_process_commands(jobs)
    if len(waiter_ids) != len(signatures):
        logger.warning(
            "gather_map_waiter_id_count_mismatch",
            signature_count=len(signatures),
            waiter_count=len(waiter_ids),
        )
    return waiter_ids


def _unroutable_result(cmd: Any, task: Dict[str, Any]) -> Dict[str, Any]:
    """The result of a child the fan-out could not route: an error for it alone."""
    details: Dict[str, Any] = {"code": "no_eligible_worker"}
    if task.get("dispatch_error_code"):
        details["dispatch_error_code"] = task["dispatch_error_code"]
    return {
        "command_id": str(cmd.command_id),
        "command_type": cmd.get_command_type(),
        "status": "error",
        "result": None,
        "error": {"type": "RoutingError", "message": task["routing_error"], "details": details},
    }


def _route_child(
    cmd: DistributedCommand,
    worker_router: Optional[Any],
    *,
    log_prefix: str,
    direct_queue_for_target: bool = False,
) -> Dict[str, Any]:
    """One child's routed Taskiq job, or ``{"routing_error": ...}`` for a strict child with no worker.

    A strict child never falls back to the shared queue. A product tenant's
    child that found no worker also carries ``wake_on`` (the router's error):
    a released seat could serve it, so ``_wake_unroutable_children`` may wake
    one. ``direct_queue_for_target`` sends a pinned child that routing
    refused straight to its worker's queue (map's per-worker reloads).
    Raises when strict routing is needed and there is no router.
    """
    if not worker_router:
        strict_reason = _get_strict_routing_reason(cmd)
        if strict_reason:
            raise RuntimeError(
                "Strict routing required but WorkerRouter is unavailable "
                f"(reason={strict_reason})"
            )
        return {"command_data": cmd.serialize_for_transport(), "queue_name": "command_processing"}
    try:
        decision = worker_router.route_command(cmd)
    except Exception as e:
        strict_reason = _get_strict_routing_reason(cmd)
        if strict_reason:
            return {"routing_error": (
                "Strict routing required but routing failed with exception "
                f"(reason={strict_reason}): {e}")}
        logger.warning(
            f"{log_prefix}_child_routing_exception_fallback_default",
            child_command_id=cmd.command_id,
            child_command_type=cmd.get_command_type(),
            error=str(e),
            exc_info=True,
        )
        return {"command_data": cmd.serialize_for_transport(), "queue_name": "command_processing"}

    worker = decision.selected_worker
    if worker and worker.get("worker_id"):
        worker_id = worker["worker_id"]
        logger.debug(
            f"{log_prefix}_child_routed",
            child_command_id=cmd.command_id,
            child_command_type=cmd.get_command_type(),
            worker_id=worker_id,
            strategy_used=getattr(decision, "strategy_used", None),
        )
        return {"command_data": cmd.serialize_for_transport(target_worker_id=worker_id),
                "queue_name": command_stream_for(cmd, worker_id)}

    target_worker_id = getattr(getattr(cmd, "distributed_context", None), "target_worker_id", None)
    if direct_queue_for_target and target_worker_id:
        logger.warning(
            f"{log_prefix}_targeted_routing_miss_direct_queue_fallback",
            command_id=cmd.command_id,
            command_type=cmd.get_command_type(),
            target_worker_id=target_worker_id,
        )
        return {"command_data": cmd.serialize_for_transport(target_worker_id=target_worker_id),
                "queue_name": command_stream_for(cmd, target_worker_id)}

    strict_reason = _get_strict_routing_reason(cmd)
    if strict_reason:
        logger.error(
            f"{log_prefix}_child_routing_failed_strict",
            child_command_id=cmd.command_id,
            child_command_type=cmd.get_command_type(),
            strict_reason=strict_reason,
            error=decision.error,
        )
        task: Dict[str, Any] = {"routing_error": (
            "Strict routing required but no eligible worker found "
            f"(reason={strict_reason}, error={decision.error})")}
        if strict_reason.startswith("tenant_id=") and _tenant_has_seats(strict_reason):
            task["wake_on"] = str(decision.error or "No workers passed filtering")
        return task
    logger.warning(
        f"{log_prefix}_child_routing_failed_fallback_default",
        child_command_id=cmd.command_id,
        child_command_type=cmd.get_command_type(),
        error=decision.error,
    )
    return {"command_data": cmd.serialize_for_transport(), "queue_name": "command_processing"}


def _seat_waker() -> Any:
    """The invoker whose ``_wake_tenant_for`` is the wake a parked dispatch runs."""
    from motet.core.workers.invoker_context import get_distributed_invoker

    return get_distributed_invoker()


def _wake_key(cmd: DistributedCommand) -> Tuple[str, str]:
    """(tenant, seat) whose wake ``cmd`` needs (``tenant_wake.seat_to_wake``): children with one key share one wake."""
    from motet.core.workers.tenant_wake import seat_to_wake

    tenant_id = normalize_tenant_id(getattr(cmd.distributed_context, "tenant_id", ""))
    seat = seat_to_wake(cmd)
    return tenant_id, seat.key() if seat else ""


def _wake_unroutable_children(
    child_commands: Sequence[DistributedCommand],
    routed_tasks: List[Dict[str, Any]],
    route_again: Callable[[DistributedCommand], Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Wake the released seats that unroutable children need, then route those children again.

    The wake is the invoker's ``_wake_tenant_for`` (the ensure of the seat
    that serves the child's component: Core, media or a bundle's seat),
    run once per tenant and seat however many children wait on that seat,
    the seats side by side (``portal_run_many``), holding no lock. A child still unroutable after
    the wake keeps its routing error (``dispatch_error_code`` ``tenant_waking``);
    a wake that fails fails its children with the wake's own error
    (``tenant_wake_failed``). Siblings are untouched either way.
    """
    from motet.core.commands.public_errors import DispatchErrorCode

    waiting: Dict[Tuple[str, str], List[int]] = {}
    for index, task in enumerate(routed_tasks):
        if task.get("wake_on"):
            waiting.setdefault(_wake_key(child_commands[index]), []).append(index)
    waker = _seat_waker() if waiting else None
    wake = getattr(waker, "_wake_tenant_for", None)
    if waiting and wake is None:
        logger.warning("fan_out_wake_unavailable", invoker_type=type(waker).__name__, seats=len(waiting))
    elif waiting and wake is not None:
        seats = list(waiting.items())
        wake_seat: Callable[..., Any] = wake

        def _wake_one(first: int) -> bool:
            return bool(wake_seat(child_commands[first], None, routed_tasks[first]["wake_on"]))

        # Different seats wake side by side: each ensure takes its own seat's
        # lock, and the wake reads its tenant from the child, not the context.
        from motet.core.workers.sync_portal import portal_run_many

        outcomes = portal_run_many(_wake_one, [(indexes[0],) for _key, indexes in seats])
        for ((tenant_id, seat_key), indexes), outcome in zip(seats, outcomes):
            if isinstance(outcome, BaseException):
                code = getattr(outcome, "code", None) or DispatchErrorCode.TENANT_WAKE_FAILED.value
                detail = getattr(outcome, "detail", None) or str(outcome)
                logger.error("fan_out_wake_failed", tenant_id=tenant_id, seat=seat_key, children=len(indexes),
                             error=detail, error_type=type(outcome).__name__)
                for index in indexes:
                    routed_tasks[index] = {"routing_error": f"{routed_tasks[index]['routing_error']}; {detail}",
                                           "dispatch_error_code": code}
                continue
            if not outcome:
                continue
            logger.info("fan_out_children_rerouted_after_wake", tenant_id=tenant_id, seat=seat_key,
                        children=len(indexes))
            for index in indexes:
                task = route_again(child_commands[index])
                if "routing_error" in task:
                    task["dispatch_error_code"] = DispatchErrorCode.TENANT_WAKING.value
                routed_tasks[index] = task
    for task in routed_tasks:
        task.pop("wake_on", None)
    return routed_tasks


def _route_children(
    child_commands: Sequence[DistributedCommand],
    worker_router: Optional[Any],
    *,
    log_prefix: str,
    direct_queue_for_target: bool = False,
) -> List[Dict[str, Any]]:
    """Each child's routed job or routing error, after waking any released seat they need."""
    def route(cmd: DistributedCommand) -> Dict[str, Any]:
        return _route_child(cmd, worker_router, log_prefix=log_prefix,
                            direct_queue_for_target=direct_queue_for_target)

    return _wake_unroutable_children(child_commands, [route(cmd) for cmd in child_commands], route)


def _target_of(task: Any) -> Optional[str]:
    """The worker a routed task was queued for; None for a shared queue."""
    from motet.core.distributed.tenant_keys import parse_worker_stream

    queue = str(task.get("queue_name") or "") if isinstance(task, dict) else ""
    parsed = parse_worker_stream(queue)
    return parsed[1] if parsed else None


def _normalize_outcome_error(error: Any, error_type: Any = None) -> Dict[str, Any]:
    """A child's error as a dict; a text error keeps the outcome's ``error_type`` (``UserGrantRefused``, ...)."""
    if isinstance(error, dict):
        return error
    if error:
        return {
            "type": str(error_type) if error_type else "CommandExecutionError",
            "message": str(error),
            "details": {},
        }
    return {
        "type": "UnknownError",
        "message": "Command failed",
        "details": {},
    }


def map_wait_outcome_to_observer_result(
    *,
    command_id: str,
    command_type: str,
    wait_outcome: str,
    envelope: Any,
    cancelled_scope: Optional[str] = None,
) -> Dict[str, Any]:
    """Map Motet ``cmd:outcome`` + wait result onto gather/map aggregation envelopes.

    Outcomes use ``completed`` / ``error``; aggregation still expects
    ``success`` / ``error`` / ``timeout`` (issue #242).
    """
    if wait_outcome == "cancelled":
        return {
            "command_id": command_id,
            "command_type": command_type,
            "status": "error",
            "result": None,
            "error": {
                "type": "TaskCancelled",
                "message": "Task cancelled",
                "details": {
                    "code": "task_cancelled",
                    "cancelled_scope": cancelled_scope,
                },
            },
        }
    if wait_outcome == "reclaimed":
        return {
            "command_id": command_id,
            "command_type": command_type,
            "status": "error",
            "result": None,
            "error": {
                "type": "WorkerLeftRouting",
                "message": "The child's worker left routing before delivering it, and it could not be routed again",
                "details": {"code": "command_reclaimed"},
            },
        }
    if wait_outcome == "timeout":
        return {
            "command_id": command_id,
            "command_type": command_type,
            "status": "timeout",
            "result": None,
            "error": {"message": "Command did not complete within timeout"},
        }
    if not isinstance(envelope, dict):
        return {
            "command_id": command_id,
            "command_type": command_type,
            "status": "timeout",
            "result": None,
            "error": {
                "message": "No Motet wait outcome received for child command"
            },
        }

    envelope_status = envelope.get("status")
    command_type_out = str(envelope.get("command_type") or command_type)
    if envelope_status == "error":
        return {
            "command_id": command_id,
            "command_type": command_type_out,
            "status": "error",
            "result": envelope.get("result"),
            "error": _normalize_outcome_error(envelope.get("error"), envelope.get("error_type")),
            "execution_time_ms": envelope.get("execution_time_ms"),
            "worker_id": envelope.get("worker_id"),
        }
    # ``completed`` (and any other non-error envelope) → observer ``success``
    return {
        "command_id": command_id,
        "command_type": command_type_out,
        "status": "success",
        "result": envelope.get("result"),
        "error": envelope.get("error"),
        "execution_time_ms": envelope.get("execution_time_ms"),
        "worker_id": envelope.get("worker_id"),
    }


def collect_child_wait_results(
    *,
    task_id: Optional[str],
    child_commands: Sequence[DistributedCommand],
    waiter_ids: Sequence[str],
    timeout_seconds: float,
    cancel_scopes: Optional[Sequence[str]] = None,
    tenant_id: Optional[str] = None,
    project_id: Optional[str] = None,
    targets: Optional[Sequence[Optional[str]]] = None,
    redispatch: Optional[Callable[[DistributedCommand, Optional[str]], Tuple[str, Optional[str]]]] = None,
) -> List[Dict[str, Any]]:
    """Load hydrated ``cmd:outcome`` in order; BLPOP-wait only leftovers.

    Children that already stored an envelope are complete even if the result
    wake was missed (Redis TLS BLPOP socket timeouts). Wait only the ones
    that have no envelope yet, then hydrate timed-out leftovers again.

    ``targets`` names each child's worker (None: a shared queue). A child
    whose worker left routing before delivering it is pulled back and, with
    ``redispatch(child, gone_worker) -> (waiter_id, worker_id)``, routed
    again, up to ``MAX_RECLAIM_REROUTES`` times.
    """
    from motet.core.distributed.redis_command_data_manager import (
        get_redis_command_data_manager,
    )
    from motet.core.distributed.task_control import (
        CommandWaitResult,
        wait_for_command_outcomes,
    )

    children = list(child_commands)
    ids = list(waiter_ids)
    manager = get_redis_command_data_manager()
    command_ids = [
        str(getattr(cmd, "command_id", "") or "") for cmd in children
    ]
    # A child's outcome is stored (and its AAD bound) under the child's own
    # tenant and project: the platform's children for a tenant's seats (bundle
    # reloads) run under that tenant, and a pre-built child keeps its motet.
    scope_for = {
        cid: (
            str(getattr(getattr(cmd, "distributed_context", None), "tenant_id", "") or ""),
            str(getattr(getattr(cmd, "distributed_context", None), "project_id", "") or ""),
        )
        for cid, cmd in zip(command_ids, children) if cid
    }
    envelopes = _retrieve_wait_envelopes(
        manager,
        [cid for cid in command_ids if cid],
        tenant_id=tenant_id,
        project_id=project_id,
        scope_for=scope_for,
    )

    waited: Dict[str, Any] = {}
    leftover_ids: List[str] = []
    leftover_command_ids: List[str] = []
    for index, _cmd in enumerate(children):
        command_id = command_ids[index] if index < len(command_ids) else ""
        wid = ids[index] if index < len(ids) else ""
        if command_id and envelopes.get(command_id) is not None:
            if wid:
                waited[wid] = CommandWaitResult("completed")
            continue
        if wid:
            leftover_ids.append(wid)
            if command_id:
                leftover_command_ids.append(command_id)

    if leftover_ids:
        from motet.core.workers.command_executor import MAX_RECLAIM_REROUTES
        from motet.core.distributed.command_reclaim import reclaim_if_unroutable, target_check_seconds

        target_of = {ids[i]: (targets[i] if targets and i < len(targets) else None) for i in range(len(ids)) if ids[i]}
        child_of = {ids[i]: children[i] for i in range(min(len(ids), len(children))) if ids[i]}
        deadline = time.time() + max(0.0, float(timeout_seconds))
        pending = list(leftover_ids)
        for attempt in range(MAX_RECLAIM_REROUTES + 1):
            watches: Dict[str, Callable[[], Optional[str]]] = {
                wid: functools.partial(reclaim_if_unroutable, target_of.get(wid), wid)
                for wid in pending if target_of.get(wid)
            }
            waited.update(
                wait_for_command_outcomes(
                    task_id,
                    pending,
                    timeout_seconds=max(0.0, deadline - time.time()),
                    cancel_scopes=cancel_scopes,
                    tenant_id=tenant_id,
                    watches=watches,
                    watch_every_seconds=target_check_seconds(),
                )
            )
            reclaimed = [wid for wid in pending if getattr(waited.get(wid), "outcome", None) == "reclaimed"]
            if not reclaimed or redispatch is None or attempt == MAX_RECLAIM_REROUTES:
                break
            pending = []
            for old_wid in reclaimed:
                child = child_of[old_wid]
                try:
                    new_wid, new_target = redispatch(child, target_of.get(old_wid))
                except Exception as exc:
                    logger.warning("gather_child_redispatch_failed", command_id=getattr(child, "command_id", None),
                                   error=str(exc))
                    continue
                index = ids.index(old_wid)
                ids[index] = new_wid
                target_of[new_wid] = new_target
                child_of[new_wid] = child
                waited.pop(old_wid, None)
                pending.append(new_wid)
            if not pending:
                break
        if leftover_command_ids:
            envelopes.update(
                _retrieve_wait_envelopes(
                    manager,
                    leftover_command_ids,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    scope_for=scope_for,
                )
            )
            # The wake said the child finished, yet nothing is stored: that is
            # the one miss a caller needs to hear about.
            wid_of = {command_ids[i]: ids[i] for i in range(min(len(command_ids), len(ids))) if command_ids[i]}
            for command_id in leftover_command_ids:
                wait = waited.get(wid_of.get(command_id, ""))
                if envelopes.get(command_id) is None and getattr(wait, "outcome", None) == "completed":
                    logger.warning("gather_map_wait_outcome_missing", command_id=command_id)

    collected: List[Dict[str, Any]] = []
    for index, cmd in enumerate(children):
        command_id = command_ids[index] if index < len(command_ids) else ""
        command_type = (
            cmd.get_command_type()
            if hasattr(cmd, "get_command_type")
            else "unknown"
        )
        wid = ids[index] if index < len(ids) else ""
        wait = waited.get(wid) if wid else None
        wait_outcome = wait.outcome if wait is not None else "timeout"
        cancelled_scope = wait.cancelled_scope if wait is not None else None
        envelope = envelopes.get(command_id) if command_id else None
        if envelope is not None and wait_outcome != "cancelled":
            wait_outcome = "completed"
        collected.append(
            map_wait_outcome_to_observer_result(
                command_id=command_id,
                command_type=command_type,
                wait_outcome=wait_outcome,
                envelope=envelope if wait_outcome == "completed" else None,
                cancelled_scope=cancelled_scope,
            )
        )
    return collected


def _retrieve_one_wait_envelope(
    manager: Any,
    command_id: str,
    tenant_id: Optional[str],
    project_id: Optional[str],
) -> Any:
    """A child's hydrated ``cmd:outcome``, or None when it has stored none.

    Absence is the normal answer for a child that has not finished (the look
    before the wait) or that timed out (the look after it). An outcome that
    is stored but does not open raises ``RecordUnreadable`` and fails the
    waiting command: the child ran, and reading it as "not finished" would
    wait it out and report a timeout. An outage raises as itself.
    """
    return manager.find_command_wait_outcome(command_id, tenant_id=tenant_id, project_id=project_id)


def _retrieve_wait_envelopes(
    manager: Any,
    command_ids: Sequence[str],
    *,
    tenant_id: Optional[str],
    project_id: Optional[str],
    scope_for: Optional[Dict[str, Tuple[str, str]]] = None,
) -> Dict[str, Any]:
    """Load hydrated ``cmd:outcome`` bodies; concurrent when more than one.

    ``scope_for`` names each child's own (tenant, project); the outcome is
    read under it, falling back to the caller's.
    """
    scope_for = scope_for or {}
    unique_ids = list(dict.fromkeys(cid for cid in command_ids if cid))
    if not unique_ids:
        return {}
    calls = []
    for command_id in unique_ids:
        child_tenant, child_motet = scope_for.get(command_id, ("", ""))
        calls.append((manager, command_id, child_tenant or tenant_id, child_motet or project_id))
    if len(calls) == 1:
        return {unique_ids[0]: _retrieve_one_wait_envelope(*calls[0])}

    from motet.core.workers.sync_portal import portal_run_many

    envelopes: Dict[str, Any] = {}
    for command_id, part in zip(unique_ids, portal_run_many(_retrieve_one_wait_envelope, calls)):
        if isinstance(part, BaseException):
            # An unreadable outcome or an outage fails the wait, never reads as "not finished".
            logger.error("gather_map_wait_outcome_read_failed", command_id=command_id,
                         error=str(part), error_type=type(part).__name__)
            raise part
        envelopes[command_id] = part
    return envelopes


def _deserialize_children(
    serialized: List[str], parent: DistributedCommand, failure_event: str
) -> List[DistributedCommand]:
    """Rebuild child commands from their transport JSON, each under ``parent`` and run for whom it runs.

    The parent link puts the children under the gather in Task Flow. A child
    takes the gather's organization, project, person and user grant, whatever
    its serialized form says: a gather never runs work as anyone else. Only a
    gather the platform sends under its own tenant keeps each child's, which
    may be different tenants' seats. A child that does not deserialize is
    logged under ``failure_event`` and skipped.
    """
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    own = parent.distributed_context
    keeps_identity = is_platform_tenant_id(own.tenant_id)
    children: List[DistributedCommand] = []
    for cmd_json_string in serialized:
        try:
            cmd = DistributedCommand.deserialize_from_transport(cmd_json_string)
            cmd.distributed_context.parent_command_id = parent.command_id
            if not keeps_identity:
                for field in ("tenant_id", "project_id", "principal_id", "user_grant"):
                    setattr(cmd.distributed_context, field, getattr(own, field))
            children.append(cmd)
        except Exception as e:
            logger.warning(failure_event, error=str(e), exc_info=True)
    return children


class GatherCommand(DistributedCommand):
    """Execute multiple commands in parallel and wait for all results (fan-out/fan-in join)."""
    
    def _get_default_timeout(self) -> int:
        """Default timeout for group execution (child max + overhead, else 600s)."""
        return DEFAULT_JOIN_TIMEOUT_SECONDS
    
    def _setup_command_specifics(self):
        """Setup command-specific configuration."""
    
    @classmethod
    def _get_data_class(cls) -> Type[GatherCommandData]:
        """Return the data class for this command."""
        return GatherCommandData
    
    def get_command_type(self) -> str:
        """Return the command type identifier."""
        return "core.gather"
    
    def _do_execute(self, worker_context: Dict[str, Any]) -> Dict[str, Any]:
        """
        Execute child commands in parallel using Taskiq enqueue.
        
        Args:
            worker_context: Worker execution context
            
        Returns:
            ADR-0029 compliant response with aggregated results
        """
        start_time = time.time()
        
        # Store worker ID for metadata (ADR-0029)
        self._worker_id = worker_context.get("worker_id")
        
        try:
            # Deserialize child commands from command data
            child_commands = self._deserialize_child_commands(worker_context)
            
            if not child_commands:
                execution_time_ms = (time.time() - start_time) * 1000
                return self._create_success_response(
                    data={
                        "results": [],
                        "total_commands": 0,
                        "successful": 0,
                        "failed": 0,
                        "aggregation_strategy": self.data.aggregation_strategy
                    },
                    execution_time_ms=execution_time_ms,
                    warnings=["No child commands provided"]
                )
            
            logger.debug(
                "gather_command_start",
                command_id=self.command_id,
                child_count=len(child_commands),
                aggregation_strategy=self.data.aggregation_strategy,
                fail_fast=self.data.fail_fast,
            )
            
            # Get worker router from context for intelligent routing
            worker_router = worker_context.get('worker_router')
            if not worker_router:
                logger.warning(
                    "gather_command_no_worker_router_fallback_basic_routing",
                    command_id=self.command_id,
                )
                # Fallback to default Taskiq routing
                worker_router = None
            
            # Route each child command through WorkerRouter (by its component)
            routed_tasks = self._create_routed_tasks(child_commands, worker_router)
            # A child that could not be routed fails on its own; the rest run.
            unroutable: Dict[str, Dict[str, Any]] = {
                str(cmd.command_id): _unroutable_result(cmd, task)
                for cmd, task in zip(child_commands, routed_tasks) if "routing_error" in task
            }
            all_children = child_commands
            if unroutable:
                keep = [i for i, task in enumerate(routed_tasks) if "routing_error" not in task]
                child_commands = [child_commands[i] for i in keep]
                routed_tasks = [routed_tasks[i] for i in keep]
            targets = [_target_of(task) for task in routed_tasks]
            redispatch = (lambda child, gone: self._redispatch(child, gone, worker_router)) if worker_router else None

            ctx = self.distributed_context
            child_max = max(
                (
                    _safe_timeout_seconds(cmd.distributed_context.timeout_seconds)
                    for cmd in child_commands
                ),
                default=0,
            )
            max_timeout = join_wait_timeout_seconds(
                own_timeout=getattr(ctx, "timeout_seconds", None),
                child_max=child_max,
                default=self._get_default_timeout(),
            )

            total_children = len(child_commands)
            max_parallel = self.data.max_parallel

            if max_parallel is not None:
                try:
                    max_parallel = int(max_parallel)
                except (TypeError, ValueError, OverflowError):
                    max_parallel = None
            if max_parallel is not None and max_parallel < 1:
                max_parallel = None
            cancel_scopes = getattr(ctx, "cancel_scopes", None)
            tenant_id = getattr(ctx, "tenant_id", None)
            project_id = getattr(ctx, "project_id", None)
            task_id = getattr(ctx, "task_id", None)
            results_by_id: Dict[str, Dict[str, Any]] = dict(unroutable)
            deadline = time.time() + float(max_timeout)

            # group() is fan-out only; fan-in is Motet cmd:outcome (#242).
            if max_parallel is None or max_parallel >= total_children:
                waiter_ids = _dispatch_signatures(routed_tasks)
                chunk_results = collect_child_wait_results(
                    task_id=task_id,
                    child_commands=child_commands,
                    waiter_ids=waiter_ids,
                    timeout_seconds=max(0.0, deadline - time.time()),
                    cancel_scopes=cancel_scopes,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    targets=targets,
                    redispatch=redispatch,
                )
                for item in chunk_results:
                    cmd_id = item.get("command_id")
                    if cmd_id:
                        results_by_id[str(cmd_id)] = item
            else:
                logger.debug(
                    "gather_command_chunked_dispatch_start",
                    command_id=self.command_id,
                    child_count=total_children,
                    max_parallel=max_parallel,
                    timeout_seconds=max_timeout,
                )
                for start_idx in range(0, total_children, max_parallel):
                    end_idx = min(start_idx + max_parallel, total_children)
                    chunk_cmds = child_commands[start_idx:end_idx]
                    waiter_ids = _dispatch_signatures(routed_tasks[start_idx:end_idx])
                    remaining = max(0.0, deadline - time.time())
                    chunk_results = collect_child_wait_results(
                        task_id=task_id,
                        child_commands=chunk_cmds,
                        waiter_ids=waiter_ids,
                        timeout_seconds=remaining,
                        cancel_scopes=cancel_scopes,
                        tenant_id=tenant_id,
                        project_id=project_id,
                        targets=targets[start_idx:end_idx],
                        redispatch=redispatch,
                    )
                    timed_out = False
                    for item in chunk_results:
                        cmd_id = item.get("command_id")
                        if cmd_id:
                            results_by_id[str(cmd_id)] = item
                        if item.get("status") == "timeout":
                            timed_out = True
                    if timed_out:
                        logger.warning(
                            "gather_command_timeout_partial_results",
                            command_id=self.command_id,
                            timeout_seconds=max_timeout,
                            completed_count=len(results_by_id),
                            total_count=total_children,
                        )
                        break

            logger.debug(
                "gather_command_dispatched_waiting",
                command_id=self.command_id,
                child_count=total_children,
                max_parallel=max_parallel,
            )

            child_commands = all_children
            results = []
            for cmd in child_commands:
                cmd_id = str(cmd.command_id)
                if cmd_id in results_by_id:
                    results.append(results_by_id[cmd_id])
                else:
                    results.append({
                        "command_id": cmd_id,
                        "status": "timeout",
                        "error": {"message": "Command did not complete within timeout"},
                    })

            if any(item.get("status") == "timeout" for item in results):
                logger.warning(
                    "gather_command_timeout_partial_results",
                    command_id=self.command_id,
                    timeout_seconds=max_timeout,
                )

            # Aggregate results based on strategy
            aggregated = self._aggregate_results(
                results=results,
                child_commands=child_commands,
                strategy=self.data.aggregation_strategy
            )
            
            # Calculate execution metrics
            execution_time_ms = (time.time() - start_time) * 1000
            
            # Determine if this was a success or partial success
            if aggregated["failed"] == 0:
                # All commands succeeded
                return self._create_success_response(
                    data=aggregated,
                    execution_time_ms=execution_time_ms
                )
            elif aggregated["successful"] > 0:
                # Some succeeded, some failed
                return self._create_partial_success_response(
                    data=aggregated,
                    error={
                        "type": "PartialGroupFailure",
                        "message": f"{aggregated['failed']} of {aggregated['total_commands']} commands failed",
                        "details": {
                            "failed_commands": aggregated.get("failed_commands", [])
                        },
                        "recoverable": True,
                        "retry_recommended": False
                    },
                    execution_time_ms=execution_time_ms
                )
            else:
                # All commands failed
                return self._create_error_response(
                    error=Exception(f"All {aggregated['total_commands']} commands failed"),
                    execution_time_ms=execution_time_ms,
                    details={
                        "failed_commands": aggregated.get("failed_commands", [])
                    }
                )
            
        except Exception as e:
            execution_time_ms = (time.time() - start_time) * 1000
            logger.error(
                "gather_command_failed",
                command_id=self.command_id,
                error=str(e),
                exc_info=True,
            )
            return self._create_error_response(
                error=e,
                execution_time_ms=execution_time_ms
            )
    
    def _redispatch(self, child: DistributedCommand, gone: Optional[str], worker_router: Any) -> Tuple[str, Optional[str]]:
        """Route a reclaimed child again away from ``gone`` and enqueue it; (waiter id, worker id)."""
        from motet.core.distributed.command_reclaim import avoiding

        with avoiding(child, gone):
            (task,) = self._create_routed_tasks([child], worker_router)
        if "routing_error" in task:
            raise RuntimeError(task["routing_error"])
        (waiter_id,) = _dispatch_signatures([task])
        logger.info("gather_child_rerouted", command_id=child.command_id, from_worker=gone, to_worker=_target_of(task))
        return waiter_id, _target_of(task)

    def _create_routed_tasks(
        self,
        child_commands: List[DistributedCommand],
        worker_router: Optional[Any]
    ) -> List[Any]:
        """
        Route each child through the WorkerRouter; a job per child, or its routing error.

        A strict child with no eligible worker gets ``{"routing_error": ...}``
        and fails on its own. A product tenant's child whose seat is released
        wakes it first (once per seat) and is routed again
        (``_wake_unroutable_children``).
        """
        return _route_children(child_commands, worker_router, log_prefix="gather_command")

    def _deserialize_child_commands(self, worker_context: Dict[str, Any]) -> List[DistributedCommand]:
        """The child commands in ``self.data.commands``, each parented to this gather."""
        return _deserialize_children(self.data.commands, self, "gather_command_child_deserialize_failed")
    
    def _aggregate_results(
        self,
        results: List[Dict[str, Any]],
        child_commands: List[DistributedCommand],
        strategy: str
    ) -> Dict[str, Any]:
        """
        Aggregate results from parallel command execution.
        
        Args:
            results: List of command results (worker envelopes)
            child_commands: Original child commands
            strategy: Aggregation strategy; ``all_results`` is the one strategy,
                and any value aggregates that way

        Returns:
            Aggregated result data
        """
        return self._aggregate_all_results(results, child_commands)
    
    def _aggregate_all_results(
        self,
        results: List[Dict[str, Any]],
        child_commands: List[DistributedCommand]
    ) -> Dict[str, Any]:
        """
        Aggregate all results (default strategy).
        
        Emits one entry per child in **submission order** so ``motet.join()``
        positional unpacking matches the input list. Results are keyed by
        ``command_id`` first so scrambled completion order cannot reorder them.

        Wait-envelope format (mapped from ``cmd:outcome``):
        {
            "command_id": ...,
            "command_type": ...,
            "status": "success" | "error" | "timeout",
            "result": {...},  # ADR-0029 command response
            "error": {...},
            "worker_id": ...
        }
        """
        by_command_id: Dict[str, Dict[str, Any]] = {}
        for outcome in results:
            if isinstance(outcome, dict):
                cmd_id = outcome.get("command_id")
                if cmd_id:
                    by_command_id[cmd_id] = outcome

        ordered_results: List[Dict[str, Any]] = []
        failed_results: List[Dict[str, Any]] = []

        for cmd in child_commands:
            cmd_id = cmd.command_id
            cmd_type = cmd.get_command_type()
            result = by_command_id.get(cmd_id)

            if result is None:
                failure = child_command_envelope(
                    command_id=cmd_id,
                    command_type=cmd_type,
                    error={
                        "type": "MissingResult",
                        "message": "No Motet wait outcome received for child command",
                        "details": {},
                    },
                )
                ordered_results.append(failure)
                failed_results.append(failure)
                continue

            if not isinstance(result, dict):
                failure = child_command_envelope(
                    command_id=cmd_id,
                    command_type=cmd_type,
                    error={
                        "type": "InvalidResultType",
                        "message": f"Expected dict, got {type(result).__name__}",
                        "details": {},
                    },
                )
                ordered_results.append(failure)
                failed_results.append(failure)
                continue

            status = result.get("status")
            # Prefer observer command_type when present; fall back to deserialized child.
            result_cmd_type = result.get("command_type") or cmd_type

            if status == "success":
                command_response = result.get("result", {})
                if isinstance(command_response, dict) and command_response.get("status") == "success":
                    child_meta = command_response.get("metadata")
                    ordered_results.append(
                        child_command_envelope(
                            command_id=cmd_id,
                            command_type=result_cmd_type,
                            data=command_response.get("data"),
                            metadata=child_meta if isinstance(child_meta, dict) else None,
                            warnings=command_response.get("warnings")
                            if isinstance(command_response.get("warnings"), list)
                            else None,
                        )
                    )
                else:
                    # The command ran and its body failed: the wait outcome says
                    # success, the command's own envelope carries the error.
                    child_error = (
                        command_response.get("error")
                        if isinstance(command_response, dict)
                        and command_response.get("status") == "error"
                        else None
                    )
                    if not (isinstance(child_error, dict) and child_error.get("message")):
                        child_error = {
                            "type": "InvalidCommandResponse",
                            "message": "Success status but invalid command response format",
                            "details": {"response": command_response},
                        }
                    failure = child_command_envelope(
                        command_id=cmd_id,
                        command_type=result_cmd_type,
                        error=child_error,
                    )
                    ordered_results.append(failure)
                    failed_results.append(failure)
            elif status in ["error", "timeout"]:
                err = result.get("error") or {
                    "type": "UnknownError",
                    "message": f"Command failed with status: {status}",
                    "details": {},
                }
                if not isinstance(err, dict):
                    err = {
                        "type": "UnknownError",
                        "message": str(err),
                        "details": {},
                    }
                failure = child_command_envelope(
                    command_id=cmd_id,
                    command_type=result_cmd_type,
                    error=err,
                )
                ordered_results.append(failure)
                failed_results.append(failure)
            else:
                failure = child_command_envelope(
                    command_id=cmd_id,
                    command_type=result_cmd_type,
                    error={
                        "type": "UnknownStatus",
                        "message": f"Unknown status: {status}",
                        "details": result,
                    },
                )
                ordered_results.append(failure)
                failed_results.append(failure)

        successful_count = len(ordered_results) - len(failed_results)
        return {
            # Authoritative in-order list: result[i] matches child_commands[i]
            "results": ordered_results,
            "failed_commands": failed_results,
            "total_commands": len(child_commands),
            "successful": successful_count,
            "failed": len(failed_results),
            "aggregation_strategy": "all_results",
        }
    
    @classmethod
    def create(
        cls,
        commands: List[DistributedCommand],
        aggregation_strategy: str = "all_results",
        fail_fast: bool = False,
        max_parallel: Optional[int] = None,
        **kwargs
    ) -> 'GatherCommand':
        """
        Convenience factory method to create a GatherCommand.
        
        Args:
            commands: List of DistributedCommand instances to execute in parallel
            aggregation_strategy: How to aggregate results ("all_results")
            fail_fast: Stop on first failure
            max_parallel: Limit concurrent execution
            **kwargs: Additional command parameters (timeout_seconds, metadata, etc.)
            
        Returns:
            GatherCommand instance
        """
        # Serialize commands to JSON strings for transport
        # Note: serialize_for_transport() already returns JSON strings
        serialized_commands = [
            cmd.serialize_for_transport() 
            for cmd in commands
        ]
        
        # Create command data
        data = GatherCommandData(
            commands=serialized_commands,
            aggregation_strategy=aggregation_strategy,
            fail_fast=fail_fast,
            max_parallel=max_parallel
        )
        
        # Ensure task_id is provided
        if 'task_id' not in kwargs:
            # Generate a UUID without prefix
            import uuid
            kwargs['task_id'] = str(uuid.uuid4())

        kwargs["timeout_seconds"] = join_timeout_seconds(
            requested=kwargs.get("timeout_seconds"),
            child_timeouts=[
                _safe_timeout_seconds(
                    getattr(getattr(cmd, "distributed_context", None), "timeout_seconds", None)
                )
                for cmd in commands
            ],
            default=DEFAULT_JOIN_TIMEOUT_SECONDS,
        )
        
        # Create and return GatherCommand
        return cls(task_id=kwargs.pop('task_id'), data=data, **kwargs)


class MapCommand(DistributedCommand):
    """Batch-map the same command across many inputs in parallel (map-reduce style apply)."""
    
    def __init__(
        self,
        task_id: str,
        data: MapCommandData,
        conversation_id: str = "",
        tenant_id: str = "",
        principal_id: str = "",
        parent_command_id: Optional[str] = None,
        command_id: Optional[str] = None,  # Accept command_id for deserialization
        metadata: Optional[Dict[str, Any]] = None,
        timeout_seconds: Optional[int] = None,
        **kwargs  # Accept all other distributed kwargs (trace_id, parent_span_id, etc.)
    ):
        # Filter out None values before passing to parent __init__
        init_kwargs: Dict[str, Any] = {
            'task_id': task_id,
            'data': data,
            'conversation_id': conversation_id,
            'tenant_id': tenant_id,
            'principal_id': principal_id,
        }
        
        # Pass command_id to parent if provided (for deserialization)
        if command_id is not None:
            init_kwargs['command_id'] = command_id
        
        if parent_command_id is not None:
            init_kwargs['parent_command_id'] = parent_command_id
        if metadata is not None:
            init_kwargs['metadata'] = metadata
        if timeout_seconds is not None:
            init_kwargs['timeout_seconds'] = timeout_seconds
        
        # Pass through any additional distributed kwargs (trace_id, parent_span_id, etc.)
        init_kwargs.update(kwargs)
        
        super().__init__(**init_kwargs)
        
    
    @classmethod
    def _get_data_class(cls) -> Type[MapCommandData]:
        """Return the data class for this command."""
        return MapCommandData
    
    def get_command_type(self) -> str:
        """Return the command type identifier."""
        return "core.map"
    
    def _do_execute(self, worker_context: Dict[str, Any]) -> Dict[str, Any]:
        """
        Execute same command type across multiple inputs (batch processing).
        
        Uses Motet ``cmd:outcome`` waits for fan-in (issue #242).
        
        Args:
            worker_context: Worker execution context
            
        Returns:
            ADR-0029 compliant response with aggregated batch results
        """
        start_time = time.time()
        
        # Store worker ID for metadata (ADR-0029)
        self._worker_id = worker_context.get("worker_id")
        
        try:
            # Create command instances from template + inputs
            command_instances = self._create_command_instances()
            
            if not command_instances:
                execution_time_ms = (time.time() - start_time) * 1000
                return self._create_success_response(
                    data={
                        "results": [],
                        "total_inputs": 0,
                        "successful": 0,
                        "failed": 0
                    },
                    execution_time_ms=execution_time_ms,
                    warnings=["No inputs provided for batch processing"]
                )
            
            logger.debug(
                "map_command_start",
                command_id=self.command_id,
                target_command_type=self.data.command_type,
                instance_count=len(command_instances),
            )
            
            # Preserve input order so callers (e.g. publish_bundle) can match results[i] to live_workers[i]
            ordered_command_ids = [cmd.command_id for cmd in command_instances]

            worker_router = worker_context.get('worker_router')
            if not worker_router:
                logger.warning(
                    "map_command_no_worker_router_fallback_basic_routing",
                    command_id=self.command_id,
                )
                worker_router = None

            routed_tasks = self._create_routed_tasks(command_instances, worker_router)
            # An instance that could not be routed fails on its own; the rest run.
            completed_commands: Dict[str, Dict[str, Any]] = {
                str(cmd.command_id): _unroutable_result(cmd, task)
                for cmd, task in zip(command_instances, routed_tasks) if "routing_error" in task
            }
            all_instance_count = len(command_instances)
            if completed_commands:
                keep = [i for i, task in enumerate(routed_tasks) if "routing_error" not in task]
                command_instances = [command_instances[i] for i in keep]
                routed_tasks = [routed_tasks[i] for i in keep]

            total_instances = len(command_instances)
            batch_size = self.data.batch_size
            if batch_size is None:
                batch_size = getattr(self.data, "max_parallel", None)

            timeout = join_wait_timeout_seconds(
                own_timeout=self.distributed_context.timeout_seconds,
                child_max=_safe_timeout_seconds(self.distributed_context.timeout_seconds),
                default=DEFAULT_JOIN_TIMEOUT_SECONDS,
            )
            if batch_size is not None:
                try:
                    batch_size = int(batch_size)
                except (TypeError, ValueError, OverflowError):
                    batch_size = None
            if batch_size is not None and batch_size < 1:
                batch_size = None

            ctx = self.distributed_context
            cancel_scopes = getattr(ctx, "cancel_scopes", None)
            tenant_id = getattr(ctx, "tenant_id", None)
            project_id = getattr(ctx, "project_id", None)
            task_id = getattr(ctx, "task_id", None)
            deadline = time.time() + float(timeout)

            def _ingest(chunk_cmds: List[DistributedCommand], chunk_waiters: List[str]) -> bool:
                remaining = max(0.0, deadline - time.time())
                chunk_results = collect_child_wait_results(
                    task_id=task_id,
                    child_commands=chunk_cmds,
                    waiter_ids=chunk_waiters,
                    timeout_seconds=remaining,
                    cancel_scopes=cancel_scopes,
                    tenant_id=tenant_id,
                    project_id=project_id,
                )
                timed_out = False
                for item in chunk_results:
                    cmd_id = item.get("command_id")
                    if cmd_id:
                        completed_commands[str(cmd_id)] = item
                    if item.get("status") == "timeout":
                        timed_out = True
                return not timed_out

            if not command_instances:
                ok = True
            elif batch_size is None or batch_size >= total_instances:
                waiter_ids = _dispatch_signatures(routed_tasks)
                ok = _ingest(command_instances, waiter_ids)
            else:
                logger.debug(
                    "map_command_chunked_dispatch_start",
                    command_id=self.command_id,
                    instance_count=total_instances,
                    batch_size=batch_size,
                    timeout_seconds=timeout,
                )
                ok = True
                for start_idx in range(0, total_instances, batch_size):
                    end_idx = min(start_idx + batch_size, total_instances)
                    waiter_ids = _dispatch_signatures(routed_tasks[start_idx:end_idx])
                    if not _ingest(command_instances[start_idx:end_idx], waiter_ids):
                        ok = False
                        break

            logger.debug(
                "map_command_waiting_for_completion",
                command_id=self.command_id,
                instance_count=len(command_instances),
                timeout_seconds=timeout,
            )

            if not ok or len(completed_commands) < all_instance_count:
                execution_time_ms = (time.time() - start_time) * 1000
                finished = sum(1 for item in completed_commands.values() if item.get("status") != "timeout")
                return self._create_error_response(
                    error=TimeoutError(
                        f"MapCommand timed out after {timeout}s waiting for batch completion "
                        f"(finished={finished}/{all_instance_count})"
                    ),
                    execution_time_ms=execution_time_ms,
                )

            aggregated_result = self._aggregate_batch_results(
                completed_commands,
                ordered_command_ids=ordered_command_ids,
            )
            execution_time_ms = (time.time() - start_time) * 1000

            logger.debug(
                "map_command_completed",
                command_id=self.command_id,
                execution_time_ms=execution_time_ms,
                successful=aggregated_result.get("data", {}).get("successful"),
                total_inputs=aggregated_result.get("data", {}).get("total_inputs"),
            )

            aggregated_result['metadata']['execution_time_ms'] = execution_time_ms
            aggregated_result['metadata']['command_id'] = self.command_id
            aggregated_result['metadata']['command_type'] = 'map'
            aggregated_result['metadata']['worker_id'] = self._worker_id

            return aggregated_result

        except Exception as e:
            execution_time_ms = (time.time() - start_time) * 1000
            logger.error(
                "map_command_failed",
                command_id=self.command_id,
                error=str(e),
                exc_info=True,
            )
            
            return self._create_error_response(
                error=e,
                execution_time_ms=execution_time_ms
            )
    
    def _create_command_instances(self) -> List[DistributedCommand]:
        """
        Create command instances from template + inputs.
        
        Instantiates N commands of the same type with different data inputs.
        
        Returns:
            List of DistributedCommand instances
        """
        from motet.core.commands.command_type_registry import command_type_registry
        
        command_instances = []
        
        for idx, input_data in enumerate(self.data.inputs):
            try:
                # Merge template with input data
                merged_data = {**self.data.command_template, **input_data}
                
                # Get registration from registry
                registration = command_type_registry.get(self.data.command_type)
                if not registration:
                    logger.warning(
                        "map_command_unknown_command_type_skipping_input",
                        command_type=self.data.command_type,
                        input_index=idx,
                    )
                    continue
                
                # Get data class from registry
                from motet.core.commands.command_data_registry import command_data_registry
                data_class = command_data_registry.get(self.data.command_type)
                if not data_class:
                    logger.warning(
                        "map_command_missing_data_class_skipping_input",
                        command_type=self.data.command_type,
                        input_index=idx,
                    )
                    continue
                
                # Create command data instance
                command_data = data_class(**merged_data)
                
                # Generate unique command_id for each instance
                import uuid
                command_id = str(uuid.uuid4())
                
                # Propagate parent envelope metadata to map children so downstream
                # commands/tool execution preserve model/chat context
                # (e.g., model_provider/model_name/model_profile_name).
                parent_metadata = dict(self.distributed_context.metadata or {})

                # Use registry to instantiate command (handles both class-based and decorated)
                cmd = command_type_registry.instantiate_command(
                    command_type=self.data.command_type,
                    data=command_data,
                    task_id=self.distributed_context.task_id,
                    conversation_id=self.distributed_context.conversation_id,
                    tenant_id=self.distributed_context.tenant_id,
                    principal_id=self.distributed_context.principal_id,
                    project_id=self.distributed_context.project_id,
                    parent_command_id=self.command_id,  # This MapCommand is the parent
                    metadata=parent_metadata,
                    timeout_seconds=self.distributed_context.timeout_seconds,
                    # The caller's cancel scopes and user grant, as composition gives
                    # a do/join child: no command context is bound while this class
                    # runs, so without them a child carries neither the root's scope
                    # (its grant's root then does not hold) nor its cancellation.
                    cancel_scopes=list(self.distributed_context.cancel_scopes or []),
                    user_grant=self.distributed_context.user_grant,
                )
                
                # Override command_id to ensure uniqueness
                cmd.command_id = command_id

                # Propagate per-input target_worker_id so each map item is routed to the worker it names.
                target_worker_id = getattr(command_data, "target_worker_id", None)
                if target_worker_id and hasattr(cmd, "distributed_context") and cmd.distributed_context:
                    cmd.distributed_context.target_worker_id = target_worker_id

                command_instances.append(cmd)
                
            except Exception as e:
                logger.warning(
                    "map_command_create_instance_failed",
                    command_type=self.data.command_type,
                    input_index=idx,
                    error=str(e),
                    exc_info=True,
                )
                # Continue with other inputs
        
        return command_instances
    
    def _create_routed_tasks(
        self,
        command_instances: List[DistributedCommand],
        worker_router: Optional[Any]
    ) -> List[Any]:
        """
        Route each instance through the WorkerRouter; a job per instance, or its routing error.

        A pinned instance that routing refused goes straight to its worker's
        queue. Otherwise as a gather child: a released seat is woken once and
        the instance routed again; one still unroutable gets
        ``{"routing_error": ...}`` and fails on its own.
        """
        return _route_children(command_instances, worker_router, log_prefix="map_command",
                               direct_queue_for_target=True)
    
    def _aggregate_batch_results(
        self,
        completed_commands: Dict[str, Dict[str, Any]],
        ordered_command_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Aggregate results from batch processing with batch-specific metadata.

        Args:
            completed_commands: Dict of {command_id: result_data}
            ordered_command_ids: If provided, emit results in this order (so result[i] matches input i).

        Returns:
            ADR-0029 compliant response with batch statistics
        """
        ordered_results = []
        failed_results = []

        # Iterate in input order when provided so callers (e.g. publish_bundle) can use results[i] for input i
        iterate_over = ordered_command_ids if ordered_command_ids else completed_commands.keys()
        for cmd_id in iterate_over:
            result = completed_commands.get(cmd_id)
            if result is None:
                continue

            event_status = result.get("status", "unknown")
            adr_response = result.get("result", {})
            nested_status = (
                adr_response.get("status")
                if isinstance(adr_response, dict) else None
            )

            # IMPORTANT:
            # Envelope status reflects transport/execution completion of the child.
            # Success accounting for map/apply must use the child command's ADR-0029 status
            # from the nested response (result.status), not only the wait envelope status.
            is_command_success = (event_status == "success" and nested_status == "success")

            if is_command_success:
                child_meta = (
                    adr_response.get("metadata")
                    if isinstance(adr_response, dict)
                    else None
                )
                ordered_results.append(
                    child_command_envelope(
                        command_id=cmd_id,
                        command_type=self.data.command_type,
                        data=adr_response.get("data"),
                        metadata=child_meta if isinstance(child_meta, dict) else None,
                        warnings=(
                            adr_response.get("warnings")
                            if isinstance(adr_response, dict)
                            and isinstance(adr_response.get("warnings"), list)
                            else None
                        ),
                    )
                )
                continue

            error_payload = None
            if isinstance(adr_response, dict):
                error_payload = adr_response.get("error")
            if not error_payload:
                error_payload = result.get("error")
            if not isinstance(error_payload, dict):
                error_payload = {
                    "type": "BatchItemFailed",
                    "message": (
                        f"Batch item failed (event_status={event_status}, "
                        f"nested_status={nested_status or 'unknown'})"
                    ),
                    "details": {},
                }

            failure_entry = child_command_envelope(
                command_id=cmd_id,
                command_type=self.data.command_type,
                error=error_payload,
            )
            ordered_results.append(failure_entry)
            failed_results.append(failure_entry)
        
        total_inputs = len(self.data.inputs)
        successful_count = len([r for r in ordered_results if r.get("status") == "success"])
        failed_count = len(failed_results)
        
        # Determine overall status
        if failed_count == 0:
            overall_status = 'success'
        elif successful_count == 0:
            overall_status = 'error'
        else:
            overall_status = 'partial_success'
        
        response: Dict[str, Any] = {
            'status': overall_status,
            'data': {
                # results is the authoritative in-order list: one entry per input (success or failure)
                'results': ordered_results,
                'total_inputs': total_inputs,
                'successful': successful_count,
                'failed': failed_count,
                'success_rate': f"{(successful_count / total_inputs * 100):.1f}%" if total_inputs > 0 else "0%"
            },
            'metadata': {
                'command_type': self.data.command_type,
                'batch_size': self.data.batch_size,
                'aggregation_strategy': self.data.aggregation_strategy
            },
            'warnings': []
        }
        
        # Add failed results if any
        if failed_results:
            response['data']['failures'] = failed_results
            response['warnings'].append(f"{failed_count} of {total_inputs} batch items failed")
        
        # Add error for complete failure
        if overall_status == 'error':
            response['error'] = {
                'type': 'BatchProcessingError',
                'message': f'All {total_inputs} batch items failed',
                'details': {'failures': failed_results}
            }
        
        return response
    
    @classmethod
    def create(
        cls,
        command_type: str,
        inputs: List[Dict[str, Any]],
        command_template: Optional[Dict[str, Any]] = None,
        batch_size: Optional[int] = None,
        aggregation_strategy: str = "all_results",
        fail_fast: bool = False,
        **kwargs
    ) -> 'MapCommand':
        """
        Convenience factory method to create a MapCommand.
        
        Args:
            command_type: Type of command to instantiate (e.g., "tool_execution")
            inputs: List of input variations for each command instance
            command_template: Base command parameters (shared across all instances)
            batch_size: Limit concurrent execution
            aggregation_strategy: How to aggregate results
            fail_fast: Stop on first failure
            **kwargs: Additional command parameters (task_id, conversation_id, etc.)
            
        Returns:
            MapCommand instance
        """
        # Create command data
        data = MapCommandData(
            command_type=command_type,
            command_template=command_template or {},
            inputs=inputs,
            batch_size=batch_size,
            aggregation_strategy=aggregation_strategy,
            fail_fast=fail_fast
        )
        
        # Ensure task_id is provided
        if 'task_id' not in kwargs:
            # Generate a UUID without prefix
            import uuid
            kwargs['task_id'] = str(uuid.uuid4())
        
        # Create and return MapCommand
        return cls(task_id=kwargs.pop('task_id'), data=data, **kwargs)


__all__ = [
    "GatherCommand",
    "MapCommand",
    "DEFAULT_JOIN_TIMEOUT_SECONDS",
    "join_timeout_seconds",
    "join_wait_timeout_seconds",
]

# Register command types with the base class
from motet.core.commands.distributed import DistributedCommand
DistributedCommand.register_command_type(GatherCommand)
DistributedCommand.register_command_type(MapCommand)

