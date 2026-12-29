"""
Motet SDK - A managed process: one that outlives a call, its output in a capped ring, its input a pipe

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    The parts of a supervisor that keeps processes running between calls,
    beside ``run_call`` (``runner.py``), which runs one call and ends what
    it leaves behind. The workspace seat's link server
    (``motet.core.seat.workspace_server``, its ``process`` request) is the
    supervisor that uses them.

    - ``OutputRing``: a process's output (stdout and stderr together) in a
      log file capped at ``RING_BYTES``. It is two segments, ``<path>`` and
      ``<path>.1``, each at most half the cap: when the live one is full it
      becomes ``.1`` and the oldest half is dropped. Both are plain text, so
      a shell can ``cat`` them. Every byte has a stream offset counted from
      the first byte the process ever wrote, so a reader resumes where it
      stopped and learns what it did not get (``skipped``).
    - ``ManagedProcess``: one process in its own session and group, its
      output pumped into a ring, its stdin a pipe the supervisor holds (or
      ``/dev/null``). ``write`` sends input, ``close_input`` ends it,
      ``wait_output`` waits a bounded time for output past an offset,
      ``wait_ended`` for the process to end, and ``stop`` sends SIGTERM to
      the group, then SIGKILL after a grace. When the process exits on its
      own, the rest of its group is killed, as a call's is.
    - ``open_local``: a connection to a port on localhost, IPv4 or IPv6
      loopback, whichever the server listens on (Node 17+ binds
      ``localhost`` to ``::1`` alone where the host lists it first).
    - ``wait_ready``: the readiness wait of a start: a port that accepts a
      connection on localhost, or a text in the output, within a bounded
      time; the process exiting first ends the wait.

Dependencies:
    - asyncio, os, signal (stdlib only): the module is also copied flat
      into a Docker workspace container, which has no Motet package

Usage:
    from motet_sdk.process.managed import ManagedProcess, OutputRing, wait_ready

    ring = OutputRing("/scratch/.motet/processes/web.log")
    proc = ManagedProcess("web", ring)
    await proc.start(["python3", "-m", "http.server", "8000"], env=env, cwd="/scratch", stdin=False)
    ready, note = await wait_ready(proc, port=8000, timeout=30)
    text, start, end, skipped = ring.read(0, 64 << 10, latest=True)   # the newest 64 KiB
    await proc.write(b"print(1)\n")                            # a process started with stdin=True
    await proc.wait_output(end, 10)                            # until new output, at most 10 s
    code = await proc.stop(5)

Notes:
    - Input is not echoed into the ring: the ring holds what the process
      wrote. The pipe is not a terminal, so a program that asks for one
      behaves as it does in a script (``python -i`` for a prompt).
    - ``INPUT_MAX_BYTES`` (one write), ``READ_WAIT_MAX_S`` (one read's
      wait for output) and ``END_WAIT_MAX_S`` (its wait for the end) are
      the bounds a supervisor's request holds; ``write`` refuses a process
      that has not taken its input within ``INPUT_DRAIN_S``.
    - ``leader_is_wrapper``: the process's own pid is a sandbox wrapper
      (bubblewrap) that passes no signal on, so ``stop`` sends SIGTERM to
      the rest of its group and the wrapper ends with its command.
    - ``usage`` sums CPU seconds and resident memory over the group from
      ``/proc``; zero where there is none.
"""

from __future__ import annotations

import asyncio
import os
import signal
import time
from typing import Callable, Dict, List, Optional, Tuple

# A ring's whole size: two segments of half each.
RING_BYTES = 1 << 20
# What one write sends a process's input, how long the process has to take it, and the longest a read waits.
INPUT_MAX_BYTES = 64 << 10
INPUT_DRAIN_S = 5.0
READ_WAIT_MAX_S = 30.0
# The longest a read waits for the process to end: under a tool call's five minutes.
END_WAIT_MAX_S = 240.0
# How often a readiness wait looks, and how long one connect to the port may take.
READY_POLL_S = 0.05
READY_CONNECT_S = 0.5
LOOPBACKS = ("127.0.0.1", "::1")
EXIT_POLL_S = 0.05
READ_CHUNK = 65536


# --- the ring ---

