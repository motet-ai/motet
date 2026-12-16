"""
Motet - Seat Console Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    The queued seat console (``motet.core.seat.console``): a write returns
    while the stream behind it takes nothing, lines past the cap are
    dropped and counted on the console, protocol lines survive the cap,
    a line that waited in the queue is preceded by a lag line, partial
    writes keep their order, ``drain`` reports whether the queue emptied,
    a forked child starts empty, and the sink is installed only on a
    journald stream. The seat entry's ``_log`` queues its line and a
    snapshot marker waits for the console before it is posted.

Dependencies:
    - pytest
    - socket (stdlib): a socketpair whose reading end is not read stands in
      for a console that has fallen behind
    - motet.core.seat.console: the sink under test
    - motet.core.seat.entry: ``_log`` and ``_mark``
    - motet.core.observability.logging: structlog through the sink

Usage:
    pytest tests/unit/seat/test_seat_console.py -q

Notes:
    - Each test closes its sink and both socket ends; ``_stalled`` shrinks
      the send buffer so the writer thread blocks after a few KiB.
    - ``_read_all`` reads the far end until the sink drains, which unblocks
      the writer; output is checked line by line.
"""

from __future__ import annotations

import socket
import sys
import time
from typing import Iterator, List, Tuple

import pytest
import structlog

from motet.core.seat import console


@pytest.fixture
def stalled() -> Iterator[Tuple[socket.socket, socket.socket]]:
    """A socketpair nobody reads yet: the writer's end fills and blocks."""
    near, far = socket.socketpair()
    near.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    far.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    try:
        yield near, far
    finally:
        near.close()
        far.close()


def _read_all(sink: console.ConsoleSink, far: socket.socket, timeout: float = 10.0) -> str:
    far.settimeout(0.05)
    chunks: List[bytes] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            chunk = far.recv(65536)
            if chunk:
                chunks.append(chunk)
                continue
        except socket.timeout:
            pass
        if sink.drain(0):
            try:
                while chunk := far.recv(65536):
                    chunks.append(chunk)
            except socket.timeout:
                pass
            return b"".join(chunks).decode()
    raise AssertionError("console did not drain")


def test_writes_return_while_the_console_takes_nothing(stalled) -> None:
    near, far = stalled
    sink = console.ConsoleSink(near.fileno(), max_bytes=64 * 1024)
    try:
        started = time.perf_counter()
        for i in range(20_000):
            sink.write(f"line {i:05d} " + "x" * 80 + "\n")
        assert time.perf_counter() - started < 2.0
        assert sink.stats["dropped"] > 0
        assert sink.queued_bytes <= 64 * 1024

        out = _read_all(sink, far)
        lines = out.splitlines()
        assert lines[0].startswith("line 00000 ")
        dropped = [line for line in lines if line.startswith("CONSOLE_DROPPED")]
        assert sum(int(line.split("lines=")[1]) for line in dropped) == sink.stats["dropped"]
        kept = [line for line in lines if line.startswith("line ")]
        assert len(kept) + sink.stats["dropped"] == 20_000
        assert all(len(line) == len("line 00000 ") + 80 for line in kept)
    finally:
        sink.close()


def test_structlog_through_the_sink_does_not_wait_on_the_console(stalled, monkeypatch) -> None:
    from motet.core.observability.logging import setup_console_logging

    near, far = stalled
    sink = console.ConsoleSink(near.fileno(), max_bytes=32 * 1024)
    saved = structlog.get_config()
    monkeypatch.setattr(sys, "stdout", sink)
    try:
        setup_console_logging("DEBUG")
        # The seat prints through structlog's PrintLogger; another test's
        # import may have left the stdlib factory in this session's config.
        structlog.configure(logger_factory=structlog.PrintLoggerFactory())
        log = structlog.get_logger("seat-console-test")
        started = time.perf_counter()
        for i in range(5_000):
            log.debug("envelope_encrypt_bytes_success", context="command_stream", n=i)
        assert time.perf_counter() - started < 3.0
        assert sink.stats["dropped"] > 0
        assert "envelope_encrypt_bytes_success" in _read_all(sink, far)
    finally:
        structlog.configure(**saved)
        sink.close()


