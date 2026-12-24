"""
Motet - Taskiq App

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Command-transport broker. Every ``motet.do`` / ``join`` / ``apply``
    enqueue is a Taskiq kick onto ``worker.{worker_id}`` (or a shared
    queue). Workers consume Valkey streams. Product wait stays Motet
    ``cmd:outcome`` + BLPOP, not Taskiq result backend. Sync kick waits
    yield the Taskiq loop on a command portal; ``join`` / ``apply`` /
    ``dispatch`` issue N ``kiq``s in one kick-loop gather.

Dependencies:
    - taskiq: Async broker, middleware, scheduler, worker CLI
    - taskiq-redis: RedisStreamBroker (Valkey-compatible Redis protocol), subclassed to keep the gateway stamp
    - motet.core.distributed.dispatch_stamp: the stamp field and label
    - motet.core.constants: PROCESS_COMMAND_TASK name
    - motet.core.workers.sync_portal: portal yield while a kick XADD runs
    - motet.core.workers.platform_lanes / platform_member: the platform worker's lanes and member lease

Usage:
    from motet.core.workers.taskiq_app import broker, enqueue_process_command

    task_id = enqueue_process_command(command_data, queue_name="worker.core_worker1")

    # Worker:
    #   taskiq worker motet.core.workers.taskiq_app:broker --workers 1 --max-async-tasks 1000
    # Scheduler:
    #   taskiq scheduler motet.core.workers.taskiq_app:scheduler

Notes:
    - A worker's listen claims messages a dead consumer left (``XAUTOCLAIM`` past
      ``idle_timeout``) after a fetch that found work, at most every
      ``AUTOCLAIM_EVERY_S``; an idle worker does not claim.
      An entry a worker is still running is never one of them: the worker
      keeps what it has been handed and not acknowledged, re-claims it every
      ``HELD_REFRESH_S`` (``XCLAIM ... JUSTID``, which resets its idle time)
      and skips it when a claim hands it back, so a command that runs longer
      than ``idle_timeout`` is not started a second time.
      A claim the Valkey refuses (full, restarting) is logged and tried again at
      the next one; the listen goes on.
    - ``kick_process_command`` appends the command audit record's
      ``dispatched`` event after a successful kick.
    - taskiq-valkey is not on PyPI; taskiq-redis talks Redis protocol to Valkey
    - Kick uses the ``queue_name`` label; listen adds ``worker.{id}`` at worker startup
    - Sync kicks run on a dedicated publisher loop so FastAPI / ``run_async_safe``
      cannot close the Redis connection pool after the first enqueue
    - On a command portal the kick wait is ``asyncio.wrap_future`` via
      ``portal_await``; off-portal stays ``Future.result()``
    - Listen broker and kick broker are separate instances (worker listen stays put)
    - Every stream operation runs on the Valkey the stream lives on
      (``StampedStreamBroker._pool_for``): a kick, a listen, an ack, a
      reclaim and the consumer group, on the broker's own pool for a
      platform stream and one pool per other Valkey for a tenant's
      ``{tenant}:worker.{id}``; one listen reads one Valkey, and a listen
      whose queue moves to another (a claimed blank) reads there next.
      Each Valkey gets its own connection settings (``broker_connect_args(url)``),
      and a tenant's pool goes once nothing has used it for ten minutes
      (``idle_addresses``)
    - Do not convert the SDK to ``await motet.do`` here
    - The listen broker is ``StampedStreamBroker``: the Valkey gateway's
      ``motet_stamp`` entry field becomes a message label and
      ``dispatch_stamp.current_stamp()`` in the task; a stamped entry may
      only run command processing
    - A platform member (assignment ``platform``) takes its member lease
      (``platform_member``) and fails its own earlier life's deliveries
      before it reads; every member reads the role's lane streams (``worker.platform`` and
      ``worker.platform:wake``) beside its own stream and the shared
      queues, and listens per lane (``_listen_lanes``): a lane's streams are
      read only while it has a free slot, and every read blocks no longer
      than the lease is safe to read under. ``kick_process_command`` puts a
      wake command addressed to the role on the wake lane. A graceful
      shutdown releases the lease last.
    - At boot a platform member starts a background export of every pinned
      workspace stack's disk on the Firecracker hosts
      (``seats.stack_disks.start_stack_disk_prebuild``); a backend that
      exports no disks makes it a no-op.
    - Broker connections always get an explicit read timeout
      (``REDIS_SOCKET_TIMEOUT`` default, ``MOTET_REDIS_SOCKET_TIMEOUT``
      override) — redis-py 8's 5s connection default is shorter than a
      Valkey BGSAVE pause and would kill ``XREADGROUP``
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import time
import socket
import ssl
import uuid
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, List, Optional, Tuple, TypeVar, cast
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import structlog
from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import RedisError, ResponseError
from taskiq import AckableMessage, TaskiqEvents, TaskiqScheduler, TaskiqState
from taskiq.abc.middleware import TaskiqMiddleware
from taskiq.message import BrokerMessage, TaskiqMessage
from taskiq.result import TaskiqResult
from taskiq.schedule_sources import LabelScheduleSource
from taskiq_redis import RedisStreamBroker

from motet.core.constants import (
    DEFAULT_REDIS_URL,
    PROCESS_COMMAND_TASK,
    REDIS_SOCKET_CONNECT_TIMEOUT,
    REDIS_SOCKET_TIMEOUT,
)
from motet.core.distributed.idle_addresses import IdleAddresses, close_pools
from motet.core.utils.env import env_float
from motet.core.workers.concurrency_primitives import (
    WorkerEvent,
    WorkerLock,
    WorkerThread,
)
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

# Every worker's consumer group on its own stream (``[{tenant}:]worker.{id}``) and the shared queues.
CONSUMER_GROUP_NAME = "motet"
# A worker's listen claims what a dead consumer left on its streams at most this often, after a fetch that found work.
AUTOCLAIM_EVERY_S = 5.0
# How often a worker re-claims the entries it is still running (idle reset): well inside
# ``idle_timeout``, so a command that runs longer than it is never handed out again.
HELD_REFRESH_S = 60.0


def autoclaim_lock_key(group: str, stream: str) -> str:
    """The lock a consumer takes to reclaim a stream's idle entries, under the stream's tenant when it has one."""
    from motet.core.distributed.tenant_keys import parse_worker_stream, seat_key, strip_tenant_prefix

    name = redis_text(stream)
    parsed = parse_worker_stream(name)
    tenant = parsed[0] if parsed else ""
    return seat_key(tenant, f"autoclaim:{group}:{strip_tenant_prefix(tenant, name)}")

SHARED_QUEUE_NAMES: tuple[str, ...] = (
    "default",
    "worker_management",
    "event_delivery",
    "command_processing",
)


def shared_streams_for_this_worker() -> Dict[str, str]:
    """The shared queues this worker reads: all of them for the platform worker,
    none for a tenant or blank worker (its own stream only)."""
    from motet.core.workers.worker_assignment import is_platform_worker

    return {name: ">" for name in SHARED_QUEUE_NAMES} if is_platform_worker() else {}

_T = TypeVar("_T")

_transport_task_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "motet_transport_task_id", default=""
)
_kick_loop: Optional[asyncio.AbstractEventLoop] = None
_kick_loop_ready = WorkerEvent()
_kick_loop_lock = WorkerLock()
_kick_loop_started: bool = False
_kick_broker: Optional[RedisStreamBroker] = None
_kick_broker_started: bool = False
_kick_broker_start_lock: Optional[asyncio.Lock] = None
_status_task: Optional["asyncio.Task[None]"] = None


def current_transport_task_id() -> str:
    """Taskiq task id for the in-flight command (ADR-0131 waiter id)."""
    return _transport_task_id.get()


def broker_connect_args(url: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
    """``url`` (default: the broker's own Valkey) plus redis-py SSL kwargs for a broker pool.

    Compose may ship ``MOTET_REDIS_URL=rediss://...?ssl_cert_reqs=CERT_NONE``.
    taskiq-redis passes that string into redis-py, which only accepts
    ``ssl.CERT_*`` or ``none`` / ``optional`` / ``required``. Each URL gets
    its own cleaning and SSL kwargs, so a ``redis://`` tenant Valkey beside
    a ``rediss://`` platform gets none.
    """
    raw = url or (
        os.getenv("MOTET_TASKIQ_BROKER_URL")
        or os.getenv("MOTET_REDIS_URL")
        or DEFAULT_REDIS_URL
    )
    parsed = urlparse(raw)
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
             if k.lower() != "ssl_cert_reqs"]
    clean = urlunparse(parsed._replace(query=urlencode(query)))
    kwargs: Dict[str, Any] = {}
    if clean.startswith("rediss://"):
        cert_reqs = (os.getenv("MOTET_REDIS_SSL_CERT_REQS") or "none").upper()
        if cert_reqs in ("NONE", "CERT_NONE"):
            kwargs["ssl_cert_reqs"] = ssl.CERT_NONE
            kwargs["ssl_check_hostname"] = False
        elif cert_reqs in ("OPTIONAL", "CERT_OPTIONAL"):
            kwargs["ssl_cert_reqs"] = ssl.CERT_OPTIONAL
        elif cert_reqs in ("REQUIRED", "CERT_REQUIRED"):
            kwargs["ssl_cert_reqs"] = ssl.CERT_REQUIRED
        ca_path = os.getenv("MOTET_REDIS_CA_CERT")
        if ca_path:
            kwargs["ssl_ca_certs"] = ca_path
    # redis-py 8 defaults socket_timeout to 5s at the connection level, so a
    # Valkey BGSAVE fork pause (or any stall over 5s) would crash the listen
    # prefetcher. Always set an explicit read timeout above stall windows.
    timeout_s = env_float("MOTET_REDIS_SOCKET_TIMEOUT", REDIS_SOCKET_TIMEOUT)
    kwargs["socket_timeout"] = timeout_s
    kwargs["socket_connect_timeout"] = env_float(
        "MOTET_REDIS_SOCKET_CONNECT_TIMEOUT", min(timeout_s, REDIS_SOCKET_CONNECT_TIMEOUT)
    )
    kwargs["retry_on_timeout"] = True
    return clean, kwargs


class TransportTaskIdMiddleware(TaskiqMiddleware):
    """Expose Taskiq ``task_id`` to sync command bodies and wake waiters."""

    async def pre_execute(self, message: TaskiqMessage) -> TaskiqMessage:
        from motet.core.distributed.dispatch_stamp import STAMP_LABEL, DispatchStamp, set_current_stamp

        _transport_task_id.set(message.task_id)
        set_current_stamp(DispatchStamp.decode((message.labels or {}).get(STAMP_LABEL)))
        return message

    async def post_execute(
        self, message: TaskiqMessage, result: TaskiqResult[Any]
    ) -> None:
        # Continuation: a suspended slice ends without an outcome on purpose.
        # The resume slice reuses this waiter id; the slice that completes
        # the command persists and wakes. Synthesizing a failure here would
        # wake the parked parent with a bogus error.
        return_value = getattr(result, "return_value", None)
        if (
            isinstance(return_value, dict)
            and return_value.get("status") == "suspended"
        ):
            logger.debug(
                "command_result_wake_skipped_suspended_slice",
                task_id=message.task_id,
                command_id=return_value.get("command_id"),
                resume_epoch=return_value.get("resume_epoch"),
            )
            return
        await self._wake_on_loop(message, state="SUCCESS" if not result.is_err else "FAILURE")

    async def on_error(
        self,
        message: TaskiqMessage,
        result: TaskiqResult[Any],
        exception: BaseException,
    ) -> None:
        await self._wake_on_loop(message, state="FAILURE")

    async def _wake_on_loop(self, message: TaskiqMessage, *, state: str) -> None:
        """``_wake`` with a portal open, so its Valkey reads and writes await this loop instead of stalling it."""
        from motet.core.workers.sync_portal import run_sync_command_with_portal

        if message.task_name != PROCESS_COMMAND_TASK:
            return  # nothing to wake: no portal is opened for it
        await run_sync_command_with_portal(self._wake, message, state=state)

    def _wake(self, message: TaskiqMessage, *, state: str) -> None:
        if message.task_name != PROCESS_COMMAND_TASK:
            return
        try:
            from motet.core.workers.command_tasks import (
                _command_identity_from_process_args,
                _persist_missing_wait_outcome,
            )

            identity = _command_identity_from_process_args(message.args)
            if identity is None:
                logger.warning(
                    "command_result_wake_skipped_no_identity",
                    task_id=message.task_id,
                    state=state,
                )
                return
            _persist_missing_wait_outcome(
                identity=identity,
                waiter_id=message.task_id,
                state=state,
            )
        except Exception as e:
            logger.warning(
                "command_result_wake_signal_failed",
                task_id=message.task_id,
                error=str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )


class StampedStreamBroker(RedisStreamBroker):
    """``RedisStreamBroker`` whose receiver keeps the gateway's stamp.

    The library yields only an entry's ``data`` field. This listen loop is
    the library's (fresh reads, then XAUTOCLAIM of idle entries) with one
    change: the entry's ``motet_stamp`` field, which only the Valkey
    gateway writes, becomes the message's ``motet_stamp`` label, and a
    stamped entry for any task but command processing is acked and dropped.
    """

    # The platform worker's lanes (``platform_lanes.StreamLanes``) and member
    # lease (``platform_member.PlatformMember``); None on every other worker.
    lanes: Any = None
    member: Any = None

    # Other planes' pools (one per Valkey) and when each was used; set at first use.
    _other_pools: Optional[Dict[str, Any]] = None
    _addresses: Optional[IdleAddresses] = None
    _routes: Optional[bool] = None
    # Entries delivered here and not yet acknowledged, by stream (a worker without lanes); set at first use.
    _held: Optional[Dict[str, set[str]]] = None

    async def kick(self, message: BrokerMessage) -> None:
        """XADD the message to the stream it names, on the Valkey that stream lives on."""
        queue_name = message.labels.get("queue_name") or self.queue_name
        async with Redis(connection_pool=self._pool_for(queue_name)) as redis_conn:
            await redis_conn.xadd(queue_name, {b"data": message.message}, maxlen=self.maxlen,
                                  approximate=self.approximate)

    def _pool_for(self, stream: Any) -> Any:
        """The pool of the Valkey ``stream`` lives on: this broker's own for the platform's streams (and on a
        one-instance stack), a tenant Valkey's for a tenant's ``{T}:worker.{S}``, one pool per instance. A tenant's is
        looked up each time (the map caches it 5 s): its Valkey may move while a worker of it runs."""
        if self._routes is None:
            from motet.core.distributed.plane_router import routing_enabled

            self._routes, self._other_pools = routing_enabled(), {}
            self._addresses = IdleAddresses(self._drop_pool)
        if not self._routes:
            return self.connection_pool
        return self._pool_of_url(self._url_of_stream(redis_text(stream)))

    @staticmethod
    def _url_of_stream(stream: str) -> str:
        from motet.core.distributed.plane_router import plane_url
        from motet.core.valkey_gateway.planes import plane_of

        return plane_url(plane_of(stream))

    def _pool_of_url(self, url: str) -> Any:
        from motet.core.distributed.plane_router import platform_valkey_url

        if url == platform_valkey_url():
            return self.connection_pool
        cast(IdleAddresses, self._addresses).use(url, is_async=True)
        others = cast(Dict[str, Any], self._other_pools)
        if url not in others:
            clean, kwargs = broker_connect_args(url)
            others[url] = BlockingConnectionPool.from_url(
                url=clean, max_connections=self.connection_pool.max_connections, **kwargs)
        return others[url]

    def _drop_pool(self, url: str, loop: Any) -> None:
        """Let go of the pool of a Valkey nothing here has used lately."""
        close_pools((), [(self._other_pools or {}).pop(url, None)], loop)

    def _listen_pool(self) -> Any:
        """The pool this broker reads from: its queue's instance, which every other stream it reads shares."""
        pool = self._pool_for(self.queue_name)
        for stream in self.additional_streams:
            if self._pool_for(stream) is not pool:
                raise RuntimeError(f"{self.queue_name} and {stream} are on different Valkeys: one listen reads one")
        return pool

    def _ack_generator(self, id: str, queue_name: str) -> Callable[[], Awaitable[None]]:
        async def _ack() -> None:
            try:
                async with Redis(connection_pool=self._pool_for(queue_name)) as redis_conn:
                    await redis_conn.xack(queue_name, self.consumer_group_name, id)
            finally:
                self._release(queue_name, id)

        return _ack

    def _hold(self, stream: Any, entry_id: Any) -> None:
        """Note an entry as running here, until its acknowledgement."""
        if self._held is None:
            self._held = {}
        self._held.setdefault(redis_text(stream), set()).add(redis_text(entry_id))

    def _release(self, stream: Any, entry_id: Any) -> None:
        held = (self._held or {}).get(redis_text(stream))
        if held is not None:
            held.discard(redis_text(entry_id))
            if not held and self._held is not None:
                del self._held[redis_text(stream)]

    def _holds(self, stream: Any, entry_id: Any) -> bool:
        return redis_text(entry_id) in (self._held or {}).get(redis_text(stream), ())

    async def _refresh_held(self, redis_conn: Any) -> None:
        """Re-claim what this worker is still running (idle reset), so no consumer reclaims a live entry."""
        for stream, entry_ids in list((self._held or {}).items()):
            try:
                await redis_conn.xclaim(stream, self.consumer_group_name, self.consumer_name,
                                        min_idle_time=0, message_ids=sorted(entry_ids), justid=True)
            except RedisError as exc:
                logger.warning("taskiq_held_refresh_failed", stream=stream, entries=len(entry_ids), error=str(exc),
                               error_type=type(exc).__name__)

    async def _declare_consumer_group(self) -> None:
        """Create the consumer group on each stream this broker reads, on the Valkey the stream lives on."""
        for stream_name in {self.queue_name, *self.additional_streams.keys()}:
            async with Redis(connection_pool=self._pool_for(stream_name)) as redis_conn:
                try:
                    await redis_conn.xgroup_create(stream_name, self.consumer_group_name, id=self.consumer_id,
                                                   mkstream=self.mkstream)
                except ResponseError as err:
                    logger.debug("taskiq_consumer_group_exists", stream=stream_name, error=str(err))

    async def shutdown(self) -> None:
        await super().shutdown()
        await self.drop_other_pools()

    async def drop_other_pools(self) -> None:
        """Disconnect the other planes' pools; the next use opens them again."""
        pools, self._other_pools = self._other_pools or {}, {}
        for pool in pools.values():
            await pool.disconnect()

    async def _received(self, stream: Any, msg_id: Any, msg: Dict[bytes, bytes]) -> Optional[AckableMessage]:
        from motet.core.distributed.dispatch_stamp import STAMP_FIELD, STAMPED_TASKS, stamped_message_data

        stamp = msg.get(STAMP_FIELD)
        data = stamped_message_data(msg[b"data"], stamp)
        ack = self._ack_generator(id=msg_id, queue_name=stream)
        if stamp is not None:
            try:
                task_name = json.loads(data).get("task_name")
            except ValueError:
                task_name = None
            if task_name not in STAMPED_TASKS:
                logger.error(
                    "stamped_entry_refused", stream=str(stream), task_name=task_name,
                    stamp=stamp.decode(errors="replace"), reason="a seat may send only commands",
                )
                await ack()
                return None
        if self.lanes is not None:
            from motet.core.workers.platform_lanes import lane_message

            name = redis_text(stream)
            return lane_message(data, ack, lane=self.lanes.lane_of(name), stream=name, entry_id=redis_text(msg_id))
        self._hold(stream, msg_id)
        return AckableMessage(data=data, ack=ack)

    async def listen(self) -> AsyncGenerator[AckableMessage, None]:  # type: ignore[override]
        if self.lanes is not None:
            async for message in self._listen_lanes():
                yield message
            return
        while True:
            pool = self._listen_pool()
            async for message in self._listen_on(pool):
                yield message

    async def _listen_on(self, pool: Any) -> AsyncGenerator[AckableMessage, None]:
        """Read on ``pool`` until the queue moves to another Valkey (a claimed blank's tenant stream)."""
        async with Redis(connection_pool=pool) as redis_conn:
            next_autoclaim = 0.0
            next_held_refresh: Optional[float] = None  # set while this worker is running an entry
            while self._pool_for(self.queue_name) is pool:
                if not self._held:
                    next_held_refresh = None
                elif next_held_refresh is None:
                    next_held_refresh = time.monotonic() + HELD_REFRESH_S
                elif time.monotonic() >= next_held_refresh:
                    next_held_refresh = time.monotonic() + HELD_REFRESH_S
                    await self._refresh_held(redis_conn)
                streams = {self.queue_name: ">", **self.additional_streams}
                try:
                    fetched = await redis_conn.xreadgroup(
                        self.consumer_group_name,
                        self.consumer_name,
                        streams,
                        block=self.block,
                        noack=False,
                        count=self.count,
                    )
                except ResponseError as err:
                    # A claimed blank's read was blocked on its blank stream when the platform
                    # retired it: the queue has moved on, so read the tenant stream next.
                    if "NOGROUP" in str(err) and self.queue_name not in streams:
                        logger.info("taskiq_listen_stream_moved_during_read", stream=self.queue_name)
                        continue
                    raise
                for stream, msg_list in fetched or []:
                    for msg_id, msg in msg_list:
                        received = await self._received(stream, msg_id, msg)
                        if received is not None:
                            yield received
                # Claim messages a dead consumer left (idle past ``idle_timeout``) after a fetch that found work,
                # at most every AUTOCLAIM_EVERY_S: an idle seat never polls, and a busy one does not claim after
                # each of its fetches.
                if not fetched or time.monotonic() < next_autoclaim:
                    continue
                next_autoclaim = time.monotonic() + AUTOCLAIM_EVERY_S
                for stream in [self.queue_name, *self.additional_streams.keys()]:
                    pipe = redis_conn.pipeline()
                    lock = pipe.lock(
                        autoclaim_lock_key(self.consumer_group_name, stream),
                        timeout=self.unacknowledged_lock_timeout,
                    )
                    try:
                        await lock.acquire()
                        await pipe.xautoclaim(
                            name=stream,
                            groupname=self.consumer_group_name,
                            consumername=self.consumer_name,
                            min_idle_time=self.idle_timeout,
                            count=self.unacknowledged_batch_size,
                        )
                        await lock.release()
                        results = await pipe.execute()
                    except RedisError as exc:
                        # The claim is housekeeping: a Valkey that refuses it (full, restarting) must not end the
                        # listener, which is the worker. The next claim comes after AUTOCLAIM_EVERY_S.
                        logger.warning("taskiq_autoclaim_failed", stream=redis_text(stream), error=str(exc),
                                       error_type=type(exc).__name__)
                        continue
                    for msg_id, msg in results[1][1]:
                        if self._holds(stream, msg_id):
                            continue  # still running here: never started twice
                        logger.warning("taskiq_entry_reclaimed", stream=redis_text(stream), entry_id=redis_text(msg_id))
                        received = await self._received(stream, msg_id, msg)
                        if received is not None:
                            yield received

    async def _listen_lanes(self) -> AsyncGenerator[AckableMessage, None]:
        """The platform worker's listen: each lane's streams are read only while the lane has a free slot.

        Fresh reads ask each stream for at most its lane's free slots; what a
        multi-stream read returns beyond that waits in the lane's backlog. A
        lane with no free slot is not read, so its entries stay undelivered
        on the stream. Under the member lease every read blocks no longer than
        the lease is safe to read under.
        """
        from motet.core.workers.platform_lanes import CLAIM_REFRESH_S

        lanes = self.lanes
        next_claim_pass = 0.0
        async with Redis(connection_pool=self.connection_pool) as redis_conn:
            while True:
                ready = lanes.ready_from_backlog()
                if ready is not None:
                    yield ready
                    continue
                block = int(self.block)
                if self.member is not None:
                    block = self.member.read_block_ms(block)
                    if block <= 0:
                        await asyncio.sleep(1.0)  # the lease is gone: this member is exiting
                        continue
                readable = lanes.readable()
                if len(readable) < len(lanes.stream_lane):
                    # A lane is full or backlogged: look again soon, so its freed slot is not
                    # left waiting behind another lane's blocking read.
                    block = min(block, 200)
                if not readable:
                    lanes.gate.room.clear()
                    try:
                        await asyncio.wait_for(lanes.gate.room.wait(), timeout=block / 1000.0)
                    except asyncio.TimeoutError:
                        pass
                    continue
                fetched = await redis_conn.xreadgroup(
                    self.consumer_group_name,
                    self.consumer_name,
                    {stream: ">" for stream in readable},
                    block=block,
                    noack=False,
                    count=lanes.read_count(readable, int(self.count or 100)),
                )
                for stream, msg_list in fetched or []:
                    for msg_id, msg in msg_list:
                        received = await self._received(stream, msg_id, msg)
                        if received is not None and (admitted := lanes.admit(received)) is not None:
                            yield admitted
                if time.monotonic() < next_claim_pass:
                    continue
                next_claim_pass = time.monotonic() + CLAIM_REFRESH_S
                await self._refresh_claims(redis_conn)
                async for admitted in self._reclaim_idle(redis_conn):
                    yield admitted

    async def _refresh_claims(self, redis_conn: Any) -> None:
        """Re-claim what this member holds (idle reset), so another member never reclaims a live entry."""
        for stream, entry_ids in self.lanes.gate.held_by_stream().items():
            try:
                await redis_conn.xclaim(stream, self.consumer_group_name, self.consumer_name,
                                        min_idle_time=0, message_ids=entry_ids, justid=True)
            except Exception as exc:
                logger.warning("platform_claim_refresh_failed", stream=stream, entries=len(entry_ids), error=str(exc))

    async def _reclaim_idle(self, redis_conn: Any) -> AsyncGenerator[AckableMessage, None]:
        """Take entries idle past the reclaim idle (their member is gone) and run, fail or acknowledge each."""
        from motet.core.distributed.command_reclaim import fail_message
        from motet.core.workers.platform_member import LOST_MEMBER_DETAIL
        from motet.core.workers.platform_lanes import reclaimed_disposition

        lanes = self.lanes
        for stream in list(lanes.stream_lane):
            pipe = redis_conn.pipeline()
            lock = pipe.lock(
                autoclaim_lock_key(self.consumer_group_name, stream),
                timeout=self.unacknowledged_lock_timeout,
            )
            await lock.acquire()
            await pipe.xautoclaim(
                name=stream,
                groupname=self.consumer_group_name,
                consumername=self.consumer_name,
                min_idle_time=self.idle_timeout,
                count=self.unacknowledged_batch_size,
            )
            await lock.release()
            results = await pipe.execute()
            for msg_id, msg in results[1][1]:
                if lanes.gate.holds(stream, redis_text(msg_id)):
                    continue  # still running or waiting here: never started twice
                received = await self._received(stream, msg_id, msg)
                if received is None:
                    continue
                disposition = reclaimed_disposition(received.data)
                logger.warning("platform_entry_reclaimed", stream=stream, entry_id=redis_text(msg_id), disposition=disposition)
                if disposition == "run":
                    if (admitted := lanes.admit(received)) is not None:
                        yield admitted
                    continue
                if disposition == "fail":
                    detail = LOST_MEMBER_DETAIL.format(worker_id="of the platform role")
                    await asyncio.to_thread(fail_message, received.data, detail)
                await received.ack()


def _build_broker() -> RedisStreamBroker:
    consumer_name = (
        os.environ.get("MOTET_WORKER_ID") or socket.gethostname() or "motet"
    )
    url, ssl_kwargs = broker_connect_args()
    built = StampedStreamBroker(
        url=url,
        queue_name="command_processing",
        consumer_group_name=CONSUMER_GROUP_NAME,
        consumer_name=str(consumer_name),
        **ssl_kwargs,
    )
    built.add_middlewares(TransportTaskIdMiddleware())
    return built


broker = _build_broker()
scheduler = TaskiqScheduler(broker=broker, sources=[LabelScheduleSource(broker)])


async def _broker_startup() -> None:
    """Run Taskiq worker startup and declare the consumer groups."""
    from taskiq.abc.broker import AsyncBroker

    await AsyncBroker.startup(broker)
    await broker._declare_consumer_group()


broker.startup = _broker_startup  # type: ignore[method-assign]


@broker.on_event(TaskiqEvents.WORKER_STARTUP)
async def _on_worker_startup(_state: TaskiqState) -> None:
    """Bind per-worker stream + shared queues, then run Motet worker boot."""
    os.environ.setdefault("MOTET_WORKER_POOL", "asyncio")
    from motet.core.workers.worker_utils import get_worker_id

    worker_id = get_worker_id()
    from motet.core.workers.worker_assignment import is_platform_worker, require_worker_assignment

    require_worker_assignment()  # before any stream: a worker with no assignment takes nothing
    platform = is_platform_worker()
    if platform:
        # Every member serves; each reads only under its own lease.
        from motet.core.workers.platform_member import PlatformMember

        broker.member = PlatformMember(worker_id, consumer=str(broker.consumer_name))
        await asyncio.to_thread(broker.member.join)
        broker.member.start_renewing()
    broker.queue_name = own_stream_name(worker_id)
    broker.additional_streams = shared_streams_for_this_worker()
    if platform:
        # The role's lane streams, read by every member in the group under its own consumer name.
        from motet.core.workers.platform_lanes import configure_platform_lanes, role_streams

        shared = list(broker.additional_streams)
        broker.additional_streams = {**broker.additional_streams, **{stream: ">" for stream in role_streams()}}
        configure_platform_lanes(broker, worker_id, shared)
    await broker._declare_consumer_group()
    if platform:
        await asyncio.to_thread(broker.member.sweep, [broker.queue_name, *broker.additional_streams], at_boot=True)

    from motet.core.workers.worker_boot import (
        cleanup_redis_on_worker_startup,
        initialize_worker_unified,
    )

    cleanup_redis_on_worker_startup()
    initialize_worker_unified()
    from motet.core.workers.loop_watchdog import start_loop_watchdog
    from motet.core.workers.sync_portal import bundle_thread_pool_size

    await start_loop_watchdog()
    from motet.core.workers.components import KIND_DEVICE_BROKER, worker_kind

    if worker_kind() == KIND_DEVICE_BROKER:
        # The tenant's device links, held on this loop; device tools forward to them.
        from motet.core.devices.broker import start_device_broker

        await start_device_broker()
    if platform:
        global _status_task
        _status_task = asyncio.create_task(broker.member.publish_status(broker.lanes), name="motet-platform-status")
        # Every pinned workspace stack's disk on the Firecracker hosts; a deploy
        # that re-pins a stack restarts the platform, which builds the new one.
        from motet.core.distributed.seats.stack_disks import start_stack_disk_prebuild

        start_stack_disk_prebuild()
        # Gateways push the tenants whose sleeping Valkey they hold commands for; one platform worker wakes each.
        from motet.core.distributed.tenant_valkey_sleep import start_wake_listener

        start_wake_listener()
    logger.info(
        "taskiq_worker_startup",
        worker_id=worker_id,
        listen_queue=broker.queue_name,
        shared_queues=list(SHARED_QUEUE_NAMES),
        bundle_thread_pool=bundle_thread_pool_size(),
    )


@broker.on_event(TaskiqEvents.WORKER_SHUTDOWN)
async def _on_worker_shutdown(_state: TaskiqState) -> None:
    from motet.core.workers.parent_coordinator import shutdown_parent_coordination
    from motet.core.workers.worker_utils import get_worker_id

    worker_id = get_worker_id()
    from motet.core.workers.loop_watchdog import stop_loop_watchdog

    stop_loop_watchdog()
    from motet.core.devices.broker import stop_device_broker

    await stop_device_broker()
    # Loaded bundles release what they hold before the process goes.
    from motet.core.bundles.lifecycle_hooks import HOOK_HIBERNATE, run_bundle_hooks

    await asyncio.to_thread(run_bundle_hooks, HOOK_HIBERNATE)
    shutdown_parent_coordination(worker_id)
    if broker.member is not None:
        if _status_task is not None:
            _status_task.cancel()
        # Last: the other members sweep this one at once instead of waiting out its lease.
        await asyncio.to_thread(broker.member.release)
    logger.info("taskiq_worker_shutdown", worker_id=worker_id)


def _kick_loop_main() -> None:
    """Long-lived loop for publisher XADD. Must not be closed between kicks."""
    global _kick_loop, _kick_broker_start_lock
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _kick_loop = loop
    _kick_broker_start_lock = asyncio.Lock()
    _kick_loop_ready.set()
    loop.run_forever()


def _ensure_kick_loop() -> asyncio.AbstractEventLoop:
    """Start the publisher thread once; reuse it for every sync kick."""
    global _kick_loop_started
    with _kick_loop_lock:
        if not _kick_loop_started:
            _kick_loop_started = True
            WorkerThread(target=_kick_loop_main, daemon=True).start()
    if not _kick_loop_ready.wait(timeout=10):
        raise RuntimeError("Taskiq publisher loop failed to start")
    if _kick_loop is None:
        raise RuntimeError("Taskiq publisher loop started without an event loop")
    return _kick_loop


def _run_on_kick_loop(coro: Awaitable[_T], *, timeout: float = 30.0) -> _T:
    """Await ``coro`` on the publisher loop from sync callers.

    On a command portal the wait is ``asyncio.wrap_future`` so the Taskiq
    loop keeps running other parked commands. Off-portal stays
    ``Future.result()``. A timed-out waiter does not abort an in-flight
    XADD (same as ``Future.result`` timeout).
    """
    from motet.core.workers.sync_portal import has_command_portal, portal_await

    loop = _ensure_kick_loop()
    future = asyncio.run_coroutine_threadsafe(coro, loop)  # type: ignore[arg-type]
    if has_command_portal():
        async def _wait() -> _T:
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout)

        return portal_await(_wait())
    return future.result(timeout=timeout)


