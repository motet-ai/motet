"""
Motet - Event Observer Manager

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    Worker EventObserverManager for the Motet distributed framework.
    Consumes EventBus pub/sub. Subscription scope follows the worker's tenant
    compute domain assignment: a tenant-assigned worker SUBSCRIBEs exactly
    ``{tenant}:events:channel`` + ``motet:events:channel``; platform and blank
    checkout-pool workers subscribe to the platform channel only. A fleet
    process that is not a worker (the API, which serves every tenant's
    streams and vault cache) uses the wildcard ``PSUBSCRIBE
    *:events:channel``, made on the instances it has reached: the
    platform's Valkey. On a stack with tenant Valkeys it also subscribes a
    tenant's own channel when the vault client first asks to keep one of
    that tenant's rows (``hears_tenant``), and answers that it hears the
    tenant once the subscription is confirmed.

Dependencies:
    - typing: Type hints and annotations
    - motet.core.workers.worker_assignment: assignment → channel selection
    - structlog: error log when the assignment cannot be read
    - motet.core.distributed.plane_router: the routed pub/sub (a channel's instance, closing one connection)
    - motet.core.distributed.tenant_valkey_sleep: the waking login and the asleep set for tenant channels
    - Base interfaces and implementations

Usage:
    from motet.core.workers.event_observer_manager import EventObserverManager

Notes:
    - Wildcard ``PSUBSCRIBE *:events:channel`` is only used by a process
      with no assignment, which is never a worker (``require_worker_assignment``
      refuses one at boot): the API
    - The API's tenant channels: subscribed between messages with the
      tenant's waking login (``waking``), which the gateway answers itself
      while the Valkey sleeps and parks across a sleep, so listening wakes
      nothing; a tenant in the asleep set is skipped until asked again. A
      tenant not asked about for ``TENANT_IDLE_SECONDS`` (600) is left. A
      subscribe that fails, or a read error on any connection but the
      platform's, closes that connection and drops its tenants (asked for
      again by their next read); any other read error drops every copy and
      counts toward the error limit, and the first good read after errors
      drops every copy once more. Either way observers with
      ``on_events_missed`` drop the copies they hold.
    - Silent reconnects: redis-py reconnects a dropped pub/sub connection
      inside a read and subscribes it again without raising. The manager
      records each name it asks to (p)subscribe, and for a tenant's channel
      the connection it asked on; a confirmation repeated without being
      asked for is a reconnect. A connection that is closed takes the
      confirmations still awaited on it with it, so none of them stands in
      for a later repeat. A tenant's connection is
      then closed and its tenants subscribed through a freshly resolved
      URL (a Valkey that woke on another host); any other drops every copy.
    - A moved tenant: a subscribe that resolves another URL than the one the
      tenant is subscribed on unhears the tenant and drops its copies
      before it subscribes the new URL, and closes the old connection
      unless another tenant is heard on it. The tenant is heard again only
      once the new subscription is confirmed.
    - Each tenant subscribe and unsubscribe is logged
      (``event_observer_tenant_subscribed`` once it is confirmed,
      ``event_observer_tenant_unsubscribed`` with its reason: idle,
      connection_lost, reconnected, moved, subscribe_failed), with the
      tenant and its gateway's host, never the login.
    - A subscribe for a connection already read is sent by the consumer
      between its reads, never from a subscribe task; a failed subscribe
      takes back its expected confirmation, and so does closing the
      connection it was sent on. Subscribe tasks cancelled at
      shutdown are awaited; a backoff entry goes with its tenant's idle drop.
    - Each tenant subscribe runs as its own task, bounded by
      ``TENANT_SUBSCRIBE_TIMEOUT_SECONDS`` (3): a gateway that does not
      answer holds up no other tenant and no delivery. A failed tenant
      backs off (5 s doubling to 120 s); its rows are not kept meanwhile.
    - Cost per subscribed tenant: one pub/sub connection to its gateway
      (one per tenant Valkey URL) and one subscription; each pass polls
      every connection once
    - When the assignment cannot be read the manager subscribes to the
      platform channel only and logs an error: it never falls back to the
      every-tenant wildcard
    - ``request_resubscribe`` narrows the live subscription when a blank
      checkout-pool worker is claimed for a tenant
    - Handles both ``message`` and ``pmessage`` Redis pub/sub types
    - ``start_event_observers`` registers ``VaultCacheObserver`` first, so every
      process that consumes the bus evicts its vault cache on auth events
    - A snapshot drop stops the consumer at once: one waiting for a message
      is interrupted, one delivering an event finishes it first. The consumer
      closes its pub/sub socket on its own loop; a seat's quiesce waits for
      that with ``wait_dropped_consumer_closed`` (sync) or
      ``await_dropped_consumer_closed`` (from a coroutine), bounded by a timeout
"""


