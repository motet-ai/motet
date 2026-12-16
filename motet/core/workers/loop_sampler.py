"""
Motet - Event-loop sampler: what a process's loop did over a few seconds, on request

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-03

Description:
    Samples the event loop a command runs on, from the inside, for a few
    seconds: how often the loop thread was busy rather than waiting in its
    selector, how late the loop ran a callback handed to it from another
    thread (its lag), and which lines of Motet's own code the busy samples
    were in. Beside them it reads the process's CPU time, the machine's CPU
    and memory, the process's resident set, open files and threads, and the
    loop's tasks. With ``connections`` it also counts every Valkey
    connection the process opens and closes in the window, by the line of
    Motet's code that opened or closed it; with ``commands``, every Valkey
    round trip it makes, with its commands, its peer and how long it waited
    for its replies, by the line of Motet's code that sent it; with
    ``profile``, the CPU every thread of the process used in the window,
    charged to the stack the thread was in (by thread, innermost function,
    package, Motet function and stack). A seat answers ``core.loop_sample`` with it, so a
    capacity test can see whether a worker seat runs out of processor or
    memory first while it is loaded, with no profiler attached.

Dependencies:
    - sys._current_frames: the loop thread's stack, read from a side thread
    - threading: the loop thread's ident and the thread count (no primitive of
      ``concurrency_primitives`` names a thread or counts them)
    - motet.core.workers.loop_blocking: ``app_site``, the Motet line a busy sample is in
    - motet.core.workers.concurrency_primitives: WorkerThread, WorkerEvent, WorkerLock, worker_sleep (the
      command's wait yields the loop, so the sample sees the loop's own work)
    - /proc (Linux): process and machine CPU, memory, open files, each thread's CPU (``schedstat``); left out elsewhere
    - redis (redis-py): the connection classes whose opens, closes, sends and replies a window counts

Usage:
    from motet.core.workers.loop_sampler import sample_loop

    report = sample_loop(10.0)   # inside a command body, on the loop thread
    report["busy_share"], report["lag_ms"]["p95"], report["top_sites"][:3]
    sample_loop(10.0, connections=True)["connections"]["opened_sites"]
    sample_loop(10.0, commands=True)["commands"]["sites"][0]   # the line that waited longest on Valkey
    sample_loop(10.0, profile=True)["profile"]["motet"][:10]   # the Motet functions that used the most CPU

Notes:
    - It must run on the loop thread with a command portal open (a command
      body): the wait is ``worker_sleep``, which awaits on the loop, so the
      loop keeps running every other command while it is sampled. Off a
      portal it raises ``RuntimeError``.
    - A sample is idle when the loop thread's innermost frame is the
      selector's ``select``; anything else is busy. A busy sample with no
      Motet frame is filed as ``(no Motet frame)``.
    - The lag probe hands the loop one callback every ``probe_ms`` with
      ``call_soon_threadsafe`` and times how long it waited; a probe the
      loop never ran before the end counts as the window's length.
    - ``seconds`` is capped at ``MAX_SECONDS``; the sampler thread takes a
      stack every ``every_ms`` (at least ``MIN_EVERY_MS``).
    - Connection tracking wraps redis-py's ``connect_check_health`` and ``disconnect``
      (sync and asyncio) for the window only and restores them after; one
      window tracks at a time (a second is refused). A pool that only hands
      out connections it already holds opens none.
    - Command tracking wraps ``send_packed_command`` and ``read_response`` the
      same way. One send is one round trip (a pipeline or transaction is one,
      with all its commands); the names come from the packed RESP. Its wait
      runs from the end of the send to the last reply read for it, so a
      blocking read (``XREADGROUP BLOCK``) waits as long as it blocked: read
      the names before taking a site's wait as a cost. Sites sort by wait.
    - The profile reads every Python thread's CPU from
      ``/proc/self/task/<native id>/schedstat`` at each sample and charges
      the increase to the stack the thread is in at that moment, so a
      thread that waits costs nothing and CPU lands on the work that used
      it (to within one sample). Package and Motet-function rows are
      inclusive: a sample counts once for each package or function on its
      stack. CPU in threads with no Python frame is not seen; compare
      ``cpu_s`` with ``process_cpu_s``. The sampler's own reads are
      ``sampler_cpu_s``. Off Linux the profile reads ``available: false``.
"""

from __future__ import annotations

import asyncio
import os
import re
import statistics
import sys
import threading
import time
from collections import Counter, defaultdict
from contextlib import ExitStack
from typing import Any, DefaultDict, Dict, List, Optional, Tuple

