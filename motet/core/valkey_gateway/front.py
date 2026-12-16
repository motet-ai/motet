"""
Motet - Valkey gateway: the front of the tenant Valkeys that sleep on this host

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-03

Description:
    A tenant Valkey hibernates when its tenant has been idle a while; its
    host's gateway is where every client reaches it, so the gateway is its
    front. ``TenantFront`` keeps, per tenant on this host:

    - **holding:** a connection that needs a tenant's Valkey while it is
      quiescing or asleep waits (``wait_awake``); for an asleep one the front
      asks the platform to wake it, once per ``resend_seconds`` while
      anyone waits (``LPUSH motet:tenant_valkey_wakes``: the tenant id, no
      secret), and lets the waiters on when the host agent's hand-off says
      awake again. A login that may not wake (``fleet-nowake:<T>``, the
      platform's sweeps) is answered ``ASLEEP`` instead. A wake that takes
      longer than ``wake_timeout`` is an error reply, not a closed connection;
    - **activity:** every command a waking client sends a tenant's Valkey,
      and every connection that holds a subscription or a reply in flight
      there, keeps ``motet:tenant_valkey_front:{T}`` alive (written every
      ``flush_seconds``, expiring after ``activity_seconds``; its value is
      the time and the login, command and key that last used it): the
      platform sleeps a tenant's Valkey only when that key is gone. A
      sweep's connection never counts, and neither does a waking fleet
      connection that only listens (``Session.parkable``);
    - **parked listeners:** at a quiesce such a connection is parked, last
      and after every other link is detached (``Session.park``), and the
      front keeps it by tenant. When the hand-off says awake again the
      front restores every parked session of the tenant before
      ``wait_awake`` returns for anyone (``restore_parked``, one caller at
      a time), so nothing is published before its listeners are
      subscribed; the flush loop restores those of a Valkey that woke with
      nobody waiting here and closes those of one that left this host
      (``sweep_parked``). A session whose park or restore fails is closed:
      its client reconnects and subscribes anew;
    - **quiesce:** before the host agent hibernates a tenant's Valkey it asks
      the gateway on the control socket. The front holds new connections
      for the tenant, waits up to ``quiesce_seconds`` for its connections'
      replies, and detaches their tenant links (the clients stay
      connected), all of them before it awaits anything, right after the
      check that found them owing nothing, so a command sent from then on
      waits for the wake. A connection whose client is gone (closed) holds
      nothing and is detached at once. Each quiesce bumps the tenant's
      ``epoch``: a tenant link that was still opening when it began is
      closed unused once it opens (``server``), and its command waits too. After the wait, a sweep's connection still
      holding the link (a blocking read, a subscription, MULTI or WATCH)
      is closed: a sweep keeps no Valkey awake, and its client reconnects
      and is answered ``ASLEEP``. A waking connection still subscribed or
      waiting on a reply makes the answer ``busy``, naming each holder
      (its login, what it holds and its last command; the
      ``valkey_gateway_quiesce_busy`` line), and the agent keeps the Valkey
      awake; a forced quiesce (a step-up, which cannot wait) closes those
      connections instead, and their clients reconnect and wait for the
      wake. A command already sent is run by the Valkey whether or not its
      client stays connected, so no write in flight is lost. ``asleep``
      and ``resume`` end the quiesce (hibernated, or the hibernate failed),
      and drop the tenant's cached hand-off, so no connection made just
      after a sleep is sent to the stopped Valkey on a cached ``awake``; a
      connection that fails to open its tenant link anyway (the Valkey was
      moved or removed) drops it too and waits once more (``server``);
      ``awake`` lets waiters on at once instead of at the next poll.
    - **the control limit:** every control operation is answered within
      ``CONTROL_LIMIT_SECONDS`` (8 s), inside the host agent's 10 s wait,
      or within the ``limit`` the parent passes. A quiesce that cannot
      finish by then, or whose asker hung up first (``ControlSocket``), is
      cancelled and let go (``valkey_gateway_quiesce_let_go``): the tenant
      is not held, the links it detached open again at their next command,
      and the listeners it parked are restored at once. A ``resume`` cancels
      a quiesce still under way.

    A ``SCRIPT LOAD`` for a tenant whose Valkey does not serve is answered
    with the script's SHA by the gateway (``server``): a script load never
    wakes a Valkey, and an ``EVALSHA`` after the wake loads it again.

Dependencies:
    - asyncio (stdlib): the waits, the control socket and the flush loop
    - motet.core.valkey_gateway.handoff: the hand-off states
    - motet.core.valkey_gateway.resp: the platform writes over the gateway's own upstream

Usage:
    front = TenantFront(gateway, handoff_urls)
    await front.wait_awake("acme", wakes=True)
    await front.serve_control("/run/motet-valkey-gateway/control.sock")

Notes:
    - The platform writes go over one connection of the gateway's own
      upstream (its credential, its TLS), serialized; a failed write is
      logged and retried at the next flush or wait.
    - The control socket is a Unix socket only the host agent (root) can
      reach: one JSON line in, one JSON line out (``ControlSocket``). On a
      host with several gateway processes the parent serves it and passes
      each request to the process the tenant is placed on (``processes``);
      a front asked about a tenant its process does not own answers not
      ``ok`` and changes nothing, and its answers name the process.
    - On a host with several gateway processes, a waking connection that
      finds its tenant's Valkey asleep asks the parent first whether the
      tenant moves to a less loaded process (``Placement.waking``, once per
      wake). When it moves, every session of the tenant here is closed
      (none holds a link: the Valkey sleeps) and every waiter raises
      ``TenantMoved``, so no command of theirs reaches the Valkey from this
      process; their clients connect again and wake it where it is now.
      ``drop`` forgets what the front kept for a tenant that left.
    - Listeners are parked all at once, so listeners that do not answer
      their park cost ``PARK_BARRIER_SECONDS`` together, not each.
    - ``linked`` holds the sessions with an open tenant link by tenant, so
      the in-use check and a quiesce read one tenant's sessions, not every
      session of the gateway. A quiesce's answer counts ``detached``, and
      ``parked`` and ``closed`` when there are any.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple

import structlog

from motet.core.distributed.tenant_valkey_sleep import ACTIVITY_PREFIX, WAKES_KEY, activity_key

from . import resp
from .handoff import ABSENT, AWAKE, HandoffUrls, TenantValkeyAbsent, TenantValkeyAsleep

if TYPE_CHECKING:
    from .server import Gateway

logger = structlog.get_logger(__name__)

# How long a closing listener waits for its connections to finish closing.
SERVER_CLOSE_WAIT_S = 2.0

POLL_SECONDS = 0.05

# How long a control operation may take, from the request to the answer. The host agent waits 10 s for an
# answer and treats none as "not ok": a quiesce answered after that would leave a tenant held that nobody
# hibernates, so the gateway answers within this, or lets the quiesce go.
CONTROL_LIMIT_SECONDS = 8.0


class TenantMoved(Exception):
    """The tenant is served by another gateway process now: this session ends without a reply."""


class ControlSocket:
    """The Unix socket the host agent asks on: one JSON line in, ``answer``'s JSON line out."""

    def __init__(self, answer: Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]) -> None:
        self._answer = answer
        self._server: Optional[asyncio.base_events.Server] = None
        # The connections being answered: ``close`` ends them before it awaits the listener.
        self._writers: Set[asyncio.StreamWriter] = set()

    async def _session(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            line = await asyncio.wait_for(reader.readline(), 5.0)
            try:
                request = json.loads(line or b"{}")
            except ValueError:
                request = {}
            request = request if isinstance(request, dict) else {}
            answer = await self._answered(request, reader)
            if answer is None:
                return
            writer.write(json.dumps(answer).encode() + b"\n")
            await writer.drain()
        except (OSError, asyncio.TimeoutError) as exc:
            logger.warning("valkey_gateway_control_error", error=str(exc))
        finally:
            self._writers.discard(writer)
            writer.close()

    async def _answered(self, request: Dict[str, Any], reader: asyncio.StreamReader) -> Optional[Dict[str, Any]]:
        """``request``'s answer; None when the asker hung up on a quiesce first, which is then let go.

        The host agent closes its end when its own wait ends, and takes no
        answer as "not ok": it does not hibernate. A quiesce it gave up on is
        cancelled, which ends the hold. ``asleep``, ``resume`` and ``awake``
        are carried out whether or not anyone still waits: each ends a hold.
        """
        answering = asyncio.ensure_future(self._answer(request))
        gone = asyncio.ensure_future(reader.read(1))
        try:
            while not answering.done():
                await asyncio.wait({answering, gone}, return_when=asyncio.FIRST_COMPLETED)
                if answering.done() or not gone.done():
                    continue
                if gone.exception() is None and gone.result() and not reader.at_eof():
                    gone = asyncio.ensure_future(reader.read(1))  # more bytes, not a hang-up: keep watching
                    continue
                if request.get("op") != "quiesce":
                    await answering
                    break
                answering.cancel()
                try:
                    await answering
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        raise
                logger.warning("valkey_gateway_control_asker_gone", op="quiesce", tenant_id=request.get("tenant"))
                return None
            return answering.result()
        finally:
            gone.cancel()
            if not answering.done():
                answering.cancel()

    async def serve(self, path: str) -> None:
        """Listen for the host agent on ``path`` (owner-only)."""
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, mode=0o700, exist_ok=True)
        if os.path.exists(path):
            os.unlink(path)
        self._server = await asyncio.start_unix_server(self._session, path)
        os.chmod(path, 0o600)
        logger.info("valkey_gateway_control_listening", path=path)

    async def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
            for writer in list(self._writers):
                writer.close()
            await wait_server_closed(server, "control")


