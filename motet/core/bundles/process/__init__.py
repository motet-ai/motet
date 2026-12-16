"""
Motet - The bundle process (runtime side)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-01

Description:
    A hosted bundle's code runs in its own process inside its bundle seat.
    This package is the runtime's side of that boundary: it listens on the
    seat's session socket, starts the process (under bubblewrap in a
    Firecracker guest; the bundle container's init starts it on Docker),
    registers the bundle's commands and tools from the process's
    ``describe`` as forwarding stubs, sends each command or tool call over
    the session, and serves the process's upcalls with the command's real
    ``MotetContext`` after the bundle's permission policy has answered.

    - ``session``: the socket, frames and per-call routing
    - ``servicer``: every upcall, checked and served
    - ``launcher``: how the process is started on each backend
    - ``manager``: the process's life: ready, describe, calls, hooks,
      cancel, restart, quiesce for a snapshot, reload on a hot deploy
    - ``registration``: the forwarding stubs in the worker's registries,
      and the descriptors of a describe reply (the deployer stores them)
    - ``egress``: the egress proxy the process's HTTP leaves through

    The wire is the SDK's (``motet_sdk.process.wire`` and the interface
    description ``motet_sdk.process.interface``).

Dependencies:
    - motet_sdk.process: framing, the interface description, error names

Usage:
    from motet.core.bundles.process.manager import load_bundle_process
    described = load_bundle_process("hosted-demo", Path("/tmp/imf_bundles/hosted-demo"))

Notes:
    - Nothing here is imported by a standard worker's load path; only a
      bundle seat (``LOAD_SEAT``) and the deployer's describe at publish
      (``motet_sdk.bundle_build.describe``, then ``registration``) use it.
"""

__all__: list = []
