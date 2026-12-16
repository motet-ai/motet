"""
Motet - Valkey gateway: several gateway processes on one host

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-03

Description:
    One gateway process serves a host on one core. With
    ``MOTET_VALKEY_GATEWAY_PROCESSES`` of 2 or more the gateway is a parent
    and that many gateway processes, numbered from 0, in one container:

    - **the parent** (``Parent``) owns the listen sockets and the control
      socket and serves no command. For each connection it accepts it
      reads until one whole command has arrived, finds the first login
      among the whole commands it holds (``first_login``), names that
      login's tenant (a ``fleet:<T>`` login's from its name, a lease's or a
      claim's from the gateway's own authenticator) and passes the
      connection's descriptor and the bytes it read to the process the
      tenant is placed on. The parent never writes to a client;
    - **placement by load.** The parent keeps which process each tenant is
      on (``placements``). A tenant with none is placed, at its first
      connection, on the process with the least load: the processor time
      it used in the last seconds (each process reports it every
      ``LOAD_SECONDS``) plus ``FRESH_WEIGHT`` for each tenant woken on it
      in the last ``FRESH_SECONDS``, counted in tenths of a core, then the
      fewest busy tenants, then the fewest tenants placed, then the lowest
      number. A tenant is busy when its round trips through the gateway
      average ``BUSY_ROUND_TRIPS`` a second over about ``RECENT_SECONDS``
      (each process reports each tenant's round trips with its load), or
      when it was placed in the last ``FRESH_SECONDS``. A connection with no
      tenant (no login first, a login with none, one that fails) goes to
      the least loaded process and places nothing. A tenant stays where
      it is placed while it has a connection there or a quiesce there
      that no ``asleep``, ``resume`` or ``awake`` has ended; when its
      process says it has neither (``idle``), the parent forgets it and
      tells the process (``drop``), unless a connection for it was handed
      since;
    - **a move at the wake.** A waking connection that finds its tenant's
      Valkey asleep asks the parent before the wake (``waking``). When the
      tenant's process used ``MOVE_MARGIN`` of a core more processor time
      than the least loaded (measured: a wake's ``FRESH_WEIGHT`` never
      moves a tenant) and the tenant was placed or last moved at least
      ``SETTLED_SECONDS`` ago, the parent moves the tenant there: the old
      process closes every session of it (none holds a link while the
      Valkey sleeps) and says so (``released``), and only then does the
      parent hand a connection of the tenant to the new one. Connections
      for a tenant being moved wait at the parent. A client whose command
      the move closed sends it again once (redis-py's one retry) and finds
      the tenant settled where it went, so it is not closed again. Nothing
      else moves a tenant;
    - **a gateway process** (``ChildServer``) is a ``Gateway`` that listens
      on nothing: it serves the connections handed to it
      (``Gateway.adopt``), replaying the bytes the parent read, so it
      authenticates the login itself, and it answers the control
      operations the parent passes on. It serves the tenants the parent
      placed on it (``Gateway.owned``, from each handed connection and each
      ``own``) and refuses a login and a control operation for any other;
    - **control operations** arrive on the one control socket, at the
      parent, which passes each to the tenant's process and returns its
      answer. A quiesce for a tenant with no placement places it first, so
      the connections that arrive during it are held there; ``asleep``,
      ``resume`` and ``awake`` for a tenant with no placement are ``ok``
      at once (no process holds anything of it). A process that is not
      running, or does not answer, is answered for with not ``ok``: a
      quiesce nobody performed never lets a tenant's Valkey sleep.

    The parent and a process talk over a Unix socket pair (``Channel``):
    length-prefixed JSON frames, a handed connection's descriptor riding
    with its frame (``SCM_RIGHTS``).

Dependencies:
    - asyncio / socket (stdlib): the accept loops, the channel and the child processes
    - motet.core.valkey_gateway.server: the gateway a process runs
    - motet.core.valkey_gateway.front: the control socket
    - motet.core.valkey_gateway.auth: the tenant a fleet login names

Usage:
    python -m motet.core.valkey_gateway        # with MOTET_VALKEY_GATEWAY_PROCESSES=4: the parent

    decided, credentials = first_login(b"*3\\r\\n$4\\r\\nAUTH\\r\\n$10\\r\\nfleet:acme\\r\\n$2\\r\\npw\\r\\n")
    # (True, ("fleet:acme", "pw"))

Notes:
    - The parent listens once every process has loaded its command table.
    - A process that exits is started again after ``RESPAWN_SECONDS``; its
      connections closed with it. Its tenants are placed again at their
      next connection, on a running process, except a tenant with a
      quiesce in progress there: its connections wait at the parent up to
      ``PLACE_WAIT_SECONDS``, and when the process serves again the parent
      quiesces the tenant there again before handing it anything.
    - A control operation takes at most ``CONTROL_LIMIT_SECONDS`` at the
      parent, a move's settling and a placement included; the process gets
      what is left less ``ANSWER_MARGIN_SECONDS`` as its quiesce's
      ``limit``. A quiesce the agent hung up on, or that the process did not
      answer in time, is called off there with a ``resume``.
    - A process exits when its channel closes (the parent is gone), so no
      process serves a client while nobody listens on the control socket.
    - Each process binds ``process`` into its log lines; the parent's
      carry ``process="parent"``. The parent logs each placement
      (``valkey_gateway_tenant_placed``), each move
      (``valkey_gateway_tenant_moved``) and, every summary interval, each
      process's load and tenants (``valkey_gateway_placement``).
"""

from __future__ import annotations

import asyncio
import base64
import collections
import json
import math
import os
import signal
import socket
import struct
import sys
import time
from dataclasses import replace
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional, Protocol, Set, Tuple

import structlog

from . import resp
from .auth import fleet_tenant
from .front import CONTROL_LIMIT_SECONDS, ControlSocket
from .server import Gateway, GatewayConfig, _credentials

logger = structlog.get_logger(__name__)

