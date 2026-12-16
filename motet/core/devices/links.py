"""
Motet - Device links: the device broker seat's live links to its tenant's devices

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    ``DeviceLinks`` is the trusted side of every device link a tenant's
    device broker seat holds. It dials each relay with the seat's lease
    (``motet_sdk.link.relay.RelayBrokerClient``), accepts each device's
    Noise IK session only from the static key on the device record,
    answers the device's ``ready``, asks it ``describe``, and keeps what
    each device offers now.

    ``call`` runs one leaf on a device and returns its raw result:

    - **Selection.** The device the call names; else the one this
      conversation last used (``last_used``, the tenant's record the
      broker keeps with ``note_used``); else the principal's most recently
      connected device (``presence.choose_device``, the order a turn reads
      too). A device takes only its owner's calls.
    - **Check.** ``check`` sees the chosen device before the call is sent
      and may refuse it (``CallRefused``): the broker holds a command to
      the rules for that device there.
    - **Offline.** No connected device of the principal offering the tool is
      an error at once (``DeviceUnavailable``), unless a relay holds a
      device of the principal that has not linked here yet (``attaching``:
      the broker just woke, or the device just reconnected). Then the call
      waits for it to link, at most ``READY_TIMEOUT_SECONDS`` and never past
      its deadline.
    - **Limits.** Per device, the calls in flight the device said it takes
      (``Busy`` past it); per tenant, ``max_calls_in_flight``.
    - **Deadlines.** The call's deadline goes to the device, and the broker
      cancels the call when its own wait ends first.

Dependencies:
    - motet_sdk.link: relay client, Noise session, peer, device_v1 interface
    - asyncio

Usage:
    links = DeviceLinks(keys=broker_keys, device_key=lookup, relays=[open_relay], lease=lease, seat_id=seat_id)
    asyncio.ensure_future(links.run())
    result = await links.call(principal_id="alice", tool="device_file_read", args={"path": "/x"}, deadline=30)

Notes:
    - Runs on one event loop: links, sessions and calls in flight are
      futures, so a call waiting minutes on a laptop holds no thread.
    - ``attaching`` reads the relays' presence record; without it a call
      never waits.
    - A device is described once per link; a device whose person changed
      what it shares restarts its runtime, and its new link describes it
      again. ``READY_TIMEOUT_SECONDS`` (the SDK's, as on the device) bounds
      ``ready`` and that ``describe``.
    - ``describe``'s ``warnings`` (commands run without a sandbox, or are
      refused because none starts) are kept on the link and logged at
      warning; its ``shell`` (sandboxed, escalation, the device's deny
      list) is kept on the link for the command check.
    - ``notify`` sends the person's device a desktop notice (no reply).
    - ``ready`` refuses a device whose protocol or device interface version
      is not this broker's (``INTERFACE_VERSION``), with the cause: an older
      ``motet-device`` would send what this broker no longer takes.
      ``on_refused`` is told (the broker records it in presence).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set

import structlog

from motet_sdk.link import noise, session
from motet_sdk.link.device import (
    E_BUSY,
    E_PROTOCOL,
    INTERFACE_VERSION,
    PROTOCOL_NAME,
    PROTOCOL_VERSION,
    READY_TIMEOUT_SECONDS,
)
from motet.core.devices.presence import choose_device
from motet_sdk.link.peer import SIDE_BROKER, LinkError, LinkPeer
from motet_sdk.link.relay import ChannelStream, OpenConnection, RelayBrokerClient, RelayError

logger = structlog.get_logger(__name__)

# (device id, its owner) -> the static key on the device's record, else None.
DeviceKeyLookup = Callable[[str, str], Awaitable[Optional[bytes]]]
# Told what a device offers after its describe (the broker records it for tool visibility).
DescribeHook = Callable[["DeviceLink"], Awaitable[None]]
# (device id, its owner, why) when ready refuses a device (the broker records it in presence).
RefusedHook = Callable[[str, str, str], Awaitable[None]]
# (principal, the device ids linked here for them) -> True when a relay holds one of theirs not among them.
AttachingLookup = Callable[[str, Set[str]], Awaitable[bool]]
# The device a conversation's last device call ran on, and noting it after a call.
LastUsedLookup = Callable[[str], Awaitable[Optional[str]]]
UsedHook = Callable[[str, str], Awaitable[None]]
# Sees the device a call chose before the call is sent; raises CallRefused to refuse it.
CallCheck = Callable[["DeviceLink"], Awaitable[None]]
RELAY_RETRY_SECONDS = 2.0
DEADLINE_GRACE_SECONDS = 2.0


class DeviceUnavailable(Exception):
    """No connected device of the principal can take this call."""


class DeviceRefused(DeviceUnavailable):
    """No device can take the call, and the broker refused one of the principal's (its runtime must be updated)."""


