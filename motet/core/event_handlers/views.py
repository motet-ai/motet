"""
Motet - Event handlers: what Manage, the API and the CLI show of a tenant's handlers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    One row per handler of a tenant: its bundle, handler, kinds,
    ``where``, batching, ``run_as`` and scope; paused or active; events
    matched, delivered and failed; what waits (queued, in total and by
    project, to retry, in flight, dead) and why it waited (batches held while the bundle's seat
    woke, ``held_waking``, or by the invocation rate, ``held_invoke_rate``,
    and the last hold's reason and time); the last delivery and the last
    error. With the tenant's own counters (events dropped past the depth
    cap, passes held by a publish rate), its stream's backlog, and the
    handlers that left the tenant whose counters and dead letter are still
    kept (``removed``: when it left, until when they are kept). The detail
    adds the dead letter: each batch's id, project, tries, error, when, and
    its events' ids and kinds (never their data).

Dependencies:
    - motet.core.event_handlers.installed / keys / delivery: handlers, counters, dead letters

Usage:
    from motet.core.event_handlers.views import handlers_view, handler_detail
    rows = handlers_view(redis, "acme")
    one = handler_detail(redis, "acme", "shop:review")   # None when there is no such handler

Notes:
    - Reads only; the writes are ``set_paused`` and ``delivery.replay``.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from motet.core.event_handlers import keys
from motet.core.event_handlers.delivery import queued_projects
from motet.core.event_handlers.installed import InstalledHandler, controls, tenant_handlers
from motet.core.utils.redis_decode import redis_text


def _int(value: Any) -> int:
    try:
        return int(float(redis_text(value)))
    except (TypeError, ValueError):
        return 0


def _float(value: Any) -> Optional[float]:
    try:
        return float(redis_text(value))
    except (TypeError, ValueError):
        return None


def _queued_by_project(redis: Any, tenant_id: str, handler_id: str) -> Dict[str, int]:
    """How many events wait in each project's queue for the handler (empty queues left out)."""
    counts = {project: _int(redis.llen(keys.queue_key(tenant_id, handler_id, project)))
              for project in queued_projects(redis, tenant_id, handler_id)}
    return {project: n for project, n in counts.items() if n}


def _row(redis: Any, tenant_id: str, sub: InstalledHandler, control: Dict[str, Any]) -> Dict[str, Any]:
    queued = _queued_by_project(redis, tenant_id, sub.id)
    stats = {redis_text(k): redis_text(v) for k, v in (redis.hgetall(keys.stats_key(tenant_id, sub.id)) or {}).items()}
    return {
        "id": sub.id, "bundle_id": sub.bundle_id, "handler": sub.handler, "kinds": list(sub.kinds),
        "where": dict(sub.where), "batch": sub.batch, "window_seconds": sub.window_seconds, "run_as": sub.run_as,
        "concurrency": sub.concurrency, "scope": sub.scope, "event_model": sub.event_model,
        "bundle_version": sub.bundle_version, "paused": bool(control.get("paused")),
        "paused_by": control.get("changed_by") or None if control.get("paused") else None,
        "matched": _int(stats.get("matched")), "delivered": _int(stats.get("delivered")),
        "invocations": _int(stats.get("invocations")), "failed_tries": _int(stats.get("failed_tries")),
        "dead": _int(stats.get("dead")), "replayed": _int(stats.get("replayed")),
        "dropped_queue_full": _int(stats.get("dropped_queue_full")),
        "held_waking": _int(stats.get("held_waking")), "held_invoke_rate": _int(stats.get("held_invoke_rate")),
        "last_held_reason": stats.get("last_held_reason") or None, "last_held_at": _float(stats.get("last_held_at")),
        "queued": sum(queued.values()), "queued_by_project": queued,
        "retrying": _int(redis.zcard(keys.retry_key(tenant_id, sub.id))),
        "in_flight": _int(redis.hlen(keys.inflight_key(tenant_id, sub.id))),
        "dead_letter": _int(redis.hlen(keys.dead_key(tenant_id, sub.id))),
        "last_delivery_at": _float(stats.get("last_delivery_at")), "last_status": stats.get("last_status") or None,
        "last_error": stats.get("last_error") or None, "last_failure_at": _float(stats.get("last_failure_at")),
        "first_seen_ms": _int(control.get("first_seen_ms")) or None,
    }


def _removed_row(redis: Any, tenant_id: str, handler_id: str, control: Dict[str, Any]) -> Dict[str, Any]:
    stats = {redis_text(k): redis_text(v) for k, v in (redis.hgetall(keys.stats_key(tenant_id, handler_id)) or {}).items()}
    removed_at = float(control.get("removed_at") or 0)
    bundle_id, _, handler = handler_id.partition(":")
    return {
        "id": handler_id, "bundle_id": bundle_id, "handler": handler, "removed_at": removed_at,
        "kept_until": removed_at + keys.removed_retention_days() * 86_400,
        "delivered": _int(stats.get("delivered")), "invocations": _int(stats.get("invocations")),
        "failed_tries": _int(stats.get("failed_tries")), "dead": _int(stats.get("dead")),
        "dropped_removed": _int(stats.get("dropped_removed")),
        "dead_letter": _int(redis.hlen(keys.dead_key(tenant_id, handler_id))),
        "last_delivery_at": _float(stats.get("last_delivery_at")), "last_error": stats.get("last_error") or None,
    }


def handlers_view(redis: Any, tenant_id: str) -> Dict[str, Any]:
    """The tenant's handlers with their state, the tenant's own counters, and the removed handlers still kept."""
    known = controls(redis, tenant_id)
    subs = tenant_handlers(redis, tenant_id)
    rows = [_row(redis, tenant_id, sub, known.get(sub.id) or {}) for sub in subs]
    current = {sub.id for sub in subs}
    removed = sorted((_removed_row(redis, tenant_id, handler_id, control) for handler_id, control in known.items()
                      if handler_id not in current and control.get("removed_at")),
                     key=lambda row: -row["removed_at"])
    tenant_stats = {redis_text(k): redis_text(v) for k, v in (redis.hgetall(keys.tenant_stats_key(tenant_id)) or {}).items()}
    return {
        "tenant_id": tenant_id, "handlers": rows,
        "stream_backlog": _int(redis.xlen(keys.stream_key(tenant_id))),
        "dropped_depth": _int(tenant_stats.get("dropped_depth")),
        "held_publish_rate": _int(tenant_stats.get("held_publish_rate")),
        "removed": removed,
    }


def handler_detail(redis: Any, tenant_id: str, handler_id: str) -> Optional[Dict[str, Any]]:
    """One handler's row and its dead letter, or None when the tenant has no such handler."""
    from motet.core.event_handlers.delivery import batch_project, dead_letters

    sub = next((s for s in tenant_handlers(redis, tenant_id) if s.id == handler_id), None)
    if sub is None:
        return None
    row = _row(redis, tenant_id, sub, controls(redis, tenant_id).get(sub.id) or {})
    row["dead_batches"] = [
        {"batch_id": entry["batch_id"], "project_id": batch_project(entry), "attempts": int(entry.get("attempts") or 0),
         "error": entry.get("error") or "",
         "at": entry.get("at"), "events": [{"event_id": e.get("event_id"), "kind": e.get("kind")}
                                           for e in entry.get("events") or []]}
        for entry in reversed(dead_letters(redis, tenant_id, sub.id))
    ]
    return row


__all__ = ["handler_detail", "handlers_view"]
