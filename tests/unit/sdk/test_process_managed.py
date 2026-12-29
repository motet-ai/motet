"""
Motet - Managed process tests: the ring, the readiness wait and one supervised process

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    ``motet_sdk.process.managed`` holds the parts a supervisor of processes
    that outlive a call shares (the workspace seat's link server now, the
    person's device later). Covered: the ring keeps the newest output under
    its cap in two plain segments, reads resume at a stream offset and say
    what was skipped, ``latest`` keeps the newest bytes, a character cut at
    a window's end waits for the next read, and a ring read back from its
    start offset continues the count; a managed process's output reaches
    its ring, its input is a pipe (``python -i`` answers a write), input is
    refused without ``stdin`` and past the write cap, ``wait_output``
    answers as soon as output comes, ``wait_ended`` only when the process
    has ended or its time has passed, ``stop`` ends the whole group and
    ``on_exit`` is told; ``wait_ready`` on a port (IPv4 or IPv6-only localhost), on a text, and when the
    process exits or the time passes first.

Dependencies:
    - motet_sdk.process.managed: the parts under test

Usage:
    pytest tests/unit/sdk/test_process_managed.py -q

Notes:
    - The IPv6-only test holds its port's IPv4 twin bound (not listening)
      while it runs: ``open_local`` tries 127.0.0.1 first, and under xdist
      another process may listen on 127.0.0.1 at the port number the test
      took on ::1.
"""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import time
from pathlib import Path
from typing import List, Tuple

import pytest

from motet_sdk.process.managed import INPUT_MAX_BYTES, ManagedProcess, OutputRing, open_local, wait_ready

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")

ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _ipv6_only_port() -> Tuple[int, socket.socket]:
    """A port free on ::1 and the socket that holds its 127.0.0.1 twin (bound, not listening): nothing answers there."""
    for _ in range(50):
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
            port = int(probe.getsockname()[1])
        twin = socket.socket(socket.AF_INET)
        try:
            twin.bind(("127.0.0.1", port))
        except OSError:
            twin.close()  # another process has that port on IPv4: take another
            continue
        return port, twin
    raise RuntimeError("no port free on both loopbacks")


# --- the ring ---


def test_the_ring_keeps_the_newest_output_in_two_plain_segments(tmp_path: Path) -> None:
    ring = OutputRing(str(tmp_path / "p.log"), cap=100)
    for i in range(12):
        ring.append(f"line{i:02d}\n".encode())  # 7 bytes each, 84 in all
    assert ring.total == 84
    assert os.path.getsize(tmp_path / "p.log") <= 50 and os.path.getsize(tmp_path / "p.log.1") <= 50
    kept = (tmp_path / "p.log.1").read_bytes() + (tmp_path / "p.log").read_bytes()
    assert len(kept) == ring.total - ring.start and kept.endswith(b"line11\n")
    text, first, following, skipped = ring.read(0, 1000)
    assert first == ring.start and skipped == ring.start and following == 84 and text == kept.decode()


def test_reads_resume_at_an_offset_and_latest_keeps_the_newest(tmp_path: Path) -> None:
    ring = OutputRing(str(tmp_path / "p.log"), cap=1 << 20)
    ring.append(b"hello ")
    _text, _first, following, _skipped = ring.read(0, 100)
    ring.append(b"world\n")
    assert ring.read(following, 100) == ("world\n", 6, 12, 0)
    assert ring.read(0, 4, latest=True) == ("rld\n", 8, 12, 8)
    assert ring.read(12, 100) == ("", 12, 12, 0)
    assert ring.read(99, 100) == ("", 12, 12, 0)  # past the end: the end


def test_a_character_cut_at_the_window_end_waits_for_the_next_read(tmp_path: Path) -> None:
    ring = OutputRing(str(tmp_path / "p.log"))
    ring.append("aé".encode())  # 'é' is two bytes
    text, _first, following, _skipped = ring.read(0, 2)
    assert text == "a" and following == 1
    assert ring.read(following, 10)[0] == "é"


def test_a_piece_larger_than_a_segment_keeps_its_end(tmp_path: Path) -> None:
    ring = OutputRing(str(tmp_path / "p.log"), cap=20)
    ring.append(b"x" * 5)
    ring.append(b"0123456789abcdefghij")
    assert ring.total == 25
    text, first, _following, skipped = ring.read(0, 100)
    assert text == "abcdefghij" and first == 15 and skipped == 15


