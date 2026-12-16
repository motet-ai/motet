"""
Motet - Seat console: output that never blocks the thread that wrote it

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    A Firecracker seat's stdout and stderr are journald streams that
    journald copies to the serial console, which drains about 87 KB/s.
    Once the console falls behind, journald stops reading, the stream
    socket fills and a plain ``write`` blocks; structlog and stdlib logging
    hold a lock while they write, so every thread that logs waits behind
    the UART.

    ``install_seat_console`` puts a ``ConsoleSink`` in place of
    ``sys.stdout`` and ``sys.stderr``. A write splits the text into lines
    and queues them; one writer thread (``console-writer``) drains the
    queue to the original stdout file descriptor. Nothing a caller does
    waits on the console. Past ``max_bytes`` queued, a line is dropped and
    counted, and the count is printed as ``CONSOLE_DROPPED lines=<n>`` where
    the lines went missing. A line that sat in the queue a second or more
    is preceded by ``CONSOLE_LAG seconds=<s> queued_kib=<k>`` (at most every
    10 s): the console's own timestamps around it are late by that much.

    ``write_line`` is for the runtime's protocol lines (markers, bootstrap
    timings): they are never dropped for the log cap, only past four times
    it (a console that has stopped draining). ``drain`` waits, bounded, until
    the writer has handed every queued line to the stream.

Dependencies:
    - os, select (stdlib): the writer's ``os.write`` on the duplicated
      stdout descriptor, and a wait when that descriptor is non-blocking
    - threading (stdlib): the queue's lock, the writer's wake and idle
      events, the writer thread itself

Usage:
    from motet.core.seat import console

    console.install_seat_console()      # once, first thing in the seat process
    console.write_line("LISTEN_GROUPS_READY queue=...")
    console.drain(2.0)                  # before a marker the host acts on

Notes:
    - Installed only when stdout is the journald stream systemd named in
      ``JOURNAL_STREAM`` (device:inode of fd 1): a Firecracker seat's unit.
      A Docker seat, a test process or a shell keeps its own stdout.
      ``MOTET_FC_CONSOLE_QUEUE_KIB`` sets the cap (default 256); ``0``
      turns the queue off.
    - stdout and stderr share one queue, so the console keeps the order the
      process wrote in. Writes through ``fileno()`` (a child process that
      inherits fd 1, faulthandler) go to the stream directly.
    - A forked child starts with an empty queue and its own writer; the
      parent writes what it had queued.
    - At exit the process waits up to 5 s for the queue to drain.
    - Stdlib only: the seat package is overlaid into a golden and must
      import before the runtime is preloaded.
"""

from __future__ import annotations

import atexit
import io
import os
import select
import sys
import threading
import time
import weakref
from collections import deque
from typing import Callable, Deque, Dict, Optional, Tuple

DEFAULT_QUEUE_KIB = 256
ESSENTIAL_FACTOR = 4
BATCH_MAX_BYTES = 64 * 1024
PARTIAL_MAX_CHARS = 64 * 1024
LAG_NOTICE_S = 1.0
LAG_NOTICE_EVERY_S = 10.0
EXIT_DRAIN_S = 5.0

_sinks: "weakref.WeakSet[ConsoleSink]" = weakref.WeakSet()
_installed: Optional["ConsoleSink"] = None