def _get_kick_broker() -> RedisStreamBroker:
    """Publisher-only broker so worker listen pools stay on the Taskiq loop."""
    global _kick_broker
    if _kick_broker is None:
        built = _build_broker()

        async def _publisher_startup() -> None:
            # A publisher reads no stream: skip the consumer-group
            # declaration (XGROUP CREATE on command_processing) that the
            # stream broker's own startup would make from every process.
            await super(RedisStreamBroker, built).startup()

        built.startup = _publisher_startup  # type: ignore[method-assign]
        _kick_broker = built
    return _kick_broker


def reset_kick_broker() -> bool:
    """Drop the publisher broker so the next kick rebuilds it from the current environment.

    A Firecracker seat that kicks commands then
    quiesces for a warm snapshot: the publisher's Redis socket must not be
    frozen into it, and a restored seat may wake against another Redis.
    Returns True when a broker was dropped. The publisher thread and loop
    stay (they hold no socket).
    """
    global _kick_broker, _kick_broker_started
    broker_to_drop, was_started = _kick_broker, _kick_broker_started
    _kick_broker, _kick_broker_started = None, False
    if broker_to_drop is None:
        return False
    if was_started and _kick_loop is not None:
        try:
            _run_on_kick_loop(broker_to_drop.shutdown(), timeout=5.0)
        except Exception as exc:  # a dead socket is the case this exists for
            logger.warning("kick_broker_shutdown_failed", error=str(exc))
    return True