def test_a_ring_read_back_from_its_start_continues_the_count(tmp_path: Path) -> None:
    ring = OutputRing(str(tmp_path / "p.log"), cap=20)
    for _ in range(5):
        ring.append(b"abcdefgh")
    again = OutputRing(str(tmp_path / "p.log"), cap=20, start=ring.start)
    assert again.total == ring.total == 40
    assert again.read(0, 100) == ring.read(0, 100)
    again.clear()
    assert not (tmp_path / "p.log").exists() and not (tmp_path / "p.log.1").exists()


# --- one managed process ---


def test_output_reaches_the_ring_and_an_exit_is_told(tmp_path: Path) -> None:
    async def scenario() -> None:
        told: List[int] = []
        ring = OutputRing(str(tmp_path / "p.log"))
        proc = ManagedProcess("p", ring, on_exit=lambda: told.append(1))
        await proc.start(["sh", "-c", "echo out; echo err >&2; exit 3"], env=ENV, cwd=str(tmp_path), stdin=False)
        await proc.wait_output(0, 5)
        until = time.monotonic() + 5
        while proc.running and time.monotonic() < until:
            await asyncio.sleep(0.02)
        await proc.settle()
        assert proc.exit_code == 3 and told == [1]
        assert sorted(ring.read(0, 100)[0].split()) == ["err", "out"]
        with pytest.raises(ValueError, match="without stdin"):
            await proc.write(b"x")

    asyncio.run(scenario())


def test_waiting_for_the_end_is_not_cut_short_by_output(tmp_path: Path) -> None:
    async def scenario() -> None:
        ring = OutputRing(str(tmp_path / "p.log"))
        proc = ManagedProcess("p", ring)
        await proc.start(["sh", "-c", "echo one; sleep 0.4; echo two; sleep 0.4; echo three; exit 7"], env=ENV,
                         cwd=str(tmp_path), stdin=False)
        await proc.wait_output(0, 5)
        assert proc.running  # the first line came: a read for output answers here
        await proc.wait_ended(0.1)
        assert proc.running  # its time passed first
        await proc.wait_ended(10)
        assert not proc.running and proc.exit_code == 7
        assert ring.read(0, 100)[0].split() == ["one", "two", "three"]  # the last output is in before it answers
        began = time.monotonic()
        await proc.wait_ended(10)
        assert time.monotonic() - began < 1  # an ended process is not waited for

    asyncio.run(scenario())


def test_python_with_stdin_answers_a_write_and_input_is_not_echoed(tmp_path: Path) -> None:
    async def scenario() -> None:
        ring = OutputRing(str(tmp_path / "py.log"))
        proc = ManagedProcess("py", ring)
        await proc.start([sys.executable, "-u", "-i", "-q"], env=ENV, cwd=str(tmp_path), stdin=True)
        mark = ring.total
        await proc.write(b"print(6 * 7)\n")
        t0 = time.monotonic()
        while "42" not in ring.read(mark, 1000)[0] and time.monotonic() - t0 < 10:
            await proc.wait_output(ring.total, 2)
        assert "42" in ring.read(mark, 1000)[0]
        assert "print(6 * 7)" not in ring.read(0, 1000)[0]
        with pytest.raises(ValueError, match="at most"):
            await proc.write(b"x" * (INPUT_MAX_BYTES + 1))
        await proc.close_input()  # the interpreter reads end of file and exits
        until = time.monotonic() + 10
        while proc.running and time.monotonic() < until:
            await asyncio.sleep(0.05)
        assert proc.exit_code == 0 and not proc.input_open

    asyncio.run(scenario())


def test_wait_output_answers_as_soon_as_output_comes(tmp_path: Path) -> None:
    async def scenario() -> None:
        ring = OutputRing(str(tmp_path / "p.log"))
        proc = ManagedProcess("p", ring)
        await proc.start(["sh", "-c", "sleep 0.3; echo late; sleep 30"], env=ENV, cwd=str(tmp_path), stdin=False)
        t0 = time.monotonic()
        await proc.wait_output(0, 10)
        assert time.monotonic() - t0 < 3 and "late" in ring.read(0, 100)[0]
        t0 = time.monotonic()
        await proc.wait_output(ring.total, 0.3)  # nothing more: the wait's own bound
        assert 0.25 < time.monotonic() - t0 < 2
        await proc.stop(1)

    asyncio.run(scenario())


