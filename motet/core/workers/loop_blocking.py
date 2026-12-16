"""
Motet - Blocking Valkey calls on a worker's loop, by call site

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-18

Description:
    A worker has one event loop. A command's sequential code yields it
    only when its Valkey calls go through a portal-aware client; a call on
    a blocking client holds the loop, and every other command on the
    worker, for as long as the call waits. The loop watchdog
    (``loop_watchdog``) reports a stall once it is long, and one stall's
    stack. It does not see the many short waits that add up, and a stack
    that ends inside the Valkey library does not name who called.

    This module is the diagnostic for that, off unless
    ``MOTET_LOOP_BLOCKING_TRACE`` is set. When on, it times every wait the
    blocking Valkey client makes on the worker's loop thread (a connect,
    and each wait for a reply), finds the line of Motet's own code that
    made the call, and adds the wait to that line's totals. Every few
    seconds it logs one ``loop_blocking_valkey`` line per call site: how
    many waits, their total and longest, the commands sent and the Valkey
    instances they went to. A run under load then lists every call on the
    path that still blocks, largest first.

    ``app_site`` is the rule for "the line of Motet's own code", which the
    watchdog's stall line uses too (its ``caller``).

Dependencies:
    - redis (redis-py): the blocking connection whose ``connect`` and
      ``read_response`` are timed, and whose ``send_command`` and
      ``send_packed_command`` name the command a wait is for
    - motet.core.workers.loop_watchdog: which thread is the worker's loop
    - motet.core.config: ``loop_blocking_trace``
    - structlog: the ``loop_blocking_valkey`` lines

Usage:
    from motet.core.workers import loop_blocking

    loop_blocking.install_if_enabled()     # at worker start, after the watchdog knows the loop thread
    loop_blocking.flush_if_due()           # from any thread, every tick
    loop_blocking.snapshot()               # {"tenant.py:2431 in _ensure_shared_bundles": {"calls": 30, ...}}

Notes:
    - A wait is recorded only on the worker's loop thread. A blocking call
      on a thread of its own (the roster publisher, a bundle command's
      thread, the API) holds no loop and is not counted.
    - A wait inside another recorded wait (the replies a connect reads) is
      counted once, as the outer one.
    - The async client's connections are another class and are never
      timed: an awaited call does not hold the loop.
    - Timing a wait walks the Python stack for its caller, a few
      microseconds a call. It is a diagnostic to switch on for a measured
      run, not a setting to leave on.
    - No key, argument or value is recorded: a command's name and the
      instance's host and port only.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import structlog

logger = structlog.get_logger(__name__)

#: How often the totals are logged and cleared.
FLUSH_SECONDS = 5.0
#: The most call sites one flush logs, largest total first.
MAX_SITES = 40
#: The most command names and instances kept for one call site.
MAX_NAMES = 6
#: What a wait is named when its commands went out together, as a pipeline's or a transaction's do.
PIPELINE = "PIPELINE"
#: How far up the stack the caller is looked for.
MAX_FRAMES = 80
#: Motet's own files that pass a Valkey call along and are never the caller.
PASS_THROUGH_FILES: Tuple[str, ...] = (
    "/motet/core/workers/loop_blocking.py", "/motet/core/workers/loop_watchdog.py",
    "/motet/core/workers/sync_portal.py", "/motet/core/distributed/plane_router.py",
    "/motet/core/distributed/redis_manager.py", "/motet/core/distributed/glide_backend.py",
    "/motet/core/distributed/redis_helpers.py",
)

_BACKSLASH = chr(92)

_lock = threading.Lock()
_local = threading.local()
_installed = False
_sites: Dict[str, Dict[str, Any]] = {}
_window_started = 0.0


def is_app_file(filename: str) -> bool:
    """Whether ``filename`` is Motet's own code and not one of the files that only pass a Valkey call along."""
    name = filename.replace(_BACKSLASH, "/")
    return "/motet/" in name and "/site-packages/" not in name and not name.endswith(PASS_THROUGH_FILES)


