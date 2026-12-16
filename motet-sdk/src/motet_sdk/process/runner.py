"""
Motet SDK - One command's process: its own group, bounded output, never held open by what it leaves behind

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    ``run_call`` runs one command as a subprocess in a new session, so the
    command and everything it starts share one process group, and returns
    its output, exit code and whether it timed out. It is the one runner
    for a command Motet runs on someone's behalf: the workspace seat's link
    server (``motet.core.seat.workspace_server``) and the person's device
    (``motet_device.leaves``) both call it.

    It waits for the command's own process to exit, not for its output
    pipes to close. A child left in the background (``npm start &``) or a
    process that left the group can hold the pipes open for ever; once the
    command has exited, the call's output may stay open ``EXIT_GRACE_S``
    longer, then the whole group is killed, and a pipe still held after
    that is abandoned with what was read so far. On a timeout or a cancel
    the group is killed at once. Nothing a call leaves keeps the call open.
    A process that left the group and the call's output (``setsid`` with
    its output redirected) is outside this runner's reach: the caller's
    sandbox ends it (the workspace seat's PID namespace on Firecracker, its
    leftover sweep on Docker).

Dependencies:
    - asyncio, os, signal (stdlib only): the module is also copied flat
      into a Docker workspace container, which has no Motet package

Usage:
    from motet_sdk.process.runner import OutputBatcher, run_call

    result = await run_call(["bash", "-c", "make test"], stdin=None, env=env, cwd="/work",
                            timeout=300, cap=1 << 20)
    result.returncode, result.timed_out, result.stdout, result.totals

    batcher = OutputBatcher(send)              # send: async, takes {"stream", "text", "skipped"} or {"truncated": True}
    try:
        result = await run_call(argv, ..., on_output=batcher.feed)
    finally:
        await batcher.close()                  # what is left, before the caller's answer

Notes:
    - Each stream keeps at most ``cap`` bytes: its first bytes, or its last
      with ``tail=True``. ``totals`` counts every byte the stream sent, so
      ``totals[0] > cap`` says stdout was cut.
    - ``pass_fds`` reach the command (a sandbox's seccomp program);
      ``on_start`` is told the command's pid, which is its group id.
    - ``on_output(stream, chunk)`` is told every chunk as it is read (0 for
      stdout, 1 for stderr), whatever ``cap`` keeps, so a caller can pass
      a long command's output on while it runs. ``OutputBatcher`` is the
      one way to do that: its ``feed`` is the ``on_output``; it sends
      ``{"stream", "text", "skipped"}`` every ``OUTPUT_INTERVAL_S``, decoded
      as UTF-8 per stream (a character split across chunks stays whole),
      each stream's batch its last ``OUTPUT_BATCH_BYTES`` (``skipped``
      counts the rest), and stops at ``OUTPUT_CAP_BYTES`` sent with one
      ``{"truncated": true}``.
    - Standard input is written beside the wait, so a command that never
      reads it still times out.
    - Without process groups (Windows) a kill reaches the command's own
      process only.
"""

from __future__ import annotations

import asyncio
import codecs
import os
import signal
import time
from typing import Any, Awaitable, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

# After a call's own process exits, how long its output may stay open before its whole group is killed.
EXIT_GRACE_S = 2.0
POLL_S = 0.05
READ_CHUNK = 65536
# A running call's output passed on while it runs: sent in batches this often, each stream's batch at most
# its last OUTPUT_BATCH_BYTES (so the view stays current), and at most OUTPUT_CAP_BYTES a call in all.
OUTPUT_INTERVAL_S = 0.25
OUTPUT_BATCH_BYTES = 4 << 10
OUTPUT_CAP_BYTES = 1 << 20


class RunResult(NamedTuple):
    """What one call printed and how it ended; ``returncode`` is -9 when it never reported one."""

    stdout: bytes
    stderr: bytes
    returncode: int
    timed_out: bool
    totals: Tuple[int, int]


class _Capture:
    """One output stream read to its end, keeping at most ``cap`` bytes (its head, or its tail); each chunk told to ``seen``."""

    def __init__(self, cap: int, tail: bool, seen: Optional[Callable[[bytes], None]] = None) -> None:
        self.cap, self.tail, self.seen = cap, tail, seen
        self.kept = bytearray()
        self.total = 0

    async def read(self, stream: Optional[asyncio.StreamReader]) -> None:
        if stream is None:
            return
        while True:
            chunk = await stream.read(READ_CHUNK)
            if not chunk:
                return
            self.total += len(chunk)
            if self.seen is not None:
                self.seen(chunk)
            if self.tail:
                self.kept += chunk
                if len(self.kept) > self.cap:
                    del self.kept[:len(self.kept) - self.cap]
            elif len(self.kept) < self.cap:
                self.kept += chunk[:self.cap - len(self.kept)]


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """Kill the call's whole process group (it was started in its own session), and its own process."""
    if hasattr(os, "killpg"):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # the group is gone already
    try:
        proc.kill()
    except ProcessLookupError:
        pass  # the process exited and was reaped


async def _feed(proc: asyncio.subprocess.Process, data: bytes) -> None:
    if proc.stdin is None:
        return
    try:
        proc.stdin.write(data)
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass  # the command exited, or closed its input, before reading it all
    finally:
        proc.stdin.close()
        try:
            await proc.stdin.wait_closed()  # takes the pipe's error, so asyncio does not log it as never retrieved
        except (BrokenPipeError, ConnectionResetError):
            pass


async def _exited(proc: asyncio.subprocess.Process, until: float) -> bool:
    """Wait until the process exits or ``until`` (monotonic) passes; whether it exited.

    Not ``proc.wait()``: asyncio answers it only once the pipes close, which
    a background child holding them never lets happen. The return code is
    set the moment the process exits.
    """
    while proc.returncode is None:
        if time.monotonic() >= until:
            return False
        await asyncio.sleep(POLL_S)
    return True


