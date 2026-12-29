"""
Motet - Workspace link server: the workspace seat's end of its owner's link

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    The workspace seat's link server: what the owning worker's
    ``workspace_seat_client`` talks to. ``WorkspaceLinkServer`` is a
    ``motet.core.seat.link.LinkServer``: the link layer admits the owner
    (the proof keyed on the per-life secret, one at a time, header limits)
    and this module
    implements what follows the header. One connection carries
    one request (a JSON header line, ``file`` frames, ``run``) and gets
    one answer (a ``result`` or ``error`` line, output frames, ``done``).
    Five requests: ``exec`` runs one argv under ``/scratch``, ``read``
    returns files under ``/scratch`` by path,
    whole or as a window of lines (how a caller captures a call's outputs
    and how the file tools read; the volume is the seat's), ``write``
    writes the request's frames under ``/scratch``, and ``process``
    supervises the workspace's managed processes (``ProcessTable``:
    ``action`` ``start``, ``list``, ``read``, ``write`` or ``stop``), the
    one kind of process that outlives a call, or answers ``status`` (the
    largest folders and files, the managed processes and the previews), and ``preview``
    (``PreviewTable``: ``open``, ``close``, ``list``) keeps the previews
    of a managed process's port. Every request's frames
    are one codec (``Frame``): a frame may ask to be written only where no
    file is (``if_absent``), or only over a file that still has the digest
    it was read with (``expect_sha256``), so an edit never overwrites a
    change made since its read.

    This module is **stdlib only** and runs on both substrates. On a
    Firecracker workspace seat ``motet.core.seat.workspace`` wraps it with
    the guest's disks, markers and a bubblewrap launcher. On a Docker
    workspace seat the backend copies this file, ``link.py`` and the SDK's
    ``runner.py``, ``managed.py`` and ``delivered.py`` into a container made
    from the bundle exec image, which has no ``motet`` package, as
    ``_workspace_server.py``, ``_seat_link.py``, ``_process_runner.py``,
    ``_process_managed.py``, ``_process_delivered.py`` and
    ``_link_relay.py``,
    and runs it as the container's process (``main``): the container is
    the sandbox, so the launcher is a plain subprocess.

    Only a managed process outlives the call that started it. Any other
    process a call starts ends with the call, on either substrate. On
    Firecracker the call's bubblewrap PID namespace ends with it. In a
    Docker container the server adopts what its calls detach
    (``become_subreaper``) and, after each exec, kills every process below
    it except the managed processes and their sessions (``kill_leftovers``,
    ``managed_pids``).

Dependencies:
    - motet.core.seat.link (``_seat_link`` in a container): LinkServer
    - motet_sdk.process.runner (``_process_runner`` in a container):
      ``run_call``, the one command runner, shared with the person's device,
      and ``OutputBatcher``, how a streamed exec's output is sent
    - motet_sdk.link.relay (``_link_relay`` in a container): the frames a
      preview's dial to the preview relay speaks
    - motet_sdk.process.managed (``_process_managed`` in a container):
      ``ManagedProcess``, ``OutputRing`` and ``wait_ready``, a managed
      process's group, output ring, input pipe and readiness wait
    - motet_sdk.process.delivered (``_process_delivered`` in a container):
      a skill's secrets delivered into one exec (``parse_delivered``,
      ``DeliveredFiles``)
    - ctypes (libc ``prctl``) and ``/proc``: the leftover sweep, Linux only

Usage:
    server = WorkspaceLinkServer(launcher=plain_launcher, env=plain_env, log=print)
    asyncio.run(server.listen())

    # the owner's process request: a header line, frames for start, run
    {"type": "process", "action": "start", "name": "web", "argv": ["bash", "--norc", "-c", "npm run dev"],
     "cwd": "/scratch/app", "ready_port": 5173, "stdin": false}
    {"type": "process", "action": "read", "name": "web", "wait_seconds": 5}

    # as a container's process: the subreaper, sweeping after each exec
    MOTET_WORKSPACE_LINK_SECRET=... python3 /motet/_workspace_server.py
    # a gated container: no secret, the link on the socket its gate relays to
    MOTET_WORKSPACE_GATED=1 python3 /motet/_workspace_server.py

Notes:
    - This seat writes no command output to the tenant's seat log: it
      holds no key to seal it under. The calling worker writes the command
      line and its output (``workspace_seat_client``). A refused
      destination is an ``egress`` line there (``NamespaceEgress``).
    - A request's ``network`` (``exec``, a process ``start``) is the
      workspace's policy, ``{"mode", "hosts"}``; none named, or ``open``,
      runs with the workspace's own network, behind the proxy while the
      request holds a person's credentials (``intercepts``). The server's ``CallNetworks``
      decides what a limited one runs in (``enter``): on Firecracker a
      namespace of the workspace's own behind the link server's proxy
      (``motet.core.seat.workspace_egress``); in a gated Docker workspace
      (``GatedNetwork``, ``main`` with ``MOTET_WORKSPACE_GATED``: the link
      on a socket, the forwarder to the gate's proxy) the policy it was
      minted with; the base, a workspace whose calls share its network,
      refuses it with the cause. An ``exec``
      answers ``network_refused``, the hosts the proxy refused while it
      ran, each with its reason.
    - A request's ``upstreams`` (a skill's credentialed upstreams, sent on
      an ``exec`` and a process ``start``) are taken off the header before
      anything runs (``CallNetworks.hold``): on Firecracker the proxy
      keeps their values, outside every call's sandbox; in a gated Docker
      workspace the gate took the values and only the names arrive. A call
      gets ``MOTET_UPSTREAM_<NAME>`` (``upstream_env``), the base URL the
      proxy serves each one at; no value is in its environment.
    - A request's ``intercepts`` (the Lockbox entries a person lets the
      workspace's code use: ``{"authority", "credentials"}``) are taken
      off the header the same way. The proxy (Firecracker) or the gate
      (Docker) holds each value and its leaf certificates; a call gets
      the CA bundle (``write_ca_bundle``: the image's roots and the
      workspace's authority; ``ca_env`` points common clients at it and
      has Node follow the proxy variables) and
      each credential's placeholder (``placeholder_env``), never a value.
      An empty list drops what is held; a workspace with no proxy refuses
      any other. An ``exec`` answers ``credential_rejected``: the held
      credentials a host answered 401 to while it ran.
    - A request's ``delivered`` (a skill's own secrets with ``delivery: env
      | file``, values and all) is taken off the header before anything
      runs and given to that ``exec`` alone: an ``env`` one as a variable
      of the call, a ``file`` one written to a file in memory
      (``DeliveredFiles``: ``/dev/shm`` in a container, a ``tmpfs`` under
      ``/run`` bound read-only into the call's view on a guest) whose path
      the variable names. The files are removed when the call ends, after
      its leftovers are swept, and a ``quiesce`` kills a call that holds
      one and removes every file first, so no snapshot holds a delivered
      value in a file or a running process. Any other request that carries
      ``delivered`` (a managed process's ``start`` above all: it outlives
      the call) is refused with the cause, and nothing of it is kept.
    - Each ``intercepts`` names the hold it makes (``hold``, an id the
      owner mints for every request that brings them), and every result
      answers the hold in force (``hold``). An ``intercepts`` with
      ``refresh`` renews that hold's values with no command: it is taken
      only while the hold it names is the one held (``refresh_taken``), so
      a later request's hold (another turn's, a fire's with no value) is
      never replaced by an older one; one not taken changes nothing. A
      quiesce drops the hold with the values.
    - Every path in a request is resolved under the scratch root and
      refused when it would leave it.
    - ``read`` answers with ``missing`` for paths that are not regular
      files; it is an error only for a path outside the scratch root.
    - An ``exec`` with ``stream_output`` sends the command's output while it
      runs, before its answer: ``{"type": "output", "stream": "stdout" |
      "stderr", "text": ...}`` lines, and ``{"type": "output", "truncated":
      true}`` once at the cap (``motet_sdk.process.runner.OutputBatcher``:
      batched, decoded per stream, capped). The answer still carries the
      captured stdout and stderr.
    - An ``exec`` with ``list_written`` answers ``written``: the regular
      files under the scratch root the argv wrote, newest first, leaving
      out the request's own frames, hidden names (the home is the scratch
      root, so tool caches are hidden) and package trees;
      ``written_truncated`` when the listing stopped short.
    - Frames are checked before any is written; a ``write`` whose digest
      no longer matches answers an error with ``changed: true`` and writes
      nothing. An existing file keeps its mode on a ``write``.
    - A call runs with ``oom_score_adj`` 1000 (``protect_server``), so a
      memory kill takes the call and not this server. A call the
      workspace killed answers ``killed``: ``{"for": "memory" | "disk",
      "note", ...}`` with ``memory_limit_bytes``, or ``used_bytes`` and
      ``limit_bytes``. It is ``memory`` when the kernel's OOM count for the
      workspace (``oom_kills``: the container's ``memory.events``, a
      guest's ``/proc/vmstat``) rose during a call that failed.
    - Every ``result`` answer carries ``scratch``: ``{"used_bytes",
      "total_bytes"}`` (``WorkspaceLinkServer.usage``), and ``running``,
      the names of the managed processes running. On a volume that
      holds its own size (a Firecracker guest's ext4, a Docker volume
      with a quota) it is one ``statvfs`` (``scratch_usage``: total is
      used plus what a caller may still write); on a Docker volume with
      no quota it is the soft disk check's last walk against its limit.
    - The soft disk check (``DiskGuard``) runs only when the server is
      given a ``/scratch`` limit (a Docker volume with no quota:
      ``MOTET_WORKSPACE_SCRATCH_LIMIT_BYTES``). It walks ``/scratch`` once
      at start, kills a call as ``disk`` and refuses a ``write`` while
      ``/scratch`` is over, with the cause.
    - The sweep (``sweep=True``, Docker only) runs when the exec ends,
      after the call's own group is gone (``run_call``), on a timeout or a
      failed launch too. It kills with SIGKILL and reaps, repeating while
      processes remain, for at most ``SWEEP_WAIT_S``; ``WORKSPACE_EXEC``
      logs ``leftovers_killed``. It leaves the running managed processes
      (``managed_pids``) and every process in their sessions.
    - ``process``: each managed process runs through the server's launcher
      (bubblewrap sharing the guest's network on Firecracker, so a later
      call reaches it on ``localhost``), in its own session and group, its
      stdout and stderr in a 1 MiB ring under ``/scratch/.motet/processes/``
      (``<name>.log`` and ``<name>.log.1``), its stdin a pipe the server
      holds when it was started with ``stdin`` (``/dev/null`` otherwise),
      and ``PYTHONUNBUFFERED=1`` so a Python program's output reaches the
      ring as it prints. ``start`` places its frames under its cwd and waits for ``ready_port``
      or ``ready_text`` (at most ``READY_TIMEOUT_MAX_S``), never for the
      process; ``read`` answers output from an ``offset`` or, with none,
      what came since the last read, waiting up to ``wait_seconds`` (at most
      30) for some, or with ``until_exit`` for the process to end (at most
      240), and holds no turn another lane waits for while it waits;
      ``write`` sends at most 64 KiB of input and ``close``
      ends it, never echoed into the ring; ``stop`` sends SIGTERM to the
      group, SIGKILL after ``grace_seconds``. At most ``MAX_PROCESSES``
      run at once (a ninth ``start`` is refused with the cause) and
      ``MAX_ENDED`` ended records are kept. The records live in
      ``state.json`` beside the rings, so a server started again on the
      volume (a Docker start, a restore from the golden) lists what ran and
      names a process the release ended ``lost``; before it answers any
      request it starts again each one started with ``restart: on_wake``
      (``ProcessTable.recover``). A restore from a memory snapshot keeps
      the table and the processes as they were.
    - The records folder is the server's: on Firecracker a call sees it
      read-only (``bwrap_argv``), and ``records_dir`` removes a link or
      special file found there without following it. No request's frames
      write it, and every file a request reads or writes is opened by a walk
      from the scratch root that follows no link (``folder_under``), as is
      a call's or a start's working directory.
    - ``preview``: ``open`` is refused unless the named managed process
      runs and listens on the port itself (``listening_ports``: the
      ``LISTEN`` sockets in ``/proc/net/tcp{,6}`` held by it, what runs
      below it and its session), and never for the link's own port. The
      previews (id, process, port, the relay's dial address and the
      preview's dial token) are kept in ``previews.json`` beside the
      process records, at most ``MAX_PREVIEWS``, the oldest going first.
      Each is dialed to the preview relay (``PreviewDialer``, the relay
      frames of ``motet_sdk.link.relay``, ``_link_relay`` in a container):
      on ``open``, and for every kept preview before any request is
      answered. It splices each browser channel to the preview's port on
      localhost (IPv4 or IPv6 loopback), dials again with backoff, sends ``ENDED`` once the
      process no longer runs, and forgets a preview the relay refuses as
      ended. ``quiesce`` hangs up every dial first.
    - ``quiesce`` saves the records and names the running managed
      processes in the quiesce marker's suffix (``processes=N``): a
      Firecracker host keeps a memory file only for a workspace that has
      some. A process the freeze had to kill is saved as ``running``: the
      release ended it, so ``recover`` treats it as any other that ran.
    - The serving line names the link's proof (``WORKSPACE_SERVING
      port=7788 proof=tls-psk``) when the server holds a secret. A Docker
      container on the bridge must hold one (``main`` refuses to listen
      without it); a gated container holds none and listens on its socket.
    - A quiesce stops admitting before it drops the proxy's credentials and
      the delivered files, and a request taken just before it checks again
      after every wait (``admitting``), so no credential is held, no network
      entered and no process started after the cleanup. ``freeze_below``
      and ``thaw`` stop and resume every process below a pid (the
      Firecracker seat freezes its workspace across a wake;
      ``on_first_request`` is where it thaws).
    - A request waits its turn, hearing ``{"type": "waiting"}`` meanwhile
      (``queue_owners``, ``await_turn``). Commands (``exec``) run one at a
      time, and so do file, process and preview requests; neither waits for
      the other, so an agent's reads and writes are answered while another
      agent's command runs. The header's ``lane`` names one agent's own
      calls, or one background call: a lane's requests run one at a time. A
      file or process request waits for the running command only when it
      would change the access that command runs with, or would start or
      feed a process while it holds a secret. Credential holds, entering the
      network, restoring and starting managed processes and the sweep after
      a command are one at a time (``_setup``, waited for like a turn). A
      process start keeps it from its credentials' hold until the process
      runs, so it never starts with another request's. Files are placed one
      placement at a time, with the unchanged-since-read check inside it.
    - An exec's ``limit_s`` is what is left of its caller's time limit:
      a command whose turn comes later is answered ``not_started`` and never
      runs, and one still running then is stopped
      (``stopped_at_call_limit``). The answer says how long it waited
      (``waited_s`` for another's command, ``waited_own_s`` for its lane's).
    - File work (placing, reading, the scan for written files, collecting
      outputs) runs on a thread, so it pauses no other request's output or
      time limit.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import os
import shutil
import signal
import ssl
import stat
import sys
import threading
import time
from typing import AbstractSet, Any, AsyncIterator, Callable, Dict, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

try:
    from motet.core.seat import link as _link
    from motet_sdk.link import relay as _relay
    from motet_sdk.process.managed import (
        END_WAIT_MAX_S, INPUT_MAX_BYTES, READ_WAIT_MAX_S, ManagedProcess, OutputRing, open_local, wait_ready,
    )
    from motet_sdk.process.runner import OutputBatcher, run_call
    from motet_sdk.process.delivered import (
        DELIVERED_KEY, DeliveredFiles, DeliveryRefused, Given, parse_delivered,
    )
except ImportError:  # a Docker workspace container: the files are copied flat
    import _seat_link as _link  # type: ignore[no-redef]
    import _link_relay as _relay  # type: ignore[no-redef]
    from _process_managed import (  # type: ignore[no-redef]
        END_WAIT_MAX_S, INPUT_MAX_BYTES, READ_WAIT_MAX_S, ManagedProcess, OutputRing, open_local, wait_ready,
    )
    from _process_runner import OutputBatcher, run_call  # type: ignore[no-redef]
    from _process_delivered import (  # type: ignore[no-redef]
        DELIVERED_KEY, DeliveredFiles, DeliveryRefused, Given, parse_delivered,
    )

SCRATCH_ROOT = "/scratch"
# Freezing a workspace's processes before a snapshot (``freeze_below``): the pause between passes; how long a
# process may stay runnable after its SIGSTOP (it stops on its next return to user space, at once); and how long one
# in uninterruptible I/O (``D``, which stops only once that I/O ends) is waited for. Past its bound, it is killed.
FREEZE_POLL_S = 0.005
FREEZE_RUNNING_WAIT_S = 0.25
FREEZE_IO_WAIT_S = 5.0
FRAME_BYTES = 1 << 20
DEFAULT_OUTPUT_CAP = 1 << 20
# What one read or one call's output collection sends back in total. Every
# file is held in memory before it is framed, so there is a ceiling (the
# owner's per-file ceiling is the same size).
TRANSFER_TOTAL_CAP = 512 << 20
# An exec's ``written`` listing: at most this many files, from a walk of at
# most this many entries. The start time sits a little early because file
# times come from the kernel's coarse clock; the request's own frames are
# left out by name.
WRITTEN_LIMIT = 50
WRITTEN_SCAN_LIMIT = 20_000
WRITTEN_CLOCK_SLACK_NS = 50_000_000
# Package trees a listing does not enter: nobody keeps them file by file.
WRITTEN_SKIP_DIRS = frozenset({"node_modules", "__pycache__", "site-packages"})
# The workspace's limits: its cgroup (a Docker container's own), the score a
# call takes so an OOM kills it rather than this server, and the soft disk
# check of a volume with no quota (its limit from the environment, a check
# every DISK_CHECK_S while a call runs, a walk of at most DISK_SCAN_LIMIT
# entries).
CGROUP_ROOT = "/sys/fs/cgroup"
OOM_SCORE_ADJ_CALL = 1000
SCRATCH_LIMIT_ENV = "MOTET_WORKSPACE_SCRATCH_LIMIT_BYTES"
DISK_CHECK_S = 2.0
DISK_SCAN_LIMIT = 500_000
# The ``status`` action lists this many of the largest folders and files, down to this depth below /scratch.
LARGEST_PATHS = 12
LARGEST_DEPTH = 2
# The leftover sweep: prctl's option that makes this process adopt its
# descendants' orphans, and how long a sweep keeps killing and reaping.
PR_SET_CHILD_SUBREAPER = 36
SWEEP_WAIT_S = 2.0
SWEEP_POLL_S = 0.01
# Managed processes: their rings and records under the scratch root, at most
# MAX_PROCESSES running and MAX_ENDED ended records kept (the oldest goes,
# ring and all), a name safe as a file name, a start's readiness wait, a
# stop's grace, and what one read sends by default and at most.
PROCESS_DIR = ".motet/processes"
PROCESS_STATE_FILE = "state.json"
MAX_PROCESSES = 8
MAX_ENDED = 8
PROCESS_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")
PROCESS_NAME_MAX = 32
READY_TIMEOUT_S = 30.0
READY_TIMEOUT_MAX_S = 120.0
STOP_GRACE_S = 5.0
STOP_GRACE_MAX_S = 30.0
READ_BYTES = 32 << 10
READ_BYTES_MAX = 256 << 10
# The output a start that was not ready answers with, so the cause is in view.
START_TAIL_BYTES = 4 << 10
# A managed process's output is read while it runs: Python would hold it in a buffer, since the ring is not a terminal.
PROCESS_ENV = {"PYTHONUNBUFFERED": "1"}
# A start's ``restart``: started again before the next request whenever the workspace restarts without its memory.
RESTART_ON_WAKE = "on_wake"
# Previews: kept beside the process records, at most MAX_PREVIEWS per workspace.
PREVIEW_STATE_FILE = "previews.json"
MAX_PREVIEWS = 8
# A preview's dial to the relay: the wait for its answer, the backoff between
# tries, and how often a connected preview checks that its process still runs.
DIAL_TIMEOUT_S = 10.0
DIAL_BACKOFF_S = (1.0, 2.0, 5.0, 10.0, 30.0)
PREVIEW_PROCESS_CHECK_S = 2.0

Launcher = Callable[..., List[str]]
EnvFactory = Callable[[Optional[Dict[str, str]]], Dict[str, str]]
Log = Callable[[str], None]


# --- paths ---

def safe_scratch_path(raw: str, root: Optional[str] = None) -> Optional[str]:
    """A path under the scratch root, or None for anything that would leave it."""
    base = root or SCRATCH_ROOT
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("/") and not (text == base or text.startswith(base + "/")):
        return None  # an absolute path elsewhere is refused, not relocated
    candidate = os.path.normpath(text if text.startswith("/") else os.path.join(base, text))
    return candidate if candidate == base or candidate.startswith(base + "/") else None


def resolves_under(path: str, root: Optional[str] = None) -> bool:
    """Whether ``path``, symlinks resolved, is still under the scratch root.

    ``safe_scratch_path`` checks the text; a link planted inside scratch
    (``out/x -> /etc/shadow``) passes that and would be followed. The
    existing part of the path is resolved; parts not yet created stay as
    written.
    """
    base = os.path.realpath(root or SCRATCH_ROOT)
    real = os.path.realpath(path)
    return real == base or real.startswith(base + "/")


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _own_records(real: str, root: str) -> bool:
    """Whether the resolved path ``real`` is the server's own record folder, or inside it."""
    records = os.path.join(os.path.realpath(root), PROCESS_DIR)
    return real == records or real.startswith(records + "/")