MAX_SECONDS = 30.0
MIN_EVERY_MS = 2.0
DEFAULT_EVERY_MS = 5.0
DEFAULT_PROBE_MS = 50.0
NO_SITE = "(no Motet frame)"
_FRAME_DEPTH = 64


def is_idle_frame(filename: str, name: str) -> bool:
    """The loop thread waiting for I/O: its innermost frame is the selector's ``select``."""
    return name == "select" and filename.replace("\\", "/").endswith("selectors.py")


def _frames(frame: Any) -> List[Tuple[str, int, str]]:
    out: List[Tuple[str, int, str]] = []
    while frame is not None and len(out) < _FRAME_DEPTH:
        out.append((frame.f_code.co_filename, frame.f_lineno, frame.f_code.co_name))
        frame = frame.f_back
    return out


def classify(frames: List[Tuple[str, int, str]]) -> Optional[str]:
    """None for an idle sample; otherwise the Motet line it is in (``NO_SITE`` when none is)."""
    from motet.core.workers.loop_blocking import app_site

    if not frames:
        return None
    filename, _lineno, name = frames[0]
    if is_idle_frame(filename, name):
        return None
    site, _via = app_site(frames)
    return site or NO_SITE


def percentiles(values: List[float]) -> Dict[str, float]:
    """p50, p95, p99 and max of ``values`` (all 0 when empty), rounded to 0.1."""
    if not values:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0, "n": 0}
    ordered = sorted(values)

    def at(q: float) -> float:
        return round(ordered[min(len(ordered) - 1, int(q * (len(ordered) - 1) + 0.5))], 1)

    return {"p50": round(statistics.median(ordered), 1), "p95": at(0.95), "p99": at(0.99),
            "max": round(ordered[-1], 1), "n": len(ordered)}


def _read(path: str) -> str:
    try:
        with open(path, encoding="ascii") as handle:
            return handle.read()
    except OSError:
        return ""


def _process_cpu_s() -> float:
    """This process's user plus system CPU seconds."""
    times = os.times()
    return float(times.user + times.system)


def _machine_cpu() -> Optional[Tuple[float, float]]:
    """(busy, total) jiffies from /proc/stat's first line; None off Linux."""
    line = _read("/proc/stat").split("\n", 1)[0].split()
    if not line or line[0] != "cpu":
        return None
    values = [float(v) for v in line[1:]]
    idle = values[3] + (values[4] if len(values) > 4 else 0.0)  # idle + iowait
    total = sum(values[:8])
    return total - idle, total


def _meminfo() -> Dict[str, float]:
    out: Dict[str, float] = {}
    for line in _read("/proc/meminfo").splitlines():
        key, _, rest = line.partition(":")
        if key in ("MemTotal", "MemAvailable") and rest.split():
            out[key] = round(float(rest.split()[0]) / 1024, 1)
    return out


def _rss_mib() -> Optional[float]:
    for line in _read("/proc/self/status").splitlines():
        if line.startswith("VmRSS:"):
            return round(float(line.split()[1]) / 1024, 1)
    return None


def _open_files() -> Optional[int]:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return None


_STACK_DEPTH = 14


def where(filename: str) -> str:
    """The module a frame's file is: ``motet.core.x`` for Motet, ``pydantic.main`` for a package, ``json.decoder`` for the stdlib."""
    name = filename.replace("\\", "/")
    if name.endswith(".py"):
        name = name[:-3]
    for marker in ("/site-packages/", "/dist-packages/"):
        if marker in name:
            return name.rsplit(marker, 1)[1].replace("/", ".")
    # The standard library before Motet: a seat's interpreter lives under ``.../motet/runtime/lib/python3.x/``.
    stdlib = re.search(r"/lib/python3\.\d+/(.+)$", name)
    if stdlib:
        return stdlib.group(1).replace("/", ".")
    if "/motet/" in name:
        return "motet." + name.rsplit("/motet/", 1)[1].replace("/", ".")
    return name.rsplit("/", 1)[-1] or filename


def thread_group(name: str) -> str:
    """A thread's name without its numbers: ``ThreadPoolExecutor-0_3`` and ``ThreadPoolExecutor-1_0`` are one group."""
    return re.sub(r"[-_ ]?\d+", "", name).strip() or name


