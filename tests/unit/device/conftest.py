"""
Motet - Device test fixtures: a relay on localhost, devices that dial it, fake authenticators

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    What the device tests share:

    - ``until``: wait for a condition on the loop (5 s by default);
    - ``relay_auth``: the relay's authenticators and record writer as
      in-memory tables (``FakeRelayAuth``): device tokens to
      ``DeviceIdentity``, broker leases to ``BrokerIdentity``, and every
      record call;
    - ``start_relay``: a ``DeviceRelay`` on 127.0.0.1 with both listeners
      on free ports (``relay.port``, ``relay.broker_port``), closed after
      the test;
    - ``dial_device``: a device's ``RelayDeviceClient`` for a relay;
    - ``start_device``: a real ``DeviceRuntime`` dialing a relay's device
      port with its own ``RelayDeviceClient``, run once or forever, stopped
      after the test.

Dependencies:
    - motet.core.device_relay.server: DeviceRelay, RelayConfig, BrokerIdentity
    - motet.core.devices.registry: DeviceIdentity
    - motet_device: DeviceRuntime, DeviceConfig
    - motet_sdk.link.relay: RelayDeviceClient

Usage:
    async def test_x(start_relay, start_device, relay_auth, until):
        relay_auth.devices["ld_alice"] = DeviceIdentity(device_id="dev_alice", tenant_id="acme", principal_id="alice")
        relay = await start_relay()
        runtime = start_device(relay, "dev_alice", token="ld_alice", keys=keys, broker_public=broker.public,
                               config=DeviceConfig(folders=(tmp_path,)))
        await until(lambda: relay.snapshot()["devices"] == 1)

Notes:
    - Plain TCP on 127.0.0.1; TLS is the listener's, not the protocol's.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import pytest

from motet.core.device_relay.server import BrokerIdentity, DeviceRelay, RelayConfig
from motet.core.devices.registry import DeviceConnection, DeviceIdentity
from motet_device.config import DeviceConfig
from motet_device.runtime import DeviceRuntime
from motet_sdk.link import noise
from motet_sdk.link.relay import RelayDeviceClient

Until = Callable[..., Awaitable[None]]


async def _until(predicate: Callable[[], Any], timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.02)


@pytest.fixture()
def until() -> Until:
    """``await until(predicate, timeout=5.0)``: poll on the loop until ``predicate()`` holds."""
    return _until


@dataclass
class FakeRelayAuth:
    """The relay's authenticators on in-memory tables; ``recorded`` holds ``(device_id, connected)`` per record call.

    An accepted device token hands out the next one (``ld_<n>``), which answers for the same device; the
    tokens handed out are in ``handed``.
    """

    devices: Dict[str, DeviceIdentity] = field(default_factory=dict)
    brokers: Dict[str, BrokerIdentity] = field(default_factory=dict)
    recorded: List[Tuple[str, bool]] = field(default_factory=list)
    handed: List[str] = field(default_factory=list)

    async def device(self, token: str, device_id: str) -> Optional[DeviceConnection]:
        identity = self.devices.get(token)
        if identity is None or identity.device_id != device_id:
            return None
        next_token = f"ld_next_{len(self.handed) + 1}"
        self.handed.append(next_token)
        self.devices[next_token] = identity
        return DeviceConnection(identity=identity, next_token=next_token)

    async def broker(self, lease: str, seat_id: str) -> Optional[BrokerIdentity]:
        identity = self.brokers.get(lease)
        if identity is None:
            return None
        # A lease without a fixed seat (seat_id "") takes whatever seat id the broker names.
        return identity if identity.seat_id in ("", seat_id) else None

    async def record(self, identities: List[DeviceIdentity], connected: bool) -> None:
        self.recorded.extend((identity.device_id, connected) for identity in identities)


@pytest.fixture()
def relay_auth() -> FakeRelayAuth:
    return FakeRelayAuth()


@pytest.fixture()
async def start_relay(relay_auth: FakeRelayAuth) -> Any:
    """``await start_relay(**config)``: a started relay on free localhost ports, using ``relay_auth``."""
    relays: List[DeviceRelay] = []

    async def start(**config: Any) -> DeviceRelay:
        settings = {"host": "127.0.0.1", "port": 0, "broker_host": "127.0.0.1", "broker_port": 0,
                    "relay_id": "relay-1", "ping_interval_seconds": 0.5, **config}
        relay = DeviceRelay(RelayConfig(**settings), authenticate_device=relay_auth.device,
                            authenticate_broker=relay_auth.broker, record=relay_auth.record)
        await relay.start()
        relays.append(relay)
        return relay

    yield start
    for relay in relays:
        await relay.close()


def _dial(relay: DeviceRelay, device_id: str, token: str, *, port: Optional[int] = None) -> RelayDeviceClient:
    return RelayDeviceClient(lambda: asyncio.open_connection("127.0.0.1", port or relay.port), token=token,
                             device_id=device_id)


@pytest.fixture()
def dial_device() -> Callable[..., RelayDeviceClient]:
    """``dial_device(relay, device_id, token, port=None)``: a device's relay client (default: the device port)."""
    return _dial


@pytest.fixture()
def start_device() -> Any:
    """``start_device(relay, device_id, token=, keys=, broker_public=, config=, forever=False)``: a running device."""
    running: List[Tuple[DeviceRuntime, asyncio.Task]] = []

    def start(relay: DeviceRelay, device_id: str, *, token: str, keys: noise.KeyPair, broker_public: bytes,
              config: DeviceConfig, forever: bool = False) -> DeviceRuntime:
        client = _dial(relay, device_id, token)
        runtime = DeviceRuntime(config=config, keys=keys, device_id=device_id, broker_public=broker_public,
                                connect=client.attached, disconnect=client.close)
        task = asyncio.ensure_future(runtime.run_forever() if forever else runtime.run_once())
        running.append((runtime, task))
        return runtime

    yield start
    for runtime, task in running:
        runtime.stop()
        task.cancel()
