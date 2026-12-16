"""
Motet - MCP Unit Test Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Package marker for the MCP unit tests: protocol definitions, stream
    encryption, the stream link, the proxy and its exec backends,
    transports, adapters, and the client that reaches MCP servers over
    Redis Streams.

Dependencies:
    - none

Usage:
    pytest tests/unit/core/mcp -q

Notes:
    - Shared fixtures (mock Redis client, mock subprocess, the autouse
      Redis-manager patch) live in tests/unit/core/mcp/conftest.py.
"""