class Profile:
    """CPU seconds charged to the stacks the process's threads were in, accumulated sample by sample."""

    def __init__(self) -> None:
        self.cpu_s = 0.0
        self.threads: DefaultDict[str, float] = defaultdict(float)
        self.leaf: DefaultDict[str, float] = defaultdict(float)
        self.packages: DefaultDict[str, float] = defaultdict(float)
        self.motet: DefaultDict[str, float] = defaultdict(float)
        self.stacks: DefaultDict[str, float] = defaultdict(float)

    def add(self, thread: str, frames: List[Tuple[str, int, str]], cpu_s: float) -> None:
        """Charge ``cpu_s`` to ``thread`` in ``frames`` (innermost first): its innermost function, every package and
        Motet function on the stack once, and the stack's innermost ``_STACK_DEPTH`` frames."""
        self.cpu_s += cpu_s
        self.threads[thread] += cpu_s
        if not frames:
            self.leaf["(no Python frame)"] += cpu_s
            return
        named = [(where(filename), function) for filename, _lineno, function in frames]
        self.leaf[f"{named[0][0]}:{named[0][1]}"] += cpu_s
        for package in {module.split(".", 1)[0] for module, _ in named}:
            self.packages[package] += cpu_s
        for item in {f"{module}:{function}" for module, function in named if module.startswith("motet.")}:
            self.motet[item] += cpu_s
        self.stacks[";".join(f"{module}:{function}" for module, function in reversed(named[:_STACK_DEPTH]))] += cpu_s

    def report(self, top: int, process_cpu_s: float, sampler_cpu_s: float) -> Dict[str, Any]:
        def rows(spent: Dict[str, float], key: str, n: int) -> List[Dict[str, Any]]:
            ranked = sorted(spent.items(), key=lambda kv: kv[1], reverse=True)[:n]
            return [{key: k, "cpu_s": round(v, 3)} for k, v in ranked]

        return {
            "available": True,
            "cpu_s": round(self.cpu_s, 3),
            "process_cpu_s": round(process_cpu_s, 3),
            "sampler_cpu_s": round(sampler_cpu_s, 3),
            "threads": rows(self.threads, "thread", top),
            "leaf": rows(self.leaf, "function", top * 2),
            "packages": rows(self.packages, "package", top),
            "motet": rows(self.motet, "function", top * 2),
            "stacks": rows(self.stacks, "stack", top),
        }


def thread_cpu_ns(native_id: int) -> Optional[int]:
    """A thread's CPU time in ns from ``/proc/self/task/<id>/schedstat``; None when it ended or off Linux."""
    text = _read(f"/proc/self/task/{native_id}/schedstat")
    try:
        return int(text.split()[0]) if text else None
    except (ValueError, IndexError):
        return None


class ThreadProfiler:
    """One step a sample: every Python thread's CPU since the last step, charged to the stack it is in now.

    Threads are read from ``/proc`` by their native id (never through a
    pthread handle, which is undefined once the thread has ended). A
    thread's first step only sets its baseline. The sampler thread's own
    CPU is kept apart.
    """

    def __init__(self, own_ident: int) -> None:
        self.own_ident = own_ident
        self.profile = Profile()
        self.sampler_cpu_s = 0.0
        self._last: Dict[int, int] = {}
        self._threads: Dict[int, Tuple[int, str]] = {}

    @staticmethod
    def available() -> bool:
        return thread_cpu_ns(threading.get_native_id()) is not None

    def _refresh(self) -> None:
        self._threads = {t.ident: (t.native_id, t.name) for t in threading.enumerate()
                         if t.ident is not None and t.native_id is not None}

    def step(self, loop_ident: int) -> None:
        frames = sys._current_frames()
        if any(ident not in self._threads for ident in frames):
            self._refresh()
        for ident, frame in frames.items():
            known = self._threads.get(ident)
            if known is None:
                continue
            native_id, name = known
            now = thread_cpu_ns(native_id)
            if now is None:
                continue
            before = self._last.get(native_id)
            self._last[native_id] = now
            if before is None or now <= before:
                continue
            spent = (now - before) / 1e9
            if ident == self.own_ident:
                self.sampler_cpu_s += spent
                continue
            group = "event loop" if ident == loop_ident else thread_group(name)
            self.profile.add(group, _frames(frame), spent)


