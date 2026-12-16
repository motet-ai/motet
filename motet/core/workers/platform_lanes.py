"""
Motet - Platform Worker Lanes

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    The platform role serves two lanes, each with its own stream and its
    own slot budget, so slow control work (publishes, image builds,
    releases, schedule fires) can never take the slots of the latency path
    users feel: waking a tenant's seats.

    - ``wake``: ``core.ensure_tenant_seat``, ``core.ensure_bundle_seat``,
      ``core.ensure_mcp_server_seat``, ``core.ensure_workspace_seat``. They
      travel on ``worker.platform:wake``.
    - ``control``: everything else the platform takes, on
      ``worker.platform``, a member's own stream and the shared queues.

    The lane streams are the role's, not a member's: every platform member
    reads them in the ``motet`` consumer group under its own consumer name.
    Callers address the role (``worker_utils.PLATFORM_TARGET``); the lane is
    chosen at the one place every dispatch passes
    (``kick_process_command``), from the command type. A member's listen
    loop reads a lane's streams only while that lane has a free slot;
    ``LaneReceiver`` (the platform's Taskiq receiver) hands the slot back
    when the command's callback ends, whatever its outcome.

Dependencies:
    - taskiq: Receiver (subclassed for the slot hand-back), AckableMessage
    - motet.core.workers.worker_utils: PLATFORM_TARGET, the role's address

Usage:
    # The platform worker's command line:
    #   taskiq worker motet.core.workers.taskiq_app:broker --workers 1 \\
    #     --max-async-tasks 192 \\
    #     --receiver motet.core.workers.platform_lanes:LaneReceiver
    # MOTET_PLATFORM_WAKE_SLOTS (default 128) of the 192 are the wake lane's.

    from motet.core.workers.platform_lanes import lane_queue, worker_streams

    queue = lane_queue("worker.platform", command_data)  # worker.platform:wake for a wake
    streams = worker_streams("platform")                 # both role streams

Notes:
    - Only the platform role has lanes; every worker, a platform member
      included, also has its own single stream ``worker.{id}``.
    - The control lane's budget is the receiver's ``--max-async-tasks``
      minus the wake lane's, so the two never exceed the process's slots
      and ``MOTET_WORKER_CONCURRENCY`` (what routing and Manage show) stays
      the total.
    - A read asks each stream for at most its lane's free slots split
      across the lane's streams; entries a read still delivers beyond them
      (a lane with fewer free slots than streams) wait in the lane's
      backlog (delivered, not started) and start first when a slot frees.
    - A member re-claims every entry it is running or holds in a backlog
      every ``CLAIM_REFRESH_S`` (``XCLAIM ... JUSTID``, which resets its
      idle time), so an entry goes idle only when its member is gone. The
      reclaim idle is ``MOTET_PLATFORM_RECLAIM_IDLE_SECONDS`` (default 30).
      A reclaimed entry runs again only if its command is ``rerun_safe``;
      any other command is failed ("platform member lost"), a one-time
      schedule's fire goes back on its due set, a periodic job runs again
      (``reclaimed_disposition``).
      Entries the reclaim hands back while they are still held here are
      dropped, so nothing is started twice in one member.
"""

from __future__ import annotations

import asyncio
import json
from collections import deque
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Set, Tuple

import structlog
from taskiq import AckableMessage
from taskiq.receiver import Receiver

from motet.core.utils.env import env_int

logger = structlog.get_logger(__name__)

WAKE_LANE = "wake"
CONTROL_LANE = "control"
LANES: Tuple[str, ...] = (WAKE_LANE, CONTROL_LANE)
WAKE_STREAM_SUFFIX = ":wake"
WAKE_LANE_COMMANDS = frozenset({
    "core.ensure_tenant_seat",
    "core.ensure_bundle_seat",
    "core.ensure_media_seat",
    "core.ensure_device_broker_seat",
    "core.ensure_mcp_server_seat",
    "core.ensure_workspace_seat",
})
DEFAULT_WAKE_SLOTS = 128
def _role() -> str:
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    return PLATFORM_TARGET


def lane_stream(worker_id: str, lane: str) -> str:
    """The stream a platform worker reads for ``lane``: ``worker.{id}``, and ``worker.{id}:wake`` for the wake lane."""
    from motet.core.distributed.tenant_keys import worker_stream_name

    base = worker_stream_name("", worker_id)
    return base + WAKE_STREAM_SUFFIX if lane == WAKE_LANE else base