class TenantFront:
    """Holds, wakes, records activity and quiesces for the tenant Valkeys on this host."""

    def __init__(self, gateway: "Gateway", handoff: Optional[HandoffUrls], *, wake_timeout: float = 30.0,
                 resend_seconds: float = 5.0, activity_seconds: float = 300.0, flush_seconds: float = 5.0,
                 quiesce_seconds: float = 3.0) -> None:
        self.gw = gateway
        self.handoff = handoff
        self.wake_timeout = wake_timeout
        self.resend_seconds = resend_seconds
        self.activity_seconds = activity_seconds
        self.flush_seconds = flush_seconds
        self.quiesce_seconds = quiesce_seconds
        self.quiescing: Set[str] = set()
        # tenant -> what last used it (login, command, key): the activity key's value.
        self.active: Dict[str, str] = {}
        self._changed: Dict[str, asyncio.Event] = {}
        self._wake_sent: Dict[str, float] = {}
        self._platform: Optional[Tuple[asyncio.StreamReader, asyncio.StreamWriter]] = None
        self._platform_lock: Optional[asyncio.Lock] = None
        self._control = ControlSocket(self._control_request)
        # tenant -> the sessions with an open tenant link, and those whose link is parked (``parking``).
        self.linked: Dict[str, List[Any]] = {}
        self.parked: Dict[str, List[Any]] = {}
        self._restore_locks: Dict[str, asyncio.Lock] = {}
        # tenant -> how many quiesces began: a tenant link opened across one is not used (``epoch``).
        self._epochs: Dict[str, int] = {}
        # tenant -> its quiesce under way, which a ``resume`` or a late answer cancels; restores a let-go started.
        self._quiesces: Dict[str, "asyncio.Task[Dict[str, Any]]"] = {}
        self._restores: Set["asyncio.Task[None]"] = set()

    def epoch(self, tenant_id: str) -> int:
        """How many quiesces of ``tenant_id`` began here: a link opened while it changed is closed unused."""
        return self._epochs.get(tenant_id, 0)

    @property
    def enabled(self) -> bool:
        return self.handoff is not None

    # --- the tenant's sessions ---

    def link_opened(self, session: Any) -> None:
        """``session`` opened its tenant link: a quiesce and the in-use check find it by its tenant."""
        tenant_id = session._link_tenant()
        if tenant_id and session not in self.linked.setdefault(tenant_id, []):
            session._linked_tenant = tenant_id
            self.linked[tenant_id].append(session)

    def link_closed(self, session: Any) -> None:
        _drop(self.linked, getattr(session, "_linked_tenant", ""), session)

    def note_parked(self, session: Any) -> None:
        """``session`` listens on a tenant link that is closed while the Valkey sleeps: restored on its wake."""
        tenant_id = session._link_tenant()
        if tenant_id and session not in self.parked.setdefault(tenant_id, []):
            self.parked[tenant_id].append(session)

    def forget_parked(self, session: Any) -> None:
        _drop(self.parked, session._link_tenant(), session)

    async def restore_parked(self, tenant_id: str) -> None:
        """Subscribe ``tenant_id``'s parked sessions again, before anyone else reaches its Valkey.

        One caller restores; the others wait for it. A session whose restore
        fails is closed: its client reconnects and subscribes anew.
        """
        lock = self._restore_locks.get(tenant_id)
        if not self.parked.get(tenant_id) and (lock is None or not lock.locked()):
            return
        lock = self._restore_locks.setdefault(tenant_id, asyncio.Lock())
        async with lock:  # a restore under way is waited for: nobody passes it
            sessions = self.parked.pop(tenant_id, [])
            if not sessions:
                return
            started, failed = time.monotonic(), 0
            for session in sessions:
                if session.closed:
                    continue
                try:
                    await session.restore_parked()
                except (OSError, asyncio.TimeoutError, TenantValkeyAsleep, TenantValkeyAbsent) as exc:
                    failed += 1
                    logger.warning("valkey_gateway_parked_restore_failed", tenant_id=tenant_id, error=str(exc),
                                   error_type=type(exc).__name__)
                    session.parked = False
                    session.close_client()
            logger.info("valkey_gateway_parked_restored", tenant_id=tenant_id, restored=len(sessions) - failed,
                        failed=failed, seconds=round(time.monotonic() - started, 3))

    def close_parked(self, tenant_id: str, reason: str) -> None:
        """End ``tenant_id``'s parked clients (its Valkey is no longer this host's): they reconnect through the map."""
        sessions = self.parked.pop(tenant_id, [])
        for session in sessions:
            session.parked = False
            session.close_client()
        if sessions:
            logger.info("valkey_gateway_parked_closed", tenant_id=tenant_id, closed=len(sessions), reason=reason)

    async def sweep_parked(self) -> None:
        """Restore the parked sessions of a Valkey that woke with nobody waiting on it, and end those of one that left."""
        if self.handoff is None:
            return
        for tenant_id in list(self.parked):
            if tenant_id in self.quiescing:
                continue
            state = self.handoff.entry(tenant_id).state
            if state == AWAKE:
                await self.restore_parked(tenant_id)
            elif state == ABSENT and not self.gw.config.test_instance_url:
                self.close_parked(tenant_id, "its Valkey does not run on this host")

    # --- holding ---

    def _event(self, tenant_id: str) -> asyncio.Event:
        event = self._changed.get(tenant_id)
        if event is None:
            event = self._changed[tenant_id] = asyncio.Event()
        return event

    def _notify(self, tenant_id: str) -> None:
        event = self._changed.pop(tenant_id, None)
        if event is not None:
            event.set()

    def is_awake(self, tenant_id: str) -> bool:
        """Whether ``tenant_id``'s Valkey serves now, as far as the cached hand-off says (no wait, no wake)."""
        if self.handoff is None:
            return True
        return tenant_id not in self.quiescing and self.handoff.entry(tenant_id).state == AWAKE

    async def wait_awake(self, tenant_id: str, *, wakes: bool, why: str = "") -> None:
        """Return once ``tenant_id``'s Valkey serves; raise ``TenantValkeyAsleep`` or ``TenantValkeyAbsent``.

        ``why`` (the login and the command that needs it) goes on the wake request's log line.
        """
        if self.handoff is None:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.wake_timeout
        fresh = False
        while True:
            event = self._event(tenant_id)
            if not self.gw.owns(tenant_id):
                raise TenantMoved(f"tenant {tenant_id!r} is served by another gateway process")
            if tenant_id not in self.quiescing:
                entry = self.handoff.entry(tenant_id, fresh=fresh)
                if entry.state == AWAKE:
                    # Its listeners first: nothing is published before they are subscribed again.
                    await self.restore_parked(tenant_id)
                    return
                if entry.state == ABSENT:
                    if self.gw.config.test_instance_url:
                        return  # a test stack's tenant: on its test instance, which never sleeps
                    self.close_parked(tenant_id, "its Valkey does not run on this host")
                    raise TenantValkeyAbsent(f"tenant {tenant_id!r}'s Valkey does not run on this host")
                if not wakes:
                    raise TenantValkeyAsleep(f"tenant {tenant_id!r}'s Valkey is asleep")
                await self._ask_wake(tenant_id, why)
            elif not wakes:
                raise TenantValkeyAsleep(f"tenant {tenant_id!r}'s Valkey is going to sleep")
            remaining = deadline - loop.time()
            if remaining <= 0:
                logger.error("valkey_gateway_wake_timeout", tenant_id=tenant_id, seconds=self.wake_timeout)
                raise TenantValkeyAsleep(f"tenant {tenant_id!r}'s Valkey did not wake within {self.wake_timeout:.0f} s")
            fresh = True
            try:
                await asyncio.wait_for(event.wait(), min(POLL_SECONDS, remaining))
            except asyncio.TimeoutError:
                pass

    async def _ask_wake(self, tenant_id: str, why: str = "") -> None:
        now = time.monotonic()
        last = self._wake_sent.get(tenant_id, -1e9)
        if now - last < self.resend_seconds:
            return
        self._wake_sent[tenant_id] = now
        placement = self.gw.placement
        if placement is not None and now - last >= self.wake_timeout and await placement.waking(tenant_id):
            # A new wake, and the parent placed the tenant on a less loaded process: it is woken there.
            self._wake_sent.pop(tenant_id, None)
            raise TenantMoved(f"tenant {tenant_id!r} moved to another gateway process at its wake")
        try:
            await self._platform_command([b"LPUSH", WAKES_KEY.encode(), tenant_id.encode()])
            logger.info("valkey_gateway_wake_requested", tenant_id=tenant_id, by=why)
        except (OSError, ConnectionError, resp.ProtocolError) as exc:
            # The next wait sends it again.
            self._wake_sent.pop(tenant_id, None)
            logger.error("valkey_gateway_wake_request_failed", tenant_id=tenant_id, error=str(exc))

    # --- activity ---

    def note(self, tenant_id: str, why: str = "") -> None:
        if tenant_id:
            self.active[tenant_id] = why

    def _in_use(self) -> Dict[str, str]:
        """Tenants a waking connection holds a subscription or a reply in flight on: in use even when quiet.

        A sweep's connection never counts: a sweep keeps no Valkey awake. Nor
        does a connection whose client is gone (closed): nothing waits on it.
        Nor does a fleet connection that only listens: it is parked when the
        Valkey sleeps.
        """
        from .server import TENANT_LINK

        return {tenant_id: f"held by {s._why}" for tenant_id, sessions in self.linked.items() for s in sessions
                if s._wakes() and not s.closed and s.link_busy(TENANT_LINK) and not s.parkable()}

    async def flush(self) -> None:
        used = {**self._in_use(), **self.active}
        used.pop("", None)
        self.active = {}
        if not used:
            return
        ttl = str(int(self.activity_seconds)).encode()
        try:
            for tenant_id, why in sorted(used.items()):
                # The value says what used it last (for "what keeps this Valkey awake").
                value = f"{int(time.time())} {why}".strip().encode()
                await self._platform_command([b"SET", activity_key(tenant_id).encode(), value, b"EX", ttl])
        except (OSError, ConnectionError, resp.ProtocolError) as exc:
            self.active = {**used, **self.active}
            logger.error("valkey_gateway_activity_write_failed", tenants=len(used), error=str(exc))

    async def run_flush(self) -> None:
        while True:
            await asyncio.sleep(self.flush_seconds)
            await self.flush()
            await self.sweep_parked()

    async def _platform_command(self, args: List[bytes]) -> Any:
        """One command on the gateway's own platform connection; its reply (an error reply raises)."""
        if self._platform_lock is None:
            self._platform_lock = asyncio.Lock()
        async with self._platform_lock:
            try:
                if self._platform is None:
                    self._platform = await self.gw.upstream.open()
                reader, writer = self._platform
                writer.write(resp.encode_command(args))
                await writer.drain()
                parser = resp.reply_parser()
                while True:
                    data = await asyncio.wait_for(reader.read(65536), 5.0)
                    if not data:
                        raise ConnectionError("the platform Valkey closed the gateway's connection")
                    parser.feed(data)
                    for raw, _push in parser.replies():
                        if raw.startswith(b"-"):
                            raise resp.ProtocolError(raw[:120].decode(errors="replace"))
                        return resp.parse_value(raw)
            except BaseException:
                if self._platform is not None:
                    self._platform[1].close()
                self._platform = None
                raise

    # --- quiesce ---

    async def quiesce(self, tenant_id: str, *, force: bool = False) -> Dict[str, Any]:
        """Hold ``tenant_id``'s new connections and detach its idle ones; ``busy`` when a waking one stays in use.

        Every connection's reply in flight is waited for, up to
        ``quiesce_seconds``. A connection whose client is gone (closed) holds
        nothing anyone waits on and is detached at once. After the wait, a
        sweep's connection (``fleet-nowake``) still holding the link (a
        blocking read, a subscription, a MULTI or WATCH: a plain command's
        reply comes in milliseconds) is closed, as a sweep keeps no Valkey
        awake: its client reconnects and is answered ``ASLEEP``. A waking
        connection still in use makes the answer ``busy``, naming each holder.

        ``force``: a connection still in use after the wait is closed (its client reconnects and is held).
        """
        self.quiescing.add(tenant_id)
        self._epochs[tenant_id] = self.epoch(tenant_id) + 1
        try:
            return await self._quiesce(tenant_id, force)
        except asyncio.CancelledError:
            self._let_go(tenant_id)
            raise

    async def _quiesce(self, tenant_id: str, force: bool) -> Dict[str, Any]:
        from .server import TENANT_LINK

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.quiesce_seconds
        while True:
            sessions = list(self.linked.get(tenant_id, ()))
            listening = [s for s in sessions if not s.closed and s.parkable()]
            busy = [s for s in sessions if s.link_busy(TENANT_LINK) and not s.closed and s not in listening]
            if not busy:
                parked, closed = await self._detach(sessions, listening)
                detached = len(sessions) - parked - closed
                logger.info("valkey_gateway_quiesced", tenant_id=tenant_id, detached=detached, parked=parked, closed=closed)
                return {"ok": True, "detached": detached, **_counts(parked=parked, closed=closed)}
            if loop.time() < deadline:
                await asyncio.sleep(0.02)
                continue
            holders = [s.holder(TENANT_LINK) for s in busy]
            waking = [s for s in busy if s._wakes()]
            if force or not waking:
                rest = [s for s in sessions if s not in busy]
                parked, unanswered = await self._detach(sessions, listening, closing=busy)
                closed = len(busy) + unanswered
                event = "valkey_gateway_quiesced_by_force" if force else "valkey_gateway_quiesced_sweeps_closed"
                logger.warning(event, tenant_id=tenant_id, closed=closed, parked=parked, holders=holders)
                return {"ok": True, "detached": len(rest) - parked - unanswered, "closed": closed,
                        **_counts(parked=parked)}
            self.resume(tenant_id)
            logger.info("valkey_gateway_quiesce_busy", tenant_id=tenant_id, busy=len(waking), holders=holders)
            named = "; ".join(_holder_text(s.holder(TENANT_LINK)) for s in waking)
            return {"ok": False, "error": f"busy: {len(waking)} connection(s) in use: {named}"}

    async def _detach(self, sessions: List[Any], listening: List[Any],
                      closing: Sequence[Any] = ()) -> Tuple[int, int]:
        """Detach ``sessions``' tenant links, the ``listening`` ones last and parked; ``(parked, closed)``.

        Every other link is taken away before anything is awaited, right
        after the check that found them owing nothing: a command sent from
        here waits for the wake instead of reaching the Valkey on a link
        about to close (and its client waiting for a reply that never
        comes). ``closing``'s clients are closed first. Then the listeners
        are parked, all at once, so nothing can publish while a listener's
        link is checked for what the Valkey already sent it. A listener
        whose Valkey does not answer that check is closed instead: its
        client reconnects and subscribes anew.
        """
        from .server import TENANT_LINK

        for session in closing:
            session.close_client()
        pumps = [session.unlink(TENANT_LINK) for session in sessions if session not in listening]
        for session, pump in zip([s for s in sessions if s not in listening], pumps):
            await session.reap(pump)
        answered = await asyncio.gather(*(session.park() for session in listening))
        closed = 0
        for session, ok in zip(listening, answered):
            if not ok:
                closed += 1
                session.close_client()
                await session.detach_link(TENANT_LINK)
        return sum(answered), closed

    def _let_go(self, tenant_id: str) -> None:
        """A quiesce stopped before its answer (too late, or nobody waits for it): the tenant is not held.

        Links it detached open again at their next command. Listeners it
        parked are restored at once, before anyone passes the wake's check.
        """
        if tenant_id not in self.quiescing:
            return
        self.resume(tenant_id)
        logger.warning("valkey_gateway_quiesce_let_go", tenant_id=tenant_id, parked=len(self.parked.get(tenant_id, ())))
        if self.parked.get(tenant_id):
            task = asyncio.ensure_future(self.restore_parked(tenant_id))
            self._restores.add(task)
            task.add_done_callback(self._restores.discard)

    def drop(self, tenant_id: str) -> None:
        """``tenant_id`` left this gateway process: forget its hand-off, wake and parking state; waiters look again."""
        self.forget(tenant_id)
        self._wake_sent.pop(tenant_id, None)
        self.parked.pop(tenant_id, None)
        self._restore_locks.pop(tenant_id, None)
        self._notify(tenant_id)

    def forget(self, tenant_id: str) -> None:
        """Drop ``tenant_id``'s cached hand-off: its next read is the file's."""
        if self.handoff is not None:
            self.handoff.forget(tenant_id)

    def resume(self, tenant_id: str) -> None:
        """The quiesce is over (the Valkey hibernated, or its hibernate failed): waiters look again.

        They look at the hand-off file, not the cache: a cached ``awake`` from
        before the sleep would send them to a Valkey that has just stopped.
        """
        self.quiescing.discard(tenant_id)
        self.forget(tenant_id)
        self._notify(tenant_id)
        self.gw.maybe_idle(tenant_id)

    async def _control_request(self, request: Dict[str, Any]) -> Dict[str, Any]:
        op, tenant_id = str(request.get("op") or ""), str(request.get("tenant") or "")
        if not tenant_id:
            return {"ok": False, "error": "no tenant"}
        if not self.gw.owns(tenant_id):
            # Another gateway process serves this tenant: an ``ok`` here would let its Valkey sleep unquiesced.
            logger.error("valkey_gateway_control_not_this_process", op=op, tenant_id=tenant_id)
            return {"ok": False, "error": f"tenant {tenant_id!r} is not served by this gateway process",
                    **self.gw._process_fields()}
        return {**await self._control_op(op, tenant_id, request), **self.gw._process_fields()}

    async def _control_op(self, op: str, tenant_id: str, request: Dict[str, Any]) -> Dict[str, Any]:
        if op == "quiesce":
            return await self._limited_quiesce(tenant_id, bool(request.get("force")), _limit(request))
        if op in ("asleep", "resume", "awake"):
            await self._stop_quiesce(tenant_id)
            self.resume(tenant_id)
            return {"ok": True}
        return {"ok": False, "error": f"unknown op {op!r}"}

    async def _limited_quiesce(self, tenant_id: str, force: bool, limit: float) -> Dict[str, Any]:
        """A quiesce answered within ``limit`` seconds, or let go: an answer the asker no longer waits for holds nobody."""
        await self._stop_quiesce(tenant_id)
        task = asyncio.ensure_future(self.quiesce(tenant_id, force=force))
        self._quiesces[tenant_id] = task
        try:
            done, _ = await asyncio.wait({task}, timeout=limit)
            if task in done and not task.cancelled():
                return task.result()
            if task in done:
                return {"ok": False, "error": "quiesce let go: the hibernate was called off"}
            await self._stop_quiesce(tenant_id)
            logger.error("valkey_gateway_quiesce_too_late", tenant_id=tenant_id, limit_s=round(limit, 2))
            return {"ok": False, "error": f"quiesce did not finish within {limit:.1f} s; let go"}
        except asyncio.CancelledError:
            task.cancel()  # nobody waits for the answer: the quiesce lets go
            raise
        finally:
            if self._quiesces.get(tenant_id) is task:
                del self._quiesces[tenant_id]

    async def _stop_quiesce(self, tenant_id: str) -> None:
        """Cancel ``tenant_id``'s quiesce under way, if any, and wait for it to let go."""
        task = self._quiesces.pop(tenant_id, None)
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.wait({task})

    async def serve_control(self, path: str) -> None:
        """Listen for the host agent on ``path`` (owner-only)."""
        await self._control.serve(path)

    async def close(self) -> None:
        await self._control.close()
        if self._platform is not None:
            self._platform[1].close()
            self._platform = None


