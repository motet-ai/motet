"""
Motet - Process runner tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    ``motet_sdk.process.runner.run_call`` is the one command runner the
    workspace seat and the person's device share. Covered: output, exit code
    and standard input; a background child that keeps the output pipes
    never holds the call open, and is stopped with its group; a process
    that left the group and holds the pipes is abandoned with what was
    read; a timeout and a cancel kill the whole group; a command that never
    reads a large standard input still times out; head and tail caps with
    the totals; ``on_start`` and a missing program.

Dependencies:
    - motet_sdk.process.runner: the runner under test

Usage:
    pytest tests/unit/sdk/test_process_runner.py -q
"""

from __future__ import annotations

import asyncio
import os
import shlex
import sys
import time
import uuid
from typing import List

import pytest

from motet_sdk.process import runner
from motet_sdk.process.runner import EXIT_GRACE_S, OutputBatcher, run_call

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")

ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}


def _marked(marker: str) -> List[int]:
    """Pids of running processes with ``marker`` on their command line (no zombies).

    Every process on the machine is read, one at a time: one that exits or is
    another user's while it is read is skipped. On macOS psutil can raise
    ``SystemError`` for a process that vanished mid-read, beside its own errors."""
    import psutil

    found: List[int] = []
    for proc in psutil.process_iter():
        try:
            if marker in (proc.cmdline() or []) and proc.status() != psutil.STATUS_ZOMBIE:
                found.append(proc.pid)
        except (psutil.Error, SystemError, OSError):
            continue
    return found