def app_site(frames: Iterable[Tuple[str, int, str]]) -> Tuple[str, str]:
    """The line of Motet's own code that made a call, and the line that called it: ``(site, via)``.

    ``frames`` is ``(filename, lineno, function)`` from the innermost
    frame outward. A site reads ``tenant.py:2431 in _ensure_shared_bundles``;
    ``("", "")`` when no frame is Motet's own.
    """
    found: List[str] = []
    for filename, lineno, name in frames:
        if is_app_file(filename):
            found.append(f"{filename.replace(_BACKSLASH, '/').rsplit('/', 1)[-1]}:{lineno} in {name}")
            if len(found) == 2:
                break
    return (found[0] if found else "", found[1] if len(found) > 1 else "")


def _calling_frames(depth: int) -> List[Tuple[str, int, str]]:
    frames: List[Tuple[str, int, str]] = []
    frame = sys._getframe(depth)
    while frame is not None and len(frames) < MAX_FRAMES:
        frames.append((frame.f_code.co_filename, frame.f_lineno, frame.f_code.co_name))
        frame = frame.f_back  # type: ignore[assignment]
    return frames


def record(kind: str, seconds: float, *, command: str = "", target: str = "",
           frames: Optional[Sequence[Tuple[str, int, str]]] = None) -> None:
    """Add one wait on the loop to its call site's totals. ``kind`` is ``connect`` or ``reply``."""
    site, via = app_site(_calling_frames(2) if frames is None else frames)
    site = site or "(no Motet frame)"
    now = time.monotonic()
    global _window_started
    with _lock:
        if not _sites:
            _window_started = now
        entry = _sites.get(site)
        if entry is None:
            entry = _sites[site] = {"via": via, "calls": 0, "total_s": 0.0, "max_s": 0.0, "commands": [],
                                    "targets": []}
        entry["calls"] += 1
        entry["total_s"] += seconds
        entry["max_s"] = max(entry["max_s"], seconds)
        for held, value in ((entry["commands"], "CONNECT" if kind == "connect" else command), (entry["targets"], target)):
            if value and value not in held and len(held) < MAX_NAMES:
                held.append(value)


def snapshot() -> Dict[str, Dict[str, Any]]:
    """The totals since the last flush, by call site: ``calls``, ``total_ms``, ``max_ms``, ``commands``,
    ``targets`` and ``via``."""
    with _lock:
        return {site: {"via": e["via"], "calls": e["calls"], "total_ms": round(e["total_s"] * 1000, 1),
                       "max_ms": round(e["max_s"] * 1000, 1), "commands": list(e["commands"]),
                       "targets": list(e["targets"])}
                for site, e in _sites.items()}


def flush() -> int:
    """Log one ``loop_blocking_valkey`` line per call site, largest total first, and clear the totals; the number
    of sites logged."""
    global _window_started
    now = time.monotonic()
    with _lock:
        held, started = dict(_sites), _window_started
        _sites.clear()
        _window_started = 0.0
    if not held:
        return 0
    window = round(max(0.0, now - started), 1)
    ranked = sorted(held.items(), key=lambda item: item[1]["total_s"], reverse=True)
    for site, e in ranked[:MAX_SITES]:
        logger.info("loop_blocking_valkey", site=site, via=e["via"], calls=e["calls"],
                    total_ms=round(e["total_s"] * 1000, 1), max_ms=round(e["max_s"] * 1000, 1),
                    commands=list(e["commands"]), targets=list(e["targets"]), window_s=window)
    if len(ranked) > MAX_SITES:
        rest = ranked[MAX_SITES:]
        logger.info("loop_blocking_valkey_more", sites=len(rest), calls=sum(e["calls"] for _s, e in rest),
                    total_ms=round(sum(e["total_s"] for _s, e in rest) * 1000, 1), window_s=window)
    return min(len(ranked), MAX_SITES)


