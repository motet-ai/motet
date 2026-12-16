"""
Motet - Tests for the record of blocking Valkey calls on a worker's loop

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-18

Description:
    ``motet.core.workers.loop_blocking`` times the waits a blocking Valkey
    connection makes on the worker's loop thread and totals them by the
    line of Motet's own code that made the call. These tests hold: which
    frame is the caller, that only the loop thread's waits count, that a
    wait inside another is counted once, what a flush logs and that it
    clears the totals, that nothing of a command but its name is kept,
    and that the switch is off unless the setting is on.

Dependencies:
    - pytest
    - motet.core.workers.loop_blocking, loop_watchdog

Usage:
    pytest tests/unit/core/workers/test_loop_blocking.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.workers import loop_blocking as lb

LIBRARY = ("/venv/lib/python3.14/site-packages/redis/connection.py", 600, "read_response")
ROUTER = ("/app/motet/core/distributed/plane_router.py", 480, "_call")
REGISTRY = ("/app/motet/core/bundles/bundle_registry.py", 1067, "shared_seen")
TENANT = ("/app/motet/core/distributed/seats/tenant.py", 2431, "_ensure_shared_bundles")
ROSTER = ("/app/motet/core/distributed/tenant_roster.py", 230, "_write_rosters")


@pytest.fixture(autouse=True)
def _clean() -> Any:
    lb.flush()
    yield
    lb.flush()


def test_the_caller_is_the_innermost_line_of_motets_own_code_and_the_line_that_called_it() -> None:
    assert lb.app_site([LIBRARY, ROUTER, REGISTRY, TENANT]) == (
        "bundle_registry.py:1067 in shared_seen", "tenant.py:2431 in _ensure_shared_bundles")
    # A library, a file that only passes the call along, and a test are nobody's.
    assert lb.app_site([LIBRARY, ROUTER]) == ("", "")
    assert not lb.is_app_file("/app/tests/unit/test_x.py") and not lb.is_app_file(LIBRARY[0])
    assert not lb.is_app_file("/venv/site-packages/motet/vendored.py")
    assert lb.is_app_file(TENANT[0]) and not lb.is_app_file(ROUTER[0])
    assert lb.app_site([("C:\\\\app\\\\motet\\\\core\\\\x.py", 3, "f")]) == ("x.py:3 in f", "")


def test_waits_are_totalled_by_call_site_and_a_flush_logs_the_largest_first_and_clears(
        monkeypatch: pytest.MonkeyPatch) -> None:
    logged: List[Dict[str, Any]] = []
    monkeypatch.setattr(lb.logger, "info", lambda event, **fields: logged.append({"event": event, **fields}))
    for seconds in (0.40, 0.42, 0.38):
        lb.record("reply", seconds, command="GET", target="valkey-acme:6379", frames=[LIBRARY, ROUTER, REGISTRY, TENANT])
    lb.record("connect", 0.05, target="valkey-acme:6379", frames=[LIBRARY, ROUTER, REGISTRY, TENANT])
    lb.record("reply", 0.002, command="HSET", target="platform:6379", frames=[LIBRARY, ROSTER])
    held = lb.snapshot()
    site = "bundle_registry.py:1067 in shared_seen"
    assert held[site] == {"via": "tenant.py:2431 in _ensure_shared_bundles", "calls": 4, "total_ms": 1250.0,
                          "max_ms": 420.0, "commands": ["GET", "CONNECT"], "targets": ["valkey-acme:6379"]}
    assert lb.flush() == 2
    assert [line["site"] for line in logged] == [site, "tenant_roster.py:230 in _write_rosters"]
    assert logged[0]["event"] == "loop_blocking_valkey" and logged[0]["calls"] == 4 and logged[0]["total_ms"] == 1250.0
    assert lb.snapshot() == {} and lb.flush() == 0
    # A wait with no frame of Motet's own is still counted, under a name that says so.
    lb.record("reply", 0.01, command="PING", frames=[LIBRARY])
    assert list(lb.snapshot()) == ["(no Motet frame)"]


def test_a_flush_is_due_only_after_totals_have_been_held_a_while(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lb.logger, "info", lambda *a, **k: None)
    assert lb.flush_if_due() == 0  # nothing held
    lb.record("reply", 0.01, command="GET", frames=[LIBRARY, TENANT])
    assert lb.flush_if_due() == 0 and lb.snapshot()  # held, not yet for long enough
    monkeypatch.setattr(lb, "FLUSH_SECONDS", 0.0)
    assert lb.flush_if_due() == 1 and lb.snapshot() == {}


class _Connection:
    """A blocking connection as redis-py's looks to the timer: connect, send a command, wait for the reply."""

    host, port = "valkey-acme", 6379

    def __init__(self) -> None:
        self.sent: List[Any] = []

    def connect(self) -> str:
        self.send_command("AUTH", "user", "a-password")
        self.read_response()  # the handshake's own reply: inside the connect
        return "connected"

    def send_command(self, *args: Any, **kwargs: Any) -> None:
        self.sent.append(args)

    def read_response(self, *args: Any, **kwargs: Any) -> str:
        return "reply"


