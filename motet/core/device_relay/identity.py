"""
Motet - Device relay identity: who a device token and a broker lease are

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    The relay's two authenticators and its record writer, on the platform's
    registries:

    - a device token is the device registry's (``connect``), for the
      device id it claims, not revoked, not idle 30 days, its tenant
      enabled; the registry records the connect and hands out the next
      token, which the relay puts in the device's welcome;
    - a broker seat's lease is the seat registry's (``verify_lease``) and
      names a ``device_broker`` seat with that seat id;
    - which of a person's devices are connected goes to the tenant's
      presence record (``motet.core.devices.presence``); a device that goes
      is marked seen in the registry (``mark_seen``), where its idle time
      starts.

    Registry reads are blocking, so each runs off the event loop.

Dependencies:
    - motet.core.devices.registry: DeviceRegistry.connect / mark_seen and the DeviceConnection it answers with
    - motet.core.distributed.seats.registry: verify_lease, DEVICE_BROKER_SEAT_ROLE
    - motet.core.devices.presence: the connected-devices record

Usage:
    from motet.core.device_relay.identity import authenticate_broker, authenticate_device, record_devices

Notes:
    - The relay refreshes every connected device each ping round; an entry
      it stopped refreshing ages out (``presence.ONLINE_FRESH_SECONDS``).
"""

from __future__ import annotations

import asyncio
from typing import List, Optional

import structlog

from motet.core.device_relay.server import BrokerIdentity
from motet.core.devices.registry import DeviceConnection, DeviceIdentity, DeviceRegistry

logger = structlog.get_logger(__name__)


def _device(token: str, device_id: str) -> Optional[DeviceConnection]:
    if not token or not device_id:
        return None
    return DeviceRegistry().connect(token, device_id)


def _broker(lease: str, seat_id: str) -> Optional[BrokerIdentity]:
    from motet.core.distributed.seats.registry import DEVICE_BROKER_SEAT_ROLE, get_seat_registry

    if not lease or not seat_id:
        return None
    session = get_seat_registry().verify_lease(lease)
    if session is None or session.seat_id != seat_id or session.role != DEVICE_BROKER_SEAT_ROLE:
        return None
    if not session.tenant_id:
        return None
    return BrokerIdentity(seat_id=session.seat_id, tenant_id=session.tenant_id)


async def authenticate_device(token: str, device_id: str) -> Optional[DeviceConnection]:
    return await asyncio.to_thread(_device, token, device_id)


async def authenticate_broker(lease: str, seat_id: str) -> Optional[BrokerIdentity]:
    return await asyncio.to_thread(_broker, lease, seat_id)


def _record(identities: List[DeviceIdentity], connected: bool) -> None:
    from motet.core.devices.presence import mark_online

    mark_online(identities, connected)
    if not connected:
        registry = DeviceRegistry()
        for identity in identities:
            registry.mark_seen(identity.tenant_id, identity.device_id)


async def record_devices(identities: List[DeviceIdentity], connected: bool) -> None:
    await asyncio.to_thread(_record, identities, connected)


__all__ = ["authenticate_broker", "authenticate_device", "record_devices"]