def flush_if_due() -> int:
    """``flush`` when totals have been held for ``FLUSH_SECONDS``; 0 otherwise. Cheap when nothing is held."""
    with _lock:
        due = bool(_sites) and time.monotonic() - _window_started >= FLUSH_SECONDS
    return flush() if due else 0


def _on_loop() -> bool:
    from motet.core.workers.loop_watchdog import is_watchdog_loop_thread

    return is_watchdog_loop_thread()


def _timed(kind: str, original: Callable[..., Any]) -> Callable[..., Any]:
    """``original`` (a blocking connection's ``connect`` or ``read_response``), timed when it runs on the loop."""

    def timed(self: Any, *args: Any, **kwargs: Any) -> Any:
        if getattr(_local, "inside", False) or not _on_loop():
            return original(self, *args, **kwargs)
        _local.inside = True
        started = time.monotonic()
        try:
            return original(self, *args, **kwargs)
        finally:
            _local.inside = False
            record(kind, time.monotonic() - started, command=str(getattr(_local, "command", "") or ""),
                   target=f"{getattr(self, 'host', '') or 'socket'}:{getattr(self, 'port', '') or ''}".rstrip(":"))

    timed.__name__ = getattr(original, "__name__", kind)
    timed.__wrapped__ = original  # type: ignore[attr-defined]
    return timed


def _named(original: Callable[..., Any]) -> Callable[..., Any]:
    """``send_command``, remembering the command's name for the wait that follows; nothing else of it is kept."""

    def send_command(self: Any, *args: Any, **kwargs: Any) -> Any:
        if args:
            _local.command = str(args[0])[:32]
        _local.naming = True
        try:
            return original(self, *args, **kwargs)
        finally:
            _local.naming = False

    send_command.__wrapped__ = original  # type: ignore[attr-defined]
    return send_command


def _packed(original: Callable[..., Any]) -> Callable[..., Any]:
    """``send_packed_command``: what is sent packed and not through ``send_command`` is a pipeline's commands."""

    def send_packed_command(self: Any, *args: Any, **kwargs: Any) -> Any:
        if not getattr(_local, "naming", False):
            _local.command = PIPELINE
        return original(self, *args, **kwargs)

    send_packed_command.__wrapped__ = original  # type: ignore[attr-defined]
    return send_packed_command


def install(connection_class: Any = None) -> bool:
    """Time the blocking Valkey connection's waits; False when it already is.

    ``connection_class`` is redis-py's blocking ``AbstractConnection``
    unless a test names another.
    """
    global _installed
    if connection_class is None:
        if _installed:
            return False
        from redis.connection import AbstractConnection

        connection_class = AbstractConnection
        _installed = True
    elif getattr(connection_class.connect, "__wrapped__", None) is not None:
        return False
    connection_class.connect = _timed("connect", connection_class.connect)
    connection_class.read_response = _timed("reply", connection_class.read_response)
    connection_class.send_command = _named(connection_class.send_command)
    if getattr(connection_class, "send_packed_command", None) is not None:
        connection_class.send_packed_command = _packed(connection_class.send_packed_command)
    logger.warning("loop_blocking_trace_on", flush_seconds=FLUSH_SECONDS)
    return True


def install_if_enabled() -> bool:
    """``install`` when the process's settings ask for it (``MOTET_LOOP_BLOCKING_TRACE``); False otherwise."""
    from motet.core.config import get_config

    if not bool(getattr(get_config(), "loop_blocking_trace", False)):
        return False
    return install()


def installed() -> bool:
    """Whether the blocking connection's waits are being timed in this process."""
    return _installed


__all__ = ["FLUSH_SECONDS", "app_site", "flush", "flush_if_due", "install", "install_if_enabled", "installed",
           "is_app_file", "record", "snapshot"]
