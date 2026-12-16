"""
Motet SDK - The bundle process.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Last Modified: 2026-11-01

A hosted bundle's code runs in its own process inside its bundle seat and
talks to the seat's runtime over a Unix socket with JSON-RPC 2.0 frames
(``motet_sdk.process.wire``). The runtime sends calls (a command or tool to
run, a lifecycle hook, ``describe``, ``reload``); the bundle process sends
upcalls (every ``MotetContext`` operation) that the runtime serves with the
command's real context. ``interface_v1.json`` is the checked-in description
of every call, upcall and notification, with the JSON Schema of its params
and result, and the named errors each may raise.

Modules:
    - ``wire``: framing, message shapes, error names and codes
    - ``interface``: the interface description and a validator for it
    - ``errors``: the SDK exception types the named errors map to
    - ``remote_context``: ``RemoteMotetContext``, the ``MotetContext`` a
      bundle's code gets in its process
    - ``host``: the process itself (``python -m motet_sdk.process.host``):
      ``serve`` and ``describe``
    - ``init``: the PID-1 init of a bundle container on Docker
    - ``runner``: ``run_call``, the one command runner, which the workspace
      seat and the person's device (``motet-device``) share
    - ``managed``: a managed process (one that outlives a call), its output
      ring and its readiness wait, which the workspace seat's supervisor uses

Nothing here imports the runtime.
"""

from motet_sdk.process.wire import PROTOCOL_NAME, PROTOCOL_VERSION

__all__ = ["PROTOCOL_NAME", "PROTOCOL_VERSION"]
