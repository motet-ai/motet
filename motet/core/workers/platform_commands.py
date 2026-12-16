"""
Motet - Platform Command Check

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    The command types only the platform worker runs (seat lifecycle and
    bundle deployment), and the check that this process has them all
    registered. The platform worker runs the check at boot and on every
    status row (``platform_member.publish_status``, every 2 s), so a member
    that lost a platform command shows on ``/health``, ``/metrics`` and in
    routing within seconds instead of when a tenant first waits on it.

    ``check_platform_commands`` imports the command modules (a module that
    failed is tried again), compares the registry with ``PLATFORM_COMMANDS``
    and logs ``platform_commands_missing`` at error when a command is
    missing: when it first goes missing, when the missing set changes, and
    once a minute while it stays missing. A check that finds them all again
    logs ``platform_commands_restored``.

    ``registry_report`` is what the unknown-command answer and the error
    lines carry: the registry's size, this process's boot id and start
    time, the command modules that failed to import, and the platform
    commands missing.

Dependencies:
    - motet.core.commands.command_type_registry: the registered command types
    - motet.core.commands.command_modules: the module imports and their failures
    - motet.core.workers.concurrency_primitives: WorkerLock around the check's state

Usage:
    from motet.core.workers.platform_commands import (
        PLATFORM_COMMANDS, check_platform_commands, registry_report,
    )

    status = check_platform_commands(worker_id="platform")
    status["commands_ok"], status["missing_commands"]

    report = registry_report()  # registry_size, boot_id, import_failures, missing_platform_commands

Notes:
    - ``PLATFORM_COMMANDS`` is the ``platform`` component's name table in
      ``motet.core.workers.components``; a new platform command is added
      there.
    - The boot id is per process (a new one after a fork or a Taskiq
      respawn), so a log line tells which life of a worker answered.
    - A missing platform command usually needs a restart: a module that
      fails because a loaded module predates the code on disk cannot load
      in this process (``command_modules``, ``stale_module_suspected``).
"""

from __future__ import annotations

import os
import time
import uuid
from typing import Any, Dict, List, Optional

import structlog

from motet.core.workers.components import PLATFORM_COMMANDS
from motet.core.workers.concurrency_primitives import WorkerLock

logger = structlog.get_logger(__name__)

# While commands stay missing, the error line repeats this often.
MISSING_LOG_EVERY_S = 60.0

_BOOT: Dict[str, Any] = {}
_STATE: Dict[str, Any] = {"missing": (), "logged_at": 0.0}
_STATE_LOCK = WorkerLock()


def boot_id() -> str:
    """This process's boot id (a new one in every process, a forked child included)."""
    pid = os.getpid()
    if _BOOT.get("pid") != pid:
        _BOOT.update(pid=pid, id=uuid.uuid4().hex[:12])
    return str(_BOOT["id"])


def missing_platform_commands() -> List[str]:
    """The platform command types this process has not registered."""
    from motet.core.commands.command_type_registry import command_type_registry

    registered = set(command_type_registry.get_command_types())
    return sorted(PLATFORM_COMMANDS - registered)


def registry_report(command_type: Optional[str] = None) -> Dict[str, Any]:
    """What an unknown-command or missing-command line carries about this process's registry."""
    from motet.core.commands.command_modules import import_failures, process_started_at
    from motet.core.commands.command_type_registry import command_type_registry

    report: Dict[str, Any] = {
        "registry_size": len(command_type_registry.get_command_types()),
        "boot_id": boot_id(),
        "pid": os.getpid(),
        "process_started_at": round(process_started_at(), 3),
        "import_failures": {module: row.get("error") for module, row in import_failures().items()},
        "missing_platform_commands": missing_platform_commands(),
    }
    if command_type is not None:
        report["platform_command"] = command_type in PLATFORM_COMMANDS
    return report


def check_platform_commands(*, worker_id: str = "", now: Optional[float] = None) -> Dict[str, Any]:
    """Import the command modules, then say whether every platform command is registered.

    Returns ``commands_ok``, ``missing_commands``, ``registry_size`` and
    ``boot_id`` (the fields the platform member's status row carries).
    Logs at error while commands are missing (see the module notes).
    """
    from motet.core.commands.distributed import DistributedCommand

    DistributedCommand._ensure_commands_registered()
    report = registry_report()
    missing = tuple(report["missing_platform_commands"])
    now = time.time() if now is None else now
    with _STATE_LOCK:
        previous = tuple(_STATE["missing"])
        due = bool(missing) and (missing != previous or now - float(_STATE["logged_at"]) >= MISSING_LOG_EVERY_S)
        _STATE["missing"] = missing
        if due:
            _STATE["logged_at"] = now
    if due:
        logger.error(
            "platform_commands_missing",
            worker_id=worker_id,
            missing_commands=list(missing),
            registry_size=report["registry_size"],
            boot_id=report["boot_id"],
            pid=report["pid"],
            process_started_at=report["process_started_at"],
            import_failures=report["import_failures"],
            remedy="restart the platform worker; it answers these commands with UnknownCommandTypeError until then",
        )
    elif previous and not missing:
        logger.info("platform_commands_restored", worker_id=worker_id, boot_id=report["boot_id"],
                    previously_missing=list(previous), registry_size=report["registry_size"])
    return {
        "commands_ok": not missing,
        "missing_commands": list(missing),
        "registry_size": report["registry_size"],
        "boot_id": report["boot_id"],
    }


__all__ = [
    "MISSING_LOG_EVERY_S", "PLATFORM_COMMANDS", "boot_id", "check_platform_commands",
    "missing_platform_commands", "registry_report",
]
