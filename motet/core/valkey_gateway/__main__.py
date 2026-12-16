"""
Motet - Valkey gateway entry point

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    Runs the gateway from environment settings:
    ``MOTET_VALKEY_GATEWAY_MODE`` (off | log | enforce, default log),
    ``MOTET_VALKEY_GATEWAY_LISTEN`` (host:port, default 0.0.0.0:6390),
    ``MOTET_VALKEY_GATEWAY_UPSTREAM_URL`` (default ``MOTET_REDIS_URL``),
    ``MOTET_VALKEY_GATEWAY_RECHECK_SECONDS`` (30),
    ``MOTET_VALKEY_GATEWAY_SUMMARY_SECONDS`` (60),
    ``MOTET_VALKEY_GATEWAY_SCRIPTS`` (comma-separated SHA1s seats may run),
    ``MOTET_VALKEY_GATEWAY_PROCESSES`` (1): how many gateway processes serve
    the host. With 1 this process is the gateway. With more it is the
    parent, which starts that many gateway processes, accepts the
    connections and hands each to its tenant's process (``processes``).

Dependencies:
    - uvloop: the event loop of the parent and of every gateway process
    - motet.core.valkey_gateway.server
    - motet.core.valkey_gateway.processes: the parent and its gateway processes

Usage:
    python -m motet.core.valkey_gateway

Notes:
    - Every process runs on uvloop (``asyncio.run(..., loop_factory=uvloop.new_event_loop)``):
      the gateway carries every seat's Valkey traffic, and uvloop's transports
      cost it about a quarter less processor a command than asyncio's own loop.
    - Its RESP framers are compiled (``motet_resp``); the entry point imports
      them first, so an image without them fails at start.
    - SIGTERM or SIGINT closes the listener and exits at once, so a
      container or unit stop does not wait out its kill timeout.
    - The parent starts each gateway process as
      ``python -m motet.core.valkey_gateway --process <index> <channel fd>``;
      nothing else runs it that way.
    - The gateway's own Redis client (seat registry, roster) uses
      ``MOTET_REDIS_URL``: it is a platform process.
"""

import asyncio
import signal
import sys
from typing import Any, Coroutine, List, Optional

import motet_resp  # noqa: F401  (the compiled framers: a process without them fails here, not at its first connection)
import uvloop

from .processes import CHILD_FLAG, serve_parent, serve_process
from .server import Gateway, GatewayConfig


async def _serve(config: GatewayConfig) -> None:
    """Serve until SIGTERM or SIGINT, then close the listener and exit (a stop takes no timeout)."""
    from motet.core.distributed.plane_router import set_tenant_url_resolver

    gateway = Gateway(config)
    # Its own reads of a tenant's keys (the dispatch check's readiness row) go where its seats' do.
    set_tenant_url_resolver(gateway.tenant_url)
    serving = asyncio.create_task(gateway.serve_forever())
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    stopping = asyncio.create_task(stop.wait())
    await asyncio.wait({serving, stopping}, return_when=asyncio.FIRST_COMPLETED)
    if serving.done():
        serving.result()  # a listener that failed: raise it
        return
    serving.cancel()
    await gateway.close()


def _run(main: Coroutine[Any, Any, None]) -> None:
    """Run ``main`` to the end on a uvloop event loop."""
    asyncio.run(main, loop_factory=uvloop.new_event_loop)


def main(argv: Optional[List[str]] = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == [CHILD_FLAG]:
        _run(serve_process(int(args[1]), int(args[2])))
        return
    config = GatewayConfig.from_env()
    _run(serve_parent(config) if config.processes > 1 else _serve(config))


if __name__ == "__main__":
    main()
