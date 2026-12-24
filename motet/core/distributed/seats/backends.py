"""
Motet - Seat lifecycle backends: the contract and the selector

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20


Description:
    The one contract every seat lifecycle backend keeps, and the selector
    that picks one. A backend is the platform's handle on a substrate that
    runs seats: Docker (``backends_docker``) when the platform container
    shares a daemon with the seats, one Firecracker host
    (``backends_firecracker``) or a fleet of them (``backends_fleet``).

    ``SeatBackend`` declares every method the platform calls, and a
    backend declares the ``Capability`` set it provides. A method a backend
    does not provide raises ``SeatBackendUnsupported`` naming the
    capability; a caller that needs one asks ``Capability.X in
    backend.capabilities`` and never probes for a method. Roles are data:
    ``start_seat`` takes a ``SeatStart`` (``motet.core.distributed.seats.roles``).

    The backend's verbs are the seat's outcomes. ``hibernate_seat`` keeps
    its memory on the shelf (``Capability.HIBERNATE``); ``stop_seat`` ends
    its compute, keeping its named volume when it has one (``stopped``) and
    discarding it otherwise; ``discard_seat`` removes the seat, its
    snapshots and its volume. Every answer carries the ``outcome`` that
    happened: ``hibernated``, ``stopped``, ``discarded`` or ``busy``.
    Release is policy, not a backend verb: ``release_on_backend``
    (``seats.tenant``) picks the verb from the seat's own host's
    capabilities and its role. ``running_link`` is the one question that
    reaches a workspace seat the platform did not start: it answers a
    running seat's link and never wakes one.

Dependencies:
    - structlog: a warning when the firecracker backend has no host and falls back to Docker
    - .roles: ``SeatStart``, the role table
    - .backends_docker / .backends_firecracker / .backends_fleet: imported
      inside ``get_lifecycle_backend`` so selecting one never imports the others

Usage:
    from motet.core.distributed.seats.backends import Capability, SeatStart, get_lifecycle_backend

    backend = get_lifecycle_backend()
    answer = backend.start_seat(SeatStart(role="worker", seat_id="core_ab12cd34", tenant_id="acme"))
    if Capability.HIBERNATE in backend.seat_capabilities("core_ab12cd34"):
        backend.hibernate_seat("core_ab12cd34", "acme")["outcome"]   # "hibernated"
    else:
        backend.stop_seat("core_ab12cd34", tenant_id="acme")["outcome"]  # "discarded": nothing to keep

Notes:
    - Backend selected via MOTET_LIFECYCLE_BACKEND (default: docker).
    - ``firecracker`` requires MOTET_LIFECYCLE_FC_BASE_URL (one host agent)
      or MOTET_LIFECYCLE_FC_HOSTS (``id=url`` pairs); the backend is a
      fleet, one Firecracker backend per host row in the seat registry;
      MOTET_LIFECYCLE_FC_TIMEOUT (default 300) and MOTET_LIFECYCLE_FC_TOKEN
      are optional. A missing URL falls back to Docker with a warning; any
      other backend name raises ``ValueError`` naming the known backends.
    - The selected backend is checked against the protocol when it is
      built: a backend missing a method fails there, not at the first
      tenant that needs it.
    - Every answer is a dict ``{success, method?, error?, note?, ...}``; a
      ``hibernate_seat``, ``stop_seat`` or ``discard_seat`` answer adds
      ``outcome``.
    - ``stopped`` is only ever the outcome of a seat with a named volume (a
      workspace, a tenant Valkey) and promises that volume only.
    - Readiness state updates (STOPPED/STARTING/RESTARTING) are done by
      SeatLifecycleService, not by backends.
"""

from __future__ import annotations

import os
from enum import Enum
from typing import Any, Dict, FrozenSet, Iterable, List, NoReturn, Optional, Protocol, cast, runtime_checkable

import structlog

from motet.core.distributed.seats.roles import SeatStart
from motet.core.utils.env import env_int

logger = structlog.get_logger(__name__)


# Env keys for backend selection
ENV_LIFECYCLE_BACKEND = "MOTET_LIFECYCLE_BACKEND"
DEFAULT_BACKEND = "docker"
KNOWN_BACKENDS = ("docker", "firecracker")


# What a backend answers happened to a seat (``outcome`` on its answer).
OUTCOME_HIBERNATED = "hibernated"
OUTCOME_STOPPED = "stopped"
OUTCOME_DISCARDED = "discarded"
OUTCOME_BUSY = "busy"
OUTCOMES = (OUTCOME_HIBERNATED, OUTCOME_STOPPED, OUTCOME_DISCARDED, OUTCOME_BUSY)


