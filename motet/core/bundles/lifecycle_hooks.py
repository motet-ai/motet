"""
Motet - Bundle Lifecycle Hooks

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-14

Description:
    Runs bundles' ``@motet.on_hibernate`` and ``@motet.on_wake`` hooks
    around the times a worker's process state stops being live. A bundle's
    hooks live in its bundle process, on its own seat; the process manager
    registers a runner (``register_hook_runner``) that runs them there:

    - ``on_hibernate``: before a seat quiesces for a snapshot, and at worker
      shutdown. Close pools, keep-alive sessions and websockets; drop
      secrets cached in memory. A snapshot holds whatever the process holds.
    - ``on_wake``: after the worker's startup bundle load (a Compose or
      Docker start, a blank seat's claim) and after each resume from a
      snapshot, before the worker takes work. Reopen what ``on_hibernate``
      closed.

    Each hook runs with a timeout (``MOTET_BUNDLE_HOOK_TIMEOUT_SECONDS``,
    default 5). A hook that raises or runs past the timeout is reported and
    skipped; it never blocks the hibernate or the wake.

Dependencies:
    - motet.core.utils.env: the timeout setting
    - structlog: hook outcomes

Usage:
    from motet_sdk import motet

    @motet.on_hibernate
    def close_pool() -> None:
        pool.close()

    @motet.on_wake
    def open_pool() -> None:
        pool.open()

    # runtime
    from motet.core.bundles.lifecycle_hooks import HOOK_WAKE, run_bundle_hooks
    run_bundle_hooks(HOOK_WAKE)

Notes:
    - Hooks take no arguments: there is no command context outside a
      command.
    - The report names a hook ``<bundle>:<function>``.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional

import structlog

from motet.core.utils.env import env_float

logger = structlog.get_logger(__name__)

HOOK_HIBERNATE = "on_hibernate"
HOOK_WAKE = "on_wake"
HOOK_KINDS = (HOOK_HIBERNATE, HOOK_WAKE)
TIMEOUT_ENV = "MOTET_BUNDLE_HOOK_TIMEOUT_SECONDS"
DEFAULT_TIMEOUT_SECONDS = 5.0

# Runners for the bundle processes' hooks, each
# ``(kind, timeout_seconds) -> {"ran", "failed", "timed_out"}``.
_runners: List[Callable[[str, Optional[float]], Dict[str, Any]]] = []


def register_hook_runner(runner: Callable[[str, Optional[float]], Dict[str, Any]]) -> None:
    """Add a runner ``run_bundle_hooks`` calls (once per callable)."""
    if runner not in _runners:
        _runners.append(runner)


def hook_timeout_seconds() -> float:
    return max(0.1, env_float(TIMEOUT_ENV, DEFAULT_TIMEOUT_SECONDS))


def run_bundle_hooks(kind: str, *, timeout_seconds: Optional[float] = None) -> Dict[str, Any]:
    """Run every loaded bundle's ``kind`` hooks through the runners, each bounded by the timeout. Never raises.

    Returns ``{"ran": [...], "failed": {name: error}, "timed_out": [...], "seconds": s}``.
    """
    timeout = hook_timeout_seconds() if timeout_seconds is None else timeout_seconds
    report: Dict[str, Any] = {"kind": kind, "ran": [], "failed": {}, "timed_out": []}
    started = time.monotonic()
    for runner in list(_runners):
        try:
            extra = runner(kind, timeout)
        except Exception as exc:  # a runner's failure is reported, never raised
            report["failed"][f"runner:{getattr(runner, '__name__', repr(runner))}"] = f"{type(exc).__name__}: {exc}"
            continue
        report["ran"] += list(extra.get("ran") or [])
        report["timed_out"] += list(extra.get("timed_out") or [])
        report["failed"].update(dict(extra.get("failed") or {}))
    report["seconds"] = round(time.monotonic() - started, 3)
    if report["ran"] or report["failed"] or report["timed_out"]:
        logger.info("bundle_hooks_ran", kind=kind, ran=len(report["ran"]), failed=len(report["failed"]),
                    timed_out=len(report["timed_out"]), seconds=report["seconds"])
    return report


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "HOOK_HIBERNATE",
    "HOOK_KINDS",
    "HOOK_WAKE",
    "TIMEOUT_ENV",
    "register_hook_runner",
    "run_bundle_hooks",
]
