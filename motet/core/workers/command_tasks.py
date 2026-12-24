"""
Motet - Command Processing Tasks

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-19

Description:
    Taskiq tasks for distributed command processing, execution, and coordination.
    Handles core distributed command execution logic for the Motet system.
    A worker refuses a command of a component its image does not implement
    (``components.component_of``), whatever the sender's router decided.
    dispatch gate honors sticky cancel via inherited ``cancel_scopes``
    (one variadic EXISTS); root commands register the live task index;
    transport post-execute wakes parked parents only when ``cmd:outcome``
    exists (persist already stored it) or after writing a failure envelope
    for a hard kill. It must not LPUSH a result wake on an empty GET — that
    is the false-complete that crashed gather joins.
    ``imf.commands.process`` is the one command task here and is
    ``async def``. Taskiq process placement uses a portal for ``core.*``
    and a dedicated thread pool for every other command.
    In-process callers without a portal still open one so adapter streams
    stay on one loop. Bundle commands stay ``def``.

Dependencies:
    - Taskiq: Command transport (``@broker.task``)
    - motet.core.workers.sync_portal: portal so sync command bodies can await
    - datetime: Time and date handling
    - typing: Type hints and annotations
    - Command execution system

Usage:
    from motet.core.workers.taskiq_app import enqueue_process_command

    waiter_id = enqueue_process_command(command_data, queue_name="worker.core_worker1")

Notes:
    - ``_process_distributed_command_sync`` wraps the body with the command
      audit record: ``started`` before, a final event after (status from the
      outcome; a raising body is recorded failed and still raises). The
      recorder is ``active`` while the body runs, so a model command notes
      the model it resolved on its own row (``note_model``).
    - ``run_command_in_slice`` runs a child in the calling slice for a
      sequential wait that ``motet.do`` keeps local
      (``motet.core.commands.local_waits``): the same gates, lifecycle
      events, ``cmd:meta`` writes, outcome envelope and audit row as a
      dequeued command, with no queue hop and no slot claim. Both paths
      write those records through one set of helpers
      (``_publish_lifecycle``, ``_store_executing_metadata``,
      ``_mark_command_metadata``, ``_record_command_failure``,
      ``_completed_envelope``, ``_component_refused``, ``_grant_refused``),
      so what a command leaves behind cannot differ by path.
    - A product tenant user's command has its user grant checked before it
      runs (``user_grant_check``): logged under ``log``, refused under
      ``enforce``.
    - A command stamped by the Valkey gateway runs only when its envelope
      names the stamp's tenant; otherwise it is refused before it is
      decrypted, audited or answered (``dispatch_stamp.envelope_refusal``).
    - Provides distributed command execution
    - Includes command coordination and management
    - Supports task binding and error handling
    - Integrates with distributed architecture
    - Each command publishes ``{command_type}_started``, ``_completed`` and
      ``_failed`` (``_lifecycle_event``): ids, status, timing, the worker,
      the tool name of a tool execution and a failure's error type, stamped
      with ``publisher: core`` provenance; never the result or an error's
      message. ``_completed`` goes out after ``cmd:outcome`` is stored, so
      a consumer that reads the result from it never races the write. A
      command that returns an error envelope (its body raised and the
      decorator answered) publishes ``_failed`` there instead
      (``_publish_finished``), as does one whose exception escaped.
    - The transport's wake after a task (``_persist_missing_wait_outcome``)
      skips its outcome read and its signal for a waiter this process's body
      already answered (``_note_waiter_answered``, bounded, per process);
      any other waiter gets the read, and a synthesized failure when no
      outcome is stored.
    - A task's root (not an agent turn) writes an ``end`` frame on its task
      stream when it finishes, after its outcome is stored: ``failed`` from
      ``_answer_error`` (a refusal or a raise), ``cancelled`` from the cancel
      gate, and for a root that returned what ``classify_result`` says
      (completed, failed, paused); its live row keeps the same status for
      the stream's hour. A suspended slice writes none.
    - ``persist_command_wait_outcome`` stores ``cmd:outcome``, signals the
      waiter, then runs the own-scope cancel a failing decorated command
      deferred, so the caller reads the command's error and the command's
      subtree is still cancelled.
    - A command that cannot run (it raised outside its body) is answered
      with an error outcome carrying ``error_type``, and on a seat a
      tenant-channel log line with the type and message.
    - A command refused before it runs (its user grant under ``enforce``,
      a seat request the platform does not serve) is answered with an error
      outcome at once (``_answer_error``: ``UserGrantRefused``,
      ``SeatRequestRefused``)
      and a suspended parent waiting on it resumes.
    - A command the worker cannot build (``UnknownCommandTypeError``, an
      unreadable payload) is answered the same way at once, under the
      command id in its transport envelope; an unknown platform command on
      the platform worker is logged at error with the registry report
      (``platform_command_unknown``: registry size, boot id, failed
      command modules, missing platform commands).
    - The Taskiq entry counts each command it runs in this process
      (``own_work.counting``); a leaving seat's hibernate waits on that
      count.
    - Readiness occupancy increments at slice start and decrements in the
      same finally (including suspended slices). The Redis counter itself
      is HINCRBY-only; heartbeat must not rewrite it.
    - A command runs as its envelope tenant's work
      (``tenant_valkey_sleep.waking``): only that tenant's sleeping Valkey
      wakes when the body reaches it. The platform's own command (envelope
      tenant ``platform``) is the work of the tenants its data names
      (``command_tenants``), so one that names none wakes no tenant.
"""

import json
import time
from collections import OrderedDict
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import structlog

from motet.core.distributed.task_stream import CANCELLED, FAILED, classify_result

from motet.core.constants import PROCESS_COMMAND_TASK
from motet.core.workers.concurrency_primitives import WorkerLock
from .taskiq_app import broker, current_transport_task_id
from motet.log_safety import content_shape

logger = structlog.get_logger(__name__)

WAIT_OUTCOME_MISSING_ERROR = (
    "Command hard-killed or lost before wait outcome was stored "
    "(time limit, revoke, or worker exit)"
)


def _command_identity_from_process_args(args: Any) -> Optional[Dict[str, Any]]:
    """Read Motet command identity from ``imf.commands.process`` args[0]."""
    if not args:
        return None
    raw = args[0]
    try:
        if isinstance(raw, str):
            payload = json.loads(raw)
        elif isinstance(raw, dict):
            payload = raw
        else:
            return None
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    envelope = payload.get("envelope")
    if not isinstance(envelope, dict):
        return None
    command_id = str(envelope.get("command_id") or "").strip()
    if not command_id or command_id == "unknown":
        return None
    return {
        "command_id": command_id,
        "command_type": str(envelope.get("command_type") or "unknown"),
        "tenant_id": envelope.get("tenant_id"),
        "project_id": envelope.get("project_id"),
        "timeout_seconds": envelope.get("timeout_seconds"),
    }


