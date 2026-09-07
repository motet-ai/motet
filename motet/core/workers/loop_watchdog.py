"""
Motet - Loop-Lag Watchdog

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-03

Description:
    Detects Taskiq loop stalls from unconverted blocking calls on a command
    portal. A heartbeat task updates a timestamp; a monitor thread dumps the
    loop thread stack when the beat is late, tagged with the running command.

Dependencies:
    - threading / asyncio / sys: heartbeat, monitor, stack dump
    - structlog: command_blocked_loop warning
    - motet.core.config: MOTET_LOOP_WATCHDOG_THRESHOLD_MS

Usage:
    from motet.core.workers.loop_watchdog import (
        start_loop_watchdog,
        stop_loop_watchdog,
        push_running_command,
        pop_running_command,
    )

    await start_loop_watchdog()
    token = push_running_command(command_type="core.tool_execution", command_id="...")
    try:
        run_body()
    finally:
        pop_running_command(token)

Notes:
    - The running-command stack is process-global and lock-protected so the
      monitor thread can read it. Do not use WorkerLocal here.
    - Pop removes the entry for the given token, not the stack top: parked
      commands interleave on the loop, so a parent that resumes and finishes
      must not pop a later command's entry. Attribution of a stall to the
      innermost entry is still best-effort under interleaving; the dumped
      loop stack is the ground truth.
    - Only push while a command portal is open (loop thread). Bundle-thread
      bodies are off the loop; the heartbeat keeps ticking.
    - asyncio debug mode attributes portal stalls to greenback_shim(); this
      watchdog names the command and the next application frame.
    - preferred_pool_type == "process" logs at debug (fork-bound CPU work).
    - The stall threshold is read from Config once per watchdog start and
      cached; the 50 ms monitor tick never constructs the settings model.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import traceback
from types import FrameType
from typing import Any, Dict, List, Optional

import structlog

logger = structlog.get_logger(__name__)

_state_lock = threading.Lock()
_loop_ident: Optional[int] = None
_last_beat_s: float = 0.0
_command_stack: List[Dict[str, Any]] = []
_stall_open: bool = False
_monitor_stop = threading.Event()
_monitor_thread: Optional[threading.Thread] = None
_heartbeat_task: Optional[asyncio.Task[None]] = None
_next_token: int = 0


def push_running_command(
    *,
    command_type: str,
    command_id: str,
    preferred_pool_type: Optional[str] = None,
) -> int:
    """Record the command currently on the Taskiq loop thread.

    Returns a token for ``pop_running_command``. Pop by token, never by
    position: parked commands interleave, so LIFO pops would remove another
    command's entry.
    """
    global _next_token
    with _state_lock:
        _next_token += 1
        token = _next_token
        _command_stack.append(
            {
                "token": token,
                "command_type": command_type,
                "command_id": command_id,
                "preferred_pool_type": preferred_pool_type,
            }
        )
        return token


def pop_running_command(token: int) -> None:
    """Remove the entry pushed with ``token`` (no-op when already gone)."""
    with _state_lock:
        for i in range(len(_command_stack) - 1, -1, -1):
            if _command_stack[i].get("token") == token:
                del _command_stack[i]
                return


def snapshot_running_command() -> Optional[Dict[str, Any]]:
    """Return the innermost running command, or None."""
    with _state_lock:
        if not _command_stack:
            return None
        return dict(_command_stack[-1])


def is_watchdog_loop_thread() -> bool:
    """True when this thread is the Taskiq loop the watchdog heartbeats."""
    with _state_lock:
        return _loop_ident is not None and _loop_ident == threading.get_ident()


def _format_loop_stack(ident: int) -> str:
    frame: Optional[FrameType] = sys._current_frames().get(ident)
    if frame is None:
        return "<loop stack unavailable>"
    skip = {"greenback_shim", "await_", "with_portal_run_sync", "portal_await"}
    lines: List[str] = []
    for filename, lineno, name, text in traceback.extract_stack(frame):
        if name in skip:
            continue
        snippet = (text or "").strip()
        lines.append(f"{filename}:{lineno} in {name} {snippet}".rstrip())
    if not lines:
        return "".join(traceback.format_stack(frame))
    return " | ".join(lines[-8:])


_threshold_s: Optional[float] = None


def _threshold_seconds() -> float:
    """Stall threshold in seconds, read from Config once per watchdog start.

    Cached in a module global: the monitor thread calls this every 50 ms, and
    constructing the Config BaseSettings model on each tick costs real CPU.
    ``start_loop_watchdog`` clears the cache so a restart re-reads the env.
    """
    global _threshold_s
    if _threshold_s is None:
        try:
            from motet.core.config import Config

            ms = int(Config().loop_watchdog_threshold_ms)
        except Exception:
            ms = 400
        _threshold_s = max(ms, 50) / 1000.0
    return _threshold_s


def _check_stall() -> None:
    global _stall_open
    with _state_lock:
        ident = _loop_ident
        last = _last_beat_s
    if ident is None or last <= 0:
        return
    lag_s = time.monotonic() - last
    if lag_s < _threshold_seconds():
        if _stall_open:
            _stall_open = False
        return
    current = snapshot_running_command() or {}
    pool = current.get("preferred_pool_type")
    duration_ms = int(lag_s * 1000)
    stack = _format_loop_stack(ident)
    payload = {
        "command": current.get("command_type") or "unknown",
        "command_id": current.get("command_id") or "unknown",
        "duration_ms": duration_ms,
        "stack": stack,
    }
    if pool == "process":
        logger.debug("command_blocked_loop_process_allowlist", **payload)
        return
    if _stall_open:
        return
    _stall_open = True
    logger.warning("command_blocked_loop", **payload)


async def _heartbeat() -> None:
    global _last_beat_s
    while not _monitor_stop.is_set():
        with _state_lock:
            _last_beat_s = time.monotonic()
        try:
            await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            raise


def _monitor_loop() -> None:
    while not _monitor_stop.wait(0.05):
        try:
            _check_stall()
        except Exception as exc:
            logger.debug("loop_watchdog_check_failed", error=str(exc))


async def start_loop_watchdog() -> None:
    """Start the heartbeat task and monitor thread on this event loop."""
    global _loop_ident, _heartbeat_task, _monitor_thread, _last_beat_s, _stall_open
    global _threshold_s
    stop_loop_watchdog()
    _monitor_stop.clear()
    _threshold_s = None
    with _state_lock:
        _loop_ident = threading.get_ident()
        _last_beat_s = time.monotonic()
        _stall_open = False
    _heartbeat_task = asyncio.create_task(_heartbeat(), name="motet-loop-heartbeat")
    _monitor_thread = threading.Thread(
        target=_monitor_loop, name="motet-loop-watchdog", daemon=True
    )
    _monitor_thread.start()
    logger.info(
        "loop_watchdog_started", threshold_ms=int(_threshold_seconds() * 1000)
    )


def stop_loop_watchdog() -> None:
    """Stop the heartbeat and monitor. Safe to call when not started."""
    global _heartbeat_task, _monitor_thread, _loop_ident
    _monitor_stop.set()
    task = _heartbeat_task
    _heartbeat_task = None
    if task is not None:
        task.cancel()
    thread = _monitor_thread
    _monitor_thread = None
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=1.0)
    with _state_lock:
        _loop_ident = None
        _command_stack.clear()
