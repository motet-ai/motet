"""
Motet - Device Broker Seat Wake

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    What a tenant's device broker seat does with each wake, and around each
    listen. The golden is one per host on the ``worker-base`` image and
    names no tenant; the wake payload carries ``worker_kind``
    (``device_broker``), ``assigned_tenant_id`` and ``device_relays``, the
    broker port of each device relay (``host:port``, comma-separated) as
    the host agent configures it.

    1. ``apply_device_broker_wake`` (from ``entry._apply_seat``) takes the
       kind and tenant (``worker_assignment.adopt_seat_kind``), so the
       worker serves only the ``core.device`` component for that tenant,
       and sets ``MOTET_DEVICE_RELAYS``.
    2. ``start_on_listen`` (from the listen loop, before the seat takes
       work) starts the broker on that loop: it reads the tenant's broker
       key through the seat's lease, dials every relay and registers the
       device tools' forwarding stubs. A call that arrives before a device
       has linked again waits for it (``DeviceLinks``).
    3. ``stop_before_snapshot`` (from the listen loop's end, before the loop
       closes) stops the broker: its relay connections close and the
       snapshot holds no live link. The next wake starts a new broker.

Dependencies:
    - motet.core.workers.worker_assignment: adopt_seat_kind
    - motet.core.workers.components: ``KIND_DEVICE_BROKER``, worker_kind
    - motet.core.devices.broker: start / stop, ``MOTET_DEVICE_RELAYS``

Usage:
    from motet.core.seat import device_broker
    device_broker.apply_device_broker_wake(resume_payload)   # entry._apply_seat
    await device_broker.start_on_listen()                    # seat.worker, on the listen loop
    await device_broker.stop_before_snapshot()               # seat.worker, before the loop closes

Notes:
    - A wake with no ``device_relays`` is refused: the broker could link no
      device.
    - ``start_on_listen`` and ``stop_before_snapshot`` do nothing on a seat
      of another kind, so the listen loop calls them on every seat.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Dict


def _log(message: str) -> None:
    print(f"[seat-device-broker] {message}", file=sys.stderr, flush=True)


def apply_device_broker_wake(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Apply a device broker seat's wake payload.

    Raises:
        RuntimeError: The payload names another kind, no tenant or no relay.
        ValueError: A relay is not ``host:port``.
    """
    from motet.core.devices.broker import ENV_DEVICE_RELAYS, relay_addresses
    from motet.core.workers.components import KIND_DEVICE_BROKER
    from motet.core.workers.worker_assignment import adopt_seat_kind

    relays = str(payload.get("device_relays") or "").strip()
    if not relay_addresses(relays):
        raise RuntimeError("a device broker seat's wake names no device relay")
    tenant_id = adopt_seat_kind(KIND_DEVICE_BROKER, payload)
    os.environ[ENV_DEVICE_RELAYS] = relays
    _log(f"DEVICE_BROKER_SEAT_WAKE tenant={tenant_id} relays={relays}")
    return {"tenant_id": tenant_id, "worker_kind": KIND_DEVICE_BROKER, "device_relays": relays}


def _is_broker() -> bool:
    from motet.core.workers.components import KIND_DEVICE_BROKER, worker_kind

    return worker_kind() == KIND_DEVICE_BROKER


async def start_on_listen() -> None:
    """Start the broker on the running listen loop, when this seat is a device broker."""
    if not _is_broker():
        return
    from motet.core.devices.broker import start_device_broker

    await start_device_broker()
    _log("DEVICE_BROKER_STARTED")


async def stop_before_snapshot() -> None:
    """Stop the broker and close its relay connections, when this seat is a device broker."""
    if not _is_broker():
        return
    from motet.core.devices.broker import stop_device_broker

    await stop_device_broker()
    _log("DEVICE_BROKER_STOPPED")


__all__ = ["apply_device_broker_wake", "start_on_listen", "stop_before_snapshot"]
