"""
Motet - Command Reclaim

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    Keeps a command from waiting on a worker that will never read it. A
    routed command sits on its worker's stream (``worker.{id}``) until the
    worker's consumer group delivers it. When the worker leaves routing
    first (released, hibernating, terminating, unhealthy, dead), the caller
    pulls its command back with ``reclaim_undelivered`` and routes it
    again. The pull-back is one Lua script: it deletes the entry only if
    the group has not delivered it yet, so the worker and the caller can
    never both have it and a reclaimed command has never run.

    The platform's side, for a seat it knows is dead: at once,
    ``fail_delivered_commands`` gives each command the seat was delivered
    and never finished a failed outcome ("worker lost") and acknowledges it,
    so its caller stops waiting; undelivered ones are left for their callers
    to pull back. When the platform retires the seat's record,
    ``fail_worker_commands`` fails whatever is still on the stream (a caller
    that is itself gone never pulled it back) and deletes the stream, so
    nothing runs later on a seat that wakes under the same id. A
    hibernating seat calls ``fail_delivered_commands`` for its own consumer
    on the commands its drain gave up on.

Dependencies:
    - motet.core.workers.taskiq_app: CONSUMER_GROUP_NAME (every worker stream's group)
    - motet.core.workers.command_tasks: the command identity in a queued message
      and the failed-outcome writer
    - motet.core.distributed.worker_readiness: whether a worker still routes

Usage:
    from motet.core.distributed.command_reclaim import avoiding, reclaim_if_unroutable, target_check_seconds

    wait_for_command_outcome(..., watch=lambda: reclaim_if_unroutable(worker_id, waiter_id),
                             watch_every_seconds=target_check_seconds())
    with avoiding(command, worker_id):   # route it again, away from the worker that left
        decision = router.route_command(command)

Notes:
    - The entry is found by the caller's waiter id, which the queued Taskiq
      message carries as its ``task_id``. Waiter ids are random: holding one
      is what lets a caller pull a command back, which is also what lets the
      gateway run this script for a seat on its own tenant's streams.
    - A worker with no consumer group yet has delivered nothing.
    - ``target_unroutable`` reads what the caller may see: a fleet process
      the live row and the host observations, a seat its tenant's roster.
    - ``unread_commands`` counts what a worker's group never delivered (a
      bundle seat release wakes the seat again for it; a release reports it).
    - The platform worker reads two streams (``worker.{id}`` and its wake
      lane, ``worker.{id}:wake``): a pull-back tries each. A platform member
      starting fails what its consumer's earlier life was delivered on each
      stream it reads (``fail_delivered_on_stream``); a lost member's entries
      on the role's streams are aged past the reclaim idle (``age_delivered``)
      so the next reclaim pass takes them at once.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional

import structlog

from motet.core.distributed.tenant_keys import decode_redis_text as _text
from motet.core.utils.env import env_float

logger = structlog.get_logger(__name__)

# KEYS[1] the worker's stream; ARGV[1] its consumer group; ARGV[2] the waiter id.
# 1 when the undelivered entry was deleted, 0 when it was delivered or is not there.
RECLAIM_UNDELIVERED_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
local start = '-'
for _, group in ipairs(redis.call('XINFO', 'GROUPS', KEYS[1])) do
  local name, last
  for i = 1, #group, 2 do
    if group[i] == 'name' then name = group[i + 1] end
    if group[i] == 'last-delivered-id' then last = group[i + 1] end
  end
  if name == ARGV[1] then start = '(' .. last end
end
for _, entry in ipairs(redis.call('XRANGE', KEYS[1], start, '+', 'COUNT', 1000)) do
  local fields = entry[2]
  for i = 2, #fields, 2 do
    if string.find(fields[i], ARGV[2], 1, true) then
      redis.call('XDEL', KEYS[1], entry[1])
      return 1
    end
  end
end
return 0
"""
RECLAIM_UNDELIVERED_SHA = hashlib.sha1(RECLAIM_UNDELIVERED_SCRIPT.encode()).hexdigest()

WORKER_LOST_ERROR = "worker {worker_id} was lost before the command finished"
HIBERNATED_ERROR = "worker {worker_id} hibernated before the command finished"
_UNROUTABLE_STATES = {"terminating", "stopped", "unhealthy"}