def _store_identity_outcome(identity: Dict[str, Any], envelope: Dict[str, Any], waiter_id: Optional[str]) -> None:
    """Store ``envelope`` as the outcome of the command ``identity`` names, then wake its waiter."""
    from motet.core.distributed.redis_command_data_manager import (
        get_redis_command_data_manager,
    )
    from motet.core.distributed.task_control import signal_command_result

    timeout = identity.get("timeout_seconds")
    try:
        timeout_s = int(timeout) if timeout is not None else None
    except (TypeError, ValueError):
        timeout_s = None
    get_redis_command_data_manager().store_command_wait_outcome(
        command_id=str(identity["command_id"]),
        envelope=envelope,
        tenant_id=identity.get("tenant_id"),
        project_id=identity.get("project_id"),
        command_timeout_seconds=timeout_s,
    )
    if waiter_id:
        signal_command_result(waiter_id, identity.get("tenant_id"))


# Waiters this process already answered: the command's body stored its outcome and signalled them. The
# transport's wake after the task (``taskiq_app`` ``_wake``) skips its own outcome read and second signal for
# them. Bounded, so a wake that never comes (the process stopped) cannot grow it; a waiter missing from it gets
# the full check, as it always did. Per process: a body run in another process is simply not found here.
_ANSWERED_WAITERS_MAX = 4096
_answered_waiters: "OrderedDict[str, None]" = OrderedDict()
_answered_waiters_lock = WorkerLock()


def _note_waiter_answered(waiter_id: str) -> None:
    """Record that ``waiter_id``'s outcome is stored and its signal sent."""
    with _answered_waiters_lock:
        _answered_waiters[waiter_id] = None
        while len(_answered_waiters) > _ANSWERED_WAITERS_MAX:
            _answered_waiters.popitem(last=False)


def _take_waiter_answered(waiter_id: str) -> bool:
    """True, once, when this process stored ``waiter_id``'s outcome and signalled it."""
    with _answered_waiters_lock:
        return _answered_waiters.pop(waiter_id, False) is None


def _persist_missing_wait_outcome(
    *,
    identity: Dict[str, Any],
    waiter_id: str,
    state: Optional[str] = None,
    error: Optional[str] = None,
) -> None:
    """Store a failure envelope when persist never ran, then wake the parent.

    Live success/error paths already store ``cmd:outcome`` then signal.
    Hard time-limit SIGKILL skips that. Waking without an envelope made the
    communicator report ``outcome not found`` instead of a child error.
    """
    from motet.core.distributed.redis_command_data_manager import (
        get_redis_command_data_manager,
    )
    from motet.core.distributed.task_control import signal_command_result

    command_id = str(identity.get("command_id") or "").strip()
    if not command_id:
        return
    if _take_waiter_answered(waiter_id):
        return  # the body stored this outcome and signalled this waiter
    tenant_id = identity.get("tenant_id")
    project_id = identity.get("project_id")
    manager = get_redis_command_data_manager()
    if manager.has_command_wait_outcome(command_id, tenant_id=tenant_id):
        signal_command_result(waiter_id, tenant_id)
        return

    detail = error or WAIT_OUTCOME_MISSING_ERROR
    if state:
        detail = f"{detail} (transport_state={state})"
    envelope = {
        "status": "error",
        "error": detail,
        "command_type": identity.get("command_type") or "unknown",
        "command_id": command_id,
        "task_id": waiter_id,
        "tenant_id": tenant_id,
        "project_id": project_id,
    }
    _store_identity_outcome(identity, envelope, None)
    logger.warning(
        "command_wait_outcome_synthesized_after_worker_exit",
        command_id=command_id,
        command_type=envelope["command_type"],
        transport_task_id=waiter_id,
        transport_state=state,
    )
    signal_command_result(waiter_id, tenant_id)


# The error types of a command refused before it runs: no exception class names them.
REFUSED_USER_GRANT = "UserGrantRefused"
REFUSED_SEAT_REQUEST = "SeatRequestRefused"
REFUSED_COMPONENT = "ComponentRefused"


def _error_envelope(
    *, error: str, error_type: str, identity: Dict[str, Any], worker_id: str, waiter_id: Optional[str],
    start_time: float,
) -> Dict[str, Any]:
    """The error outcome a caller reads, for the command ``identity`` names (id, type, tenant, project)."""
    return {
        "status": "error",
        "error": error,
        "error_type": error_type,
        "command_type": identity.get("command_type") or "unknown",
        "command_id": identity.get("command_id") or "unknown",
        "execution_time_ms": int((time.time() - start_time) * 1000),
        "worker_id": worker_id,
        "task_id": waiter_id,
        "tenant_id": identity.get("tenant_id"),
        "project_id": identity.get("project_id"),
    }


def _identity_of(command: Any) -> Dict[str, Any]:
    """A built command's id, type, tenant and project; empty for None."""
    if command is None:
        return {}
    ctx = getattr(command, "distributed_context", None)
    return {
        "command_id": getattr(command, "command_id", None),
        "command_type": command.get_command_type() if hasattr(command, "get_command_type") else None,
        "tenant_id": getattr(ctx, "tenant_id", None) if ctx else None,
        "project_id": getattr(ctx, "project_id", None) if ctx else None,
    }


def _answer_error(
    command: Any, error: str, error_type: str, *, worker_id: str, waiter_id: Optional[str], start_time: float,
) -> Dict[str, Any]:
    """Store ``command``'s error outcome, wake its waiter and resume a suspended parent; the envelope.

    A refusal before the command runs and a command that raised are both
    answered here, so the caller reads the error with its type now rather
    than a lost-command error after the transport ends. A store that fails
    is logged; the transport's post-execute hook then answers the waiter.
    """
    envelope = _error_envelope(error=error, error_type=error_type, identity=_identity_of(command),
                               worker_id=worker_id, waiter_id=waiter_id, start_time=start_time)
    try:
        persist_command_wait_outcome(command, envelope, waiter_id=waiter_id)
    except Exception as store_err:
        logger.error("process_distributed_command_error_outcome_store_failed", worker_id=worker_id,
                     command_id=envelope["command_id"], command_type=envelope["command_type"],
                     error=str(store_err), error_type=type(store_err).__name__, exc_info=True)
        _write_task_end(command, FAILED, error_type=error_type, error_message=error)
        return envelope
    _write_task_end(command, FAILED, error_type=error_type, error_message=error)
    if command is not None:
        _maybe_resume_continuation_parent(command)
    return envelope


def _write_task_end(command: Any, status: str, **outcome: Any) -> None:
    """The end frame on the task stream when ``command`` is a task's root (``task_stream.write_task_end``)."""
    if command is None:
        return
    from motet.core.distributed.task_stream import write_task_end

    write_task_end(command, status, **outcome)


