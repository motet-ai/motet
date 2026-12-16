"""
Motet - Preview relay entry point

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Runs the preview relay from environment settings:
    ``MOTET_PREVIEW_RELAY_LISTEN`` (host:port workspaces dial, default
    0.0.0.0:6395), ``MOTET_PREVIEW_RELAY_HTTP_LISTEN`` (host:port the
    browsers' requests arrive on, behind nginx, default 0.0.0.0:8095),
    ``MOTET_PREVIEW_RELAY_PUBLIC_URL`` (the preview base URL, e.g.
    ``https://preview.example``; unset, the relay withdraws its
    announcement and serves no preview), ``MOTET_PREVIEW_RELAY_DIAL``
    (what workspaces dial: ``tls://<public name>:6395`` deployed,
    ``tcp://host.docker.internal:6395`` locally),
    ``MOTET_PREVIEW_RELAY_MOTET_URL`` (Motet's origin, where the owner
    opens and wakes a preview), ``MOTET_PREVIEW_RELAY_TLS_CERT`` /
    ``_TLS_KEY`` (TLS on the workspace port; plain without),
    ``MOTET_PREVIEW_RELAY_PING_SECONDS`` (30). Its Valkey client uses
    ``MOTET_REDIS_URL``: it is a platform process.

Dependencies:
    - motet.core.preview_relay.server
    - motet.core.previews.store: PreviewStore
    - motet.core.distributed.seats.registry: the tenant's idle clock

Usage:
    python -m motet.core.preview_relay

Notes:
    - Each HTTP request through it clears the tenant's idle mark (at most
      once per 30 s a tenant), so the idle release counts it as activity.
    - SIGTERM or SIGINT closes both listeners and every connection.
"""

import asyncio
import signal

from motet.core.previews.store import PreviewStore

from .server import PreviewRelay, PreviewRelayConfig


def touch_tenant(tenant_id: str) -> None:
    """The tenant was used: its idle clock starts again at the sweep's next look."""
    from motet.core.distributed.seats.registry import get_seat_registry

    get_seat_registry().clear_idle(tenant_id)


async def _serve() -> None:
    relay = PreviewRelay(PreviewRelayConfig.from_env(), store=PreviewStore(), touch=touch_tenant)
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
    # Each request is its preview's tenant's work: the store wakes that tenant's Valkey only (``PreviewStore``).
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