def role_streams() -> List[str]:
    """The platform role's lane streams: ``worker.platform`` (control) and ``worker.platform:wake``."""
    role = _role()
    return [lane_stream(role, CONTROL_LANE), lane_stream(role, WAKE_LANE)]


def worker_streams(worker_id: str) -> List[str]:
    """The command streams addressed to ``worker_id``: a worker's own (``[{tenant}:]worker.{id}``), or both of the role's."""
    if worker_id and worker_id == _role():
        return role_streams()
    from motet.core.distributed.worker_readiness import worker_stream_for

    return [worker_stream_for(worker_id)]


def dispatch_target(stream_suffix: str) -> str:
    """Whom a ``worker.<suffix>`` stream addresses: the role for ``platform:wake``, else the suffix itself."""
    if stream_suffix == _role() + WAKE_STREAM_SUFFIX:
        return _role()
    return stream_suffix


def command_type_of(command_data: Any) -> str:
    """The ``command_type`` of a serialized command envelope; '' when it cannot be read."""
    try:
        data = json.loads(command_data) if isinstance(command_data, (str, bytes)) else command_data
        envelope = (data or {}).get("envelope") if isinstance(data, dict) else None
        return str((envelope or {}).get("command_type") or "") if isinstance(envelope, dict) else ""
    except (ValueError, TypeError):
        return ""


def lane_queue(queue_name: str, command_data: Any) -> str:
    """The stream a command routed to ``queue_name`` goes on: a wake command to the platform role takes the wake lane."""
    role = _role()
    if queue_name != lane_stream(role, CONTROL_LANE):
        return queue_name
    if command_type_of(command_data) in WAKE_LANE_COMMANDS:
        return lane_stream(role, WAKE_LANE)
    return queue_name


def lane_budgets(total_slots: int) -> Dict[str, int]:
    """Slots per lane: ``MOTET_PLATFORM_WAKE_SLOTS`` (default 128) for wakes, the rest of ``total_slots`` for control."""
    wake = env_int("MOTET_PLATFORM_WAKE_SLOTS", DEFAULT_WAKE_SLOTS)
    total = int(total_slots or 0)
    if wake < 1 or total - wake < 1:
        raise RuntimeError(
            f"the platform worker's lanes need --max-async-tasks ({total}) above MOTET_PLATFORM_WAKE_SLOTS ({wake}): "
            "both the wake and the control lane need at least one slot"
        )
    return {WAKE_LANE: wake, CONTROL_LANE: total - wake}


class LaneMessage(AckableMessage):
    """A delivered entry and the lane whose slot it holds until its callback ends."""

    lane: str = ""
    stream: str = ""
    entry_id: str = ""


class LaneGate:
    """In-flight count per lane against its budget, on the listen loop's event loop.

    ``take`` when the listen loop yields an entry, ``give`` when its
    callback ends. ``room`` wakes a listen loop that waits for any lane to
    free a slot. ``window`` reports the peak in-flight count per lane since
    the previous call (the status heartbeat publishes it).
    """

    def __init__(self, budgets: Dict[str, int]) -> None:
        self.budgets = dict(budgets)
        self.inflight: Dict[str, int] = {lane: 0 for lane in budgets}
        self._peak: Dict[str, int] = {lane: 0 for lane in budgets}
        self._open: Set[Tuple[str, str]] = set()
        self.room = asyncio.Event()
        self.room.set()

    def free(self, lane: str) -> int:
        return max(0, self.budgets.get(lane, 0) - self.inflight.get(lane, 0))

    def holds(self, stream: str, entry_id: str) -> bool:
        """The entry is running or waiting in a backlog here (the idle reclaim must not start it twice)."""
        return (stream, entry_id) in self._open

    def hold(self, stream: str, entry_id: str) -> None:
        self._open.add((stream, entry_id))

    def held_by_stream(self) -> Dict[str, List[str]]:
        """The entries running or waiting here, by stream (the member re-claims them so they never go idle)."""
        out: Dict[str, List[str]] = {}
        for stream, entry_id in self._open:
            out.setdefault(stream, []).append(entry_id)
        return out

    def take(self, lane: str) -> None:
        self.inflight[lane] = self.inflight.get(lane, 0) + 1
        if self.inflight[lane] > self._peak.get(lane, 0):
            self._peak[lane] = self.inflight[lane]

    def give(self, lane: str, stream: str = "", entry_id: str = "") -> None:
        self.inflight[lane] = max(0, self.inflight.get(lane, 0) - 1)
        self._open.discard((stream, entry_id))
        self.room.set()

    def window(self) -> Dict[str, Dict[str, int]]:
        """Budget, in-flight now and peak since the last call, per lane."""
        report = {
            lane: {"budget": self.budgets[lane], "inflight": self.inflight.get(lane, 0), "peak": self._peak.get(lane, 0)}
            for lane in self.budgets
        }
        self._peak = dict(self.inflight)
        return report