def test_only_the_loop_threads_waits_are_timed_and_a_wait_inside_another_counts_once(
        monkeypatch: pytest.MonkeyPatch) -> None:
    class Timed(_Connection):
        pass

    assert lb.install(Timed) is True and lb.install(Timed) is False  # a second install changes nothing
    on_loop = SimpleNamespace(value=False)
    monkeypatch.setattr(lb, "_on_loop", lambda: on_loop.value)
    connection = Timed()
    # Off the loop (a thread of its own): the call runs as it did and nothing is recorded.
    assert connection.connect() == "connected" and connection.read_response() == "reply"
    assert lb.snapshot() == {}
    on_loop.value = True
    assert connection.connect() == "connected"
    connection.send_command("GET", "acme:bundle_registry:shared_seen")
    assert connection.read_response() == "reply"
    [entry] = lb.snapshot().values()
    # One connect (its handshake reply is inside it) and one reply; the command's name, the instance, no key.
    assert (entry["calls"], entry["commands"], entry["targets"]) == (2, ["CONNECT", "GET"], ["valkey-acme:6379"])
    assert "shared_seen" not in str(lb.snapshot()) and "a-password" not in str(lb.snapshot())
    # What the connection sent is untouched.
    assert connection.sent[-1] == ("GET", "acme:bundle_registry:shared_seen")


def test_a_pipelines_replies_are_named_as_a_pipelines(monkeypatch: pytest.MonkeyPatch) -> None:
    class Piped(_Connection):
        def send_command(self, *args: Any, **kwargs: Any) -> None:
            self.send_packed_command(args)  # one command: packed and sent, as redis-py does

        def send_packed_command(self, command: Any, check_health: bool = True) -> None:
            self.sent.append(command)

    lb.install(Piped)
    monkeypatch.setattr(lb, "_on_loop", lambda: True)
    connection = Piped()
    connection.send_command("GET", "k")
    connection.read_response()
    connection.send_packed_command([b"MULTI", b"SET", b"EXEC"])  # a pipeline packs its commands and sends them once
    connection.read_response()
    [entry] = lb.snapshot().values()
    assert entry["commands"] == ["GET", "PIPELINE"]


def test_a_wait_that_raises_is_still_counted_and_the_error_is_the_callers(monkeypatch: pytest.MonkeyPatch) -> None:
    class Failing(_Connection):
        def read_response(self, *args: Any, **kwargs: Any) -> str:
            raise TimeoutError("no reply")

    lb.install(Failing)
    monkeypatch.setattr(lb, "_on_loop", lambda: True)
    connection = Failing()
    with pytest.raises(TimeoutError):
        connection.read_response()
    assert sum(entry["calls"] for entry in lb.snapshot().values()) == 1
    # The timer is not left thinking it is inside a wait.
    with pytest.raises(TimeoutError):
        connection.read_response()
    assert sum(entry["calls"] for entry in lb.snapshot().values()) == 2


def test_the_record_is_off_unless_the_setting_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    installs: List[int] = []
    monkeypatch.setattr(lb, "install", lambda: installs.append(1) or True)
    monkeypatch.setattr("motet.core.config.get_config", lambda: SimpleNamespace(loop_blocking_trace=False))
    assert lb.install_if_enabled() is False and installs == []
    monkeypatch.setattr("motet.core.config.get_config", lambda: SimpleNamespace(loop_blocking_trace=True))
    assert lb.install_if_enabled() is True and installs == [1]
    from motet.core.config import Config

    assert Config.model_fields["loop_blocking_trace"].default is False
