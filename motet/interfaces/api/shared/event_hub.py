"""
Motet - API: one Valkey subscription per process, shared by every event stream

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    The hub behind ``GET /api/v1/events``. Each API process holds one
    Valkey pub/sub connection. A client's stream asks the hub for the
    channels it needs (its organization's event channel, and its
    ``records:changed`` channel when it asked for ``records.changed``);
    the hub subscribes a channel on its first client and unsubscribes it
    after its last, and copies each message into the queue of every client
    of that channel. So Valkey sees one connection per API process however
    many browser tabs are open.

    Subscription changes are applied by the hub's own loop between reads,
    so the connection never sends ``SUBSCRIBE`` while a read waits on it.
    When the connection fails, the loop opens a new one, subscribes every
    channel its clients need again, and puts ``RESYNC`` in every client's
    queue: messages sent meanwhile were missed, and the client's pages
    refetch. A client whose queue fills (it stopped reading) is dropped:
    its stream ends and the browser reconnects.

Dependencies:
    - asyncio: the loop, the queues
    - motet.core.distributed.redis_manager: the pub/sub client (its own pool)

Usage:
    from motet.interfaces.api.shared.event_hub import RESYNC, get_event_hub

    sub = await get_event_hub().subscribe({"acme:events:channel"})
    try:
        item = await sub.get(timeout=1.0)   # (channel, data), RESYNC, or None on timeout
    finally:
        await get_event_hub().unsubscribe(sub)

Notes:
    - ``sub.dropped`` is set when the client's queue overflowed; the
      stream ends then. ``sub.ready`` is set once the hub has subscribed
      the client's channels: a stream waits for it before it tells its
      client it is connected, so nothing published after that is missed.
    - The hub stops its loop and closes its connection when its last client
      leaves, and starts again on the next.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Callable, Dict, Iterable, Optional, Set, Tuple, Union

import structlog

from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

#: Put in every client's queue after the hub reconnected to Valkey: refetch.
RESYNC = "resync"
#: Messages a client may have waiting before it is dropped.
QUEUE_SIZE = 1000
#: How long a read waits before the loop applies subscription changes.
READ_TIMEOUT_SECONDS = 0.5
RECONNECT_MAX_SECONDS = 10.0

Item = Union[Tuple[str, str], str]


class Subscription:
    """One client's view of the hub: the channels it wants and its queue."""

    def __init__(self, channels: Set[str]) -> None:
        self.channels = set(channels)
        self.queue: "asyncio.Queue[Item]" = asyncio.Queue(maxsize=QUEUE_SIZE)
        self.dropped = False
        #: Set once the hub has subscribed every channel this client wants.
        self.ready = asyncio.Event()

    def offer(self, item: Item) -> None:
        if self.dropped:
            return
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            self.dropped = True
            logger.warning("event_hub_client_dropped", channels=sorted(self.channels), queued=QUEUE_SIZE)

    async def wait_ready(self, timeout: float) -> bool:
        """Wait until the hub has subscribed this client's channels; False after ``timeout`` seconds."""
        try:
            await asyncio.wait_for(self.ready.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def get(self, timeout: float) -> Optional[Item]:
        """The next message, ``RESYNC``, or None after ``timeout`` seconds."""
        try:
            return await asyncio.wait_for(self.queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None


class EventHub:
    """One pub/sub connection for every stream in this process."""

    def __init__(self, client_factory: Optional[Callable[[], Any]] = None) -> None:
        self._client_factory = client_factory or _pubsub_client
        self._subs: Set[Subscription] = set()
        self._subscribed: Set[str] = set()
        self._task: Optional["asyncio.Task[None]"] = None
        self._pubsub: Any = None

    @property
    def channels(self) -> Set[str]:
        return {c for sub in self._subs for c in sub.channels}

    async def subscribe(self, channels: Iterable[str]) -> Subscription:
        sub = Subscription(set(channels))
        self._subs.add(sub)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="event_hub")
        return sub

    async def unsubscribe(self, sub: Subscription) -> None:
        self._subs.discard(sub)
        if not self._subs and self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):  # the loop handles its own failures
                await self._task
            self._task = None
            # A client that arrived while the loop stopped found it still running: start it again.
            if self._subs:
                self._task = asyncio.create_task(self._run(), name="event_hub")

    async def _sync_subscriptions(self) -> None:
        wanted = self.channels
        new, gone = wanted - self._subscribed, self._subscribed - wanted
        if new:
            await self._pubsub.subscribe(*sorted(new))
        if gone:
            await self._pubsub.unsubscribe(*sorted(gone))
        self._subscribed = wanted
        for sub in self._subs:
            if not sub.ready.is_set() and sub.channels <= wanted:
                sub.ready.set()

    def _dispatch(self, channel: str, data: str) -> None:
        for sub in list(self._subs):
            if channel in sub.channels:
                sub.offer((channel, data))

    async def _close(self) -> None:
        if self._pubsub is not None:
            try:
                await self._pubsub.close()
            except Exception as exc:
                logger.warning("event_hub_close_failed", error=str(exc), error_type=type(exc).__name__)
        self._pubsub, self._subscribed = None, set()

    async def _run(self) -> None:
        backoff = 0.5
        reconnecting = False
        try:
            while self._subs:
                try:
                    if self._pubsub is None:
                        self._pubsub = self._client_factory().pubsub()
                    await self._sync_subscriptions()
                    if reconnecting:
                        logger.info("event_hub_reconnected", channels=len(self._subscribed))
                        for sub in list(self._subs):
                            sub.offer(RESYNC)
                        reconnecting = False
                    backoff = 0.5
                    if not self._subscribed:
                        await asyncio.sleep(READ_TIMEOUT_SECONDS)
                        continue
                    message = await self._pubsub.get_message(ignore_subscribe_messages=True,
                                                             timeout=READ_TIMEOUT_SECONDS)
                    if message and message.get("type") == "message":
                        self._dispatch(redis_text(message.get("channel")), redis_text(message.get("data")))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("event_hub_connection_lost", error=str(exc), error_type=type(exc).__name__,
                                   retry_in=backoff)
                    await self._close()
                    reconnecting = True
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, RECONNECT_MAX_SECONDS)
        finally:
            await self._close()


def _pubsub_client() -> Any:
    from motet.core.distributed.redis_manager import get_pubsub_redis_client

    return get_pubsub_redis_client("event_hub")


_hubs: Dict[int, EventHub] = {}


def get_event_hub() -> EventHub:
    """This process's hub (one per running event loop)."""
    loop_id = id(asyncio.get_running_loop())
    hub = _hubs.get(loop_id)
    if hub is None:
        hub = _hubs[loop_id] = EventHub()
    return hub


__all__ = ["EventHub", "QUEUE_SIZE", "RESYNC", "Subscription", "get_event_hub"]
