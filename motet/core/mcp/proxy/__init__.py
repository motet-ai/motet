"""
Motet - MCP Proxy Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    What runs beside an MCP server inside its seat: the proxy that carries
    JSON-RPC between the instance's Valkey streams and the server's stdio
    (``proxy``), the stream reads and writes under it (``stream_bridge``),
    the environment and root the server's process starts with
    (``child_env``, ``rootfs_stdio``), its NDJSON stdout reader
    (``ndjson_stdout``) and the command a seat starts it with
    (``seat_stdio``).

Dependencies:
    - motet.core.mcp.proxy.stream_bridge: Valkey stream reads and writes
    - motet.core.mcp.proxy.proxy: the stream-to-stdio proxy

Usage:
    from motet.core.mcp.proxy import MotetMCPProxy, MotetMCPStreamBridge
    from motet.core.mcp.proxy.proxy import MCPServerConfig

    proxy = MotetMCPProxy(MCPServerConfig(server_id="weather", command="mcp-weather"),
                          context_id=instance_key, tenant_id="acme", project_id="default",
                          worker_id=seat_id)
    proxy.start_child = start_child   # the seat's own start of the server
    await proxy.start()

Notes:
    - ``motet.core.seat.mcp_stream_link`` builds the proxy when its owner's
      ``spawn`` arrives and stops it when the seat goes.
    - Four-dimensional isolation (state model, credential scope,
      visibility, lifecycle) names an instance's key and its streams
      (``motet.core.mcp.protocol``).
"""

from .stream_bridge import MotetMCPStreamBridge
from .proxy import MotetMCPProxy

__all__ = [
    "MotetMCPStreamBridge",
    "MotetMCPProxy",
]
