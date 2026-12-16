"""
Motet - Records: the platform's Postgres connection pool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-04

Description:
    A small pool of autocommit psycopg connections for the platform records
    held in Postgres (the vault's rows, the catalogs). ``PostgresPool.run``
    runs one function on a pooled cursor off a command portal's event loop,
    retries once on a dead connection, and turns any failure into
    ``RecordError`` with the operation's name. ``jsonb`` wraps a value for a
    ``jsonb`` parameter; ``json_value`` and ``string_fields`` read one back
    (a dict, or JSON text from a driver that returns it unparsed).

Dependencies:
    - psycopg: the connections
    - motet.core.utils.async_helpers.run_blocking_io: database calls leave a
      command portal's loop free
    - motet.core.workers.concurrency_primitives: the pool's lock and the cap
      on open connections

Usage:
    from motet.core.records.postgres import PostgresPool
    pool = PostgresPool(dsn, name="catalog")
    rows = pool.run("list", lambda cur: (cur.execute("SELECT 1"), cur.fetchall())[1])

Notes:
    - At most ``max_open`` connections are open at once (default 8, or
      ``MOTET_RECORD_POOL_MAX_OPEN``); a caller past the cap waits up to
      ``acquire_timeout`` seconds, then gets ``RecordError``. At most
      ``max_idle`` are kept between calls.
    - A connection that broke is dropped, never returned to the pool.
    - ``close`` drops the idle connections (a snapshot, a test).
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional, TypeVar

import structlog

from motet.core.workers.concurrency_primitives import WorkerLock, WorkerSemaphore

logger = structlog.get_logger(__name__)

T = TypeVar("T")


class RecordError(RuntimeError):
    """A platform record could not be read or written."""


def _max_open_default() -> int:
    raw = (os.environ.get("MOTET_RECORD_POOL_MAX_OPEN") or "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else 8


class PostgresPool:
    """Autocommit connections to one database, a few kept idle, a bounded number open."""

    def __init__(
        self,
        dsn: str,
        *,
        name: str,
        max_idle: int = 4,
        max_open: int = 0,
        connect_timeout: int = 5,
        acquire_timeout: float = 30.0,
    ) -> None:
        if not dsn:
            raise RecordError(f"{name} record needs a database URL")
        self._dsn = dsn
        self.name = name
        self._max_idle = max_idle
        self._connect_timeout = connect_timeout
        self._acquire_timeout = acquire_timeout
        self._idle: List[Any] = []
        self._lock = WorkerLock()
        self._open = WorkerSemaphore(max_open or _max_open_default())

    def _connect(self) -> Any:
        import psycopg

        return psycopg.connect(self._dsn, autocommit=True, connect_timeout=self._connect_timeout)

    @contextmanager
    def connection(self) -> Iterator[Any]:
        if not self._open.acquire(timeout=self._acquire_timeout):
            raise RecordError(f"{self.name} record: no database connection free within {self._acquire_timeout}s")
        try:
            with self._lock:
                conn = self._idle.pop() if self._idle else None
            if conn is None:
                conn = self._connect()
            try:
                yield conn
            except BaseException:
                conn.close()
                raise
            if conn.closed or getattr(conn, "broken", False):
                return
            with self._lock:
                if len(self._idle) < self._max_idle:
                    self._idle.append(conn)
                    return
            conn.close()
        finally:
            self._open.release()

    def run(self, op: str, fn: Callable[[Any], T]) -> T:
        """``fn(cursor)`` on a pooled connection, off a command portal's loop; one retry on a dead connection."""
        import psycopg

        from motet.core.utils.async_helpers import run_blocking_io

        def _blocking() -> T:
            for attempt in (1, 2):
                try:
                    with self.connection() as conn, conn.cursor() as cur:
                        return fn(cur)
                except psycopg.OperationalError as exc:
                    if attempt == 2:
                        raise
                    logger.warning("record_db_reconnect", record=self.name, op=op, error=str(exc)[:200])
            raise RecordError(f"{self.name} record {op}: unreachable")

        try:
            return run_blocking_io(_blocking)
        except RecordError:
            raise
        except Exception as exc:
            logger.error("record_db_failed", record=self.name, op=op, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
            raise RecordError(f"{self.name} record {op} failed: {exc}") from exc

    def close(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for conn in idle:
            conn.close()


def jsonb(value: Any) -> Any:
    """A value as a psycopg ``Jsonb`` parameter."""
    from psycopg.types.json import Jsonb

    return Jsonb(value)


def json_value(raw: Any) -> Any:
    """A ``jsonb`` column's value: parsed when the driver returned text."""
    return json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw


def string_fields(raw: Any) -> Optional[Dict[str, str]]:
    """A ``jsonb`` object column as string fields; None for SQL NULL."""
    value = json_value(raw)
    return None if value is None else {str(k): str(v) for k, v in value.items()}


__all__ = ["PostgresPool", "RecordError", "json_value", "jsonb", "string_fields"]
