"""
Motet - Tenant Valkey seat runtime tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    The guest side of a ``valkey`` seat: its config (AOF on the volume,
    ``noeviction`` at a share of the guest's memory, its modules, its
    password), its own commands to the local Valkey (AUTH first, errors
    raised), a wake that keeps, rotates or refuses a password, and a
    quiesce that closes every client, syncs and names the process so the
    host keeps the memory file, a second quiesce for a guest whose
    hibernate failed, and a cold start that serves once its
    search indexes have backfilled (or, past its wait, anyway and marked).

Dependencies:
    - motet.core.seat.valkey: render_config, maxmemory_bytes, command,
      TenantValkey
    - a loopback RESP server on a thread (``_FakeValkey``) for ``command``

Usage:
    pytest tests/unit/seat/test_seat_valkey.py -q

Notes:
    - No valkey-server runs: ``TenantValkey`` gets a stand-in process and
      a recorded ``command``.
"""

from __future__ import annotations

import socket
import threading
from types import SimpleNamespace
from typing import Any, List

import pytest

from motet.core.seat import entry
from motet.core.seat import valkey as seat_valkey
from motet.core.seat.roles import VALKEY
from motet.core.valkey_gateway.resp import ProtocolError, command_parser


def test_the_config_keeps_the_aof_on_the_volume_and_leaves_the_fork_its_room() -> None:
    text = seat_valkey.render_config(password="s3cret", maxmemory=seat_valkey.maxmemory_bytes(262144))
    lines = text.splitlines()
    assert "dir /data" in lines and "appendonly yes" in lines and 'save ""' in lines
    assert "maxmemory-policy noeviction" in lines and "requirepass s3cret" in lines
    assert "maxmemory 161061273" in lines  # 60% of a 256 MiB guest
    assert [line for line in lines if line.startswith("loadmodule")] == [
        f"loadmodule /opt/valkey/modules/{name}" for name in ("libsearch.so", "libjson.so", "libvalkey_bloom.so")
    ]


class _FakeValkey:
    """A loopback server that answers each command with a canned reply and records what it got."""

    def __init__(self, replies: dict) -> None:
        self.replies = replies
        self.got: List[List[bytes]] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        conn, _ = self.sock.accept()
        parser = command_parser()
        with conn:
            while True:
                data = conn.recv(65536)
                if not data:
                    return
                parser.feed(data)
                for cmd in parser.commands():
                    self.got.append(cmd)
                    conn.sendall(self.replies.get(cmd[0].upper(), b"+OK\r\n"))


def test_a_command_authenticates_first_and_raises_the_servers_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeValkey({b"INFO": b"$11\r\nloading:0\r\n\r\n"})
    monkeypatch.setattr(seat_valkey, "PORT", fake.port)
    assert seat_valkey.command("INFO", "persistence", password="pw") == b"loading:0\r\n"
    assert fake.got == [[b"AUTH", b"pw"], [b"INFO", b"persistence"]]

    refusing = _FakeValkey({b"AUTH": b"-WRONGPASS invalid username-password pair\r\n"})
    monkeypatch.setattr(seat_valkey, "PORT", refusing.port)
    with pytest.raises(ProtocolError, match="WRONGPASS"):
        seat_valkey.command("PING", password="bad")


def _running_server(monkeypatch: pytest.MonkeyPatch, password: str) -> Any:
    sent: List[tuple] = []
    monkeypatch.setattr(seat_valkey, "command", lambda *args, password="", timeout=5.0: sent.append((args, password)))
    server = seat_valkey.TenantValkey()
    server.process = SimpleNamespace(poll=lambda: None, returncode=None)
    server.password = password
    return server, sent


def test_a_warm_wake_keeps_or_rotates_the_password_and_one_without_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    server, sent = _running_server(monkeypatch, "old")
    assert server.ensure("old") == "kept" and sent == []
    assert server.ensure("new") == "rotated" and server.password == "new"
    # The rotation authenticates with the password the server still has.
    assert sent == [(("CONFIG", "SET", "requirepass", "new"), "old")]
    with pytest.raises(RuntimeError, match="valkey_password"):
        server.ensure("")


def test_quiesce_closes_every_client_syncs_and_names_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    server, sent = _running_server(monkeypatch, "pw")
    synced: List[bool] = []
    monkeypatch.setattr(seat_valkey.os, "sync", lambda: synced.append(True))
    assert server.quiesce() == "processes=1"
    assert [args for args, _pw in sent] == [
        ("CLIENT", "KILL", "TYPE", "normal", "SKIPME", "yes"), ("CLIENT", "KILL", "TYPE", "pubsub", "SKIPME", "yes"),
    ]
    assert synced == [True]
    # No Valkey running: nothing for the host to keep in memory, and what an exited server wrote is still synced.
    assert seat_valkey.TenantValkey().quiesce() == "processes=0"
    assert synced == [True, True]


