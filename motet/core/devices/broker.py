"""
Motet - Device broker: the service a tenant's device broker seat runs

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    A worker of kind ``device_broker`` (``motet.core.workers.components``)
    starts one ``DeviceBroker`` on its Taskiq loop at worker startup, before
    it takes work, and stops it at shutdown. Starting it also registers the
    device tools with their forwarding stubs (``motet.core.devices.tools``). The broker reads the tenant's broker key through
    the seat's lease, dials every relay in ``MOTET_DEVICE_RELAYS`` with
    that lease, and holds the tenant's device links (``DeviceLinks``). A
    device's link is accepted only from the static key on its record in
    the device registry.

    ``call`` runs one leaf on a person's device from a command on this
    worker. Core command bodies await on the Taskiq loop (the portal), so a
    call waiting on a device holds no thread; a call from another loop is
    handed to the broker's. A call may pass ``check``, which sees the
    device the call chose before it is sent (the command rules for that
    device, ``motet.core.devices.tools``). ``notify`` sends a person's
    device a desktop notice.

    After each describe the broker records what the device said in
    presence (``write_described``: its tools, how it runs commands, when it
    linked), and after each call the device the conversation used
    (``note_used``), so a turn picks the same device the broker will. A
    call on the device it last recorded for the conversation writes
    nothing (``NOTED_CONVERSATIONS`` are remembered), so a warm call costs
    no write.

    A device the broker refuses at ``ready`` (another ``device_v1``
    interface version) is recorded in presence (``write_refusal``): no turn
    shows its tools, a call does not wait for it to link, and a call that
    finds no device names it and why.

Dependencies:
    - motet.core.devices.links: the links and device selection
    - motet.core.devices.keys: the broker key from the tenant's vault
    - motet.core.devices.registry: each device's public key (``{T}:devices:keys:*``)
    - motet.core.devices.presence: what the relays hold (a call waits for such a device to link), what each
      device said at describe, why one was refused, and each conversation's last device
    - motet_sdk.link.relay: ``parse_host_port`` for ``MOTET_DEVICE_RELAYS``

Usage:
    # Worker startup (taskiq_app), when worker_kind() == KIND_DEVICE_BROKER
    await start_device_broker()

    # A device tool's forwarding stub on the broker seat
    result = await get_device_broker().call(principal_id=pid, tool="device_file_read", args={...}, deadline=30)

Notes:
    - ``MOTET_DEVICE_RELAYS`` is comma-separated ``host:port`` of each
      relay's broker port; the seat's start sets it.
    - ``DeviceBroker(device_key=...)`` replaces the registry lookup of a
      device's key (a test's fake); the seat uses the registry.
    - The seat's tenant, id and lease are its start's
      (``MOTET_WORKER_ASSIGNED_TENANT_ID``, ``MOTET_WORKER_ID``,
      ``MOTET_VAULT_AUTH_TOKEN``).
"""

from __future__ import annotations

import asyncio
import functools
import os
import time
from typing import Any, Awaitable, Dict, List, Optional, Set, Tuple, TypeVar

import structlog

from motet.core.devices.links import CallCheck, DeviceKeyLookup, DeviceLinks, DeviceRefused, DeviceUnavailable
from motet_sdk.link.noise import KeyPair
from motet_sdk.link.relay import parse_host_port

logger = structlog.get_logger(__name__)

ENV_DEVICE_RELAYS = "MOTET_DEVICE_RELAYS"
NOTED_CONVERSATIONS = 10_000
T = TypeVar("T")


def relay_addresses(raw: Optional[str] = None) -> List[Tuple[str, int]]:
    """``(host, port)`` of each relay's broker port, from ``MOTET_DEVICE_RELAYS``.

    Raises:
        ValueError: An entry is not ``host:port``.
    """
    value = os.getenv(ENV_DEVICE_RELAYS, "") if raw is None else raw
    return [parse_host_port(item, what=f"{ENV_DEVICE_RELAYS} entry") for item in value.split(",") if item.strip()]


