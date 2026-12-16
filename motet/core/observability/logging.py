"""
Motet - Logging Configuration

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    Logging configuration system for the Motet distributed framework.
    Provides structured logging with JSON output and context management.
    ``setup_console_logging`` is the human-readable variant for processes
    whose output is a console (a Firecracker seat, the MCP instance
    manager); it can leave out ``PER_OPERATION_DEBUG_EVENTS``, the debug
    lines written once per encrypt, registry entry or health tick, which a
    serial console cannot keep up with. ``set_console_level`` raises or
    lowers that console's level after setup, for loggers already made too
    (a seat's wake carries the level its host sets).

Dependencies:
    - structlog: Structured logging framework
    - logging: Standard Python logging
    - contextvars: Context variable management
    - motet.log_safety: the redacting renderers both chains end in

Usage:
    from motet.core.observability.logging import (
        PER_OPERATION_DEBUG_EVENTS, setup_console_logging, setup_logging,
    )

    setup_logging("INFO")
    setup_console_logging("DEBUG", quiet_events=PER_OPERATION_DEBUG_EVENTS)
    set_console_level("WARNING")   # later: drops info and debug from every logger

Notes:
    - Provides structured JSON logging
    - Includes context variable support
    - Supports log level configuration via environment
    - Integrates with distributed architecture
    - Tracebacks carry frames and the exception, never local variables, and
      every rendered line passes ``motet.log_safety.redact_secrets`` (a URL's
      password shows as ``***``). ``setup_logging`` puts the traceback text in
      the JSON line's ``exception`` field; ``logger.exception`` sets it.
    - The quiet-events filter runs first in the console chain and drops only
      at debug, so an ``info`` or ``error`` line of the same event prints
    - The console chain's first step is a level floor (``set_console_level``).
      ``cache_logger_on_first_use`` keeps a logger's filtering level from when
      it was first used, so a later ``structlog.configure`` would not reach
      it; the floor is read on every event, and the root stdlib logger moves
      with it
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable, Iterable, MutableMapping

import structlog
from structlog.contextvars import merge_contextvars

from motet.log_safety import RedactingRenderer, console_renderer

# Debug events logged once per operation (an envelope encrypt or decrypt, a
# registry entry, a command metadata write) or per health tick. Counted on a
# seat's console in the 2026-10-11 bench, they were most of its lines.
PER_OPERATION_DEBUG_EVENTS = frozenset({
    # envelope crypto: three lines per encrypt or decrypt
    "Tenant key retrieved from cache",
    "DEK wrapped successfully",
    "DEK unwrapped successfully",
    "envelope_encrypt_bytes_success",
    "envelope_decrypt_bytes_success",
    "Payload encrypted via envelope",
    "Payload decrypted via envelope",
    # registries: one line per entry, every bundle load on a claim
    "registry_item_registered",
    "Registered command data class",
    "Registered command type",
    # the worker health tick: ten lines each time
    "Using cached worker context",
    "worker_tools_updated",
    "Creating WorkerExecutor",
    "Created ThreadPoolExecutor",
    "WorkerExecutor shutdown",
    "Using worker concurrency for single-process pool",
    "Process health check completed",
    "Worker utilization data stored",
    "Circuit breaker states updated from health metrics",
    "Circuit breaker states updated",
    # routing, fan-out, readiness and the event bus: one line per command, publish or heartbeat
    "event_bus_published",
    "safe_publish_start",
    "safe_publish_success",
    "gather_command_chunked_dispatch_start",
    "gather_command_dispatched_waiting",
    "map_command_chunked_dispatch_start",
    "map_command_waiting_for_completion",
    "gather_command_child_routed",
    "map_command_child_routed",
    "worker_active_commands_adjusted",
    "worker_heartbeat_state_updated",
    "worker_info_store_start",
    "worker_info_store_success",
    "worker_info_store_ttl_set",
    "worker_readiness_get_all_workers_members",
    "worker_readiness_set_stale_entries_removed",
    "worker_router_avoid_worker_ids_excluded",
    "worker_router_filter_after_circuit_breaker",
    "worker_router_filter_after_lifecycle",
    "worker_router_filter_after_pool_preference",
    "worker_router_filter_after_readiness",
    "worker_router_filter_after_targeting",
    "worker_router_filter_after_tenant_domain",
    "worker_router_filter_start",
    "worker_router_filter_trace",
    "worker_router_get_all_workers_result",
    "worker_router_pool_type_preference_applied",
    "worker_router_preferred_workers_found",
    "worker_communicator_result_rehydrated",
})


def _drop_debug_events(
    events: frozenset,
) -> Callable[[Any, str, MutableMapping[str, Any]], MutableMapping[str, Any]]:
    def drop(_logger: Any, method_name: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
        if method_name == "debug" and event_dict.get("event") in events:
            raise structlog.DropEvent
        return event_dict

    return drop


# The console's level floor, read on every event by ``_console_floor``: a
# list so ``set_console_level`` changes it for loggers already cached.
_CONSOLE_FLOOR = [logging.NOTSET]
_METHOD_LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "msg": logging.INFO, "warning": logging.WARNING,
                  "warn": logging.WARNING, "error": logging.ERROR, "exception": logging.ERROR,
                  "critical": logging.CRITICAL, "fatal": logging.CRITICAL}


def _console_floor(_logger: Any, method_name: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    if _METHOD_LEVELS.get(method_name, logging.INFO) < _CONSOLE_FLOOR[0]:
        raise structlog.DropEvent
    return event_dict


def set_console_level(log_level: str) -> None:
    """Move the console's level after ``setup_console_logging``: events below it are dropped from every logger.

    The root stdlib logger moves with it (never below INFO, as at setup). An
    unknown name is refused, never read as a default.
    """
    level = logging.getLevelName(str(log_level).strip().upper())
    if not isinstance(level, int):
        raise ValueError(f"unknown log level {log_level!r}")
    _CONSOLE_FLOOR[0] = level
    logging.getLogger().setLevel(max(level, logging.INFO))


def setup_logging(log_level: str | None = None) -> None:
    level_name = (log_level or os.getenv("MOTET_LOG_LEVEL") or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(format="%(message)s", level=level)
    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            merge_contextvars,
            structlog.processors.StackInfoRenderer(),
            structlog.dev.set_exc_info,
            structlog.processors.format_exc_info,
            RedactingRenderer(structlog.processors.JSONRenderer()),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        cache_logger_on_first_use=True,
    )



def setup_console_logging(
    log_level: str | None = None,
    *,
    quiet_events: Iterable[str] = (),
) -> None:
    """Human-readable console output with plain tracebacks.

    structlog's *unconfigured* default is ``ConsoleRenderer`` with Rich
    pretty tracebacks (source context, syntax highlighting, and every frame's
    locals) whenever ``rich`` is importable. That rendering runs on the
    calling thread: on the Firecracker manager guest it held the event loop
    for 60-76 s per logged exception (measured with the guest loop watchdog),
    which is what turned one failed HTTP probe into every child's handshake
    timing out. Locals can also print secrets. Same fields as the default
    renderer, no Rich, the line redacted; use this wherever a process logs
    to a console and JSON is not wanted.

    ``quiet_events``: debug events left off this console (``event`` names;
    other levels of the same event still print).
    """
    level_name = (log_level or os.getenv("MOTET_LOG_LEVEL") or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    # The level applies to structlog. Stdlib loggers (ours and every
    # third-party library's) never go below INFO here: DEBUG from redis,
    # asyncio, botocore and friends is noise on a serial console.
    logging.basicConfig(format="%(message)s", level=max(level, logging.INFO))
    quiet = frozenset(quiet_events)
    _CONSOLE_FLOOR[0] = logging.NOTSET
    structlog.configure(
        processors=[
            _console_floor,
            *([_drop_debug_events(quiet)] if quiet else []),
            merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.StackInfoRenderer(),
            structlog.dev.set_exc_info,
            structlog.processors.TimeStamper(fmt="%Y-%m-%d %H:%M:%S"),
            console_renderer(colors=False),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        cache_logger_on_first_use=True,
    )


__all__ = ["PER_OPERATION_DEBUG_EVENTS", "set_console_level", "setup_console_logging", "setup_logging"]