def test_a_valkey_left_serving_by_a_failed_hibernate_quiesces_again_at_the_next_request(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The host quiesced it, could not write its memory file and gave it back to its gateway: it takes writes again,
    so the next request closes its clients and syncs as the first did, before its marker."""
    events: List[str] = []

    class _Done(Exception):
        pass

    def _await_wake(label: str, *, answered: Any, quiesce_again: Any = None) -> dict:
        assert answered == {"unix_time": 1.0}
        events.append("waiting")
        quiesce_again()
        raise _Done()

    monkeypatch.setattr(entry, "_poll_json", lambda url, *, label: {"valkey_password": "pw", "seat_id": "s"})
    monkeypatch.setattr(entry, "_await_wake", _await_wake)
    monkeypatch.setattr(entry, "_arm_hibernate",
                        lambda event, loop, *, sync_first: loop.call_soon(event.set) and {"unix_time": 1.0})
    monkeypatch.setattr(entry, "_quiesce_summary", lambda: "")
    monkeypatch.setattr(entry, "_apply_wall_clock", lambda payload, *, source: None)
    monkeypatch.setattr(entry, "_apply_lifecycle_stamps", lambda payload: None)
    monkeypatch.setattr(entry, "drop_page_cache_for_snapshot", lambda: None)
    monkeypatch.setattr(seat_valkey, "mount_volume", lambda path, *, from_golden: "mounted")
    monkeypatch.setattr(seat_valkey, "_log", lambda line: None)
    monkeypatch.setattr(seat_valkey, "_mark", lambda line, **_: events.append(line.split()[0]))
    monkeypatch.setattr(seat_valkey.TenantValkey, "ensure", lambda self, password: "kept")
    monkeypatch.setattr(seat_valkey.TenantValkey, "quiesce", lambda self: events.append("quiesce") or "processes=1")

    with pytest.raises(_Done):
        seat_valkey._run_valkey({"seat_id": "s"})

    quiesced = VALKEY.quiesce_marker.split()[0]
    assert events[2:] == ["quiesce", quiesced, "waiting", "quiesce", quiesced]


def test_a_cold_start_serves_once_its_search_indexes_have_backfilled(monkeypatch: pytest.MonkeyPatch) -> None:
    infos = {"idx_a": [[b"index_name", b"idx_a", b"backfill_in_progress", b"1"],
                       [b"index_name", b"idx_a", b"backfill_in_progress", b"0"]],
             "idx_b": [[b"index_name", b"idx_b", b"state", b"ready"]]}

    def _command(*args: str, password: str = "", timeout: float = 5.0) -> Any:
        if args == ("FT._LIST",):
            return [b"idx_a", b"idx_b"]
        queue = infos[args[1]]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(seat_valkey, "command", _command)
    monkeypatch.setattr(seat_valkey.time, "sleep", lambda s: None)
    marks: List[str] = []
    monkeypatch.setattr(seat_valkey, "_mark", marks.append)
    server = seat_valkey.TenantValkey()
    server._wait_indexed()
    assert infos["idx_a"] == [[b"index_name", b"idx_a", b"backfill_in_progress", b"0"]] and marks == []
    # One that never finishes: the seat serves anyway, and says so.
    infos["idx_a"] = [[b"backfill_in_progress", b"1"]]
    monkeypatch.setattr(seat_valkey, "INDEX_TIMEOUT_S", -1.0)
    server._wait_indexed()
    assert marks == ["VALKEY_INDEX_BACKFILL_LATE indexes=idx_a"]
    assert not seat_valkey._backfilling([b"num_docs", b"3"])


class _Exits:
    """A stand-in server process: ``wait`` returns its code once ``exit`` is called."""

    def __init__(self) -> None:
        self.returncode: Any = None
        self._gone = threading.Event()

    def exit(self, code: int) -> None:
        self.returncode = code
        self._gone.set()

    def wait(self) -> int:
        self._gone.wait(5)
        return self.returncode

    def poll(self) -> Any:
        return self.returncode


def test_a_valkey_that_exits_is_started_again_until_a_start_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """An exit while the seat serves is restarted; a restart that fails is tried again, each one on the console."""
    marks: List[str] = []
    monkeypatch.setattr(seat_valkey, "_mark", lambda text, **_kw: marks.append(text))
    monkeypatch.setattr(seat_valkey, "RESTART_WAITS_S", (0.0,))
    server = seat_valkey.TenantValkey()
    first, second, third = _Exits(), _Exits(), _Exits()
    server.process, server.password = first, "pw"
    starts: List[str] = []

    def _ensure(password: str) -> str:
        starts.append(password)
        if len(starts) == 1:
            # The first restart's server dies while it loads (the guest is still short of memory).
            server.process = second
            second.exit(137)
            raise RuntimeError("valkey-server exited with 137")
        server.process = third
        return "started"

    monkeypatch.setattr(server, "_ensure", _ensure)
    server._watch(first)
    first.exit(-9)
    server._watching.join(5)
    assert not server._watching.is_alive() and starts == ["pw", "pw"] and server.process is third
    assert marks == ["VALKEY_EXITED rc=-9 restarting=yes attempt=1", "VALKEY_FAILED attempt=1 error=RuntimeError: valkey-server exited with 137",
                     "VALKEY_EXITED rc=137 restarting=yes attempt=2", "VALKEY_RESTARTED port=6379 attempt=2"]


def test_the_watch_leaves_a_server_a_wake_started_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    marks: List[str] = []
    monkeypatch.setattr(seat_valkey, "_mark", lambda text, **_kw: marks.append(text))
    server = seat_valkey.TenantValkey()
    old, new = _Exits(), _Exits()
    server.process, server.password = old, "pw"
    server._watch(old)
    server.process = new
    old.exit(0)
    server._watching.join(5)
    assert not server._watching.is_alive() and marks == [] and server.process is new