class OutputRing:
    """A process's output in a log file capped at ``cap`` bytes, readable from a stream offset."""

    def __init__(self, path: str, cap: int = RING_BYTES, start: int = 0) -> None:
        """``start``: the stream offset of the oldest byte kept (a ring read back from a record)."""
        self.path, self.cap = path, cap
        self.older = path + ".1"
        self.start = start
        self.total = start + _size(self.older) + _size(path)
        self._grown = asyncio.Event()

    def append(self, data: bytes) -> None:
        """Add output; when the live segment would pass half the cap it becomes the older one."""
        if not data:
            return
        half = max(1, self.cap // 2)
        live = _size(self.path)
        if live and live + len(data) > half:
            self.start += _size(self.older)
            os.replace(self.path, self.older)
        if len(data) > half:  # one piece larger than a segment: keep its end
            self.start += _size(self.older) + len(data) - half
            _remove(self.older)
            data = data[-half:]
        with open(self.path, "ab") as handle:
            handle.write(data)
        self.total = self.start + _size(self.older) + _size(self.path)
        self.notify()

    def notify(self) -> None:
        """Wake every ``wait`` (new output, or the process ended)."""
        self._grown.set()
        self._grown = asyncio.Event()

    async def wait(self, timeout: float) -> None:
        """Until the next ``notify`` or ``timeout`` seconds."""
        try:
            await asyncio.wait_for(self._grown.wait(), max(0.0, timeout))
        except asyncio.TimeoutError:
            pass

    def read(self, offset: int, max_bytes: int, *, latest: bool = False) -> Tuple[str, int, int, int]:
        """Output from ``offset``, at most ``max_bytes``: its text, its first and next offsets, and the bytes skipped before it.

        ``skipped`` counts bytes past ``offset`` that are not in the text:
        ones the ring dropped and, with ``latest``, the older ones left out
        so the window holds the newest output. A character cut at the
        window's end is left for the next read.
        """
        room = max(1, int(max_bytes))
        offset = min(max(0, int(offset)), self.total)
        first = max(offset, self.start, self.total - room if latest else 0)
        dropped, offset = first - offset, first
        data = self._bytes(offset, room)
        data = data[:len(data) - _cut_tail(data)] if offset + len(data) < self.total else data
        return data.decode("utf-8", errors="replace"), offset, offset + len(data), dropped

    def _bytes(self, offset: int, size: int) -> bytes:
        older = _size(self.older)
        out = b""
        for path, base in ((self.older, self.start), (self.path, self.start + older)):
            skip = offset + len(out) - base
            length = _size(path)
            if skip >= length or len(out) >= size:
                continue
            with open(path, "rb") as handle:
                handle.seek(max(0, skip))
                out += handle.read(size - len(out))
        return out

    def text_since(self, offset: int) -> str:
        """Everything kept from ``offset`` on, as text (a readiness wait looks through it)."""
        return self._bytes(max(offset, self.start), self.total).decode("utf-8", errors="replace")

    def clear(self) -> None:
        """Drop both segments (the process's record is gone)."""
        _remove(self.path)
        _remove(self.older)


def _size(path: str) -> int:
    try:
        return os.stat(path).st_size
    except FileNotFoundError:
        return 0


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _cut_tail(data: bytes) -> int:
    """How many bytes at the end of ``data`` start a UTF-8 character that does not finish there."""
    for back in range(1, min(4, len(data)) + 1):
        byte = data[-back]
        if byte & 0xC0 != 0x80:  # a lead byte (or ASCII)
            need = 1 if byte < 0x80 else 2 if byte >> 5 == 0b110 else 3 if byte >> 4 == 0b1110 else 4
            return back if need > back else 0
    return 0


# --- the group, from /proc ---

def group_members(pgid: int, proc: str = "/proc") -> List[int]:
    """Pids in process group ``pgid``; [] where there is no ``/proc``."""
    members: List[int] = []
    for pid, fields in _stats(proc).items():
        if len(fields) > 2 and fields[2] == str(pgid):
            members.append(pid)
    return members


def _stats(proc: str) -> Dict[int, List[str]]:
    """Every process's ``stat`` fields after its name (state, ppid, pgrp, session, ...), by pid."""
    found: Dict[int, List[str]] = {}
    try:
        names = os.listdir(proc)
    except OSError:
        return found
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc, name, "stat"), "rb") as handle:
                text = handle.read().decode("utf-8", errors="replace")
        except OSError:
            continue  # exited since the listing
        found[int(name)] = text.rpartition(")")[2].split()
    return found


