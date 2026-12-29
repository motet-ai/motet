"""
Motet - Test: the API server's stop

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    A stopping API serves nothing new, so the length of its stop is time
    without an API on every deploy. These tests stop the real server
    (``motet.server``) with an open event stream, a request that waits on a
    worker thread, and an ordinary request under way.

Dependencies:
    - motet.server: the server under test, around a small stand-in app

Usage:
    pytest tests/unit/interfaces/test_server_stop.py -q

Notes:
    - The server runs in a process that ignores SIGTERM's default action, as
      a container's first process does: there uvicorn's re-raised signal ends
      nothing, and the process would go on to join its threads.
"""

from __future__ import annotations

import http.client
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Iterator, Tuple

import pytest

from motet.server import STOP_GRACE_SECONDS

ROOT = Path(__file__).resolve().parents[3]

SERVER = textwrap.dedent(
    """
    import asyncio, signal, sys, time, types
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # as process 1 of a container
    from fastapi import FastAPI
    from fastapi.responses import StreamingResponse

    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/stream")
    async def stream():
        async def frames():
            while True:
                yield b": keepalive\\n\\n"
                await asyncio.sleep(0.2)
        return StreamingResponse(frames(), media_type="text/event-stream")

    @app.get("/turn")
    async def turn():
        await asyncio.to_thread(time.sleep, 60)

    @app.get("/short")
    async def short():
        await asyncio.sleep(1)
        return {"done": True}

    for name in ("motet.interfaces.http", "motet.interfaces.internal_http"):
        module = types.ModuleType(name)
        module.app = app
        sys.modules[name] = module

    from motet import server
    server.main()
    """
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _request(port: int, path: str) -> http.client.HTTPConnection:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    conn.request("GET", path)
    return conn


@pytest.fixture
def server() -> Iterator[Tuple[subprocess.Popen, int]]:
    """The server on a free port, answering."""
    port = _free_port()
    env = {**os.environ, "PYTHONPATH": str(ROOT), "MOTET_VAULT_RECORD_PORT": str(_free_port())}
    proc = subprocess.Popen([sys.executable, "-c", SERVER, "--host", "127.0.0.1", "--port", str(port)], env=env)
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                assert _request(port, "/health").getresponse().status == 200
                break
            except OSError:
                assert proc.poll() is None and time.monotonic() < deadline, "the server did not start"
                time.sleep(0.1)
        yield proc, port
    finally:
        proc.kill()
        proc.wait()


def _stop(proc: subprocess.Popen) -> float:
    """Seconds from SIGTERM to the process's end."""
    started = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=20) == 0
    return time.monotonic() - started


def test_open_streams_and_waiting_threads_do_not_hold_the_stop(server: Tuple[subprocess.Popen, int]) -> None:
    proc, port = server
    stream, turn = _request(port, "/stream"), _request(port, "/turn")
    assert stream.getresponse().status == 200
    time.sleep(0.3)  # the turn's thread has started
    assert _stop(proc) < STOP_GRACE_SECONDS + 2.5
    turn.close()


def test_a_request_under_way_is_answered(server: Tuple[subprocess.Popen, int]) -> None:
    proc, port = server
    short = _request(port, "/short")
    time.sleep(0.3)
    took = _stop(proc)
    assert short.getresponse().read() == b'{"done":true}'
    assert took < STOP_GRACE_SECONDS


def test_the_stop_fits_in_a_containers_default_stop_timeout() -> None:
    assert STOP_GRACE_SECONDS + 5 < 10