async def ensure_kick_broker_started() -> None:
    """Idempotent startup for the publisher broker (API, nested ``motet.do``).

    A kick-loop gather of first-ever ``kiq``s can race the started flag
    (the first ``await startup()`` yields). The lock is created on the
    kick loop; callers on another loop (API) start without it.
    """
    global _kick_broker_started
    if _kick_broker_started:
        return
    lock = _kick_broker_start_lock
    if lock is not None:
        async with lock:
            if _kick_broker_started:
                return
            await _get_kick_broker().startup()
            _kick_broker_started = True
        return
    await _get_kick_broker().startup()
    _kick_broker_started = True


async def kick_process_command(
    command_data: str,
    *,
    queue_name: str,
    task_id: str,
) -> None:
    """Async kick of ``imf.commands.process`` onto ``queue_name`` (a wake command to the platform: its wake lane)."""
    from motet.core.workers.command_tasks import process_distributed_command
    from motet.core.workers.platform_lanes import lane_queue

    queue_name = lane_queue(queue_name, command_data)
    await ensure_kick_broker_started()
    try:
        await (
            process_distributed_command.kicker()
            .with_broker(_get_kick_broker())
            .with_task_id(task_id)
            .with_labels(queue_name=queue_name)
            .kiq(command_data)
        )
    except Exception as e:
        cause = e.__cause__ or e.__context__
        logger.error(
            "taskiq_kick_failed",
            queue_name=queue_name,
            task_id=task_id,
            error=str(e),
            cause=str(cause) if cause else None,
            cause_type=type(cause).__name__ if cause else None,
            exc_info=True,
        )
        raise
    # Every dispatch passes here: the audit record's "dispatched" event
    # (after the enqueue succeeded, so a failed kick records nothing).
    from motet.core.audit.events import emit_dispatched

    await emit_dispatched(command_data, queue_name=queue_name)


