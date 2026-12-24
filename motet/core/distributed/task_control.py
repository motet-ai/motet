"""
Motet - Task-Level Cooperative Cancel Control

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Sticky Redis cancel control plane. Writes
    ``{tenant}:task:control:{scope_id}`` as source of truth (task id, root
    command id, or workflow_run_id; a tenant is required). Commands carry a small ``cancel_scopes`` list and
    honor with one variadic ``EXISTS``. Parked ``WorkerCommunicator`` waiters
    use per-waiter ``LPUSH``/``BLPOP`` wakes (cancel + command result) with
    Redis hash tags so both keys share a cluster slot — no pub/sub and no
    broker-result poll. Parents read SUCCESS/FAILURE from Motet
    ``cmd:outcome:{command_id}`` after the wake (issue #229).     Gather/map
    fan-in uses ``wait_for_command_outcomes`` over those same wakes
    (issue #242) — leftover unary waits run concurrently via
    ``portal_run_many`` (one hash-tagged BLPOP per waiter). Not EventBus
    completion events. Redis probe errors
    are tri-state (not treated as "not cancelled"). Also maintains an
    ephemeral live task index for ``GET /api/v1/tasks/live``.

Dependencies:
    - motet.core.checkpoints.redis_store: JSON blob store/load helpers
    - motet.core.distributed.redis_manager: Redis clients for wake / EXISTS
    - motet.core.workers.sync_portal: await BLPOP when a command portal is open
    - structlog: Structured logging

Usage:
    from motet.core.distributed.task_control import (
        request_task_cancel,
        is_task_cancelled,
        wait_for_command_outcome,
        wait_for_command_outcomes,
        signal_command_result,
        register_live_task,
        unregister_live_task,
        get_live_task,
        list_live_tasks,
    )

    request_task_cancel(task_id, reason="operator", principal_id="u1")
    waited = wait_for_command_outcome(task_id, transport_task_id, timeout_seconds=60)
    # waited.outcome is "cancelled" | "completed" | "timeout"

Notes:
    - A schedule's fire puts ``schedule:<mark>`` among its command's cancel
      scopes (``carry_schedule_fire``; the mark is the schedule's id and
      the digest of what it runs, ``fire_mark``). Children inherit the
      list, so ``fired_by_schedule`` answers for any command whether a
      schedule started the work it belongs to (``fire_of`` for a
      command's context), and ``fire_parts`` which schedule and which
      target.
    - Empty / missing ``task_id`` → cancel checks are no-ops (active / False).
    - Sticky until TTL; do not clear on each honor (children must keep seeing it).
    - Wake is for latency; sticky EXISTS / result-done is authoritative after wake.
    - A waiter that sees both a cancel and its command's result-done reports
      completed. A command that gives up (``defer_own_scope_cancel``) has its
      scope cancelled by the task layer only after its error outcome is
      stored and signalled (``cancel_deferred_own_scope``), so its caller
      reads the error and its subtree is still cancelled.
    - Honor points (pre-send / dispatch) treat Redis errors as cancelled (fail closed).
      ``first_cancelled_scope`` only names the cancelled scope after that
      decision; a Redis error there is logged at warning and names none.
    - The wait loop uses tri-state probes: unknown backs off, it does not mean "not cancelled".
    - Cancel fans out via waiter registry (BLPOP is 1:1; shared list would drop waiters).
    - The ``task_cancelled`` stream event sets the task stream's TTL with its XADD.
    - Gather leftover waits are parallel unary BLPOPs, not one cross-slot BLPOP.
    - Authz for HTTP cancel lives at the API boundary (owning principal).
    - A root's live row is registered when it starts (``status`` ``running``;
      ``starting`` from the API that dispatched it without waiting) and, when
      the root ends, leaves the live listing but keeps the row with the
      final status for the task stream's hour (``unregister_live_task``), so
      the owner can still read the task's stream and result.
    - Task keys are tenant-prefixed via ``tenant_keys`` helpers. Bind tenant
      for the command lifetime (``bind_task_key_tenant``) or pass ``tenant_id``.
    - Probe / registry / wake / live-index ops use the portal-aware client
      facade (``get_portal_redis_client``): on a command portal they await
      the async client; off-portal they use the sync client.
      ``list_live_tasks`` (API listing) stays sync.
"""

from __future__ import annotations

import time
from contextvars import ContextVar, Token
from typing import Any, Callable, Dict, List, Literal, NamedTuple, Optional, Sequence, Tuple

import structlog

from motet.core.checkpoints.redis_store import load_json_blob, store_json_blob
from motet.core.distributed.tenant_keys import (
    normalize_tenant_id,
    TASK_RESPONSE_STREAM_TTL_SECONDS,
    task_control_key,
    task_live_key,
    task_response_stream,
    task_result_done_key,
    task_wake_key,
    task_waiters_key,
    tasks_live_index_key,
)
from motet.core.utils.env import env_int
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

_SERVICE = "task_control"
_task_key_tenant: ContextVar[Optional[str]] = ContextVar(
    "motet_task_key_tenant", default=None
)

TASK_CONTROL_TTL_SECONDS = env_int("MOTET_TASK_CONTROL_TTL_SECONDS", 6 * 3600)
TASK_LIVE_TTL_SECONDS = env_int("MOTET_TASK_LIVE_TTL_SECONDS", 6 * 3600)
WAITER_TTL_SECONDS = env_int("MOTET_TASK_WAITER_TTL_SECONDS", 7200)
RESULT_DONE_TTL_SECONDS = env_int("MOTET_TASK_RESULT_DONE_TTL_SECONDS", 300)
# BLPOP chunk: wake is still instant; this only bounds how often we re-check
# stickies / result-done if a wake is missed.
WAIT_BLPOP_CHUNK_SECONDS = env_int("MOTET_TASK_WAIT_BLPOP_SECONDS", 15)
WAIT_BLPOP_ERROR_BACKOFF_INITIAL_SECONDS = 0.05
WAIT_BLPOP_ERROR_BACKOFF_MAX_SECONDS = 5.0

TASK_CANCELLED_CODE = "task_cancelled"

CommandWaitOutcome = Literal["cancelled", "completed", "timeout", "reclaimed"]
TaskCancelProbe = Literal["cancelled", "active", "unknown"]
ResultDoneProbe = Literal["done", "pending", "unknown"]


