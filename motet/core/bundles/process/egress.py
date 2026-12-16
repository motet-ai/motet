"""
Motet - Bundle Process Egress Proxy (the seat's)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    The seat runtime's egress proxy for its bundle process: the SDK's
    ``motet_sdk.process.egress_proxy.EgressProxy`` (CONNECT and plain HTTP
    on a Unix socket, to public addresses only; the local runtime stand-in
    serves the same one) with this runtime's structured log lines
    (``bundle_egress``, ``bundle_egress_refused``, ``bundle_egress_failed``).
    A refused or failed destination is also a line on the tenant's seat
    log (``motet.core.seat.tenant_log``, source ``egress``), so the bundle's
    author sees why a request did not go out. ``log_egress`` is that
    logging on its own: a skill workspace's proxy logs through it too.
    ``hosts`` holds the proxy to the hosts the bundle's ``config/exec.yaml``
    declares (``network``): the seat's process manager passes them, and a
    destination that is not one of them is refused like a non-public one.

Dependencies:
    - motet_sdk.process.egress_proxy: the proxy and its destination policy
    - structlog: one line per tunnel

Usage:
    proxy = EgressProxy("/run/motet/bundle/egress.sock", bundle_id="hosted-demo")
    listed = EgressProxy("/run/motet/bundle/egress.sock", bundle_id="crm-tools", hosts=("api.example.com",))
    proxy.start()
    proxy.close()          # quiesce or stop: no socket survives into a snapshot
"""

from __future__ import annotations

import socket
from typing import Any, Iterable, Optional

import structlog

from motet_sdk.process.egress_proxy import EGRESS_SOCKET_NAME
from motet_sdk.process.egress_proxy import EgressProxy as _Proxy

logger = structlog.get_logger(__name__)


def log_egress(level: str, event: str, **fields: Any) -> None:
    getattr(logger, level, logger.info)(event, **fields)
    # A refused or failed destination is the author's to fix: it goes to the
    # tenant's seat log too (a no-op outside a seat).
    from motet.core.seat import tenant_log

    tenant_log.emit_egress(event, **fields)


class EgressProxy(_Proxy):
    """The SDK's egress proxy, logging through the runtime's structured logger."""

    def __init__(self, socket_path: str, *, bundle_id: str = "", hosts: Optional[Iterable[str]] = None,
                 resolve=socket.getaddrinfo, connect=socket.create_connection) -> None:
        super().__init__(socket_path, bundle_id=bundle_id, hosts=hosts, resolve=resolve, connect=connect,
                         log=log_egress)


__all__ = ["EGRESS_SOCKET_NAME", "EgressProxy", "log_egress"]
