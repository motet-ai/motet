"""
Motet - Device runtime entry point: run a registered device's link from its home

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    ``python -m motet_device --home <dir>`` (or ``motet-device --home``)
    reads a device home that ``motet device register`` wrote
    (``motet_sdk.link.device_home``): the key, the registration and what
    the person shares. It dials the device relay over TLS (verified with
    the home's CA when the stack has its own) and holds the link to the
    organization's device broker until it is stopped (SIGTERM, SIGINT,
    which also close the relay connection), reconnecting after a drop.
    Each welcome from the relay hands it its next token, which it writes
    to ``device.json`` before using the link: the next connect needs it.

Dependencies:
    - motet_sdk.link.device_home: the home's files
    - motet_sdk.link.relay: RelayDeviceClient, the relay address
    - motet_sdk.link.noise: the broker's public key, checked
    - motet_device.runtime / config: the link and the person's allowlists

Usage:
    python -m motet_device --home ~/.motet/devices/default

Notes:
    - Restart it to apply a changed ``config.json``.
    - A home it cannot use (not registered, readable by others, a malformed
      relay address or broker key) exits with code 2 and says why.
    - A device no relay has held for 30 days, or whose replaced token was
      used again, is revoked: register it again (``motet device register``).
"""

from __future__ import annotations

import argparse
import asyncio
import signal
import ssl
import sys
from pathlib import Path
from typing import List, Optional

import structlog

from motet_device.config import DeviceConfig
from motet_device.runtime import DeviceRuntime
from motet_sdk.link.device_home import (
    KEY_FILE,
    RELAY_CA_FILE,
    load_or_create_key,
    load_registration,
    save_device_token,
)
from motet_sdk.link.noise import decode_public_key
from motet_sdk.link.relay import RelayDeviceClient, parse_host_port

logger = structlog.get_logger(__name__)


def build_runtime(home: Path) -> DeviceRuntime:
    """The device runtime a home describes (its link not yet opened).

    Raises:
        FileNotFoundError: The home is not registered.
        PermissionError: Its key or registration is readable by other users.
        ValueError: Its relay address or broker key is malformed.
    """
    registration = load_registration(home)
    keys = load_or_create_key(home / KEY_FILE)
    config = DeviceConfig.load(home)
    ca = home / RELAY_CA_FILE
    context = ssl.create_default_context(cafile=str(ca) if ca.exists() else None)
    host, port = parse_host_port(registration.relay_address, what="relay address")
    broker_public = decode_public_key(registration.broker_public_key)
    client = RelayDeviceClient(lambda: asyncio.open_connection(host, port, ssl=context, server_hostname=host),
                               token=registration.device_token, device_id=registration.device_id,
                               on_token=lambda token: save_device_token(home, token))
    return DeviceRuntime(config=config, keys=keys, device_id=registration.device_id, broker_public=broker_public,
                         connect=client.attached, disconnect=client.close)


async def _run(runtime: DeviceRuntime) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, runtime.stop)
    await runtime.run_forever()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="motet-device", description="Run a registered device's link.")
    parser.add_argument("--home", required=True, help="The device home motet device register wrote")
    args = parser.parse_args(argv)
    home = Path(args.home).expanduser()
    try:
        runtime = build_runtime(home)
    except (FileNotFoundError, PermissionError, ValueError) as exc:
        print(f"motet-device: {exc}", file=sys.stderr)
        return 2
    logger.info("device_runtime_starting", home=str(home), device_id=runtime.device_id)
    asyncio.run(_run(runtime))
    return 0


if __name__ == "__main__":
    sys.exit(main())