def test_protocol_lines_survive_the_log_cap(stalled) -> None:
    near, far = stalled
    sink = console.ConsoleSink(near.fileno(), max_bytes=16 * 1024)
    try:
        for i in range(20_000):
            sink.write(f"noise {i}\n")
        assert sink.stats["dropped"] > 0
        sink.write_line("QUIESCED sockets_closed")
        out = _read_all(sink, far)
        assert "QUIESCED sockets_closed\n" in out
        # The drop count is printed where the lines went missing, before the marker.
        assert out.index("CONSOLE_DROPPED") < out.index("QUIESCED")
    finally:
        sink.close()


def test_protocol_lines_are_dropped_only_past_four_times_the_cap(stalled) -> None:
    near, far = stalled
    sink = console.ConsoleSink(near.fileno(), max_bytes=4 * 1024)
    try:
        for i in range(20_000):
            sink.write_line(f"MARK {i:05d}")
        assert sink.queued_bytes <= console.ESSENTIAL_FACTOR * 4 * 1024
        assert sink.stats["dropped"] > 0
    finally:
        _read_all(sink, far)
        sink.close()


def test_partial_writes_keep_their_order(stalled) -> None:
    near, far = stalled
    sink = console.ConsoleSink(near.fileno())
    try:
        sink.write("a")
        sink.write("b\nc")
        print("d", file=sink)
        sink.write("tail")
        sink.flush()
        assert _read_all(sink, far) == "ab\ncd\ntail"
    finally:
        sink.close()


def test_a_protocol_line_starts_its_own_line(stalled) -> None:
    near, far = stalled
    sink = console.ConsoleSink(near.fileno())
    try:
        sink.write("partial")
        sink.write_line("LISTEN_BEGIN")
        assert _read_all(sink, far) == "partial\nLISTEN_BEGIN\n"
    finally:
        sink.close()


def test_a_line_that_waited_is_preceded_by_the_lag(stalled) -> None:
    near, far = stalled
    now = [100.0]
    sink = console.ConsoleSink(near.fileno(), max_bytes=1024 * 1024, clock=lambda: now[0])
    try:
        for i in range(3_000):  # more than one writer batch, behind a blocked first one
            sink.write(f"line {i:04d} " + "y" * 60 + "\n")
        now[0] += 2.5
        out = _read_all(sink, far)
        lag = [line for line in out.splitlines() if line.startswith("CONSOLE_LAG")]
        assert len(lag) == 1  # at most one per LAG_NOTICE_EVERY_S
        assert lag[0].startswith("CONSOLE_LAG seconds=2.5 queued_kib=")
        assert sink.stats["dropped"] == 0
    finally:
        sink.close()


def test_drain_reports_whether_the_queue_emptied(stalled) -> None:
    near, far = stalled
    sink = console.ConsoleSink(near.fileno())
    try:
        assert sink.drain(0.01) is True  # nothing queued
        for i in range(500):
            sink.write(f"line {i} " + "z" * 100 + "\n")
        assert sink.drain(0.05) is False  # the console takes nothing
        _read_all(sink, far)
        assert sink.drain(0.01) is True
    finally:
        sink.close()


def test_a_forked_child_starts_with_an_empty_queue(stalled) -> None:
    near, far = stalled
    sink = console.ConsoleSink(near.fileno())
    try:
        for i in range(5_000):  # more than one writer batch
            sink.write(f"parent {i} " + "p" * 100 + "\n")
        assert sink.queued_bytes > 0
        console._after_fork_in_child()  # what os.register_at_fork runs in the child
        assert sink.queued_bytes == 0
        assert sink._thread is None
        assert sink.drain(0.01) is True
    finally:
        _read_all(sink, far)
        sink.close()


def test_the_sink_answers_as_a_text_stream(stalled) -> None:
    near, _far = stalled
    sink = console.ConsoleSink(near.fileno())
    try:
        assert sink.fileno() == near.fileno()
        assert sink.writable() and not sink.isatty()
        assert sink.encoding == "utf-8"
        with pytest.raises(TypeError):
            sink.write(b"bytes")  # type: ignore[arg-type]
    finally:
        sink.close()
    with pytest.raises(ValueError):
        sink.write("after close\n")


def test_journal_stream_must_name_this_descriptor(tmp_path) -> None:
    path = tmp_path / "stream"
    path.write_text("")
    with open(path, "w") as handle:
        import os

        stat = os.fstat(handle.fileno())
        assert console.stdout_is_journal_stream({"JOURNAL_STREAM": f"{stat.st_dev}:{stat.st_ino}"}, handle.fileno())
        assert not console.stdout_is_journal_stream({"JOURNAL_STREAM": f"{stat.st_dev}:{stat.st_ino + 1}"}, handle.fileno())
        assert not console.stdout_is_journal_stream({"JOURNAL_STREAM": "junk"}, handle.fileno())
        assert not console.stdout_is_journal_stream({}, handle.fileno())