class CommandWaitResult(NamedTuple):
    """Wait-loop result. ``cancelled_scope`` is set only when ``outcome`` is cancelled."""

    outcome: CommandWaitOutcome
    cancelled_scope: Optional[str] = None


def normalize_cancel_scopes(scopes: Optional[Sequence[str]]) -> List[str]:
    """Deduplicate scope ids, preserving order. Empty strings dropped."""
    out: List[str] = []
    seen: set[str] = set()
    for raw in scopes or []:
        sid = (raw or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        out.append(sid)
    return out


def append_cancel_scope(scopes: Optional[Sequence[str]], scope_id: Optional[str]) -> List[str]:
    """Return scopes with ``scope_id`` appended if non-empty and not already present."""
    out = normalize_cancel_scopes(scopes)
    sid = (scope_id or "").strip()
    if sid and sid not in out:
        out.append(sid)
    return out


#: The scope a schedule's fire carries beside its ids: ``schedule:<mark>``, a mark being the schedule's id
#: and, after a colon, the digest of what the schedule runs (``fire_mark``).
SCHEDULE_FIRE_SCOPE_PREFIX = "schedule:"


def fire_mark(schedule_id: Optional[str], target: Optional[str] = None) -> str:
    """One fire's mark: ``<schedule_id>``, or ``<schedule_id>:<target>`` with the digest of the schedule's
    target; "" for no schedule."""
    sid, digest = (schedule_id or "").strip(), (target or "").strip()
    if not sid:
        return ""
    return f"{sid}:{digest}" if digest else sid


def fire_parts(mark: Optional[str]) -> Tuple[str, str]:
    """A fire's mark as ``(schedule_id, target)``; the target is "" for a mark that names none."""
    sid, _, digest = (mark or "").strip().partition(":")
    return sid, digest


def schedule_fire_scope(mark: Optional[str]) -> str:
    """The cancel scope of a fire with this mark; "" for no mark."""
    text = (mark or "").strip()
    return f"{SCHEDULE_FIRE_SCOPE_PREFIX}{text}" if text else ""


def fired_by_schedule(scopes: Optional[Sequence[str]]) -> Optional[str]:
    """The mark of the schedule's fire these scopes belong to, or None for work no schedule fired.

    A fire's command carries ``schedule:<mark>`` among its cancel scopes
    (``carry_schedule_fire``) and every command it dispatches inherits the
    list, so this answers for any command under a fire. ``fire_parts``
    reads the schedule's id and its target's digest from the mark.
    """
    if not isinstance(scopes, (list, tuple)):
        return None
    for raw in scopes:
        sid = raw.strip() if isinstance(raw, str) else ""
        if sid.startswith(SCHEDULE_FIRE_SCOPE_PREFIX) and len(sid) > len(SCHEDULE_FIRE_SCOPE_PREFIX):
            return sid[len(SCHEDULE_FIRE_SCOPE_PREFIX):]
    return None


def fire_of(motet: Any) -> Optional[str]:
    """The mark of the schedule's fire a command's context belongs to (``fired_by_schedule`` over its cancel
    scopes); None for work no schedule fired, and for no context."""
    return fired_by_schedule(getattr(motet, "cancel_scopes", None))


def carry_schedule_fire(context: Any, mark: Optional[str]) -> None:
    """Put a fire's scope on a command's context, so its children inherit it; nothing for no mark.

    Called where a fire's command is built and where a turn a fire
    suspended is resumed as a new root. The command's own scope and its
    other scopes are left as they are.
    """
    scope = schedule_fire_scope(mark)
    if context is None or not scope:
        return
    context.cancel_scopes = append_cancel_scope(getattr(context, "cancel_scopes", None), scope)


def apply_command_cancel_scopes(command: Any) -> None:
    """Fill ``cancel_scopes`` / ``own_cancel_scope`` after ``command_id`` exists.

    Roots push ``command_id`` (and keep ``task_id`` as the outermost scope).
    Nested commands inherit only; they do not push unless a later opt-in
    (e.g. ``workflow_run_id``) calls ``push_own_cancel_scope``.
    """
    ctx = getattr(command, "distributed_context", None)
    if ctx is None:
        return
    task_id = (getattr(ctx, "task_id", None) or "").strip()
    scopes = append_cancel_scope(getattr(ctx, "cancel_scopes", None), task_id)
    parent = (getattr(ctx, "parent_command_id", None) or "").strip()
    own = (getattr(ctx, "own_cancel_scope", None) or "").strip() or None
    command_id = (getattr(command, "command_id", None) or "").strip()
    if not parent and command_id:
        scopes = append_cancel_scope(scopes, command_id)
        own = own or command_id
    ctx.cancel_scopes = scopes
    ctx.own_cancel_scope = own


def push_own_cancel_scope(command: Any, scope_id: Optional[str]) -> None:
    """Opt-in: this command is a cancellable subtree (e.g. workflow run)."""
    ctx = getattr(command, "distributed_context", None)
    sid = (scope_id or "").strip()
    if ctx is None or not sid:
        return
    ctx.cancel_scopes = append_cancel_scope(getattr(ctx, "cancel_scopes", None), sid)
    ctx.own_cancel_scope = sid


def cancel_own_scope_for_command(
    command: Any,
    *,
    reason: Optional[str] = None,
    source: Optional[str] = None,
) -> bool:
    """Cancel the scope this command pushed, if any. Nested leaves are a no-op.

    When the command pushed its own ``command_id`` (roots), also write the
    product ``task_id`` sticky so the live index and operator API stay in sync.
    """
    ctx = getattr(command, "distributed_context", None)
    if ctx is None:
        return False
    scope = (getattr(ctx, "own_cancel_scope", None) or "").strip()
    if not scope:
        return False
    principal_id = getattr(ctx, "principal_id", None)
    tenant_id = getattr(ctx, "tenant_id", None)
    request_scope_cancel(
        scope,
        reason=reason,
        principal_id=principal_id,
        source=source,
        tenant_id=tenant_id,
    )
    command_id = (getattr(command, "command_id", None) or "").strip()
    task_id = (getattr(ctx, "task_id", None) or "").strip()
    if task_id and command_id and scope == command_id and scope != task_id:
        request_scope_cancel(
            task_id,
            reason=reason,
            principal_id=principal_id,
            source=source,
            tenant_id=tenant_id,
        )
    return True


_OWN_SCOPE_CANCEL_AFTER_OUTCOME = "_own_scope_cancel_after_outcome"


def defer_own_scope_cancel(
    command: Any,
    *,
    reason: Optional[str] = None,
    source: Optional[str] = None,
) -> None:
    """Record that ``command`` gave up; its scope is cancelled after its outcome.

    The task layer calls ``cancel_deferred_own_scope`` once ``cmd:outcome`` is
    stored and the waiter is signalled, so the waiter woken by this cancel
    finds the command's error instead of reporting a cancellation.
    """
    setattr(command, _OWN_SCOPE_CANCEL_AFTER_OUTCOME, {"reason": reason, "source": source})


def cancel_deferred_own_scope(command: Any) -> bool:
    """Run the own-scope cancel ``defer_own_scope_cancel`` recorded, once."""
    pending = getattr(command, _OWN_SCOPE_CANCEL_AFTER_OUTCOME, None)
    if not isinstance(pending, dict):
        return False
    setattr(command, _OWN_SCOPE_CANCEL_AFTER_OUTCOME, None)
    return cancel_own_scope_for_command(
        command, reason=pending.get("reason"), source=pending.get("source")
    )


def _normalize_task_id(task_id: Optional[str]) -> str:
    return (task_id or "").strip()


def _normalize_waiter_id(waiter_id: Optional[str]) -> str:
    return (waiter_id or "").strip()


def bind_task_key_tenant(tenant_id: Optional[str]) -> Token:
    """Bind tenant for task-control / stream key helpers (command lifetime)."""
    tid = normalize_tenant_id(tenant_id) or None
    return _task_key_tenant.set(tid)


def reset_task_key_tenant(token: Token) -> None:
    """Restore the previous ``bind_task_key_tenant`` value."""
    _task_key_tenant.reset(token)


def _resolve_tenant(explicit: Optional[str] = None) -> Optional[str]:
    if explicit is not None and normalize_tenant_id(explicit):
        return normalize_tenant_id(explicit)
    return _task_key_tenant.get()


def control_key(task_id: str, tenant_id: Optional[str] = None) -> str:
    return task_control_key(_resolve_tenant(tenant_id), task_id)


def waiter_registry_key(task_id: str, tenant_id: Optional[str] = None) -> str:
    return task_waiters_key(_resolve_tenant(tenant_id), task_id)


def cancel_wake_key(waiter_id: str, tenant_id: Optional[str] = None) -> str:
    """Per-waiter cancel wake list, under the command's tenant (hash-tagged with the result keys)."""
    return task_wake_key(_resolve_tenant(tenant_id), waiter_id, "cancel")


def result_wake_key(waiter_id: str, tenant_id: Optional[str] = None) -> str:
    """Per-waiter result wake list (same hash tag as the cancel wake)."""
    return task_wake_key(_resolve_tenant(tenant_id), waiter_id, "result")


def result_done_key(waiter_id: str, tenant_id: Optional[str] = None) -> str:
    """Sticky result-done marker (survives BLPOP-before-wait race)."""
    return task_result_done_key(_resolve_tenant(tenant_id), waiter_id)


def live_meta_key(task_id: str, tenant_id: Optional[str] = None) -> str:
    return task_live_key(_resolve_tenant(tenant_id), task_id)


def live_index_key(*, tenant_id: Optional[str], principal_id: Optional[str]) -> str:
    return tasks_live_index_key(tenant_id, principal_id)


def peek_task_control(
    task_id: Optional[str],
    tenant_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Non-consuming read of sticky task control payload."""
    tid = _normalize_task_id(task_id)
    if not tid:
        return None
    return load_json_blob(
        _SERVICE,
        control_key(tid, tenant_id=tenant_id),
        error_label="task_control",
    )


def probe_scopes_cancelled(
    scopes: Optional[Sequence[str]],
    tenant_id: Optional[str] = None,
) -> TaskCancelProbe:
    """Tri-state check: any control key in ``scopes`` exists → cancelled.

    Key existence is the signal (``request_scope_cancel`` only writes cancel).
    One variadic ``EXISTS``. Redis errors → ``unknown``. Empty scopes → ``active``.
    """
    ids = normalize_cancel_scopes(scopes)
    if not ids:
        return "active"
    # Outside the try: a missing tenant is the caller's bug, not an unknown
    # Redis state that fails closed as "cancelled".
    keys = [control_key(sid, tenant_id=tenant_id) for sid in ids]
    try:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        if get_portal_redis_client(_SERVICE).exists(*keys):
            return "cancelled"
        return "active"
    except Exception as e:
        logger.warning(
            "task_control_scopes_cancelled_failed",
            scopes=ids,
            error=str(e),
            error_type=type(e).__name__,
        )
        return "unknown"


def probe_task_cancelled(
    task_id: Optional[str],
    tenant_id: Optional[str] = None,
) -> TaskCancelProbe:
    """Tri-state sticky check for a single task/scope id."""
    tid = _normalize_task_id(task_id)
    if not tid:
        return "active"
    return probe_scopes_cancelled([tid], tenant_id=tenant_id)


def is_cancelled(
    scopes: Optional[Sequence[str]],
    tenant_id: Optional[str] = None,
) -> bool:
    """Honor-point helper: refuse work unless every scope is known-active.

    Empty scopes → False. Redis errors → True (fail closed).
    """
    return probe_scopes_cancelled(scopes, tenant_id=tenant_id) != "active"


def is_task_cancelled(
    task_id: Optional[str],
    tenant_id: Optional[str] = None,
) -> bool:
    """Honor-point helper for a single task/scope id (fail closed on Redis errors)."""
    return probe_task_cancelled(task_id, tenant_id=tenant_id) != "active"


def first_cancelled_scope(
    scopes: Optional[Sequence[str]],
    tenant_id: Optional[str] = None,
) -> Optional[str]:
    """Name the first scope whose control key exists, or None.

    Callers decide *whether* work is cancelled with ``is_cancelled`` /
    ``probe_scopes_cancelled`` (which fail closed on a Valkey error) and use
    this only to name the scope (a ``wfrun-`` scope picks the workflow
    cancel code). A Valkey error here is logged at warning and answers None
    ("cancelled, scope unknown"); it never undoes the cancel decision.
    """
    ids = normalize_cancel_scopes(scopes)
    if not ids:
        return None
    keys = {sid: control_key(sid, tenant_id=tenant_id) for sid in ids}
    try:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        client = get_portal_redis_client(_SERVICE)
        for sid in ids:
            if client.exists(keys[sid]):
                return sid
    except Exception as e:
        logger.warning(
            "task_control_first_cancelled_scope_failed",
            scopes=ids,
            tenant_id=tenant_id,
            error=str(e),
            error_type=type(e).__name__,
        )
    return None


def register_command_waiter(
    task_id: Optional[str],
    waiter_id: str,
    *,
    scopes: Optional[Sequence[str]] = None,
    tenant_id: Optional[str] = None,
) -> None:
    """Register a parked parent under each cancel scope so any of them can wake it."""
    wid = _normalize_waiter_id(waiter_id)
    ids = append_cancel_scope(scopes, task_id)
    if not ids or not wid:
        return
    try:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        pipe = get_portal_redis_client(_SERVICE).pipeline()
        for sid in ids:
            reg = waiter_registry_key(sid, tenant_id=tenant_id)
            pipe.sadd(reg, wid)
            pipe.expire(reg, WAITER_TTL_SECONDS)
        pipe.expire(cancel_wake_key(wid, tenant_id), WAITER_TTL_SECONDS)
        pipe.expire(result_wake_key(wid, tenant_id), WAITER_TTL_SECONDS)
        pipe.execute()
    except Exception as e:
        logger.warning(
            "task_control_register_waiter_failed",
            task_id=task_id,
            scopes=ids,
            waiter_id=wid,
            error=str(e),
            error_type=type(e).__name__,
        )


def unregister_command_waiter(
    task_id: Optional[str],
    waiter_id: str,
    *,
    scopes: Optional[Sequence[str]] = None,
    tenant_id: Optional[str] = None,
) -> None:
    """Drop waiter registration and wake lists (best-effort)."""
    wid = _normalize_waiter_id(waiter_id)
    if not wid:
        return
    ids = append_cancel_scope(scopes, task_id)
    try:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        pipe = get_portal_redis_client(_SERVICE).pipeline()
        for sid in ids:
            pipe.srem(waiter_registry_key(sid, tenant_id=tenant_id), wid)
        pipe.delete(
            cancel_wake_key(wid, tenant_id), result_wake_key(wid, tenant_id), result_done_key(wid, tenant_id)
        )
        pipe.execute()
    except Exception as e:
        logger.debug(
            "task_control_unregister_waiter_failed",
            task_id=task_id,
            waiter_id=wid,
            error=str(e),
        )


def probe_command_result_done(waiter_id: Optional[str], tenant_id: Optional[str] = None) -> ResultDoneProbe:
    """Tri-state result-done check. Redis errors → ``unknown``, not pending."""
    wid = _normalize_waiter_id(waiter_id)
    if not wid:
        return "pending"
    try:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        if get_portal_redis_client(_SERVICE).exists(result_done_key(wid, tenant_id)):
            return "done"
        return "pending"
    except Exception as e:
        logger.debug(
            "task_control_result_done_check_failed",
            waiter_id=wid,
            error=str(e),
        )
        return "unknown"


def signal_command_result(waiter_id: Optional[str], tenant_id: Optional[str] = None) -> None:
    """Mark result done + LPUSH result wake (call after Motet ``cmd:outcome`` is stored).

    The keys are the command's tenant's: ``tenant_id``, or the tenant bound for the task.
    """
    wid = _normalize_waiter_id(waiter_id)
    if not wid:
        return
    try:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        wake = result_wake_key(wid, tenant_id)
        pipe = get_portal_redis_client(_SERVICE).pipeline()
        pipe.set(result_done_key(wid, tenant_id), "1", ex=RESULT_DONE_TTL_SECONDS)
        pipe.lpush(wake, "result")
        pipe.expire(wake, min(300, WAITER_TTL_SECONDS))
        pipe.execute()
    except Exception as e:
        logger.warning(
            "task_control_signal_result_failed",
            waiter_id=wid,
            error=str(e),
            error_type=type(e).__name__,
        )


def _wake_registered_cancel_waiters(
    task_id: str,
    tenant_id: Optional[str] = None,
) -> int:
    """LPUSH cancel onto each registered waiter's private list. Returns count."""
    from motet.core.distributed.redis_manager import get_portal_redis_client

    client = get_portal_redis_client(_SERVICE)
    try:
        members = client.smembers(waiter_registry_key(task_id, tenant_id=tenant_id)) or set()
    except Exception as e:
        logger.warning(
            "task_control_list_waiters_failed",
            task_id=task_id,
            error=str(e),
            error_type=type(e).__name__,
        )
        return 0

    woken = 0
    for raw in members:
        wid = redis_text(raw)
        if not wid:
            continue
        try:
            key = cancel_wake_key(wid, tenant_id)
            pipe = client.pipeline()
            pipe.lpush(key, "cancel")
            pipe.expire(key, min(300, WAITER_TTL_SECONDS))
            pipe.execute()
            woken += 1
        except Exception as e:
            logger.warning(
                "task_control_cancel_wake_lpush_failed",
                task_id=task_id,
                waiter_id=wid,
                error=str(e),
                error_type=type(e).__name__,
            )
    return woken


def _emit_task_cancelled_stream(
    task_id: str,
    *,
    reason: Optional[str],
    principal_id: Optional[str],
    source: Optional[str],
    tenant_id: Optional[str] = None,
) -> None:
    """Best-effort ``task_cancelled`` event on the unified task stream.

    The XADD and its EXPIRE go together: a cancel after the stream expired
    recreates it, and that stream must expire too.
    """
    try:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        stream_key = task_response_stream(_resolve_tenant(tenant_id), task_id)
        fields = {
            "event": "task_cancelled",
            "task_id": task_id,
            "reason": reason or "",
            "principal_id": principal_id or "",
            "source": source or "",
            "ts": str(time.time()),
        }
        pipe = get_portal_redis_client(_SERVICE).pipeline()
        pipe.xadd(stream_key, fields, maxlen=10000)
        pipe.expire(stream_key, TASK_RESPONSE_STREAM_TTL_SECONDS)
        pipe.execute()
    except Exception as e:
        logger.debug(
            "task_control_stream_event_failed",
            task_id=task_id,
            error=str(e),
            error_type=type(e).__name__,
        )


def request_scope_cancel(
    scope_id: Optional[str],
    *,
    reason: Optional[str] = None,
    principal_id: Optional[str] = None,
    source: Optional[str] = None,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Write sticky cancel for any scope id + LPUSH registered waiters. Idempotent.

    Same namespace as task cancel (``{tenant}:task:control:{scope_id}``).
    Live-index mark-cancelled and the unified task stream event run only when
    ``scope_id`` is a live orchestration task. The workflow-run index bridge
    always runs (empty index is a no-op) so admin cancel without live meta
    still stops durable runs.
    """
    sid = _normalize_task_id(scope_id)
    if not sid:
        raise ValueError("scope_id is required for request_scope_cancel")

    tenant = _resolve_tenant(tenant_id)
    if not tenant:
        raise ValueError(f"cancel of {sid!r} needs a tenant")
    meta = get_live_task(sid, tenant_id=tenant)
    is_live_task = bool(meta)
    existing = peek_task_control(sid, tenant_id=tenant)
    if existing and str(existing.get("action") or "") == "cancel":
        woken = _wake_registered_cancel_waiters(sid, tenant_id=tenant)
        _bridge_task_cancel_to_workflows(
            sid, tenant_id=tenant, reason=reason, principal_id=principal_id, source=source
        )
        logger.info(
            "scope_cancel_rewake",
            scope_id=sid,
            waiters_woken=woken,
            source=source,
        )
        return existing

    payload: Dict[str, Any] = {
        "action": "cancel",
        "requested_at": time.time(),
        "requested_by": principal_id,
        "reason": reason,
        "source": source or "api",
    }
    store_json_blob(
        _SERVICE,
        control_key(sid, tenant_id=tenant),
        payload,
        TASK_CONTROL_TTL_SECONDS,
        error_label="task_control",
    )
    woken = _wake_registered_cancel_waiters(sid, tenant_id=tenant)
    if is_live_task:
        _mark_live_task_cancelled(sid, reason=reason, tenant_id=tenant)
        _emit_task_cancelled_stream(
            sid,
            reason=reason,
            principal_id=principal_id,
            source=source,
            tenant_id=tenant,
        )
    _bridge_task_cancel_to_workflows(
        sid, tenant_id=tenant, reason=reason, principal_id=principal_id, source=source
    )
    logger.info(
        "scope_cancel_requested",
        scope_id=sid,
        reason=reason,
        principal_id=principal_id,
        source=source,
        waiters_woken=woken,
        product_task=is_live_task,
    )
    return payload


def request_task_cancel(
    task_id: Optional[str],
    *,
    reason: Optional[str] = None,
    principal_id: Optional[str] = None,
    source: Optional[str] = None,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Product task cancel — same writer as ``request_scope_cancel``."""
    tid = _normalize_task_id(task_id)
    if not tid:
        raise ValueError("task_id is required for request_task_cancel")
    payload = request_scope_cancel(
        tid,
        reason=reason,
        principal_id=principal_id,
        source=source,
        tenant_id=tenant_id,
    )
    _wake_waiting_turn(tid, tenant_id=_resolve_tenant(tenant_id))
    return payload


def _wake_waiting_turn(task_id: str, *, tenant_id: Optional[str]) -> None:
    """A turn that waits on its conversation's inbox holds no worker: resume it, so it sees that it was stopped."""
    row = get_live_task(task_id, tenant_id=tenant_id) or {}
    conversation_id = str(row.get("conversation_id") or "")
    if not conversation_id or not tenant_id:
        return
    try:
        from motet.core.conversations.inbox import ConversationInbox
        from motet.core.orchestration.turn.turn_inbox import wake_loop

        marker = ConversationInbox(tenant_id, conversation_id).marker()
        if marker is not None and marker.task_id == task_id and marker.wait:
            wake_loop(tenant_id, marker.wait)
    except Exception as exc:
        # The stop itself is written; the turn sees it when its sub-agents' next result wakes it.
        logger.error("stopped_turn_not_woken", task_id=task_id, conversation_id=conversation_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)


def _bridge_task_cancel_to_workflows(
    task_id: str,
    *,
    tenant_id: str,
    reason: Optional[str],
    principal_id: Optional[str],
    source: Optional[str],
) -> None:
    """Best-effort: cancel workflow runs indexed under this task (ADR-0131)."""
    try:
        from motet.core.workflow.checkpoint import (
            list_workflow_runs_for_task,
            request_workflow_run_control,
        )

        runs = list_workflow_runs_for_task(task_id, tenant_id)
    except Exception as e:
        logger.warning(
            "task_cancel_workflow_bridge_list_failed",
            task_id=task_id,
            error=str(e),
            error_type=type(e).__name__,
        )
        return

    bridge_reason = reason or "task_cancel"
    for ref in runs:
        run_id = (ref.get("workflow_run_id") or "").strip()
        if not run_id:
            continue
        try:
            request_workflow_run_control(
                tenant_id=ref.get("tenant_id") or None,
                project_id=ref.get("project_id") or "default",
                workflow_run_id=run_id,
                action="cancel",
                principal_id=principal_id,
                reason=bridge_reason,
            )
            logger.info(
                "task_cancel_workflow_bridged",
                task_id=task_id,
                workflow_run_id=run_id,
                source=source,
            )
        except Exception as e:
            logger.info(
                "task_cancel_workflow_bridge_skipped",
                task_id=task_id,
                workflow_run_id=run_id,
                error=str(e),
                error_type=type(e).__name__,
            )


def _cooperative_sleep(seconds: float) -> None:
    try:
        from motet.core.workers.concurrency_primitives import worker_sleep

        worker_sleep(seconds)
    except Exception:
        time.sleep(seconds)


def _wake_blpop(keys: Sequence[str], timeout: int) -> Optional[Any]:
    """BLPOP cancel/result wakes. Awaits when a command portal is open."""
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client(_SERVICE).blpop(list(keys), timeout=timeout)


def _blpop_timeout_seconds(
    remaining: float,
    *,
    next_ready_in: Optional[float],
    chunk: int,
) -> int:
    """Whole-second BLPOP timeout; never 0 (redis-py treats 0 as block forever)."""
    cap = min(float(max(1, chunk)), remaining)
    if next_ready_in is not None:
        cap = min(cap, max(next_ready_in, 1.0))
    return max(1, int(cap))


def _wait_is_cancelled(scopes: Sequence[str], tenant_id: Optional[str] = None) -> Optional[bool]:
    """True = cancelled, False = not cancelled, None = probe failed (unknown)."""
    probe = probe_scopes_cancelled(scopes, tenant_id=tenant_id)
    if probe == "cancelled":
        return True
    if probe == "unknown":
        return None
    return False


def wait_for_command_outcome(
    task_id: Optional[str],
    waiter_id: str,
    *,
    timeout_seconds: float,
    cancel_scopes: Optional[Sequence[str]] = None,
    tenant_id: Optional[str] = None,
    watch: Optional[Callable[[], Optional[str]]] = None,
    watch_every_seconds: float = 3.0,
    still_running: Optional[Callable[[], bool]] = None,
) -> CommandWaitResult:
    """Block on BLPOP cancel/result wakes until outcome or timeout.

    ``still_running`` is asked when ``timeout_seconds`` runs out: while it
    answers true the wait goes on for another ``timeout_seconds`` (a turn
    that suspends between steps outlasts its own limit, and its caller's
    wait follows it). One that raises is logged and read as false.

    ``watch`` runs every ``watch_every_seconds`` between wakes; when it
    returns ``"reclaimed"`` (the caller pulled its undelivered command back
    from a worker that left routing) the wait ends with that outcome.

    Registers the waiter under every ``cancel_scopes`` id (and ``task_id``)
    so any of those scopes can wake it.

    Redis errors are tri-state: unknown backs off instead of reading as
    "not cancelled" / "not done". The parent then loads the envelope from
    Motet ``cmd:outcome:{command_id}`` (issue #229) — this function only
    reports completed / cancelled / timeout.

    When cancelled, ``cancelled_scope`` is the first sticky scope so callers
    do not re-probe Redis to choose ``task_cancelled`` vs ``workflow_cancelled``.
    A cancel seen after the command's result-done is set reports completed.
    """
    tid = _normalize_task_id(task_id)
    wid = _normalize_waiter_id(waiter_id)
    if not wid:
        return CommandWaitResult("timeout")
    tenant_token = bind_task_key_tenant(tenant_id) if normalize_tenant_id(tenant_id) else None
    tenant = _resolve_tenant(tenant_id)

    scopes = append_cancel_scope(cancel_scopes, tid)
    chunk = max(1, WAIT_BLPOP_CHUNK_SECONDS)
    if watch is not None:
        chunk = max(1, min(chunk, int(watch_every_seconds) or 1))
    next_watch = time.time() + max(0.0, watch_every_seconds)
    backoff = WAIT_BLPOP_ERROR_BACKOFF_INITIAL_SECONDS

    cancel_key = cancel_wake_key(wid, tenant)
    result_key = result_wake_key(wid, tenant)
    deadline = time.time() + max(0.0, float(timeout_seconds))

    register_command_waiter(tid or None, wid, scopes=scopes, tenant_id=tenant)

    def _cancel_state() -> Optional[bool]:
        return _wait_is_cancelled(scopes, tenant_id=tenant)

    def _cancelled() -> CommandWaitResult:
        # A stored outcome wins over a cancel: a command that gives up stores
        # its error and signals before it cancels its own scope.
        if probe_command_result_done(wid, tenant) == "done":
            return _completed()
        return CommandWaitResult("cancelled", first_cancelled_scope(scopes, tenant_id=tenant))

    def _completed() -> CommandWaitResult:
        return CommandWaitResult("completed")

    def _timeout() -> CommandWaitResult:
        return CommandWaitResult("timeout")

    def _goes_on() -> bool:
        if still_running is None:
            return False
        try:
            return bool(still_running())
        except Exception as e:
            logger.warning("task_control_wait_still_running_failed", task_id=tid, waiter_id=wid, error=str(e),
                           error_type=type(e).__name__)
            return False

    try:
        cancel_state = _cancel_state()
        if cancel_state is True:
            return _cancelled()
        result_probe = probe_command_result_done(wid, tenant)
        if result_probe == "done":
            return _completed()

        while True:
            cancel_state = _cancel_state()
            if cancel_state is True:
                return _cancelled()
            result_probe = probe_command_result_done(wid, tenant)
            if result_probe == "done":
                return _completed()

            remaining = deadline - time.time()
            if remaining <= 0:
                if not _goes_on():
                    break
                deadline = time.time() + max(1.0, float(timeout_seconds))
                # The waiter's keys expire on their own clock: a wait that goes on registers again.
                register_command_waiter(tid or None, wid, scopes=scopes, tenant_id=tenant)
                continue

            if watch is not None and time.time() >= next_watch:
                next_watch = time.time() + max(0.0, watch_every_seconds)
                try:
                    if watch() == "reclaimed":
                        return CommandWaitResult("reclaimed")
                except Exception as e:  # a watch is advisory: the wait goes on
                    logger.warning("task_control_wait_watch_failed", waiter_id=wid, error=str(e))

            if cancel_state is None or result_probe == "unknown":
                logger.warning(
                    "task_control_wait_probe_unknown",
                    task_id=tid,
                    waiter_id=wid,
                    cancel_unknown=cancel_state is None,
                    result_unknown=result_probe == "unknown",
                    backoff_seconds=backoff,
                )
                _cooperative_sleep(backoff)
                backoff = min(
                    backoff * 2.0, WAIT_BLPOP_ERROR_BACKOFF_MAX_SECONDS
                )
                continue

            blpop_timeout = _blpop_timeout_seconds(
                remaining, next_ready_in=None, chunk=chunk
            )
            try:
                item = _wake_blpop([cancel_key, result_key], blpop_timeout)
                backoff = WAIT_BLPOP_ERROR_BACKOFF_INITIAL_SECONDS
            except Exception as e:
                logger.warning(
                    "task_control_blpop_failed",
                    task_id=tid,
                    waiter_id=wid,
                    error=str(e),
                    error_type=type(e).__name__,
                    backoff_seconds=backoff,
                )
                _cooperative_sleep(backoff)
                backoff = min(
                    backoff * 2.0, WAIT_BLPOP_ERROR_BACKOFF_MAX_SECONDS
                )
                continue

            if item is None:
                continue

            key_raw, _value = item
            key = redis_text(key_raw)
            if key == cancel_key:
                woken_cancel = _cancel_state()
                if woken_cancel is True:
                    return _cancelled()
                # Spurious cancel wake without sticky — keep waiting.
                continue
            if key == result_key:
                return _completed()
            woken_cancel = _cancel_state()
            if woken_cancel is True:
                return _cancelled()
            if probe_command_result_done(wid, tenant) == "done":
                return _completed()

        cancel_state = _cancel_state()
        if cancel_state is True:
            return _cancelled()
        if probe_command_result_done(wid, tenant) == "done":
            return _completed()
        return _timeout()
    finally:
        unregister_command_waiter(tid or None, wid, scopes=scopes, tenant_id=tenant)
        if tenant_token is not None:
            reset_task_key_tenant(tenant_token)


def _record_leftover_wait(
    results: Dict[str, CommandWaitResult],
    *,
    task_id: Optional[str],
    waiter_id: str,
    waited: Any,
) -> None:
    """Store one leftover wait result; failures become timeout."""
    if isinstance(waited, CommandWaitResult):
        results[waiter_id] = waited
        return
    if isinstance(waited, BaseException):
        logger.error(
            "wait_for_command_outcomes_leftover_failed",
            task_id=task_id,
            waiter_id=waiter_id,
            error=str(waited),
            error_type=type(waited).__name__,
            exc_info=True,
        )
    results[waiter_id] = CommandWaitResult("timeout")


def _wait_leftovers_parallel(
    still_waiting: Sequence[str],
    wait_one: Callable[[str], CommandWaitResult],
    *,
    task_id: Optional[str],
) -> Dict[str, CommandWaitResult]:
    """Run leftover unary waits concurrently.

    On a command portal this gathers so each BLPOP awaits the Taskiq loop.
    Without a portal it uses ``WorkerExecutor`` (API thread, unit tests).
    """
    from motet.core.workers.sync_portal import portal_run_many

    results: Dict[str, CommandWaitResult] = {}
    parts = portal_run_many(wait_one, [(wid,) for wid in still_waiting])
    for wid, waited in zip(still_waiting, parts):
        _record_leftover_wait(
            results, task_id=task_id, waiter_id=wid, waited=waited
        )
    return results


def wait_for_command_outcomes(
    task_id: Optional[str],
    waiter_ids: Sequence[str],
    *,
    timeout_seconds: float,
    cancel_scopes: Optional[Sequence[str]] = None,
    tenant_id: Optional[str] = None,
    watches: Optional[Dict[str, Callable[[], Optional[str]]]] = None,
    watch_every_seconds: float = 3.0,
) -> Dict[str, CommandWaitResult]:
    """Wait for many child result wakes (gather/map fan-in, issue #242).

    Each waiter hash-tags its own wake keys, so a single ``BLPOP`` across
    children is not cluster-safe. Probe sticky result-done, then run unary
    ``wait_for_command_outcome`` for leftovers in parallel (one BLPOP pair
    per waiter) via ``portal_run_many``. Shared ``cancel_scopes`` wake every
    parked leftover.
    Does not read a broker result backend.
    """
    deadline = time.time() + max(0.0, float(timeout_seconds))
    ordered: List[str] = []
    seen: set[str] = set()
    for raw in waiter_ids:
        wid = _normalize_waiter_id(raw)
        if not wid or wid in seen:
            continue
        seen.add(wid)
        ordered.append(wid)

    results: Dict[str, CommandWaitResult] = {}
    if not ordered:
        return results

    tenant = _resolve_tenant(tenant_id)
    scopes = append_cancel_scope(cancel_scopes, _normalize_task_id(task_id))
    if _wait_is_cancelled(scopes, tenant_id=tenant) is True:
        cancelled = CommandWaitResult("cancelled", first_cancelled_scope(scopes, tenant_id=tenant))
        return {
            wid: (
                CommandWaitResult("completed")
                if probe_command_result_done(wid, tenant) == "done"
                else cancelled
            )
            for wid in ordered
        }

    still_waiting: List[str] = []
    for wid in ordered:
        if probe_command_result_done(wid, tenant) == "done":
            results[wid] = CommandWaitResult("completed")
        else:
            still_waiting.append(wid)

    def _wait_one(wid: str) -> CommandWaitResult:
        remaining = deadline - time.time()
        if remaining <= 0:
            return CommandWaitResult("timeout")
        return wait_for_command_outcome(
            task_id,
            wid,
            timeout_seconds=remaining,
            cancel_scopes=cancel_scopes,
            tenant_id=tenant,
            watch=(watches or {}).get(wid),
            watch_every_seconds=watch_every_seconds,
        )

    if len(still_waiting) == 1:
        results[still_waiting[0]] = _wait_one(still_waiting[0])
    elif still_waiting:
        results.update(
            _wait_leftovers_parallel(still_waiting, _wait_one, task_id=task_id)
        )

    for wid in ordered:
        if wid not in results:
            results[wid] = CommandWaitResult("timeout")
    return results


def build_task_cancelled_response(
    *,
    command_id: str = "",
    command_type: str = "",
    task_id: str = "",
    execution_time_ms: float = 0,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Standard command error envelope with ``details.code=task_cancelled`` (ADR-0029)."""
    return {
        "status": "error",
        "data": None,
        "error": {
            "type": "TaskCancelled",
            "message": reason or "Task cancelled",
            "details": {"code": TASK_CANCELLED_CODE, "task_id": task_id},
            "recoverable": False,
            "retry_recommended": False,
        },
        "metadata": {
            "command_id": command_id,
            "command_type": command_type,
            "task_id": task_id,
            "execution_time_ms": execution_time_ms,
        },
        "warnings": [],
    }


def register_live_task(
    task_id: Optional[str],
    *,
    tenant_id: Optional[str] = None,
    principal_id: Optional[str] = None,
    project_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    command_type: Optional[str] = None,
    root_command_id: Optional[str] = None,
    status: str = "running",
) -> None:
    """Register or refresh a live task index entry (best-effort).

    ``status`` is ``running`` from the worker that took the root;
    ``starting`` from the API that dispatched it without waiting, so the
    row names its owner before any worker has it.
    """
    tid = _normalize_task_id(task_id)
    if not tid:
        return
    try:
        meta = {
            "task_id": tid,
            "tenant_id": tenant_id or "",
            "principal_id": principal_id or "",
            "project_id": project_id or "",
            "conversation_id": conversation_id or "",
            "command_type": command_type or "",
            "root_command_id": root_command_id or "",
            "status": status,
            "started_at": time.time(),
            "updated_at": time.time(),
        }
        store_json_blob(
            _SERVICE,
            live_meta_key(tid, tenant_id=tenant_id),
            meta,
            TASK_LIVE_TTL_SECONDS,
            error_label="task_live",
        )
        from motet.core.distributed.redis_manager import get_portal_redis_client

        idx = live_index_key(tenant_id=tenant_id, principal_id=principal_id)
        pipe = get_portal_redis_client(_SERVICE).pipeline()
        pipe.sadd(idx, tid)
        pipe.expire(idx, TASK_LIVE_TTL_SECONDS)
        pipe.execute()
    except Exception as e:
        logger.warning(
            "task_live_register_failed",
            task_id=tid,
            error=str(e),
            error_type=type(e).__name__,
        )


def _mark_live_task_cancelled(
    task_id: str,
    *,
    reason: Optional[str],
    tenant_id: Optional[str] = None,
) -> None:
    meta = get_live_task(task_id, tenant_id=tenant_id)
    if not meta:
        return
    meta["status"] = "cancelled"
    meta["updated_at"] = time.time()
    meta["cancel_reason"] = reason or ""
    try:
        store_json_blob(
            _SERVICE,
            live_meta_key(task_id, tenant_id=tenant_id or meta.get("tenant_id")),
            meta,
            TASK_LIVE_TTL_SECONDS,
            error_label="task_live",
        )
    except Exception as e:
        logger.debug(
            "task_live_mark_cancelled_failed",
            task_id=task_id,
            error=str(e),
        )


def unregister_live_task(
    task_id: Optional[str],
    *,
    tenant_id: Optional[str] = None,
    principal_id: Optional[str] = None,
    status: str = "ended",
) -> None:
    """The task ended: take it out of the live listing and keep its row, with ``status``, as long as its stream (best-effort).

    The row (owner, project, root command) is what lets the owner read the
    task's stream and result after the worker has finished, so it lives
    the stream's hour (``TASK_RESPONSE_STREAM_TTL_SECONDS``) rather than
    going at once; ``list_live_tasks`` reads the index set, which it leaves.
    """
    from motet.core.distributed.tenant_keys import TASK_RESPONSE_STREAM_TTL_SECONDS

    tid = _normalize_task_id(task_id)
    if not tid:
        return
    try:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        meta = get_live_task(tid, tenant_id=tenant_id)
        tenant = tenant_id or (meta or {}).get("tenant_id")
        principal = principal_id or (meta or {}).get("principal_id")

        if meta:
            store_json_blob(
                _SERVICE, live_meta_key(tid, tenant_id=tenant),
                {**meta, "status": status, "ended_at": time.time(), "updated_at": time.time()},
                TASK_RESPONSE_STREAM_TTL_SECONDS, error_label="task_live",
            )
        if tenant:
            get_portal_redis_client(_SERVICE).srem(live_index_key(tenant_id=tenant, principal_id=principal), tid)
    except Exception as e:
        logger.warning(
            "task_live_unregister_failed",
            task_id=tid,
            error=str(e),
            error_type=type(e).__name__,
        )


def get_live_task(
    task_id: Optional[str],
    tenant_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    tid = _normalize_task_id(task_id)
    if not tid:
        return None
    tenant = _resolve_tenant(tenant_id)
    if not tenant:
        return None  # a live record is under its tenant; without one there is none to read
    return load_json_blob(
        _SERVICE, live_meta_key(tid, tenant_id=tenant), error_label="task_live"
    )


def list_live_tasks(
    *,
    tenant_id: Optional[str],
    principal_id: Optional[str],
    conversation_id: Optional[str] = None,
    include_cancelled: bool = False,
) -> List[Dict[str, Any]]:
    """List in-flight tasks for the caller's tenant/principal scope.

    Cancelled rows linger until TTL for observability; omit them by default.
    """
    from motet.core.distributed.redis_manager import get_sync_redis_client

    client = get_sync_redis_client(_SERVICE)
    idx = live_index_key(tenant_id=tenant_id, principal_id=principal_id)
    unknown_idx = live_index_key(tenant_id=tenant_id, principal_id=None)
    try:
        members = set(client.smembers(idx) or set())
        caller_principal = (principal_id or "").strip()
        if caller_principal:
            members |= set(client.smembers(unknown_idx) or set())
    except Exception as e:
        logger.warning(
            "task_live_list_failed",
            tenant_id=tenant_id,
            principal_id=principal_id,
            error=str(e),
            error_type=type(e).__name__,
        )
        return []

    out: List[Dict[str, Any]] = []
    conv_filter = (conversation_id or "").strip()
    stale: List[str] = []
    for raw in members:
        tid = redis_text(raw)
        meta = get_live_task(tid, tenant_id=tenant_id)
        if not meta:
            stale.append(tid)
            continue
        if conv_filter and str(meta.get("conversation_id") or "") != conv_filter:
            continue
        if (
            not include_cancelled
            and str(meta.get("status") or "").strip().lower() == "cancelled"
        ):
            continue
        out.append(meta)
    if stale:
        try:
            client.srem(idx, *stale)
            if (principal_id or "").strip():
                client.srem(unknown_idx, *stale)
        except Exception:
            pass
    out.sort(key=lambda m: float(m.get("started_at") or 0), reverse=True)
    return out


def live_task_owned_by(
    meta: Dict[str, Any],
    *,
    principal_id: Optional[str],
    tenant_id: Optional[str] = None,
) -> bool:
    """True when the caller may view/cancel this live row.

    Matching principal wins. An empty owner (registration without
    ``principal_id``) is visible to any authenticated caller in the same
    tenant so GET/cancel does not 403 the actual owner. Empty caller is
    never authorized.
    """
    owner = str(meta.get("principal_id") or "").strip()
    caller = (principal_id or "").strip()
    if not caller:
        return False
    if owner:
        return owner == caller
    meta_tenant = normalize_tenant_id(meta.get("tenant_id"))
    caller_tenant = normalize_tenant_id(tenant_id)
    return bool(meta_tenant and caller_tenant and meta_tenant == caller_tenant)