def stream_key(worker_id: str) -> str:
    """``worker_id``'s own command stream (``[{tenant}:]worker.{id}``)."""
    from motet.core.distributed.worker_readiness import worker_stream_for

    return worker_stream_for(worker_id)


def stream_keys(worker_id: str) -> List[str]:
    """Every command stream addressed to ``worker_id``: a worker's own, or both of the platform role's."""
    from motet.core.workers.platform_lanes import worker_streams

    return worker_streams(worker_id)


def _group() -> str:
    from motet.core.workers.taskiq_app import CONSUMER_GROUP_NAME

    return CONSUMER_GROUP_NAME


def _client(redis_client: Any) -> Any:
    if redis_client is not None:
        return redis_client
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client("command_reclaim")


def reclaim_undelivered(worker_id: str, waiter_id: str, redis_client: Any = None) -> bool:
    """Delete the caller's command from ``worker_id``'s stream if its group has not delivered it."""
    if not worker_id or not waiter_id:
        return False
    client = _client(redis_client)
    try:
        return any(
            bool(client.eval(RECLAIM_UNDELIVERED_SCRIPT, 1, key, _group(), waiter_id)) for key in stream_keys(worker_id)
        )
    except Exception as exc:
        logger.warning("command_reclaim_failed", worker_id=worker_id, waiter_id=waiter_id, error=str(exc))
        return False


def target_check_seconds() -> float:
    """How often a waiting caller checks that the worker holding its command still routes."""
    return max(0.5, env_float("MOTET_COMMAND_TARGET_CHECK_SECONDS", 3.0))


def reclaim_if_unroutable(worker_id: Optional[str], waiter_id: Optional[str]) -> Optional[str]:
    """A wait's watch: ``"reclaimed"`` when ``worker_id`` left routing and its group had not delivered the command.

    A delivered command is left alone: the worker finishes it, a hibernate
    fails it, or the platform fails it once it knows the worker is dead.
    """
    if not worker_id or not waiter_id:
        return None
    if target_unroutable(worker_id) is not True:
        return None
    return "reclaimed" if reclaim_undelivered(worker_id, waiter_id) else None


def unread_commands(worker_id: str, redis_client: Any = None) -> int:
    """Commands on ``worker_id``'s stream its consumer group never delivered; 0 when it cannot tell.

    Entries the worker had read are not counted: they ran, or run again only
    through the stream's own idle reclaim.
    """
    client = _client(redis_client)
    key = stream_key(worker_id)
    try:
        if not client.exists(key):
            return 0
        last = _last_delivered(client, key)
        if last is None:
            return int(client.xlen(key) or 0)  # queued before the worker ever listened
        return len(client.xrange(key, min=f"({last}", max="+", count=100))
    except Exception as exc:
        logger.warning("seat_unread_commands_unknown", seat_id=worker_id, error=str(exc))
        return 0


@contextmanager
def avoiding(command: Any, worker_id: Optional[str]) -> Iterator[None]:
    """Route ``command`` away from ``worker_id`` inside the block only.

    The avoid is not kept: a seat woken after the reroute fails may come
    back under the same id (a hosted bundle's seat).
    """
    context = command.distributed_context
    original = list(getattr(context, "avoid_worker_ids", None) or [])
    try:
        if worker_id:
            context.avoid_worker_ids = original + [worker_id]
        yield
    finally:
        context.avoid_worker_ids = original


def target_unroutable(worker_id: str) -> Optional[bool]:
    """Whether ``worker_id`` has left routing (gone, terminating, stopped, unhealthy, dead); None if unknown.

    The platform role never has: its entries wait on the role's streams for
    whichever member leads, and a takeover fails what a lost member held.
    """
    from motet.core.distributed.worker_readiness import get_readiness_service
    from motet.core.workers.worker_assignment import serves_whole_fleet
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    if worker_id == PLATFORM_TARGET:
        return False

    try:
        info = get_readiness_service().get_worker_info(worker_id)
    except Exception as exc:
        logger.warning("command_reclaim_target_read_failed", worker_id=worker_id, error=str(exc))
        return None
    if info is None:
        return True
    state = getattr(getattr(info, "state", None), "value", getattr(info, "state", ""))
    if str(state) in _UNROUTABLE_STATES:
        return True
    if serves_whole_fleet():
        try:
            from motet.core.distributed.tenant_roster import is_ghost_row, observed_running_ids_of

            row = {"worker_id": worker_id, "lifecycle_backend": getattr(info, "lifecycle_backend", None)}
            return bool(is_ghost_row(row, observed_running_ids_of([row])))
        except Exception as exc:
            logger.warning("command_reclaim_ghost_check_failed", worker_id=worker_id, error=str(exc))
    return False