class CallRefused(Exception):
    """The broker's check refused the call on the device it chose (the rules for the person's device)."""


@dataclass
class DeviceLink:
    """One connected device, as the broker knows it."""

    device_id: str
    principal_id: str
    peer: LinkPeer
    tools: List[str] = field(default_factory=list)
    folders: List[str] = field(default_factory=list)
    max_calls: int = 1
    in_flight: int = 0
    runtime_version: str = ""
    warnings: List[str] = field(default_factory=list)
    shell: Dict[str, Any] = field(default_factory=dict)
    linked_at: float = field(default_factory=time.time)


class DeviceLinks:
    """Every device link of one broker seat, and the calls on them."""

    def __init__(self, *, keys: noise.KeyPair, device_key: DeviceKeyLookup, relays: Sequence[OpenConnection],
                 lease: str, seat_id: str, max_calls_in_flight: int = 256,
                 on_describe: Optional[DescribeHook] = None, attaching: Optional[AttachingLookup] = None,
                 on_refused: Optional[RefusedHook] = None, last_used: Optional[LastUsedLookup] = None,
                 note_used: Optional[UsedHook] = None) -> None:
        self._keys = keys
        self._device_key = device_key
        self._on_describe = on_describe
        self._on_refused = on_refused
        self._relays = list(relays)
        self._lease = lease
        self.seat_id = seat_id
        self._links: Dict[str, DeviceLink] = {}
        self._last_used = last_used
        self._note_used = note_used
        self._budget = asyncio.Semaphore(max_calls_in_flight)
        self._tasks: set = set()
        self._stopping = False
        self._attaching = attaching
        # Set (and replaced) whenever a device links: wakes calls waiting for one.
        self._linked = asyncio.Event()

    # --- links ---

    async def run(self) -> None:
        """Hold a connection to every relay until stopped, reconnecting after a drop."""
        await asyncio.gather(*(self._hold_relay(open_relay) for open_relay in self._relays))

    def stop(self) -> None:
        self._stopping = True
        for task in list(self._tasks):
            task.cancel()

    async def _hold_relay(self, open_relay: OpenConnection) -> None:
        while not self._stopping:
            client = RelayBrokerClient(open_relay, lease=self._lease, seat_id=self.seat_id)
            try:
                async for channel in client.channels():
                    self._spawn(self._serve_channel(channel))
            except (RelayError, ConnectionError, OSError) as exc:
                logger.warning("device_broker_relay_lost", seat_id=self.seat_id, error=str(exc),
                               error_type=type(exc).__name__)
            if not self._stopping:
                await asyncio.sleep(RELAY_RETRY_SECONDS)

    def _spawn(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _accepts(self, device_id: str, principal_id: str, static: bytes) -> bool:
        expected = await self._device_key(device_id, principal_id)
        return expected is not None and expected == static

    async def _serve_channel(self, channel: ChannelStream) -> None:
        device_id = channel.device_id
        try:
            link = await session.accept(channel.reader, channel.writer, keys=self._keys, device_id=device_id,
                                        check_static=lambda static: self._accepts(device_id, channel.principal_id, static))
        except (session.LinkRefused, session.LinkClosed, noise.NoiseError) as exc:
            logger.warning("device_broker_link_refused", device_id=device_id, error=str(exc))
            channel.writer.close()
            return
        ready = asyncio.Event()

        async def on_ready(params: Dict[str, Any]) -> Dict[str, Any]:
            if params["device_id"] != device_id:
                raise LinkError(E_PROTOCOL, "the device names another device than its link")
            refusal = _ready_refusal(params)
            if refusal:
                logger.error("device_broker_device_refused", device_id=device_id, principal_id=channel.principal_id,
                             reason=refusal)
                if self._on_refused is not None:
                    try:
                        await self._on_refused(device_id, channel.principal_id, refusal)
                    except Exception as exc:  # the refusal stands; only its record is missing
                        logger.error("device_broker_refused_hook_failed", device_id=device_id, error=str(exc),
                                     error_type=type(exc).__name__)
                raise LinkError(E_PROTOCOL, f"{refusal}; update motet-device")
            ready.set()
            return {"accepted": True, "protocol_version": PROTOCOL_VERSION, "interface_version": INTERFACE_VERSION}

        peer = LinkPeer(link, side=SIDE_BROKER, handlers={"ready": on_ready})
        device = DeviceLink(device_id=device_id, principal_id=channel.principal_id, peer=peer)
        serving = asyncio.ensure_future(peer.run())
        try:
            await asyncio.wait_for(ready.wait(), READY_TIMEOUT_SECONDS)
            await self._describe(device)
            previous = self._links.get(device_id)
            self._links[device_id] = device
            if previous is not None:
                await previous.peer.link.close()
            linked, self._linked = self._linked, asyncio.Event()
            linked.set()
            logger.info("device_broker_device_linked", device_id=device_id, principal_id=device.principal_id,
                        tools=device.tools)
            await serving
        except (asyncio.TimeoutError, LinkError, ConnectionError) as exc:
            logger.warning("device_broker_link_failed", device_id=device_id, error=str(exc),
                           error_type=type(exc).__name__)
        finally:
            serving.cancel()
            if self._links.get(device_id) is device:
                del self._links[device_id]
                logger.info("device_broker_device_unlinked", device_id=device_id)
            await link.close()

    async def _describe(self, device: DeviceLink) -> None:
        answer = await device.peer.request("describe", {}, timeout=READY_TIMEOUT_SECONDS)
        device.tools = list(answer["tools"])
        device.folders = list(answer["folders"])
        device.max_calls = max(1, int(answer["max_calls"]))
        device.runtime_version = str(answer["runtime_version"])
        device.warnings = [str(w) for w in answer.get("warnings") or ()]
        device.shell = dict(answer.get("shell") or {})
        if device.warnings:
            logger.warning("device_broker_device_warnings", device_id=device.device_id, warnings=device.warnings)
        if self._on_describe is not None:
            try:
                await self._on_describe(device)
            except Exception as exc:  # the link serves on; visibility catches up at the next describe
                logger.error("device_broker_describe_hook_failed", device_id=device.device_id, error=str(exc),
                             error_type=type(exc).__name__)

    # --- what the broker offers ---

    def devices(self, principal_id: Optional[str] = None) -> List[DeviceLink]:
        """Connected devices, newest first; only ``principal_id``'s when given."""
        found = [d for d in self._links.values() if principal_id is None or d.principal_id == principal_id]
        return sorted(found, key=lambda d: d.linked_at, reverse=True)

    def _select(self, principal_id: str, tool: str, device_id: Optional[str], last: Optional[str]) -> DeviceLink:
        if device_id:
            named = self._links.get(device_id)
            if named is None or named.principal_id != principal_id:
                raise DeviceUnavailable(f"device {device_id!r} of {principal_id} is not connected")
            if tool not in named.tools:
                raise DeviceUnavailable(f"device {device_id!r} does not offer {tool} now")
            return named
        mine = [d for d in self.devices(principal_id) if tool in d.tools]
        chosen = choose_device([d.device_id for d in mine], named=None, last=last)
        if chosen is None:
            raise DeviceUnavailable(f"no connected device of {principal_id} offers {tool}")
        return self._links[chosen]

    async def _select_attached(self, principal_id: str, tool: str, device_id: Optional[str],
                               conversation_id: Optional[str], until: Optional[float]) -> DeviceLink:
        """``_select``; while a device of the principal is still attaching, wait for it to link (not past ``until``)."""
        end = time.monotonic() + READY_TIMEOUT_SECONDS
        if until is not None:
            end = min(end, until)
        # The conversation's last device decides only between several of the person's devices.
        several = not device_id and len([d for d in self.devices(principal_id) if tool in d.tools]) > 1
        last = await self._last_used(conversation_id) if several and self._last_used is not None and conversation_id \
            else None
        while True:
            try:
                return self._select(principal_id, tool, device_id, last)
            except DeviceUnavailable:
                left = end - time.monotonic()
                linked = {d.device_id for d in self.devices(principal_id)}
                if self._attaching is None or left <= 0 or not await self._attaching(principal_id, linked):
                    raise
                logger.info("device_broker_call_waits_for_link", principal_id=principal_id, tool=tool,
                            wait_seconds=round(left, 1))
                try:
                    await asyncio.wait_for(self._linked.wait(), left)
                except asyncio.TimeoutError:
                    pass

    async def call(self, *, principal_id: str, tool: str, args: Dict[str, Any], deadline: Optional[float] = None,
                   device_id: Optional[str] = None, conversation_id: Optional[str] = None,
                   check: Optional[CallCheck] = None) -> Dict[str, Any]:
        """Run one leaf on the principal's device; its raw result (``LinkError`` with the device's named error,
        ``CallRefused`` when ``check`` refuses the device it chose)."""
        until = time.monotonic() + deadline if deadline is not None else None
        device = await self._select_attached(principal_id, tool, device_id, conversation_id, until)
        if check is not None:
            await check(device)
        if until is not None:
            deadline = max(0.0, until - time.monotonic())
        if device.in_flight >= device.max_calls:
            raise LinkError(E_BUSY, f"device {device.device_id!r} already runs {device.max_calls} call(s)")
        call_id = uuid.uuid4().hex
        params = {"call": call_id, "tool": tool, "args": args, "deadline_seconds": deadline, "principal_id": principal_id}
        async with self._budget:
            device.in_flight += 1
            try:
                wait = deadline + DEADLINE_GRACE_SECONDS if deadline is not None else None
                result: Dict[str, Any] = await device.peer.request("call", params, timeout=wait)  # a leaf result
            except (asyncio.TimeoutError, asyncio.CancelledError):
                try:
                    await device.peer.notify("cancel", {"call": call_id, "reason": "the broker stopped waiting"})
                except (ConnectionError, OSError) as exc:
                    # The link is gone, and the call with it; the device cancels what it ran when its link closes.
                    logger.info("device_broker_cancel_not_delivered", device_id=device.device_id, call=call_id,
                                error_type=type(exc).__name__)
                raise
            finally:
                device.in_flight -= 1
        if conversation_id and self._note_used is not None:
            try:
                await self._note_used(conversation_id, device.device_id)
            except Exception as exc:  # the call ran; the next one in this conversation may pick another device
                logger.warning("device_broker_last_used_not_noted", device_id=device.device_id, error=str(exc),
                               error_type=type(exc).__name__)
        return result

    async def notify(self, *, principal_id: str, device_id: str, title: str, body: str) -> bool:
        """Send the person's device a desktop notice; False when that device of theirs is not linked here."""
        device = self._links.get(device_id)
        if device is None or device.principal_id != principal_id:
            return False
        await device.peer.notify("notify", {"title": title[:200], "body": body[:1000]})
        return True


def _ready_refusal(params: Dict[str, Any]) -> str:
    """Why this broker refuses a device's ``ready`` (its protocol or device interface version), else ''.

    The device is told to update motet-device with it; a call that finds no
    device names the reason and asks the person to (``tools.forwarding_stub``).
    """
    protocol, interface, runtime = params["protocol"], params["interface"], params["runtime"]
    if protocol.get("name") != PROTOCOL_NAME or protocol.get("version") != PROTOCOL_VERSION:
        return (f"it speaks {protocol.get('name')}/{protocol.get('version')} and this broker serves "
                f"{PROTOCOL_NAME}/{PROTOCOL_VERSION}")
    if interface.get("version") != INTERFACE_VERSION:
        return (f"its {runtime.get('name')} {runtime.get('version')} speaks device interface {interface.get('version')} "
                f"and this broker serves version {INTERFACE_VERSION}")
    return ""


__all__ = ["AttachingLookup", "CallCheck", "CallRefused", "DescribeHook", "DeviceKeyLookup", "DeviceLink", "DeviceLinks",
           "DeviceRefused", "DeviceUnavailable", "LastUsedLookup", "RefusedHook", "UsedHook"]
