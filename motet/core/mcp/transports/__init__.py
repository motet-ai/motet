"""
Motet - MCP Transport Helpers Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Client-side pieces of the MCP wire that more than one module shares:
    the Streamable HTTP client the remote server bridge speaks
    (``streamable_http``) and helpers for a tool as a server lists it
    (``base``).

Dependencies:
    - motet.core.mcp.transports.base: ``mcp_tool_title``
    - motet.core.mcp.transports.streamable_http: ``StreamableHTTPClientMixin``

Usage:
    from motet.core.mcp.transports import mcp_tool_title
    from motet.core.mcp.transports.streamable_http import StreamableHTTPClientMixin

Notes:
    - An MCP server runs in its own seat, which speaks to it over stdio or
      loopback HTTP (``motet.core.seat.mcp_server``); nothing here starts
      a server.
"""

from motet.core.mcp.transports.base import mcp_tool_title

__all__ = ["mcp_tool_title"]