def own_stream_name(worker_id: str) -> str:
    """This process's command stream: under its tenant once it serves one, unprefixed otherwise."""
    from motet.core.distributed.tenant_keys import worker_stream_name
    from motet.core.workers.worker_assignment import get_worker_assignment

    return worker_stream_name(get_worker_assignment(), worker_id)


def move_listen_stream(worker_id: str, tenant_id: str, *, then: Any = None) -> Dict[str, Any]:
    """A claimed blank listens on its tenant's stream and carries over what its old stream holds unread.

    The group is created on the tenant stream (from its start, so nothing
    sent there first is skipped) and the broker reads it; ``then`` runs
    (the registration's move, after which routing sends to the tenant
    stream); then every entry the old stream holds past the group's last
    delivery is added to the tenant stream and deleted from the old one.
    The old stream keeps the claim command itself, delivered and
    acknowledged as usual.
    """
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_keys import worker_stream_name

    old = worker_stream_name("", worker_id)
    new = worker_stream_name(tenant_id, worker_id)
    if old == new:
        raise ValueError(f"move_listen_stream needs a product tenant, not {tenant_id!r}")
    client: Any = get_sync_redis_client("taskiq_streams")
    try:
        client.xgroup_create(new, CONSUMER_GROUP_NAME, id="0", mkstream=True)
    except Exception as exc:
        if "BUSYGROUP" not in str(exc):
            raise
    broker.queue_name = new
    if then is not None:
        then()
    moved = _carry_over_unread(client, old, new)
    logger.info("worker_listen_stream_moved", worker_id=worker_id, tenant_id=tenant_id, stream=new, moved=moved)
    return {"stream": new, "moved": moved}


