"""
Motet - Device notices: a desktop notification for the person at this machine

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    ``notify_person`` shows the broker's ``notify`` as a desktop
    notification: a command of the person's waits for their approval and
    no client of theirs is showing it. macOS uses ``osascript``
    (``display notification``), Linux ``notify-send`` when it is installed;
    elsewhere, or when the program fails, the notice is logged and dropped.
    A notice is a convenience: it never fails a call or the link.

Dependencies:
    - asyncio (stdlib): the notifier as a subprocess, bounded by a timeout
    - structlog: what was shown, or why not

Usage:
    from motet_device.notices import notify_person

    await notify_person("Motet: approve a command", "git push origin main on this Mac")

Notes:
    - The text reaches the notifier as arguments, never inside a script, so
      nothing in it is run.
"""

from __future__ import annotations

import asyncio
import platform
import shutil
from typing import List, Optional

import structlog

logger = structlog.get_logger(__name__)

NOTIFY_TIMEOUT_SECONDS = 5.0
_OSASCRIPT = ("on run argv", "display notification (item 2 of argv) with title (item 1 of argv)", "end run")


def notifier_argv(title: str, body: str, system: Optional[str] = None) -> Optional[List[str]]:
    """The program that shows a notification on ``system`` (``platform.system()``), or None when there is none."""
    system = system or platform.system()
    if system == "Darwin":
        script: List[str] = []
        for line in _OSASCRIPT:
            script += ["-e", line]
        return ["/usr/bin/osascript", *script, title, body]
    if system == "Linux":
        found = shutil.which("notify-send")
        return [found, "--app-name=Motet", title, body] if found else None
    return None


async def notify_person(title: str, body: str) -> None:
    """Show a desktop notification; logged and dropped when this machine cannot show one."""
    argv = notifier_argv(title, body)
    if argv is None:
        logger.info("device_notice_not_shown", reason="no notifier on this machine", title=title)
        return
    try:
        process = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.DEVNULL,
                                                       stderr=asyncio.subprocess.PIPE)
    except OSError as exc:
        logger.warning("device_notice_failed", title=title, error=str(exc), error_type=type(exc).__name__)
        return
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), NOTIFY_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        logger.warning("device_notice_failed", title=title, error=f"the notifier took over {NOTIFY_TIMEOUT_SECONDS} s")
        return
    if process.returncode != 0:
        logger.warning("device_notice_failed", title=title, returncode=process.returncode,
                       error=stderr.decode("utf-8", errors="replace").strip()[:300])
        return
    logger.info("device_notice_shown", title=title)


__all__ = ["NOTIFY_TIMEOUT_SECONDS", "notifier_argv", "notify_person"]
