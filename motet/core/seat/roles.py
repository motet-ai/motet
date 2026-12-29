"""
Motet - Seat roles: the protocol a guest runtime implements

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24


Description:
    A Firecracker seat runs exactly one role. A component becomes a seat
    role when it has an image (the host bakes that role's disk from it,
    ``hosting/firecracker/.../bake/roles.py``) and a runtime that keeps
    four obligations the host relies on:

    1. **Preload warm with nothing bound**: import the graph, open no Redis
       or broker socket, hold no identity and no secret. The host cuts the
       golden right after; whatever is in memory is in every seat.
    2. **Print the golden marker** once that state is reached, then wait
       for the wake payload.
    3. **Bind on wake**: read the resume payload, apply identity, endpoints
       and wake-only secrets, and re-scope anything tenant-specific (a
       golden has no tenant); print the serving marker when ready.
    4. **Quiesce for a warm snapshot**: close every socket, scrub wake-only
       secrets, print the quiesce marker, and resume from that state when
       the host wakes the snapshot again.

    The marker strings are the contract with the host's role table; a test
    keeps the two sides equal. ``entry.main`` dispatches through ``ROLES``
    instead of branching on the identity's role.

Dependencies:
    - motet.core.seat.entry / worker / mcp_server / workspace / valkey: the
      preload and run hooks, imported inside the hook functions so the
      table itself stays import-light
    - dataclasses: ``SeatRole`` is frozen

Usage:
    from motet.core.seat.roles import role_for_identity
    role = role_for_identity(identity.get("role"))
    role.preload(); ...; return role.run(identity)

Notes:
    - Roles: ``worker`` (identity role ``""``),
      ``mcp_server``, ``workspace``, ``bundle``, ``media``,
      ``device_broker`` and ``valkey``. ``valkey`` is a tenant's own Valkey
      (``motet.core.seat.valkey``): it holds no lease and reads no vault,
      and its one secret, its password, rides each wake and stays in its
      memory across warm snapshots (Valkey needs it to admit the gateway). ``mcp_server`` and
      ``workspace`` have ``vault_access="none"``: they hold only what their
      owner hands them over the link. An ``mcp_server`` seat serves its
      link from Valkey streams (``stream_link``). ``bundle`` is a hosted bundle's
      worker: the worker runtime; each wake payload names its bundle and
      tenant and the host binds the bundle's packages disk
      (``motet.core.seat.bundle``), so it serves only that bundle.
      ``media`` is a tenant's media seat: the worker runtime on the
      ``media`` image; each wake names its tenant (``motet.core.seat.media``)
      and it serves only ``core.media``. ``device_broker`` is a tenant's
      device broker seat: the worker runtime on the ``worker-base`` image;
      each wake names its tenant and relays (``motet.core.seat.device_broker``)
      and it serves only ``core.device``. Media and device broker share one
      run function (``_side_seat_run``).
    - ``has_volume`` marks the roles whose state is a volume (``workspace``
      and ``valkey``, the host's ``RoleProfile.volume``): such a guest writes
      its disks as soon as the host asks it to quiesce.
    - ``vault_access`` (``tenant`` or ``none``) is what the seat registry
      issues leases by, never the role name.
    - ``role_for_identity`` raises ``ValueError`` for an unknown role.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, Tuple


@dataclass(frozen=True)
class SeatRole:
    """One guest role: its identity name, its markers and its runtime hooks."""

    name: str
    # ``role`` in the identity payload; "" is the worker (its identity is its worker_id).
    identity_role: str
    golden_marker: str
    serving_marker: str
    quiesce_marker: str
    # Obligation 1: import warm, bind nothing. Runs before identity is applied.
    preload: Callable[[], None]
    # Obligations 2-4: runs after identity is applied; returns the exit code.
    run: Callable[[dict], int]
    # Whether seats of this role may read the vault ("tenant": a lease scoped
    # to the seat's tenant; "none": nothing). The seat registry issues leases
    # by this, never by role name (vault note §6a). An MCP server seat holds only
    # what the calling worker hands it over their link.
    vault_access: str = "tenant"
    # Whether a seat of this role may serve its own link from Valkey streams
    # (``motet.core.mcp.stream_link``). Such a seat gets a lease the Valkey
    # gateway alone accepts, for its own link's streams; the API refuses it.
    stream_link: bool = False
    # Whether a seat of this role keeps its state on a volume of its own. The host may end such a seat's VM as soon
    # as it has quiesced, or after it gave up waiting for that, so the guest syncs when the request arrives.
    has_volume: bool = False


def _worker_preload() -> None:
    from motet.core.seat.entry import _preload_motet, _warm_motet_stack

    _preload_motet()
    _warm_motet_stack()


def _worker_run(ident: dict) -> int:
    from motet.core.seat.worker import _run_worker

    return _run_worker(ident)


WORKER = SeatRole(
    name="worker",
    identity_role="",
    golden_marker="QUIESCED sockets_closed",
    serving_marker="taskiq_worker_startup",
    quiesce_marker="TENANT_QUIESCED sockets_closed",
    preload=_worker_preload,
    run=_worker_run,
)

def _mcp_server_preload() -> None:
    from motet.core.seat.mcp_server import preload_mcp_server

    preload_mcp_server()


def _mcp_server_run(ident: dict) -> int:
    from motet.core.seat.mcp_server import run_mcp_server

    return run_mcp_server(ident)


MCP_SERVER = SeatRole(
    name="mcp_server",
    identity_role="mcp_server",
    golden_marker="MCP_SERVER_GOLDEN_READY",
    serving_marker="MCP_SERVER_SERVING",
    quiesce_marker="MCP_SERVER_QUIESCED sockets_closed",
    preload=_mcp_server_preload,
    run=_mcp_server_run,
    vault_access="none",
    stream_link=True,
)

def _workspace_preload() -> None:
    from motet.core.seat.workspace import _preload_workspace

    _preload_workspace()


def _workspace_run(ident: dict) -> int:
    from motet.core.seat.workspace import _run_workspace

    return _run_workspace(ident)


WORKSPACE = SeatRole(
    name="workspace",
    identity_role="workspace",
    golden_marker="WORKSPACE_GOLDEN_READY",
    serving_marker="WORKSPACE_SERVING",
    quiesce_marker="WORKSPACE_QUIESCED sockets_closed",
    preload=_workspace_preload,
    run=_workspace_run,
    vault_access="none",
    has_volume=True,
)

def _bundle_run(ident: dict) -> int:
    # The worker runtime. The golden names no bundle: each wake payload
    # carries the bundle, the tenant and the packages disk
    # (motet.core.seat.bundle, applied by entry._apply_seat).
    from motet.core.seat.worker import _run_worker

    return _run_worker(ident)


# A hosted bundle's worker: the worker runtime and markers, one bundle.
BUNDLE = SeatRole(
    name="bundle",
    identity_role="bundle",
    golden_marker=WORKER.golden_marker,
    serving_marker=WORKER.serving_marker,
    quiesce_marker=WORKER.quiesce_marker,
    preload=_worker_preload,
    run=_bundle_run,
)

def _side_seat_run(ident: dict) -> int:
    # A media or device broker seat: the worker runtime. The golden names no
    # tenant: each wake payload carries it (motet.core.seat.media and
    # motet.core.seat.device_broker, applied by entry._apply_seat).
    from motet.core.seat.worker import _run_worker

    return _run_worker(ident)


# A tenant's media seat: the worker runtime and markers on the media image.
MEDIA = SeatRole(
    name="media",
    identity_role="media",
    golden_marker=WORKER.golden_marker,
    serving_marker=WORKER.serving_marker,
    quiesce_marker=WORKER.quiesce_marker,
    preload=_worker_preload,
    run=_side_seat_run,
)

# A tenant's device broker seat: the worker runtime and markers, serving only
# the core.device component. It holds the tenant's device links through the
# device relay; the wake names the tenant and the relays.
DEVICE_BROKER = SeatRole(
    name="device_broker",
    identity_role="device_broker",
    golden_marker=WORKER.golden_marker,
    serving_marker=WORKER.serving_marker,
    quiesce_marker=WORKER.quiesce_marker,
    preload=_worker_preload,
    run=_side_seat_run,
)

def _valkey_preload() -> None:
    from motet.core.seat.valkey import _preload_valkey

    _preload_valkey()


def _valkey_run(ident: dict) -> int:
    from motet.core.seat.valkey import _run_valkey

    return _run_valkey(ident)


# A tenant's own Valkey: valkey-server from the pinned valkey-bundle, its AOF
# on the tenant's volume. No lease and no vault: its password rides the wake.
VALKEY = SeatRole(
    name="valkey",
    identity_role="valkey",
    golden_marker="VALKEY_GOLDEN_READY",
    serving_marker="VALKEY_SERVING",
    quiesce_marker="VALKEY_QUIESCED sockets_closed",
    preload=_valkey_preload,
    run=_valkey_run,
    vault_access="none",
    has_volume=True,
)

ROLES: Dict[str, SeatRole] = {
    WORKER.name: WORKER, MCP_SERVER.name: MCP_SERVER, WORKSPACE.name: WORKSPACE,
    BUNDLE.name: BUNDLE, MEDIA.name: MEDIA, DEVICE_BROKER.name: DEVICE_BROKER, VALKEY.name: VALKEY,
}
ROLE_NAMES: Tuple[str, ...] = tuple(ROLES)


def role_for_identity(identity_role: str | None) -> SeatRole:
    """The role an identity payload names; "" (or absent) is the worker."""
    wanted = identity_role or ""
    for role in ROLES.values():
        if role.identity_role == wanted:
            return role
    raise ValueError(f"unknown seat role {identity_role!r}; one of {', '.join(r.identity_role or 'worker' for r in ROLES.values())}")


__all__ = [
    "BUNDLE", "DEVICE_BROKER", "MCP_SERVER", "MEDIA", "ROLES", "ROLE_NAMES", "SeatRole", "VALKEY", "WORKER",
    "role_for_identity",
]
