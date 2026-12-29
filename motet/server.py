"""
Motet - Main Server

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    Main server entry point for the Motet distributed framework.
    Provides HTTP API server with FastAPI and comprehensive startup
    validation. Includes configuration validation, health checks, and
    distributed service coordination.

Dependencies:
    - uvicorn: ASGI server for FastAPI
    - argparse: Command-line argument parsing
    - FastAPI: HTTP API framework

Usage:
    # Run server
    python -m motet.server --host 0.0.0.0 --port 8000

    # Validate configuration
    python -m motet.server --validate

    # Development mode with reload
    python -m motet.server --reload

Notes:
    - Provides main HTTP API server for distributed AI framework
    - Memory consolidation is a separate path from this server entrypoint
    - Supports configuration validation and health checks
    - Includes distributed service coordination
    - Supports development mode with auto-reload
    - Integrates with FastAPI and uvicorn
    - Includes comprehensive startup validation
    - Beside the public app it serves the internal app
      (``motet.interfaces.internal_http``: the vault record) on
      ``MOTET_VAULT_RECORD_PORT`` (default 8010; 0 turns it off; never with
      ``--reload``). Compose does not publish that port. The public server
      owns signal handling; the internal one stops when it does.
    - A stop (SIGTERM) takes a few seconds at most. The server takes no new
      request from that moment, so where nothing else serves a slow stop is
      time without an API:
      requests under way get ``STOP_GRACE_SECONDS``, then every open stream
      is closed, and the process exits without joining its worker threads
      (``_exit_now``), some of which wait minutes for a turn's result. The
      work itself runs on the seats and goes on; a client reattaches to its
      turn's stream (``GET /api/v1/tasks/{task_id}/events``).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import sys
from typing import Iterator, NoReturn

import uvicorn

from motet.core.utils.env import env_int


# How long a stopping server lets the requests under way finish. Open streams never finish by themselves
# (a chat reply, a page's event stream), and nothing new is served meanwhile. It must stay well under the
# container's stop timeout (Docker's default, 10 s), which would otherwise be the length of every stop.
STOP_GRACE_SECONDS = 3


class _InternalServer(uvicorn.Server):
    """The internal listener: leaves signals to the public server, stops when it does."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def internal_port() -> int:
    """``MOTET_VAULT_RECORD_PORT``: the internal app's port, 0 for none."""
    raw = (os.getenv("MOTET_VAULT_RECORD_PORT") or "8010").strip()
    return int(raw) if raw.isdigit() else 0


async def serve_public_and_internal(host: str, port: int, record_port: int) -> None:
    """The public app on ``port`` and the internal app on ``record_port``, one event loop."""
    public = uvicorn.Server(uvicorn.Config("motet.interfaces.http:app", host=host, port=port, log_level="info",
                                           timeout_graceful_shutdown=STOP_GRACE_SECONDS))
    internal = _InternalServer(
        uvicorn.Config("motet.interfaces.internal_http:app", host=host, port=record_port, log_level="info",
                       timeout_graceful_shutdown=STOP_GRACE_SECONDS)
    )
    internal_task = asyncio.create_task(internal.serve())
    try:
        await public.serve()
    finally:
        internal.should_exit = True
        await internal_task


def _exit_now(code: int = 0) -> NoReturn:
    """End the process without joining its threads.

    ``asyncio.run`` and the interpreter both join the thread pools on the
    way out, and a thread that waits for a turn's result can hold them for
    minutes. Both servers have stopped and closed what they had open.
    """
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


async def _serve_then_exit(host: str, port: int, record_port: int) -> None:
    """Serve until told to stop, then leave at once; a server that failed raises as usual."""
    await serve_public_and_internal(host, port, record_port)
    _exit_now()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Motet API server")
    parser.add_argument("--host", default=os.getenv("MOTET_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=env_int("MOTET_PORT", 8000))
    parser.add_argument("--reload", action="store_true", default=False)
    parser.add_argument("--validate", action="store_true", default=False, help="Validate provider config and exit")
    args = parser.parse_args()

    if args.validate:
        from .core.config import get_config
        cfg = get_config()
        ok = _startup_validation(cfg)
        if not ok:
            print("Startup validation detected issues.")
            sys.exit(1)
        print("Startup validation OK")
        return

    record_port = internal_port()
    if record_port and not args.reload:
        asyncio.run(_serve_then_exit(args.host, args.port, record_port))
        return

    uvicorn.run(
        "motet.interfaces.http:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level="info",
        timeout_graceful_shutdown=STOP_GRACE_SECONDS,
    )


if __name__ == "__main__":
    main()


def _startup_validation(cfg):
    ok = True
    if not (cfg.openai_api_key or cfg.anthropic_api_key):
        print("Warning: No provider API key configured (MOTET_OPENAI_API_KEY or MOTET_ANTHROPIC_API_KEY)")
        ok = False
    if cfg.enable_memory and cfg.memory_backend == "redis" and cfg.redis_url:
        try:
            import redis
            redis.Redis.from_url(cfg.redis_url).ping()
        except Exception as exc:
            print(f"Warning: Redis not reachable: {exc}")
            ok = False
    if getattr(cfg, "enable_vector_memory", False):
        try:
            from .core.memory import store_registry
            vs = store_registry.build(
                "vector",
                "valkey",
                index_name=getattr(cfg, "memory_vector_valkey_index", None),
                key_prefix=getattr(cfg, "memory_vector_valkey_prefix", None),
                redis_client_id=getattr(cfg, "memory_vector_redis_client_id", "memory_vector_valkey"),
                embedding_model=cfg.embedding_model,
                enable_embedding_cache=False,
                enable_result_cache=False,
            )
            _ = vs._index_name
        except Exception as exc:
            print(f"Warning: Vector store init failed: {exc}")
            ok = False
    return ok

