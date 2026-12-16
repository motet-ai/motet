"""
Motet - Device relay entry point

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Runs the device relay from environment settings:
    ``MOTET_DEVICE_RELAY_LISTEN`` (host:port devices dial, default
    0.0.0.0:6393), ``MOTET_DEVICE_RELAY_BROKER_LISTEN`` (host:port broker
    seats dial on the platform network, default 0.0.0.0:6394),
    ``MOTET_DEVICE_RELAY_TLS_CERT`` / ``_TLS_KEY`` (TLS on the device
    port; plain TCP without, which only tests use; it waits for the files,
    looking every ``MOTET_DEVICE_RELAY_CERTIFICATE_WAIT_SECONDS`` (30), and
    loads a renewed certificate at the next ping round),
    ``MOTET_DEVICE_RELAY_ID`` (default the host name),
    ``MOTET_DEVICE_RELAY_HELLO_TIMEOUT_SECONDS`` (10),
    ``MOTET_DEVICE_RELAY_PING_SECONDS`` (30),
    ``MOTET_DEVICE_RELAY_MAX_DEVICES_PER_TENANT`` (1000). Its Valkey client
    (registries, records) uses ``MOTET_REDIS_URL``: it is a platform process.

Dependencies:
    - motet.core.device_relay.server / identity

Usage:
    python -m motet.core.device_relay

Notes:
    - A listen address that is not ``host:port`` stops it at start.
    - SIGTERM or SIGINT closes both listeners and every connection and exits.
"""

import asyncio
import signal

from .identity import authenticate_broker, authenticate_device, record_devices
from .server import DeviceRelay, RelayConfig


async def _serve() -> None:
    relay = DeviceRelay(RelayConfig.from_env(), authenticate_device=authenticate_device,
                        authenticate_broker=authenticate_broker, record=record_devices)
    serving = asyncio.create_task(relay.serve_forever())
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    stopping = asyncio.create_task(stop.wait())
    await asyncio.wait({serving, stopping}, return_when=asyncio.FIRST_COMPLETED)
    if serving.done():
        serving.result()
        return
    serving.cancel()
    await relay.close()


def main() -> None:
    # A device's connection is its tenant's use: the presence and registry writes wake that tenant only.
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