def _run_samplers(loop: Any, ident: int, stop: Any, every_s: float, probe_s: float,
                  sites: Counter, counts: Dict[str, int], lags: List[float],
                  profiler: Optional[ThreadProfiler] = None) -> None:
    """The side thread: a stack of the loop thread every ``every_s``, a lag probe every ``probe_s``."""
    from motet.core.workers.concurrency_primitives import WorkerLock

    pending: Dict[int, float] = {}
    pending_lock = WorkerLock()
    seq = 0

    def _arrived(n: int) -> None:
        with pending_lock:
            sent = pending.pop(n, None)
        if sent is not None:
            lags.append((time.monotonic() - sent) * 1000.0)

    next_probe = time.monotonic()
    if profiler is not None:
        profiler.own_ident = threading.get_ident()
    while not stop.is_set():
        if profiler is not None:
            profiler.step(ident)
        frame = sys._current_frames().get(ident)
        site = classify(_frames(frame)) if frame is not None else None
        counts["samples"] += 1
        if site is not None:
            counts["busy"] += 1
            sites[site] += 1
        now = time.monotonic()
        if now >= next_probe:
            seq += 1
            with pending_lock:
                pending[seq] = now
            try:
                loop.call_soon_threadsafe(_arrived, seq)
            except RuntimeError:  # the loop closed under the sample
                break
            next_probe = now + probe_s
        stop.wait(every_s)
    end = time.monotonic()
    with pending_lock:
        lags.extend((end - sent) * 1000.0 for sent in pending.values())


def _motet_site() -> str:
    """The first three lines of Motet's code that led here, outside this module (innermost first)."""
    from motet.core.workers.loop_blocking import is_app_file

    found: List[str] = []
    for filename, lineno, name in _frames(sys._getframe(1)):
        if is_app_file(filename) and not filename.endswith("loop_sampler.py"):
            found.append(f"{filename.replace(chr(92), '/').rsplit('/', 1)[-1]}:{lineno} in {name}")
            if len(found) == 3:
                break
    return " < ".join(found) or NO_SITE


def _peer(conn: Any) -> str:
    return f"{getattr(conn, 'host', '?')}:{getattr(conn, 'port', '?')}"


def command_names(packed: Any) -> List[str]:
    """The command names in one packed send (several for a pipeline), read from its RESP arrays."""
    if isinstance(packed, str):
        data = packed.encode()
    elif isinstance(packed, (bytes, bytearray, memoryview)):
        data = bytes(packed)
    else:
        data = b"".join(bytes(part) for part in packed)
    names: List[str] = []
    at = 0
    try:
        while at < len(data) and data[at:at + 1] == b"*":
            end = data.index(b"\r\n", at)
            count, at = int(data[at + 1:end]), end + 2
            for index in range(count):
                end = data.index(b"\r\n", at)
                size, at = int(data[at + 1:end]), end + 2
                if index == 0:
                    names.append(data[at:at + size].decode("ascii", "replace").upper())
                at += size + 2
    except ValueError:
        names.append("?")
    return names or ["?"]


class _RedisPatch:
    """Wraps redis-py connection methods for one window and restores them after; one window per kind at a time."""

    _active = False

    def __init__(self) -> None:
        from motet.core.workers.concurrency_primitives import WorkerLock

        self.lock = WorkerLock()
        self._saved: List[Tuple[Any, str, Any]] = []

    def _patches(self, sync_cls: Any, async_cls: Any) -> List[Tuple[Any, str, Any]]:
        raise NotImplementedError

    def __enter__(self) -> Any:
        import redis.asyncio.connection as async_conn
        import redis.connection as sync_conn

        kind = type(self)
        if kind._active:
            raise RuntimeError(f"another loop sample is already tracking {kind.__name__}")
        kind._active = True
        for cls, name, fn in self._patches(sync_conn.AbstractConnection, async_conn.AbstractConnection):
            self._saved.append((cls, name, getattr(cls, name)))
            setattr(cls, name, fn)
        return self

    def __exit__(self, *_exc: Any) -> None:
        for cls, name, saved in reversed(self._saved):
            setattr(cls, name, saved)
        self._saved.clear()
        type(self)._active = False