class Capability(str, Enum):
    """What a backend provides beyond the lifecycle calls every backend answers."""

    # ``hibernate_seat`` keeps a seat's memory on the backend's shelf
    # (``tenant_snapshot_id``); without it a release stops or discards the seat.
    HIBERNATE = "hibernate"
    # ``observe_seat_hosts`` and ``reconcile_seat_registry`` are real: routing drops
    # a minted seat the host does not list, and the reconcile makes the registry true.
    HOST_OBSERVATION = "host_observation"
    # ``seat_log_tail`` serves a seat's live tenant log.
    SEAT_LOGS = "seat_logs"
    # ``build_bundle_disk`` exports a bundle's pinned image into its packages disk.
    BUNDLE_DISK = "bundle_disk"
    # A blank may be placed by host load rather than where the tenant's version is.
    PLACE_BY_LOAD = "place_by_load"
    # The backend spans hosts: ``backends()`` lists them, ``move_tenant`` re-homes a tenant.
    MULTI_HOST = "multi_host"
    # A tenant's Valkey can sleep: something holds its clients while it is down
    # (a Firecracker host's gateway; on Docker, the gateway's control socket).
    VALKEY_SLEEP = "valkey_sleep"


class SeatBackendUnsupported(RuntimeError):
    """A method was called on a backend that does not declare the capability it needs: a caller's bug."""

    def __init__(self, backend: Any, capability: Capability, method: str) -> None:
        self.capability = capability
        name = type(backend).__name__
        super().__init__(f"{name}.{method} needs {capability.value}, which {name} does not provide; "
                         f"check Capability.{capability.name} in backend.capabilities first")


def unsupported(backend: Any, capability: Capability, method: str) -> NoReturn:
    """Raise ``SeatBackendUnsupported``: what a backend's method does when it does not provide the capability."""
    raise SeatBackendUnsupported(backend, capability, method)