def retire_blank_stream(worker_id: str, tenant_id: str) -> Dict[str, Any]:
    """After a claim's answer, the platform carries over what reached the blank's stream late, then deletes it.

    A sender that resolved the blank stream before the claimed seat moved
    its registration can still add an entry after the seat's own
    carry-over; the seat no longer reads that stream, so the platform moves
    it to the tenant stream. The stream is deleted once nothing is left in
    it but the delivered claim: only the platform sends to a blank seat, and
    it sends nothing there after the claim's answer.
    """
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_keys import worker_stream_name

    old = worker_stream_name("", worker_id)
    new = worker_stream_name(tenant_id, worker_id)
    client: Any = get_sync_redis_client("taskiq_streams")
    moved = _carry_over_unread(client, old, new)
    client.delete(old)
    logger.info("worker_blank_stream_retired", worker_id=worker_id, tenant_id=tenant_id, moved=moved)
    return {"stream": new, "moved": moved}


def _carry_over_unread(client: Any, old: str, new: str) -> int:
    """Move every entry ``old`` holds past its group's last delivery to ``new``; the delivered ones stay."""
    delivered = "0-0"
    for group in client.xinfo_groups(old) or []:
        if redis_text(group.get("name")) == CONSUMER_GROUP_NAME:
            delivered = redis_text(group.get("last-delivered-id")) or delivered
    moved = 0
    for entry_id, fields in client.xrange(old, min=f"({delivered}") or []:
        if _entry_order(entry_id) <= _entry_order(delivered):
            continue  # delivered here (the claim itself): acknowledged on this stream
        client.xadd(new, fields)
        client.xdel(old, entry_id)
        moved += 1
    return moved