async def run_call(
    argv: List[str], *, stdin: Optional[bytes], env: Dict[str, str], cwd: str, timeout: float, cap: int,
    tail: bool = False, pass_fds: Sequence[int] = (), on_start: Optional[Callable[[int], None]] = None,
    on_output: Optional[Callable[[int, bytes], None]] = None,
) -> RunResult:
    """Run one call in its own process group, its output bounded; never wedged by what it leaves behind.

    The group is killed on timeout or cancel, and also when the call's own
    process has exited but its output is still held open ``EXIT_GRACE_S``
    later (a background child). ``FileNotFoundError`` when ``argv[0]`` does
    not exist.
    """
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env, cwd=cwd,
        start_new_session=True, pass_fds=tuple(pass_fds),
    )
    if on_start is not None:
        on_start(proc.pid)
    out, err = (_Capture(cap, tail, None if on_output is None else (lambda chunk, i=i: on_output(i, chunk)))
                for i in (0, 1))
    readers = asyncio.gather(out.read(proc.stdout), err.read(proc.stderr))
    feeding = asyncio.ensure_future(_feed(proc, stdin)) if stdin is not None else None
    try:
        timed_out = not await _exited(proc, time.monotonic() + timeout)
        if timed_out:
            _kill_group(proc)
        for attempt in range(2):
            try:
                await asyncio.wait_for(asyncio.shield(readers), EXIT_GRACE_S)
                break
            except asyncio.TimeoutError:
                if attempt == 0:
                    _kill_group(proc)  # something the call started still holds its output
                # else a process outside the group holds it: keep what was read
        await _exited(proc, time.monotonic() + EXIT_GRACE_S)
    except asyncio.CancelledError:
        _kill_group(proc)
        raise
    finally:
        left = [task for task in (readers, feeding) if task is not None and not task.done()]
        for task in left:
            task.cancel()
        await asyncio.gather(*left, return_exceptions=True)  # cancelled, so no pipe is still read or written
    returncode = proc.returncode if proc.returncode is not None else -9
    return RunResult(bytes(out.kept), bytes(err.kept), int(returncode), timed_out, (out.total, err.total))


class OutputBatcher:
    """A running call's output passed on while it runs: batched, decoded per stream, kept current, capped.

    ``feed(stream, chunk)`` is ``run_call``'s ``on_output`` (stream 0 is
    stdout, 1 stderr); a pump hands ``send`` what came in every
    ``OUTPUT_INTERVAL_S`` as ``{"stream": "stdout" | "stderr", "text",
    "skipped"}``, and ``close`` hands it the rest. A stream keeps at most
    the last ``OUTPUT_BATCH_BYTES`` of a batch, so a noisy command's view
    shows what it prints now; ``skipped`` counts the bytes dropped before
    ``text``. Past ``OUTPUT_CAP_BYTES`` sent it sends ``{"truncated":
    True}`` once and nothing more. A character is never cut in two. Create
    it inside the event loop that runs the call.
    """

    STREAMS = ("stdout", "stderr")

    def __init__(self, send: Callable[[Dict[str, Any]], Awaitable[None]]) -> None:
        self._send_out = send
        self._decoders = [codecs.getincrementaldecoder("utf-8")(errors="replace") for _ in self.STREAMS]
        self._pending = ["" for _ in self.STREAMS]
        self._skipped = [0 for _ in self.STREAMS]
        self._sent = 0
        self._truncated = False
        self._pump = asyncio.ensure_future(self._run())

    def feed(self, stream: int, chunk: bytes) -> None:
        self._hold(stream, self._decoders[stream].decode(chunk))

    def _hold(self, stream: int, text: str) -> None:
        """Add ``text`` to the stream's batch, keeping its last ``OUTPUT_BATCH_BYTES`` and counting what is dropped."""
        held = (self._pending[stream] + text).encode("utf-8")
        if len(held) > OUTPUT_BATCH_BYTES:
            kept = held[-OUTPUT_BATCH_BYTES:].decode("utf-8", errors="ignore")  # a character cut at the start is dropped
            self._skipped[stream] += len(held) - len(kept.encode("utf-8"))
            self._pending[stream] = kept
        else:
            self._pending[stream] = held.decode("utf-8")

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(OUTPUT_INTERVAL_S)
            await self._flush()

    async def _flush(self) -> None:
        for index, name in enumerate(self.STREAMS):
            text, self._pending[index] = self._pending[index], ""
            skipped, self._skipped[index] = self._skipped[index], 0
            if not (text or skipped) or self._truncated:
                continue
            data = text.encode("utf-8")
            if self._sent + len(data) > OUTPUT_CAP_BYTES:
                text = data[:OUTPUT_CAP_BYTES - self._sent].decode("utf-8", errors="ignore")
                self._truncated = True
            if text or skipped:
                self._sent += len(text.encode("utf-8"))
                await self._send_out({"stream": name, "text": text, "skipped": skipped})
            if self._truncated:
                await self._send_out({"truncated": True})

    async def close(self) -> None:
        """Stop the pump and send what is left."""
        self._pump.cancel()
        await asyncio.gather(self._pump, return_exceptions=True)
        for index, decoder in enumerate(self._decoders):
            self._hold(index, decoder.decode(b"", final=True))
        await self._flush()


__all__ = ["EXIT_GRACE_S", "OUTPUT_BATCH_BYTES", "OUTPUT_CAP_BYTES", "OUTPUT_INTERVAL_S", "OutputBatcher", "RunResult", "run_call"]