async def _gone(marker: str, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if not _marked(marker):
            return True
        await asyncio.sleep(0.05)
    return False


def _sleeper(marker: str) -> str:
    return shlex.join([sys.executable, "-c", "import time; time.sleep(60)", marker])


async def _sh(command: str, **kwargs: object) -> runner.RunResult:
    options = {"stdin": None, "env": ENV, "cwd": os.getcwd(), "timeout": 30.0, "cap": 1 << 20, **kwargs}
    return await run_call(["/bin/sh", "-c", command], **options)  # type: ignore[arg-type]


async def test_output_exit_code_and_stdin() -> None:
    result = await _sh("cat; echo err >&2; exit 3", stdin=b"hello\n")
    assert result.stdout == b"hello\n" and result.stderr == b"err\n" and result.returncode == 3
    assert result.timed_out is False and result.totals == (6, 4)


async def test_a_background_child_holding_the_output_never_holds_the_call_open() -> None:
    marker = f"motet-runner-{uuid.uuid4().hex}"
    started = time.monotonic()
    result = await _sh(f"{_sleeper(marker)} & echo started")
    took = time.monotonic() - started
    assert result.returncode == 0 and result.timed_out is False and result.stdout == b"started\n"
    assert took < EXIT_GRACE_S * 3, took  # not the 30 s timeout, nor the child's 60 s
    assert await _gone(marker), "the background child outlived the call"


async def test_a_process_outside_the_group_holding_the_output_is_abandoned_with_what_was_read() -> None:
    marker = f"motet-runner-{uuid.uuid4().hex}"
    escaped = shlex.join([sys.executable, "-c", "import os, time; os.setsid(); time.sleep(60)", marker])
    try:
        started = time.monotonic()
        result = await _sh(f"echo before; {escaped} &")
        assert time.monotonic() - started < EXIT_GRACE_S * 4
        assert result.returncode == 0 and result.stdout == b"before\n"
    finally:
        for pid in _marked(marker):
            os.kill(pid, 9)


async def test_a_timeout_kills_the_whole_group() -> None:
    marker = f"motet-runner-{uuid.uuid4().hex}"
    result = await _sh(f"{_sleeper(marker)} & echo started; sleep 60", timeout=0.5)
    assert result.timed_out is True and result.stdout == b"started\n"
    assert await _gone(marker)


async def test_a_cancel_kills_the_whole_group() -> None:
    marker = f"motet-runner-{uuid.uuid4().hex}"
    call = asyncio.ensure_future(_sh(f"{_sleeper(marker)} & sleep 60"))
    end = time.monotonic() + 5
    while not _marked(marker) and time.monotonic() < end:
        await asyncio.sleep(0.05)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert await _gone(marker)


async def test_a_command_that_never_reads_its_input_still_times_out() -> None:
    result = await _sh("sleep 60", stdin=b"x" * (4 << 20), timeout=0.5)
    assert result.timed_out is True


async def test_the_cap_keeps_the_head_or_the_tail_and_counts_everything() -> None:
    script = "printf 'abcdefghij'"
    head = await _sh(script, cap=4)
    tail = await _sh(script, cap=4, tail=True)
    assert head.stdout == b"abcd" and tail.stdout == b"ghij" and head.totals[0] == tail.totals[0] == 10


async def test_on_start_is_told_the_group_and_a_missing_program_raises() -> None:
    started: List[int] = []
    probe = "import os; print(os.getpgid(0))"
    result = await run_call([sys.executable, "-c", probe], stdin=None, env=ENV, cwd=os.getcwd(),
                            timeout=10, cap=1024, on_start=started.append)
    assert started and int(result.stdout.strip()) == started[0]  # the command leads its own group
    with pytest.raises(FileNotFoundError):
        await run_call(["/no/such/program"], stdin=None, env=ENV, cwd=os.getcwd(), timeout=1, cap=1)


def test_the_batcher_passes_output_on_while_the_call_runs_and_stops_at_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """``OutputBatcher.feed`` is ``on_output``: batches while the call runs, a split character whole, one truncated."""
    monkeypatch.setattr(runner, "OUTPUT_INTERVAL_S", 0.05)
    script = "printf 'one\\n'; sleep 0.2; printf '\\303'; printf '\\251 two\\n'; printf 'oops\\n' >&2"

    async def run(cap: int) -> List[dict]:
        monkeypatch.setattr(runner, "OUTPUT_CAP_BYTES", cap)
        sent: List[dict] = []

        async def send(piece: dict) -> None:
            sent.append(piece)

        batcher = OutputBatcher(send)
        try:
            result = await run_call(["sh", "-c", script], stdin=None, env=dict(os.environ), cwd=os.getcwd(),
                                    timeout=10, cap=1 << 20, on_output=batcher.feed)
        finally:
            await batcher.close()
        assert result.stdout == "one\né two\n".encode()
        return sent

    sent = asyncio.run(run(64 << 10))
    stdout = [piece["text"] for piece in sent if piece.get("stream") == "stdout"]
    assert len(stdout) >= 2 and "".join(stdout) == "one\né two\n"  # sent while it ran
    assert [piece["text"] for piece in sent if piece.get("stream") == "stderr"] == ["oops\n"]
    assert not any(piece.get("truncated") for piece in sent)

    capped = asyncio.run(run(5))
    texts = [piece["text"] for piece in capped if "text" in piece]
    # At most the cap, never a character cut in two, and one truncated mark at the end.
    assert 0 < sum(len(text.encode()) for text in texts) <= 5 and capped[-1] == {"truncated": True}
    assert sum(1 for piece in capped if piece.get("truncated")) == 1


def test_a_noisy_call_keeps_each_batchs_latest_output_and_counts_what_it_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each batch is the stream's last OUTPUT_BATCH_BYTES, so the view shows what the call prints now."""
    monkeypatch.setattr(runner, "OUTPUT_INTERVAL_S", 0.05)
    monkeypatch.setattr(runner, "OUTPUT_BATCH_BYTES", 100)

    async def run() -> List[dict]:
        sent: List[dict] = []

        async def send(piece: dict) -> None:
            sent.append(piece)

        batcher = OutputBatcher(send)
        try:
            await run_call(["sh", "-c", "head -c 5000 /dev/zero | tr '\\0' x; echo END"], stdin=None,
                           env=dict(os.environ), cwd=os.getcwd(), timeout=10, cap=1 << 20, on_output=batcher.feed)
        finally:
            await batcher.close()
        return sent

    sent = run()
    sent = asyncio.run(sent)
    texts = [piece["text"] for piece in sent]
    assert all(len(text.encode()) <= 100 for text in texts)
    assert texts[-1].endswith("END\n")  # the latest output, not the first
    assert sum(piece["skipped"] for piece in sent) + sum(len(t.encode()) for t in texts) == 5004  # every byte accounted
    assert sum(piece["skipped"] for piece in sent) > 0
