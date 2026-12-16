"""
Motet - Records: platform records in Postgres with Valkey copies

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-05

Description:
    Shared pieces for platform data whose record is Postgres and whose
    working copy is Valkey: ``postgres`` (the connection pool), ``catalog``
    (the catalog schema's pool and revisions), ``cache`` (the
    generation-guarded read-through copy and the revision-guarded
    write-through projection), ``change_log`` (tenants' live data, logged
    and rebuilt), ``rebuild`` (one rebuild after Valkey lost working state)
    and ``slot`` (the process's record object per family). Each family
    keeps its own table, SQL and keys.

Dependencies:
    - psycopg (through ``postgres``)
    - a redis-py-shaped client (through ``cache``, ``change_log``, ``rebuild``)

Usage:
    from motet.core.records.postgres import PostgresPool
    from motet.core.records.cache import CacheTarget, fill, invalidate_retrying
    from motet.core.records.rebuild import rebuild_lock_key, rebuild_once

Notes:
    - The package exports nothing at import; import the submodules.
"""