@contextlib.contextmanager
def folder_under(folder: str, root: str, *, create: bool = False, writing: bool = False) -> Iterator[int]:
    """A descriptor of ``folder``, which resolves under ``root``; ``PermissionError`` when it does not.

    Walked one name at a time from the root with no link followed: a folder
    swapped for a link after it was resolved (by a process running beside
    the request) fails the walk instead of taking the server out of the
    root. ``create`` makes the missing folders; ``writing`` also refuses
    the server's own record folder.
    """
    base = os.path.realpath(root)
    real = os.path.realpath(folder)
    if real != base and not real.startswith(base + "/"):
        raise PermissionError(f"{folder} resolves outside {root}")
    if writing and _own_records(real, root):
        raise PermissionError(f"{folder} holds the workspace's own records; write somewhere else")
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in [part for part in os.path.relpath(real, base).split("/") if part != "."]:
            if create:
                try:
                    os.mkdir(name, dir_fd=fd)
                except FileExistsError:
                    pass  # the open below refuses anything but a folder
            inner = os.open(name, os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = inner
        yield fd
    finally:
        os.close(fd)


def records_dir(root: str) -> str:
    """The server's record folder under ``root`` (``PROCESS_DIR``): real folders holding plain files only.

    A link, a file or a pipe in the way, left by a command that could write
    there, is removed (never followed) and the folder made again.
    """
    path = root
    for part in PROCESS_DIR.split("/"):
        path = os.path.join(path, part)
        try:
            if not stat.S_ISDIR(os.lstat(path).st_mode):
                os.unlink(path)
                os.mkdir(path)
        except FileNotFoundError:
            os.mkdir(path)
    with os.scandir(path) as entries:
        for entry in list(entries):
            if entry.is_file(follow_symlinks=False):
                continue
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)
    return path


def _read_file_under(path: str, root: str) -> Tuple[bytes, int]:
    """A file's bytes and mode, refusing one that resolves outside the root or is itself a symlink."""
    with folder_under(os.path.dirname(path), root) as folder:
        fd = os.open(os.path.basename(path), os.O_RDONLY | _NOFOLLOW, dir_fd=folder)
    try:
        mode = os.fstat(fd).st_mode & 0o777
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read(), mode
    finally:
        os.close(fd)


# --- frames ---

class Frame(NamedTuple):
    """One file the owner sends, written under the request's folder before the request runs.

    ``if_absent`` leaves a file already at the path as it is (a skill's
    files placed for a file call, where the model may have changed them).
    ``expect_sha256`` writes only over a file whose bytes still hash to it
    (an edit's write: a file changed since it was read is refused).
    """

    path: str
    content: bytes
    mode: int
    if_absent: bool = False
    expect_sha256: str = ""


class FileChanged(ValueError):
    """A frame's ``expect_sha256`` no longer matches the file it would replace."""


async def read_frames(reader: asyncio.StreamReader) -> List[Frame]:
    """``file`` lines each followed by that many bytes, up to ``run``."""
    files: List[Frame] = []
    while True:
        line = await _link.read_header(reader)
        kind = line.get("type")
        if kind == "run":
            return files
        if kind != "file":
            raise ValueError(f"expected a file or run, got {kind!r}")
        size = int(line.get("size") or 0)
        content = await reader.readexactly(size) if size else b""
        files.append(Frame(
            str(line.get("path") or ""), content, int(line.get("mode") or 0o644), bool(line.get("if_absent")),
            str(line.get("expect_sha256") or ""),
        ))


async def write_frames(writer: asyncio.StreamWriter, files: List[Tuple[str, bytes, int]]) -> None:
    for path, content, mode in files:
        writer.write(json.dumps({"type": "file", "path": path, "size": len(content), "mode": mode}).encode() + b"\n")
        for i in range(0, len(content), FRAME_BYTES):
            writer.write(content[i:i + FRAME_BYTES])
            await writer.drain()
    writer.write(b'{"type": "done"}\n')
    await writer.drain()


def _sha256_of(path: str, root: str) -> str:
    """The hex digest of the file at ``path``, or "" when there is none."""
    try:
        content, _mode = _read_file_under(path, root)
    except OSError:
        return ""
    return hashlib.sha256(content).hexdigest()


# One placement at a time: files are placed on threads (an exec's inputs, a write, a process's), and a frame's
# ``expect_sha256`` must still hold when it is written.
_PLACING = threading.Lock()


def place_files(cwd: str, files: List[Frame], root: Optional[str] = None, *, keep_mode: bool = False) -> List[str]:
    """Write the frames under ``cwd``; returns the paths written, relative to the scratch root.

    Every frame is checked before any is written: a path that would leave
    the scratch root or write the server's own records is refused, and so is
    a frame whose ``expect_sha256`` the file no longer has
    (``FileChanged``). ``keep_mode`` keeps the mode
    of a file that is already there; a new file takes the frame's.
    """
    with _PLACING:
        return _place(cwd, files, root or SCRATCH_ROOT, keep_mode)


def _place(cwd: str, files: List[Frame], base: str, keep_mode: bool) -> List[str]:
    targets: List[Tuple[str, Frame]] = []
    for frame in files:
        path = frame.path
        target = safe_scratch_path(os.path.join(cwd, path) if not path.startswith("/") else path, base)
        if target is None:
            raise ValueError(f"input path {path!r} is not under {base}")
        if not resolves_under(os.path.dirname(target), base):
            raise ValueError(f"input path {path!r} is not under {base}")  # a linked directory on the way out
        if _own_records(os.path.realpath(os.path.dirname(target)), base):
            raise ValueError(f"input path {path!r} is in the workspace's own records; write somewhere else")
        if frame.expect_sha256 and _sha256_of(target, base) != frame.expect_sha256:
            raise FileChanged(f"{os.path.relpath(target, base)} changed since it was read; read it again")
        targets.append((target, frame))
    written: List[str] = []
    for target, frame in targets:
        name = os.path.basename(target)
        with folder_under(os.path.dirname(target), base, create=True, writing=True) as folder:
            try:
                there: Optional[os.stat_result] = os.stat(name, dir_fd=folder, follow_symlinks=False)
            except FileNotFoundError:
                there = None
            if frame.if_absent and there is not None:
                continue
            mode = (there.st_mode if keep_mode and there is not None else frame.mode) & 0o777
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW, mode, dir_fd=folder)
        with os.fdopen(fd, "wb") as handle:  # a symlink at the target itself is refused by the open
            os.fchmod(handle.fileno(), mode)
            handle.write(frame.content)
        written.append(os.path.relpath(target, base))
    return written


def _count_lines(handle: Any) -> int:
    """Lines left in ``handle``, counted in chunks (a window that is full only needs the count)."""
    count, last = 0, b"\n"
    while True:
        chunk = handle.read(FRAME_BYTES)
        if not chunk:
            return count + (0 if last.endswith(b"\n") else 1)
        count += chunk.count(b"\n")
        last = chunk


def read_line_window(path: str, root: str, *, offset: int, limit: int, max_bytes: int) -> Tuple[bytes, Dict[str, Any]]:
    """Lines ``offset`` (1-based) to ``offset + limit - 1`` of a file, at most ``max_bytes``, and its line count.

    The window ends before the line that would take it past ``max_bytes``.
    A first line longer than that is cut to it (``cut``); the window still
    moves on one line. ``next_offset`` is the line to read next, or None at
    the end of the file.
    """
    start, want, room = max(1, int(offset)), max(1, int(limit)), max(1, int(max_bytes))
    kept: List[bytes] = []
    used, total, full, cut = 0, 0, False, False
    with folder_under(os.path.dirname(path), root) as folder:
        fd = os.open(os.path.basename(path), os.O_RDONLY | _NOFOLLOW, dir_fd=folder)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise IsADirectoryError(f"{path} is not a file")
    size = info.st_size
    with os.fdopen(fd, "rb") as handle:
        for line in handle:
            total += 1
            if full:
                total += _count_lines(handle)
                break
            if total < start:
                continue
            if used + len(line) > room:
                if not kept:
                    kept.append(line[:room])
                    cut = True
                full = True
                continue
            kept.append(line)
            used += len(line)
            full = len(kept) >= want
    following = start + len(kept)
    return b"".join(kept), {
        "offset": start, "lines": len(kept), "total_lines": total, "size": size, "cut": cut,
        "next_offset": following if following <= total else None,
    }


def collect_outputs(output_dir: str, root: Optional[str] = None, *, total_cap: int = 0) -> List[Tuple[str, bytes, int]]:
    """Every file under the call's output directory, paths relative to the scratch root.

    Stops before the file that would take the total past ``total_cap``
    (``TRANSFER_TOTAL_CAP`` when 0); ``outputs_truncated`` tells the caller.
    """
    base = root or SCRATCH_ROOT
    cap = total_cap or TRANSFER_TOTAL_CAP
    top = safe_scratch_path(output_dir, base)
    if top is None or not os.path.isdir(top):
        return []
    out: List[Tuple[str, bytes, int]] = []
    total = 0
    for dirpath, _dirs, names in os.walk(top):
        for name in sorted(names):
            full = os.path.join(dirpath, name)
            try:
                if total + os.lstat(full).st_size > cap:
                    raise _TransferFull()
                content, mode = _read_file_under(full, base)
            except _TransferFull:
                return _Truncated(out)
            except OSError:
                continue  # a link out of scratch, or gone: not an output
            total += len(content)
            out.append((os.path.relpath(full, base), content, mode))
    return out