def _id_tuple(entry_id: str) -> tuple:
    ms, _, seq = entry_id.partition("-")
    return (int(ms or 0), int(seq or 0))


def _last_delivered(client: Any, key: str) -> Optional[str]:
    """The consumer group's last-delivered entry id on ``key``; None when the group does not exist yet."""
    group = _group()
    for info in client.xinfo_groups(key) or []:
        if _text(info.get("name")) == group:
            return _text(info.get("last-delivered-id")) or "0-0"
    return None


def _open_entry_ids(client: Any, key: str, entry_ids: List[Any]) -> set:
    """The entries of ``entry_ids`` the group never delivered or still has pending (not acknowledged)."""
    group = _group()
    last = _last_delivered(client, key)
    ids = [_text(i) for i in entry_ids]
    if last is None:
        return set(ids)  # no group: nothing was delivered
    pending = {_text(p.get("message_id") if isinstance(p, dict) else p[0])
               for p in client.xpending_range(key, group, min="-", max="+", count=10000) or []}
    return {i for i in ids if i in pending or _id_tuple(i) > _id_tuple(last)}


def _entries(client: Any, key: str, ids: List[str]) -> List[Any]:
    out: List[Any] = []
    for entry_id in ids:
        out.extend(client.xrange(key, min=entry_id, max=entry_id, count=1) or [])
    return out


def _message(fields: Dict[Any, Any]) -> Optional[Dict[str, Any]]:
    raw = fields.get(b"data", fields.get("data"))
    try:
        return json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None


def _fail_entry(fields: Dict[Any, Any], detail: str) -> Optional[str]:
    """Write a failed outcome for the queued message and wake its caller; the command id, or None."""
    from motet.core.workers.command_tasks import _command_identity_from_process_args, _persist_missing_wait_outcome

    message = _message(fields)
    if not message:
        return None
    if message.get("task_name") == "imf.commands.schedule":
        # A schedule fire has no caller waiting; a one-time one goes back on its due set.
        from motet.core.workers.schedule_tasks import refire_lost_fire

        refire_lost_fire(message)
        return None
    waiter_id = str(message.get("task_id") or "")
    identity = _command_identity_from_process_args(message.get("args"))
    if not waiter_id or not identity:
        return None
    _persist_missing_wait_outcome(identity=identity, waiter_id=waiter_id, error=detail)
    return identity["command_id"]


def fail_message(data: Any, detail: str) -> Optional[str]:
    """Write a failed outcome for one queued message's command (its JSON body) and wake its caller; the command id, or None."""
    return _fail_entry({"data": data}, detail)


def fail_worker_commands(worker_id: str, *, reason: str = WORKER_LOST_ERROR, redis_client: Any = None) -> Dict[str, Any]:
    """Fail every command on a gone worker's stream and clear it (the platform, for a dead or retired seat)."""
    client = _client(redis_client)
    key = stream_key(worker_id)
    detail = reason.format(worker_id=worker_id)
    failed: List[str] = []
    try:
        entries = client.xrange(key, min="-", max="+", count=1000) or []
    except Exception as exc:
        logger.warning("worker_commands_read_failed", worker_id=worker_id, error=str(exc))
        return {"failed": failed, "error": str(exc)}
    if not entries:
        # No stream (a role that takes no commands, a workspace seat) or an
        # empty one: nothing to fail, and XINFO would refuse a missing key.
        return {"failed": failed}
    open_ids = _open_entry_ids(client, key, [e[0] for e in entries])
    for entry_id, fields in entries:
        if _text(entry_id) not in open_ids:
            continue  # acknowledged: it finished, or it was failed already
        try:
            command_id = _fail_entry(fields, detail)
            if command_id:
                failed.append(command_id)
        except Exception as exc:
            logger.error("worker_command_fail_failed", worker_id=worker_id, entry_id=str(entry_id), error=str(exc), exc_info=True)
    try:
        client.delete(key)
    except Exception as exc:
        logger.warning("worker_stream_delete_failed", worker_id=worker_id, error=str(exc))
    if failed:
        logger.warning("worker_commands_failed_worker_lost", worker_id=worker_id, commands=len(failed), reason=detail)
    return {"failed": failed}


