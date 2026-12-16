"""
Motet - Workspace managed process tests: the link server's process request

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    The workspace link server's ``process`` request
    (``motet.core.seat.workspace_server``: ``ProcessTable``) with the plain
    launcher a Docker container uses. Covered: a process started in one
    request is listed, read and stopped by later ones, over the real link
    too; ``python -i`` started with stdin answers a ``write`` in the next
    ``read``, and a read with no offset gives what came since the last one;
    a start waits for its port or text, answers the output when it was not
    ready, places its frames under its cwd and refuses a bad name, a name
    that runs, a ninth process and a cwd outside ``/scratch``; ended records
    past the cap go with their rings; a server started again on the same
    volume reads the records back and names a process the release ended
    ``lost``, and starts a process marked ``restart: on_wake`` again before
    its next request (a call included); the quiesce marker names the
    running managed processes (``processes=N``); on Linux, an exec's sweep keeps a managed process (and what it
    started) while a call's own leftover still dies.

Dependencies:
    - motet.core.seat.workspace_server: WorkspaceLinkServer, ProcessTable
    - motet.core.execution.workspace_seat_client: ``_exchange``, the worker's side of the link
    - a child ``sys.executable`` for the Linux sweep case, so the subreaper
      flag and the kills stay out of the pytest process

Usage:
    pytest tests/unit/seat/test_workspace_processes.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet.core.execution.models import ExecutionInputFile
from motet.core.seat import workspace_server as ws

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")

LINUX = sys.platform.startswith("linux") and os.path.isdir("/proc/self")


# The link's per-life secret, where a test dials the server as the worker does (``_exchange``: the proof first).
SECRET = "life-secret"


def _server(root: Path, secret: str = "") -> ws.WorkspaceLinkServer:
    server = ws.WorkspaceLinkServer(launcher=ws.plain_launcher, env=ws.plain_env, log=lambda _m: None,
                                    root=str(root), port=0)
    server.secret = secret
    return server


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _ask(server: ws.WorkspaceLinkServer, files: List[ws.Frame] = (), **header: Any) -> Dict[str, Any]:  # type: ignore[assignment]
    return await server.process({"type": "process", **header}, list(files))


def test_a_process_started_in_one_request_is_listed_read_and_stopped_by_later_ones(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = _server(tmp_path)
        port = _free_port()
        started = await _ask(server, action="start", name="web", ready_port=port,
                             argv=[sys.executable, "-u", "-m", "http.server", str(port), "--bind", "127.0.0.1"])
        assert started["type"] == "result" and started["ready"] is True, started
        assert started["process"]["state"] == "running" and started["process"]["pid"]
        assert started["process"]["log"] == ".motet/processes/web.log"
        listed = await _ask(server, action="list")
        assert [p["name"] for p in listed["processes"]] == ["web"]
        await asyncio.get_running_loop().run_in_executor(
            None, lambda: socket.create_connection(("127.0.0.1", port), 2).sendall(b"GET / HTTP/1.0\r\n\r\n"))
        read = await _ask(server, action="read", name="web", wait_seconds=5)
        assert "Serving HTTP" in read["output"]["text"] or "GET /" in read["output"]["text"]
        assert server.managed_pids() == {started["process"]["pid"]}
        stopped = await _ask(server, action="stop", name="web", grace_seconds=2)
        assert stopped["process"]["state"] == "stopped" and stopped["process"]["pid"] is None
        assert server.managed_pids() == set()
        assert (await _ask(server, action="read", name="nope"))["message"].startswith("no managed process is named")

    asyncio.run(scenario())


def test_python_with_stdin_answers_a_write_in_the_next_read(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = _server(tmp_path)
        started = await _ask(server, action="start", name="py", stdin=True, argv=[sys.executable, "-u", "-i", "-q"])
        assert started["process"]["stdin"] and started["process"]["input_open"]
        await _ask(server, action="read", name="py", wait_seconds=0.5)  # the prompt, if any
        wrote = await _ask(server, action="write", name="py", text="print(6 * 7)\n")
        assert wrote["bytes_written"] == 13
        text = ""
        for _ in range(5):  # stdout and the next prompt may arrive in two pieces
            text += (await _ask(server, action="read", name="py", wait_seconds=5))["output"]["text"]
            if "42" in text:
                break
        assert "42" in text and "print(6 * 7)" not in text
        again = await _ask(server, action="read", name="py", offset=wrote["offset"])
        assert "42" in again["output"]["text"]
        closed = await _ask(server, action="write", name="py", close=True)
        assert closed["type"] == "result"
        until = time.monotonic() + 10
        while (await _ask(server, action="list"))["processes"][0]["state"] == "running" and time.monotonic() < until:
            await asyncio.sleep(0.05)
        assert (await _ask(server, action="list"))["processes"][0]["exit_code"] == 0
        refused = await _ask(server, action="write", name="py", text="1\n")
        assert refused["type"] == "error" and "not taking input" in refused["message"]

    asyncio.run(scenario())


def test_a_start_that_was_not_ready_answers_its_output(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = _server(tmp_path)
        answer = await _ask(server, action="start", name="bad", ready_port=_free_port(),
                            argv=["sh", "-c", "echo 'cannot bind' >&2; exit 4"])
        assert answer["ready"] is False and "exited with code 4" in answer["ready_note"]
        assert "cannot bind" in answer["output"]["text"] and answer["process"]["state"] == "exited"
        slow = await _ask(server, action="start", name="slow", ready_text="never", ready_timeout=0.2,
                          argv=["sh", "-c", "echo booting; sleep 30"])
        assert slow["ready"] is False and "still running" in slow["ready_note"] and "booting" in slow["output"]["text"]
        await _ask(server, action="stop", name="slow", grace_seconds=1)

    asyncio.run(scenario())


def test_a_start_places_its_files_under_its_cwd(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = _server(tmp_path)
        frame = ws.Frame("serve.sh", b"echo served from $(pwd)\n", 0o755)
        answer = await _ask(server, [frame], action="start", name="s", cwd=str(tmp_path / "skills/demo"),
                            ready_text="served", argv=["sh", "serve.sh"])
        assert answer["ready"] is True
        read = await _ask(server, action="read", name="s", offset=0)
        assert read["output"]["text"].startswith("served from ") and read["output"]["text"].rstrip().endswith("/skills/demo")
        assert (tmp_path / "skills/demo/serve.sh").exists()
        listed = await _ask(server, [frame], action="list")
        assert listed["type"] == "error" and "only start places files" in listed["message"]

    asyncio.run(scenario())


def test_starts_are_refused_with_the_cause(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = _server(tmp_path)
        for name in ("", ".hidden", "a/b", "x" * 33):
            answer = await _ask(server, action="start", name=name, argv=["true"])
            assert answer["type"] == "error" and "name must be" in answer["message"]
        assert "cwd must be under" in (await _ask(server, action="start", name="a", cwd="/etc", argv=["true"]))["message"]
        for i in range(ws.MAX_PROCESSES):
            assert (await _ask(server, action="start", name=f"p{i}", argv=["sleep", "30"]))["type"] == "result"
        again = await _ask(server, action="start", name="p0", argv=["sleep", "30"])
        assert again["type"] == "error" and "p0 is running" in again["message"]
        ninth = await _ask(server, action="start", name="p9", argv=["sleep", "30"])
        assert ninth["type"] == "error" and f"at most {ws.MAX_PROCESSES} managed processes" in ninth["message"]
        assert "action must be" in (await _ask(server, action="dance", name="p0"))["message"]
        for i in range(ws.MAX_PROCESSES):
            await _ask(server, action="stop", name=f"p{i}", grace_seconds=1)

    asyncio.run(scenario())


def test_ended_records_past_the_cap_go_with_their_rings(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = _server(tmp_path)
        for i in range(ws.MAX_ENDED + 2):
            await _ask(server, action="start", name=f"e{i}", argv=["sh", "-c", f"echo {i}"])
            await asyncio.sleep(0.15)  # it exits; its record is ended
        names = [p["name"] for p in (await _ask(server, action="list"))["processes"]]
        assert len(names) <= ws.MAX_ENDED + 1 and "e0" not in names
        assert not (tmp_path / ".motet/processes/e0.log").exists()

    asyncio.run(scenario())


def test_a_restarted_server_reads_the_records_back_and_names_a_released_process_lost(tmp_path: Path) -> None:
    async def first_life() -> None:
        server = _server(tmp_path)
        await _ask(server, action="start", name="done", argv=["sh", "-c", "echo finished"])
        await _ask(server, action="start", name="web", argv=["sh", "-c", "echo up; sleep 30"], ready_text="up")
        await asyncio.sleep(0.2)
        # The release ends it with the workspace: the server never hears of it, so its record says running.
        web = server.processes.entries["web"].process
        assert web is not None
        web.on_exit = None
        os.killpg(web.pid, 9)
        await web.settle()

    asyncio.run(first_life())

    async def second_life() -> None:
        server = _server(tmp_path)
        rows = {p["name"]: p for p in (await _ask(server, action="list"))["processes"]}
        assert rows["web"]["state"] == "lost" and rows["web"]["ended_at"]
        assert rows["done"]["state"] == "exited" and rows["done"]["exit_code"] == 0
        assert "up" in (await _ask(server, action="read", name="web", offset=0))["output"]["text"]
        restarted = await _ask(server, action="start", name="web", argv=["sh", "-c", "echo again; sleep 30"],
                               ready_text="again")
        assert restarted["ready"] and restarted["process"]["output_bytes"] > len("up\n")  # the log goes on
        await _ask(server, action="stop", name="web", grace_seconds=1)

    asyncio.run(second_life())


def _release(server: ws.WorkspaceLinkServer) -> None:
    """End every running managed process the way a release does: the server never hears of it."""
    for entry in server.processes.entries.values():
        if entry.running and entry.process is not None:
            entry.process.on_exit = None
            os.killpg(entry.process.pid, 9)


def test_a_process_marked_restart_on_wake_is_started_again_before_the_next_request(tmp_path: Path) -> None:
    async def first_life() -> None:
        server = _server(tmp_path)
        marked = await _ask(server, action="start", name="web", restart="on_wake", ready_text="up",
                            argv=["sh", "-c", "date +%s%N >> starts.txt; echo up; sleep 30"])
        assert marked["process"]["restart"] == "on_wake" and marked["process"]["restarts"] == 0
        await _ask(server, action="start", name="plain", argv=["sh", "-c", "echo plain; sleep 30"], ready_text="plain")
        _release(server)
        for entry in list(server.processes.entries.values()):
            await entry.process.settle()  # type: ignore[union-attr]

    asyncio.run(first_life())
    assert len((tmp_path / "starts.txt").read_text().split()) == 1

    async def second_life() -> None:
        from motet.core.execution.workspace_seat_client import _exchange

        server = _server(tmp_path, SECRET)
        await server.listen()
        link = {"host": "127.0.0.1", "port": server.server.sockets[0].getsockname()[1],  # type: ignore[union-attr]
                "secret": SECRET, "proof": "tls-psk"}
        # The first request over the link is a call, not a process request: the marked process is already serving.
        ran, _ = await asyncio.get_running_loop().run_in_executor(None, lambda: _exchange(
            link, {"type": "exec", "argv": ["sh", "-c", "wc -l < starts.txt"], "cwd": str(tmp_path)}, [], timeout_s=30))
        assert ran["stdout"].strip() == "2"
        await server.close_link()
        rows = {p["name"]: p for p in (await _ask(server, action="list"))["processes"]}
        assert rows["web"]["state"] == "running" and rows["web"]["restarts"] == 1 and rows["web"]["stdin"] is False
        assert rows["plain"]["state"] == "lost" and rows["plain"]["restarts"] == 0
        assert (await _ask(server, action="read", name="web", offset=0))["output"]["text"] == "up\nup\n"
        await _ask(server, action="stop", name="web", grace_seconds=1)

    asyncio.run(second_life())
    refused = asyncio.run(_ask(_server(tmp_path), action="start", name="x", argv=["true"], restart="always"))
    assert refused["type"] == "error" and "restart must be 'on_wake' or 'no'" in refused["message"]


def test_the_quiesce_marker_names_the_running_managed_processes(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = _server(tmp_path)
        assert await server.quiesce() == ""
        server = _server(tmp_path)
        await _ask(server, action="start", name="a", argv=["sleep", "30"])
        await _ask(server, action="start", name="b", argv=["sleep", "30"])
        await _ask(server, action="stop", name="b", grace_seconds=1)
        assert await server.quiesce() == "processes=1"
        saved = json.loads((tmp_path / ".motet/processes/state.json").read_text())["processes"]
        assert {row["name"]: row["state"] for row in saved} == {"a": "running", "b": "stopped"}
        await _ask(server, action="stop", name="a", grace_seconds=1)

    asyncio.run(scenario())


def test_the_process_request_over_the_link(tmp_path: Path) -> None:
    """The worker's side of the link (``_exchange``) sends a process request as it sends the others."""
    from motet.core.execution.workspace_seat_client import _exchange

    async def scenario() -> None:
        server = _server(tmp_path, SECRET)
        await server.listen()
        port = server.server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        link = {"host": "127.0.0.1", "port": port, "secret": SECRET, "proof": "tls-psk"}
        loop = asyncio.get_running_loop()

        def ask(header: Dict[str, Any], files: List[ExecutionInputFile] = ()) -> Dict[str, Any]:  # type: ignore[assignment]
            answer, outputs = _exchange(link, {"type": "process", **header}, files, timeout_s=30)
            assert outputs == []
            return answer

        started = await loop.run_in_executor(None, lambda: ask(
            {"action": "start", "name": "echo", "argv": ["sh", "-c", "cat run.txt; sleep 30"], "ready_text": "hi"},
            [ExecutionInputFile(path="run.txt", content=b"hi\n", mode=0o644)]))
        assert started["type"] == "result" and started["ready"], started
        read = await loop.run_in_executor(None, lambda: ask({"action": "read", "name": "echo"}))
        assert read["output"]["text"] == "hi\n"
        stopped = await loop.run_in_executor(None, lambda: ask({"action": "stop", "name": "echo", "grace_seconds": 1}))
        assert stopped["process"]["state"] == "stopped"
        await server.close_link()

    asyncio.run(scenario())