def written_since(
    since_ns: int, root: Optional[str] = None, *, skip: Any = (), limit: int = WRITTEN_LIMIT,
    scan_limit: int = WRITTEN_SCAN_LIMIT,
) -> Tuple[List[str], bool]:
    """Regular files under the scratch root modified at or after ``since_ns``, newest first; and whether it stopped short.

    Paths are relative to the scratch root. Hidden names, package trees
    and the paths in ``skip`` are left out. The walk stops after
    ``scan_limit`` entries and the listing after ``limit`` files; either
    sets the flag.
    """
    base = root or SCRATCH_ROOT
    left_out = set(skip)
    found: List[Tuple[int, str]] = []
    scanned = 0
    short = False
    for dirpath, dirs, names in os.walk(base):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in WRITTEN_SKIP_DIRS)
        for name in names:
            scanned += 1
            if scanned > scan_limit:
                short = True
                break
            if name.startswith("."):
                continue
            full = os.path.join(dirpath, name)
            try:
                info = os.lstat(full)
            except OSError:
                continue
            rel = os.path.relpath(full, base)
            if stat.S_ISREG(info.st_mode) and info.st_mtime_ns >= since_ns and rel not in left_out:
                found.append((info.st_mtime_ns, rel))
        if short:
            break
    found.sort(key=lambda item: (-item[0], item[1]))
    return [rel for _, rel in found[:limit]], short or len(found) > limit


class _TransferFull(Exception):
    """The next file would take a transfer past its total cap."""


class _Truncated(list):
    """Output files, some left out at the total cap."""

    truncated = True


# --- the substrate's parts, plain versions for a container ---

def launch(launcher: Launcher, launcher_env: Optional[Dict[str, str]], cmd: List[str], *, cwd: str, netns: str,
           binds: Sequence[Tuple[str, str]], env: Dict[str, str]) -> Tuple[List[str], Dict[str, str]]:
    """The argv and the process environment for one launch.

    With ``launcher_env`` (a Firecracker seat's bubblewrap) the call's
    environment goes to the launcher, which sets it inside its sandbox, and
    the launched chain itself runs with that fixed environment: nothing of
    the image's or a request's reaches a process outside the sandbox.
    Without one (a Docker container, which is the sandbox) the call's
    environment is the process's.
    """
    if launcher_env is None:
        return launcher(cmd, cwd=cwd, netns=netns, binds=binds), env
    return launcher(cmd, cwd=cwd, netns=netns, binds=binds, env=env), dict(launcher_env)


def plain_launcher(cmd: List[str], *, cwd: str, netns: str = "", binds: Sequence[Tuple[str, str]] = ()) -> List[str]:
    """The call's argv as it is: a Docker workspace seat's container is the sandbox, with one network and one view."""
    if netns:
        raise ValueError("a plain launcher runs every call in the container's own network")
    if binds:
        raise ValueError("a plain launcher runs every call in the container's own files")
    return list(cmd)


# --- a call's network ---

class NetworkRefused(ValueError):
    """A request whose network policy this workspace cannot run; the message is the cause."""


class CallNetwork(NamedTuple):
    """Where a call runs on the network: ``netns`` to enter ("" for the workspace's own), the env that names its
    proxy, and the files bound read-only into its view (``(source, destination)``: the workspace's CA bundle)."""

    netns: str = ""
    env: Dict[str, str] = {}
    binds: Tuple[Tuple[str, str], ...] = ()