def group_usage(pgid: int, proc: str = "/proc") -> Tuple[float, int]:
    """CPU seconds and resident bytes summed over process group ``pgid``; zeros where there is no ``/proc``."""
    try:
        ticks, page = os.sysconf("SC_CLK_TCK"), os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        return 0.0, 0
    cpu, rss = 0, 0
    for fields in _stats(proc).values():
        if len(fields) > 21 and fields[2] == str(pgid):
            cpu += int(fields[11]) + int(fields[12])
            rss += int(fields[21])
    return round(cpu / ticks, 2), rss * page


def _signal_group(pgid: int, sig: int, spare: int = 0) -> None:
    """Send ``sig`` to the group; with ``spare``, to every member but that pid (when ``/proc`` lists them)."""
    members = [pid for pid in group_members(pgid) if pid != spare] if spare else []
    if spare and members:
        for pid in members:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        return
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass  # the group is gone


# --- one managed process ---

class ManagedProcess:
    """One process the supervisor keeps: its own group, output into ``ring``, input a pipe or ``/dev/null``."""

    def __init__(
        self, name: str, ring: OutputRing, *, leader_is_wrapper: bool = False,
        on_exit: Optional[Callable[[], None]] = None,
    ) -> None:
        """``on_exit`` is called once the process has ended and its group is killed (the supervisor keeps its record)."""
        self.name, self.ring, self.leader_is_wrapper, self.on_exit = name, ring, leader_is_wrapper, on_exit
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.pid = 0
        self.started_at = 0.0
        self.ended_at = 0.0
        self.exit_code: Optional[int] = None
        self.stopped = False
        self.stdin = False
        self.start_offset = ring.total
        self._tasks: List["asyncio.Future[None]"] = []

    @property
    def running(self) -> bool:
        """Started and not yet seen to end (the exit watch sets ``exit_code`` once the group is killed)."""
        return self.proc is not None and self.exit_code is None

    @property
    def input_open(self) -> bool:
        return bool(self.running and self.proc is not None and self.proc.stdin is not None
                    and not self.proc.stdin.is_closing())

    async def start(self, argv: List[str], *, env: Dict[str, str], cwd: str, stdin: bool) -> int:
        """Spawn ``argv`` in its own session; its pid. ``FileNotFoundError`` when ``argv[0]`` does not exist."""
        self.stdin = stdin
        self.start_offset = self.ring.total
        self.proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env, cwd=cwd,
            start_new_session=True,
        )
        self.pid, self.started_at = self.proc.pid, time.time()
        self._tasks = [asyncio.ensure_future(self._pump()), asyncio.ensure_future(self._watch())]
        return self.pid

    async def _pump(self) -> None:
        stream = self.proc.stdout if self.proc is not None else None
        if stream is None:
            return
        while True:
            chunk = await stream.read(READ_CHUNK)
            if not chunk:
                return
            self.ring.append(chunk)

    async def _watch(self) -> None:
        """Poll for the exit (``wait`` answers only once the output closes), then end the rest of the group."""
        assert self.proc is not None
        while self.proc.returncode is None:
            await asyncio.sleep(EXIT_POLL_S)
        _signal_group(self.pid, signal.SIGKILL)  # what it left in its group ends with it
        self.exit_code, self.ended_at = self.proc.returncode, time.time()
        self.ring.notify()
        if self.on_exit is not None:
            self.on_exit()

    async def write(self, data: bytes) -> None:
        """Send ``data`` to the process's input. ``ValueError`` with the cause when it cannot take it."""
        if len(data) > INPUT_MAX_BYTES:
            raise ValueError(f"one write sends at most {INPUT_MAX_BYTES} bytes; this was {len(data)}")
        if not self.stdin:
            raise ValueError(f"{self.name} was started without stdin; start it again with stdin to send it input")
        if not self.input_open or self.proc is None or self.proc.stdin is None:
            raise ValueError(f"{self.name} is not taking input (it ended, or its input was closed)")
        try:
            self.proc.stdin.write(data)
            await asyncio.wait_for(self.proc.stdin.drain(), INPUT_DRAIN_S)
        except asyncio.TimeoutError as exc:
            raise ValueError(f"{self.name} did not read its input within {INPUT_DRAIN_S:g} s") from exc
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise ValueError(f"{self.name} closed its input") from exc

    async def close_input(self) -> None:
        """End the process's input (it reads end of file)."""
        if self.proc is not None and self.proc.stdin is not None and not self.proc.stdin.is_closing():
            self.proc.stdin.close()
            try:
                await self.proc.stdin.wait_closed()
            except (BrokenPipeError, ConnectionResetError):
                pass  # it exited first

    async def wait_output(self, offset: int, timeout: float) -> None:
        """Until the ring holds output past ``offset``, the process ends, or ``timeout`` seconds pass."""
        until = time.monotonic() + max(0.0, min(timeout, READ_WAIT_MAX_S))
        while self.ring.total <= offset and self.running:
            left = until - time.monotonic()
            if left <= 0:
                return
            await self.ring.wait(left)

    async def wait_ended(self, timeout: float) -> None:
        """Until the process ends or ``timeout`` seconds pass (at most ``END_WAIT_MAX_S``); its last output is
        in the ring when it ended."""
        if await self._ended_within(min(timeout, END_WAIT_MAX_S)):
            await self.settle()

    async def stop(self, grace: float) -> Optional[int]:
        """SIGTERM to the group, SIGKILL after ``grace`` seconds; the exit code."""
        if self.running:
            self.stopped = True
            _signal_group(self.pid, signal.SIGTERM, spare=self.pid if self.leader_is_wrapper else 0)
            if not await self._ended_within(grace):
                _signal_group(self.pid, signal.SIGKILL)
                await self._ended_within(2.0)
        await self.settle()
        return self.exit_code

    async def _ended_within(self, seconds: float) -> bool:
        until = time.monotonic() + max(0.0, seconds)
        while self.running and time.monotonic() < until:
            await asyncio.sleep(EXIT_POLL_S)
        return not self.running

    async def settle(self) -> None:
        """Wait for the exit watch, then the pump for at most a moment (a process outside the group may hold the output)."""
        if len(self._tasks) == 2:
            pump, watch = self._tasks
            if not self.running:
                await watch
            try:
                await asyncio.wait_for(asyncio.shield(pump), 1.0)
            except asyncio.TimeoutError:
                pump.cancel()

    def usage(self) -> Tuple[float, int]:
        """CPU seconds and resident bytes of the group while it runs."""
        return group_usage(self.pid) if self.running else (0.0, 0)