# --- the sweep keeps managed processes, on Linux ---

_HARNESS = textwrap.dedent('''
    import asyncio, json, os, sys
    from motet.core.seat import workspace_server as ws

    root, port = sys.argv[1], int(sys.argv[2])
    ws.become_subreaper()
    server = ws.WorkspaceLinkServer(launcher=ws.plain_launcher, env=ws.plain_env, log=lambda _m: None,
                                    root=root, port=0, sweep=True)
    connect = f"import socket; socket.create_connection(('127.0.0.1', {port}), 1).close()"

    def alive(marker):
        found = []
        for name in os.listdir("/proc"):
            if not name.isdigit() or int(name) == os.getpid():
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
        started = await server.process({"action": "start", "name": "web", "ready_port": port, "argv": [
            "bash", "-c", f"sleep 3301 & exec python3 -m http.server {port} --bind 127.0.0.1"]}, [])
        call, _ = await server.exec({"argv": ["bash", "-c", "setsid sleep 3302 > /dev/null 2>&1 < /dev/null &"],
                                  "cwd": root, "timeout": 30}, [])
        probe, _ = await server.exec({"argv": ["bash", "-c", f"python3 -c \\"{connect}\\" && echo connected"],
                                   "cwd": root, "timeout": 30}, [])
        report = {"ready": started.get("ready"), "call": call["exit_code"], "probe": probe["stdout"].strip(),
                  "managed_child": alive("sleep 3301"), "leftover": alive("sleep 3302")}
        await server.process({"action": "stop", "name": "web", "grace_seconds": 2}, [])
        report["after_stop"] = alive("sleep 3301") + alive(f"http.server {port}")
        print(json.dumps(report))

    asyncio.run(main())
''')


