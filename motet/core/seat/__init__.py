"""
Motet - Seat runtime: what runs inside a seat

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15


Description:
    The guest side of a seat. ``entry`` boots the guest (identity, wake,
    secrets, loop watchdog) and dispatches through ``roles``, the table of
    seat roles and the four obligations a role runtime keeps for the host
    (preload with nothing bound, golden marker, bind on wake, quiesce for a
    warm snapshot). ``heap`` settles the Python heap before a snapshot.
    ``console`` queues the process's stdout and stderr for a writer thread,
    so no thread waits on the serial console.
    ``worker`` is the Taskiq worker runtime, ``mcp_server`` the one-child
    bridge an MCP server seat runs (it serves its own stream link,
    ``mcp_stream_link``), and ``workspace`` (with ``workspace_server``)
    the conversation scratch space a worker seat drives over a link. The
    seat link layer is ``link``: a workspace's owner dials in with the
    seat's per-life secret, and an MCP server seat keeps the listener for
    its golden cycle only. One identity per role: every seat has a seat id, and
    a worker seat also has a worker id.

    This package is what the host agent overlays into a golden image, and
    its digest is the guest code stamp, so it must not import
    ``motet.core.distributed.seats`` (the control plane's side of a seat).

Dependencies:
    - stdlib HTTP polling of the host agent for identity, resume and
      hibernate (no Redis in the snapshot)
    - the motet runtime and taskiq, importable after preload

Usage:
    PYTHONPATH=/app /opt/motet/runtime/bin/python -u -m motet.core.seat.entry

Notes:
    - The marker strings each runtime prints (``QUIESCED sockets_closed``,
      ``MCP_SERVER_GOLDEN_READY``, ...) are the contract with the host's
      role table; ``roles`` holds them and a test keeps both sides equal.
    - The role modules import ``entry`` as a module handle so tests can
      patch boot helpers on it.
"""