def _entry_order(entry_id: Any) -> Tuple[int, int]:
    ms, _, seq = redis_text(entry_id).partition("-")
    return int(ms or 0), int(seq or 0)


def enqueue_process_command(
    command_data: str,
    *,
    queue_name: str,
    task_id: Optional[str] = None,
) -> str:
    """Sync kick used by communicator / gather / dispatch. Returns waiter id."""
    waiter_id = (task_id or "").strip() or str(uuid.uuid4())
    _run_on_kick_loop(
        kick_process_command(
            command_data, queue_name=queue_name, task_id=waiter_id
        )
    )
    return waiter_id


def enqueue_named_task(
    task: Any,
    *args: Any,
    queue_name: str,
    task_id: Optional[str] = None,
    **kwargs: Any,
) -> str:
    """Sync kick for named schedule / worker-management tasks."""
    waiter_id = (task_id or "").strip() or str(uuid.uuid4())

    async def _kick() -> None:
        await ensure_kick_broker_started()
        kicker = (
            task.kicker()
            .with_broker(_get_kick_broker())
            .with_task_id(waiter_id)
            .with_labels(queue_name=queue_name)
        )
        await kicker.kiq(*args, **kwargs)

    _run_on_kick_loop(_kick())
    return waiter_id


def enqueue_process_commands(jobs: List[Dict[str, str]]) -> List[str]:
    """Fan-out ``imf.commands.process`` without a parked group. Returns waiter ids.

    One kick-loop hop runs N ``kiq``s concurrently. Empty ``jobs`` is a
    no-op and does not start the publisher loop.
    """
    prepared: List[Tuple[str, str, str]] = []
    for job in jobs:
        waiter_id = (job.get("task_id") or "").strip() or str(uuid.uuid4())
        prepared.append(
            (
                job["command_data"],
                job.get("queue_name") or "command_processing",
                waiter_id,
            )
        )

    async def _all() -> None:
        await asyncio.gather(
            *[
                kick_process_command(data, queue_name=queue, task_id=wid)
                for data, queue, wid in prepared
            ]
        )

    if prepared:
        _run_on_kick_loop(_all())
    return [wid for _, _, wid in prepared]


def _register_tasks() -> None:
    """Import task modules so ``@broker.task`` registers with this broker."""
    from motet.core.workers import command_tasks as _command_tasks  # noqa: F401
    from motet.core.workers import schedule_tasks as _schedule_tasks  # noqa: F401


_register_tasks()


# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


async def _drop_broker_pool_for_snapshot() -> bool:
    """Disconnect the listen broker's pool; the seat rebinds it on the wake."""
    pool, broker.connection_pool = broker.connection_pool, None
    try:
        if isinstance(broker, StampedStreamBroker):
            await broker.drop_other_pools()
        if pool is not None:
            await pool.disconnect()
    except Exception as exc:
        logger.warning("broker_pool_disconnect_failed_at_snapshot", error=str(exc))
    return pool is not None


register_snapshot_unsafe("taskiq_broker_pool", _drop_broker_pool_for_snapshot)
register_snapshot_unsafe("kick_broker", reset_kick_broker)