@pytest.mark.skipif(not LINUX, reason="the sweep reads /proc and sets a Linux subreaper")
def test_an_exec_sweep_keeps_a_managed_process_and_kills_a_calls_leftover(tmp_path: Path) -> None:
    out = subprocess.run(
        [sys.executable, "-c", _HARNESS, str(tmp_path), str(_free_port())],
        capture_output=True, text=True, timeout=90, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert out.returncode == 0, out.stderr
    report = json.loads(out.stdout.strip().splitlines()[-1])
    assert report["ready"] is True and report["call"] == 0
    assert report["probe"] == "connected"          # the managed server outlived two calls and their sweeps
    assert len(report["managed_child"]) == 1        # what it started in its session stays too
    assert report["leftover"] == []                 # the call's own detached process died with the call
    assert report["after_stop"] == []


def test_status_lists_the_largest_folders_and_files_the_processes_and_the_previews(tmp_path: Path) -> None:
    (tmp_path / "app" / "node_modules").mkdir(parents=True)
    (tmp_path / "app" / "node_modules" / "big.bin").write_bytes(b"x" * (2 << 20))
    (tmp_path / "app" / "main.js").write_bytes(b"y" * (64 << 10))
    (tmp_path / "notes.txt").write_bytes(b"z" * (256 << 10))

    async def scenario() -> Dict[str, Any]:
        server = _server(tmp_path)
        started = await _ask(server, action="start", name="sleeper", argv=["sleep", "30"])
        assert started["type"] == "result", started
        try:
            return await _ask(server, action="status")
        finally:
            await _ask(server, action="stop", name="sleeper", grace_seconds=1)

    status = asyncio.run(scenario())
    assert status["type"] == "result" and status["largest_complete"] is True
    paths = [row["path"] for row in status["largest"]]
    root = str(tmp_path)
    # A folder counts what is under it, so the folder and its largest child both lead; depth stops at two.
    assert paths[:2] == [f"{root}/app", f"{root}/app/node_modules"]
    assert f"{root}/notes.txt" in paths and f"{root}/app/node_modules/big.bin" not in paths
    kinds = {row["path"]: row["kind"] for row in status["largest"]}
    assert kinds[f"{root}/app"] == "folder" and kinds[f"{root}/notes.txt"] == "file"
    assert [p["name"] for p in status["processes"]] == ["sleeper"] and status["previews"] == []


def test_every_answer_names_the_running_processes(tmp_path: Path) -> None:
    async def scenario() -> List[Any]:
        server = _server(tmp_path)
        await server.listen()
        port = server.server.sockets[0].getsockname()[1]

        async def call(header: Dict[str, Any]) -> Dict[str, Any]:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(json.dumps(header).encode() + b"\n" + b'{"type": "run"}\n')
            await writer.drain()
            answer = json.loads(await reader.readline())
            writer.close()
            return answer

        before = await call({"type": "process", "action": "list"})
        await call({"type": "process", "action": "start", "name": "sleeper", "argv": ["sleep", "30"]})
        during = await call({"type": "process", "action": "list"})
        await call({"type": "process", "action": "stop", "name": "sleeper", "grace_seconds": 1})
        server.server.close()
        return [before["running"], during["running"]]

    assert asyncio.run(scenario()) == [[], ["sleeper"]]
