"""
Motet - Distributed Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Distributed services: Redis/Valkey access (``redis_manager``), worker
    readiness, seat lifecycle, manager status, command-data storage, task
    control and the other cross-worker state.

Dependencies:
    - None at package level; each module declares its own

Usage:
    from motet.core.distributed.redis_manager import get_sync_binary_redis_client
    from motet.core.distributed.worker_readiness import get_readiness_service

Notes:
    - The package exports nothing itself and imports no submodule, so
      importing it cannot create a cycle during Taskiq worker startup.
      Import from the module that defines a name.
"""
