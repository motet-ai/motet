"""
Motet - Tenant Valkey seat runtime: one tenant's Valkey in a microVM

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    The guest side of a ``valkey`` seat. The seat runs valkey-server from
    the pinned valkey-bundle (``/opt/valkey``: the server, its search, JSON
    and bloom modules, and the libraries they were built against) as a
    managed process, with its AOF on the tenant's volume at ``/data``.

    Markers: ``VALKEY_GOLDEN_READY`` before the first wake (nothing mounted,
    no Valkey running), ``VALKEY_SERVING`` once the volume is mounted and
    Valkey has loaded its AOF, its search indexes have backfilled (a cold
    start; past ``INDEX_TIMEOUT_S`` it serves anyway, marked
    ``VALKEY_INDEX_BACKFILL_LATE``), and it answers, and ``VALKEY_QUIESCED
    sockets_closed processes=1`` after every client is closed and the AOF
    is on disk. The marker names the process, so the host keeps the seat's
    memory file and the next wake resumes Valkey where it was; a wake from
    the golden (a new tenant, a memory file past its TTL, another class)
    starts Valkey cold on the volume, which reloads the AOF.

    A quiesce syncs the guest's disks whether or not the server still runs:
    what an exited one wrote reaches the volume. A guest whose hibernate
    failed after its quiesce keeps serving, and quiesces again at the
    host's next request (``entry._await_wake``).

    Each wake carries the tenant Valkey's password (``valkey_password``).
    A cold start writes it into the config file; a warm one that names
    another password sets it on the running server.

Dependencies:
    - motet.core.seat.disks: the volume, found by type and label
    - motet.core.seat.entry: markers, the resume and hibernate polls, the
      clock step
    - motet.core.valkey_gateway.resp: the RESP codec (its reply framer is
      motet-resp's, compiled) for the guest's own commands to its Valkey
    - structlog: a start or restart that fails is logged as well as marked

Usage:
    dispatched by motet.core.seat.entry for identity role "valkey"

Notes:
    - ``maxmemory`` is ``MAXMEMORY_SHARE`` of the guest's memory with
      ``noeviction``: an AOF rewrite forks, and the rest is its room (a
      256 MiB guest forks cleanly at 150 MB).
    - Valkey listens on every guest address; the slot's egress rules and
      the tenant fabric leave only the host's gateway able to reach it.
    - A Valkey that exits while the seat serves (an OOM kill, a crash) is
      started again from its AOF: ``VALKEY_EXITED``, then ``VALKEY_RESTARTED``
      or ``VALKEY_FAILED`` and another attempt after each of
      ``RESTART_WAITS_S``, the last wait repeating while the seat runs.
    - The seat holds no lease and reads no vault: its only secret is its
      own password.
"""

from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
from typing import Any, List, Optional

import structlog

from motet.core.seat.disks import mount_volume
from motet.core.seat.entry import _log, _mark

logger = structlog.get_logger(__name__)

VALKEY_HOME = "/opt/valkey"
DATA_ROOT = "/data"
CONFIG_PATH = "/run/valkey/valkey.conf"
PORT = 6379
MAXMEMORY_SHARE = 0.6
MODULES = ("libsearch.so", "libjson.so", "libvalkey_bloom.so")
# How long a cold start may spend loading the AOF before the seat gives up.
LOAD_TIMEOUT_S = 300.0
# How long a cold start waits for its search indexes to finish backfilling before it serves anyway.
INDEX_TIMEOUT_S = 120.0
# The wait after each failed restart of an exited Valkey; the last one repeats.
RESTART_WAITS_S = (1.0, 2.0, 5.0, 10.0, 30.0)


def maxmemory_bytes(mem_total_kib: int) -> int:
    """``MAXMEMORY_SHARE`` of the guest's memory, the rest left for the AOF rewrite's fork."""
    return int(mem_total_kib * 1024 * MAXMEMORY_SHARE)


def _mem_total_kib() -> int:
    with open("/proc/meminfo") as fh:
        for line in fh:
            if line.startswith("MemTotal:"):
                return int(line.split()[1])
    raise RuntimeError("/proc/meminfo has no MemTotal")


def render_config(*, password: str, maxmemory: int, home: str = VALKEY_HOME, data: str = DATA_ROOT) -> str:
    """The tenant Valkey's config: AOF on the volume (everysec, no RDB saves), ``noeviction``, its modules."""
    lines = [
        f"port {PORT}",
        "bind * -::*",
        "protected-mode no",
        f"dir {data}",
        "appendonly yes",
        "appendfsync everysec",
        'save ""',
        f"maxmemory {maxmemory}",
        "maxmemory-policy noeviction",
        "timeout 0",
        "daemonize no",
        # Its log shares the guest console with the seat's markers.
        "loglevel warning",
        f"requirepass {password}",
        *(f"loadmodule {home}/modules/{name}" for name in MODULES),
    ]
    return "\n".join(lines) + "\n"