def _answer_undeserializable(
    command_data: Any, error: Exception, *, worker_id: str, waiter_id: Optional[str], start_time: float,
) -> Dict[str, Any]:
    """Answer a command this worker cannot build (unknown type, unreadable payload) at once.

    The error outcome is stored under the command's id from the transport
    envelope and its waiter woken, so the caller reads this error with its
    type now rather than a lost-command error after the transport ends. A
    platform command the platform worker does not know is logged at error
    with the registry report (``platform_command_unknown``).
    """
    from motet.core.commands.distributed_serialization import UnknownCommandTypeError

    identity = _command_identity_from_process_args([command_data])
    command_type = (identity or {}).get("command_type") or "unknown"
    if isinstance(error, UnknownCommandTypeError) and error.report.get("platform_command"):
        from .worker_assignment import is_platform_worker

        if is_platform_worker():
            logger.error(
                "platform_command_unknown",
                worker_id=worker_id,
                command_type=command_type,
                command_id=(identity or {}).get("command_id"),
                **error.report,
            )
    envelope = _error_envelope(error=str(error), error_type=type(error).__name__, identity=identity or {},
                               worker_id=worker_id, waiter_id=waiter_id, start_time=start_time)
    if identity is None:
        logger.error("process_distributed_command_unanswerable", worker_id=worker_id, waiter_id=waiter_id,
                     error=str(error), reason="the transport names no command id to answer under")
        return envelope
    try:
        _store_identity_outcome(identity, envelope, waiter_id)
    except Exception as store_err:
        # The transport's post-execute hook still stores a lost-command outcome and wakes the waiter.
        logger.error("process_distributed_command_error_outcome_store_failed", worker_id=worker_id,
                     command_id=identity.get("command_id"), command_type=command_type,
                     error=str(store_err), error_type=type(store_err).__name__, exc_info=True)
    return envelope


def _event_bus_for_worker(worker_id: str):
    """Return the global event bus for any worker."""
    from .events import global_bus

    return global_bus


def _lifecycle_event(
    command: Any, suffix: str, *, status: str, worker_id: str, task_id: Any, **fields: Any,
) -> Dict[str, Any]:
    """A command's ``{command_type}_{suffix}`` event: ids, status, timing, the tool name; never the result.

    A consumer that needs the result reads the command's stored outcome
    (``cmd:outcome``) in its tenant's keyspace.
    """
    from motet_sdk.events import stamp_provenance

    from .observers import EventPriority

    command_type = command.get_command_type() if hasattr(command, "get_command_type") else "unknown"
    command_id = str(getattr(command, "command_id", "") or "unknown")
    ctx = getattr(command, "distributed_context", None)

    def _ctx(name: str) -> str:
        return str(getattr(ctx, name, "") or "") if ctx is not None else ""

    data: Dict[str, Any] = {
        "command_id": command_id,
        "command_type": command_type,
        "status": status,
        "worker_id": worker_id,
        "task_id": task_id,
        "conversation_id": _ctx("conversation_id"),
        "tenant_id": _ctx("tenant_id"),
        "principal_id": _ctx("principal_id"),
        "project_id": _ctx("project_id"),
        **fields,
    }
    from motet.core.audit.events import command_subject

    tool_name = command_subject(command).get("tool_name")
    if tool_name:
        data["tool_name"] = tool_name
    metadata = getattr(ctx, "metadata", None) if ctx is not None else None
    depth = metadata.get("event_depth", 0) if isinstance(metadata, dict) else 0
    event = {
        "kind": f"{command_type}_{suffix}",
        "source": "worker",
        "data": data,
        "timestamp": datetime.utcnow().isoformat(),
        "priority": EventPriority.NORMAL.value,
        "correlation_id": command_id,
        "tags": ["command_execution", "distributed", suffix],
        "metadata": {},
    }
    return stamp_provenance(
        event, publisher="core", command_id=command_id, principal_id=data["principal_id"],
        tenant_id=data["tenant_id"], project_id=data["project_id"], depth=depth,
    )


def _component_refusal(command: Any) -> str:
    """Why this worker may not run the command's component, or "".

    The router sends a command only where its component is served (or, when
    pinned, implemented); this is the receiving side's own check, so a
    misrouted command or one filed under the wrong component fails loudly
    instead of running where its requirement does not hold.
    """
    from .components import command_component
    from .tasks import get_usable_cached_worker_context

    ctx = get_usable_cached_worker_context()
    if ctx is None:
        return ""
    implements = set(ctx.get("implements") or ())
    command_type = _command_type_for_scope(command)
    component = command_component(command, command_type)
    if component in implements:
        return ""
    return f"{command_type or '(unknown)'} is the {component} component; this worker implements {sorted(implements)}"


def _seat_request_refusal(command: Any) -> str:
    """Why a seat-stamped command may not run on this worker, or "".

    A worker that serves the whole fleet (the platform worker) answers a
    tenant's seat only for the seat requests in ``SEAT_REQUEST_COMMANDS``;
    every other command type from a stamped entry is refused here, on the
    receiving side, whatever the sender's router decided. Unstamped entries
    (platform processes) and workers that serve one tenant are not affected:
    the envelope check already holds a stamped entry to its own tenant.
    """
    from motet.core.distributed.dispatch_stamp import current_stamp

    stamp = current_stamp()
    if stamp is None:
        return ""
    from .worker_assignment import serves_whole_fleet

    if not serves_whole_fleet():
        return ""
    from .routing.filters.tenant import SEAT_REQUEST_COMMANDS

    command_type = _command_type_for_scope(command)
    if command_type in SEAT_REQUEST_COMMANDS:
        return ""
    return (
        f"seat {stamp.seat_id!r} of tenant {stamp.tenant_id or '(none)'!r} may ask this worker only for "
        f"seat requests, not {command_type or '(unknown)'!r}"
    )


def _command_type_for_scope(command: Any) -> str:
    getter = getattr(command, "get_command_type", None)
    if callable(getter):
        try:
            return str(getter() or "")
        except Exception as exc:
            logger.warning(
                "command_type_lookup_failed",
                command_class=type(command).__name__,
                error=str(exc),
            )
            return ""
    return str(getattr(command, "command_type", "") or "")


def _command_cancel_scopes(command: Any) -> Tuple[str, str, List[str]]:
    """Return ``(motet_task_id, parent_command_id, cancel_scopes)``."""
    from motet.core.distributed.task_control import append_cancel_scope

    motet_task_id = ""
    parent_command_id = ""
    cancel_scopes: List[str] = []
    ctx = getattr(command, "distributed_context", None)
    if ctx is not None:
        motet_task_id = (getattr(ctx, "task_id", None) or "").strip()
        parent_command_id = (getattr(ctx, "parent_command_id", None) or "").strip()
        cancel_scopes = list(getattr(ctx, "cancel_scopes", None) or [])
    cancel_scopes = append_cancel_scope(cancel_scopes, motet_task_id)
    return motet_task_id, parent_command_id, cancel_scopes


def _stopped_turn_resume(command: Any, cancel_scopes: Optional[List[str]]) -> bool:
    """A root agent turn's resume slice whose task was stopped (it runs only to store the exchange it has)."""
    if _resume_epoch_for_meta(command) is None:
        return False
    from motet.core.orchestration.turn.stopped_turn import resumes_after_stop

    ctx = getattr(command, "distributed_context", None)
    command_type = command.get_command_type() if hasattr(command, "get_command_type") else None
    if not resumes_after_stop(command_type, parent_command_id=getattr(ctx, "parent_command_id", None)):
        return False
    from motet.core.distributed.task_control import is_cancelled

    return bool(cancel_scopes) and bool(is_cancelled(list(cancel_scopes or []), tenant_id=getattr(ctx, "tenant_id", None)))


