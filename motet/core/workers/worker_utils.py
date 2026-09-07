"""
Motet - Worker Utils

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-02

Description:
    Worker utils for the Motet distributed framework.

Dependencies:
    - typing: Type hints and annotations
    - Base interfaces and implementations

Usage:
    from motet.core.workers.worker_utils import WorkerUtils

Notes:
    - Provides core functionality
    - Integrates with distributed architecture
"""


import importlib
import os
import socket
import sys
from typing import Literal, Optional


def get_worker_id() -> str:
    """
    Generate a consistent worker ID that works across containers and processes.
    
    This function ensures that the same worker ID is used across:
    - Worker registration (tasks.py)
    - Command processing (command_tasks.py)
    - Readiness service interactions
    - Taskiq routing and monitoring
    
    The default worker ID format is: cloud_{hostname}.
    For edge-device workers, preserve canonical edge IDs (`edge_{device}`).
    
    Returns:
        str: Consistent worker ID for this worker instance
    """
    hostname = socket.gethostname()
    
    # Use environment variable if available (set by Docker Compose)
    raw_worker_id = str(os.environ.get('MOTET_WORKER_ID', hostname) or "").strip()
    if not raw_worker_id:
        raw_worker_id = hostname

    # Keep canonical edge worker IDs stable across readiness/mcp paths.
    if raw_worker_id.startswith("edge_"):
        return raw_worker_id
    # Avoid accidental double-prefixing.
    if raw_worker_id.startswith("cloud_"):
        return raw_worker_id

    return f"cloud_{raw_worker_id}"


def get_lifecycle_worker_id() -> str:
    """
    Return the canonical worker ID of the lifecycle/deployer worker.

    The lifecycle worker is the one that runs worker lifecycle and deployment
    commands (ADR-0071). Its ID must match the format used by get_worker_id()
    (cloud_{MOTET_WORKER_ID}) so routing and capability checks agree.

    Returns:
        str: Worker ID of the lifecycle worker (e.g. cloud_cloud_lifecycle_management)
    """
    lifecycle_env = os.environ.get(
        "MOTET_WORKER_LIFECYCLE_WORKER_ID",
        "lifecycle_management",
    )
    return f"cloud_{lifecycle_env}"


def get_worker_hostname() -> str:
    """
    Get the raw hostname for this worker.
    
    Returns:
        str: The hostname of the current worker
    """
    return socket.gethostname()


def is_valid_worker_id(worker_id: str) -> bool:
    """
    Validate that a worker ID follows the expected format.
    
    Args:
        worker_id: The worker ID to validate
        
    Returns:
        bool: True if the worker ID is valid, False otherwise
    """
    if not worker_id or not isinstance(worker_id, str):
        return False
    
    if worker_id.startswith('cloud_') and len(worker_id) > len('cloud_'):
        return True
    if worker_id.startswith('edge_') and len(worker_id) > len('edge_'):
        return True
    return False


def extract_hostname_from_worker_id(worker_id: str) -> Optional[str]:
    """
    Extract the hostname portion from a worker ID.
    
    Args:
        worker_id: The worker ID (e.g., 'agent_hostname123')
        
    Returns:
        Optional[str]: The hostname portion, or None if invalid format
    """
    if not is_valid_worker_id(worker_id):
        return None
    
    if worker_id.startswith('cloud_'):
        return worker_id[len('cloud_'):]
    if worker_id.startswith('edge_'):
        return worker_id[len('edge_'):]
    return None


def get_worker_routing_key(worker_id: Optional[str] = None) -> str:
    """
    Generate a Taskiq queue name for a specific worker.
    
    Args:
        worker_id: Optional worker ID. If None, uses current worker ID.
        
    Returns:
        str: Taskiq queue name for the worker
    """
    if worker_id is None:
        worker_id = get_worker_id()
    
    return f"worker.{worker_id}"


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
                    "asyncio and threading primitives. Do not pass --pool=gevent."
                )
        except ImportError:
            pass


def detect_worker_pool_type() -> Literal["threads", "fork", "asyncio"]:
    """
    Detect which worker pool type is being used.

    Detection order:
    1. MOTET_WORKER_POOL env var
    2. --pool CLI argument in sys.argv
    3. Taskiq worker CLI (asyncio)
    4. Gevent / eventlet monkeypatch (raises)
    5. os.fork capability (Unix default when nothing above matches)

    Returns:
        ``asyncio``, ``threads``, or ``fork``

    Raises:
        RuntimeError: If gevent or eventlet is requested or monkeypatched.
    """
    _MAP: dict[str, Literal["threads", "fork", "asyncio"]] = {
        "threads": "threads",
        "thread": "threads",
        "prefork": "fork",
        "fork": "fork",
        "solo": "threads",
        "asyncio": "asyncio",
        "taskiq": "asyncio",
    }

    env_val = os.environ.get("MOTET_WORKER_POOL", "").strip().lower()
    if env_val:
        _raise_if_unsupported_greenlet_pool(env_val)
        if env_val in _MAP:
            return _MAP[env_val]

    for i, arg in enumerate(sys.argv):
        val = ""
        if arg.startswith("--pool="):
            val = arg.split("=", 1)[1].strip().lower()
        elif arg == "--pool" and i + 1 < len(sys.argv):
            val = sys.argv[i + 1].strip().lower()
        if val:
            _raise_if_unsupported_greenlet_pool(val)
            if val in _MAP:
                return _MAP[val]

    if any("taskiq" in arg for arg in sys.argv):
        return "asyncio"

    _raise_if_greenlet_monkeypatch()

    if hasattr(os, "fork"):
        return "fork"

    return "threads"