# The argument that makes ``python -m motet.core.valkey_gateway`` one gateway process of several.
CHILD_FLAG = "--process"
# How much of a connection the parent reads for a whole first command before it stops looking: a login is short.
PEEK_LIMIT = 65536
# How long a new connection waits at the parent for its process to be running.
PLACE_WAIT_SECONDS = 15.0
# How long the parent waits for a process's answer to a question of its own (a move's release, a quiesce
# restored at a process start). An agent's control request has ``CONTROL_LIMIT_SECONDS`` in all, waits included.
CONTROL_SECONDS = 12.0
# What a process is left short of the parent's deadline, so its answer (or its letting go) reaches the parent first.
ANSWER_MARGIN_SECONDS = 0.5
# How long every process has to load its command table before the parent gives up its start.
START_SECONDS = 120.0
RESPAWN_SECONDS = 1.0
# How often a process reports the processor time it used (its load).
LOAD_SECONDS = 1.0
# A tenant woken on a process counts as this much of a core there for this long, before its load shows.
FRESH_WEIGHT = 0.4
FRESH_SECONDS = 10.0
# A tenant whose round trips through its process average this many a second, over about ``RECENT_SECONDS``, is busy.
BUSY_ROUND_TRIPS = 25.0
RECENT_SECONDS = 120.0
# How much busier, in a core of measured processor time, a sleeping tenant's process must be than the least loaded
# for it to move at its wake. A wake's ``FRESH_WEIGHT`` is a guess and never moves a tenant.
MOVE_MARGIN = 0.3
# A tenant placed or moved in the last this many seconds stays where it is at its wake: the connection its move
# closed comes back within it, and is not closed a second time.
SETTLED_SECONDS = 10.0
# How long a waking connection waits for the parent's answer before it wakes the tenant where it is.
WAKING_SECONDS = 1.0
STOP_SECONDS = 3.0
BACKLOG = 128
MAX_FRAME = 1 << 20
MAX_FDS = 512
_HEADER = struct.Struct("!I")


def first_login(data: bytes) -> Tuple[bool, Optional[Tuple[str, str]]]:
    """Whether ``data`` says where its connection goes, and the first login in it as ``(user, password)``.

    Decided once one whole command has arrived (the first login among the
    whole commands held, or none), when the bytes are not a command, and
    when ``PEEK_LIMIT`` bytes hold no whole command.
    """
    parser = resp.command_parser()
    parser.feed(data)
    seen = False
    try:
        for args in parser.commands():
            seen = True
            if args[0].lower() in (b"auth", b"hello"):
                credentials = _credentials(args)
                if isinstance(credentials, tuple):
                    return True, credentials
    except resp.ProtocolError:
        return True, None
    return seen or len(data) >= PEEK_LIMIT, None


class Channel:
    """One end of the socket between the parent and a gateway process: JSON frames, some with a descriptor."""

    def __init__(self, sock: socket.socket, on_frame: Callable[[Dict[str, Any], Optional[int]], None],
                 on_closed: Callable[[], None]) -> None:
        sock.setblocking(False)
        self.sock = sock
        self._on_frame, self._on_closed = on_frame, on_closed
        self._buf = bytearray()
        # Descriptors received and not yet claimed by their frame, in arrival order (one for each such frame).
        self._fds: Deque[int] = collections.deque()
        self._lock = asyncio.Lock()
        self.closed = False

    def start(self) -> None:
        asyncio.get_running_loop().add_reader(self.sock.fileno(), self._readable)

    def _readable(self) -> None:
        try:
            data, fds, flags, _addr = socket.recv_fds(self.sock, 65536, MAX_FDS)
        except (BlockingIOError, InterruptedError):
            return
        except OSError as exc:
            logger.error("valkey_gateway_channel_failed", error=str(exc))
            self.close()
            return
        self._fds.extend(fds)
        if flags & socket.MSG_CTRUNC:
            logger.error("valkey_gateway_channel_descriptors_lost")
            self.close()
            return
        if not data:
            self.close()
            return
        self._buf += data
        while not self.closed and len(self._buf) >= _HEADER.size:
            (size,) = _HEADER.unpack_from(self._buf)
            if size > MAX_FRAME:
                logger.error("valkey_gateway_channel_frame_too_large", size=size)
                self.close()
                return
            if len(self._buf) < _HEADER.size + size:
                return
            payload = bytes(self._buf[_HEADER.size:_HEADER.size + size])
            del self._buf[:_HEADER.size + size]
            try:
                frame = json.loads(payload)
            except ValueError:
                frame = None
            if not isinstance(frame, dict) or (frame.get("fd") and not self._fds):
                logger.error("valkey_gateway_channel_bad_frame")
                self.close()
                return
            self._on_frame(frame, self._fds.popleft() if frame.get("fd") else None)

    async def send(self, frame: Dict[str, Any], fd: Optional[int] = None) -> None:
        """Send one frame, with ``fd`` when given; raises ``OSError`` when the other end is gone."""
        payload = json.dumps({**frame, **({"fd": True} if fd is not None else {})}).encode()
        data = _HEADER.pack(len(payload)) + payload
        loop = asyncio.get_running_loop()
        async with self._lock:
            if self.closed:
                raise ConnectionError("the gateway's process channel is closed")
            if fd is None:
                await loop.sock_sendall(self.sock, data)
                return
            while True:
                try:
                    # The descriptor rides with the frame's first byte.
                    sent = socket.send_fds(self.sock, [data], [fd])
                    break
                except (BlockingIOError, InterruptedError):
                    await _writable(loop, self.sock)
            if sent < len(data):
                await loop.sock_sendall(self.sock, data[sent:])

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            asyncio.get_running_loop().remove_reader(self.sock.fileno())
        except (RuntimeError, ValueError, OSError) as exc:
            logger.debug("valkey_gateway_channel_reader_gone", error=str(exc))
        for fd in self._fds:
            os.close(fd)
        self._fds.clear()
        self.sock.close()
        self._on_closed()