def command(*args: str, password: str = "", timeout: float = 5.0) -> Any:
    """One command to the local Valkey (after AUTH when ``password``); its decoded reply, an error raised."""
    from motet.core.valkey_gateway.resp import ProtocolError, encode_command, parse_value, reply_parser

    calls: List[List[str]] = ([["AUTH", password]] if password else []) + [list(args)]
    with socket.create_connection(("127.0.0.1", PORT), timeout=timeout) as sock:
        sock.sendall(b"".join(encode_command([a.encode() for a in call]) for call in calls))
        parser = reply_parser()
        replies: List[Any] = []
        while len(replies) < len(calls):
            data = sock.recv(65536)
            if not data:
                raise ConnectionError("the local Valkey closed the connection")
            parser.feed(data)
            replies.extend(parse_value(raw) for raw, _push in parser.replies())
    for reply in replies:
        if isinstance(reply, ProtocolError):
            raise reply
    return replies[-1]


class TenantValkey:
    """The managed valkey-server process: started cold on the volume, kept across warm restores."""

    def __init__(self, *, home: str = VALKEY_HOME) -> None:
        self.home = home
        self.process: Optional[subprocess.Popen] = None
        self.password = ""
        self._watching: Optional[threading.Thread] = None
        # A wake and the watch's restart never start two servers.
        self._starting = threading.RLock()

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def ensure(self, password: str) -> str:
        """Valkey up with ``password``: ``started`` (cold, from the volume), ``rotated`` or ``kept``."""
        if not password:
            raise RuntimeError("the wake names no valkey_password")
        with self._starting:
            return self._ensure(password)

    def _ensure(self, password: str) -> str:
        if self.running():
            if password == self.password:
                return "kept"
            command("CONFIG", "SET", "requirepass", password, password=self.password)
            self.password = password
            return "rotated"
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(render_config(password=password, maxmemory=maxmemory_bytes(_mem_total_kib()), home=self.home))
        env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LD_LIBRARY_PATH": f"{self.home}/lib"}
        self.process = subprocess.Popen([f"{self.home}/bin/valkey-server", CONFIG_PATH], env=env, cwd=DATA_ROOT)
        self.password = password
        self._wait_loaded()
        self._wait_indexed()
        self._watch(self.process)
        return "started"

    def _watch(self, process: subprocess.Popen) -> None:
        """Start Valkey again, cold from its AOF, if it exits while the seat serves (an OOM kill, a crash).

        A restart that fails is tried again after each of ``RESTART_WAITS_S``,
        the last one for as long as the seat runs; every exit and every
        attempt is on the console.
        """

        def _run() -> None:
            watched = process
            rc = watched.wait()
            attempt = 0
            while True:
                with self._starting:
                    if self.process is not watched:
                        # A wake started another server meanwhile; that one has its own watch.
                        return
                    attempt += 1
                    _mark(f"VALKEY_EXITED rc={rc} restarting=yes attempt={attempt}")
                    try:
                        # ``ensure`` watches the server it starts: this thread's work ends with it.
                        self.ensure(self.password)
                        _mark(f"VALKEY_RESTARTED port={PORT} attempt={attempt}")
                        return
                    except Exception as exc:  # noqa: BLE001 - the console is all a dead tenant Valkey has
                        logger.error("tenant_valkey_restart_failed", attempt=attempt, error=str(exc),
                                     error_type=type(exc).__name__)
                        _mark(f"VALKEY_FAILED attempt={attempt} error={type(exc).__name__}: {exc}")
                    started = self.process
                    if started is not None and started is not watched and started.poll() is None:
                        # Up but past a limit (a long AOF load): the server to watch, not one to start over.
                        self._watch(started)
                        return
                    if started is not None and started is not watched:
                        watched, rc = started, started.returncode
                time.sleep(RESTART_WAITS_S[min(attempt, len(RESTART_WAITS_S)) - 1])

        self._watching = threading.Thread(target=_run, daemon=True, name="valkey-watch")
        self._watching.start()

    def _wait_loaded(self) -> None:
        """Until Valkey answers with its AOF loaded; raises when it exits or the load outlasts ``LOAD_TIMEOUT_S``."""
        deadline = time.monotonic() + LOAD_TIMEOUT_S
        while True:
            if not self.running():
                raise RuntimeError(f"valkey-server exited with {self.process.returncode if self.process else '?'}")
            try:
                info = command("INFO", "persistence", password=self.password, timeout=1.0)
                if b"\nloading:0" in b"\n" + bytes(info):
                    return
            except (OSError, ValueError):
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(f"valkey-server did not load its AOF in {LOAD_TIMEOUT_S:.0f}s")
            time.sleep(0.05)

    def _wait_indexed(self) -> None:
        """Until every search index has backfilled the keys the AOF loaded (a search before then misses rows).

        Past ``INDEX_TIMEOUT_S`` the seat serves anyway and says so on its console.
        """
        deadline = time.monotonic() + INDEX_TIMEOUT_S
        while True:
            try:
                pending = [name for name in (command("FT._LIST", password=self.password) or [])
                           if _backfilling(command("FT.INFO", _text(name), password=self.password))]
            except (OSError, ValueError) as exc:
                _log(f"VALKEY_INDEX_CHECK_FAILED error={type(exc).__name__}: {exc}")
                return
            if not pending:
                return
            if time.monotonic() > deadline:
                _mark(f"VALKEY_INDEX_BACKFILL_LATE indexes={','.join(_text(n) for n in pending)}")
                return
            time.sleep(0.1)

    def quiesce(self) -> str:
        """Close every client and put the AOF on disk before the host snapshots the guest; the marker's suffix."""
        if not self.running():
            # What an exited server wrote is still in the page cache, and the host keeps only the volume.
            os.sync()
            return "processes=0"
        for kind in ("normal", "pubsub"):
            try:
                command("CLIENT", "KILL", "TYPE", kind, "SKIPME", "yes", password=self.password)
            except (OSError, ValueError) as exc:
                _log(f"VALKEY_QUIESCE_CLIENTS_FAILED type={kind} error={type(exc).__name__}: {exc}")
        # Every acknowledged write is in the page cache already (Valkey writes
        # its AOF buffer before it replies); sync puts it on the volume.
        os.sync()
        return "processes=1"


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)