@runtime_checkable
class SeatBackend(Protocol):
    """The contract every seat lifecycle backend keeps.

    Every method exists on every backend. One a backend does not provide
    (see ``capabilities``) raises ``SeatBackendUnsupported``. Answers are
    dicts: ``{success, method?, error?, note?, ...}``.
    """

    # The host the registry keys this backend's seats by ("" on a fleet: a lookup by it lists every host).
    registry_host_id: str
    registry_agent_url: str

    @property
    def capabilities(self) -> FrozenSet[Capability]: ...

    # --- the lifecycle of one seat ---

    def start_seat(self, start: SeatStart) -> Dict[str, Any]:
        """Start or wake one seat; the role and its fields ride ``start``. Adds ``wake_seconds`` on a Firecracker start."""
        ...

    def seat_capabilities(self, seat_id: str) -> FrozenSet[Capability]:
        """What the host that runs (or last ran) ``seat_id`` provides; a fleet asks that host, not every host."""
        ...

    def hibernate_seat(
        self, seat_id: str, tenant_id: str, *, force: bool = False, quiesce_wait_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Keep a seat's memory on the shelf for a later wake (``Capability.HIBERNATE``).

        ``outcome`` is ``hibernated``, or ``stopped`` for a workspace the host
        kept without a memory file (no managed processes), or ``discarded``
        when the host ended the seat without a snapshot (its guest never
        quiesced). A tenant Valkey whose gateway's clients still use it
        answers ``busy`` and keeps running, unless ``force`` (the gateway
        closes them; they reconnect and wait for the wake).
        ``quiesce_wait_seconds``: how long the host waits for the guest to
        quiesce, when shorter than the host's own limit; a guest that does
        not is ended as above (a named volume kept, ``stopped``).
        """
        ...

    def stop_seat(self, seat_id: str, timeout_seconds: int = 30, *, tenant_id: str = "", force: bool = False) -> Dict[str, Any]:
        """End a seat's compute; ``outcome`` ``stopped`` (its named volume kept), ``discarded`` or ``busy``.

        A seat with a named volume (a workspace, a tenant Valkey) is
        recorded ``stopped``; any other seat is discarded and its record
        goes, the seats it owned with it. ``force`` and ``busy`` are a
        tenant Valkey's gateway's, as for ``hibernate_seat``.
        """
        ...

    def restart_seat(self, seat_id: str) -> Dict[str, Any]: ...

    def discard_seat(self, seat_id: str, volume_id: str = "", *, keep_volume_history: bool = False) -> Dict[str, Any]:
        """Stop a seat, forget every snapshot of it (never a golden) and its volume; its record goes (``discarded``).

        The volume is the record's (``fields["volume_id"]``, a tenant
        Valkey's seat id); ``volume_id`` names it when the record is gone. A
        seat already gone is discarded. When the volume is not forgotten the
        answer fails and the record stays, so a later discard finishes.
        ``keep_volume_history`` leaves a volume that has a bucket copy and a
        generation (a Firecracker one) to its next push, which replaces both,
        for a seat started again on a blank volume; a volume with neither
        goes as always.
        """
        ...

    # --- the shelf ---

    def tenant_snapshot_id(self, tenant_id: str) -> Optional[str]:
        """The tenant's newest hibernated worker version, or None (no shelf, or nothing on it)."""
        ...

    def forget_snapshot(self, snapshot_id: str, volume_id: str = "") -> Dict[str, Any]: ...

    def forget_tenant_snapshot(self, tenant_id: str) -> None: ...

    def push_snapshot(self, snapshot_id: str = "", *, volume_id: str = "", wait_seconds: float = 0.0,
                      record: Any = None) -> Dict[str, Any]: ...

    # --- the host ---

    def running_seat_ids(self) -> Optional[Iterable[str]]:
        """The seats the substrate runs now; None when it cannot say (never "nothing runs")."""
        ...

    def shelf_status(self) -> Optional[Dict[str, Any]]: ...

    def observe_host(self) -> Optional[Dict[str, Any]]: ...

    def observe_seat_hosts(self) -> Dict[str, bool]: ...

    def reconcile_seat_registry(self, *, act: bool = True) -> Optional[Dict[str, Any]]: ...

    def seat_log_tail(self, seat_ids: List[str], *, after: float = 0.0, limit: int = 500) -> List[Dict[str, Any]]: ...

    def running_link(self, seat_id: str) -> Optional[Dict[str, Any]]:
        """The link of a workspace seat that runs now, as its substrate answers it; None otherwise.

        ``{host, port, secret}`` with this life's secret, and on a
        Firecracker host with a link port base ``routable`` (``{host,
        port}`` on the host's link address). None when the seat does not
        run, is not a workspace, is starting or stopping, or its substrate
        cannot say (logged). Asking never starts, wakes or restores a seat.
        """
        ...

    def build_bundle_disk(self, oci_image_ref: str, *, size_class: str = "", packages_only: bool = False) -> Dict[str, Any]: ...

    # --- many hosts ---

    def backends(self) -> Dict[str, "SeatBackend"]:
        """One backend per host, by host id (``MULTI_HOST``)."""
        ...

    def move_tenant(self, tenant_id: str, host_id: str = "", *, wait_seconds: float = 120.0) -> Dict[str, Any]: ...


# Every name the protocol declares; the boot check and the contract test read it.
PROTOCOL_METHODS = tuple(
    name for name, value in vars(SeatBackend).items()
    if callable(value) and not name.startswith("_") and name != "capabilities"
)


def check_backend(backend: Any) -> SeatBackend:
    """``backend`` when it keeps the contract; raises ``TypeError`` naming what it lacks."""
    missing = [name for name in PROTOCOL_METHODS if not callable(getattr(backend, name, None))]
    for attribute in ("registry_host_id", "registry_agent_url", "capabilities"):
        if not hasattr(backend, attribute):
            missing.append(attribute)
    if missing:
        raise TypeError(f"{type(backend).__name__} is not a seat backend: it lacks {', '.join(sorted(missing))}")
    return cast(SeatBackend, backend)


def get_lifecycle_backend() -> SeatBackend:
    """
    Return the configured lifecycle backend, checked against the contract.

    - MOTET_LIFECYCLE_BACKEND=docker (default): Docker backend, same host.
    - MOTET_LIFECYCLE_BACKEND=firecracker: hibernated Firecracker inventory
      on self-hosted KVM; requires MOTET_LIFECYCLE_FC_BASE_URL
      pointing at the host agent (hosting/firecracker).

    Returns:
        SeatBackend implementation.

    Raises:
        ValueError: ``MOTET_LIFECYCLE_BACKEND`` names neither backend.
        TypeError: the backend lacks a method the contract declares.
    """
    backend_name = (
        os.getenv(ENV_LIFECYCLE_BACKEND, DEFAULT_BACKEND).strip().lower()
        or DEFAULT_BACKEND
    )
    if backend_name not in KNOWN_BACKENDS:
        raise ValueError(
            f"Unknown {ENV_LIFECYCLE_BACKEND}={backend_name!r}; "
            f"known backends: {', '.join(KNOWN_BACKENDS)}"
        )
    from .backends_docker import DockerSeatBackend

    if backend_name == "firecracker":
        from .backends_fleet import FirecrackerSeatFleet
        from .registry import configured_hosts

        if not configured_hosts():
            logger.warning(
                "lifecycle_backend_firecracker_missing_url",
                message=(
                    "MOTET_LIFECYCLE_FC_BASE_URL or MOTET_LIFECYCLE_FC_HOSTS is required for the "
                    "firecracker backend; falling back to docker"
                ),
            )
            return check_backend(DockerSeatBackend())
        timeout = env_int("MOTET_LIFECYCLE_FC_TIMEOUT", 300)
        return check_backend(FirecrackerSeatFleet(
            timeout_seconds=timeout,
            token=os.getenv("MOTET_LIFECYCLE_FC_TOKEN", ""),
        ))
    return check_backend(DockerSeatBackend())


__all__ = [
    "Capability", "DEFAULT_BACKEND", "ENV_LIFECYCLE_BACKEND", "KNOWN_BACKENDS", "OUTCOMES", "OUTCOME_BUSY",
    "OUTCOME_DISCARDED", "OUTCOME_HIBERNATED", "OUTCOME_STOPPED", "PROTOCOL_METHODS", "SeatBackend",
    "SeatBackendUnsupported", "SeatStart", "check_backend", "get_lifecycle_backend", "unsupported",
]