def test_stop_ends_the_whole_group(tmp_path: Path) -> None:
    async def scenario() -> None:
        ring = OutputRing(str(tmp_path / "p.log"))
        proc = ManagedProcess("p", ring)
        pid = await proc.start(["sh", "-c", "sleep 300 & echo $!; wait"], env=ENV, cwd=str(tmp_path), stdin=False)
        await proc.wait_output(0, 5)
        child = int(ring.read(0, 100)[0].split()[0])
        code = await proc.stop(2)
        assert code is not None and proc.stopped and not proc.running
        for gone in (pid, child):
            until = time.monotonic() + 3
            while _alive(gone) and time.monotonic() < until:
                await asyncio.sleep(0.05)
            assert not _alive(gone)

    asyncio.run(scenario())


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie still answers kill(0); it has ended
        waited, _status = os.waitpid(pid, os.WNOHANG)
        return waited == 0
    except ChildProcessError:
        return True  # not ours: alive as far as we can tell


# --- readiness ---


def test_wait_ready_on_a_port(tmp_path: Path) -> None:
    async def scenario() -> None:
        port = _free_port()
        proc = ManagedProcess("web", OutputRing(str(tmp_path / "web.log")))
        await proc.start([sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"], env=ENV,
                         cwd=str(tmp_path), stdin=False)
        ready, note = await wait_ready(proc, port=port, timeout=20)
        assert ready and str(port) in note
        await proc.stop(2)

    asyncio.run(scenario())


def _ipv6_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET6) as sock:
            sock.bind(("::1", 0))
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _ipv6_loopback(), reason="no IPv6 loopback")
def test_a_server_on_ipv6_loopback_alone_is_ready_and_reachable(tmp_path: Path) -> None:
    """Node binds ``localhost`` to ``::1`` alone where the host lists it first (stock Vite on a Firecracker guest)."""
    port, twin = _ipv6_only_port()

    async def scenario() -> None:
        proc = ManagedProcess("vite", OutputRing(str(tmp_path / "vite.log")))
        await proc.start([sys.executable, "-m", "http.server", str(port), "--bind", "::1"], env=ENV,
                         cwd=str(tmp_path), stdin=False)
        ready, note = await wait_ready(proc, port=port, timeout=20)
        assert ready, note
        reader, writer = await open_local(port)
        writer.write(b"GET / HTTP/1.0\r\n\r\n")
        assert (await reader.readline()).startswith(b"HTTP/1.0 200")
        writer.close()
        await proc.stop(2)
        with pytest.raises(OSError, match=f"nothing answers on port {port}"):
            await open_local(port)

    try:
        asyncio.run(scenario())
    finally:
        twin.close()


def test_wait_ready_on_a_text_an_exit_and_the_time(tmp_path: Path) -> None:
    async def scenario() -> None:
        proc = ManagedProcess("a", OutputRing(str(tmp_path / "a.log")))
        await proc.start(["sh", "-c", "sleep 0.2; echo 'Listening on :9'; sleep 30"], env=ENV, cwd=str(tmp_path),
                         stdin=False)
        assert (await wait_ready(proc, text="Listening on", timeout=10))[0]
        await proc.stop(1)
        dies = ManagedProcess("b", OutputRing(str(tmp_path / "b.log")))
        await dies.start(["sh", "-c", "echo boom; exit 2"], env=ENV, cwd=str(tmp_path), stdin=False)
        ready, note = await wait_ready(dies, port=_free_port(), timeout=10)
        assert not ready and "exited with code 2" in note
        slow = ManagedProcess("c", OutputRing(str(tmp_path / "c.log")))
        await slow.start(["sleep", "30"], env=ENV, cwd=str(tmp_path), stdin=False)
        ready, note = await wait_ready(slow, text="never", timeout=0.3)
        assert not ready and "still running" in note and slow.running
        await slow.stop(1)
        assert await wait_ready(slow, timeout=0) == (True, "started")

    asyncio.run(scenario())
