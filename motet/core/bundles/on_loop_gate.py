"""
Motet - on_loop Blocking-Call Gate

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-02

Description:
    Runs a callable under BlockBuster so ``on_loop=True`` bundle commands
    and tools fail the test harness when they block the event loop.

Dependencies:
    - blockbuster: patches blocking stdlib calls to raise on the loop
    - asyncio: drive the callable on a running loop

Usage:
    from motet.core.bundles.on_loop_gate import run_on_loop_check

    def body() -> None:
        import time
        time.sleep(0.01)

    run_on_loop_check(body)  # raises if BlockBuster is installed

Notes:
    - Bundle test harness only. Not used at worker runtime.
    - Install blockbuster in the test image / local unit env.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, TypeVar

_T = TypeVar("_T")


def run_on_loop_check(fn: Callable[[], _T]) -> _T:
    """Run ``fn`` on an event loop with BlockBuster active.

    Raises ``RuntimeError`` if blockbuster is not installed. A blocking
    stdlib call raises from BlockBuster (typically ``BlockingError``).
    """
    try:
        from blockbuster import BlockBuster
    except ImportError as exc:
        raise RuntimeError(
            "blockbuster is required for on_loop checks; install it in the test environment"
        ) from exc

    async def _run() -> _T:
        activator = BlockBuster()
        entered = activator.activate() if hasattr(activator, "activate") else activator
        if hasattr(entered, "__enter__"):
            entered.__enter__()
        try:
            return fn()
        finally:
            if hasattr(entered, "__exit__"):
                entered.__exit__(None, None, None)
            elif hasattr(activator, "deactivate"):
                activator.deactivate()

    return asyncio.run(_run())