async def wait_ready(
    process: ManagedProcess, *, port: Optional[int] = None, text: str = "", timeout: float,
) -> Tuple[bool, str]:
    """Wait until ``port`` accepts a connection on localhost, or ``text`` is in the output since the start; (ready, note).

    With neither, the process is ready once it started. The process ending
    first, or ``timeout`` passing, ends the wait unready; the process keeps
    running after a timeout.
    """
    if port is None and not text:
        return True, "started"
    what = f"port {port}" if port is not None else f"{text!r} in its output"
    until = time.monotonic() + max(0.0, timeout)
    looked = process.start_offset  # output before this was searched; the text may straddle it
    while True:
        if text:
            since = max(process.start_offset, looked - len(text.encode("utf-8")))
            looked = process.ring.total
            if text in process.ring.text_since(since):
                return True, f"{text!r} appeared in its output"
        if port is not None and await _accepts(port):
            return True, f"port {port} accepts connections"
        if not process.running:
            return False, f"exited with code {process.exit_code} before {what} was ready"
        if time.monotonic() >= until:
            return False, f"still running, but {what} was not ready after {timeout:g} s"
        await asyncio.sleep(READY_POLL_S)


async def open_local(port: int, *, timeout: Optional[float] = None,
                     ) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """A connection to ``port`` on the IPv4 loopback, else the IPv6 one; the last refusal raises (``OSError``)."""
    error: BaseException = OSError(f"nothing listens on port {port}")
    for host in LOOPBACKS:
        try:
            return await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        except (OSError, asyncio.TimeoutError) as exc:
            error = exc
    raise OSError(f"nothing answers on port {port}: {error}") from error


async def _accepts(port: int) -> bool:
    try:
        _reader, writer = await open_local(port, timeout=READY_CONNECT_S)
    except OSError:
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except (OSError, ConnectionError):
        pass  # closed by the peer already
    return True


__all__ = [
    "END_WAIT_MAX_S", "INPUT_MAX_BYTES", "LOOPBACKS", "ManagedProcess", "OutputRing", "READ_WAIT_MAX_S", "RING_BYTES", "group_members",
    "group_usage", "open_local", "wait_ready",
]
