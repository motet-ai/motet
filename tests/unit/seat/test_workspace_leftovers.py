"""
Motet - Workspace leftover sweep tests: what a call leaves behind dies with it on a Docker workspace seat

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    The Docker workspace seat's leftover sweep
    (``motet.core.seat.workspace_server``): ``leftovers`` walks a process
    table from the server's pid, leaving out the managed set and what runs
    below it; an exec sweeps only on a server made with ``sweep=True`` and
    passes it ``managed_pids``. On Linux the real sweep runs in a child
    Python process made the subreaper, as the container's server is, on the
    cases a call can leave behind: ``sleep 300 &`` (holding the call's
    output), a redirected ``nohup``, a ``setsid`` process, a double fork,
    and a redirected ``python3 -m http.server`` (the next call gets
    "connection refused"). A server without the sweep keeps them, so the
    checks are not vacuous.

Dependencies:
    - motet.core.seat.workspace_server: leftovers, kill_leftovers,
      become_subreaper, WorkspaceLinkServer.exec
    - a child ``sys.executable`` for the Linux cases, so the subreaper flag
      and the kills stay out of the pytest process

Usage:
    pytest tests/unit/seat/test_workspace_leftovers.py -q
    # the Linux cases run in the test-runner container:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \
        pytest tests/unit/seat/test_workspace_leftovers.py -q

Notes:
    - The process-table tests write a fake ``/proc`` (``<pid>/stat``) and
      run anywhere; the sweep cases skip off Linux.
    - Each Linux case marks its processes with a unique ``sleep`` length
      and looks for that marker in ``/proc/*/cmdline`` after the call.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet.core.seat import workspace_server as ws

LINUX = sys.platform.startswith("linux") and os.path.isdir("/proc/self")


def _fake_proc(root: Path, rows: Dict[int, tuple]) -> str:
    for pid, (comm, state, ppid) in rows.items():
        (root / str(pid)).mkdir()
        (root / str(pid) / "stat").write_text(f"{pid} ({comm}) {state} {ppid} {pid} {pid} 0 -1\n")
    (root / "self").mkdir()  # not a pid: skipped
    return str(root)


def test_leftovers_are_every_process_below_the_server_but_the_managed_set(tmp_path: Path) -> None:
    proc = _fake_proc(tmp_path, {
        1: ("docker-init", "S", 0),
        10: ("python3", "S", 1),          # the server
        11: ("bash", "S", 10),
        12: ("sleep", "Z", 10),           # a zombie is still listed, to be reaped
        13: ("node) S 99 (x", "S", 11),   # a name with ")" and spaces
        14: ("server", "S", 10),          # managed
        15: ("worker", "S", 14),          # below a managed process
        20: ("other", "S", 1),            # not below the server
    })
    assert ws.leftovers(10, frozenset({14}), proc=proc) == {11: "S", 12: "Z", 13: "S"}
    assert ws.leftovers(10, proc=proc) == {11: "S", 12: "Z", 13: "S", 14: "S", 15: "S"}
    assert ws.leftovers(20, proc=proc) == {}


def _server(sweep: bool, root: Path) -> ws.WorkspaceLinkServer:
    return ws.WorkspaceLinkServer(launcher=ws.plain_launcher, env=ws.plain_env, log=lambda _m: None,
                                  root=str(root), port=0, sweep=sweep)


@pytest.mark.parametrize("sweep", [True, False])
def test_an_exec_sweeps_only_when_the_server_sweeps(sweep: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    swept: List[Any] = []

    async def fake_kill(keep: Any = frozenset()) -> int:
        swept.append(keep)
        return 0

    monkeypatch.setattr(ws, "kill_leftovers", fake_kill)
    server = _server(sweep, tmp_path)
    answer, _ = asyncio.run(server.exec({"argv": ["true"], "cwd": str(tmp_path)}, []))
    assert answer["type"] == "result" and answer["exit_code"] == 0
    assert swept == ([frozenset()] if sweep else [])


# --- the real sweep, on Linux ---

_HARNESS = textwrap.dedent('''
    import asyncio, json, os, sys
    from motet.core.seat import workspace_server as ws

    root, sweep, commands, marker = sys.argv[1], sys.argv[2] == "1", json.loads(sys.argv[3]), sys.argv[4]
    ws.become_subreaper()
    server = ws.WorkspaceLinkServer(launcher=ws.plain_launcher, env=ws.plain_env, log=lambda _m: None,
                                    root=root, port=0, sweep=sweep)

    def alive(marker):
        found = []
        for name in os.listdir("/proc"):
            if not name.isdigit() or int(name) == os.getpid():  # this harness's argv names the marker too
                continue
            try:
                with open(f"/proc/{name}/cmdline", "rb") as handle:
                    line = handle.read().replace(b"\\0", b" ").decode()
                with open(f"/proc/{name}/stat") as handle:
                    state = handle.read().rpartition(")")[2].split()[0]
            except (OSError, ValueError):
                continue
            if marker in line and state not in ("Z", "X"):
                found.append(int(name))
        return found

    async def main():
        answers = []
        for command in commands:
            answer, _ = await server.exec({"argv": ["bash", "-c", command], "cwd": root, "timeout": 30}, [])
            answers.append(answer)
        report = {"answers": answers, "alive": alive(marker), "below": sorted(ws.leftovers(os.getpid()))}
        for pid in report["alive"]:
            os.kill(pid, 9)  # a server without the sweep: clean up after the check
        print(json.dumps(report))

    asyncio.run(main())
''')


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run(tmp_path: Path, commands: List[str], marker: str, *, sweep: bool = True) -> Dict[str, Any]:
    """Each command as one exec on a fresh server in a child process; the answers and what still runs."""
    out = subprocess.run(
        [sys.executable, "-c", _HARNESS, str(tmp_path), "1" if sweep else "0", json.dumps(commands), marker],
        capture_output=True, text=True, timeout=90, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


LEFT_BEHIND = {
    "background_holding_output": ("sleep 3101 &", "sleep 3101"),
    "redirected_nohup": ("nohup sleep 3102 > /dev/null 2>&1 &", "sleep 3102"),
    "setsid": ("setsid sleep 3103 > /dev/null 2>&1 < /dev/null &", "sleep 3103"),
    "double_fork": ("( setsid sh -c 'sleep 3104 &' > /dev/null 2>&1 < /dev/null & )", "sleep 3104"),
}


@pytest.mark.skipif(not LINUX, reason="the sweep reads /proc and sets a Linux subreaper")
@pytest.mark.parametrize("case", sorted(LEFT_BEHIND))
def test_what_a_call_leaves_behind_dies_with_it(case: str, tmp_path: Path) -> None:
    command, marker = LEFT_BEHIND[case]
    report = _run(tmp_path, [command], marker)
    assert report["answers"][0]["exit_code"] == 0
    assert report["alive"] == [] and report["below"] == []


@pytest.mark.skipif(not LINUX, reason="the sweep reads /proc and sets a Linux subreaper")
def test_without_the_sweep_a_detached_process_survives_the_call(tmp_path: Path) -> None:
    report = _run(tmp_path, [LEFT_BEHIND["setsid"][0]], LEFT_BEHIND["setsid"][1], sweep=False)
    assert len(report["alive"]) == 1


CONNECT = "import socket; socket.create_connection(('127.0.0.1', {port}), 1).close()"
# A redirected server, waited on until it listens, so the call ends with it serving.
SERVE = ("python3 -m http.server {port} --bind 127.0.0.1 > serve.log 2>&1 & "
         "for _ in $(seq 100); do python3 -c \"{connect}\" 2>/dev/null && exit 0; sleep 0.1; done; exit 1")
# The next call: does anything answer on the port?
PROBE = "python3 -c \"{connect}\" 2>/dev/null && echo connected || echo refused"


@pytest.mark.skipif(not LINUX, reason="the sweep reads /proc and sets a Linux subreaper")
@pytest.mark.parametrize("sweep, reached", [(True, "refused"), (False, "connected")])
def test_a_server_a_call_started_is_gone_for_the_next_call(sweep: bool, reached: str, tmp_path: Path) -> None:
    port = _free_port()
    connect = CONNECT.format(port=port)
    report = _run(tmp_path, [SERVE.format(port=port, connect=connect), PROBE.format(connect=connect)],
                  f"http.server {port}", sweep=sweep)
    assert report["answers"][0]["exit_code"] == 0  # it was listening when the call ended
    assert report["answers"][1]["stdout"].strip() == reached