class ConnectionTracker(_RedisPatch):
    """Counts redis-py connections opened (``connect_check_health`` of a closed one) and closed, by Motet line."""

    def __init__(self) -> None:
        super().__init__()
        self.opened: Counter = Counter()
        self.closed: Counter = Counter()
        self.peers: Counter = Counter()

    def _note(self, counter: Counter, conn: Any) -> None:
        site = _motet_site()
        with self.lock:
            counter[site] += 1
            if counter is self.opened:
                self.peers[_peer(conn)] += 1

    def _patches(self, sync_cls: Any, async_cls: Any) -> List[Tuple[Any, str, Any]]:
        tracker = self
        # connect_check_health opens the socket (``_connect`` is each transport's own); a connected one returns at once.
        sync_open, sync_close = sync_cls.connect_check_health, sync_cls.disconnect
        async_open, async_close = async_cls.connect_check_health, async_cls.disconnect

        def s_open(conn: Any, *a: Any, **k: Any) -> Any:
            if not conn.is_connected:
                tracker._note(tracker.opened, conn)
            return sync_open(conn, *a, **k)

        def s_close(conn: Any, *a: Any, **k: Any) -> Any:
            if conn.is_connected:
                tracker._note(tracker.closed, conn)
            return sync_close(conn, *a, **k)

        async def a_open(conn: Any, *a: Any, **k: Any) -> Any:
            if not conn.is_connected:
                tracker._note(tracker.opened, conn)
            return await async_open(conn, *a, **k)

        def a_close(conn: Any, *a: Any, **k: Any) -> Any:
            if conn.is_connected:
                tracker._note(tracker.closed, conn)
            return async_close(conn, *a, **k)

        return [(sync_cls, "connect_check_health", s_open), (sync_cls, "disconnect", s_close),
                (async_cls, "connect_check_health", a_open), (async_cls, "disconnect", a_close)]

    def report(self, top: int) -> Dict[str, Any]:
        with self.lock:
            return {
                "opened": sum(self.opened.values()), "closed": sum(self.closed.values()),
                "opened_sites": [{"site": k, "n": n} for k, n in self.opened.most_common(top)],
                "closed_sites": [{"site": k, "n": n} for k, n in self.closed.most_common(top)],
                "peers": dict(self.peers.most_common(top)),
            }


class CommandTracker(_RedisPatch):
    """Counts Valkey round trips (one packed send, a pipeline included) and their commands, by Motet line and peer.

    A round trip's wait runs from the end of its send to the last reply read for it, so a pipeline's wait is
    the time to its last reply and a blocking read's is how long it blocked.
    """

    _PENDING = "_motet_loop_sample_pending"

    def __init__(self) -> None:
        super().__init__()
        self.trips: Counter = Counter()
        self.commands: Counter = Counter()
        self.names: Counter = Counter()
        self.wait_ms: Counter = Counter()
        self.site_names: Dict[str, Counter] = {}
        self.peer_trips: Counter = Counter()
        self.peer_wait_ms: Counter = Counter()

    def _sent(self, conn: Any, packed: Any) -> None:
        site, names, peer = _motet_site(), command_names(packed), _peer(conn)
        setattr(conn, self._PENDING, [site, peer, time.monotonic(), 0.0])
        with self.lock:
            self.trips[site] += 1
            self.commands[site] += len(names)
            self.names.update(names)
            self.site_names.setdefault(site, Counter()).update(names)
            self.peer_trips[peer] += 1

    def _read(self, conn: Any) -> None:
        pending = getattr(conn, self._PENDING, None)
        if pending is None:
            return
        site, peer, sent, counted = pending
        waited = (time.monotonic() - sent) * 1000.0
        pending[3] = waited
        with self.lock:
            self.wait_ms[site] += waited - counted
            self.peer_wait_ms[peer] += waited - counted

    def _patches(self, sync_cls: Any, async_cls: Any) -> List[Tuple[Any, str, Any]]:
        tracker = self
        sync_send, sync_read = sync_cls.send_packed_command, sync_cls.read_response
        async_send, async_read = async_cls.send_packed_command, async_cls.read_response

        # The note follows the send, so a health-check PING sent inside it is its own round trip, read first.
        def s_send(conn: Any, command: Any, *a: Any, **k: Any) -> Any:
            result = sync_send(conn, command, *a, **k)
            tracker._sent(conn, command)
            return result

        def s_read(conn: Any, *a: Any, **k: Any) -> Any:
            result = sync_read(conn, *a, **k)
            tracker._read(conn)
            return result

        async def a_send(conn: Any, command: Any, *a: Any, **k: Any) -> Any:
            result = await async_send(conn, command, *a, **k)
            tracker._sent(conn, command)
            return result

        async def a_read(conn: Any, *a: Any, **k: Any) -> Any:
            result = await async_read(conn, *a, **k)
            tracker._read(conn)
            return result

        return [(sync_cls, "send_packed_command", s_send), (sync_cls, "read_response", s_read),
                (async_cls, "send_packed_command", a_send), (async_cls, "read_response", a_read)]

    def report(self, top: int) -> Dict[str, Any]:
        with self.lock:
            sites = sorted(self.trips, key=lambda s: (-self.wait_ms[s], -self.trips[s]))[:top]
            return {
                "round_trips": sum(self.trips.values()), "commands": sum(self.commands.values()),
                "wait_ms": round(sum(self.wait_ms.values()), 1),
                "names": dict(self.names.most_common(top)),
                "sites": [{"site": s, "round_trips": self.trips[s], "commands": self.commands[s],
                           "wait_ms": round(self.wait_ms[s], 1),
                           "names": dict(self.site_names[s].most_common(4))} for s in sites],
                "peers": {p: {"round_trips": n, "wait_ms": round(self.peer_wait_ms[p], 1)}
                          for p, n in self.peer_trips.most_common(top)},
            }


