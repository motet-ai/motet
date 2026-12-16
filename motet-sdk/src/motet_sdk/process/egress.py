"""
Motet SDK - The bundle process's way out: a loopback forwarder to the runtime's egress proxy.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    A hosted bundle's process has no network of its own: only loopback.
    When the runtime gives it an egress socket (``MOTET_BUNDLE_EGRESS_SOCKET``),
    the process listens on ``127.0.0.1:MOTET_BUNDLE_EGRESS_PORT`` and copies
    each connection to that Unix socket, where the runtime's proxy answers
    ``CONNECT`` and plain HTTP to public addresses. The runtime sets
    ``HTTP_PROXY`` / ``HTTPS_PROXY`` to this address, so ``requests``,
    ``httpx``, ``urllib`` and most HTTP clients use it without the bundle's
    code knowing. A client that ignores the proxy variables, or a protocol
    other than HTTP and TLS through ``CONNECT``, has no route out.

Dependencies:
    - socket, threading (stdlib only)

    Run as a script (``python -I egress.py --socket PATH --port N``), it
    is a skill workspace's forwarder: it runs in the workspace's network
    namespace, prints ``EGRESS_FORWARDING pid=<pid> port=<port>`` once it
    listens, and forwards until it is killed. It imports nothing but the
    standard library, so any Python runs it.

Usage:
    from motet_sdk.process.egress import start_from_environment

    start_from_environment()   # before the bundle is imported (the host does this)

    python3 -I egress.py --socket /run/motet/workspace-egress/egress.sock --port 18080

Notes:
    - Started by ``motet_sdk.process.host`` in ``serve`` mode only; ``describe``
      runs with no network and no egress.
    - The forwarder holds no state: a runtime that closes the socket for a
      snapshot just ends the copies in flight.
"""

from __future__ import annotations

import os
import socket
import threading
from typing import List, Optional, Tuple

ENV_EGRESS_SOCKET = "MOTET_BUNDLE_EGRESS_SOCKET"
ENV_EGRESS_PORT = "MOTET_BUNDLE_EGRESS_PORT"
DEFAULT_EGRESS_PORT = 18080
CHUNK = 64 * 1024


def _copy(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            chunk = src.recv(CHUNK)
            if not chunk:
                break
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _forward(conn: socket.socket, unix_path: str) -> None:
    upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        upstream.connect(unix_path)
    except OSError:
        conn.close()
        upstream.close()
        return
    back = threading.Thread(target=_copy, args=(upstream, conn), daemon=True, name="egress-in")
    back.start()
    _copy(conn, upstream)
    back.join()
    for sock in (conn, upstream):
        try:
            sock.close()
        except OSError:
            pass


class EgressForwarder:
    """``127.0.0.1:port`` → the runtime's egress socket, one thread pair per connection."""

    def __init__(self, unix_path: str, port: int = DEFAULT_EGRESS_PORT) -> None:
        self.unix_path = unix_path
        self.port = int(port)
        self._listener: Optional[socket.socket] = None

    @property
    def address(self) -> Tuple[str, int]:
        return "127.0.0.1", self.port

    def start(self) -> "EgressForwarder":
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(self.address)
        listener.listen(64)
        self.port = listener.getsockname()[1]
        self._listener = listener
        threading.Thread(target=self._accept_loop, args=(listener,), daemon=True, name="egress-forwarder").start()
        return self

    def _accept_loop(self, listener: socket.socket) -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=_forward, args=(conn, self.unix_path), daemon=True, name="egress-conn").start()

    def close(self) -> None:
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
            self._listener = None


def start_from_environment(environ: Optional[dict] = None) -> Optional[EgressForwarder]:
    """Start the forwarder when the runtime named an egress socket; None when it did not."""
    env = os.environ if environ is None else environ
    unix_path = (env.get(ENV_EGRESS_SOCKET) or "").strip()
    if not unix_path:
        return None
    port = int(env.get(ENV_EGRESS_PORT) or DEFAULT_EGRESS_PORT)
    return EgressForwarder(unix_path, port).start()


READY_PREFIX = "EGRESS_FORWARDING"


def ready_pid(line: str) -> Optional[int]:
    """The forwarder's pid from its ready line; None for any other line."""
    words = line.split()
    if not words or words[0] != READY_PREFIX:
        return None
    for word in words[1:]:
        key, _, value = word.partition("=")
        if key == "pid" and value.isdigit():
            return int(value)
    return None


def main(argv: Optional[List[str]] = None) -> int:
    """Forward ``127.0.0.1:--port`` to ``--socket`` until a signal ends the process; the ready line first."""
    import argparse

    parser = argparse.ArgumentParser(description="Forward loopback connections to an egress proxy's Unix socket")
    parser.add_argument("--socket", required=True)
    parser.add_argument("--port", type=int, default=DEFAULT_EGRESS_PORT)
    args = parser.parse_args(argv)
    forwarder = EgressForwarder(args.socket, args.port).start()
    print(f"{READY_PREFIX} pid={os.getpid()} port={forwarder.port}", flush=True)
    threading.Event().wait()  # until a signal ends the process
    return 0


__all__ = ["DEFAULT_EGRESS_PORT", "ENV_EGRESS_PORT", "ENV_EGRESS_SOCKET", "READY_PREFIX", "EgressForwarder", "main",
           "ready_pid", "start_from_environment"]


if __name__ == "__main__":
    raise SystemExit(main())