def egress_report(event: str, fields: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """What one of the proxy's log lines tells the call that caused it, or None.

    A refused request is its row for the call's ``network_refused``
    (``{"host", "port", "reason"}``); a held credential a host answered 401
    to is ``{"rejected": name}``, for the call's ``credential_rejected``.
    """
    if event == "bundle_egress_refused":
        return {"host": str(fields.get("host") or ""), "port": fields.get("port"),
                "reason": str(fields.get("reason") or "")}
    if fields.get("credential_rejected"):
        return {"rejected": str(fields["credential_rejected"])}
    return None


def proxy_env(port: int) -> Dict[str, str]:
    """The environment that sends a call's HTTP(S) to the forwarder on ``127.0.0.1:port``."""
    proxy = f"http://127.0.0.1:{port}"
    env = {name: proxy for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")}
    return {**env, "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1"}


UPSTREAM_ENV_PREFIX = "MOTET_UPSTREAM_"
UPSTREAMS_KEY = "upstreams"
# A request's credentials of a person, for the proxy to add (``{"authority", "credentials"}``): each credential's
# value, access level, proxy part and leaf certificates (``motet_sdk.process.egress_intercept.parse_intercepts``),
# and the certificate of the workspace's authority, which signed the leaves.
INTERCEPTS_KEY = "intercepts"
# The hold a request's ``intercepts`` make, named by an id the owner mints for each; every result answers the hold
# in force under the same key. ``refresh`` marks an ``intercepts`` that renews that hold's values with no command.
HOLD_KEY = "hold"
REFRESH_KEY = "refresh"
# What a gate passes on in place of a refresh it did not take, with the hold it holds (Docker).
STALE_KEY = "stale"
# A gate keeps what a request brings for its proxy until the request's turn (Docker). ``TAKE_KEY`` in the header
# says so: the workspace answers a line of that type when the turn comes, and the gate then holds them and sends
# back, on one line, what the workspace may see of them. Until then the header's ``intercepts`` carry only
# ``ACCESS_KEY``, what they are (``entries_access``) with no value in it.
TAKE_KEY = "take"
ACCESS_KEY = "access_key"
# Where a call's delivered secrets' files are written in a container: Docker's /dev/shm, which is in memory and
# goes with the container's stop (the container's own files survive a stop and a start).
DELIVERED_DIR = "/dev/shm/motet-delivered"
# What every placeholder handed to a client starts with: ``motet_sdk.entry_rules.PLACEHOLDER_PREFIX``, written
# here because this file runs flat in a workspace container with only the link layer beside it. A test holds
# the two equal.
PLACEHOLDER_PREFIX = "motet-placeholder-"
# Where a call finds the certificates it trusts when its proxy ends the TLS of a credential's hosts: the image's
# own roots and the workspace's authority. Each variable is one a common client reads.
CA_PATH = "/run/motet/ca.pem"
CA_ENV_NAMES = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO", "NODE_EXTRA_CA_CERTS")
# Node's own fetch and https ignore the proxy variables unless told to follow them, and say on every run that
# following them is experimental: a call that holds a person's credentials gets both settings.
NODE_PROXY_ENV = {"NODE_USE_ENV_PROXY": "1", "NODE_OPTIONS": "--disable-warning=UNDICI-EHPA"}
SYSTEM_ROOTS = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem")


def upstream_env(names: Sequence[str], port: int) -> Dict[str, str]:
    """``MOTET_UPSTREAM_<NAME>``: the base URL a call reaches each credentialed upstream at, through the forwarder."""
    return {UPSTREAM_ENV_PREFIX + name.upper(): f"http://127.0.0.1:{port}/{name}" for name in names}


def ca_env(path: str) -> Dict[str, str]:
    """The environment that points a call's clients at the CA bundle at ``path``, and Node at the proxy."""
    return {**{name: path for name in CA_ENV_NAMES}, **NODE_PROXY_ENV}


def write_ca_bundle(authority_pem: str, path: str, *, root: str = "/") -> str:
    """Write the image's own roots (found under ``root``) and the workspace's authority to ``path``; the path.

    A bundle already there with the same bytes is left alone. ``OSError``
    when it cannot be written.
    """
    roots = ""
    for candidate in SYSTEM_ROOTS:
        try:
            with open(os.path.join(root, candidate.lstrip("/")), encoding="utf-8", errors="replace") as handle:
                roots = handle.read()
            break
        except OSError:
            continue  # this image keeps its roots elsewhere: the next place
    bundle = roots.rstrip("\n") + "\n" + authority_pem.strip() + "\n" if roots else authority_pem.strip() + "\n"
    try:
        with open(path, encoding="utf-8") as handle:
            if handle.read() == bundle:
                return path
    except OSError:
        pass  # none written yet
    os.makedirs(os.path.dirname(path), exist_ok=True)
    scratch = f"{path}.{os.getpid()}.new"
    with open(scratch, "w", encoding="utf-8") as handle:
        handle.write(bundle)
    os.chmod(scratch, 0o644)
    os.replace(scratch, path)
    return path


def intercept_parts(intercepts: Any) -> Tuple[str, List[Dict[str, Any]]]:
    """A request's ``intercepts`` as (the authority's certificate, the credentials); ``NetworkRefused`` otherwise."""
    if not isinstance(intercepts, dict):
        raise NetworkRefused("a request's credentials of a person are a mapping")
    if intercepts.get("refused"):
        raise NetworkRefused(f"this workspace's proxy cannot hold the request's credentials: {intercepts['refused']}")
    rows = intercepts.get("credentials") or []
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise NetworkRefused("a request's credentials of a person are a list")
    authority = str(intercepts.get("authority") or "")
    if rows and "CERTIFICATE" not in authority:
        raise NetworkRefused("a request's credentials of a person came without the workspace's certificate authority")
    return authority, rows


def hold_of(intercepts: Any) -> str:
    """The hold a request's ``intercepts`` name; "" for none (an owner that names none, or not a mapping)."""
    return str(intercepts.get(HOLD_KEY) or "") if isinstance(intercepts, dict) else ""


def refresh_taken(intercepts: Any, held: str) -> bool:
    """Whether a request's ``intercepts`` replace what is held: a request's own always; a refresh only while the
    hold it names is ``held``, the one in force (none is held after a quiesce, so none is renewed)."""
    if not (isinstance(intercepts, dict) and intercepts.get(REFRESH_KEY)):
        return True
    return bool(held) and hold_of(intercepts) == held


def intercepts_key(authority: str, rows: Sequence[Dict[str, Any]]) -> str:
    """One set of a person's credentials, by everything a proxy holds of it (values and leaves included), so a
    request that brings the set already held leaves it as it is."""
    text = json.dumps([authority, list(rows)], sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def placeholder_env(rows: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    """The placeholder variables of the held credentials (``GH_TOKEN=motet-placeholder-github``); never a value."""
    env: Dict[str, str] = {}
    for row in rows:
        named = row.get("env") or ((row.get("part") or {}).get("env") if isinstance(row.get("part"), dict) else None)
        if isinstance(named, dict):
            env.update({str(k): str(v) for k, v in named.items() if str(v).startswith(PLACEHOLDER_PREFIX)})
    return env


def policy_text(policy: Dict[str, Any]) -> str:
    """A policy in the person's words (``motet_sdk.exec_config.NetworkPolicy.describe``, which a container lacks)."""
    hosts = [str(h) for h in policy.get("hosts") or []]
    if policy.get("mode") == "hosts":
        return "only " + ", ".join(hosts)
    return "the internet" if policy.get("mode") == "open" else "no network"


class CallNetworks:
    """What a request's calls run in on the network. This base runs every call with the workspace's own network.

    It refuses a limited policy (``none`` or hosts): the calls of a
    workspace that shares one network cannot be held to it.
    """

    # The credentialed upstreams the latest request named (``hold``); a call's env names each.
    upstream_names: Tuple[str, ...] = ()
    # The hold in force: the id the latest ``intercepts`` taken named ("" for none, and after a quiesce).
    held_id: str = ""

    async def enter(self, policy: Optional[Dict[str, Any]]) -> CallNetwork:
        if policy is None or policy.get("mode") == "open":
            return CallNetwork()
        raise NetworkRefused(f"this skill's install allows {policy_text(policy)}, and this workspace cannot limit "
                             "a call's network, so it runs none of the skill's commands")

    def hold(self, upstreams: Optional[List[Dict[str, Any]]], intercepts: Optional[Dict[str, Any]] = None) -> bool:
        """A request's credentialed upstreams and a person's credentials (None: keep what is held); False for a
        refresh that was not taken. This base has no proxy to serve either, so it holds nothing to refresh."""
        if upstreams:
            raise NetworkRefused("this skill uses credentials, and this workspace has no proxy to add them, "
                                 "so it runs none of the skill's commands")
        if intercepts is None:
            return True
        if not refresh_taken(intercepts, ""):
            return False
        if intercept_parts(intercepts)[1]:
            raise NetworkRefused("this workspace has no proxy to add a person's credentials to its requests; "
                                 "ensure it again")
        self.held_id = hold_of(intercepts)
        return True

    def mark(self) -> int:
        """A point to read the refusals after (``refused_since``)."""
        return 0

    def refused_since(self, mark: int) -> List[Dict[str, Any]]:
        """The destinations refused after ``mark``: ``{"host", "port", "reason"}`` each."""
        return []

    def rejected_since(self, mark: int) -> List[str]:
        """The held credentials a host answered 401 to after ``mark``, by name, once each."""
        return []

    async def close(self) -> None:
        """A quiesce: close what holds a socket."""


# --- a Docker workspace on --network none, its gate beside it ---

# The gate container (``motet.core.seat.workspace_gate``) and this one share
# ``NET_DIR`` on a volume: this server's link socket, the gate's egress proxy
# socket, and the refusals the proxy writes. The forwarder in this container
# listens on ``FORWARDER_PORT`` (``motet_sdk.process.egress.DEFAULT_EGRESS_PORT``).
NET_DIR = "/run/motet/net"
NET_LINK_SOCKET = "link.sock"
NET_EGRESS_SOCKET = "egress.sock"
NET_REFUSED_FILE = "refused.jsonl"
NETWORK_ENV = "MOTET_WORKSPACE_NETWORK"
GATED_ENV = "MOTET_WORKSPACE_GATED"
FORWARDER_PORT = 18080


def same_policy(a: Optional[Dict[str, Any]], b: Optional[Dict[str, Any]]) -> bool:
    """Whether two policies are one: their mode and their hosts as a set."""
    def norm(p: Optional[Dict[str, Any]]) -> Tuple[str, frozenset]:
        p = p or {"mode": "open"}
        return str(p.get("mode")), frozenset(str(h) for h in p.get("hosts") or [])
    return norm(a) == norm(b)


class GatedNetwork(CallNetworks):
    """A container with no network of its own: every call's HTTP(S) goes to the gate's proxy, minted with one policy.

    A request whose policy is not the one the workspace was minted with is
    refused: the owner ensures the workspace again, which re-mints it.
    """

    def __init__(self, policy: Dict[str, Any], net_dir: str = NET_DIR, ca_paths: Sequence[str] = ()) -> None:
        self.policy = policy
        self.refused_path = os.path.join(net_dir, NET_REFUSED_FILE)
        # Where the CA bundle may go in this container, first that can be written: its user may not be root.
        self.ca_paths = tuple(ca_paths) or (CA_PATH, os.path.join(SCRATCH_ROOT, ".motet", "ca.pem"))
        # What the held credentials of a person add to a call's environment: the CA bundle and the placeholders.
        self.intercept_env: Dict[str, str] = {}

    async def enter(self, policy: Optional[Dict[str, Any]]) -> CallNetwork:
        if not same_policy(policy, self.policy):
            raise NetworkRefused(f"this workspace was made to reach {policy_text(self.policy)}, "
                                 f"and this request is for {policy_text(policy or {'mode': 'open'})}; ensure it again")
        return CallNetwork(env={**proxy_env(FORWARDER_PORT), **upstream_env(self.upstream_names, FORWARDER_PORT),
                                **self.intercept_env})

    def hold(self, upstreams: Optional[List[Dict[str, Any]]], intercepts: Optional[Dict[str, Any]] = None) -> bool:
        """The names only: the gate took the values and the leaf keys off the request before relaying it here.

        The gate applies the hold rule first (``refresh_taken``): a refresh
        it did not take arrives as ``stale`` with the hold the gate holds,
        which this side then answers. False for a refresh not taken.
        """
        if upstreams is not None:
            self.upstream_names = tuple(str(row.get("name")) for row in upstreams
                                        if isinstance(row, dict) and row.get("name"))
        if intercepts is None:
            return True
        if isinstance(intercepts, dict) and intercepts.get(STALE_KEY):
            self.held_id = hold_of(intercepts)
            return False
        if not refresh_taken(intercepts, self.held_id):
            return False
        authority, rows = intercept_parts(intercepts)
        self.held_id = hold_of(intercepts)
        if not rows:
            self.intercept_env = {}
            return True
        written, last = "", ""
        for path in self.ca_paths:
            try:
                written = write_ca_bundle(authority, path)
                break
            except OSError as exc:
                last = f"{path}: {exc}"
        if not written:
            self.held_id = ""
            raise NetworkRefused(f"cannot write the certificates this workspace's commands trust ({last})")
        self.intercept_env = {**ca_env(written), **placeholder_env(rows)}
        return True

    def _rows(self) -> List[Dict[str, Any]]:
        try:
            with open(self.refused_path, encoding="utf-8") as handle:
                return [json.loads(line) for line in handle if line.strip()]
        except (OSError, ValueError):
            return []  # none refused yet (the gate writes the file at its first refusal)

    def mark(self) -> int:
        return len(self._rows())

    def refused_since(self, mark: int) -> List[Dict[str, Any]]:
        seen: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for row in self._rows()[mark:]:
            if not row.get("rejected"):
                seen.setdefault((str(row.get("host")), str(row.get("reason"))), row)
        return list(seen.values())

    def rejected_since(self, mark: int) -> List[str]:
        return list(dict.fromkeys(str(row["rejected"]) for row in self._rows()[mark:] if row.get("rejected")))


def plain_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """The container's own environment (the bundle image's), the home under scratch, the call's additions."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("MOTET_WORKSPACE_LINK_")}  # the secret stays with the link
    env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    env["HOME"] = SCRATCH_ROOT
    env.setdefault("LANG", "C.UTF-8")
    env.update({str(k): str(v) for k, v in (extra or {}).items()})
    return env


# --- limits: what the workspace's size allows a call ---

def _read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return ""


def _counter(text: str, key: str) -> int:
    """``key``'s value in a ``name value`` per line file (``memory.events``, ``/proc/vmstat``); 0 when absent."""
    for line in text.splitlines():
        name, _, value = line.partition(" ")
        if name == key and value.strip().isdigit():
            return int(value)
    return 0


def oom_kills() -> int:
    """How many processes the kernel has killed for this workspace's memory.

    A Docker container's own cgroup counts them (``memory.events``); a
    Firecracker guest is the workspace, so the kernel's count is.
    """
    events = _read_text(os.path.join(CGROUP_ROOT, "memory.events"))
    return _counter(events, "oom_kill") if events else _counter(_read_text("/proc/vmstat"), "oom_kill")


def memory_limit_bytes() -> int:
    """The workspace's memory: the container's ``memory.max``, else the guest's ``MemTotal``; 0 when unknown."""
    limit = _read_text(os.path.join(CGROUP_ROOT, "memory.max")).strip()
    if limit.isdigit():
        return int(limit)
    for line in _read_text("/proc/meminfo").splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            return int(parts[1]) * 1024 if len(parts) > 1 and parts[1].isdigit() else 0
    return 0


def protect_server(pid: int) -> None:
    """Make the call the kernel's first choice at an OOM (``oom_score_adj`` 1000; what it forks inherits it).

    A memory kill then takes the call, not this server, so the call's
    answer can name the cause. Raising another process's score needs no
    privilege.
    """
    try:
        with open(f"/proc/{pid}/oom_score_adj", "w", encoding="ascii") as handle:
            handle.write(str(OOM_SCORE_ADJ_CALL))
    except OSError:
        pass  # exited already, or no /proc (a test on another platform): the kernel's own choice stands


def scratch_usage(root: str) -> Dict[str, int]:
    """A volume's use from one ``statvfs``: ``used_bytes``, and ``total_bytes`` as used plus what a caller may still write.

    Blocks the filesystem keeps back for root are left out of the total, as
    ``df`` leaves them out of its available column, so 100% is full.
    """
    info = os.statvfs(root)
    used = (info.f_blocks - info.f_bfree) * info.f_frsize
    return {"used_bytes": used, "total_bytes": used + info.f_bavail * info.f_frsize}


def _walk_scratch(root: str, scan_limit: int, visit: Callable[[Tuple[str, ...], os.stat_result], None]) -> bool:
    """Visit each entry under ``root`` (its path parts below the root, its ``lstat``), a hard link once; whether the walk finished.

    At most ``scan_limit`` entries are read; an entry that cannot be read is skipped.
    """
    scanned = 0
    seen: Set[Tuple[int, int]] = set()
    todo: List[Tuple[str, Tuple[str, ...]]] = [(root, ())]
    while todo:
        folder, parts = todo.pop()
        try:
            entries = os.scandir(folder)
        except OSError:
            continue
        with entries:
            for entry in entries:
                if scanned >= scan_limit:
                    return False
                scanned += 1
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if info.st_nlink > 1 and not stat.S_ISDIR(info.st_mode):
                    if (info.st_dev, info.st_ino) in seen:
                        continue
                    seen.add((info.st_dev, info.st_ino))
                visit((*parts, entry.name), info)
                if stat.S_ISDIR(info.st_mode):
                    todo.append((entry.path, (*parts, entry.name)))
    return True


def scratch_used_bytes(root: str, scan_limit: int = DISK_SCAN_LIMIT) -> int:
    """The bytes the files under ``root`` take on disk (allocated blocks, a hard link once); a walk of at most ``scan_limit`` entries."""
    used = [0]

    def add(_parts: Tuple[str, ...], info: os.stat_result) -> None:
        used[0] += info.st_blocks * 512

    _walk_scratch(root, scan_limit, add)
    return used[0]


def largest_paths(root: str, *, limit: int = LARGEST_PATHS, depth: int = LARGEST_DEPTH,
                  scan_limit: int = DISK_SCAN_LIMIT) -> Dict[str, Any]:
    """The workspace's largest folders and files down to ``depth`` below ``root``, by bytes on disk, from one walk.

    A folder counts everything under it, so a folder and its largest
    child can both be listed. Answers ``largest`` (``path`` under the
    root's own path, ``bytes``, ``kind`` ``folder`` or ``file``, at most
    ``limit``, largest first), ``used_bytes`` (the whole walk) and
    ``complete`` (false when the walk stopped at ``scan_limit`` entries).
    """
    sizes: Dict[Tuple[str, ...], int] = {}
    folders: Set[Tuple[str, ...]] = set()
    used = [0]

    def add(parts: Tuple[str, ...], info: os.stat_result) -> None:
        size = info.st_blocks * 512
        used[0] += size
        for n in range(1, min(depth, len(parts)) + 1):
            sizes[parts[:n]] = sizes.get(parts[:n], 0) + size
        if stat.S_ISDIR(info.st_mode) and len(parts) <= depth:
            folders.add(parts)

    complete = _walk_scratch(root, scan_limit, add)
    ranked = sorted(sizes.items(), key=lambda item: (-item[1], item[0]))[:limit]
    return {
        "largest": [{"path": os.path.join(root, *parts), "bytes": size, "kind": "folder" if parts in folders else "file"}
                    for parts, size in ranked],
        "used_bytes": used[0], "complete": complete,
    }


class DiskGuard:
    """The soft disk check for a workspace whose volume has no quota: ``/scratch`` measured against its limit.

    A walk measures ``/scratch`` after each request (in the background, so
    no answer waits for it) and every ``DISK_CHECK_S`` while a call runs. A
    call is killed when ``/scratch`` passes the limit while it runs, and a
    ``write`` is refused while it is over. A call that starts over the limit
    still runs, so it can delete files: it is killed only when ``/scratch``
    grows past the measure it started at, so a delete still under way at a
    check is never killed for the space it has not freed yet.

    The walks run on one thread started with the guard, so a call that
    takes every process slot (a fork bomb) cannot stop the check; a walk
    that fails keeps the last measure. The guard walks once when it
    starts, so its first answer reports what the volume already holds.
    """

    def __init__(self, root: str, limit_bytes: int, *, interval_s: float = DISK_CHECK_S) -> None:
        from concurrent.futures import ThreadPoolExecutor

        self.root, self.limit_bytes, self.interval_s = root, limit_bytes, interval_s
        self._refreshing: Optional["asyncio.Future[int]"] = None
        self._walker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scratch-walk")
        # The first walk also starts the thread before any call runs.
        self.used_bytes = self._walker.submit(scratch_used_bytes, root).result()

    def usage(self) -> Dict[str, int]:
        """What the answers report: the last walk against the limit."""
        return {"used_bytes": self.used_bytes, "total_bytes": self.limit_bytes}

    def over(self) -> bool:
        return self.used_bytes > self.limit_bytes

    def cause(self) -> Dict[str, int]:
        return {"used_bytes": self.used_bytes, "limit_bytes": self.limit_bytes}

    async def measure(self) -> int:
        try:
            self.used_bytes = await asyncio.get_running_loop().run_in_executor(self._walker, scratch_used_bytes, self.root)
        except (OSError, RuntimeError):
            pass  # the walk could not run: the last measure stands
        return self.used_bytes

    def refresh(self) -> None:
        """Measure in the background, once at a time."""
        if self._refreshing is None or self._refreshing.done():
            self._refreshing = asyncio.ensure_future(self.measure())

    def ceiling(self) -> int:
        """What a call starting now may take ``/scratch`` to: the limit, or the last measure when that is higher.

        A call that starts over the limit may hold or free space, and is
        killed only for adding to it.
        """
        return max(self.limit_bytes, self.used_bytes)

    async def watch(self, started: "asyncio.Future[int]", ceiling: int) -> bool:
        """Kill the call's process group (its pid from ``started``) once ``/scratch`` is past ``ceiling``; whether it did."""
        pid = await started
        while True:
            await asyncio.sleep(self.interval_s)
            if await self.measure() > ceiling:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    return False  # the call ended first
                return True


def size_text(n: int) -> str:
    """Bytes as GiB, or MiB under one GiB."""
    return f"{n / (1 << 30):.2f} GiB" if n >= 1 << 30 else f"{n / (1 << 20):.1f} MiB"


def disk_over_message(cause: Dict[str, int]) -> str:
    """The cause a refused write or a killed call names: ``/scratch``'s use against its limit."""
    return (f"/scratch holds {size_text(cause['used_bytes'])}, past this workspace's "
            f"{size_text(cause['limit_bytes'])}; delete files or reset the workspace")


async def _settle(watch: "Optional[asyncio.Future[bool]]") -> bool:
    """Whether the disk watch killed the call; a watch still waiting is stopped."""
    if watch is None:
        return False
    if not watch.done():
        watch.cancel()
    try:
        return bool(await watch)
    except asyncio.CancelledError:
        return False


# --- leftovers: what a call leaves behind on a Docker workspace seat ---

def become_subreaper() -> None:
    """Adopt the orphans of every process below this one, so a call's detached processes stay below the server.

    Without it a process a call detaches (``setsid``, a double fork) is
    adopted by the container's init, and a sweep would not find it.
    """
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, f"prctl(PR_SET_CHILD_SUBREAPER): {os.strerror(errno)}")


def _proc_table(proc: str) -> Dict[int, Tuple[int, str, int]]:
    """Every process's parent pid, state letter and session id, by pid, from the ``stat`` files under ``proc``."""
    table: Dict[int, Tuple[int, str, int]] = {}
    for name in os.listdir(proc):
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc, name, "stat"), "rb") as handle:
                text = handle.read().decode("utf-8", errors="replace")
        except OSError:
            continue  # exited since the listing
        fields = text.rpartition(")")[2].split()  # the name before ")" may hold spaces or ")"
        if len(fields) >= 4:
            table[int(name)] = (int(fields[1]), fields[0], int(fields[3]))
    return table


def leftovers(root_pid: int, keep: AbstractSet[int] = frozenset(), proc: str = "/proc") -> Dict[int, str]:
    """Every process below ``root_pid`` and its state letter, leaving out ``keep``, what runs below it and its sessions.

    ``keep`` holds the managed processes, each the leader of its own
    session, so a process one of them started and that was adopted here
    after its parent exited still belongs to it. A zombie is listed
    whatever its session, so it is reaped.
    """
    children: Dict[int, List[Tuple[int, str, int]]] = {}
    for pid, (ppid, state, session) in _proc_table(proc).items():
        children.setdefault(ppid, []).append((pid, state, session))
    found: Dict[int, str] = {}
    todo = [root_pid]
    while todo:
        for pid, state, session in children.get(todo.pop(), []):
            if pid in keep or pid in found:
                continue
            if session in keep and state not in ("Z", "X"):
                continue
            found[pid] = state
            todo.append(pid)
    return found


def _reap(pid: int) -> None:
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass  # not this process's child (yet): its parent is still being killed


async def kill_leftovers(keep: AbstractSet[int] = frozenset()) -> int:
    """SIGKILL every process below this one except ``keep`` and what runs below it, and reap them; how many were killed.

    Passes repeat until nothing is left or ``SWEEP_WAIT_S`` has passed: a
    process may fork while a pass kills, and what dies below a killed
    parent is adopted here (``become_subreaper``) before it can be reaped.
    """
    killed: Set[int] = set()
    deadline = time.monotonic() + SWEEP_WAIT_S
    while True:
        found = leftovers(os.getpid(), keep)
        if not found:
            return len(killed)
        for pid, state in found.items():
            if state in ("Z", "X"):
                _reap(pid)
                continue
            try:
                os.kill(pid, signal.SIGKILL)
                killed.add(pid)
            except ProcessLookupError:
                pass
        if time.monotonic() >= deadline:
            return len(killed)
        await asyncio.sleep(SWEEP_POLL_S)


def _below(table: Dict[int, Tuple[int, str, int]], root: int) -> List[int]:
    """Every process below ``root`` in ``table``, parents before their children."""
    children: Dict[int, List[int]] = {}
    for pid, (ppid, _state, _sid) in table.items():
        children.setdefault(ppid, []).append(pid)
    order: List[int] = []
    queue = list(children.get(root, ()))
    while queue:
        pid = queue.pop(0)
        order.append(pid)
        queue.extend(children.get(pid, ()))
    return order


def freeze_below(root: int, proc: str = "/proc", *, running_wait_s: Optional[float] = None,
                 io_wait_s: Optional[float] = None) -> Tuple[List[int], List[int]]:
    """SIGSTOP every process below ``root``; (the stopped, the killed). Before a snapshot, so none runs at the wake.

    A process may fork or continue a sibling while a pass runs, so passes
    repeat until every one is stopped (``T``). One still running user code
    ``running_wait_s`` after its first SIGSTOP is killed; one in
    uninterruptible I/O (``D``) cannot stop before that I/O ends, so it is
    waited for up to ``io_wait_s`` before it is killed. A process already
    stopped is left as it is: the caller keeps the list of what it stopped
    earlier (``_WorkspaceSeat.frozen``).
    """
    running_wait = FREEZE_RUNNING_WAIT_S if running_wait_s is None else running_wait_s
    io_wait = FREEZE_IO_WAIT_S if io_wait_s is None else io_wait_s
    stopped: List[int] = []
    first_seen: Dict[int, float] = {}
    killed: List[int] = []
    start = time.monotonic()
    while True:
        table = _proc_table(proc)
        pending = {pid: table[pid][1] for pid in _below(table, root)
                   if table[pid][1] not in ("T", "t", "Z", "X") and pid not in killed}
        if not pending:
            return stopped, killed
        now = time.monotonic()
        for pid, state in pending.items():
            since = first_seen.setdefault(pid, now)
            bound = io_wait if state == "D" else running_wait
            if now - since >= bound or now - start >= io_wait:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    continue
                killed.append(pid)
                if pid in stopped:
                    stopped.remove(pid)
                continue
            try:
                os.kill(pid, signal.SIGSTOP)
            except ProcessLookupError:
                continue
            if pid not in stopped:
                stopped.append(pid)
        time.sleep(FREEZE_POLL_S)


def thaw(pids: Sequence[int]) -> int:
    """SIGCONT what ``freeze_below`` stopped; how many were still there."""
    resumed = 0
    for pid in pids:
        try:
            os.kill(pid, signal.SIGCONT)
            resumed += 1
        except ProcessLookupError:
            pass
    return resumed


# --- managed processes: the ones that outlive a call ---

class ProcessRefused(ValueError):
    """A process request the workspace cannot do; the message is the cause."""


def _bounded(header: Dict[str, Any], key: str, default: float, top: float) -> float:
    """A number from the request, ``default`` when absent, held to 0..``top``."""
    raw = header.get(key)
    value = default if raw is None else float(raw)
    return min(max(0.0, value), top)


class _Managed:
    """One managed process's record: how it was started, its ring, and its live process while one runs.

    A record read back after the workspace restarted has no live process:
    one that was running then was ended by the release (``lost``), unless
    it was started with ``restart: on_wake`` and is started again.
    """

    def __init__(self, name: str, spec: Dict[str, Any], ring: OutputRing) -> None:
        self.name, self.spec, self.ring = name, spec, ring
        self.process: Optional[ManagedProcess] = None
        self.lost = False
        self.restarts = 0
        self.started_at = 0.0
        self.ended_at = 0.0
        self.exit_code: Optional[int] = None
        self.read_mark = ring.total  # where a read that names no offset starts

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.running

    def state(self) -> str:
        if self.lost:
            return "lost"
        if self.process is None:
            return "exited"
        if self.process.running:
            return "running"
        return "stopped" if self.process.stopped else "exited"

    def ended(self) -> Tuple[float, Optional[int]]:
        if self.process is not None and not self.process.running:
            return self.process.ended_at, self.process.exit_code
        return self.ended_at, self.exit_code

    def describe(self, root: str) -> Dict[str, Any]:
        """The record as a request answers it."""
        ended_at, exit_code = self.ended()
        cpu, rss = self.process.usage() if self.process is not None else (0.0, 0)
        return {
            "name": self.name, "argv": self.spec["argv"], "cwd": self.spec["cwd"], "stdin": bool(self.spec["stdin"]),
            "state": self.state(), "pid": self.process.pid if self.running and self.process is not None else None,
            "started_at": round(self.process.started_at if self.process is not None else self.started_at, 3),
            "ended_at": round(ended_at, 3) if ended_at else None, "exit_code": exit_code,
            "cpu_seconds": cpu, "rss_bytes": rss, "output_bytes": self.ring.total,
            "input_open": bool(self.process is not None and self.process.input_open),
            "restart": self.spec.get("restart") or "no", "restarts": self.restarts,
            "log": os.path.relpath(self.ring.path, root),
        }

    def saved(self) -> Dict[str, Any]:
        """The record as the state file keeps it."""
        ended_at, exit_code = self.ended()
        return {
            "name": self.name, "spec": self.spec, "ring_start": self.ring.start, "state": self.state(),
            "started_at": self.process.started_at if self.process is not None else self.started_at,
            "ended_at": ended_at, "exit_code": exit_code, "restarts": self.restarts,
        }


def _on_thread(work: Callable[..., Any], *args: Any) -> "asyncio.Future[Any]":
    return asyncio.get_running_loop().run_in_executor(None, functools.partial(work, *args))


class ProcessTable:
    """The workspace's managed processes: the ``process`` request's ``start``, ``list``, ``read``, ``write`` and ``stop``.

    Each runs in its own group through the server's launcher (bubblewrap
    sharing the guest's network on Firecracker, as it is in a container;
    a skill's limited policy, kept in its spec, runs it where the server's
    ``CallNetworks`` puts that skill's calls),
    writes its output to a ring under ``PROCESS_DIR``, and is kept in the
    state file there, so a workspace that restarted (a Docker start, a
    restore from the golden) reads back what ran and why it ended, and
    starts again each process marked ``restart: on_wake`` (``recover``).
    A restore from a memory snapshot keeps the table as it was.
    """

    def __init__(
        self, root: str, *, launcher: Launcher, env: EnvFactory, log: Log, leader_is_wrapper: bool = False,
        networks: Optional[CallNetworks] = None, launcher_env: Optional[Dict[str, str]] = None,
    ) -> None:
        self.root, self.launcher, self.env, self.log = root, launcher, env, log
        self.launcher_env = launcher_env
        self.networks = networks or CallNetworks()
        self.leader_is_wrapper = leader_is_wrapper
        self.dir = os.path.join(root, PROCESS_DIR)
        self.entries: Dict[str, _Managed] = {}
        self._loaded = False
        # Held while a start checks a name, spawns and records it (the server holds it around its own set-up too).
        self.lock = asyncio.Lock()
        # How a start places its files: on a thread; the server puts its own here, which a quiesce waits for.
        self.off_loop: Callable[..., Any] = _on_thread
        # Whether a quiesce began; the server puts its own here. Nothing is started after one.
        self.pausing: Callable[[], bool] = lambda: False

    def pids(self) -> Set[int]:
        """The running managed processes' pids (each its own session's id)."""
        return {e.process.pid for e in self.entries.values() if e.running and e.process is not None}

    def running(self) -> int:
        return sum(1 for e in self.entries.values() if e.running)

    def running_pids(self) -> Dict[str, int]:
        """The pid of each running managed process, by name."""
        return {e.name: e.process.pid for e in self.entries.values() if e.running and e.process is not None}

    def running_names(self) -> List[str]:
        return sorted(e.name for e in self.entries.values() if e.running)

    # --- the state file ---

    async def recover(self) -> None:
        """Once per life of the server: read back the records a previous life kept; start the marked ones again.

        A record that says ``running`` was ended by the release. One started
        with ``restart: on_wake`` is started again, with empty input, and
        waited for as its start was (its readiness, at most its timeout),
        so the request that woke the workspace finds it serving.
        """
        if self._loaded:
            return
        self._loaded = True
        try:
            records_dir(self.root)  # before any of it is read: a link left there is removed, never followed
            with open(os.path.join(self.dir, PROCESS_STATE_FILE), encoding="utf-8") as handle:
                saved = json.load(handle).get("processes") or []
        except (OSError, ValueError):
            return  # none yet, or unreadable: nothing ran that we can name
        marked: List[_Managed] = []
        for row in saved:
            name = str(row.get("name") or "")
            if not _valid_name(name) or name in self.entries:
                continue
            entry = _Managed(name, dict(row.get("spec") or {}), self._ring(name, int(row.get("ring_start") or 0)))
            entry.started_at = float(row.get("started_at") or 0.0)
            entry.ended_at = float(row.get("ended_at") or 0.0)
            entry.exit_code = row.get("exit_code")
            entry.restarts = int(row.get("restarts") or 0)
            if row.get("state") == "running":
                entry.lost, entry.ended_at = True, time.time()
                if entry.spec.get("restart") == RESTART_ON_WAKE:
                    marked.append(entry)
            self.entries[name] = entry
        for entry in marked:
            try:
                await self._spawn(entry)
            except ProcessRefused as exc:
                self.log(f"WORKSPACE_PROCESS action=restart name={entry.name} error={exc}")
                continue
            entry.lost, entry.restarts = False, entry.restarts + 1
        if saved:
            self.save()
        waits = [self._ready(entry) for entry in marked if entry.running]
        for entry, (ready, note) in zip([e for e in marked if e.running], await asyncio.gather(*waits)):
            self.log(f"WORKSPACE_PROCESS action=restart name={entry.name} ready={ready} note={note!r}")

    def save(self, *, ended_by_release: AbstractSet[str] = frozenset()) -> None:
        """Write the state file. ``ended_by_release``: names of processes the release itself ended (killed by its
        freeze), kept as ``running``, which is how ``recover`` knows a process the release ended."""
        rows = [e.saved() for e in self.entries.values()]
        for row in rows:
            if row["name"] in ended_by_release:
                row.update(state="running", ended_at=0.0, exit_code=None)
        path = os.path.join(records_dir(self.root), PROCESS_STATE_FILE)
        with open(path + ".tmp", "w", encoding="utf-8") as handle:
            json.dump({"processes": rows}, handle)
        os.replace(path + ".tmp", path)

    def _ring(self, name: str, start: int = 0) -> OutputRing:
        return OutputRing(os.path.join(self.dir, f"{name}.log"), start=start)

    # --- the request ---

    async def handle(
        self, header: Dict[str, Any], files: List[Frame], started: Optional[Callable[[], None]] = None,
        before_wait: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        """One ``process`` request; its answer. ``ProcessRefused`` with the cause for one it cannot do.
        ``started``: ``start``'s. ``before_wait``: ``read``'s."""
        await self.recover()
        action = str(header.get("action") or "")
        if files and action != "start":
            raise ProcessRefused(f"only start places files; {action or 'this request'} sent {len(files)}")
        if action == "list":
            return {"type": "result", "processes": [e.describe(self.root) for e in self.entries.values()]}
        if action == "start":
            return await self.start(header, files, started)
        entry = self.entries.get(str(header.get("name") or ""))
        if entry is None:
            known = ", ".join(sorted(self.entries)) or "none"
            raise ProcessRefused(f"no managed process is named {header.get('name')!r} (known: {known})")
        if action == "read":
            return await self.read(entry, header, before_wait)
        if action == "write":
            return await self.write(entry, header)
        if action == "stop":
            return await self.stop(entry, header)
        raise ProcessRefused(f"action must be start, list, read, write or stop, not {action!r}")

    async def start(
        self, header: Dict[str, Any], files: List[Frame], started: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        """Start the named process and wait for its readiness. A caller that holds ``lock`` already passes
        ``started``, which releases it: called once the process runs, before the wait."""
        name = str(header.get("name") or "")
        if not _valid_name(name):
            raise ProcessRefused(f"name must be 1 to {PROCESS_NAME_MAX} letters, digits, '_', '.' or '-', "
                                 f"not starting with '.'; got {name!r}")
        argv = [str(a) for a in (header.get("argv") or [])]
        if not argv:
            raise ProcessRefused("empty argv")
        if started is None:
            async with self.lock:
                entry, pid = await self._add(name, argv, header, files)
        else:
            entry, pid = await self._add(name, argv, header, files)
            started()
        ready, note = await self._ready(entry)
        self.log(f"WORKSPACE_PROCESS action=start name={name} pid={pid} ready={ready}")
        answer = {"type": "result", "process": entry.describe(self.root), "ready": ready, "ready_note": note}
        if not ready and entry.process is not None:
            answer["output"] = self._output(entry, entry.process.start_offset, START_TAIL_BYTES, latest=True)
        return answer

    async def _add(self, name: str, argv: List[str], header: Dict[str, Any], files: List[Frame]) -> Tuple[_Managed, int]:
        """Start the named process and record it as managed; (its record, its pid). Under ``lock``."""
        previous = self.entries.get(name)
        if previous is not None and previous.running:
            raise ProcessRefused(f"{name} is running; stop it first, or start this one under another name")
        if self.running() >= MAX_PROCESSES:
            names = ", ".join(sorted(e.name for e in self.entries.values() if e.running))
            raise ProcessRefused(f"this workspace runs at most {MAX_PROCESSES} managed processes and has {names}; "
                                 "stop one first")
        cwd = safe_scratch_path(str(header.get("cwd") or self.root), self.root)
        if cwd is None:
            raise ProcessRefused(f"cwd must be under {self.root}")
        with folder_under(cwd, self.root, create=True):
            pass
        await self.off_loop(place_files, cwd, files, self.root)
        if self.pausing():
            raise ProcessRefused("the workspace is pausing; try again")
        restart = str(header.get("restart") or "no")
        if restart not in (RESTART_ON_WAKE, "no"):
            raise ProcessRefused(f"restart must be {RESTART_ON_WAKE!r} or 'no', not {restart!r}")
        port = header.get("ready_port")
        spec: Dict[str, Any] = {
            "argv": argv, "cwd": cwd, "stdin": bool(header.get("stdin")), "restart": restart,
            "ready_port": int(port) if port is not None else None, "ready_text": str(header.get("ready_text") or ""),
            "ready_timeout": _bounded(header, "ready_timeout", READY_TIMEOUT_S, READY_TIMEOUT_MAX_S),
            "network": header.get("network"),
        }
        entry = _Managed(name, spec, previous.ring if previous is not None else self._ring(name))
        pid = await self._spawn(entry)
        self.entries.pop(name, None)
        self.entries[name] = entry
        self._prune()
        self.save()
        return entry, pid

    async def _spawn(self, entry: _Managed) -> int:
        """Start the record's process as its spec says; its pid. ``ProcessRefused`` when it cannot start."""
        spec = entry.spec
        try:
            records_dir(self.root)  # the launcher mounts it
            with folder_under(spec["cwd"], self.root, create=True):
                pass
        except OSError as exc:
            raise ProcessRefused(f"cannot start {entry.name}: {exc}") from exc
        try:
            net = await self.networks.enter(spec.get("network"))
        except NetworkRefused as exc:
            raise ProcessRefused(f"cannot start {entry.name}: {exc}") from exc
        entry.process = ManagedProcess(entry.name, entry.ring, leader_is_wrapper=self.leader_is_wrapper,
                                       on_exit=self.save)
        try:
            launched, launch_env = launch(self.launcher, self.launcher_env, spec["argv"], cwd=spec["cwd"],
                                          netns=net.netns, binds=net.binds, env=self.env({**PROCESS_ENV, **net.env}))
            pid = await entry.process.start(launched, env=launch_env, cwd=spec["cwd"], stdin=bool(spec["stdin"]))
        except OSError as exc:
            raise ProcessRefused(f"cannot start {entry.name}: {exc}") from exc
        protect_server(pid)
        return pid

    async def _ready(self, entry: _Managed) -> Tuple[bool, str]:
        """The spec's readiness wait for the record's live process."""
        assert entry.process is not None
        spec = entry.spec
        return await wait_ready(entry.process, port=spec.get("ready_port"), text=str(spec.get("ready_text") or ""),
                                timeout=float(spec.get("ready_timeout") or READY_TIMEOUT_S))

    def _prune(self) -> None:
        """Drop the oldest ended records, rings and all, past ``MAX_ENDED``."""
        ended = sorted((e for e in self.entries.values() if not e.running), key=lambda e: e.ended()[0] or e.started_at)
        for entry in ended[:max(0, len(ended) - MAX_ENDED)]:
            del self.entries[entry.name]
            entry.ring.clear()

    def _output(self, entry: _Managed, offset: int, max_bytes: int, *, latest: bool) -> Dict[str, Any]:
        text, first, following, skipped = entry.ring.read(offset, max_bytes, latest=latest)
        return {"text": text, "offset": first, "next_offset": following, "skipped": skipped}

    async def read(
        self, entry: _Managed, header: Dict[str, Any], before_wait: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        """Output from ``offset``, or (none named) what came since the last read, the newest when more came.

        ``wait_seconds`` waits for some first (at most ``READ_WAIT_MAX_S``),
        or with ``until_exit`` for the process to end (at most
        ``END_WAIT_MAX_S``). ``before_wait`` is called before either wait: a
        caller that holds a turn other requests wait for gives it up there,
        and nothing after the wait needs it (no await follows).
        """
        named = header.get("offset")
        offset = int(named) if named is not None else entry.read_mark
        to_end = bool(header.get("until_exit"))
        wait = _bounded(header, "wait_seconds", 0.0, END_WAIT_MAX_S if to_end else READ_WAIT_MAX_S)
        if wait and entry.process is not None and entry.process.running:
            if before_wait is not None:
                before_wait()
            if to_end:
                await entry.process.wait_ended(wait)
            else:
                await entry.process.wait_output(offset, wait)
        size = int(_bounded(header, "max_bytes", READ_BYTES, READ_BYTES_MAX)) or READ_BYTES
        output = self._output(entry, offset, size, latest=named is None)
        entry.read_mark = max(entry.read_mark, output["next_offset"])
        return {"type": "result", "process": entry.describe(self.root), "output": output}

    async def write(self, entry: _Managed, header: Dict[str, Any]) -> Dict[str, Any]:
        """Text to a process started with stdin; ``close`` ends its input after it. Output after ``offset`` answers it."""
        if entry.process is None:
            raise ProcessRefused(f"{entry.name} is not running ({entry.state()})")
        text = str(header.get("text") or "")
        data = text.encode("utf-8")
        if len(data) > INPUT_MAX_BYTES:
            raise ProcessRefused(f"one write sends at most {INPUT_MAX_BYTES} bytes; this was {len(data)}")
        offset = entry.ring.total
        try:
            if data:
                await entry.process.write(data)
            if header.get("close"):
                await entry.process.close_input()
        except ValueError as exc:
            raise ProcessRefused(str(exc)) from exc
        return {"type": "result", "process": entry.describe(self.root), "offset": offset, "bytes_written": len(data)}

    async def stop(self, entry: _Managed, header: Dict[str, Any]) -> Dict[str, Any]:
        """SIGTERM to its group, SIGKILL after ``grace_seconds``; an ended process answers as it is."""
        if entry.running and entry.process is not None:
            await entry.process.stop(_bounded(header, "grace_seconds", STOP_GRACE_S, STOP_GRACE_MAX_S))
            self.log(f"WORKSPACE_PROCESS action=stop name={entry.name} exit_code={entry.process.exit_code}")
        return {"type": "result", "process": entry.describe(self.root)}


def _valid_name(name: str) -> bool:
    return 0 < len(name) <= PROCESS_NAME_MAX and not name.startswith(".") and set(name) <= PROCESS_NAME_CHARS


# --- previews: a managed process's port shown through the preview relay ---

def listening_ports(roots: AbstractSet[int], proc: str = "/proc") -> Set[int]:
    """The TCP ports listened on by ``roots``, every process below them and every process in their sessions.

    A socket is found by its inode: the ``socket:[N]`` links under each
    process's ``fd`` matched with the ``LISTEN`` rows of ``net/tcp`` and
    ``net/tcp6`` (state ``0A``). A process this server cannot read is
    left out.
    """
    table = _proc_table(proc)
    children: Dict[int, List[int]] = {}
    for pid, (ppid, _state, _session) in table.items():
        children.setdefault(ppid, []).append(pid)
    todo = [pid for pid in roots if pid in table] + [pid for pid, row in table.items() if row[2] in roots]
    tree: Set[int] = set()
    while todo:
        pid = todo.pop()
        if pid not in tree:
            tree.add(pid)
            todo.extend(children.get(pid, []))
    inodes: Set[str] = set()
    for pid in tree:
        fd_dir = os.path.join(proc, str(pid), "fd")
        try:
            names = os.listdir(fd_dir)
        except OSError:
            continue
        for name in names:
            try:
                target = os.readlink(os.path.join(fd_dir, name))
            except OSError:
                continue
            if target.startswith("socket:["):
                inodes.add(target[8:-1])
    ports: Set[int] = set()
    for table_name in ("tcp", "tcp6"):
        try:
            with open(os.path.join(proc, "net", table_name), encoding="ascii") as handle:
                rows = handle.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) > 9 and fields[3] == "0A" and fields[9] in inodes:
                ports.add(int(fields[1].rsplit(":", 1)[1], 16))
    return ports


class PreviewRefused(ValueError):
    """A preview request the workspace cannot do; the message is the cause."""


def dial_target(dial: str) -> Tuple[str, int, bool]:
    """``(host, port, tls)`` of the relay address a preview dials: ``tls://host:port`` or ``tcp://host:port``."""
    scheme, sep, rest = dial.partition("://")
    if not sep or scheme not in ("tls", "tcp"):
        raise ValueError(f"a preview relay address is tls://host:port or tcp://host:port, not {dial!r}")
    host, port = _relay.parse_host_port(rest, what="preview relay address")
    return host, port, scheme == "tls"


def _relay_ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    try:
        import certifi  # the guest's Python may know no system store; certifi's is the one pip uses
    except ImportError:
        return context
    context.load_verify_locations(certifi.where())
    return context


class PreviewDialer:
    """One open preview's connection to the preview relay, kept up while the preview is open.

    It dials the relay (``HELLO_PREVIEW`` with the preview's dial token)
    and serves each browser connection the relay attaches as a channel:
    a connection to the preview's port on localhost (``open_local``: IPv4 or IPv6 loopback), its bytes spliced
    both ways. It dials again with backoff when the connection drops. When
    the preview's process is not running it tells the relay (``ENDED``,
    ``process_stopped``); when the relay refuses the preview as ended it
    forgets it (``forget``).
    """

    def __init__(self, row: Dict[str, Any], *, running: Callable[[], bool], forget: Callable[[str], None],
                 log: Log) -> None:
        self.row, self.running, self.forget, self.log = row, running, forget, log
        self.preview_id = str(row["id"])
        self.task: Optional["asyncio.Future[None]"] = None
        self.channels: Dict[int, asyncio.StreamWriter] = {}

    def start(self) -> None:
        if self.task is None or self.task.done():
            self.task = asyncio.ensure_future(self._run())

    async def stop(self) -> None:
        task, self.task = self.task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._close_channels()

    def _close_channels(self) -> None:
        for writer in self.channels.values():
            writer.close()
        self.channels.clear()

    async def _run(self) -> None:
        tries = 0
        while True:
            welcomed = False
            try:
                welcomed, ended = await self._session()
            except (OSError, ssl.SSLError, asyncio.TimeoutError, ValueError, _relay.RelayError) as exc:
                self.log(f"WORKSPACE_PREVIEW action=dial id={self.preview_id} error={type(exc).__name__}: {exc}")
                ended = ""
            finally:
                self._close_channels()
            if ended:
                self.log(f"WORKSPACE_PREVIEW action=ended id={self.preview_id} reason={ended}")
                self.forget(self.preview_id)
                return
            tries = 0 if welcomed else tries + 1
            await asyncio.sleep(DIAL_BACKOFF_S[min(tries, len(DIAL_BACKOFF_S) - 1)])

    async def _session(self) -> Tuple[bool, str]:
        """One connection to the relay: (welcomed, why the preview ended, or "" to dial again)."""
        host, port, tls = dial_target(str(self.row.get("dial") or ""))
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=_relay_ssl_context() if tls else None,
                                    server_hostname=host if tls else None), DIAL_TIMEOUT_S)
        frames = _relay.FrameWriter(writer)
        watch: Optional["asyncio.Future[None]"] = None
        try:
            await frames.send_json(_relay.HELLO_PREVIEW, {"protocol": _relay.PREVIEW_PROTOCOL,
                                                          "preview_id": self.preview_id,
                                                          "token": str(self.row.get("token") or "")})
            answer = await asyncio.wait_for(_relay.read_frame(reader), DIAL_TIMEOUT_S)
            if answer is None or answer.kind == _relay.REFUSED:
                body = answer.json() if answer is not None else {}
                self.log(f"WORKSPACE_PREVIEW action=refused id={self.preview_id} reason={body.get('reason')!r}")
                return False, "refused" if body.get("ended") else ""
            if answer.kind != _relay.WELCOME:
                raise _relay.RelayError(f"the relay answered hello with frame type {answer.kind}")
            self.log(f"WORKSPACE_PREVIEW action=connected id={self.preview_id}")
            watch = asyncio.ensure_future(self._watch_process(frames))
            while True:
                frame = await _relay.read_frame(reader)
                if frame is None:
                    return True, ""
                if frame.kind == _relay.PING:
                    await frames.send(_relay.PONG)
                elif frame.kind == _relay.ATTACHED:
                    asyncio.ensure_future(self._attach(frame.channel, frames))
                elif frame.kind == _relay.DATA:
                    await self._to_app(frame.channel, frame.payload, frames)
                elif frame.kind == _relay.DETACHED:
                    app = self.channels.pop(frame.channel, None)
                    if app is not None:
                        app.close()
                elif frame.kind == _relay.REFUSED:
                    body = frame.json()
                    return True, str(body.get("reason") or "ended") if body.get("ended") else ""
        finally:
            if watch is not None:
                watch.cancel()
            frames.close()

    async def _watch_process(self, frames: Any) -> None:
        """Tell the relay once the preview's process is no longer running; the relay ends the preview."""
        while self.running():
            await asyncio.sleep(PREVIEW_PROCESS_CHECK_S)
        try:
            await frames.send_json(_relay.ENDED, {"reason": "process_stopped"})
        except (ConnectionError, OSError) as exc:
            self.log(f"WORKSPACE_PREVIEW action=ended_not_sent id={self.preview_id} error={type(exc).__name__}")

    async def _attach(self, channel: int, frames: Any) -> None:
        """A browser connection: a connection to the preview's port, answered ATTACHED, or DETACHED when refused."""
        try:
            reader, writer = await open_local(int(self.row["port"]))
        except OSError:
            await frames.send(_relay.DETACHED, channel)
            return
        self.channels[channel] = writer
        try:
            await frames.send(_relay.ATTACHED, channel)
            while True:
                data = await reader.read(_relay.MAX_PAYLOAD)
                if not data:
                    break
                await frames.send(_relay.DATA, channel, data)
        except (ConnectionError, OSError) as exc:  # either end went; the channel ends below either way
            self.log(f"WORKSPACE_PREVIEW action=channel_lost id={self.preview_id} error={type(exc).__name__}")
        finally:
            if self.channels.pop(channel, None) is not None:
                writer.close()
                try:
                    await frames.send(_relay.DETACHED, channel)
                except (ConnectionError, OSError) as exc:  # the relay connection is gone and the channel with it
                    self.log(f"WORKSPACE_PREVIEW action=detach_not_sent id={self.preview_id} "
                             f"error={type(exc).__name__}")

    async def _to_app(self, channel: int, payload: bytes, frames: Any) -> None:
        app = self.channels.get(channel)
        if app is None:
            return
        try:
            app.write(payload)
            await app.drain()
        except (ConnectionError, OSError):
            self.channels.pop(channel, None)
            app.close()
            await frames.send(_relay.DETACHED, channel)


class PreviewTable:
    """The workspace's previews: the ``preview`` request's ``open``, ``close`` and ``list``.

    A preview shows one running managed process's port. ``open`` is
    refused unless the process runs and listens on that port itself, and
    never for this server's own port. The platform's record decides
    whether a preview is open; this table keeps at most ``MAX_PREVIEWS``,
    the oldest going first. The previews are kept in
    ``PREVIEW_STATE_FILE`` beside the process records, so a workspace that
    restarted still knows them.
    """

    def __init__(self, root: str, processes: ProcessTable, *, link_port: int, log: Log,
                 ports: Callable[[AbstractSet[int]], Set[int]] = listening_ports) -> None:
        self.root, self.processes, self.link_port, self.log = root, processes, link_port, log
        self.path = os.path.join(root, PROCESS_DIR, PREVIEW_STATE_FILE)
        self.ports = ports
        self.entries: Dict[str, Dict[str, Any]] = {}
        self.dialers: Dict[str, PreviewDialer] = {}
        self._loaded = False

    def load(self) -> None:
        """Once per life of the server: the previews a previous life kept."""
        if self._loaded:
            return
        self._loaded = True
        try:
            with open(self.path, encoding="utf-8") as handle:
                rows = json.load(handle).get("previews") or []
        except (OSError, ValueError):
            return
        for row in rows:
            if isinstance(row, dict) and row.get("id"):
                self.entries[str(row["id"])] = row

    def save(self) -> None:
        records_dir(self.root)
        with open(self.path + ".tmp", "w", encoding="utf-8") as handle:
            json.dump({"previews": list(self.entries.values())}, handle)
        os.replace(self.path + ".tmp", self.path)

    @staticmethod
    def describe(row: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": row["id"], "process": row["process"], "port": row["port"]}

    # --- dialing the relay ---

    def resume(self) -> None:
        """Dial the relay for every kept preview not dialing yet (after a wake, before any request is answered)."""
        self.load()
        for row in self.entries.values():
            if row.get("dial") and row.get("token") and row["id"] not in self.dialers:
                self._dial(row)

    def _dial(self, row: Dict[str, Any]) -> None:
        name = str(row["process"])

        def running() -> bool:
            entry = self.processes.entries.get(name)
            return entry is not None and entry.running

        dialer = PreviewDialer(row, running=running, forget=self.forget, log=self.log)
        self.dialers[row["id"]] = dialer
        dialer.start()

    async def _hang_up(self, preview_id: str) -> None:
        dialer = self.dialers.pop(preview_id, None)
        if dialer is not None:
            await dialer.stop()

    def forget(self, preview_id: str) -> None:
        """A preview the relay ended: drop it and its dialer (which is ending itself)."""
        self.dialers.pop(preview_id, None)
        if self.entries.pop(preview_id, None) is not None:
            self.save()

    async def hang_up_all(self) -> None:
        """Close every dial (a quiesce): the next request after a wake dials again."""
        for preview_id in list(self.dialers):
            await self._hang_up(preview_id)

    async def handle(self, header: Dict[str, Any]) -> Dict[str, Any]:
        """One ``preview`` request; its answer. ``PreviewRefused`` with the cause for one it cannot do."""
        self.load()
        action = str(header.get("action") or "")
        if action == "list":
            return {"type": "result", "previews": [self.describe(row) for row in self.entries.values()]}
        preview_id = str(header.get("id") or "")
        if not preview_id:
            raise PreviewRefused(f"{action or 'a preview request'} names the preview: pass id")
        if action == "open":
            answer = self.open(preview_id, header)
            await self._hang_up(preview_id)
            if self.entries[preview_id]["dial"] and self.entries[preview_id]["token"]:
                self._dial(self.entries[preview_id])
            return answer
        if action == "close":
            row = self.entries.pop(preview_id, None)
            await self._hang_up(preview_id)
            self.save()
            self.log(f"WORKSPACE_PREVIEW action=close id={preview_id} known={row is not None}")
            return {"type": "result", "closed": row is not None}
        raise PreviewRefused(f"action must be open, close or list, not {action!r}")

    def open(self, preview_id: str, header: Dict[str, Any]) -> Dict[str, Any]:
        name = str(header.get("process") or "")
        try:
            port = int(header.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        if not 0 < port < 65536:
            raise PreviewRefused(f"port must be from 1 to 65535, not {header.get('port')!r}")
        if port == self.link_port:
            raise PreviewRefused(f"port {port} is the workspace's own link; a preview shows a managed process's port")
        entry = self.processes.entries.get(name)
        if entry is None or not entry.running or entry.process is None:
            running = ", ".join(sorted(e.name for e in self.processes.entries.values() if e.running)) or "none"
            raise PreviewRefused(f"no managed process named {name!r} is running (running: {running}); start it with "
                                 "its server first")
        found = self.ports({entry.process.pid})
        if port not in found:
            listens = ", ".join(str(p) for p in sorted(found)) or "no port yet"
            raise PreviewRefused(f"{name} does not listen on port {port} (it listens on {listens})")
        while preview_id not in self.entries and len(self.entries) >= MAX_PREVIEWS:
            oldest = next(iter(self.entries))
            self.entries.pop(oldest)
            dropped = self.dialers.pop(oldest, None)
            if dropped is not None and dropped.task is not None:
                dropped.task.cancel()
            self.log(f"WORKSPACE_PREVIEW action=drop id={oldest} reason=full")
        self.entries[preview_id] = {"id": preview_id, "process": name, "port": port,
                                    "dial": str(header.get("dial") or ""), "token": str(header.get("token") or "")}
        self.save()
        self.log(f"WORKSPACE_PREVIEW action=open id={preview_id} process={name} port={port}")
        return {"type": "result", "preview": self.describe(self.entries[preview_id])}


# --- the link server ---

# What a request's header says about its turn: the lane its caller is in (one agent's own calls, or one call it
# runs in the background; a request with none is a lane of its own), and for an exec the seconds left of the
# time limit of the call that sends it.
LANE_KEY = "lane"
LIMIT_KEY = "limit_s"


def entries_access(rows: Any) -> str:
    """A person's credentials by what they allow: each one's name, entry, access level, proxy part and whether it has
    a value, never the value. "" for none."""
    kept = sorted(
        json.dumps({"name": row.get("name"), "entry": row.get("entry"), "access": row.get("access"),
                    "value": bool(row.get("value")), "part": row.get("part"), "env": row.get("env")},
                   sort_keys=True, default=str)
        for row in (rows if isinstance(rows, list) else []) if isinstance(row, dict))
    return hashlib.sha256("\n".join(kept).encode("utf-8")).hexdigest() if kept else ""


def request_access(header: Mapping[str, Any]) -> Dict[str, Any]:
    """What a request would put in force, only the parts it brings: the network policy, the skill's credentialed
    upstreams by name and the person's entries with their access levels.

    Values are left out, so newer values of the same access compare equal;
    that an entry has no value does not (its hosts answer 403). A refresh
    brings nothing: it renews what is held and nothing else.
    """
    access: Dict[str, Any] = {}
    upstreams = header.get(UPSTREAMS_KEY)
    if isinstance(upstreams, list):
        access["upstreams"] = tuple(sorted(str(row.get("name")) for row in upstreams if isinstance(row, dict)))
    intercepts = header.get(INTERCEPTS_KEY)
    if isinstance(intercepts, dict) and not intercepts.get(REFRESH_KEY):
        # A gate names what they are and keeps them until the turn.
        access["entries"] = str(intercepts.get(ACCESS_KEY) or "") or entries_access(intercepts.get("credentials"))
    policy = header.get("network")
    if isinstance(policy, dict):
        access["network"] = (str(policy.get("mode")), tuple(sorted(str(h) for h in policy.get("hosts") or [])))
    return access


def _no_access() -> Dict[str, Any]:
    """What is in force before any request brought anything."""
    return {"upstreams": (), "entries": "", "network": ("open", ())}


def _not_started(waited: Mapping[str, float]) -> Dict[str, Any]:
    return {"type": "error", "not_started": True, **waited, "message": (
        "not started: this call's time limit ended before the command's turn in this workspace, so it has not run")}


class WorkspaceLinkServer(_link.LinkServer):
    """The workspace seat's link server: one request per connection; commands take turns, and file and process
    requests take theirs beside them."""

    refusal_label = "WORKSPACE_LINK_REFUSED"
    queue_owners = True

    def __init__(
        self, *, launcher: Launcher, env: EnvFactory, log: Log = _link.print_log,
        root: Optional[str] = None, port: Optional[int] = None, scratch_limit_bytes: int = 0, sweep: bool = False,
        launcher_wraps: bool = False, networks: Optional[CallNetworks] = None, link_socket: str = "",
        delivered_files: Optional[DeliveredFiles] = None, launcher_env: Optional[Dict[str, str]] = None,
    ) -> None:
        """``scratch_limit_bytes``: the soft disk check's limit (``DiskGuard``); 0 when the volume enforces its own size.

        ``sweep``: after each exec, kill what the call left below this process (``kill_leftovers``).
        ``launcher_wraps``: the launcher's argv starts a sandbox wrapper that passes no signal on (bubblewrap).
        ``networks``: what a request's network policy runs in; the base refuses a limited one.
        ``link_socket``: listen on this Unix socket instead of the port (a gated Docker workspace).
        ``delivered_files``: where an exec's delivered secrets' files go (``DELIVERED_DIR``, the call reading
        each where it is, when none is given).
        ``launcher_env``: the launcher sets the call's environment inside its sandbox (``launcher(..., env=)``),
        and the launched process itself runs with this fixed one (a Firecracker seat); None: the call's environment
        is the process's (a Docker container, which is the sandbox).
        """
        super().__init__(port=port, log=log)
        self.launcher, self.env = launcher, env
        self.launcher_env = launcher_env
        self.root = root or SCRATCH_ROOT
        self.disk = DiskGuard(self.root, scratch_limit_bytes) if scratch_limit_bytes > 0 else None
        self.sweep = sweep
        self.link_socket = link_socket
        self.networks = networks or CallNetworks()
        self.processes = ProcessTable(self.root, launcher=launcher, env=env, log=self.log,
                                      leader_is_wrapper=launcher_wraps, networks=self.networks,
                                      launcher_env=launcher_env)
        self.previews = PreviewTable(self.root, self.processes, link_port=self.port, log=self.log)
        self.delivered = delivered_files or DeliveredFiles(DELIVERED_DIR)
        # The group of the call running with delivered secrets, which a quiesce kills before it removes their files.
        self.delivered_call: Optional[int] = None
        # The turns, always taken in this order: the request's lane, then commands (one runs at a time), or
        # commands (only a request that must follow the running one) and then file and process requests. A
        # command takes no file turn.
        self._lanes: Dict[str, Tuple[asyncio.Lock, int]] = {}
        self._commands = asyncio.Lock()
        self._requests = asyncio.Lock()
        # Held around what one request does to the whole workspace: holding credentials, entering the network,
        # restoring and starting managed processes, and the sweep after a command.
        self._setup = self.processes.lock
        self._access = _no_access()
        self._secret_command = False
        # File work running on a thread, which a quiesce lets finish.
        self._file_work: Set["asyncio.Future[Any]"] = set()
        self.processes.off_loop = self._off_loop
        self.processes.pausing = lambda: self.paused

    def managed_pids(self) -> AbstractSet[int]:
        """The managed processes, which a sweep leaves running with everything in their sessions."""
        return self.processes.pids()

    def announce_serving(self) -> None:
        where = f"socket={self.link_socket}" if self.link_socket else f"port={self.port}"
        self.log(f"WORKSPACE_SERVING {where}{self.proof_suffix()}")

    async def listen(self) -> None:
        if not self.link_socket:
            await super().listen()
            return
        if self.server is None:
            try:
                os.unlink(self.link_socket)
            except FileNotFoundError:
                pass
            self.server = await asyncio.start_unix_server(self.serve, path=self.link_socket, limit=_link.STREAM_LIMIT)
        self.admitting, self.paused = True, False
        self.announce_serving()

    def usage(self) -> Optional[Dict[str, int]]:
        """``/scratch``'s used and total bytes for an answer: the soft check's walk, else ``statvfs``; None when unreadable."""
        if self.disk is not None:
            return self.disk.usage()
        try:
            return scratch_usage(self.root)
        except OSError:
            return None  # no volume to read (a test root that went): the answer goes without it

    async def quiesce(self) -> str:
        """Close every socket; the marker's suffix names the running managed processes (``processes=N``).

        Admission stops first (``stop_admitting``), so no request is taken
        after the proxy's credentials and the delivered files are dropped.
        Their records are saved first, so a workspace that comes back without
        its memory reads what ran; one the freeze had to kill was ended by
        the release and is saved so. A Firecracker host keeps a memory file
        of a workspace whose marker names any.
        """
        self.stop_admitting()
        await self.previews.hang_up_all()
        await self.networks.close()
        self._access = _no_access()
        self.drop_delivered()
        suffix = await super().quiesce()
        if self._file_work:
            await asyncio.wait(set(self._file_work))  # a write half done is finished before the disks are synced
        ran = self.processes.running_pids()
        killed = set(await self.before_snapshot())  # the count below is what the snapshot holds
        running = self.processes.running()
        if self.processes.entries:
            self.processes.save(ended_by_release={name for name, pid in ran.items() if pid in killed})
        return f"processes={running}" if running else suffix

    def on_call_started(self, pid: int) -> None:
        """Called when an exec's process has started (a Firecracker seat checks a first call's descriptors)."""

    async def before_snapshot(self) -> List[int]:
        """The last step of a quiesce before the marker's count (a Firecracker seat freezes its processes here); the
        pids it had to kill."""
        return []

    def on_first_request(self) -> None:
        """Called for every request this life holds the link for, before anything of it runs or is refused (a
        Firecracker seat thaws the processes it froze at its last quiesce)."""

    def drop_delivered(self) -> None:
        """Before a snapshot: kill a call that holds delivered secrets and remove every delivered file."""
        if self.delivered_call is not None:
            try:
                os.killpg(self.delivered_call, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            self.log(f"WORKSPACE_DELIVERED_CALL_KILLED pid={self.delivered_call}")
            self.delivered_call = None
        removed = self.delivered.drop()
        if removed:
            self.log(f"WORKSPACE_DELIVERED_DROPPED calls={removed}")

    async def dispatch(
        self, kind: Any, header: Dict[str, Any], reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """The input frames up to ``run``, the request's turn, the request, the answer line, and the output frames
        up to ``done``."""
        left = header.pop(LIMIT_KEY, None)
        until = asyncio.get_running_loop().time() + float(left) if isinstance(left, (int, float)) else None
        try:
            files = await read_frames(reader)
        except (ValueError, asyncio.IncompleteReadError) as exc:
            await _link.answer(writer, {"type": "error", "message": f"bad frames: {exc}"})
            return
        lane = str(header.pop(LANE_KEY, "") or "")
        # A skill's secrets for this call itself: off the header before anything, and for an exec only.
        raw_delivered = header.pop(DELIVERED_KEY, None)
        if not self.admitting:
            return
        # A proven request: refused below or not, the host cleared the wake. Before any wait, since what a
        # request waits for may be a command the last quiesce froze.
        self.on_first_request()
        try:
            delivered = parse_delivered(raw_delivered)
        except DeliveryRefused as exc:
            await _link.answer(writer, {"type": "error", "message": str(exc)})
            return
        if delivered and kind != "exec":
            await _link.answer(writer, {"type": "error", "message": (
                f"a delivered secret is given to one exec only; a {kind} request carries none (a managed "
                "process outlives the call and may be in a snapshot)")})
            return
        async with self._lane(writer, lane, until) as (own, waited_own):
            if own != "held":
                if own == "late" and kind == "exec":
                    answer = _not_started({"waited_own_s": waited_own, "waited_s": 0.0})
                    self._log_command(lane, answer)
                    await _link.answer(writer, answer)
                return
            answered = await self._in_turn(kind, header, files, reader, writer, delivered, until, waited_own)
        if answered is None:
            return
        answer, outputs = answered
        if kind == "exec":
            self._log_command(lane, answer)
        await _link.answer(writer, answer)
        if answer.get("type") == "result":
            await write_frames(writer, outputs)
        if self.disk is not None and kind in ("exec", "write"):
            self.disk.refresh()

    async def _in_turn(
        self, kind: Any, header: Dict[str, Any], files: List[Frame], reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter, delivered: Sequence[Any], until: Optional[float], waited_own: float,
    ) -> Optional[Tuple[Dict[str, Any], List[Tuple[str, bytes, int]]]]:
        """Take the request's turn, hold what it brings and run it; None when its owner went or the seat paused.

        A command waits for the command before it. A file or process request
        waits for the other file and process requests, and for a running
        command only when ``_must_follow`` says so. A process ``read`` gives
        its turn up before it waits for output or for the process's end
        (``let_go``), so only its own lane waits for that. Every wait is
        ``await_turn``'s, the one for ``_setup`` too: a workspace that
        restarted may start its processes again under it for minutes.
        """
        loop = asyncio.get_running_loop()
        command = kind == "exec"
        starts = kind == "process" and header.get("action") == "start"
        follow = False
        waited: Dict[str, float] = {"waited_own_s": waited_own, "waited_s": 0.0}
        held: List[asyncio.Lock] = []

        def set_up() -> None:
            if self._setup in held:
                held.remove(self._setup)
                self._setup.release()

        def let_go() -> None:
            # A read's wait for output, or for its process to end, holds no turn another request waits for.
            while held:
                held.pop().release()

        try:
            while True:
                if command or follow:
                    began = loop.time()
                    turn = await self.await_turn(writer, self._commands, until=until if command else None)
                    waited["waited_s"] = round(waited["waited_s"] + loop.time() - began, 3)
                    if turn != "held":
                        return (_not_started(waited), []) if turn == "late" else None
                    held.append(self._commands)
                if not command:
                    if await self.await_turn(writer, self._requests) != "held":
                        return None
                    held.append(self._requests)
                turn = await self.await_turn(writer, self._setup, until=until if command else None)
                if turn != "held":
                    return (_not_started(waited), []) if turn == "late" else None
                held.append(self._setup)
                access = request_access(header)
                if command or follow or not self._must_follow(kind, header, access):
                    break
                follow = True
                while held:
                    held.pop().release()
            if header.pop(TAKE_KEY, None):
                taken = await self._from_gate(reader, writer)
                if taken is None or not self.admitting:
                    return None
                header.update(taken)
            # Nothing waits between the last look at ``admitting`` and this: a quiesce drops what is held here.
            try:
                if not self.networks.hold(header.pop(UPSTREAMS_KEY, None), header.pop(INTERCEPTS_KEY, None)):
                    print(f"WORKSPACE_REFRESH_NOT_TAKEN held={self.networks.held_id[:8]}", flush=True)
            except NetworkRefused as exc:
                self._access = _no_access()
                return {"type": "error", "message": str(exc)}, []
            self._access.update(access)
            await self.processes.recover()  # a restarted workspace starts its marked processes before any request
            if not starts:
                set_up()  # a start keeps it until its process runs, so with what it brought and nobody else's
            self.running(writer)
            if not self.admitting:
                # A quiesce began meanwhile: it dropped the proxy's credentials and the delivered files; nothing
                # runs now.
                self.log(f"{self.refusal_label}{self.refusal_context()} mode=quiesced kind={kind}")
                try:
                    await _link.answer(writer, {"type": "error", "message": "the workspace is pausing; try again"})
                except (ConnectionError, OSError):
                    pass  # the quiesce closed the link: the owner sees it end
                return None
            self.previews.resume()
            outputs: List[Tuple[str, bytes, int]] = []
            if kind == "exec":
                self._secret_command = bool(delivered)
                try:
                    answer, outputs = await self.exec(header, files, writer, delivered=delivered, until=until)
                finally:
                    self._secret_command = False
                if answer.get("type") == "result" or answer.get("not_started"):
                    answer.update(waited)
            elif kind == "read":
                answer, outputs = await self._off_loop(self.read, header, files)
            elif kind == "write":
                answer, outputs = await self._off_loop(self.write, files)
            elif kind == "process":
                answer = await self.process(header, files, set_up if starts else None, let_go)
            elif kind == "preview":
                answer = await self.preview(header)
            else:
                answer = {"type": "error", "message": f"cannot {kind!r}"}
            if answer.get("type") == "result":
                usage = self.usage()
                if usage is not None:
                    answer["scratch"] = usage
                answer["running"] = self.processes.running_names()
                if self.networks.held_id:
                    answer[HOLD_KEY] = self.networks.held_id
            return answer, outputs
        finally:
            while held:
                held.pop().release()

    async def _from_gate(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> Optional[Dict[str, Any]]:
        """It is this request's turn: have the gate hold what it brought, and take what this side may see of it
        (``TAKE_KEY``); None when the gate or the owner went."""
        try:
            await _link.answer(writer, {"type": TAKE_KEY})
            line = await reader.readline()
            row = json.loads(line) if line else None
        except (ConnectionError, OSError, ValueError) as exc:
            self.log(f"WORKSPACE_GATE_TAKE_FAILED error={type(exc).__name__}")
            return None
        if not isinstance(row, dict):
            return None
        return {key: row[key] for key in (UPSTREAMS_KEY, INTERCEPTS_KEY) if key in row}

    def _log_command(self, lane: str, answer: Mapping[str, Any]) -> None:
        """One line per command for the seat's log: how long it waited for another lane's command (``waited_s``) and
        for its own lane's, and how long it ran."""
        outcome = ("not_started" if answer.get("not_started") else "refused" if answer.get("type") != "result"
                   else "timed_out" if answer.get("timed_out") else "ran")
        tag = hashlib.sha256(lane.encode("utf-8")).hexdigest()[:8] if lane else "none"
        self.log(f"WORKSPACE_COMMAND lane={tag} outcome={outcome} waited_s={float(answer.get('waited_s') or 0):.3f} "
                 f"waited_own_s={float(answer.get('waited_own_s') or 0):.3f} "
                 f"ran_s={float(answer.get('duration_s') or 0):.3f}")

    # --- turns ---

    @contextlib.asynccontextmanager
    async def _lane(
        self, writer: asyncio.StreamWriter, lane: str, until: Optional[float],
    ) -> AsyncIterator[Tuple[str, float]]:
        """This request's turn among its lane's (``await_turn``'s word for it) and the seconds it waited; one with no
        lane waits for none."""
        if not lane:
            yield "held", 0.0
            return
        lock, users = self._lanes.get(lane) or (asyncio.Lock(), 0)
        self._lanes[lane] = (lock, users + 1)
        turn = "gone"
        try:
            began = asyncio.get_running_loop().time()
            turn = await self.await_turn(writer, lock, until=until)
            yield turn, round(asyncio.get_running_loop().time() - began, 3)
        finally:
            if turn == "held":
                lock.release()
            users = self._lanes[lane][1] - 1
            if users:
                self._lanes[lane] = (lock, users)
            else:
                del self._lanes[lane]

    def _must_follow(self, kind: Any, header: Mapping[str, Any], access: Mapping[str, Any]) -> bool:
        """Whether a file or process request waits for the running command.

        It does when it would change what that command runs with (its
        network policy, skill credentials or the person's entries and levels),
        and when it would start or feed a process beside a command that was
        given a secret. Newer values of the same access wait for nothing.
        """
        if not self._commands.locked():
            return False
        if self._secret_command and kind == "process" and header.get("action") in ("start", "write"):
            return True
        return any(self._access.get(part) != value for part, value in access.items())

    async def _off_loop(self, work: Callable[..., Any], *args: Any) -> Any:
        """File work on a thread, so it pauses no other request's output or time limit."""
        running = _on_thread(work, *args)
        self._file_work.add(running)
        running.add_done_callback(self._file_work.discard)
        return await running

    # --- read and write ---

    def read(self, header: Dict[str, Any], files: List[Frame]) -> Tuple[Dict[str, Any], List[Tuple[str, bytes, int]]]:
        """Files under the scratch root by path, as frames; the frames sent with the request are placed first.

        ``lines`` (``{"offset", "limit", "max_bytes"}``, one path only) asks
        for a window of lines instead of the whole file; the answer's
        ``window`` says where it sits in the file.
        """
        paths = [str(p) for p in (header.get("paths") or [])]
        if not paths:
            return {"type": "error", "message": "no paths"}, []
        lines = header.get("lines")
        if lines is not None and len(paths) != 1:
            return {"type": "error", "message": "a line window reads one path"}, []
        try:
            place_files(self.root, files, self.root)
        except (ValueError, OSError) as exc:
            return {"type": "error", "message": str(exc)}, []
        outputs: List[Tuple[str, bytes, int]] = []
        missing: List[str] = []
        left_out: List[str] = []
        total = 0
        answer: Dict[str, Any] = {"type": "result", "exit_code": 0, "stdout": "", "stderr": ""}
        for raw in paths:
            target = safe_scratch_path(raw, self.root)
            if target is None:
                return {"type": "error", "message": f"path {raw!r} is not under {self.root}"}, []
            try:
                if lines is not None:
                    content, answer["window"] = read_line_window(
                        target, self.root, offset=int(lines.get("offset") or 1), limit=int(lines.get("limit") or 1),
                        max_bytes=min(int(lines.get("max_bytes") or TRANSFER_TOTAL_CAP), TRANSFER_TOTAL_CAP),
                    )
                    mode = 0o644
                else:
                    if left_out or total + os.lstat(target).st_size > TRANSFER_TOTAL_CAP:
                        left_out.append(raw)  # past the transfer's total cap: named, not sent
                        continue
                    content, mode = _read_file_under(target, self.root)
            except OSError:
                missing.append(raw)  # absent, a directory, or a link out of scratch
                continue
            total += len(content)
            outputs.append((os.path.relpath(target, self.root), content, mode))
        answer["missing"] = missing
        if left_out:
            answer["over_cap"] = left_out
        return answer, outputs

    def write(self, files: List[Frame]) -> Tuple[Dict[str, Any], List[Tuple[str, bytes, int]]]:
        """The frames written under the scratch root, an existing file keeping its mode; ``changed`` when one moved on."""
        if not files:
            return {"type": "error", "message": "no files"}, []
        if self.disk is not None and self.disk.over():
            return {"type": "error", "message": f"cannot write: {disk_over_message(self.disk.cause())}"}, []
        try:
            written = place_files(self.root, files, self.root, keep_mode=True)
        except FileChanged as exc:
            return {"type": "error", "message": str(exc), "changed": True}, []
        except (ValueError, OSError) as exc:
            return {"type": "error", "message": str(exc)}, []
        return {"type": "result", "exit_code": 0, "stdout": "", "stderr": "", "written": written}, []

    # --- managed processes ---

    async def process(
        self, header: Dict[str, Any], files: List[Frame], started: Optional[Callable[[], None]] = None,
        before_wait: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        """One ``process`` request (``action``: start, list, read, write, stop, status); a refusal is an error with
        its cause. ``started``: ``ProcessTable.start``'s; ``before_wait``: ``ProcessTable.read``'s."""
        try:
            if header.get("action") == "status":
                return await self.status(files)
            return await self.processes.handle(header, files, started, before_wait)
        except (ProcessRefused, ValueError, OSError) as exc:
            return {"type": "error", "message": str(exc)}

    async def status(self, files: List[Frame]) -> Dict[str, Any]:
        """The workspace at a glance: its largest folders and files, its managed processes and its previews.

        The walk runs off the event loop. On a volume with no quota it is
        also the soft check's measure, so the answer's ``scratch`` agrees
        with the folders it lists.
        """
        if files:
            raise ProcessRefused(f"status places no files; this request sent {len(files)}")
        walk = await asyncio.get_running_loop().run_in_executor(None, largest_paths, self.root)
        if self.disk is not None:
            self.disk.used_bytes = walk["used_bytes"]
        self.previews.load()
        return {
            "type": "result", "largest": walk["largest"], "largest_complete": walk["complete"],
            "processes": [e.describe(self.root) for e in self.processes.entries.values()],
            "previews": [self.previews.describe(row) for row in self.previews.entries.values()],
        }

    async def preview(self, header: Dict[str, Any]) -> Dict[str, Any]:
        """One ``preview`` request (``action``: open, close, list); a refusal is an error with its cause."""
        try:
            return await self.previews.handle(header)
        except (PreviewRefused, ValueError, OSError) as exc:
            return {"type": "error", "message": str(exc)}

    # --- exec ---

    async def exec(
        self, header: Dict[str, Any], files: List[Frame], writer: Optional[asyncio.StreamWriter] = None,
        delivered: Sequence[Any] = (), until: Optional[float] = None,
    ) -> Tuple[Dict[str, Any], List[Tuple[str, bytes, int]]]:
        """Run one argv; ``delivered`` (``parse_delivered``'s rows) are given to this call alone and taken back
        when it ends. ``until`` (the loop's clock) is when the calling command's time limit ends: nothing starts
        after it, and what still runs then is stopped."""
        try:
            given = self.delivered.give(delivered) if delivered else Given({}, (), "")
        except DeliveryRefused as exc:
            return {"type": "error", "message": str(exc)}, []
        try:
            return await self._exec(header, files, writer, given, until)
        finally:
            self.delivered_call = None
            self.delivered.take_back(given)

    async def _exec(
        self, header: Dict[str, Any], files: List[Frame], writer: Optional[asyncio.StreamWriter], given: Given,
        until: Optional[float] = None,
    ) -> Tuple[Dict[str, Any], List[Tuple[str, bytes, int]]]:
        cwd = safe_scratch_path(str(header.get("cwd") or self.root), self.root)
        if cwd is None:
            return {"type": "error", "message": f"cwd must be under {self.root}"}, []
        argv = [str(a) for a in (header.get("argv") or [])]
        if not argv:
            return {"type": "error", "message": "empty argv"}, []
        try:
            records_dir(self.root)  # the launcher mounts it
            with folder_under(cwd, self.root, create=True):
                pass
            placed = await self._off_loop(place_files, cwd, files, self.root)
        except (ValueError, OSError) as exc:
            return {"type": "error", "message": str(exc)}, []
        since_ns = time.time_ns() - WRITTEN_CLOCK_SLACK_NS
        timeout = float(header.get("timeout") or 300)
        cap = int(header.get("max_output_bytes") or DEFAULT_OUTPUT_CAP)
        turn = await self.await_turn(writer, self._setup, until=until)
        if turn == "late":
            return _not_started({}), []
        if turn == "gone":
            return {"type": "error", "message": "the workspace is pausing; try again"}, []
        try:
            net = await self.networks.enter(header.get("network"))
        except NetworkRefused as exc:
            return {"type": "error", "message": str(exc)}, []
        finally:
            self._setup.release()
        stops_with_call = False
        if until is not None:
            left = until - asyncio.get_running_loop().time()
            if left <= 0:
                return _not_started({}), []
            if left < timeout:
                timeout, stops_with_call = left, True
        refusals = self.networks.mark()
        streamed = (OutputBatcher(lambda piece: _link.answer(writer, {"type": "output", **piece}))
                    if header.get("stream_output") and writer is not None else None)
        t0 = time.monotonic()
        leftovers_killed = 0
        oom_before = oom_kills()
        started: "asyncio.Future[int]" = asyncio.get_running_loop().create_future()
        watch = asyncio.ensure_future(self.disk.watch(started, self.disk.ceiling())) if self.disk is not None else None

        def on_start(pid: int) -> None:
            protect_server(pid)
            if given.env:
                self.delivered_call = pid  # its own session and group (run_call), which a quiesce kills
                if self.paused:  # a quiesce ran while it spawned, before it could know this call
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
            started.set_result(pid)
            self.on_call_started(pid)

        if self.paused:
            # A quiesce began while this call entered its network: it dropped the delivered files and the proxy's
            # values; nothing runs now (``exec`` takes this call's values back).
            if watch is not None:
                watch.cancel()
            return {"type": "error", "message": "the workspace is pausing; try again"}, []
        try:
            # The network's variables are set last: a delivered secret's variable never changes the proxy or
            # the certificates a call trusts.
            launched, launch_env = launch(
                self.launcher, self.launcher_env, argv, cwd=cwd, netns=net.netns, binds=(*net.binds, *given.binds),
                env=self.env({**(header.get("env") or {}), **given.env, **net.env}))
            ran = await run_call(
                launched, stdin=None, env=launch_env,
                cwd=cwd, timeout=timeout, cap=cap, on_start=on_start,
                on_output=streamed.feed if streamed is not None else None,
            )
        finally:
            if streamed is not None:
                await streamed.close()
            disk_killed = await _settle(watch)
            if self.sweep:
                # Before a delivered secret's file is removed: nothing the call left runs on with its value. Held
                # with the set-up, so a process another request is starting is managed before this looks.
                async with self._setup:
                    leftovers_killed = await kill_leftovers(self.managed_pids())
        duration = round(time.monotonic() - t0, 3)
        refused = self.networks.refused_since(refusals)
        rejected = self.networks.rejected_since(refusals)
        self.log(f"WORKSPACE_EXEC rc={ran.returncode} seconds={duration} timed_out={ran.timed_out}"
                 f" network={'proxy' if net.netns or net.env else 'own'} refused={len(refused)}"
                 f" leftovers_killed={leftovers_killed} delivered={len(given.env)}")
        answer = {
            "type": "result", "exit_code": -1 if ran.timed_out else ran.returncode, "timed_out": ran.timed_out,
            "stdout": ran.stdout.decode("utf-8", errors="replace"), "stderr": ran.stderr.decode("utf-8", errors="replace"),
            "stdout_truncated": ran.totals[0] > cap, "stderr_truncated": ran.totals[1] > cap, "duration_s": duration,
        }
        if ran.timed_out and stops_with_call:
            answer["stopped_at_call_limit"] = True
        if refused:
            answer["network_refused"] = refused
        if rejected:
            answer["credential_rejected"] = rejected
        killed = self._killed_for(ran, oom_before, disk_killed)
        if killed is not None:
            answer["killed"] = killed
            self.log(f"WORKSPACE_EXEC_KILLED for={killed['for']}")
        if header.get("list_written") and not ran.timed_out:
            answer["written"], answer["written_truncated"] = await self._off_loop(
                functools.partial(written_since, since_ns, self.root, skip=placed))
        outputs = (await self._off_loop(collect_outputs, str(header.get("output_dir")), self.root)
                   if header.get("output_dir") else [])
        if getattr(outputs, "truncated", False):
            answer["outputs_truncated"] = True
        return answer, outputs

    def _killed_for(self, ran: Any, oom_before: int, disk_killed: bool) -> Optional[Dict[str, Any]]:
        """Why the workspace killed the call (``for``: ``memory`` or ``disk``) and a ``note`` naming the limit; None when it did not."""
        if disk_killed and self.disk is not None:
            return {"for": "disk", "note": f"killed: {disk_over_message(self.disk.cause())}", **self.disk.cause()}
        if not ran.timed_out and ran.returncode != 0 and oom_kills() > oom_before:
            limit = memory_limit_bytes()
            size = f"its {size_text(limit)}" if limit else "its"
            return {"for": "memory", "note": f"killed: the command ran this workspace out of memory ({size} limit)",
                    "memory_limit_bytes": limit}
        return None


# --- a container's process ---

async def _serve_until_stopped(server: WorkspaceLinkServer) -> None:
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopped.set)
    await server.listen()
    await stopped.wait()
    await server.quiesce()
    server.log("WORKSPACE_QUIESCED sockets_closed")


def main(argv: Optional[List[str]] = None) -> int:
    """Run the link server as a Docker workspace seat's process: the secret and port from the environment.

    The container has no per-call namespace, so the server adopts what its
    calls detach and kills it after each call. On the bridge it listens
    only with a secret (the link's proof); a gated container listens on
    its socket with none, since its gate alone reaches it and holds the secret.
    """
    become_subreaper()
    gated = bool(os.environ.get(GATED_ENV))
    networks: Optional[CallNetworks] = None
    if gated:
        # No network of its own: the link is a socket the gate relays to, and HTTP(S) leaves through the gate's proxy.
        try:
            from motet_sdk.process.egress import EgressForwarder
        except ImportError:
            from _egress_forwarder import EgressForwarder  # type: ignore[no-redef]
        EgressForwarder(os.path.join(NET_DIR, NET_EGRESS_SOCKET), FORWARDER_PORT).start()
        networks = GatedNetwork(json.loads(os.environ.get(NETWORK_ENV) or "{}"))
    server = WorkspaceLinkServer(
        launcher=plain_launcher, env=plain_env, sweep=True,
        port=int(os.environ.get("MOTET_WORKSPACE_LINK_PORT") or _link.SEAT_LINK_PORT),
        scratch_limit_bytes=int(os.environ.get(SCRATCH_LIMIT_ENV) or 0),
        networks=networks, link_socket=os.path.join(NET_DIR, NET_LINK_SOCKET) if gated else "",
    )
    server.secret = "" if gated else (os.environ.get("MOTET_WORKSPACE_LINK_SECRET") or "")
    if not gated and not server.secret:
        print("WORKSPACE_LINK_NO_SECRET the link does not serve on the bridge without its proof", flush=True)
        return 2
    os.makedirs(SCRATCH_ROOT, exist_ok=True)
    asyncio.run(_serve_until_stopped(server))
    return 0


if __name__ == "__main__":
    sys.exit(main())
