"""
Motet - Seat Unit Tests Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-23

Description:
    Package marker for tests/unit/seat: unit tests for the guest side of a
    seat (entry, roles, worker and manager runtimes, the MCP server seat
    and the workspace seat).

Dependencies:
    - pytest: test discovery

Usage:
    pytest tests/unit/seat -q

Notes:
    - Keeps the seat tests importable as a package; no fixtures live here.
"""
