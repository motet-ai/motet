"""
Motet - Worker Utils

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Worker identity and pool helpers for Taskiq workers: the worker id
    (``MOTET_WORKER_ID`` or the hostname under its role prefix, ``core_``
    unless it names another role; ``ROLE_PREFIXES``), its validation and
    hostname part,
    detection of the worker pool type (asyncio, threads or fork), and
    ``PLATFORM_TARGET``, the address of the platform role.

Dependencies:
    - os / sys: MOTET_WORKER_POOL and the Taskiq worker command line

Usage:
    from motet.core.workers.worker_utils import detect_worker_pool_type, get_worker_id

    worker_id = get_worker_id()
    pool_type = detect_worker_pool_type()  # "asyncio", "threads" or "fork"

Notes:
    - MOTET_WORKER_POOL accepts asyncio, threads and fork; gevent and
      eventlet (named or monkeypatched) raise RuntimeError.
    - A platform member has its own worker id like any worker; work for the
      platform is addressed to ``PLATFORM_TARGET`` and "am I the platform"
      is ``worker_assignment.is_platform_worker()``.
"""


import importlib
import os
import socket
import sys
from typing import Literal, Optional, Tuple, cast

#: Every worker and seat id starts with the role it serves, and that is all the
#: prefix says: ``core_`` (a worker seat, the ``core`` component), ``media_``,
#: ``bundle_``, ``mcp_`` (an MCP server seat),
#: ``broker_`` (the device broker), ``workspace_``, ``valkey_`` (a tenant's
#: Valkey), and ``platform_`` (a platform member, which is not a seat).
ROLE_PREFIXES: Tuple[str, ...] = (
    "core_", "media_", "bundle_", "mcp_", "broker_", "workspace_", "valkey_", "platform_",
)
CORE_PREFIX = "core_"


def role_prefixed(raw: str, prefix: str = CORE_PREFIX) -> str:
    """``raw`` as a worker id: unchanged when it already names its role, else under ``prefix``."""
    value = str(raw or "").strip()
    if value.startswith(ROLE_PREFIXES):
        return value
    return f"{prefix}{value}"


def get_worker_id() -> str:
    """
    Generate a consistent worker ID that works across containers and processes.

    This function ensures that the same worker ID is used across:
    - Worker registration (tasks.py)
    - Command processing (command_tasks.py)
    - Readiness service interactions
    - Taskiq routing and monitoring

    The id is ``MOTET_WORKER_ID`` (else the hostname) under its role prefix:
    the one it names itself (``platform_a``, ``media_1``), else ``core_``.

    Returns:
        str: Consistent worker ID for this worker instance
    """
    hostname = socket.gethostname()

    # Use environment variable if available (set by Docker Compose)
    raw_worker_id = str(os.environ.get('MOTET_WORKER_ID', hostname) or "").strip()
    if not raw_worker_id:
        raw_worker_id = hostname

    return role_prefixed(raw_worker_id)


# The platform role's address. A command sent to it goes on the role's lane
# streams (``worker.platform`` and ``worker.platform:wake``), which every
# platform member reads in one consumer group; no member's id is ever named.
# Real worker ids carry a role prefix (``ROLE_PREFIXES``), so this
# address cannot be a worker's.
PLATFORM_TARGET = "platform"


def is_valid_worker_id(worker_id: str) -> bool:
    """
    Validate that a worker ID follows the expected format: a role prefix
    from ``ROLE_PREFIXES`` with a name after it.

    Args:
        worker_id: The worker ID to validate

    Returns:
        bool: True if the worker ID is valid, False otherwise
    """
    if not worker_id or not isinstance(worker_id, str):
        return False

    return any(worker_id.startswith(prefix) and len(worker_id) > len(prefix) for prefix in ROLE_PREFIXES)


def extract_hostname_from_worker_id(worker_id: str) -> Optional[str]:
    """
    Extract the hostname portion (the name after the role prefix) from a worker ID.

    Args:
        worker_id: The worker ID (e.g., 'core_hostname123')

    Returns:
        Optional[str]: The hostname portion, or None if invalid format
    """
    if not is_valid_worker_id(worker_id):
        return None

    return worker_id.split("_", 1)[1]


def _raise_if_unsupported_greenlet_pool(name: str) -> None:
    if name in ("eventlet", "gevent"):
        raise RuntimeError(
            f"{name} worker pool is not supported. Taskiq workers use asyncio "
            "and threading primitives. Set MOTET_WORKER_POOL=asyncio, threads, or fork."
        )


def _raise_if_greenlet_monkeypatch() -> None:
    if "eventlet.patcher" in sys.modules:
        try:
            eventlet_patcher = importlib.import_module("eventlet.patcher")
            if eventlet_patcher.is_monkey_patched("socket"):
                raise RuntimeError(
                    "Eventlet monkeypatch is not supported. Taskiq workers use "
                    "asyncio and threading primitives."
                )
        except ImportError:
            pass
    if "gevent.monkey" in sys.modules:
        try:
            gevent_monkey = importlib.import_module("gevent.monkey")
            if gevent_monkey.is_module_patched("socket"):
                raise RuntimeError(
                    "Gevent monkeypatch is not supported. Taskiq workers use "
                    "asyncio and threading primitives."
                )
        except ImportError:
            pass


def detect_worker_pool_type() -> Literal["threads", "fork", "asyncio"]:
    """
    Detect which worker pool type is being used.

    Detection order:
    1. MOTET_WORKER_POOL env var (``asyncio``, ``threads``, ``fork``)
    2. Taskiq worker CLI (asyncio)
    3. Gevent / eventlet monkeypatch (raises)
    4. os.fork capability (Unix default when nothing above matches)

    Returns:
        ``asyncio``, ``threads``, or ``fork``

    Raises:
        RuntimeError: If gevent or eventlet is requested or monkeypatched.
    """
    env_val = os.environ.get("MOTET_WORKER_POOL", "").strip().lower()
    if env_val:
        _raise_if_unsupported_greenlet_pool(env_val)
        if env_val in ("asyncio", "threads", "fork"):
            return cast(Literal["threads", "fork", "asyncio"], env_val)

    if any("taskiq" in arg for arg in sys.argv):
        return "asyncio"

    _raise_if_greenlet_monkeypatch()

    if hasattr(os, "fork"):
        return "fork"

    return "threads"