class LaneBacklog:
    """Entries a multi-stream read delivered beyond a lane's free slots, oldest first."""

    def __init__(self, lanes: Iterable[str]) -> None:
        self._queues: Dict[str, Deque[Any]] = {lane: deque() for lane in lanes}

    def put(self, lane: str, message: Any) -> None:
        self._queues[lane].append(message)

    def has(self, lane: str) -> bool:
        return bool(self._queues.get(lane))

    def pop(self, lane: str) -> Any:
        return self._queues[lane].popleft()

    def __len__(self) -> int:
        return sum(len(q) for q in self._queues.values())


class StreamLanes:
    """Which lane each stream a platform member reads belongs to, and the gate and backlog they share.

    The role's wake stream is the wake lane; the role's control stream, the
    member's own stream and the shared queues are the control lane.
    """

    def __init__(self, worker_id: str, shared_streams: Iterable[str], budgets: Dict[str, int], *, role: str = "") -> None:
        self.worker_id = worker_id
        role = role or _role()  # another role name only in tests that share a real Valkey
        self.stream_lane: Dict[str, str] = {lane_stream(role, WAKE_LANE): WAKE_LANE,
                                            lane_stream(role, CONTROL_LANE): CONTROL_LANE,
                                            lane_stream(worker_id, CONTROL_LANE): CONTROL_LANE}
        for stream in shared_streams:
            self.stream_lane.setdefault(stream, CONTROL_LANE)
        self.gate = LaneGate(budgets)
        self.backlog = LaneBacklog(budgets)

    def lane_of(self, stream: str) -> str:
        return self.stream_lane.get(stream, CONTROL_LANE)

    def readable(self) -> Dict[str, int]:
        """Streams to read now, with the most entries each may return: those of lanes with a free slot and no backlog."""
        out: Dict[str, int] = {}
        for stream, lane in self.stream_lane.items():
            free = self.gate.free(lane)
            if free > 0 and not self.backlog.has(lane):
                out[stream] = free
        return out

    def read_count(self, readable: Dict[str, int], cap: int) -> int:
        """Entries per stream for one read of ``readable``: no lane is handed more than its free slots in total.

        XREADGROUP's COUNT applies to each stream, and the control lane reads
        several (its own stream and the shared queues), so each lane's free
        slots are split across its streams; the smallest share wins.
        """
        streams_per_lane: Dict[str, int] = {}
        for stream in readable:
            lane = self.lane_of(stream)
            streams_per_lane[lane] = streams_per_lane.get(lane, 0) + 1
        shares = [max(1, self.gate.free(lane) // n) for lane, n in streams_per_lane.items()]
        return max(1, min([int(cap or 100), *shares]))

    def ready_from_backlog(self) -> Optional[Any]:
        """The oldest backlogged entry of a lane that has a free slot, or None."""
        for lane in LANES:
            if self.backlog.has(lane) and self.gate.free(lane) > 0:
                message = self.backlog.pop(lane)
                self.gate.take(lane)
                return message
        return None

    def admit(self, message: "LaneMessage") -> Optional["LaneMessage"]:
        """A fresh delivery: returned to run now when its lane has a slot, else kept in the backlog (None)."""
        self.gate.hold(message.stream, message.entry_id)
        if self.gate.free(message.lane) > 0 and not self.backlog.has(message.lane):
            self.gate.take(message.lane)
            return message
        self.backlog.put(message.lane, message)
        return None


class LaneReceiver(Receiver):
    """The platform worker's Taskiq receiver: hands a command's lane slot back when its callback ends.

    The broker's listen loop takes a lane slot for each entry it yields;
    this callback gives it back on every path (success, failure, an entry
    that does not parse or names no task). Its presence also tells the
    broker the receiver's ``max_async_tasks``, the total the lanes split.
    """

    def __init__(self, broker: Any, *args: Any, **kwargs: Any) -> None:
        super().__init__(broker, *args, **kwargs)
        broker.lane_slots_total = int(kwargs.get("max_async_tasks") or 0)

    async def callback(self, message: Any, raise_err: bool = False) -> None:  # type: ignore[override]
        try:
            await super().callback(message, raise_err=raise_err)
        finally:
            if isinstance(message, LaneMessage):
                lanes: Optional[StreamLanes] = getattr(self.broker, "lanes", None)
                if lanes is not None:
                    lanes.gate.give(message.lane, message.stream, message.entry_id)


RECLAIM_IDLE_ENV = "MOTET_PLATFORM_RECLAIM_IDLE_SECONDS"
DEFAULT_RECLAIM_IDLE_S = 30
# How often a member re-claims the entries it holds (idle reset): well inside
# the reclaim idle, so a live member's entry is never idle long enough.
CLAIM_REFRESH_S = 5.0
COMMAND_TASK = "imf.commands.process"
SCHEDULE_FIRE_TASK = "imf.commands.schedule"


def reclaim_idle_ms() -> int:
    """How long a role entry sits unclaimed before another member reclaims it (its member is gone)."""
    return max(int(CLAIM_REFRESH_S * 3), env_int(RECLAIM_IDLE_ENV, DEFAULT_RECLAIM_IDLE_S)) * 1000


def reclaimed_disposition(data: Any) -> str:
    """What a member does with an entry it reclaimed from a lost member: ``run``, ``fail`` or ``ack``.

    A command runs again only when it is declared ``rerun_safe``; any other
    is failed ("platform member lost"), as a takeover fails it. A schedule
    fire is never run twice in place: ``fail`` hands it to the reclaim,
    which puts a one-time schedule back on its due set (its refire finds
    the first run's outcome by the fire's command id). A periodic job runs
    again (each takes its job lease).
    """
    from motet.core.commands.decorator import is_rerun_safe

    try:
        message = json.loads(data)
    except (TypeError, ValueError):
        return "ack"
    task_name = str((message or {}).get("task_name") or "")
    if task_name == COMMAND_TASK:
        from motet.core.workers.command_tasks import _command_identity_from_process_args

        identity = _command_identity_from_process_args(message.get("args")) or {}
        return "run" if is_rerun_safe(str(identity.get("command_type") or "")) else "fail"
    if task_name == SCHEDULE_FIRE_TASK:
        return "fail"
    return "run"


def configure_platform_lanes(broker: Any, worker_id: str, shared_streams: Iterable[str]) -> StreamLanes:
    """Give a platform member's listen broker its lanes; refuses to start without ``LaneReceiver``."""
    total = int(getattr(broker, "lane_slots_total", 0) or 0)
    if total <= 0:
        raise RuntimeError(
            "the platform worker needs its lane receiver: start it with "
            "--receiver motet.core.workers.platform_lanes:LaneReceiver and --max-async-tasks"
        )
    budgets = lane_budgets(total)
    advertised = env_int("MOTET_WORKER_CONCURRENCY", total)
    if advertised != total:
        logger.warning("platform_lanes_concurrency_mismatch", max_async_tasks=total, advertised=advertised)
    lanes = StreamLanes(worker_id, shared_streams, budgets)
    broker.lanes = lanes
    broker.idle_timeout = reclaim_idle_ms()
    logger.info("platform_lanes_configured", worker_id=worker_id, budgets=budgets,
                streams={s: lane for s, lane in lanes.stream_lane.items()})
    return lanes


def lane_message(data: bytes, ack: Callable[[], Any], *, lane: str, stream: str, entry_id: str) -> LaneMessage:
    return LaneMessage(data=data, ack=ack, lane=lane, stream=stream, entry_id=entry_id)


__all__ = [
    "CONTROL_LANE", "DEFAULT_WAKE_SLOTS", "LANES", "LaneBacklog", "LaneGate", "LaneMessage", "LaneReceiver",
    "CLAIM_REFRESH_S", "RECLAIM_IDLE_ENV", "StreamLanes", "WAKE_LANE", "reclaim_idle_ms", "reclaimed_disposition", "WAKE_LANE_COMMANDS", "WAKE_STREAM_SUFFIX", "command_type_of",
    "configure_platform_lanes", "dispatch_target", "lane_budgets", "lane_message", "lane_queue", "lane_stream",
    "role_streams", "worker_streams",
]