def fail_delivered_commands(
    worker_id: str, *, consumer_name: Optional[str] = None, reason: str = WORKER_LOST_ERROR, redis_client: Any = None,
) -> List[str]:
    """Fail and acknowledge the commands ``worker_id`` was delivered and never finished.

    The platform calls it when a seat died (every consumer); a hibernating
    seat for the commands its drain gave up on (its own consumer). The
    command ids failed.
    """
    detail = reason.format(worker_id=worker_id)
    failed: List[str] = []
    for key in stream_keys(worker_id):
        failed.extend(fail_delivered_on_stream(key, consumer_name=consumer_name, detail=detail, redis_client=redis_client))
    if failed:
        logger.warning("delivered_commands_failed", worker_id=worker_id, commands=len(failed), reason=detail)
    return failed


# What a lost member's entries are aged to: past any reclaim idle.
AGED_IDLE_MS = 86_400_000


def age_delivered(key: str, consumer_name: str, *, idle_ms: int = AGED_IDLE_MS, redis_client: Any = None) -> int:
    """Set the idle time of every entry ``consumer_name`` holds on ``key`` past any reclaim idle; how many.

    Ownership is unchanged (``XCLAIM`` to the same consumer, ``JUSTID``):
    the next reclaim pass of whoever reads ``key`` takes them at once.
    """
    client = _client(redis_client)
    group = _group()
    try:
        if not client.exists(key):
            return 0
        pending = client.xpending_range(key, group, min="-", max="+", count=1000, consumername=consumer_name) or []
        ids = [_text(p.get("message_id") if isinstance(p, dict) else p[0]) for p in pending]
        if ids:
            client.xclaim(key, group, consumer_name, 0, ids, idle=idle_ms, justid=True)
        return len(ids)
    except Exception as exc:
        logger.warning("delivered_commands_age_failed", stream=key, consumer=consumer_name, error=str(exc))
        return 0


def fail_delivered_on_stream(
    key: str, *, consumer_name: Optional[str] = None, detail: str, redis_client: Any = None,
) -> List[str]:
    """Fail and acknowledge what ``key``'s group delivered (to ``consumer_name``, or anyone) and never acknowledged.

    An entry that is not a command (a scheduled tick) is acknowledged
    without an outcome. The command ids failed.
    """
    client = _client(redis_client)
    group = _group()
    try:
        if not client.exists(key):
            return []
        kwargs: Dict[str, Any] = {"consumername": consumer_name} if consumer_name else {}
        pending = client.xpending_range(key, group, min="-", max="+", count=1000, **kwargs) or []
    except Exception as exc:
        logger.warning("delivered_commands_read_failed", stream=key, error=str(exc))
        return []
    ids = [_text(p.get("message_id") if isinstance(p, dict) else p[0]) for p in pending]
    failed: List[str] = []
    for entry_id, fields in _entries(client, key, ids):
        try:
            command_id = _fail_entry(fields, detail)
            if command_id:
                failed.append(command_id)
        except Exception as exc:
            logger.error("delivered_command_fail_failed", stream=key, entry_id=str(entry_id), error=str(exc), exc_info=True)
    if ids:
        try:
            client.xack(key, group, *ids)
        except Exception as exc:
            logger.warning("delivered_commands_ack_failed", stream=key, error=str(exc))
    return failed


__all__ = [
    "HIBERNATED_ERROR", "RECLAIM_UNDELIVERED_SCRIPT", "RECLAIM_UNDELIVERED_SHA", "WORKER_LOST_ERROR", "avoiding",
    "AGED_IDLE_MS", "age_delivered", "fail_delivered_commands", "fail_message", "fail_delivered_on_stream", "fail_worker_commands", "reclaim_if_unroutable",
    "reclaim_undelivered", "stream_key", "stream_keys",
    "target_check_seconds", "target_unroutable", "unread_commands",
]