async def wait_server_closed(server: asyncio.AbstractServer, name: str) -> None:
    """Wait for a closed listener's connections to finish closing, for at most ``SERVER_CLOSE_WAIT_S``.

    ``Server.wait_closed`` returns only once every connection the listener
    accepted has closed, so the caller closes its connections first. The
    ones still open at the limit are dropped and logged.
    """
    try:
        await asyncio.wait_for(server.wait_closed(), SERVER_CLOSE_WAIT_S)
    except asyncio.TimeoutError:
        server.abort_clients()
        logger.warning("valkey_gateway_close_timeout", listener=name, waited_s=SERVER_CLOSE_WAIT_S)


def _limit(request: Dict[str, Any]) -> float:
    """How long a control request may take here: what the parent has left of the agent's wait, else the whole."""
    try:
        limit = float(request.get("limit") or CONTROL_LIMIT_SECONDS)
    except (TypeError, ValueError):
        limit = CONTROL_LIMIT_SECONDS
    return max(0.05, min(limit, CONTROL_LIMIT_SECONDS))


def _counts(**counts: int) -> Dict[str, int]:
    """The counts that are not zero: a quiesce's answer names only what happened."""
    return {name: count for name, count in counts.items() if count}


def _drop(index: Dict[str, List[Any]], tenant_id: str, session: Any) -> None:
    """Take ``session`` out of ``tenant_id``'s list in ``index``; the list goes when it empties."""
    sessions = index.get(tenant_id)
    if sessions and session in sessions:
        sessions.remove(session)
        if not sessions:
            del index[tenant_id]


def _holder_text(holder: Dict[str, Any]) -> str:
    """One holder in a busy answer: ``fleet:acme (fleet) holds reply; last BLPOP acme:x``."""
    text = f"{holder['seat_id']} ({holder['source']}) holds {'+'.join(holder['holds'])}"
    return f"{text}; last {holder['last']}" if holder.get("last") else text


__all__ = ["ACTIVITY_PREFIX", "CONTROL_LIMIT_SECONDS", "ControlSocket", "SERVER_CLOSE_WAIT_S", "TenantFront", "TenantMoved", "WAKES_KEY", "activity_key", "wait_server_closed"]
