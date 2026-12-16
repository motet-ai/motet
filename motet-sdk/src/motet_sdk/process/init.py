"""
Motet SDK - The bundle container's init: PID 1 that keeps the bundle process running.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    On Docker a bundle seat is a pair of containers: the runtime's, and the
    bundle's on its pinned image. This init is PID 1 in the bundle container.
    It starts the bundle process (``python -m motet_sdk.process.host serve``
    with the arguments after ``--``), reaps children, forwards SIGTERM and
    SIGINT, and starts the process again whenever it exits: at once after a
    ``reload`` (exit 75, the runtime asked for a process on the new code) and
    with a growing pause after a crash or a failed import, so a broken bundle
    does not spin. It is stdlib only and knows nothing of the bundle's
    language: another SDK's host is started the same way.

    With ``MOTET_BUNDLE_OUTPUT_FILE`` set, the process's output (stdout and
    stderr) is appended to that file on the volume the pair shares, where
    the runtime container reads the bundle's own lines (tagged by the host
    with ``OUTPUT_MARKER``) into the tenant's seat log. Only the process's
    protocol lines (``BUNDLE_PROCESS``) are also copied to the init's
    stderr, the container's log: what the bundle prints is its callers'
    content, never an operator's log. The init's own lines (``BUNDLE_INIT``,
    its exit line among them) go to both. The runtime creates the file (the process's
    user may not create files in that directory); past
    ``OUTPUT_FILE_MAX_BYTES`` it is moved to ``<file>.1``, or emptied where
    the directory refuses the move.

    Usage:
        python -m motet_sdk.process.init -- python -m motet_sdk.process.host serve \
            --socket /run/motet/session.sock --bundle /bundle/hosted-demo --bundle-id hosted-demo --slots 8
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from typing import IO, List, Optional

EXIT_RELOAD = 75
MIN_PAUSE_S = 0.5
MAX_PAUSE_S = 10.0
OUTPUT_FILE_ENV = "MOTET_BUNDLE_OUTPUT_FILE"
OUTPUT_FILE_NAME = "bundle-output.log"
OUTPUT_FILE_MAX_BYTES = 8 * 1024 * 1024


def _log(message: str) -> None:
    line = f"BUNDLE_INIT {message}"
    print(line, file=sys.stderr, flush=True)
    path = (os.environ.get(OUTPUT_FILE_ENV) or "").strip()
    if path:
        _append(path, (line + "\n").encode("utf-8"))


def _append(path: str, raw: bytes) -> None:
    """Append to the shared output file, moved aside (or emptied) past its cap."""
    try:
        if os.path.exists(path) and os.path.getsize(path) + len(raw) > OUTPUT_FILE_MAX_BYTES:
            try:
                os.replace(path, path + ".1")
            except OSError:
                open(path, "wb").close()  # the directory is not ours: empty the file in place
        with open(path, "ab") as handle:
            handle.write(raw)
    except OSError:
        pass  # the volume is full or gone; the runtime reads nothing more


def _reap() -> None:
    """Collect every exited child so nothing stays a zombie under PID 1."""
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


def _copy_output(stream: IO[bytes], path: str) -> None:
    """Append the process's output to ``path``; only its protocol lines also reach the container's log."""
    for raw in iter(stream.readline, b""):
        if raw.startswith(b"BUNDLE_PROCESS "):
            try:
                sys.stderr.buffer.write(raw)
                sys.stderr.buffer.flush()
            except (OSError, ValueError):
                pass
        _append(path, raw)


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--":
        args = args[1:]
    if not args:
        _log("no command given")
        return 2
    stopping = False
    child: Optional[subprocess.Popen] = None

    def _forward(signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True
        if child is not None and child.poll() is None:
            try:
                child.send_signal(signum)
            except OSError:
                pass

    signal.signal(signal.SIGTERM, _forward)
    signal.signal(signal.SIGINT, _forward)
    signal.signal(signal.SIGCHLD, lambda *_: None)
    pause = MIN_PAUSE_S
    while not stopping:
        started = time.monotonic()
        output_path = (os.environ.get(OUTPUT_FILE_ENV) or "").strip()
        try:
            if output_path:
                child = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                threading.Thread(target=_copy_output, args=(child.stdout, output_path), daemon=True,
                                 name="bundle-output").start()
            else:
                child = subprocess.Popen(args)
        except OSError as exc:
            _log(f"start failed: {exc}")
            time.sleep(pause)
            pause = min(pause * 2, MAX_PAUSE_S)
            continue
        _log(f"started pid={child.pid}")
        while child.poll() is None:
            try:
                child.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                _reap()
        code = child.returncode
        _reap()
        if stopping:
            _log(f"stopped code={code}")
            return 0
        if code == EXIT_RELOAD:
            _log("reload: starting the process on the new code")
            pause = MIN_PAUSE_S
            continue
        if time.monotonic() - started > 60:
            pause = MIN_PAUSE_S
        _log(f"exited code={code}; starting again in {pause:.1f}s")
        time.sleep(pause)
        pause = min(pause * 2, MAX_PAUSE_S)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
