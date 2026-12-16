"""
Motet - Seat Resume Poll Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    The guest's identity / resume poll (``motet.core.seat.entry._poll_json``)
    runs while the host snapshots it, so a restore can resume a fetch that
    was in flight at the cut and now has no TCP state behind it. That fetch
    waits out whatever timeout it was given, on every restore of that
    snapshot. These tests pin the bound: a fetch starts at
    ``POLL_TIMEOUT_MIN_S``, doubles only on a timeout in a row (connect or
    read), is capped at ``POLL_TIMEOUT_MAX_S``, and drops back to the floor
    on any answer, the 404 before ``resume.json`` exists included.

Dependencies:
    - motet.core.seat.entry: _poll_json, POLL_TIMEOUT_MIN_S, POLL_TIMEOUT_MAX_S
    - urllib.request.urlopen, monkeypatched to play a scripted list of
      outcomes (an exception, raw bytes, or a payload served as JSON) and
      record each call's timeout
    - time.sleep, monkeypatched to a no-op
    - a loopback socket server for the one real-socket case

Usage:
    pytest tests/unit/seat/test_seat_resume_poll.py -q

Notes:
    - A connect timeout reaches the caller as ``URLError(reason=TimeoutError)``
      and a read timeout as a bare ``TimeoutError``; both count as a timeout.
    - Refused connections and HTTP errors are answers: the host is there.
"""

from __future__ import annotations

import io
import json
import urllib.error
from typing import Any, List

import pytest

from motet.core.seat import entry


class _Response(io.BytesIO):
    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


def _not_found() -> urllib.error.HTTPError:
    return urllib.error.HTTPError(entry.RESUME_URL, 404, "File not found", {}, None)  # type: ignore[arg-type]


def _play(monkeypatch: pytest.MonkeyPatch, outcomes: List[Any]) -> List[float]:
    timeouts: List[float] = []
    script = list(outcomes)

    def _urlopen(url: str, timeout: float = 0.0) -> _Response:
        timeouts.append(timeout)
        outcome = script.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return _Response(outcome if isinstance(outcome, bytes) else json.dumps(outcome).encode())

    monkeypatch.setattr(entry.urllib.request, "urlopen", _urlopen)
    monkeypatch.setattr(entry.time, "sleep", lambda _s: None)
    return timeouts


def test_a_fetch_frozen_by_the_snapshot_costs_at_most_the_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    # Before the wake the host answers 404; the snapshot lands mid-fetch, the
    # restored fetch times out, and the next one reads the payload.
    timeouts = _play(monkeypatch, [_not_found(), _not_found(), TimeoutError("timed out"), {"seat_id": "s1"}])
    assert entry._poll_json(entry.RESUME_URL, label="QUIESCED waiting_for_resume") == {"seat_id": "s1"}
    assert entry.POLL_TIMEOUT_MIN_S <= 0.02
    assert timeouts[:3] == [entry.POLL_TIMEOUT_MIN_S] * 3


def test_timeouts_in_a_row_double_up_to_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    connect_timeout = urllib.error.URLError(TimeoutError("timed out"))
    timeouts = _play(monkeypatch, [connect_timeout] + [TimeoutError("timed out")] * 8 + [{"ok": True}])
    entry._poll_json(entry.RESUME_URL, label="waiting")
    floor, cap = entry.POLL_TIMEOUT_MIN_S, entry.POLL_TIMEOUT_MAX_S
    expected = [floor]
    while len(expected) < len(timeouts):
        expected.append(min(expected[-1] * 2, cap))
    assert timeouts == pytest.approx(expected)
    assert timeouts[-1] == cap


def test_any_answer_drops_the_timeout_back_to_the_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    refused = urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
    timeouts = _play(
        monkeypatch,
        [TimeoutError(), TimeoutError(), _not_found(), TimeoutError(), refused, b"not json", {"ok": True}],
    )
    entry._poll_json(entry.RESUME_URL, label="waiting")
    floor = entry.POLL_TIMEOUT_MIN_S
    assert timeouts == pytest.approx([floor, floor * 2, floor * 4, floor, floor * 2, floor, floor])


def test_a_real_fetch_the_host_never_answers_costs_the_floor_not_200_ms(monkeypatch: pytest.MonkeyPatch) -> None:
    # A restored fetch's connection has no state on the host: nothing ever
    # answers it. Model that with a server that holds its first connection
    # silent and answers the second.
    import socket
    import threading
    import time

    monkeypatch.setattr(entry.time, "sleep", lambda _s: None)
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    port = server.getsockname()[1]
    held: List[socket.socket] = []

    def _serve() -> None:
        first, _ = server.accept()
        held.append(first)
        second, _ = server.accept()
        second.recv(4096)
        body = b'{"seat_id": "s1"}'
        second.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
        second.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    started = time.monotonic()
    try:
        assert entry._poll_json(f"http://127.0.0.1:{port}/resume.json", label="waiting") == {"seat_id": "s1"}
    finally:
        thread.join(timeout=5)
        for sock in held:
            sock.close()
        server.close()
    assert time.monotonic() - started < 0.15
