"""
Motet - Schedule due set: when each active schedule fires next

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Valkey working state for the scheduler: ``motet:schedules:due``, a
    sorted set of schedule ids scored by when each is next due (Unix
    seconds). The platform worker's checks read the members due by now,
    and only those rows are loaded from the record. A schedule that is not active, or not due again, is not in
    the set.

    The set is rebuilt from the record when its marker
    ``motet:schedules:due_built`` is missing (Valkey was flushed or
    restored): every active schedule is due again at its next time from
    its last run, so a run that fell due during the outage fires once.
    One caller rebuilds (``records.rebuild.rebuild_once``, lease
    ``lock:platform:kv_rebuild:schedules:due``).

Dependencies:
    - a redis-py-shaped client (the platform's Valkey connection)
    - motet.core.distributed.tenant_keys: product keys
    - motet.core.records.rebuild: ``rebuild_once`` (the rebuild after a loss)

Usage:
    from motet.core.orchestration.scheduling import due
    due.set_next(redis, schedule_id, when)        # None takes it out
    ids = due.due_ids(redis, rebuild=next_due_by_id)  # rebuild(): {schedule_id: next due} from the record

    lock = due.acquire_schedule_lock(schedule_id)   # None: another dispatcher holds it
    run = due.acquire_run_lock(schedule_id, timeout_seconds=300)   # None: its last run still runs

Notes:
    - The keys are the platform's: the Valkey gateway refuses them to seats.
    - ``acquire_run_lock`` (``lock:schedule_run:{id}``) is held by a
      recurring schedule's fire while its target runs: a fire that finds it
      held is skipped, so a schedule's runs never overlap.
    - ``acquire_schedule_lock`` (``lock:schedule:{id}``, 30 s) is the one
      lock every one-time dispatch path holds, so the beat's check and the
      create path never fire a schedule twice.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional

import structlog

from motet.core.distributed.tenant_keys import product_key, scoped_lock_key
from motet.core.records.rebuild import rebuild_lock_key, rebuild_once
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

DUE_KEY = product_key("schedules:due")
BUILT_KEY = product_key("schedules:due_built")
REBUILD_LOCK = rebuild_lock_key("schedules:due")


def _score(when: datetime) -> float:
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()


def set_next(redis: Any, schedule_id: str, when: Optional[datetime]) -> None:
    """``schedule_id`` is due at ``when``; None takes it out of the set."""
    if when is None:
        redis.zrem(DUE_KEY, schedule_id)
    else:
        redis.zadd(DUE_KEY, {schedule_id: _score(when)})


def next_at(redis: Any, schedule_ids: Iterable[str]) -> Dict[str, Optional[datetime]]:
    """When each of ``schedule_ids`` is next due (None when not in the set)."""
    ids = list(schedule_ids)
    if not ids:
        return {}
    pipe = redis.pipeline()
    for schedule_id in ids:
        pipe.zscore(DUE_KEY, schedule_id)
    scores = pipe.execute()
    return {schedule_id: (datetime.fromtimestamp(float(score), tz=timezone.utc) if score is not None else None)
            for schedule_id, score in zip(ids, scores)}


def due_ids(redis: Any, *, rebuild: Callable[[], Dict[str, Optional[datetime]]],
            now: Optional[datetime] = None) -> List[str]:
    """The schedule ids due by ``now``; rebuilds the set first when its marker is missing."""
    rebuild_set(redis, rebuild)
    cutoff = _score(now or datetime.now(timezone.utc))
    return [redis_text(member) for member in (redis.zrangebyscore(DUE_KEY, "-inf", cutoff) or [])]


def rebuild_set(redis: Any, rebuild: Callable[[], Dict[str, Optional[datetime]]]) -> int:
    """When the marker is missing, replace the set with ``rebuild()`` (schedule id to next time) and mark it built.

    One caller rebuilds (``rebuild_once``); the others read what the set
    holds. The count of schedules written, 0 when nothing was rebuilt.
    """
    def _write() -> int:
        entries = {schedule_id: _score(when) for schedule_id, when in rebuild().items() if when is not None}
        pipe = redis.pipeline()
        pipe.delete(DUE_KEY)
        if entries:
            pipe.zadd(DUE_KEY, entries)
        pipe.execute()
        logger.info("schedule_due_set_rebuilt", schedules=len(entries))
        return len(entries)

    return rebuild_once(redis, BUILT_KEY, REBUILD_LOCK, _write, label="schedule_due") or 0


__all__ = ["BUILT_KEY", "DUE_KEY", "RUN_LOCK_GRACE_SECONDS", "acquire_run_lock", "acquire_schedule_lock", "due_ids",
           "next_at", "rebuild_set", "set_next"]


#: How long past its target's timeout a recurring schedule's run lock outlives a fire that died holding it.
RUN_LOCK_GRACE_SECONDS = 60


def acquire_run_lock(schedule_id: str, *, timeout_seconds: int) -> Any:
    """The lock a recurring schedule's fire holds while its target runs, or None while the last run still holds it.

    Held for the target's ``timeout_seconds`` and ``RUN_LOCK_GRACE_SECONDS`` more, so a fire that died holding it
    does not stop the schedule for longer than that.
    """
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync

    return acquire_distributed_lock_sync(
        client_id="schedule_run",
        lock_key=scoped_lock_key(None, f"schedule_run:{schedule_id}"),
        ttl_seconds=max(int(timeout_seconds or 0), 1) + RUN_LOCK_GRACE_SECONDS,
    )


def acquire_schedule_lock(schedule_id: str, *, ttl_seconds: int = 30) -> Any:
    """The per-schedule dispatch lock, or None when another dispatcher holds it."""
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync

    return acquire_distributed_lock_sync(
        client_id="schedule_executor",
        lock_key=scoped_lock_key(None, f"schedule:{schedule_id}"),
        ttl_seconds=ttl_seconds,
    )
