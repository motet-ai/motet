"""
Motet - Command Modules

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    The modules whose import registers the runtime's own command types, and
    the one loop that imports them. Each module is imported on its own, so a
    module that fails to import costs only its own commands: the modules
    after it in the list still register. A failure is logged at error once
    per module and error text (``command_module_import_failed``) and kept in
    a per-process record (``import_failures``) that the platform worker's
    command check and the unknown-command answer report. A module that
    imports again after a failure is logged (``command_module_import_recovered``)
    and leaves the record.

    ``CannotImportName`` failures name the module the missing name was looked
    up in. When that module is already loaded in this process and its file
    on disk is newer than the process, the code changed under the running
    worker: the loaded module is older than the one importing from it, and
    no retry in this process can succeed. The log line says so
    (``stale_module_suspected``) and the fix is a restart of the process.

Dependencies:
    - importlib: one import per module
    - structlog: the failure and recovery lines
    - motet.core.workers.concurrency_primitives: WorkerLock around the record

Usage:
    from motet.core.commands.command_modules import import_command_modules, import_failures

    import_command_modules()   # what DistributedCommand._ensure_commands_registered() runs
    failures = import_failures()  # {"motet.core.commands.builtin.model": {"error": ..., ...}}

Notes:
    - ``MOTET_TEST_COMMAND_MODULES`` adds modules only a test stack sets
      (``tests/fixtures/commands``); production registers none of them.
    - ``COMMAND_MODULES`` is the only thing that registers these command
      types: an unlisted module is an unregistered command, and workers
      reject it at runtime with "Unknown command type". Add a new command
      module here.
    - Importing a module that is already loaded is a dictionary lookup, so
      the loop is cheap on every call once everything has loaded; a module
      that failed is tried again on the next call.
    - ``process_started_at`` is when this process started (Linux ``/proc``),
      or when this module was first imported elsewhere.
"""

from __future__ import annotations

import importlib
import os
import sys
import time
from typing import Any, Dict, Optional, Tuple

import structlog

from motet.core.workers.concurrency_primitives import WorkerLock

logger = structlog.get_logger(__name__)

COMMAND_MODULES: Tuple[str, ...] = (
    "motet.core.commands.builtin.agents",
    "motet.core.commands.builtin.artifacts",
    "motet.core.commands.builtin.conversation",
    "motet.core.commands.builtin.admin_read",
    "motet.core.commands.builtin.conversation_shelf",
    "motet.core.commands.builtin.conversation_analysis",
    "motet.core.commands.builtin.derivation",
    "motet.core.commands.builtin.devices",
    "motet.core.commands.builtin.diagnostics",
    "motet.core.commands.builtin.event_handler",
    "motet.core.commands.builtin.memory",
    "motet.core.commands.builtin.memory_extraction",
    "motet.core.commands.builtin.model",
    "motet.core.commands.builtin.previews",
    "motet.core.commands.builtin.rag",
    "motet.core.commands.builtin.schedule",
    "motet.core.commands.builtin.sync_user_workflow",
    "motet.core.commands.builtin.tenancy",
    "motet.core.commands.builtin.tool",
    "motet.core.commands.builtin.transform",
    "motet.core.commands.builtin.worker_lifecycle",
    "motet.core.commands.builtin.workflow",
    # gather / dispatch / map
    "motet.core.commands.concurrency",
    # agent_turn, resume_agent_turn, the phase commands
    "motet.core.orchestration.turn",
    # agent_loop stays a worker command so core.spawn_agents sub-agents run on separate workers
    "motet.core.reasoning.react",
    # bundle deploy and hot reload
    "motet.core.bundles.bundle_reload",
    "motet.core.bundles.deploy",
    "motet.core.bundles.skills_import",
)

_FAILURES: Dict[str, Dict[str, Any]] = {}
_FAILURES_LOCK = WorkerLock()
_IMPORTED_AT = time.time()


def process_started_at() -> float:
    """When this process started: ``/proc/self``'s time on Linux, else when this module was imported."""
    try:
        return os.stat(f"/proc/{os.getpid()}").st_ctime
    except OSError:
        return _IMPORTED_AT


def _stale_module(exc: BaseException) -> Optional[Dict[str, Any]]:
    """For "cannot import name X from M": M is loaded here and its file is newer than this process."""
    if not isinstance(exc, ImportError) or "cannot import name" not in str(exc):
        return None
    source = getattr(exc, "name", None)
    loaded = sys.modules.get(source) if source else None
    path = getattr(loaded, "__file__", None) or getattr(exc, "path", None)
    if loaded is None or not path:
        return None
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return None
    started = process_started_at()
    if mtime <= started:
        return None
    return {"module": source, "file_modified_at": round(mtime, 3), "process_started_at": round(started, 3)}


def _record_failure(module: str, exc: BaseException) -> None:
    error = f"{type(exc).__name__}: {exc}"
    stale = _stale_module(exc)
    with _FAILURES_LOCK:
        previous = _FAILURES.get(module)
        first = previous is None or previous.get("error") != error
        _FAILURES[module] = {
            "error": error,
            "error_type": type(exc).__name__,
            "first_failed_at": previous["first_failed_at"] if previous and not first else time.time(),
            "stale_module": stale,
        }
    if first:
        logger.error(
            "command_module_import_failed",
            module=module,
            error=str(exc),
            error_type=type(exc).__name__,
            stale_module_suspected=stale is not None,
            stale_module=stale,
            remedy=("code changed under this running process: restart it" if stale else None),
            exc_info=True,
        )


def _record_success(module: str) -> None:
    with _FAILURES_LOCK:
        previous = _FAILURES.pop(module, None)
    if previous is not None:
        logger.info("command_module_import_recovered", module=module, previous_error=previous.get("error"))


# Extra command modules a test stack loads (comma-separated module names); a
# production process never sets it, so test commands are never registered there.
ENV_TEST_COMMAND_MODULES = "MOTET_TEST_COMMAND_MODULES"


def _test_command_modules() -> Tuple[str, ...]:
    raw = os.getenv(ENV_TEST_COMMAND_MODULES) or ""
    return tuple(m.strip() for m in raw.split(",") if m.strip())


def import_command_modules() -> Dict[str, Dict[str, Any]]:
    """Import every command module on its own; return the modules that failed (``import_failures()``).

    The modules ``MOTET_TEST_COMMAND_MODULES`` names are imported after the
    runtime's own (the test stack's echo commands).
    """
    for module in COMMAND_MODULES + _test_command_modules():
        try:
            importlib.import_module(module)
        except Exception as exc:
            # Recorded and logged at error; the other modules still register.
            _record_failure(module, exc)
        else:
            _record_success(module)
    return import_failures()


def import_failures() -> Dict[str, Dict[str, Any]]:
    """The command modules that failed their last import in this process, with the error."""
    with _FAILURES_LOCK:
        return {module: dict(row) for module, row in _FAILURES.items()}


__all__ = ["COMMAND_MODULES", "import_command_modules", "import_failures", "process_started_at"]