async def _writable(loop: asyncio.AbstractEventLoop, sock: socket.socket) -> None:
    """Wait until ``sock`` takes more bytes."""
    future: "asyncio.Future[None]" = loop.create_future()
    fd = sock.fileno()
    loop.add_writer(fd, lambda: future.done() or future.set_result(None))
    try:
        await future
    finally:
        loop.remove_writer(fd)


class Spawned(Protocol):
    """A started gateway process: the parent's end of its channel, and its life."""

    sock: socket.socket

    async def wait(self) -> int: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...


class _Subprocess:
    def __init__(self, sock: socket.socket, process: asyncio.subprocess.Process) -> None:
        self.sock, self.process = sock, process

    async def wait(self) -> int:
        return await self.process.wait()

    def terminate(self) -> None:
        if self.process.returncode is None:
            self.process.terminate()

    def kill(self) -> None:
        if self.process.returncode is None:
            self.process.kill()


async def spawn_process(index: int) -> Spawned:
    """Start gateway process ``index`` as a child of this one, with its end of a new channel."""
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "motet.core.valkey_gateway", CHILD_FLAG, str(index), str(theirs.fileno()),
            pass_fds=[theirs.fileno()])
    except BaseException:
        ours.close()
        raise
    finally:
        theirs.close()
    return _Subprocess(ours, process)


class ProcessLink:
    """The parent's side of one gateway process: keeps it running, hands it connections, asks it control operations."""

    def __init__(self, index: int, spawn: Callable[[int], Awaitable[Spawned]],
                 parent: Optional["Parent"] = None) -> None:
        self.index = index
        self._spawn = spawn
        self._parent = parent
        self._spawned: Optional[Spawned] = None
        self.channel: Optional[Channel] = None
        # Set while the process has said it serves (and the parent has quiesced again what it must).
        self.ready = asyncio.Event()
        self._answers: Dict[int, "asyncio.Future[Dict[str, Any]]"] = {}
        self._asked = 0
        self._stopping = False
        # The processor time it reported, as a share of a core (smoothed), and when tenants were woken on it.
        self.cpu = 0.0
        self.woken: Deque[float] = collections.deque()
        self._starting: Optional["asyncio.Task[None]"] = None

    def _not_ok(self, what: str) -> Dict[str, Any]:
        return {"ok": False, "error": f"gateway process {self.index} {what}", "process": self.index}

    async def run(self) -> None:
        """Start the process, and start it again whenever it exits, until ``stop``."""
        while not self._stopping:
            try:
                spawned = await self._spawn(self.index)
            except OSError as exc:
                logger.error("valkey_gateway_process_start_failed", process=self.index, error=str(exc))
                await asyncio.sleep(RESPAWN_SECONDS)
                continue
            self._spawned = spawned
            self.channel = Channel(spawned.sock, self._frame, spawned.kill)
            self.channel.start()
            code = await spawned.wait()
            self._down()
            if self._stopping:
                return
            logger.error("valkey_gateway_process_exited", process=self.index, code=code)
            await asyncio.sleep(RESPAWN_SECONDS)

    def _down(self) -> None:
        """The process is gone: nothing is handed to it, and what it was asked is answered not ok."""
        self.ready.clear()
        if self._starting is not None:
            self._starting.cancel()
            self._starting = None
        if self.channel is not None:
            self.channel.close()
            self.channel = None
        for future in self._answers.values():
            if not future.done():
                future.set_result(self._not_ok("exited before it answered"))
        self.cpu = 0.0
        self.woken.clear()
        if self._parent is not None:
            self._parent.process_down(self)

    def _frame(self, frame: Dict[str, Any], fd: Optional[int]) -> None:
        if fd is not None:
            os.close(fd)  # a process hands the parent nothing
        kind = frame.get("t")
        if kind == "ready":
            self._starting = asyncio.create_task(self._serving())
        elif kind == "answer":
            future = self._answers.get(int(frame.get("id") or 0))
            answer = frame.get("answer")
            if future is not None and not future.done():
                future.set_result(answer if isinstance(answer, dict) and "ok" in answer
                                  else self._not_ok("answered nothing the parent can read"))
        elif kind == "load":
            try:
                share = max(0.0, float(frame.get("cpu") or 0.0))
            except (TypeError, ValueError):
                share = 0.0
            self.cpu = (self.cpu + share) / 2
            if self._parent is not None:
                self._parent.note_round_trips(frame.get("trips"))
        elif self._parent is not None:
            self._parent.process_frame(self, frame)
        else:
            logger.warning("valkey_gateway_channel_unknown_frame", kind=kind, process=self.index)

    async def _serving(self) -> None:
        """The process serves: quiesce again what was quiescing on it before it exited, then hand it connections."""
        if self._parent is not None:
            await self._parent.process_ready(self)
        self.ready.set()
        self._starting = None
        logger.info("valkey_gateway_process_ready", process=self.index)

    async def send(self, frame: Dict[str, Any]) -> bool:
        """Send one frame to the process; False when it is not running."""
        channel = self.channel
        if channel is None:
            return False
        try:
            await channel.send(frame)
        except OSError as exc:
            logger.warning("valkey_gateway_frame_lost", process=self.index, kind=frame.get("t"), error=str(exc))
            return False
        return True

    async def hand(self, sock: socket.socket, data: bytes, tenant_id: str = "", seq: int = 0) -> bool:
        """Pass ``sock`` and what was read of it to the process; False when it is not running.

        ``tenant_id`` is placed on the process with it (message ``seq``).
        """
        try:
            await asyncio.wait_for(self.ready.wait(), PLACE_WAIT_SECONDS)
        except asyncio.TimeoutError:
            return False
        channel = self.channel
        if channel is None:
            return False
        try:
            await channel.send({"t": "conn", "data": base64.b64encode(data).decode(), "tenant": tenant_id,
                                "seq": seq}, fd=sock.fileno())
        except OSError as exc:
            logger.warning("valkey_gateway_hand_failed", process=self.index, error=str(exc))
            return False
        return True

    async def control(self, request: Dict[str, Any], timeout: float = CONTROL_SECONDS) -> Dict[str, Any]:
        """The process's answer to a control operation; not ``ok`` when it is not running or does not answer."""
        if not self.ready.is_set() or self.channel is None:
            return self._not_ok("is not running")
        return await self.ask(request, timeout)

    async def ask(self, request: Dict[str, Any], timeout: float = CONTROL_SECONDS) -> Dict[str, Any]:
        """A control operation's answer from the process, whether or not it has been let serve yet.

        One it does not give within ``timeout`` is not ``ok`` and says ``unanswered``.
        """
        channel = self.channel
        if channel is None:
            return self._not_ok("is not running")
        self._asked += 1
        asked = self._asked
        future: "asyncio.Future[Dict[str, Any]]" = asyncio.get_running_loop().create_future()
        self._answers[asked] = future
        try:
            await channel.send({"t": "control", "id": asked, "request": request})
            return await asyncio.wait_for(future, max(timeout, 0.0))
        except asyncio.TimeoutError:
            return {**self._not_ok(f"did not answer within {timeout:.1f} s"), "unanswered": True}
        except OSError as exc:
            return self._not_ok(f"could not be asked: {exc}")
        finally:
            self._answers.pop(asked, None)

    def load(self, now: float) -> float:
        """The process's load: its processor time, and ``FRESH_WEIGHT`` for each tenant woken on it lately."""
        while self.woken and now - self.woken[0] > FRESH_SECONDS:
            self.woken.popleft()
        return self.cpu + FRESH_WEIGHT * len(self.woken)

    async def stop(self) -> None:
        self._stopping = True
        spawned = self._spawned
        if spawned is None:
            return
        spawned.terminate()
        try:
            await asyncio.wait_for(spawned.wait(), STOP_SECONDS)
        except asyncio.TimeoutError:
            spawned.kill()