def test_queue_size_comes_from_env() -> None:
    assert console.queue_bytes({}) == console.DEFAULT_QUEUE_KIB * 1024
    assert console.queue_bytes({"MOTET_FC_CONSOLE_QUEUE_KIB": "64"}) == 64 * 1024
    assert console.queue_bytes({"MOTET_FC_CONSOLE_QUEUE_KIB": "0"}) == 0
    assert console.queue_bytes({"MOTET_FC_CONSOLE_QUEUE_KIB": "lots"}) == console.DEFAULT_QUEUE_KIB * 1024


def test_install_replaces_stdout_and_stderr_on_a_journal_stream(monkeypatch) -> None:
    registered: list = []
    monkeypatch.setattr(console, "_installed", None)
    monkeypatch.setattr(console, "stdout_is_journal_stream", lambda: True)
    monkeypatch.setattr(console.atexit, "register", lambda *a: registered.append(a))
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "stderr", sys.stderr)
    monkeypatch.delenv("MOTET_FC_CONSOLE_QUEUE_KIB", raising=False)

    sink = console.install_seat_console()
    try:
        assert sink is not None
        assert sys.stdout is sink and sys.stderr is sink
        assert console.install_seat_console() is sink
        assert registered == [(sink.drain, console.EXIT_DRAIN_S)]
    finally:
        monkeypatch.setattr(sys, "stdout", sys.__stdout__)
        if sink is not None:
            sink.close()
            import os

            os.close(sink.fileno())


def test_install_is_a_no_op_off_the_journal_or_when_turned_off(monkeypatch) -> None:
    stdout = sys.stdout
    monkeypatch.setattr(console, "_installed", None)
    monkeypatch.delenv("JOURNAL_STREAM", raising=False)
    assert console.install_seat_console() is None
    monkeypatch.setattr(console, "stdout_is_journal_stream", lambda: True)
    monkeypatch.setenv("MOTET_FC_CONSOLE_QUEUE_KIB", "0")
    assert console.install_seat_console() is None
    assert sys.stdout is stdout


def test_seat_log_queues_its_line_and_a_snapshot_marker_waits_for_the_console(monkeypatch) -> None:
    from motet.core.seat import entry

    events: list = []
    monkeypatch.setattr(entry.seat_console, "write_line", lambda line: events.append(("line", line)))
    monkeypatch.setattr(entry.seat_console, "drain", lambda timeout: events.append(("drain", timeout)) or True)

    def _post(request, timeout):
        events.append(("post", request.data.decode()))
        raise OSError("no host")

    monkeypatch.setattr(entry.urllib.request, "urlopen", _post)

    entry._mark("taskiq_worker_startup worker_id=w1")
    assert events == [("line", "taskiq_worker_startup worker_id=w1"), ("post", "taskiq_worker_startup worker_id=w1")]

    events.clear()
    entry._mark("QUIESCED sockets_closed", snapshot=True)
    assert events == [
        ("line", "QUIESCED sockets_closed"),
        ("drain", entry.SNAPSHOT_CONSOLE_WAIT_S),
        ("post", "QUIESCED sockets_closed"),
    ]


def test_write_line_prints_without_a_sink(monkeypatch, capsys) -> None:
    monkeypatch.setattr(console, "_installed", None)
    console.write_line("PRELOAD_START")
    assert capsys.readouterr().out == "PRELOAD_START\n"
    assert console.drain(0.01) is True



def test_a_line_written_from_inside_a_write_does_not_deadlock(stalled) -> None:
    """A gc callback can log while this thread is inside the sink (an allocation started the collection)."""
    near, far = stalled
    sink = console.ConsoleSink(near.fileno())
    original = sink._append

    def append_and_log(at: float, data: bytes) -> None:
        original(at, data)
        if data == b"outer\n":
            sink.write_line("GC_PAUSE generation=2 seconds=0.120")

    sink._append = append_and_log  # type: ignore[method-assign]
    try:
        sink.write("outer\n")
        assert _read_all(sink, far) == "outer\nGC_PAUSE generation=2 seconds=0.120\n"
    finally:
        sink.close()