def dispatch_cancel_gate_result(
    command: Any,
    *,
    start_time: float,
    worker_id: str,
    transport_task_id: str,
    cancel_scopes: Optional[List[str]] = None,
    motet_task_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Refuse execution if any inherited cancel scope is sticky.

    Returns the payload ``process_distributed_command`` should
    return, or ``None`` if the command may proceed. A stopped root agent
    turn's resume slice proceeds: its body stores the exchange it has and
    ends as cancelled (``stopped_turn.resumes_after_stop``).
    """
    from motet.core.distributed.task_control import (
        build_task_cancelled_response,
        first_cancelled_scope,
        is_cancelled,
    )

    if cancel_scopes is None or motet_task_id is None:
        resolved_task, _parent, resolved_scopes = _command_cancel_scopes(command)
        if cancel_scopes is None:
            cancel_scopes = resolved_scopes
        if motet_task_id is None:
            motet_task_id = resolved_task
    scopes = list(cancel_scopes)
    task_id = motet_task_id or ""
    tenant = getattr(getattr(command, "distributed_context", None), "tenant_id", None)
    if not scopes or not is_cancelled(scopes, tenant_id=tenant):
        return None
    if _stopped_turn_resume(command, scopes):
        logger.info("stopped_turn_resume_runs", command_id=getattr(command, "command_id", None),
                    task_id=task_id or None)
        return None

    execution_time = int((time.time() - start_time) * 1000)
    hit = first_cancelled_scope(scopes, tenant_id=tenant)
    workflow_hit = bool(hit and str(hit).startswith("wfrun-"))
    logger.info(
        "process_distributed_command_cancelled_gate",
        worker_id=worker_id,
        command_id=getattr(command, "command_id", None),
        command_type=(
            command.get_command_type() if hasattr(command, "get_command_type") else None
        ),
        task_id=task_id or None,
        cancelled_scope=hit,
        workflow_hit=workflow_hit,
    )
    if workflow_hit:
        from motet.core.workflow.checkpoint import WORKFLOW_CANCELLED_CODE

        cancelled = {
            "status": "error",
            "data": None,
            "error": {
                "type": "WorkflowCancelled",
                "message": "Workflow cancelled (dispatch gate)",
                "details": {
                    "code": WORKFLOW_CANCELLED_CODE,
                    "workflow_run_id": hit,
                    "task_id": task_id,
                },
                "recoverable": False,
                "retry_recommended": False,
            },
            "metadata": {
                "command_id": command.command_id,
                "command_type": command.get_command_type(),
                "task_id": task_id,
                "execution_time_ms": execution_time,
            },
        }
    else:
        cancelled = build_task_cancelled_response(
            command_id=command.command_id,
            command_type=command.get_command_type(),
            task_id=task_id,
            execution_time_ms=execution_time,
            reason="Task cancelled (dispatch gate)",
        )
    return {
        "status": "completed",
        "result": cancelled,
        "command_type": command.get_command_type(),
        "command_id": command.command_id,
        "execution_time_ms": execution_time,
        "worker_id": worker_id,
        "task_id": transport_task_id,
        "cancelled": True,
    }


def _unregister_root_live_task_unless_cancelled(command: Any, *, status: str = "ended") -> None:
    """A finished root leaves the live listing, its row keeping ``status``, unless the task was cancelled."""
    from motet.core.distributed.task_control import (
        is_task_cancelled,
        unregister_live_task,
    )

    ctx = getattr(command, "distributed_context", None)
    root_task_id = ((getattr(ctx, "task_id", None) if ctx else "") or "").strip()
    parent_id = ((getattr(ctx, "parent_command_id", None) if ctx else "") or "").strip()
    if not root_task_id or parent_id:
        return
    if is_task_cancelled(
        root_task_id,
        tenant_id=getattr(ctx, "tenant_id", None) if ctx else None,
    ):
        return
    unregister_live_task(
        root_task_id,
        tenant_id=getattr(ctx, "tenant_id", None) if ctx else None,
        principal_id=getattr(ctx, "principal_id", None) if ctx else None,
        status=status,
    )


def persist_command_wait_outcome(
    command: Any,
    envelope: Dict[str, Any],
    *,
    waiter_id: Optional[str],
) -> None:
    """Write ``cmd:outcome:{command_id}`` then LPUSH the result wake (#229).

    Parents read this envelope instead of a broker result backend. Store must
    succeed before the wake so BLPOP cannot race an empty GET. ``result``
    holds the command's result itself.

    A command that gave up deferred its own-scope cancel; it runs last, even
    when the store fails, so a woken waiter finds the error first.
    """
    try:
        _store_and_signal_wait_outcome(command, envelope, waiter_id=waiter_id)
    finally:
        if command is not None:
            from motet.core.distributed.task_control import cancel_deferred_own_scope

            try:
                cancel_deferred_own_scope(command)
            except Exception as e:
                logger.warning(
                    "command_error_scope_cancel_failed",
                    command_id=getattr(command, "command_id", None),
                    error=str(e),
                    error_type=type(e).__name__,
                )


def _store_and_signal_wait_outcome(
    command: Any,
    envelope: Dict[str, Any],
    *,
    waiter_id: Optional[str],
) -> None:
    command_id = str(
        envelope.get("command_id") or getattr(command, "command_id", "") or ""
    ).strip()
    if not command_id or command_id == "unknown":
        logger.warning(
            "command_wait_outcome_skipped_no_command_id",
            waiter_id=waiter_id,
        )
        return

    ctx = getattr(command, "distributed_context", None) if command is not None else None
    tenant_id = envelope.get("tenant_id") or (
        getattr(ctx, "tenant_id", None) if ctx is not None else None
    )
    project_id = envelope.get("project_id") or (
        getattr(ctx, "project_id", None) if ctx is not None else None
    )
    timeout = getattr(ctx, "timeout_seconds", None) if ctx is not None else None
    try:
        timeout_s = int(timeout) if timeout is not None else None
    except (TypeError, ValueError):
        timeout_s = None

    from motet.core.distributed.redis_command_data_manager import (
        get_redis_command_data_manager,
    )
    from motet.core.distributed.task_control import signal_command_result

    manager = get_redis_command_data_manager()
    manager.store_command_wait_outcome(
        command_id=command_id,
        envelope=envelope,
        tenant_id=tenant_id,
        project_id=project_id,
        command_timeout_seconds=timeout_s,
    )
    if waiter_id:
        signal_command_result(waiter_id, tenant_id)
        _note_waiter_answered(waiter_id)


def _maybe_resume_continuation_parent(command: Any) -> None:
    """Decrement a suspended parent's barrier; enqueue its resume at zero.

    Called after the child's ``cmd:outcome`` is persisted (success or error)
    so the resume slice can hydrate the journal from stored envelopes. The
    barrier decrement is atomic; exactly one child observes zero and claims
    the resume for the parent's current epoch.
    """
    try:
        ctx = getattr(command, "distributed_context", None)
        parent_id = getattr(ctx, "continuation_parent_id", None) if ctx else None
        if not parent_id:
            return
        from motet.core.commands.continuation import (
            enqueue_resume_slice,
            on_child_complete,
        )

        job = on_child_complete(
            parent_id,
            command.command_id,
            tenant_id=getattr(ctx, "tenant_id", None) if ctx else None,
        )
        if job:
            enqueue_resume_slice(job)
    except Exception as e:
        logger.error(
            "continuation_barrier_update_failed",
            command_id=getattr(command, "command_id", None),
            parent_command_id=getattr(
                getattr(command, "distributed_context", None),
                "continuation_parent_id",
                None,
            ),
            error=str(e),
            exc_info=True,
        )


# What a command leaves behind, written the same way by the dequeued path
# (``_process_distributed_command_body``) and the in-slice path
# (``_run_in_slice_body``): the task view, Audit and the task stream read these
# records as one tree, so neither path writes them on its own.

_PUBLISH_FAILED_EVENT = {
    "started": "process_distributed_command_event_publish_failed",
    "completed": "process_distributed_command_completion_event_publish_failed",
    "failed": "process_distributed_command_error_event_publish_failed",
}


def _publish_lifecycle(command: Any, suffix: str, *, status: str, worker_id: str, task_id: Any,
                       **fields: Any) -> None:
    """Publish the command's ``{command_type}_{suffix}`` event; a failed publish is logged, never raised."""
    try:
        event = _lifecycle_event(command, suffix, status=status, worker_id=worker_id, task_id=task_id, **fields)
        _event_bus_for_worker(worker_id).publish(event)
        logger.debug("process_distributed_command_event_published", worker_id=worker_id, event_kind=event["kind"],
                     command_id=event["data"]["command_id"], command_type=event["data"]["command_type"])
    except Exception as e:
        logger.warning(_PUBLISH_FAILED_EVENT.get(suffix, "process_distributed_command_event_publish_failed"),
                       worker_id=worker_id, event_kind=f"*_{suffix}", command_id=getattr(command, "command_id", None),
                       error=str(e), exc_info=True)


def _store_executing_metadata(command: Any, *, worker_id: str, task_id: str,
                              resume_epoch: Optional[int] = None) -> None:
    """The command's ``cmd:meta`` row at ``executing``, with the loop round its parent stamped."""
    from motet.core.commands.distributed_types import agentic_loop_iteration_metadata_fields

    from ..distributed.redis_command_data_manager import get_redis_command_data_manager

    ctx = command.distributed_context
    extra: Dict[str, Any] = dict(agentic_loop_iteration_metadata_fields(getattr(ctx, "metadata", None)))
    if resume_epoch is not None:
        extra["resume_epoch"] = resume_epoch
    try:
        get_redis_command_data_manager().store_command_metadata(
            command_id=command.command_id, command_type=command.get_command_type(), task_id=task_id,
            tenant_id=ctx.tenant_id, project_id=ctx.project_id, principal_id=ctx.principal_id or "",
            conversation_id=ctx.conversation_id, parent_command_id=ctx.parent_command_id,
            worker_id=worker_id, status="executing", executed_at=datetime.utcnow().isoformat(), **extra,
        )
    except Exception as e:
        logger.warning("command_metadata_store_failed", worker_id=worker_id, command_id=command.command_id,
                       command_type=command.get_command_type(), error=str(e), exc_info=True)


def _mark_command_metadata(command: Any, *, worker_id: str, status: str,
                           warning_event: str = "command_metadata_update_failed", **updates: Any) -> None:
    """Move the command's ``cmd:meta`` row to ``status``; a failed write is logged, never raised."""
    from ..distributed.redis_command_data_manager import get_redis_command_data_manager

    try:
        get_redis_command_data_manager().update_command_metadata(
            command_id=command.command_id,
            tenant_id=getattr(getattr(command, "distributed_context", None), "tenant_id", None),
            status=status, **updates,
        )
    except Exception as e:
        logger.warning(warning_event, worker_id=worker_id, command_id=getattr(command, "command_id", None),
                       command_type=command.get_command_type() if hasattr(command, "get_command_type") else None,
                       error=str(e), exc_info=True)


def _publish_finished(command: Any, result: Any, *, worker_id: str, task_id: Any, execution_time: int,
                      start_time: float) -> None:
    """A finished command's ``completed`` event, or its ``failed`` one when its envelope is an error.

    The decorator turns a body that raised into an error envelope, so a
    failed command reaches here as well as through ``_record_command_failure``
    (an exception that escaped). The event carries the error's type only.
    """
    from motet.core.distributed.task_stream import CANCELLED, FAILED, classify_result

    ended_as, error_type, _message = classify_result(result)
    timing = {"execution_time_ms": execution_time, "started_at": datetime.fromtimestamp(start_time).isoformat(),
              "completed_at": datetime.utcnow().isoformat()}
    if ended_as in (FAILED, CANCELLED):
        _publish_lifecycle(command, "failed", status="error", worker_id=worker_id, task_id=task_id,
                           error={"type": error_type or ("TaskCancelled" if ended_as == CANCELLED else "CommandFailed")},
                           **timing)
        return
    _publish_lifecycle(command, "completed", status="success", worker_id=worker_id, task_id=task_id, **timing)


def _record_command_failure(command: Any, exc: BaseException, *, worker_id: str, task_id: Any,
                            execution_time: int) -> None:
    """A body that raised: its ``cmd:meta`` row at ``failed`` and its ``failed`` event (the error's type only)."""
    _mark_command_metadata(command, worker_id=worker_id, status="failed",
                           warning_event="command_metadata_update_failed_while_handling_error",
                           completed_at=datetime.utcnow().isoformat(), duration_ms=execution_time, error=str(exc))
    _publish_lifecycle(command, "failed", status="error", worker_id=worker_id, task_id=task_id,
                       execution_time_ms=execution_time, error={"type": type(exc).__name__})


def _completed_envelope(command: Any, result: Any, *, worker_id: str, transport_task_id: Any,
                        execution_time: int, **extra: Any) -> Dict[str, Any]:
    """The transport envelope a finished command answers with, its result in it."""
    ctx = getattr(command, "distributed_context", None)
    return {
        "status": "completed",
        "result": result,
        "command_type": command.get_command_type(),
        "command_id": command.command_id,
        "execution_time_ms": execution_time,
        "worker_id": worker_id,
        "task_id": transport_task_id,
        "tenant_id": getattr(ctx, "tenant_id", None) if ctx else None,
        "project_id": getattr(ctx, "project_id", None) if ctx else None,
        **extra,
    }


def _component_refused(command: Any, *, worker_id: str, waiter_id: Optional[str], start_time: float,
                       **log_fields: Any) -> Optional[Dict[str, Any]]:
    """The error envelope when the command's component is not one this worker's image implements."""
    reason = _component_refusal(command)
    if not reason:
        return None
    logger.error("command_component_refused", worker_id=worker_id, command_id=command.command_id, reason=reason,
                 **log_fields)
    return _answer_error(command, reason, REFUSED_COMPONENT, worker_id=worker_id, waiter_id=waiter_id,
                         start_time=start_time)


def _grant_refused(command: Any, *, audit: Any, worker_id: str, waiter_id: Optional[str],
                   start_time: float) -> Optional[Dict[str, Any]]:
    """The error envelope when the command's user grant fails its check; the grant's jti goes on the audit row first."""
    from motet.core.security.user_grant_check import check_command_grant

    if audit is not None:
        audit.note_user_grant(getattr(getattr(command, "distributed_context", None), "user_grant", None))
    reason = check_command_grant(command)
    if not reason:
        return None
    return _answer_error(command, reason, REFUSED_USER_GRANT, worker_id=worker_id, waiter_id=waiter_id,
                         start_time=start_time)


def run_command_in_slice(command: Any, *, worker_context: Dict[str, Any]) -> Dict[str, Any]:
    """Run a built ``command`` in the calling slice as a dequeued one would; its outcome envelope.

    The local-wait path of ``motet.do`` (``motet.core.commands.local_waits``):
    the child keeps everything a dequeued command has except the queue and
    the slot claim. In order: the audit row (``started``), the component
    and user-grant gates, the cancel gate, the ``started`` lifecycle event,
    the command id and grant bound for the body, the ``cmd:meta`` row, the
    body (``command.execute``: the decorator's ``command_start`` /
    ``command_complete`` stream events around it), the metadata update, the
    sealed ``cmd:outcome`` record, the ``completed`` lifecycle event and the
    audit row (``completed`` / ``failed``). The parent's command id and grant
    are restored afterwards. A body that raises is answered as the dequeued
    path answers it (``_answer_error``), so the caller reads the error
    envelope now.
    """
    from motet.core.audit.events import CommandAuditRecorder
    from motet.core.commands.local_waits import enter_inline, leave_inline

    worker_id = str(worker_context.get("worker_id") or "") or "unknown"
    audit = CommandAuditRecorder.from_command(command, worker_id=worker_id)
    audit.started()
    outcome: Optional[Dict[str, Any]] = None
    depth = enter_inline()
    try:
        with audit.active():
            outcome = _run_in_slice_body(command, worker_context=worker_context, worker_id=worker_id, audit=audit)
        return outcome
    finally:
        leave_inline(depth)
        audit.finished(outcome)


def _run_in_slice_body(command: Any, *, worker_context: Dict[str, Any], worker_id: str, audit: Any) -> Dict[str, Any]:
    from .invoker_context import (
        clear_current_command_id,
        get_current_command_id,
        reset_current_user_grant,
        set_current_command_id,
        set_current_user_grant,
    )

    start_time = time.time()
    ctx = command.distributed_context
    task_id: str = str(getattr(ctx, "task_id", None) or "")
    transport_task_id = current_transport_task_id()
    refused = (_component_refused(command, worker_id=worker_id, waiter_id=None, start_time=start_time, in_slice=True)
               or _grant_refused(command, audit=audit, worker_id=worker_id, waiter_id=None, start_time=start_time))
    if refused is not None:
        return refused
    motet_task_id, _parent_command_id, cancel_scopes = _command_cancel_scopes(command)
    cancelled = dispatch_cancel_gate_result(
        command, start_time=start_time, worker_id=worker_id, transport_task_id=transport_task_id,
        cancel_scopes=cancel_scopes, motet_task_id=motet_task_id,
    )
    if cancelled is not None:
        return cancelled
    _publish_lifecycle(command, "started", status="started", worker_id=worker_id, task_id=task_id,
                       started_at=datetime.utcnow().isoformat())
    parent_id = get_current_command_id()
    set_current_command_id(command.command_id)
    grant_token = set_current_user_grant(getattr(ctx, "user_grant", None))
    try:
        _store_executing_metadata(command, worker_id=worker_id, task_id=task_id)
        try:
            result = command.execute(worker_context)
        except Exception as e:
            execution_time = int((time.time() - start_time) * 1000)
            logger.error("command_in_slice_failed", worker_id=worker_id, command_id=command.command_id,
                         command_type=command.get_command_type(), error=str(e), error_type=type(e).__name__,
                         exc_info=True)
            _record_command_failure(command, e, worker_id=worker_id, task_id=task_id, execution_time=execution_time)
            return _answer_error(command, str(e), type(e).__name__, worker_id=worker_id, waiter_id=None,
                                 start_time=start_time)
        execution_time = int((time.time() - start_time) * 1000)
        _mark_command_metadata(command, worker_id=worker_id, status="completed",
                               completed_at=datetime.utcnow().isoformat(), duration_ms=execution_time)
    finally:
        reset_current_user_grant(grant_token)
        if parent_id:
            set_current_command_id(parent_id)
        else:
            clear_current_command_id()
    envelope = _completed_envelope(command, result, worker_id=worker_id, transport_task_id=transport_task_id,
                                   execution_time=execution_time, in_slice=True)
    persist_command_wait_outcome(command, envelope, waiter_id=None)
    _publish_finished(command, result, worker_id=worker_id, task_id=task_id, execution_time=execution_time,
                      start_time=start_time)
    return envelope


def command_tenant(command_data: Any) -> str:
    """The tenant a serialized command runs for (its transport envelope's ``tenant_id``); "" when it names none."""
    try:
        data = json.loads(command_data) if isinstance(command_data, (str, bytes)) else command_data
    except ValueError:
        return ""
    envelope = data.get("envelope") if isinstance(data, dict) else None
    return str((envelope or {}).get("tenant_id") or "") if isinstance(envelope, dict) else ""


@broker.task(task_name=PROCESS_COMMAND_TASK)
async def process_distributed_command(command_data: str) -> Dict[str, Any]:
    """Taskiq entry for ``imf.commands.process`` (async so the park can await)."""
    from motet.core.distributed.tenant_valkey_sleep import waking
    from motet.core.workers import own_work
    from motet.core.workers.sync_portal import run_command_body

    # A command is its tenant's work: that tenant's sleeping Valkey wakes when the body reaches it, and no other
    # tenant's does (the platform's own commands wake no one). The body runs in this task's context.
    with own_work.counting(), waking(command_tenant(command_data)):
        return await run_command_body(
            _process_distributed_command_sync, command_data
        )


def _resume_epoch_for_meta(command: Any) -> Optional[int]:
    """Positive resume_epoch from the slice context, or None (omit from cmd:meta)."""
    ctx = getattr(command, "distributed_context", None)
    raw = getattr(ctx, "resume_epoch", None) if ctx is not None else None
    if raw is None or raw == "":
        return None
    try:
        epoch = int(raw)
    except (TypeError, ValueError):
        return None
    return epoch if epoch > 0 else None


def _process_distributed_command_sync(command_data: str) -> Dict[str, Any]:
    """Process a distributed command, reporting its start and end to the audit record.

    The body's outcome decides the audit status (completed, failed,
    cancelled, suspended); a body that raises is recorded as failed and the
    exception propagates unchanged.
    """
    from motet.core.audit.events import CommandAuditRecorder

    # Resolved once here and handed to the body, which reports under it too.
    try:
        from .worker_utils import get_worker_id

        audit_worker = get_worker_id()
    except Exception as e:
        logger.warning("worker_id_resolution_failed", error=str(e), exc_info=True)
        audit_worker = "unknown"
    from motet.core.distributed.dispatch_stamp import current_stamp, envelope_refusal

    refusal = envelope_refusal(command_data)
    if refusal:
        # Before decrypting, auditing or answering under a tenant the sender does not serve.
        stamp = current_stamp()
        logger.error(
            "stamped_command_refused", worker_id=audit_worker, reason=refusal,
            seat_id=stamp.seat_id if stamp else None, stamp_tenant=stamp.tenant_id if stamp else None,
        )
        return {"success": False, "status": "refused", "error": refusal}
    audit = CommandAuditRecorder.from_transport(command_data, worker_id=audit_worker)
    audit.started()
    outcome: Optional[Dict[str, Any]] = None
    try:
        with audit.active():
            outcome = _process_distributed_command_body(command_data, worker_id=audit_worker, audit=audit)
        return outcome
    finally:
        audit.finished(outcome)


def _process_distributed_command_body(
    command_data: str, *, worker_id: str = "unknown", audit: Any = None
) -> Dict[str, Any]:
    """
    Process a distributed command.
    
    This is the main entry point for distributed command execution.
    Commands are serialized as JSON strings and deserialized here for execution.
    
    Args:
        command_data: Serialized command data (JSON string)
        worker_id: This worker's id, resolved by the caller
        
    Returns:
        Dict containing command execution result
    """
    start_time = time.time()
    transport_task_id = current_transport_task_id()
    tenant_token = None
    wake_token = None
    watchdog_token: Optional[int] = None
    
    try:
        logger.debug("process_distributed_command_start", worker_id=worker_id)

        # Import here to avoid circular dependencies
        from motet.core.commands.distributed import DistributedCommand
        
        # Deserialize the command
        try:
            command = DistributedCommand.deserialize_from_transport(command_data)
            # The budget a slice hands its children counts from when this slice started: the
            # context's ``created_at`` is when the command was made, before any queue wait or
            # earlier slice of a resumable command.
            command.distribution_started_at = datetime.utcnow()
            if audit is not None:
                audit.note_command(command)  # what it acts on, for its final audit event
            logger.debug(
                "process_distributed_command_deserialized",
                worker_id=worker_id,
                command_id=command.command_id,
                command_type=command.get_command_type(),
            )
            
            # Extract task_id from command's distributed context for event tracking
            # This ensures all commands in the same task flow use the same task_id
            task_id = command.distributed_context.task_id if command.distributed_context else transport_task_id
            from motet.core.distributed.task_control import bind_task_key_tenant

            tenant_token = bind_task_key_tenant(
                getattr(command.distributed_context, "tenant_id", None)
            )
            from motet.core.distributed.tenant_keys import is_platform_tenant_id
            from motet.core.distributed.tenant_valkey_sleep import command_tenants, enter_waking

            envelope_tenant = str(getattr(command.distributed_context, "tenant_id", None) or "")
            if is_platform_tenant_id(envelope_tenant):
                # The platform's own command is the work of the tenants its data names (ensure acme's seat): their
                # Valkeys wake when it reaches them; one that names none wakes no one. A tenant's command wakes
                # only its own tenant, whatever its data names.
                wake_token = enter_waking(envelope_tenant, *command_tenants(command))
            from motet.core.workers.sync_portal import has_command_portal
            from motet.core.workers.loop_watchdog import (
                is_watchdog_loop_thread,
                push_running_command,
            )

            if has_command_portal() and is_watchdog_loop_thread():
                watchdog_token = push_running_command(
                    command_type=command.get_command_type(),
                    command_id=command.command_id,
                    preferred_pool_type=getattr(
                        command.distributed_context, "preferred_pool_type", None
                    ),
                )
            
        except Exception as e:
            logger.error(
                "process_distributed_command_deserialize_failed",
                worker_id=worker_id,
                error=str(e),
                error_type=type(e).__name__,
                command_data_type=type(command_data).__name__,
                command_data=content_shape(command_data),
                exc_info=True,
            )
            return _answer_undeserializable(
                command_data, e, worker_id=worker_id, waiter_id=transport_task_id, start_time=start_time,
            )
        
        # The command's component must be one this worker's image implements.
        refused = _component_refused(command, worker_id=worker_id, waiter_id=transport_task_id, start_time=start_time)
        if refused is not None:
            return refused

        # A seat's entry on a worker that serves the whole fleet: only the
        # seat requests that worker answers for one tenant.
        seat_refusal = _seat_request_refusal(command)
        if seat_refusal:
            logger.error("stamped_command_type_refused", worker_id=worker_id, reason=seat_refusal)
            return _answer_error(command, seat_refusal, REFUSED_SEAT_REQUEST, worker_id=worker_id,
                                   waiter_id=transport_task_id, start_time=start_time)

        # User grant (ADR-0158): its jti goes on the audit row; checked before
        # the command runs, refused only under MOTET_USER_GRANT_MODE=enforce.
        from motet.core.security.user_grant_dispatch import remint_for_resume

        remint_for_resume(command)  # a resumed slice's grant may have expired while it waited
        refused = _grant_refused(command, audit=audit, worker_id=worker_id, waiter_id=transport_task_id,
                                 start_time=start_time)
        if refused is not None:
            return refused

        # ADR-0131: live-index registration is best-effort and must not skip
        # the cancel gate if it fails.
        motet_task_id, parent_command_id, cancel_scopes = _command_cancel_scopes(
            command
        )
        try:
            from motet.core.distributed.task_control import register_live_task

            # A stopped turn's resume slice keeps the task's cancelled row: it only stores the exchange.
            if motet_task_id and not parent_command_id and not _stopped_turn_resume(command, cancel_scopes):
                register_live_task(
                    motet_task_id,
                    tenant_id=getattr(command.distributed_context, "tenant_id", None),
                    principal_id=getattr(
                        command.distributed_context, "principal_id", None
                    ),
                    project_id=getattr(command.distributed_context, "project_id", None),
                    conversation_id=getattr(
                        command.distributed_context, "conversation_id", None
                    ),
                    command_type=command.get_command_type(),
                    root_command_id=command.command_id,
                )
        except Exception as e:
            logger.warning(
                "process_distributed_command_live_register_failed",
                worker_id=worker_id,
                command_id=getattr(command, "command_id", None),
                error=str(e),
                exc_info=True,
            )

        try:
            cancelled = dispatch_cancel_gate_result(
                command,
                start_time=start_time,
                worker_id=worker_id,
                transport_task_id=transport_task_id,
                cancel_scopes=cancel_scopes,
                motet_task_id=motet_task_id,
            )
            if cancelled is not None:
                _write_task_end(command, CANCELLED, result=cancelled)
                return cancelled
        except Exception as e:
            logger.error(
                "process_distributed_command_cancel_gate_failed",
                worker_id=worker_id,
                command_id=getattr(command, "command_id", None),
                error=str(e),
                exc_info=True,
            )
            from motet.core.distributed.task_control import (
                build_task_cancelled_response,
            )

            execution_time = int((time.time() - start_time) * 1000)
            refused = build_task_cancelled_response(
                command_id=command.command_id,
                command_type=command.get_command_type(),
                task_id=motet_task_id,
                execution_time_ms=execution_time,
                reason="Task cancelled (dispatch gate failed closed)",
            )
            return {
                "status": "completed",
                "result": refused,
                "command_type": command.get_command_type(),
                "command_id": command.command_id,
                "execution_time_ms": execution_time,
                "worker_id": worker_id,
                "task_id": transport_task_id,
                "cancelled": True,
            }

        # Increment active command count - READINESS SERVICE.
        # Pair with decrement in the execute finally; skip decrement if
        # increment never landed so we cannot steal a sibling's slot.
        counted_active = False
        try:
            from ..distributed.worker_readiness import get_readiness_service
            
            readiness_service = get_readiness_service()
            readiness_service.increment_active_commands(worker_id)
            counted_active = True
        except Exception as e:
            logger.warning(
                "readiness_increment_active_commands_failed",
                worker_id=worker_id,
                error=str(e),
                exc_info=True,
            )
        
        # Execute the command
        logger.debug(
            "process_distributed_command_execute_start",
            worker_id=worker_id,
            command_id=command.command_id,
            command_type=command.get_command_type(),
        )
        
        # The command's started event: ids and the tool name, never its data.
        _publish_lifecycle(command, "started", status="started", worker_id=worker_id, task_id=task_id,
                           started_at=datetime.utcnow().isoformat())
        
        # Import consolidated worker context creation
        from .tasks import _create_worker_context
        from .invoker_context import set_worker_context, set_current_command_id, clear_current_command_id

        grant_token = None
        try:
            # Get worker context for command execution (now sync)
            worker_context = _create_worker_context()
            
            # Set the worker context for this execution thread
            set_worker_context(worker_context)
            
            # Set the current command ID for parent tracking
            set_current_command_id(command.command_id)
            # The command's user grant: the commands it creates carry it.
            from .invoker_context import set_current_user_grant

            grant_token = set_current_user_grant(getattr(command.distributed_context, "user_grant", None))
            
            # The cmd:meta row: parent link, loop round, the resumed slice's epoch.
            _store_executing_metadata(command, worker_id=worker_id, task_id=task_id,
                                      resume_epoch=_resume_epoch_for_meta(command))

            # Execute the command directly (now sync)
            result = command.execute(worker_context)
            
            execution_time = int((time.time() - start_time) * 1000)
            
            # Update command metadata: suspended waits write status=suspended
            # plus resume_epoch; the finishing slice writes completed and
            # keeps resume_epoch when this slice already resumed.
            _slice_suspended = isinstance(result, dict) and result.get("status") == "suspended"
            if not _slice_suspended:
                _done_epoch = _resume_epoch_for_meta(command)
                _done_meta: Dict[str, Any] = {"resume_epoch": _done_epoch} if _done_epoch is not None else {}
                _mark_command_metadata(command, worker_id=worker_id, status="completed",
                                       completed_at=datetime.utcnow().isoformat(), duration_ms=execution_time,
                                       **_done_meta)
            else:
                _suspend_epoch = result.get("resume_epoch") if isinstance(result, dict) else None
                _mark_command_metadata(command, worker_id=worker_id, status="suspended",
                                       **({"resume_epoch": _suspend_epoch} if _suspend_epoch is not None else {}))

        finally:
            # Always clear the command context when done
            clear_current_command_id()
            if grant_token is not None:
                from .invoker_context import reset_current_user_grant

                reset_current_user_grant(grant_token)
            
            # ALWAYS decrement when increment landed — even on exceptions
            # or a suspended slice (the slot is free once this slice ends).
            if counted_active:
                try:
                    from ..distributed.worker_readiness import get_readiness_service
                    
                    readiness_service = get_readiness_service()
                    readiness_service.decrement_active_commands(worker_id)
                except Exception as e:
                    logger.warning(
                        "readiness_decrement_active_commands_failed",
                        worker_id=worker_id,
                        error=str(e),
                        exc_info=True,
                    )
        
        execution_time = int((time.time() - start_time) * 1000)
        
        logger.debug(
            "process_distributed_command_execute_complete",
            worker_id=worker_id,
            command_id=command.command_id,
            command_type=command.get_command_type(),
            execution_time_ms=execution_time,
        )

        # Continuation (journaled re-entry): a suspended slice ends without
        # completing the command. No cmd:outcome persist, no waiter wake, no
        # live-task unregister — the resume slice reuses this slice's waiter
        # id, so whichever slice finally completes wakes the parked parent.
        if isinstance(result, dict) and result.get("status") == "suspended":
            logger.info(
                "process_distributed_command_suspended",
                worker_id=worker_id,
                command_id=command.command_id,
                command_type=command.get_command_type(),
                resume_epoch=result.get("resume_epoch"),
                execution_time_ms=execution_time,
            )
            return {
                "status": "suspended",
                "command_id": command.command_id,
                "command_type": command.get_command_type(),
                "resume_epoch": result.get("resume_epoch"),
                "task_id": transport_task_id,
                "worker_id": worker_id,
                "execution_time_ms": execution_time,
            }
        
        # What the root ended as, for its live row and its ``task_end`` frame.
        ended_as, end_error_type, end_error_message = classify_result(result)
        # ADR-0131: a finished root leaves the live listing; its row keeps the
        # status for the stream's hour, unless operator cancel already marked
        # it cancelled (those rows linger until TTL).
        try:
            _unregister_root_live_task_unless_cancelled(command, status=ended_as)
        except Exception as live_err:
            logger.warning(
                "process_distributed_command_live_unregister_failed",
                error=str(live_err),
            )

        envelope = _completed_envelope(command, result, worker_id=worker_id, transport_task_id=transport_task_id,
                                       execution_time=execution_time)
        persist_command_wait_outcome(command, envelope, waiter_id=transport_task_id)
        # A watcher's last frame, after the outcome the result route reads.
        _write_task_end(command, ended_as, result=result, error_type=end_error_type, error_message=end_error_message)
        # The completion event (``failed`` for an error envelope) goes out once the outcome is
        # stored: it carries no result, and a consumer that needs one reads it from cmd:outcome.
        _publish_finished(command, result, worker_id=worker_id, task_id=task_id, execution_time=execution_time,
                          start_time=start_time)
        _maybe_resume_continuation_parent(command)
        return envelope
            
    except Exception as e:
        execution_time = int((time.time() - start_time) * 1000)
        logger.error(
            "process_distributed_command_failed",
            worker_id=worker_id,
            error=str(e),
            exc_info=True,
        )
        
        # The command's cmd:meta row at failed and its failed event (the error's type, never its
        # message), when the command was created. The active count is decremented in the finally above.
        command_obj = locals().get("command")
        if command_obj is not None:
            _record_command_failure(command_obj, e, worker_id=worker_id, task_id=locals().get("task_id", transport_task_id),
                                    execution_time=execution_time)

        try:
            if command_obj is not None:
                _unregister_root_live_task_unless_cancelled(command_obj, status=FAILED)
        except Exception as live_err:
            logger.warning(
                "process_distributed_command_live_unregister_failed",
                error=str(live_err),
            )

        try:
            from motet.core.seat import tenant_log

            tenant_log.emit_command_failure(
                command_obj.get_command_type() if command_obj is not None and hasattr(command_obj, "get_command_type")
                else "unknown",
                e,
                command_id=getattr(command_obj, "command_id", None),
            )
        except Exception as log_err:
            logger.warning("process_distributed_command_tenant_log_failed", error=str(log_err))
        return _answer_error(command_obj, str(e), type(e).__name__, worker_id=worker_id,
                             waiter_id=transport_task_id, start_time=start_time)
    finally:
        if watchdog_token is not None:
            try:
                from motet.core.workers.loop_watchdog import pop_running_command

                pop_running_command(watchdog_token)
            except Exception as exc:
                logger.warning("loop_watchdog_pop_failed", error=str(exc), error_type=type(exc).__name__)
        if tenant_token is not None:
            from motet.core.distributed.task_control import reset_task_key_tenant

            reset_task_key_tenant(tenant_token)
        if wake_token is not None:
            from motet.core.distributed.tenant_valkey_sleep import exit_waking

            exit_waking(wake_token)