class ConsoleSink(io.TextIOBase):
    """A text stream whose writes queue lines for a writer thread; ``write`` never waits on ``fd``."""

    def __init__(
        self,
        fd: int,
        *,
        max_bytes: int = DEFAULT_QUEUE_KIB * 1024,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__()
        self._fd = fd
        self._max_bytes = max(1, int(max_bytes))
        self._clock = clock
        self.stats: Dict[str, int] = {"written": 0, "dropped": 0, "write_errors": 0}
        self._reset_state()
        _sinks.add(self)

    def _reset_state(self) -> None:
        # Reentrant: a gc callback (``heap.arm_gc_pause_log``) or a finalizer
        # can log from inside a collection that an allocation here started.
        self._lock = threading.RLock()
        self._ready = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._queue: Deque[Tuple[float, bytes]] = deque()
        self._queued = 0
        self._partial = ""
        self._dropped = 0
        self._last_lag_notice = float("-inf")
        self._closing = False
        self._thread: Optional[threading.Thread] = None

    # io.TextIOBase surface: what print, logging.StreamHandler and structlog use.

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return "utf-8"

    @property
    def errors(self) -> str:  # type: ignore[override]
        return "backslashreplace"

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        return self._fd

    def write(self, s: str) -> int:
        if not isinstance(s, str):
            raise TypeError(f"write() argument must be str, not {type(s).__name__}")
        if self._closing:
            raise ValueError("I/O operation on closed file.")
        with self._lock:
            *lines, self._partial = (self._partial + s).split("\n")
            for line in lines:
                self._put(line + "\n", essential=False)
            if len(self._partial) > PARTIAL_MAX_CHARS:
                self._put(self._partial, essential=False)
                self._partial = ""
        return len(s)

    def flush(self) -> None:
        """Queue a partial line; never waits for the console (``drain`` does)."""
        with self._lock:
            if self._partial and not self._closing:
                self._put(self._partial, essential=False)
                self._partial = ""

    def close(self) -> None:
        """Stop taking lines; the writer exits once what is queued is written."""
        if self._closing:
            return
        self.flush()
        self._closing = True
        self._ready.set()
        super().close()

    # Seat API.

    def write_line(self, line: str) -> None:
        """Queue one protocol line, dropped only past ``ESSENTIAL_FACTOR`` times the cap."""
        if self._closing:
            raise ValueError("I/O operation on closed file.")
        with self._lock:
            if self._partial:
                self._put(self._partial + "\n", essential=False)
                self._partial = ""
            self._put(line.rstrip("\n") + "\n", essential=True)

    def drain(self, timeout: float) -> bool:
        """Wait until every queued line was handed to ``fd``; True when the queue emptied in time."""
        self.flush()
        return self._idle.wait(timeout)

    @property
    def queued_bytes(self) -> int:
        with self._lock:
            return self._queued

    # Internals: the lock is held by every caller of _put and _take.

    def _put(self, text: str, *, essential: bool) -> None:
        data = text.encode("utf-8", "backslashreplace")
        limit = self._max_bytes * (ESSENTIAL_FACTOR if essential else 1)
        if self._queued + len(data) > limit:
            self._dropped += 1
            self.stats["dropped"] += 1
            return
        now = self._clock()
        if self._dropped:
            self._append(now, self._dropped_notice())
        self._append(now, data)
        self._ensure_thread()

    def _append(self, at: float, data: bytes) -> None:
        self._queue.append((at, data))
        self._queued += len(data)
        self._idle.clear()
        self._ready.set()

    def _dropped_notice(self) -> bytes:
        notice = f"CONSOLE_DROPPED lines={self._dropped}\n".encode()
        self._dropped = 0
        return notice

    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="console-writer", daemon=True)
        self._thread.start()

    def _take(self) -> Optional[bytes]:
        with self._lock:
            if not self._queue:
                if self._dropped:
                    return self._dropped_notice()
                self._ready.clear()
                self._idle.set()
                return None
            first_at = self._queue[0][0]
            parts = []
            size = 0
            while self._queue and (not parts or size + len(self._queue[0][1]) <= BATCH_MAX_BYTES):
                _, data = self._queue.popleft()
                parts.append(data)
                size += len(data)
            self._queued -= size
            now = self._clock()
            lag = now - first_at
            if lag >= LAG_NOTICE_S and now - self._last_lag_notice >= LAG_NOTICE_EVERY_S:
                self._last_lag_notice = now
                kib = (self._queued + size) // 1024
                parts.insert(0, f"CONSOLE_LAG seconds={lag:.1f} queued_kib={kib}\n".encode())
        return b"".join(parts)

    def _run(self) -> None:
        while True:
            self._ready.wait()
            data = self._take()
            if data is not None:
                self._write_all(data)
            elif self._closing:
                return

    def _write_all(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            try:
                written = os.write(self._fd, view)
            except BlockingIOError:
                select.select([], [self._fd], [], 1.0)
                continue
            except OSError:
                # Nowhere left to report it: count and move on.
                self.stats["write_errors"] += 1
                return
            view = view[written:]
        self.stats["written"] += len(data)

    def _after_fork_in_child(self) -> None:
        self._reset_state()


def _after_fork_in_child() -> None:
    for sink in list(_sinks):
        sink._after_fork_in_child()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)


def stdout_is_journal_stream(environ: Optional[Dict[str, str]] = None, fd: int = 1) -> bool:
    """True when ``fd`` is the journald stream systemd announced in ``JOURNAL_STREAM``."""
    value = (environ if environ is not None else os.environ).get("JOURNAL_STREAM", "")
    try:
        device, inode = (int(part) for part in value.split(":"))
        stat = os.fstat(fd)
    except (ValueError, OSError):
        return False
    return stat.st_dev == device and stat.st_ino == inode


def queue_bytes(environ: Optional[Dict[str, str]] = None) -> int:
    value = (environ if environ is not None else os.environ).get("MOTET_FC_CONSOLE_QUEUE_KIB", "")
    try:
        return max(0, int(value)) * 1024 if value.strip() else DEFAULT_QUEUE_KIB * 1024
    except ValueError:
        return DEFAULT_QUEUE_KIB * 1024


def install_seat_console() -> Optional[ConsoleSink]:
    """Replace ``sys.stdout`` and ``sys.stderr`` with one queued sink on a seat's journal stream.

    Returns the sink, or None where stdout is not a journald stream or the
    queue is turned off (``MOTET_FC_CONSOLE_QUEUE_KIB=0``). Idempotent.
    """
    global _installed
    if _installed is not None:
        return _installed
    max_bytes = queue_bytes()
    if not max_bytes or not stdout_is_journal_stream():
        return None
    sys.stdout.flush()
    sys.stderr.flush()
    sink = ConsoleSink(os.dup(1), max_bytes=max_bytes)
    sys.stdout = sink
    sys.stderr = sink
    atexit.register(sink.drain, EXIT_DRAIN_S)
    _installed = sink
    return sink


def installed() -> Optional[ConsoleSink]:
    return _installed


def write_line(line: str) -> None:
    """A protocol line on the console: queued when the sink is installed, else printed."""
    sink = _installed
    if sink is not None:
        sink.write_line(line)
    else:
        print(line, flush=True)


def drain(timeout: float) -> bool:
    """Wait, at most ``timeout`` seconds, for queued console lines to be written; True without a sink."""
    sink = _installed
    return True if sink is None else sink.drain(timeout)


__all__ = [
    "ConsoleSink",
    "drain",
    "install_seat_console",
    "installed",
    "queue_bytes",
    "stdout_is_journal_stream",
    "write_line",
]