import asyncio
import functools
import json
import time
from typing import Dict, Any, List, Optional, Set, Tuple, cast

import structlog

from .observers import Observer, Event
from ..distributed.redis_manager import get_pubsub_redis_client
from ..distributed.tenant_keys import EVENT_BUS_PSUBSCRIBE_PATTERN
from .concurrency_primitives import WorkerEvent, WorkerLock

logger = structlog.get_logger(__name__)

# A fleet listener unsubscribes a tenant channel nothing asked for in this
# long: twice the vault client's cache life, so no copy it guards is left.
TENANT_IDLE_SECONDS = 600.0
TENANT_IDLE_CHECK_SECONDS = 30.0
# A tenant subscribe (connect, AUTH, SUBSCRIBE) that takes longer is given up;
# the tenant then backs off, doubling from the first delay to the last.
TENANT_SUBSCRIBE_TIMEOUT_SECONDS = 3.0
TENANT_SUBSCRIBE_RETRY_SECONDS = 5.0
TENANT_SUBSCRIBE_RETRY_MAX_SECONDS = 120.0


def _url_host(url: str) -> str:
    """The host (and port) of a pub/sub URL, for logs: never its login."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url or "")
        return f"{parts.hostname}:{parts.port}" if parts.port else str(parts.hostname or "")
    except ValueError:
        return ""


class EventObserverManager:
    """
    Manages observers that consume events from Redis queue instead of direct notification.
    
    This provides:
    - Reliable event delivery with persistence
    - FIFO ordering guarantees
    - Better performance than broker-native events
    - Simpler architecture
    
    ADR-0033 Phase 0: Uses WorkerLock for pool-agnostic thread safety.
    """
    
    def __init__(self, redis_url: Optional[str] = None):
        self.redis_client = get_pubsub_redis_client("observer_manager")
        self.observers: List[Observer] = []
        self.consumer_task: Optional[asyncio.Task] = None
        self.running = False
        self._lock = WorkerLock()  # ADR-0033: Pool-aware lock
        # The loop the consumer runs on, and whether it is waiting for a
        # message right now (read and written on that loop only).
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._waiting_for_message = False
        # Set while no consumer of this manager holds a pub/sub socket.
        self.closed = WorkerEvent()
        self.closed.set()
        self.redis_pattern = EVENT_BUS_PSUBSCRIBE_PATTERN
        # Explicit channel list for tenant compute domains (ADR-0151).
        # None → wildcard PSUBSCRIBE (a fleet process that is not a worker).
        self.channels: Optional[List[str]] = self._resolve_channels()
        # Set by request_resubscribe (warm-pool claim); the consumer loop
        # applies it between messages so no cross-loop juggling is needed.
        self._pending_channels: Optional[List[str]] = None
        # A fleet listener on a stack with tenant Valkeys: the tenants whose
        # channel it was asked to hear (tenant -> when last asked), those
        # whose subscription is confirmed, those waiting for the consumer to
        # subscribe, and the instance each one's channel was subscribed on.
        self._tenant_lock = WorkerLock()
        self._tenants_wanted: Dict[str, float] = {}
        self._tenants_heard: Set[str] = set()
        self._tenants_requested: Set[str] = set()
        self._tenant_urls: Dict[str, str] = {}
        self._next_idle_check = 0.0
        # Subscription confirmations (consumer loop only): how many
        # confirmations of each (connection URL, name) are still awaited
        # (URL "" for a subscribe not sent to a named connection), and the
        # (connection URL, name) pairs confirmed.
        self._expected: Dict[Tuple[str, str], int] = {}
        self._confirmed: Set[Tuple[str, str]] = set()
        # Tenant subscribes in flight (consumer loop only), and each failed
        # tenant's next allowed attempt and its last backoff.
        self._subscribing: Dict[str, "asyncio.Task[None]"] = {}
        self._tenant_retry: Dict[str, Tuple[float, float]] = {}
        # Subscribes for a connection already read, sent by the consumer between reads.
        self._held_subscribes: List[Tuple[str, str, str]] = []
        
        # Performance tracking
        self.events_consumed = 0
        self.events_delivered = 0
        self.delivery_failures = 0
        self.start_time = time.time()

    @staticmethod
    def _resolve_channels() -> Optional[List[str]]:
        """Explicit SUBSCRIBE channels for this process's assignment, or None (a fleet process's wildcard).

        An assignment that cannot be read gives the platform channel only:
        an assigned worker must never hear every tenant's events.
        """
        from .worker_assignment import worker_event_channels
        from ..distributed.tenant_keys import product_key

        try:
            return worker_event_channels()
        except Exception as e:
            logger.error(
                "event_observer_assignment_unreadable",
                error=str(e),
                error_type=type(e).__name__,
                note="subscribing to the platform channel only, not the every-tenant wildcard",
                exc_info=True,
            )
            return [product_key("events:channel")]

    def request_resubscribe(self, channels: Optional[List[str]]) -> None:
        """
        Request the consumer loop to switch its subscription.

        Used when a blank checkout-pool worker is claimed for a tenant: the
        subscription narrows from platform-only to tenant + platform. Safe to
        call from any thread; the running consumer applies it between
        messages. When the consumer is not running yet, the new channels are
        picked up on start.
        """
        self.channels = channels
        self._pending_channels = channels
    
    # --- a fleet listener's tenant channels ---

    def listens_per_tenant(self) -> bool:
        """Whether tenant channels must be subscribed one by one: a fleet listener whose client routes planes.

        Its wildcard is made on the instances its router has reached when it
        subscribes (the platform's), so a tenant whose channel is on its own
        Valkey is heard only through a subscription to that channel. On one
        instance the wildcard hears every channel.
        """
        from ..distributed.plane_router import RoutingClient

        return self.channels is None and isinstance(self.redis_client, RoutingClient)

    def hears_tenant(self, tenant_id: Optional[str], *, unknown_home: bool = False) -> bool:
        """Whether this manager hears ``tenant_id``'s event channel now (None: the platform channel).

        ``unknown_home``: a row whose tenant cannot be named, heard only by a
        process that hears every channel. A fleet listener that routes
        planes hears a tenant with its own Valkey once that channel's
        subscription is confirmed; until then the answer is False and the
        tenant is asked for (``_tenants_requested``), so the consumer
        subscribes it between messages. Asking again keeps it subscribed;
        one not asked for ``TENANT_IDLE_SECONDS`` is unsubscribed.
        """
        from ..distributed.tenant_keys import event_bus_channel

        if self.channels is not None:
            return not unknown_home and event_bus_channel(tenant_id) in self.channels
        if not self.listens_per_tenant():
            return True  # the wildcard on the one instance hears every channel
        if unknown_home or not self.running:
            return False
        channel = event_bus_channel(tenant_id)
        if tenant_id is None or channel == event_bus_channel(None):
            return True
        try:
            from ..distributed.plane_router import plane_of_channel

            router = cast(Any, self.redis_client).router
            if router.url_of(plane_of_channel(channel)) == router.platform_url:
                return True  # on the platform's instance: the wildcard hears it
        except Exception as exc:
            logger.warning("event_observer_tenant_plane_unknown", tenant_id=tenant_id, error=str(exc),
                           error_type=type(exc).__name__)
            return False
        tid = str(tenant_id)
        with self._tenant_lock:
            self._tenants_wanted[tid] = time.monotonic()
            if tid in self._tenants_heard:
                return True
            self._tenants_requested.add(tid)
        return False

    def tenants_heard(self) -> List[str]:
        """The tenants whose own channel this fleet listener is confirmed subscribed to."""
        with self._tenant_lock:
            return sorted(self._tenants_heard)

    async def _subscribe_requested_tenants(self, pubsub: Any) -> None:
        """Start a subscribe for each tenant channel asked for since the last pass (a fleet listener's).

        Each runs as its own task, so a gateway that does not answer holds
        up no other tenant's subscribe and no event's delivery: it ends at
        ``TENANT_SUBSCRIBE_TIMEOUT_SECONDS`` and the tenant then waits out a
        backoff (doubling from ``TENANT_SUBSCRIBE_RETRY_SECONDS`` to
        ``TENANT_SUBSCRIBE_RETRY_MAX_SECONDS``) before an ask subscribes it
        again; until it is heard its rows are not kept. A tenant in the
        asleep set is skipped, and is asked for again by its next read.
        """
        with self._tenant_lock:
            requested, self._tenants_requested = self._tenants_requested, set()
        now = time.monotonic()
        requested = {t for t in requested
                     if t not in self._subscribing and self._tenant_retry.get(t, (0.0, 0.0))[0] <= now}
        if not requested:
            return
        from ..distributed.tenant_valkey_sleep import asleep_tenants

        asleep = await asyncio.to_thread(asleep_tenants)
        for tid in sorted(requested - set(asleep)):
            task = asyncio.create_task(self._subscribe_tenant(pubsub, tid))
            self._subscribing[tid] = task
            task.add_done_callback(functools.partial(self._subscribe_done, tid))

    def _subscribe_done(self, tid: str, _task: "asyncio.Task[None]") -> None:
        self._subscribing.pop(tid, None)

    async def _subscribe_tenant(self, pubsub: Any, tid: str) -> None:
        """Subscribe one tenant's channel through its freshly resolved URL, with its waking login.

        The gateway parks a listener's subscription while the tenant's
        Valkey sleeps and restores it on the wake, and answers a subscribe
        to a sleeping Valkey itself, so listening wakes nothing. A
        connection this pub/sub already reads (the tenant asked for again
        before its confirmation) is not written to from here: the consumer
        sends that subscribe between its reads (``_held_subscribes``). A
        tenant that resolves to another URL than the one it is subscribed on
        (its Valkey moved) is unheard and its copies dropped before it is
        subscribed on the new one: it is heard again once that subscription
        is confirmed. A subscribe that fails or times out takes back its
        expected confirmation, drops the URL (no half-open connection is
        read) and backs the tenant off.
        """
        from ..distributed.tenant_keys import event_bus_channel
        from ..distributed.tenant_valkey_sleep import waking

        channel = event_bus_channel(tid)
        url = ""
        expected = False
        try:
            with waking(tid):
                url = await asyncio.to_thread(pubsub.url_of_channel, channel)
            with self._tenant_lock:
                old = self._tenant_urls.get(tid)
                # Its Valkey moved under a subscription made on the old URL (an ask
                # from before that subscription's confirmation resolves the new one):
                # the tenant is unheard here, in the same lock that records the new
                # URL, so no read is kept on the old confirmation.
                moved = self._unhear({tid}) if old and old != url else {}
                self._tenant_urls[tid] = url
            if moved:
                # Its copies go (events since the move may be missed) and the old
                # connection is closed unless another tenant is heard on it.
                await self._drop_tenants(pubsub, {tid}, unsubscribe=False, urls=moved, reason="moved")
            if pubsub.holds(url):
                self._held_subscribes.append((tid, url, channel))
                return
            self._expect(channel, url=url)
            expected = True
            await asyncio.wait_for(pubsub.subscribe_at(url, channel), TENANT_SUBSCRIBE_TIMEOUT_SECONDS)
            self._tenant_retry.pop(tid, None)
        except Exception as exc:
            if expected:
                self._unexpect(channel, url)
            logger.warning("event_observer_tenant_subscribe_failed", tenant_id=tid, retry_in_s=self._back_off(tid),
                           error=str(exc) or type(exc).__name__, error_type=type(exc).__name__)
            await self._drop_url(pubsub, url, reason="subscribe_failed")

    def _back_off(self, tid: str) -> float:
        """Back ``tid`` off after a failed subscribe; the delay before an ask may subscribe it again."""
        delay = min(max(self._tenant_retry.get(tid, (0.0, 0.0))[1] * 2, TENANT_SUBSCRIBE_RETRY_SECONDS),
                    TENANT_SUBSCRIBE_RETRY_MAX_SECONDS)
        self._tenant_retry[tid] = (time.monotonic() + delay, delay)
        return delay

    async def _send_held_subscribes(self, pubsub: Any) -> None:
        """Send, between reads, the subscribes for connections this pub/sub already reads.

        Nothing else writes to such a connection while it is read, and the
        send is not cut off by a timeout midway.
        """
        held, self._held_subscribes = self._held_subscribes, []
        for tid, url, channel in held:
            self._expect(channel, url=url)
            try:
                await pubsub.subscribe_at(url, channel)
                self._tenant_retry.pop(tid, None)
            except Exception as exc:
                self._unexpect(channel, url)
                logger.warning("event_observer_tenant_subscribe_failed", tenant_id=tid,
                               retry_in_s=self._back_off(tid), error=str(exc) or type(exc).__name__,
                               error_type=type(exc).__name__)
                await self._drop_url(pubsub, url, reason="subscribe_failed")

    def _expect(self, *names: str, url: str = "") -> None:
        """Names this manager is about to (p)subscribe: one confirmation each is not a reconnect.

        Counted, not a set: a tenant asked for again before its first
        confirmation is subscribed twice, and both confirmations are expected.
        ``url``: the connection a tenant's subscribe is sent on, so closing
        that connection takes the confirmation back (``_close_url``).
        """
        for name in names:
            self._expected[(url, name)] = self._expected.get((url, name), 0) + 1

    def _unexpect(self, name: str, url: str = "") -> None:
        """One confirmation of ``name`` on ``url`` is no longer awaited (read, or its subscribe was not sent)."""
        waiting = self._expected.get((url, name), 0)
        if waiting > 1:
            self._expected[(url, name)] = waiting - 1
        else:
            self._expected.pop((url, name), None)

    async def _close_url(self, pubsub: Any, url: str) -> None:
        """Close ``url``'s connection and forget what was confirmed and what is still awaited on it.

        A confirmation not read by now never arrives. Left awaited, it
        would stand in for the repeat a later silent reconnect of this
        tenant's connection sends, and that reconnect would go unnoticed.
        """
        self._expected = {k: n for k, n in self._expected.items() if k[0] != url}
        self._confirmed = {k for k in self._confirmed if k[0] != url}
        await pubsub.close_url(url)

    def _confirmed_name(self, message: Dict[str, Any]) -> Optional[str]:
        """Record a (p)subscribe confirmation; the name when it is a repeat nobody asked for (a silent reconnect).

        redis-py reconnects a dropped pub/sub connection inside a read and
        subscribes it again without raising, so a confirmation repeated on
        one connection (``pubsub_url``) is the only sign that events in the
        gap may have been missed. A pattern is confirmed once per connection
        it was made on.
        """
        from motet.core.utils.redis_decode import redis_text

        name = redis_text(message.get("channel") or "")
        key = (str(message.get("pubsub_url") or ""), name)
        # Awaited on this connection, or by a subscribe not sent to a named one.
        asked_on = key[0] if key in self._expected else ""
        if key in self._confirmed and not self._expected.get((asked_on, name), 0):
            return name
        self._unexpect(name, asked_on)
        self._confirmed.add(key)
        tid = self._tenant_of_channel(name)
        if tid is not None:
            with self._tenant_lock:
                newly = False
                if self._tenant_urls.get(tid) == key[0] or (not key[0] and tid in self._tenant_urls):
                    newly = tid not in self._tenants_heard
                    self._tenants_heard.add(tid)
            if newly:
                logger.info("event_observer_tenant_subscribed", tenant_id=tid, host=_url_host(key[0]))
        return None

    @staticmethod
    def _tenant_of_channel(name: str) -> Optional[str]:
        suffix = ":events:channel"
        if not name.endswith(suffix) or name == "motet" + suffix or "*" in name:
            return None
        return name[: -len(suffix)]

    async def _reconnected(self, pubsub: Any, name: str) -> None:
        """A connection was reconnected under us: its events in the gap may be missed.

        A tenant's connection is closed and its tenants are subscribed again
        through a freshly resolved URL (a Valkey that woke on another host
        is reached there); any other drops every copy.
        """
        tid = self._tenant_of_channel(name)
        with self._tenant_lock:
            url = self._tenant_urls.get(tid) if tid is not None else None
            tenants = {t for t, u in self._tenant_urls.items() if u == url} if url else set()
        logger.warning("event_observer_reconnected", channel=name, tenants=sorted(tenants))
        if tenants and url:
            await self._drop_tenants(pubsub, tenants, unsubscribe=False, reason="reconnected")
            with self._tenant_lock:
                self._tenants_requested |= tenants
            return
        self._missed(None)

    def _unhear(self, tenant_ids: Set[str]) -> Dict[str, str]:
        """Under the tenant lock: ``tenant_ids`` are no longer heard; the URLs they were subscribed on."""
        urls = {t: self._tenant_urls.pop(t) for t in tenant_ids if t in self._tenant_urls}
        self._tenants_heard -= tenant_ids
        names = {f"{t}:events:channel" for t in tenant_ids}
        self._confirmed = {k for k in self._confirmed if k[1] not in names}
        return urls

    async def _drop_tenants(self, pubsub: Any, tenant_ids: Set[str], *, unsubscribe: bool,
                            urls: Optional[Dict[str, str]] = None, reason: str = "") -> None:
        """Stop hearing ``tenant_ids``: unheard first, their copies dropped, then their channels left.

        A connection no other heard tenant shares is closed; on a shared one
        (``unsubscribe``) only these tenants' channels are left. ``urls``:
        tenants the caller already took out under the lock.
        """
        if not tenant_ids:
            return
        with self._tenant_lock:
            if urls is None:
                urls = self._unhear(tenant_ids)
            kept = set(self._tenant_urls.values())
        for tid in sorted(tenant_ids):
            self._missed(tid)
        for tid, url in sorted(urls.items()):
            logger.info("event_observer_tenant_unsubscribed", tenant_id=tid, host=_url_host(url), reason=reason)
        from ..distributed.tenant_keys import event_bus_channel

        for tid, url in sorted(urls.items()):
            try:
                if url not in kept:
                    await self._close_url(pubsub, url)
                elif unsubscribe:
                    await pubsub.unsubscribe_at(url, event_bus_channel(tid))
            except Exception as exc:
                logger.warning("event_observer_tenant_close_failed", tenant_id=tid, error=str(exc),
                               error_type=type(exc).__name__)

    async def _drop_url(self, pubsub: Any, url: str, *, reason: str) -> None:
        """Close ``url``'s connection and stop hearing every tenant on it (asked for again by its next read)."""
        if not url:
            return
        with self._tenant_lock:
            tenants = {t for t, u in self._tenant_urls.items() if u == url}
        if tenants:
            await self._drop_tenants(pubsub, tenants, unsubscribe=False, reason=reason)
        try:
            await self._close_url(pubsub, url)
        except Exception as exc:
            logger.warning("event_observer_url_close_failed", error=str(exc), error_type=type(exc).__name__)

    async def _drop_idle_tenants(self, pubsub: Any) -> None:
        """Unsubscribe the tenants nothing asked for in ``TENANT_IDLE_SECONDS``: no copy of theirs is kept by now.

        Idleness is read and the tenants unheard under one lock, so a read
        that asks meanwhile either keeps the tenant or is not kept.
        """
        now = time.monotonic()
        if now < self._next_idle_check:
            return
        self._next_idle_check = now + TENANT_IDLE_CHECK_SECONDS
        with self._tenant_lock:
            idle = {t for t, at in self._tenants_wanted.items() if now - at > TENANT_IDLE_SECONDS}
            for tid in idle:
                self._tenants_wanted.pop(tid, None)
                self._tenants_requested.discard(tid)
            urls = self._unhear(idle)
            for tid in idle:
                self._tenant_retry.pop(tid, None)
            # A failed tenant nothing asks for any more keeps no backoff entry.
            for tid in [t for t, (at, _d) in self._tenant_retry.items()
                        if t not in self._tenants_wanted and at <= now]:
                self._tenant_retry.pop(tid, None)
        await self._drop_tenants(pubsub, idle, unsubscribe=True, urls=urls, reason="idle")

    def _missed(self, tenant_id: Optional[str]) -> None:
        """Tell observers that may hold copies that events of ``tenant_id`` (None: of any channel) may be missed."""
        with self._lock:
            observers = list(self.observers)
        for observer in observers:
            hook = getattr(observer, "on_events_missed", None)
            if hook is None:
                continue
            try:
                hook(tenant_id)
            except Exception as exc:
                logger.error("event_observer_missed_hook_failed", observer=getattr(observer, "name", "?"),
                             error=str(exc), error_type=type(exc).__name__, exc_info=True)

    async def _after_read_error(self, pubsub: Any, exc: BaseException) -> bool:
        """Handle a failed read; True when it was one connection other than the platform's (dropped; the others go on).

        Events may have been missed while a connection was down. A
        connection other than the platform's (a tenant's, or one whose
        subscribe never completed) is closed and its tenants are heard
        again only after a new subscription (their next read asks), so a
        reconnect never wakes a Valkey. Any other failure drops every copy
        and counts toward the consumer's error limit.
        """
        url = getattr(exc, "pubsub_url", None)
        if self.listens_per_tenant() and url and url != cast(Any, self.redis_client).router.platform_url:
            with self._tenant_lock:
                tenants = sorted(t for t, u in self._tenant_urls.items() if u == url)
            logger.warning("event_observer_tenant_connection_lost", tenants=tenants, error=str(exc),
                           error_type=type(exc).__name__)
            await self._drop_url(pubsub, url, reason="connection_lost")
            return True
        self._missed(None)
        return False

    def register_observer(self, observer: Observer) -> None:
        """Register an observer to receive events from the queue."""
        with self._lock:
            if observer not in self.observers:
                self.observers.append(observer)
                print(f"🎯 EventObserverManager: Registered observer '{observer.name}'")
    
    def unregister_observer(self, observer: Observer) -> None:
        """Unregister an observer."""
        with self._lock:
            if observer in self.observers:
                self.observers.remove(observer)
                print(f"🎯 EventObserverManager: Unregistered observer '{observer.name}'")
    
    async def start_consuming(self) -> None:
        """Start consuming events from Redis queue and notifying observers."""
        if self.running:
            print("⚠️ EventObserverManager: Already consuming events")
            return
            
        self.running = True
        self._loop = asyncio.get_running_loop()
        self.closed.clear()
        self.consumer_task = asyncio.create_task(self._consume_events())
        # However the consumer ends (stopped, cancelled before it ran, failed), its socket is closed by then.
        self.consumer_task.add_done_callback(lambda _task: self.closed.set())
        scope = self.channels if self.channels is not None else self.redis_pattern
        print(f"🚀 EventObserverManager: Started consuming events from {scope}")
    
    async def stop_consuming(self) -> None:
        """Stop consuming events."""
        if not self.running:
            return
            
        self.running = False
        if self.consumer_task:
            self.consumer_task.cancel()
            try:
                await self.consumer_task
            except asyncio.CancelledError:
                pass
        print("🛑 EventObserverManager: Stopped consuming events")

    def request_stop(self) -> None:
        """Stop the consumer from any thread, without waiting for it.

        A consumer waiting for a message is interrupted; one delivering an
        event finishes that event and then stops. Either way it closes its
        pub/sub socket on its own loop, and ``closed`` is set once it has ended.
        """
        self.running = False
        loop, task = self._loop, self.consumer_task
        if loop is None or task is None or loop.is_closed():
            return

        def _interrupt() -> None:
            if self._waiting_for_message and not task.done():
                task.cancel()

        try:
            loop.call_soon_threadsafe(_interrupt)
        except RuntimeError:
            # The loop closed between the check and the call: nothing is waiting on it.
            return
    
    async def _consume_events(self) -> None:
        """Continuously consume events from Redis pub/sub channel."""
        consecutive_errors = 0
        max_consecutive_errors = 10
        pubsub = None
        
        try:
            # Create pub/sub connection. Tenant-assigned / platform / blank
            # workers use an explicit SUBSCRIBE list (ADR-0151); a fleet
            # process that is not a worker uses the wildcard PSUBSCRIBE.
            pubsub = self.redis_client.pubsub()
            subscribed_channels = self.channels
            if subscribed_channels is not None:
                self._expect(*subscribed_channels)
                await pubsub.subscribe(*subscribed_channels)
                print(f"📡 EventObserverManager: Subscribed to {subscribed_channels}")
            else:
                self._expect(self.redis_pattern)
                await pubsub.psubscribe(self.redis_pattern)
                print(f"📡 EventObserverManager: PSubscribed to {self.redis_pattern}")
            self._pending_channels = None
            
            while self.running:
                try:
                    if self.listens_per_tenant():
                        await self._subscribe_requested_tenants(pubsub)
                        await self._send_held_subscribes(pubsub)
                        await self._drop_idle_tenants(pubsub)
                    # Apply a requested subscription change (warm-pool claim)
                    # between messages.
                    if self._pending_channels is not None and self._pending_channels != subscribed_channels:
                        new_channels = self._pending_channels
                        self._pending_channels = None
                        if subscribed_channels is not None:
                            await pubsub.unsubscribe(*subscribed_channels)
                        else:
                            await pubsub.punsubscribe(self.redis_pattern)
                        self._expect(*new_channels)
                        await pubsub.subscribe(*new_channels)
                        subscribed_channels = new_channels
                        print(f"📡 EventObserverManager: Resubscribed to {new_channels}")

                    # Listen for messages with timeout
                    self._waiting_for_message = True
                    try:
                        # A read takes the connections held when it starts: while a
                        # tenant subscribe is in flight, read briefly so its
                        # connection's confirmation is read on the next pass.
                        message = await pubsub.get_message(
                            timeout=0.05 if self._subscribing or self._held_subscribes else 1.0)
                    finally:
                        self._waiting_for_message = False
                    
                    if consecutive_errors:
                        # Recovered: copies kept while the reads failed may be stale.
                        self._missed(None)
                        consecutive_errors = 0
                    if message and message['type'] in ('subscribe', 'psubscribe'):
                        repeat = self._confirmed_name(message)
                        if repeat is not None:
                            await self._reconnected(pubsub, repeat)
                    if message and message['type'] in ('message', 'pmessage'):
                        event_json = message['data']
                        event_data = json.loads(event_json)
                        
                        # Convert to Event object
                        event = Event.from_dict(event_data)
                        
                        # Notify all observers
                        await self._notify_observers(event)
                        
                        self.events_consumed += 1
                        consecutive_errors = 0  # Reset error counter on success
                        
                        # Log progress every 100 events
                        if self.events_consumed % 100 == 0:
                            print(f"📊 EventObserverManager: Consumed {self.events_consumed} events")
                
                except Exception as e:
                    if await self._after_read_error(pubsub, e):
                        continue  # one tenant's connection: dropped, the others go on
                    consecutive_errors += 1
                    self.delivery_failures += 1
                    print(f"❌ EventObserverManager: Error consuming events: {e}")
                    
                    if consecutive_errors >= max_consecutive_errors:
                        print(f"💥 EventObserverManager: Too many consecutive errors ({consecutive_errors}), stopping")
                        self.running = False
                        break
                    
                    # Exponential backoff on errors
                    await asyncio.sleep(min(2 ** consecutive_errors, 30))
        
        finally:
            pending = list(self._subscribing.values())
            for task in pending:
                task.cancel()
            if pending:
                # Each closes its half-made connection as it is cancelled.
                await asyncio.gather(*pending, return_exceptions=True)
            # Clean up pub/sub connection
            if pubsub:
                try:
                    if subscribed_channels is not None:
                        await pubsub.unsubscribe(*subscribed_channels)
                    else:
                        await pubsub.punsubscribe(self.redis_pattern)
                    await pubsub.close()
                    print("📡 EventObserverManager: Unsubscribed and closed pub/sub connection")
                except Exception as e:
                    print(f"⚠️ EventObserverManager: Error closing pub/sub connection: {e}")
    
    async def _notify_observers(self, event: Event) -> None:
        """Notify all registered observers of an event."""
        with self._lock:
            observers_to_notify = list(self.observers)
        
        successful_deliveries = 0
        failed_deliveries = 0
        
        for observer in observers_to_notify:
            try:
                # Check if observer should receive this event
                if event.matches_filter(observer.get_event_filter()):
                    # Handle event safely (includes error tracking)
                    success = observer.handle_event_safely(event)
                    if success:
                        successful_deliveries += 1
                    else:
                        failed_deliveries += 1
                        
            except Exception as e:
                failed_deliveries += 1
                observer_name = getattr(observer, 'name', 'unknown')
                print(f"❌ EventObserverManager: Observer '{observer_name}' failed: {e}")
                import traceback
                traceback.print_exc()
        
        self.events_delivered += successful_deliveries
        
        # Log delivery stats for reasoning events
        if event.event_type == "reasoning_step":
            print(f"🎯 EventObserverManager: Delivered {event.event_type} to {successful_deliveries} observers")
    
    def get_stats(self) -> Dict[str, Any]:
        """Get performance statistics."""
        uptime = time.time() - self.start_time
        events_per_second = self.events_consumed / uptime if uptime > 0 else 0
        
        return {
            "running": self.running,
            "observers_count": len(self.observers),
            "events_consumed": self.events_consumed,
            "events_delivered": self.events_delivered,
            "delivery_failures": self.delivery_failures,
            "uptime_seconds": uptime,
            "events_per_second": events_per_second,
            "success_rate": (self.events_delivered / self.events_consumed * 100) if self.events_consumed > 0 else 0
        }


# Global instance for the event observer manager
_event_observer_manager: Optional[EventObserverManager] = None


def get_event_observer_manager() -> EventObserverManager:
    """Get the global event observer manager instance."""
    global _event_observer_manager
    if _event_observer_manager is None:
        _event_observer_manager = EventObserverManager()
    return _event_observer_manager


async def start_event_observers() -> None:
    """Start the event observer system.

    Every process that consumes the bus holds its own vault client cache, so
    the vault cache observer is registered here: another process's OAuth write
    reaches this one only as an auth event.
    """
    from motet.core.security.vault_cache_observer import register_vault_cache_observer

    register_vault_cache_observer()
    manager = get_event_observer_manager()
    await manager.start_consuming()


async def stop_event_observers() -> None:
    """Stop the event observer system."""
    manager = get_event_observer_manager()
    await manager.stop_consuming()


def register_event_observer(observer: Observer) -> None:
    """Register an observer with the event system."""
    manager = get_event_observer_manager()
    manager.register_observer(observer)


def unregister_event_observer(observer: Observer) -> None:
    """Unregister an observer from the event system."""
    manager = get_event_observer_manager()
    manager.unregister_observer(observer)


# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402

# Observers the last reset took out of the manager, for the wake to re-register.
_saved_observers: List[Observer] = []
# The longest a quiesce waits for a dropped consumer to close its socket:
# above the consumer's 1 s message wait, which bounds a stop the interrupt missed.
CONSUMER_CLOSE_TIMEOUT_S = 1.2
# ``closed`` of the manager the last reset stopped: its consumer closes its socket on its own loop.
_dropped_closed: Optional[WorkerEvent] = None


def _drop_for_snapshot() -> bool:
    """Stop the manager (its pubsub holds a socket) and keep its observers for the wake."""
    global _event_observer_manager, _saved_observers, _dropped_closed
    manager, _event_observer_manager = _event_observer_manager, None
    if manager is None:
        _dropped_closed = None
        return False
    _saved_observers = list(manager.observers)
    _dropped_closed = manager.closed
    manager.request_stop()
    return True


def _dropped_consumer_closed() -> bool:
    closed = _dropped_closed
    return closed is None or closed.is_set()


def wait_dropped_consumer_closed(timeout: float = CONSUMER_CLOSE_TIMEOUT_S) -> bool:
    """Block until the consumer the last snapshot drop stopped has closed its pub/sub socket.

    True when it has (or none was running), False when ``timeout`` seconds
    passed first. For sync code whose consumer runs on another thread's loop.
    """
    closed = _dropped_closed
    return closed is None or bool(closed.wait(timeout))


async def await_dropped_consumer_closed(timeout: float = CONSUMER_CLOSE_TIMEOUT_S, poll_seconds: float = 0.01) -> bool:
    """``wait_dropped_consumer_closed`` from a coroutine: it yields, so a consumer on this loop can close."""
    deadline = time.monotonic() + timeout
    while not _dropped_consumer_closed():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(poll_seconds)
    return True


def take_saved_observers() -> List[Observer]:
    """The observers the last reset saved; cleared once taken."""
    global _saved_observers
    observers, _saved_observers = _saved_observers, []
    return observers


register_snapshot_unsafe("event_observers", _drop_for_snapshot)