def sample_loop(seconds: float, *, every_ms: float = DEFAULT_EVERY_MS, probe_ms: float = DEFAULT_PROBE_MS,
                top: int = 15, connections: bool = False, commands: bool = False,
                profile: bool = False) -> Dict[str, Any]:
    """Sample the running loop for ``seconds`` from inside a command body; the report (see the module notes)."""
    from motet.core.workers.concurrency_primitives import WorkerEvent, WorkerThread, worker_sleep
    from motet.core.workers.sync_portal import has_command_portal

    if not has_command_portal():
        raise RuntimeError("sample_loop runs inside a command body on the loop thread (no command portal is open)")
    loop = asyncio.get_running_loop()
    ident = threading.get_ident()
    window = max(0.5, min(float(seconds), MAX_SECONDS))
    sites: Counter = Counter()
    counts = {"samples": 0, "busy": 0}
    lags: List[float] = []
    tasks_before = len(asyncio.all_tasks(loop))
    cpu0, machine0, wall0 = _process_cpu_s(), _machine_cpu(), time.monotonic()
    stop = WorkerEvent()
    profiler = ThreadProfiler(own_ident=0) if profile and ThreadProfiler.available() else None
    sampler = WorkerThread(target=_run_samplers, daemon=True,
                           args=(loop, ident, stop, max(every_ms, MIN_EVERY_MS) / 1000.0,
                                 max(probe_ms, 1.0) / 1000.0, sites, counts, lags, profiler))
    tracker = ConnectionTracker() if connections else None
    command_tracker = CommandTracker() if commands else None
    sampler.start()
    try:
        with ExitStack() as patched:
            for each in (tracker, command_tracker):
                if each is not None:
                    patched.enter_context(each)
            worker_sleep(window)
    finally:
        stop.set()
        sampler.join(timeout=2.0)
    wall = time.monotonic() - wall0
    cpu, machine1 = _process_cpu_s() - cpu0, _machine_cpu()
    machine_share: Optional[float] = None
    if machine0 is not None and machine1 is not None and machine1[1] > machine0[1]:
        machine_share = round((machine1[0] - machine0[0]) / (machine1[1] - machine0[1]), 3)
    samples = max(counts["samples"], 1)
    memory = _meminfo()
    return {
        "seconds": round(wall, 2),
        "samples": counts["samples"],
        "busy_share": round(counts["busy"] / samples, 3),
        "lag_ms": percentiles(lags),
        "top_sites": [{"site": site, "share": round(n / samples, 3)} for site, n in sites.most_common(top)],
        "process_cpu_share": round(cpu / wall, 3) if wall > 0 else None,
        "machine_cpu_share": machine_share,
        "cpus": os.cpu_count(),
        "rss_mib": _rss_mib(),
        "mem_total_mib": memory.get("MemTotal"),
        "mem_available_mib": memory.get("MemAvailable"),
        "open_files": _open_files(),
        "threads": threading.active_count(),
        "loop_tasks": {"before": tasks_before, "after": len(asyncio.all_tasks(loop))},
        **({"connections": tracker.report(top)} if tracker is not None else {}),
        **({"commands": command_tracker.report(top)} if command_tracker is not None else {}),
        **({"profile": (profiler.profile.report(top, cpu, profiler.sampler_cpu_s) if profiler is not None
                        else {"available": False})} if profile else {}),
    }


__all__ = [
    "MAX_SECONDS", "NO_SITE", "CommandTracker", "ConnectionTracker", "Profile", "ThreadProfiler", "classify",
    "command_names", "is_idle_frame", "percentiles", "sample_loop", "thread_cpu_ns", "thread_group", "where",
]
