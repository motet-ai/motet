"""
Motet - Valkey gateway control client: a seat backend's word to the gateway before a tenant Valkey sleeps

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    The gateway is the front of the tenant Valkeys it reaches
    (``front.TenantFront``). Whoever stops a tenant's Valkey for a sleep
    asks the gateway first, on its control socket, to quiesce that tenant:
    hold new connections, let the replies in flight arrive and detach its
    idle connections. A gateway whose clients still use the Valkey answers
    ``busy`` (unless forced). After the stop it hears ``asleep`` (or
    ``resume`` when the stop failed), and after a start ``awake``. On a
    Firecracker host the host agent does this (``motet_firecracker
    .gateway_control``, the same protocol); on a stack of Docker seats the
    platform's Docker backend does, over a socket in a volume it shares with
    the gateway.

Dependencies:
    - socket / json (stdlib)

Usage:
    from motet.core.valkey_gateway.control import ask_gateway

    answer = ask_gateway("/run/motet-valkey-gateway/control.sock", "quiesce", "acme")
    if not answer["ok"]:
        ...  # keep the Valkey up

Notes:
    - No socket, or one nobody listens on: no gateway runs, so no client can
      be mid-command; the answer is ``ok`` with a note.
    - One JSON line each way; a gateway that does not answer within
      ``timeout`` is not ``ok``.
"""

from __future__ import annotations

import json
import os
import socket
from typing import Any, Dict

import structlog

logger = structlog.get_logger(__name__)


def ask_gateway(path: str, op: str, tenant_id: str, *, force: bool = False, timeout: float = 10.0) -> Dict[str, Any]:
    """Send ``op`` for ``tenant_id`` to the gateway's control socket; its answer (``ok`` and, when not, ``error``)."""
    if not path or not os.path.exists(path):
        return {"ok": True, "note": "no gateway control socket"}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(path)
            request: Dict[str, Any] = {"op": op, "tenant": tenant_id, **({"force": True} if force else {})}
            sock.sendall(json.dumps(request).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
    except (ConnectionRefusedError, FileNotFoundError) as exc:
        logger.warning("valkey_gateway_control_no_listener", path=path, error=str(exc))
        return {"ok": True, "note": "no gateway listening"}
    except OSError as exc:
        logger.error("valkey_gateway_control_failed", op=op, tenant_id=tenant_id, error=str(exc))
        return {"ok": False, "error": f"gateway control: {exc}"}
    try:
        answer = json.loads(data or b"{}")
    except ValueError:
        answer = {}
    if not isinstance(answer, dict) or "ok" not in answer:
        return {"ok": False, "error": f"gateway control answered {data[:120]!r}"}
    return answer


__all__ = ["ask_gateway"]