def _backfilling(info: Any) -> bool:
    """Whether an ``FT.INFO`` reply says the index is still backfilling (``backfill_in_progress`` 1, or a state not ready)."""
    fields = {_text(k): v for k, v in zip(info[::2], info[1::2])} if isinstance(info, list) else {}
    if "backfill_in_progress" in fields:
        return _text(fields["backfill_in_progress"]) not in ("0", "")
    state = _text(fields.get("state", "ready")).lower()
    return state not in ("ready", "")


def _preload_valkey() -> None:
    import motet.core.valkey_gateway.resp  # noqa: F401  (the guest's own commands, in the golden already)

    present = os.path.isfile(f"{VALKEY_HOME}/bin/valkey-server")
    _log(f"PRELOADED role=valkey server={'present' if present else 'missing'}")


def _run_valkey(ident: dict) -> int:
    """The tenant Valkey's cycle: golden marker; each life mounts the volume, ensures Valkey, serves, quiesces."""
    import asyncio

    from motet.core.seat.entry import (
        RESUME_URL, _apply_lifecycle_stamps, _apply_wall_clock, _arm_hibernate, _await_wake, _poll_json,
        _quiesce_summary, drop_page_cache_for_snapshot,
    )
    from motet.core.seat.roles import VALKEY

    server = TenantValkey()
    waiting = f"{VALKEY.quiesce_marker.split()[0]} waiting_for_resume"
    _mark(f"{VALKEY.golden_marker} waiting_for_resume", snapshot=True)
    resume = _poll_json(RESUME_URL, label=waiting)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    first = True
    while True:
        # A warm Valkey ran on from the snapshot's clock until this step: a
        # key due meanwhile expires late, never early.
        _apply_wall_clock(resume, source="resume")
        _apply_lifecycle_stamps(resume)
        disk = mount_volume(DATA_ROOT, from_golden=first and not os.path.ismount(DATA_ROOT))
        first = False
        if disk.startswith("failed") or disk == "absent":
            _mark(f"VALKEY_FAILED volume={disk}")
            return 1
        t0 = time.monotonic()
        try:
            state = server.ensure(str(resume.get("valkey_password") or ""))
        except Exception as exc:  # noqa: BLE001 - the host times the seat out; the console says why
            logger.error("tenant_valkey_start_failed", error=str(exc), error_type=type(exc).__name__)
            _mark(f"VALKEY_FAILED error={type(exc).__name__}: {exc}")
            return 1
        _log(f"SEAT_SET seat_id={resume.get('seat_id') or ident.get('seat_id')} role=valkey "
             f"tenant_id={resume.get('tenant_id') or ''}")
        _mark(f"{VALKEY.serving_marker} port={PORT} volume={disk} valkey={state} ready_s={time.monotonic() - t0:.2f}")
        hibernate = asyncio.Event()
        request = _arm_hibernate(hibernate, loop, sync_first=VALKEY.has_volume)
        loop.run_until_complete(hibernate.wait())

        def _quiesce() -> None:
            suffix = server.quiesce()
            drop_page_cache_for_snapshot()
            _mark(" ".join(part for part in (VALKEY.quiesce_marker, suffix, _quiesce_summary()) if part), snapshot=True)

        _quiesce()
        # Valkey runs on after a hibernate that failed: the host's next request closes its clients and syncs again.
        resume = _await_wake(waiting, answered=request, quiesce_again=_quiesce)
        _log("RESUME_SEEN source=http role=valkey")


__all__ = ["DATA_ROOT", "MAXMEMORY_SHARE", "TenantValkey", "VALKEY_HOME", "command", "maxmemory_bytes", "render_config"]
