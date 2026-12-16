"""
Motet - Taskiq Slim Import

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-30

Description:
    Keeps ``aiohttp`` out of a process that only speaks Taskiq. ``import
    taskiq`` runs ``taskiq/middlewares/__init__.py``, which imports the
    admin middleware, which imports ``aiohttp`` at module level: about
    ten MiB resident in every process, for a middleware Motet never
    configures. ``stub_taskiq_admin_middleware`` seats a stand-in module
    under that name before Taskiq loads, so the package import finds the
    class it re-exports and ``aiohttp`` stays unimported until something
    that uses it asks.

Dependencies:
    - sys, types (stdlib only: this runs before anything else is imported)

Usage:
    from motet.core.workers.taskiq_slim import stub_taskiq_admin_middleware

    stub_taskiq_admin_middleware()   # first thing in a process entry point
    import taskiq                     # no aiohttp

Notes:
    - A no-op once ``taskiq.middlewares`` is loaded: the ``taskiq worker``
      CLI has imported it before any Motet module runs, so the stub helps
      the entry points Motet owns (the seat entry) and not the CLI's.
    - Constructing the stand-in raises, so a configuration that does name
      the admin middleware fails at construction with the reason, not
      silently.
"""

from __future__ import annotations

import sys
import types

ADMIN_MIDDLEWARE_MODULE = "taskiq.middlewares.taskiq_admin_middleware"


class TaskiqAdminMiddleware:
    """Stand-in for Taskiq's admin middleware; Motet configures no admin endpoint."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        raise RuntimeError(
            "TaskiqAdminMiddleware is stubbed in this process (motet.core.workers.taskiq_slim); "
            "Motet configures no Taskiq admin endpoint"
        )


def stub_taskiq_admin_middleware() -> bool:
    """Seat the stand-in module; True when it took effect before Taskiq loaded."""
    if "taskiq.middlewares" in sys.modules or ADMIN_MIDDLEWARE_MODULE in sys.modules:
        return False
    module = types.ModuleType(ADMIN_MIDDLEWARE_MODULE)
    module.TaskiqAdminMiddleware = TaskiqAdminMiddleware  # type: ignore[attr-defined]
    module.__doc__ = "Stand-in seated by motet.core.workers.taskiq_slim; see that module."
    sys.modules[ADMIN_MIDDLEWARE_MODULE] = module
    return True


__all__ = ["ADMIN_MIDDLEWARE_MODULE", "TaskiqAdminMiddleware", "stub_taskiq_admin_middleware"]