class DeviceBroker:
    """The broker seat's links to its tenant's devices, on one event loop."""

    def __init__(self, *, tenant_id: str, seat_id: str, lease: str, keys: KeyPair,
                 relays: List[Tuple[str, int]], device_key: Optional[DeviceKeyLookup] = None) -> None:
        """``device_key`` looks up the static key on a device's record; default: the tenant's device registry."""
        self.tenant_id = tenant_id
        self.seat_id = seat_id
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._task: Optional[asyncio.Task] = None
        self._noted: Dict[str, Tuple[str, float]] = {}  # conversation -> (device, when), least recent first
        self.links = DeviceLinks(
            keys=keys, device_key=device_key or self._registry_key, lease=lease, seat_id=seat_id,
            on_describe=self._record_described, attaching=self._attaching, on_refused=self._record_refusal,
            last_used=self._last_used, note_used=self._note_used,
            relays=[functools.partial(asyncio.open_connection, host, port) for host, port in relays],
        )

    async def _registry_key(self, device_id: str, principal_id: str) -> Optional[bytes]:
        from motet.core.devices.registry import DeviceRegistry

        return await asyncio.to_thread(DeviceRegistry().public_key, self.tenant_id, principal_id, device_id)

    async def _record_described(self, device: Any) -> None:
        from motet.core.devices.presence import write_described

        await asyncio.to_thread(write_described, self.tenant_id, device.device_id, list(device.tools),
                                shell=device.shell, linked_at=device.linked_at)

    async def _last_used(self, conversation_id: str) -> Optional[str]:
        from motet.core.devices.presence import last_used

        return await asyncio.to_thread(last_used, self.tenant_id, conversation_id)

    async def _note_used(self, conversation_id: str, device_id: str) -> None:
        """Record the conversation's device, unless this broker recorded the same one within half the record's life."""
        from motet.core.devices.presence import LAST_USED_TTL_SECONDS, note_used

        now = time.monotonic()
        noted = self._noted.pop(conversation_id, None)
        if noted is not None and noted[0] == device_id and now - noted[1] < LAST_USED_TTL_SECONDS / 2:
            self._noted[conversation_id] = noted
            return
        await asyncio.to_thread(note_used, self.tenant_id, conversation_id, device_id)
        self._noted[conversation_id] = (device_id, now)
        if len(self._noted) > NOTED_CONVERSATIONS:
            self._noted.pop(next(iter(self._noted)))

    async def _record_refusal(self, device_id: str, principal_id: str, reason: str) -> None:
        from motet.core.devices.presence import write_refusal

        await asyncio.to_thread(write_refusal, self.tenant_id, device_id, reason)

    def _unlinked(self, principal_id: str, linked: Set[str]) -> Tuple[Set[str], Dict[str, str]]:
        """The person's online devices not linked here, and why the broker refused those it refused."""
        from motet.core.devices.presence import online_devices, refusals

        unlinked = set(online_devices(self.tenant_id, principal_id)) - linked
        return unlinked, refusals(self.tenant_id, sorted(unlinked))

    async def _attaching(self, principal_id: str, linked: Set[str]) -> bool:
        unlinked, refused = await asyncio.to_thread(self._unlinked, principal_id, linked)
        return bool(unlinked - set(refused))  # a refused device will not link until it is updated

    async def _with_refusals(self, principal_id: str, work: Awaitable[Dict[str, Any]]) -> Dict[str, Any]:
        """``work``; when no device can take it, the error also names the person's devices this broker refused."""
        try:
            return await work
        except DeviceUnavailable as exc:
            linked = {d.device_id for d in self.links.devices(principal_id)}
            _, refused = await asyncio.to_thread(self._unlinked, principal_id, linked)
            if not refused:
                raise
            why = "; ".join(f"device {device_id!r} was refused: {reason}" for device_id, reason in sorted(refused.items()))
            raise DeviceRefused(f"{exc}; {why}") from exc

    def start(self) -> None:
        """Hold the relay connections from the running loop until ``stop``."""
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.ensure_future(self.links.run())
        logger.info("device_broker_started", tenant_id=self.tenant_id, seat_id=self.seat_id)

    async def stop(self) -> None:
        self.links.stop()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("device_broker_stopped", tenant_id=self.tenant_id, seat_id=self.seat_id)

    async def _on_loop(self, work: Awaitable[T]) -> T:
        if self._loop is None or asyncio.get_running_loop() is self._loop:
            return await work
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(work, self._loop))  # type: ignore[arg-type]

    async def call(self, *, principal_id: str, tool: str, args: Dict[str, Any], deadline: Optional[float] = None,
                   device_id: Optional[str] = None, conversation_id: Optional[str] = None,
                   check: Optional[CallCheck] = None) -> Dict[str, Any]:
        """One leaf on the principal's device (``DeviceLinks.call``), from any loop."""
        return await self._on_loop(self._with_refusals(principal_id, self.links.call(
            principal_id=principal_id, tool=tool, args=args, deadline=deadline, device_id=device_id,
            conversation_id=conversation_id, check=check)))

    async def notify(self, *, principal_id: str, device_id: str, title: str, body: str) -> bool:
        """A desktop notice on the person's device (``DeviceLinks.notify``), from any loop; False when not linked."""
        return await self._on_loop(self.links.notify(principal_id=principal_id, device_id=device_id, title=title,
                                                     body=body))


_BROKER: Optional[DeviceBroker] = None


def get_device_broker() -> DeviceBroker:
    """This seat's broker.

    Raises:
        RuntimeError: This worker is not a device broker seat (or its broker did not start).
    """
    if _BROKER is None:
        raise RuntimeError("this worker holds no device links: device calls run on the tenant's device broker seat")
    return _BROKER


async def start_device_broker() -> DeviceBroker:
    """Start this seat's broker from its start's environment (worker startup, on the Taskiq loop)."""
    global _BROKER
    from motet.core.devices.keys import load_broker_key

    tenant_id = (os.getenv("MOTET_WORKER_ASSIGNED_TENANT_ID") or "").strip()
    seat_id = (os.getenv("MOTET_WORKER_ID") or "").strip()
    lease = (os.getenv("MOTET_VAULT_AUTH_TOKEN") or "").strip()
    relays = relay_addresses()
    missing = [name for name, value in (("MOTET_WORKER_ASSIGNED_TENANT_ID", tenant_id), ("MOTET_WORKER_ID", seat_id),
                                        ("MOTET_VAULT_AUTH_TOKEN", lease), (ENV_DEVICE_RELAYS, relays)) if not value]
    if missing:
        raise RuntimeError(f"a device broker seat starts with {', '.join(missing)} set by its seat start")
    keys = await asyncio.to_thread(load_broker_key, tenant_id)
    broker = DeviceBroker(tenant_id=tenant_id, seat_id=seat_id, lease=lease, keys=keys, relays=relays)
    broker.start()
    _BROKER = broker
    # The device tools on this seat forward to the person's device.
    from motet.core.devices.tools import register_device_tools
    from motet.core.tools.registry import registry

    register_device_tools(registry, forward=True)
    return broker


async def stop_device_broker() -> None:
    """Stop this seat's broker, if it runs (worker shutdown)."""
    global _BROKER
    broker, _BROKER = _BROKER, None
    if broker is not None:
        await broker.stop()


__all__ = ["DeviceBroker", "ENV_DEVICE_RELAYS", "get_device_broker", "relay_addresses", "start_device_broker",
           "stop_device_broker"]