class Parent:
    """Accepts a host's gateway connections and places each tenant on a gateway process by load."""

    def __init__(self, config: GatewayConfig, *,
                 spawn: Callable[[int], Awaitable[Spawned]] = spawn_process) -> None:
        self.config = config
        # Never serves: its authenticator names a login's tenant exactly as a process's will.
        self.gateway = Gateway(config)
        self.links = [ProcessLink(index, spawn, self) for index in range(config.processes)]
        self.control = ControlSocket(self.control_request)
        self._listeners: List[socket.socket] = []
        self._runs: List["asyncio.Task[None]"] = []
        self._accepts: List["asyncio.Task[None]"] = []
        self._placing: Set["asyncio.Task[None]"] = set()
        # tenant -> the process it is placed on.
        self.placements: Dict[str, int] = {}
        # tenant -> when it was placed where it is: a tenant placed lately counts as busy before its traffic shows.
        self.placed_at: Dict[str, float] = {}
        # tenant -> its round trips a second over about ``RECENT_SECONDS``, and when that was last brought up to date.
        self.activity: Dict[str, Tuple[float, float]] = {}
        # tenant -> the number of the last message that placed it (a handed connection or ``own``).
        self.placed_by: Dict[str, int] = {}
        self._seq = 0
        # tenant -> connections being handed to its process now: it is neither forgotten nor moved meanwhile.
        self._handing: Dict[str, int] = {}
        # Tenants with a quiesce asked and not yet ended (``asleep``, ``resume``, ``awake``): kept where they are.
        self.quiesced: Set[str] = set()
        # tenant -> its move under way: the process it goes to, and what its connections wait on.
        self._moving: Dict[str, Tuple[int, "asyncio.Future[None]"]] = {}
        self._tasks: Set["asyncio.Task[Any]"] = set()

    @property
    def port(self) -> int:
        return int(self._listeners[0].getsockname()[1])

    async def start(self) -> None:
        """Start every process, wait until each serves, then listen."""
        self._runs = [asyncio.create_task(link.run()) for link in self.links]
        try:
            await asyncio.wait_for(asyncio.gather(*(link.ready.wait() for link in self.links)), START_SECONDS)
        except asyncio.TimeoutError:
            missing = [link.index for link in self.links if not link.ready.is_set()]
            raise RuntimeError(f"gateway processes {missing} did not start within {START_SECONDS:.0f} s") from None
        self._listen(self.config.listen_host, self.config.listen_port)
        logger.info("valkey_gateway_listening", host=self.config.listen_host, port=self.port,
                    mode=self.config.mode, processes=self.config.processes)
        if self.config.control_socket:
            await self.control.serve(self.config.control_socket)
        if self.config.fleet_listen_host:
            self._listen(self.config.fleet_listen_host, self.config.fleet_listen_port)
            logger.info("valkey_gateway_fleet_listening", host=self.config.fleet_listen_host,
                        port=self.config.fleet_listen_port)
        self._spawn_task(self._summaries())

    def _spawn_task(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _listen(self, host: str, port: int) -> None:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        listener = socket.create_server((host, port), family=family, backlog=BACKLOG)
        listener.setblocking(False)
        self._listeners.append(listener)
        self._accepts.append(asyncio.create_task(self._accept(listener)))

    async def _accept(self, listener: socket.socket) -> None:
        loop = asyncio.get_running_loop()
        while True:
            try:
                conn, _address = await loop.sock_accept(listener)
            except OSError as exc:
                logger.error("valkey_gateway_accept_failed", error=str(exc))
                await asyncio.sleep(0.1)
                continue
            conn.setblocking(False)
            task = asyncio.create_task(self._place(conn))
            self._placing.add(task)
            task.add_done_callback(self._placing.discard)

    # --- placement ---

    def note_round_trips(self, trips: Any) -> None:
        """A process's report of the round trips each of its tenants made since its last one."""
        if not isinstance(trips, dict):
            return
        now = time.monotonic()
        for tenant_id, count in trips.items():
            try:
                made = max(0.0, float(count))
            except (TypeError, ValueError):
                continue
            rate = self._rate(str(tenant_id), now)
            self.activity[str(tenant_id)] = (rate + made / RECENT_SECONDS, now)

    def _rate(self, tenant_id: str, now: float) -> float:
        """``tenant_id``'s round trips a second, decayed to ``now``."""
        rate, at = self.activity.get(tenant_id, (0.0, now))
        return rate * math.exp(-max(0.0, now - at) / RECENT_SECONDS)

    def _busy(self, tenant_id: str, now: float) -> bool:
        """Whether ``tenant_id`` is busy: its recent round trips, or placed too lately for them to show."""
        return (now - self.placed_at.get(tenant_id, -1e9) < FRESH_SECONDS
                or self._rate(tenant_id, now) >= BUSY_ROUND_TRIPS)

    def _rank(self, link: ProcessLink, now: float) -> Tuple[float, int, int, int]:
        """How a process compares for a new tenant: its load in tenths of a core, its busy tenants, its tenants, its number."""
        mine = [tenant_id for tenant_id, index in self.placements.items() if index == link.index]
        busy = sum(1 for tenant_id in mine if self._busy(tenant_id, now))
        return round(link.load(now), 1), busy, len(mine), link.index

    def _unplace(self, tenant_id: str) -> None:
        """Forget where ``tenant_id`` is placed (its recent traffic stays, for its next placement's neighbours)."""
        self.placements.pop(tenant_id, None)
        self.placed_at.pop(tenant_id, None)

    def _least_loaded(self) -> Optional[ProcessLink]:
        now = time.monotonic()
        running = [link for link in self.links if link.ready.is_set()]
        return min(running, key=lambda link: self._rank(link, now)) if running else None

    async def _pick(self, wait: float = PLACE_WAIT_SECONDS) -> Optional[ProcessLink]:
        """The least loaded process that serves, waiting up to ``wait`` seconds for one."""
        deadline = asyncio.get_running_loop().time() + wait
        while True:
            link = self._least_loaded()
            if link is not None:
                return link
            if asyncio.get_running_loop().time() >= deadline:
                return None
            await asyncio.sleep(0.05)

    def _next_seq(self, tenant_id: str) -> int:
        self._seq += 1
        self.placed_by[tenant_id] = self._seq
        return self._seq

    async def _settled(self, tenant_id: str, wait: float = PLACE_WAIT_SECONDS) -> None:
        """Wait while ``tenant_id`` moves between processes (up to ``wait`` seconds)."""
        moving = self._moving.get(tenant_id)
        if moving is not None:
            try:
                await asyncio.wait_for(asyncio.shield(moving[1]), max(wait, 0.0))
            except asyncio.TimeoutError:
                logger.error("valkey_gateway_move_stuck", tenant_id=tenant_id, to=moving[0])

    async def place(self, tenant_id: str, why: str = "connection",
                    wait: float = PLACE_WAIT_SECONDS) -> Optional[ProcessLink]:
        """The process ``tenant_id``'s next connection goes to, placing it there when it has none.

        A connection with no tenant goes to the least loaded process and places nothing. ``wait``
        bounds the waits for a move to settle and for a process to serve, together.
        """
        if not tenant_id:
            return await self._pick(wait)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        await self._settled(tenant_id, wait)
        index = self.placements.get(tenant_id)
        if index is not None:
            if self.links[index].ready.is_set() or tenant_id in self.quiesced:
                return self.links[index]
            # Its process does not serve (it exited) and nothing holds the tenant there: placed anew.
            self._unplace(tenant_id)
            self.placed_by.pop(tenant_id, None)
        link = await self._pick(deadline - loop.time())
        if link is None:
            return None
        if tenant_id in self.placements:  # placed while this waited for a process
            return self.links[self.placements[tenant_id]]
        now = time.monotonic()
        self.placements[tenant_id] = link.index
        self.placed_at[tenant_id] = now
        logger.info("valkey_gateway_tenant_placed", tenant_id=tenant_id, process=link.index, why=why,
                    load=round(link.load(now), 2))
        return link

    async def _place(self, conn: socket.socket) -> None:
        """Read ``conn`` up to its first whole command and hand it to its tenant's process."""
        loop = asyncio.get_running_loop()
        data = bytearray()
        try:
            while True:
                chunk = await loop.sock_recv(conn, 65536)
                if not chunk:
                    return  # the client left before it sent a command
                data += chunk
                decided, credentials = first_login(bytes(data))
                if decided:
                    break
            tenant_id = await self.login_tenant(credentials)
            link = await self.place(tenant_id)
            if link is None:
                logger.warning("valkey_gateway_connection_not_placed", process=None, tenant_id=tenant_id or None)
                return
            self._handing[tenant_id] = self._handing.get(tenant_id, 0) + 1
            try:
                seq = self._next_seq(tenant_id) if tenant_id else 0
                if not await link.hand(conn, bytes(data), tenant_id, seq):
                    # Closed below: the client connects again.
                    logger.warning("valkey_gateway_connection_not_placed", process=link.index,
                                   tenant_id=tenant_id or None)
            finally:
                self._handing[tenant_id] -= 1
                if not self._handing[tenant_id]:
                    del self._handing[tenant_id]
        except OSError as exc:
            logger.warning("valkey_gateway_place_failed", error=str(exc))
        finally:
            conn.close()  # the parent's copy: the process that took the connection holds its own

    async def login_tenant(self, credentials: Optional[Tuple[str, str]]) -> str:
        """The tenant a login's connection is placed by; "" for no login, a login with none and one that fails.

        A fleet login's is the one it names (its process checks the
        password); a lease's or a claim's is what the authenticator says
        now, which the process asks again when it serves the login.
        """
        if credentials is None:
            return ""
        user, password = credentials
        named = fleet_tenant(user)
        if named is not None:
            return named
        loop = asyncio.get_running_loop()
        ident = await loop.run_in_executor(None, self.gateway.auth.authenticate, user, password)
        return ident.tenant_id if ident is not None else ""

    def _held(self, tenant_id: str) -> bool:
        """Whether ``tenant_id`` must stay where it is: a quiesce, a move or a connection being handed."""
        return tenant_id in self.quiesced or tenant_id in self._moving or bool(self._handing.get(tenant_id))

    def process_frame(self, link: ProcessLink, frame: Dict[str, Any]) -> None:
        """A frame a gateway process sent of its own: ``idle``, ``waking`` or ``released``."""
        kind, tenant_id = frame.get("t"), str(frame.get("tenant") or "")
        if kind == "idle":
            self._idle(link, tenant_id, int(frame.get("seq") or 0))
        elif kind == "waking":
            self._waking(link, tenant_id, int(frame.get("id") or 0))
        elif kind == "released":
            self._released(link, tenant_id, bool(frame.get("ok")))
        else:
            logger.warning("valkey_gateway_channel_unknown_frame", kind=kind, process=link.index)

    def _idle(self, link: ProcessLink, tenant_id: str, seq: int) -> None:
        """``tenant_id`` holds nothing on ``link``'s process: forget its placement, unless one was handed since."""
        if (self.placements.get(tenant_id) != link.index or self.placed_by.get(tenant_id) != seq
                or self._held(tenant_id)):
            return
        self._unplace(tenant_id)
        self.placed_by.pop(tenant_id, None)
        self._spawn_task(link.send({"t": "drop", "tenant": tenant_id, "seq": seq}))

    def _waking(self, link: ProcessLink, tenant_id: str, asked: int) -> None:
        """``tenant_id``'s sleeping Valkey is about to be woken on ``link``'s process: keep it there, or move it."""
        now = time.monotonic()
        target = self._least_loaded()
        move = (target is not None and target is not link and self.placements.get(tenant_id) == link.index
                and not self._held(tenant_id) and now - self.placed_at.get(tenant_id, -1e9) >= SETTLED_SECONDS
                and link.cpu - target.cpu >= MOVE_MARGIN and link.load(now) - target.load(now) >= MOVE_MARGIN)
        if move and target is not None:
            loop = asyncio.get_running_loop()
            self._moving[tenant_id] = (target.index, loop.create_future())
            self._spawn_task(self._move_deadline(tenant_id, link))
            logger.info("valkey_gateway_tenant_moving", tenant_id=tenant_id, process=link.index, to=target.index,
                        load=round(link.load(now), 2), to_load=round(target.load(now), 2),
                        cpu=round(link.cpu, 2), to_cpu=round(target.cpu, 2))
        else:
            link.woken.append(now)
        self._spawn_task(link.send({"t": "placed", "id": asked, "move": move}))

    def _released(self, link: ProcessLink, tenant_id: str, ok: bool) -> None:
        """``link``'s process answered a move of ``tenant_id``: it let the tenant go (``ok``) or kept it."""
        moving = self._moving.pop(tenant_id, None)
        if moving is None:
            return
        to, future = moving
        if ok and self.placements.get(tenant_id) == link.index:
            self.placements[tenant_id] = to
            self.placed_at[tenant_id] = time.monotonic()
            self.links[to].woken.append(time.monotonic())
            # Its new process serves it from now, before any connection of it arrives (a quiesce may come first).
            self._spawn_task(self.links[to].send({"t": "own", "tenant": tenant_id, "seq": self._next_seq(tenant_id)}))
            logger.info("valkey_gateway_tenant_moved", tenant_id=tenant_id, process=link.index, to=to)
        elif not ok:
            link.woken.append(time.monotonic())
            logger.info("valkey_gateway_tenant_move_refused", tenant_id=tenant_id, process=link.index, to=to)
        if not future.done():
            future.set_result(None)

    async def _move_deadline(self, tenant_id: str, link: ProcessLink) -> None:
        """A move the old process never answers ends after ``CONTROL_SECONDS``: the tenant stays where it was."""
        await asyncio.sleep(CONTROL_SECONDS)
        moving = self._moving.get(tenant_id)
        if moving is not None:
            logger.error("valkey_gateway_move_unanswered", tenant_id=tenant_id, process=link.index, to=moving[0])
            self._released(link, tenant_id, False)

    def process_down(self, link: ProcessLink) -> None:
        """``link``'s process exited: its tenants are placed again at their next connection, but a quiesced one."""
        gone = [tenant for tenant, index in self.placements.items()
                if index == link.index and tenant not in self.quiesced]
        for tenant in gone:
            self._unplace(tenant)
            self.placed_by.pop(tenant, None)
        for tenant, (to, future) in list(self._moving.items()):
            if self.placements.get(tenant, link.index) == link.index or to == link.index:
                del self._moving[tenant]
                if not future.done():
                    future.set_result(None)
        if gone:
            logger.warning("valkey_gateway_tenants_unplaced", process=link.index, tenants=len(gone))

    async def process_ready(self, link: ProcessLink) -> None:
        """``link``'s process serves (again): quiesce there again each tenant still quiesced on it."""
        for tenant in sorted(t for t, index in self.placements.items() if index == link.index and t in self.quiesced):
            await link.send({"t": "own", "tenant": tenant, "seq": self._next_seq(tenant)})
            answer = await link.ask({"op": "quiesce", "tenant": tenant})
            logger.warning("valkey_gateway_quiesce_restored", tenant_id=tenant, process=link.index,
                           ok=bool(answer.get("ok")))

    async def control_request(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Pass a control operation to its tenant's process and return that process's answer.

        The whole of it, a move's settling and a placement included, takes at
        most ``CONTROL_LIMIT_SECONDS``, inside the host agent's own wait; the
        process is given what is left, less ``ANSWER_MARGIN_SECONDS``, and
        lets a quiesce go when that runs out. A quiesce nobody waits for any
        more (the agent hung up, so this is cancelled) or that its process
        did not answer is resumed there: nobody hibernates that Valkey.
        """
        tenant_id = str(request.get("tenant") or "")
        if not tenant_id:
            return {"ok": False, "error": "no tenant"}
        op = str(request.get("op") or "")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + CONTROL_LIMIT_SECONDS
        await self._settled(tenant_id, deadline - loop.time())
        if op in ("asleep", "resume", "awake"):
            # The quiesce is over by the agent's word, whatever the process answers.
            self.quiesced.discard(tenant_id)
            index = self.placements.get(tenant_id)
            if index is None:
                return {"ok": True, "processes": self.config.processes}  # no process holds anything of it
            return await self.links[index].control(request, deadline - loop.time())
        if op == "quiesce":
            return await self._quiesce(tenant_id, request, deadline)
        index = self.placements.get(tenant_id)
        if index is None:
            return {"ok": False, "error": f"unknown op {op!r}"}
        return await self.links[index].control(request, deadline - loop.time())

    async def _quiesce(self, tenant_id: str, request: Dict[str, Any], deadline: float) -> Dict[str, Any]:
        loop = asyncio.get_running_loop()
        self.quiesced.add(tenant_id)
        try:
            if tenant_id not in self.placements:
                link = await self.place(tenant_id, why="quiesce", wait=deadline - loop.time())
                if link is None:
                    self.quiesced.discard(tenant_id)
                    return {"ok": False, "error": "no gateway process is running"}
                await link.send({"t": "own", "tenant": tenant_id, "seq": self._next_seq(tenant_id)})
            limit = deadline - loop.time() - ANSWER_MARGIN_SECONDS
            if limit <= 0:
                self.quiesced.discard(tenant_id)
                logger.error("valkey_gateway_quiesce_no_time_left", tenant_id=tenant_id)
                return {"ok": False, "error": f"no time left to quiesce within {CONTROL_LIMIT_SECONDS:.0f} s"}
            answer = await self.links[self.placements[tenant_id]].control({**request, "limit": round(limit, 3)},
                                                                         deadline - loop.time())
        except asyncio.CancelledError:
            self.quiesced.discard(tenant_id)
            self._resume_process(tenant_id, "the asker hung up")
            raise
        if not answer.get("ok"):
            self.quiesced.discard(tenant_id)
            if answer.get("unanswered"):
                self._resume_process(tenant_id, "its process did not answer in time")
        return answer

    def _resume_process(self, tenant_id: str, why: str) -> None:
        """Tell ``tenant_id``'s process its quiesce is off (nobody hibernates the Valkey); its answer is not awaited."""
        index = self.placements.get(tenant_id)
        if index is None:
            return
        logger.warning("valkey_gateway_quiesce_called_off", tenant_id=tenant_id, process=index, why=why)
        self._spawn_task(self.links[index].ask({"op": "resume", "tenant": tenant_id}))

    async def _summaries(self) -> None:
        while True:
            await asyncio.sleep(self.config.summary_seconds)
            now = time.monotonic()
            # A tenant whose traffic has faded away is forgotten here, so the table does not grow.
            for tenant_id in [t for t in self.activity if self._rate(t, now) < 0.01]:
                del self.activity[tenant_id]
            counts = collections.Counter(self.placements.values())
            busy = collections.Counter(index for tenant_id, index in self.placements.items()
                                       if self._busy(tenant_id, now))
            logger.info("valkey_gateway_placement", processes=[
                {"process": link.index, "load": round(link.load(now), 2), "cpu": round(link.cpu, 2),
                 "woken": len(link.woken), "tenants": counts.get(link.index, 0), "busy": busy.get(link.index, 0),
                 "running": link.ready.is_set()}
                for link in self.links], quiesced=len(self.quiesced), moving=len(self._moving))

    async def close(self) -> None:
        """Stop listening and stop every process."""
        for task in [*self._accepts, *self._placing, *self._tasks]:
            task.cancel()
        for listener in self._listeners:
            listener.close()
        self._listeners = []
        await self.control.close()
        await asyncio.gather(*(link.stop() for link in self.links))
        for task in self._runs:
            task.cancel()


class ChildServer:
    """A gateway process's side of its channel: serves what the parent hands it and answers its control operations.

    It is also the gateway's ``Placement``: it tells the parent when a
    tenant has nothing left here, and asks it at a tenant's wake whether
    the tenant moves.
    """

    def __init__(self, gateway: Gateway, sock: socket.socket) -> None:
        self.gateway = gateway
        self.parent_gone = asyncio.Event()
        self.channel = Channel(sock, self._frame, self.parent_gone.set)
        self._answering: Set["asyncio.Task[Any]"] = set()
        # The parent's answers to ``waking``, by question, and the question asked for each tenant now.
        self._placed: Dict[int, "asyncio.Future[bool]"] = {}
        self._asking: Dict[str, "asyncio.Future[bool]"] = {}
        self._asked = 0
        gateway.placement = self

    async def start(self) -> None:
        """Take frames, tell the parent this process serves, and report its load from then on."""
        self.channel.start()
        await self.channel.send({"t": "ready"})
        self._spawn(self._report_load())

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._answering.add(task)
        task.add_done_callback(self._answering.discard)

    def close(self) -> None:
        """Stop reporting and answering, and close the channel."""
        for task in list(self._answering):
            task.cancel()
        self.channel.close()

    def _frame(self, frame: Dict[str, Any], fd: Optional[int]) -> None:
        kind = frame.get("t")
        tenant_id = str(frame.get("tenant") or "")
        if kind == "conn" and fd is not None:
            if tenant_id:
                self.gateway.own(tenant_id, int(frame.get("seq") or 0))
            self.gateway.adopt(socket.socket(fileno=fd), base64.b64decode(frame.get("data") or ""), tenant_id)
            return
        if fd is not None:
            os.close(fd)
        if kind == "control":
            self._spawn(self._control(frame))
        elif kind == "own":
            self.gateway.own(tenant_id, int(frame.get("seq") or 0))
        elif kind == "drop":
            closed = self.gateway.drop(tenant_id, int(frame.get("seq") or 0))
            if closed:
                # A connection with no tenant logged in to it after this process said it had none: it reconnects.
                logger.warning("valkey_gateway_dropped_tenant_had_sessions", tenant_id=tenant_id, closed=closed)
        elif kind == "placed":
            future = self._placed.pop(int(frame.get("id") or 0), None)
            if future is not None and not future.done():
                future.set_result(bool(frame.get("move")))
        else:
            logger.warning("valkey_gateway_channel_unknown_frame", kind=kind)

    async def _control(self, frame: Dict[str, Any]) -> None:
        request = frame.get("request")
        try:
            answer = await self.gateway.front._control_request(request if isinstance(request, dict) else {})
        except Exception as exc:
            logger.error("valkey_gateway_control_failed", error=str(exc), error_type=type(exc).__name__, exc_info=True)
            answer = {"ok": False, "error": f"gateway control failed: {exc}"}
        try:
            await self.channel.send({"t": "answer", "id": frame.get("id"), "answer": answer})
        except OSError as exc:
            logger.warning("valkey_gateway_control_answer_lost", error=str(exc))

    async def _send(self, frame: Dict[str, Any]) -> None:
        try:
            await self.channel.send(frame)
        except OSError as exc:
            logger.warning("valkey_gateway_frame_lost", kind=frame.get("t"), error=str(exc))

    async def _report_load(self) -> None:
        """Every ``LOAD_SECONDS``, the share of a core this process used and each tenant's round trips since the last report."""
        cpu, wall = time.process_time(), time.monotonic()
        while True:
            await asyncio.sleep(LOAD_SECONDS)
            now_cpu, now_wall = time.process_time(), time.monotonic()
            share = (now_cpu - cpu) / max(now_wall - wall, 1e-6)
            cpu, wall = now_cpu, now_wall
            trips = self.gateway.round_trips_by_tenant
            counted = dict(trips) if trips is not None else {}
            if trips is not None:
                trips.clear()
            await self._send({"t": "load", "cpu": round(share, 3), "trips": counted})

    # --- Placement ---

    def idle(self, tenant_id: str) -> None:
        owned = self.gateway.owned
        if owned is None or tenant_id not in owned:
            return
        self._spawn(self._send({"t": "idle", "tenant": tenant_id, "seq": owned[tenant_id]}))

    async def waking(self, tenant_id: str) -> bool:
        asking = self._asking.get(tenant_id)
        if asking is None:
            asking = asyncio.ensure_future(self._ask_waking(tenant_id))
            self._asking[tenant_id] = asking
            asking.add_done_callback(lambda _done: self._asking.pop(tenant_id, None))
        return await asyncio.shield(asking)

    async def _ask_waking(self, tenant_id: str) -> bool:
        """Ask the parent whether ``tenant_id`` moves at its wake; when it does, let it go and say so."""
        self._asked += 1
        asked = self._asked
        future: "asyncio.Future[bool]" = asyncio.get_running_loop().create_future()
        self._placed[asked] = future
        try:
            await self.channel.send({"t": "waking", "id": asked, "tenant": tenant_id})
            move = await asyncio.wait_for(future, WAKING_SECONDS)
        except (asyncio.TimeoutError, OSError) as exc:
            logger.warning("valkey_gateway_waking_unanswered", tenant_id=tenant_id, error=str(exc) or type(exc).__name__)
            return False
        finally:
            self._placed.pop(asked, None)
        if not move:
            return False
        gateway = self.gateway
        holding = [s for s in gateway.by_tenant.get(tenant_id, ()) if s.links]
        if holding or tenant_id in gateway.front.quiescing:
            # Something reached the Valkey meanwhile (it woke by another way): the tenant stays here.
            await self._send({"t": "released", "tenant": tenant_id, "ok": False})
            return False
        closed = gateway.drop(tenant_id)
        logger.info("valkey_gateway_tenant_released", tenant_id=tenant_id, closed=closed)
        await self._send({"t": "released", "tenant": tenant_id, "ok": True})
        return True


def _stop_event() -> asyncio.Event:
    """An event SIGTERM or SIGINT sets."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    return stop


async def _first(*waits: Awaitable[Any]) -> Set["asyncio.Task[Any]"]:
    """Wait for the first of ``waits`` to finish and cancel the rest; the finished tasks."""
    tasks = [asyncio.ensure_future(wait) for wait in waits]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    return done


async def serve_parent(config: GatewayConfig) -> None:
    """Run the parent until SIGTERM or SIGINT, then stop every process."""
    from motet.core.distributed.plane_router import set_tenant_url_resolver

    structlog.contextvars.bind_contextvars(process="parent")
    parent = Parent(config)
    # Its lookups of a login's tenant read what a process's do.
    set_tenant_url_resolver(parent.gateway.tenant_url)
    stop = _stop_event()
    starting = asyncio.ensure_future(parent.start())
    try:
        await _first(starting, stop.wait())
        if starting.done() and not starting.cancelled():
            starting.result()  # a start that failed: raise it
            await stop.wait()
    finally:
        await parent.close()


async def serve_process(index: int, fd: int) -> None:
    """Run gateway process ``index`` on the channel ``fd`` until SIGTERM, SIGINT or the parent's end."""
    from motet.core.distributed.plane_router import set_tenant_url_resolver

    config = replace(GatewayConfig.from_env(), process_index=index)
    if not 0 <= index < config.processes:
        raise ValueError(f"gateway process {index} of {config.processes}")
    structlog.contextvars.bind_contextvars(process=index)
    gateway = Gateway(config)
    set_tenant_url_resolver(gateway.tenant_url)
    stop = _stop_event()
    await gateway.load_command_table()
    child = ChildServer(gateway, socket.socket(fileno=fd))
    background = gateway.background()
    try:
        await child.start()
        logger.info("valkey_gateway_process_serving", processes=config.processes, mode=config.mode)
        await _first(stop.wait(), child.parent_gone.wait())
    finally:
        for task in background:
            task.cancel()
        child.close()
        await gateway.close()


__all__ = ["CHILD_FLAG", "Channel", "ChildServer", "Parent", "ProcessLink", "first_login", "serve_parent",
           "serve_process", "spawn_process"]
