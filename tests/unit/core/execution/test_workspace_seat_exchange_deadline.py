"""
Motet - Workspace Seat Exchange Deadline Tests

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Unit tests for the overall deadline on one exchange over a workspace
    seat's link (``workspace_seat_client._exchange``): a seat that keeps
    answering ``waiting`` cannot hold the caller past the deadline, and an
    exchange without one keeps waiting while lines arrive. On a worker's
    loop the wait leaves the loop free.

Dependencies:
    - pytest: test runner
    - socket, threading: a local listener standing in for the seat's link

Usage:
    pytest tests/unit/core/execution/test_workspace_seat_exchange_deadline.py -q

Notes:
    - The listener reads nothing it is sent; it only writes JSON lines.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from typing import Any, Dict

import pytest

from motet.core.execution.workspace_seat_client import _exchange
from motet.core.seat.link import server_context


def _seat(lines_before_result: int, gap_s: float) -> Dict[str, Any]:
    """A listener that proves the link, then sends ``waiting`` lines ``gap_s`` apart, then a result and done
    (``-1``: waiting forever)."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    stop = threading.Event()

    def serve() -> None:
        raw, _ = server.accept()
        try:
            conn = server_context("s").wrap_socket(raw, server_side=True)
        except OSError:
            raw.close()
            return
        with conn:
            sent = 0
            while not stop.is_set() and (lines_before_result < 0 or sent < lines_before_result):
                try:
                    conn.sendall(b'{"type": "waiting"}\n')
                except OSError:
                    return
                sent += 1
                time.sleep(gap_s)
            if not stop.is_set():
                conn.sendall(json.dumps({"type": "result", "hold": "h"}).encode() + b"\n" + b'{"type": "done"}\n')

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return {"host": "127.0.0.1", "port": server.getsockname()[1], "secret": "s", "proof": "tls-psk", "_stop": stop,
            "_server": server}


def _close(link: Dict[str, Any]) -> None:
    link["_stop"].set()
    link["_server"].close()


def test_a_seat_that_keeps_answering_waiting_is_cut_off_at_the_deadline() -> None:
    link = _seat(-1, 0.05)
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            _exchange(link, {"type": "process", "action": "list"}, (), timeout_s=5.0, deadline_s=0.5)
        assert time.monotonic() - started < 2.0
    finally:
        _close(link)


def test_the_deadline_is_an_oserror_so_a_caller_retrying_unreachable_links_takes_it() -> None:
    assert issubclass(TimeoutError, OSError)


def test_an_answer_inside_the_deadline_is_read() -> None:
    link = _seat(3, 0.02)
    try:
        answer, outputs = _exchange(link, {"type": "process", "action": "list"}, (), timeout_s=5.0, deadline_s=5.0)
        assert answer == {"type": "result", "hold": "h"}
        assert outputs == []
    finally:
        _close(link)


def test_without_a_deadline_waiting_lines_are_waited_through() -> None:
    link = _seat(5, 0.02)
    try:
        answer, _outputs = _exchange(link, {"type": "process", "action": "list"}, (), timeout_s=5.0)
        assert answer["type"] == "result"
    finally:
        _close(link)


def test_the_renewal_gives_its_push_a_deadline() -> None:
    import inspect

    from motet.core.distributed.seats import keep_awake_renewal

    source = inspect.getsource(keep_awake_renewal)
    assert "deadline_s=REQUEST_TIMEOUT_S" in source


def _on_a_loop(link: Dict[str, Any], **limits: float) -> tuple[Any, int]:
    """The exchange as a core command on a worker's loop makes it, and how often the loop ran beside it."""
    from motet.core.workers.sync_portal import run_sync_command_with_portal

    async def run() -> tuple[Any, int]:
        ticks = 0

        async def tick() -> None:
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        beside = asyncio.create_task(tick())
        try:
            seen = await run_sync_command_with_portal(
                _exchange, link, {"type": "exec", "argv": ["sleep", "1"]}, (), **limits)
        except TimeoutError as exc:
            seen = exc
        finally:
            beside.cancel()
        return seen, ticks

    return asyncio.run(run())


def test_a_command_that_runs_leaves_the_workers_loop_free() -> None:
    link = _seat(4, 0.1)
    try:
        (answer, outputs), ticks = _on_a_loop(link, timeout_s=5.0)
        assert (answer["type"], outputs) == ("result", [])
        assert ticks >= 10  # 0.4 s of waiting; a held loop would have run it once or twice
    finally:
        _close(link)


def test_the_limits_hold_on_a_workers_loop() -> None:
    for lines, gap, limits in ((-1, 0.05, {"timeout_s": 5.0, "deadline_s": 0.4}), (1, 3.0, {"timeout_s": 0.3})):
        link = _seat(lines, gap)
        try:
            started = time.monotonic()
            seen, _ticks = _on_a_loop(link, **limits)
            assert isinstance(seen, TimeoutError) and time.monotonic() - started < 2.0
        finally:
            _close(link)
