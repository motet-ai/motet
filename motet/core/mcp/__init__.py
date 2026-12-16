"""
Motet - MCP Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    MCP (Model Context Protocol) servers in Motet. Each server instance
    runs in its own MCP server seat, which serves a stream link: requests
    and answers travel on Valkey streams sealed under the link's key. A
    worker ensures the seat, sends it the server's command and environment
    (``stream_link_client``), and calls it (``client``).

Dependencies:
    - motet.core.mcp.client: the synchronous client workers call a server with
    - motet.core.mcp.stream_link / stream_link_client: the link's key, messages and the worker's hold on it
    - motet.core.mcp.proxy: the proxy that runs beside the server in its seat
    - motet.core.mcp.server_config / server_control: a server's settings, and its disable, restart and status

Usage:
    from motet.core.mcp.client import get_motet_mcp_client

    result = get_motet_mcp_client().call_tool("weather", "get_weather", {"location": "NYC"}, tenant_id="acme")

Notes:
    - Importing this package imports none of its modules; import what you
      use from its module.
"""

__version__ = "1.0.0"
__all__: list = []
