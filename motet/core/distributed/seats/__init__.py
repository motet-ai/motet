"""
Motet - Seats: the control plane's side of a seat

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15


Description:
    Everything the platform does *to* seats: the lifecycle service
    (``lifecycle``), the one backend contract and its capabilities
    (``backends``), the role table and ``SeatStart`` (``roles``), the
    backends that keep the contract (``backends_docker``,
    ``backends_firecracker``, ``backends_fleet``), the registry every
    backend writes (``registry``, ``registry_hooks``), the ensure/claim path
    a tenant's work rides (``tenant``) and the read models the API serves
    (``views``).

    Not to be confused with ``motet.core.seat``, the runtime that runs
    *inside* a seat (entry, worker, mcp_server, workspace): that package is what
    the host agent overlays into a golden, and its digest is the guest
    code stamp, so nothing from here may be imported there.

Dependencies:
    - motet.core.distributed.redis_manager: the seat registry's store
      (used by the submodules; this package file imports nothing)
    - a Docker daemon or a Firecracker host agent, reached only through
      the selected backend

Usage:
    from motet.core.distributed.seats.backends import get_lifecycle_backend
    from motet.core.distributed.seats.views import list_seats

    backend = get_lifecycle_backend()
    rows = list_seats(tenant_id="acme")

Notes:
    - Submodules are imported by path; the package re-exports nothing so
      importing ``motet.core.distributed.seats`` has no backend side effects.
    - ``MOTET_LIFECYCLE_BACKEND`` (``docker`` default, ``firecracker``)
      selects the substrate; every backend keeps ``SeatBackend`` (checked
      when built), declares its ``Capability`` set, and records seats
      through ``SeatRegistryHooks`` so the registry is one record across
      substrates.
"""
