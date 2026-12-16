"""
Motet - MCP Proxy Unit Test Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-23

Description:
    Package marker for the MotetMCPProxy tests: stdio-to-stream bridging,
    the NDJSON stdout reader, the Docker / rootfs / seat exec backends,
    elicitation handling, restart readers, and warm-snapshot pause / resume.

Dependencies:
    - none

Usage:
    pytest tests/unit/core/mcp/proxy -q

Notes:
    - Fixtures shared across the MCP tests come from tests/unit/core/mcp/conftest.py.
"""
