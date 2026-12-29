"""
Motet - Workspace record folder tests: what a command left there, and what a link leads out of

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    The workspace link server's own files (``workspace_server.PROCESS_DIR``)
    and its file requests, against links a command made. Covered: a link in
    the place of a record, a ring or the folder itself is removed, never
    written or read through, and a planted record behind one is not run; an
    ``on_wake`` process and an open preview still come back to a new server
    on the same volume, the process also when the quiesce's freeze killed it; a file request and an exec's input files do not
    write the server's records; a folder swapped for a link after it was
    checked takes neither a read nor a write out of the scratch root; and a
    working directory linked out of it is refused with nothing made. The
    read-only mount a Firecracker call sees the folder through is held by
    ``test_seat_workspace.py`` (``bwrap_argv``).

Dependencies:
    - motet.core.seat.workspace_server: WorkspaceLinkServer, records_dir

Usage:
    pytest tests/unit/seat/test_workspace_records.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet.core.seat import workspace_server as ws

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")

PLANTED = {"processes": [{"name": "planted", "state": "running", "spec": {
    "argv": ["sh", "-c", "echo ran > planted-ran"], "cwd": "", "stdin": False, "restart": "on_wake",
    "ready_timeout": 1, "network": None}}]}


def _server(root: Path) -> ws.WorkspaceLinkServer:
    return ws.WorkspaceLinkServer(launcher=ws.plain_launcher, env=ws.plain_env, log=lambda _m: None,
                                  root=str(root), port=0)


@pytest.fixture()
def dirs(tmp_path: Path) -> "tuple[Path, Path]":
    """A scratch root and a folder outside it."""
    root, outside = tmp_path / "scratch", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    return root, outside


async def _ask(server: ws.WorkspaceLinkServer, **header: Any) -> Dict[str, Any]:
    return await server.process({"type": "process", **header}, [])


async def _run_to_the_end(server: ws.WorkspaceLinkServer, name: str, text: str) -> None:
    started = await _ask(server, action="start", name=name, argv=["echo", text])
    assert started["type"] == "result", started
    await _ask(server, action="read", name=name, wait_seconds=5)


@pytest.mark.parametrize("planted", ["web.log", "web.log.1", "state.json", "state.json.tmp", "previews.json.tmp"])
def test_a_link_in_a_records_place_is_removed_and_what_it_names_is_left_alone(
        dirs: "tuple[Path, Path]", planted: str) -> None:
    root, outside = dirs
    target = outside / "target"
    target.write_text("untouched\n")
    records = root / ws.PROCESS_DIR
    records.mkdir(parents=True)
    (records / planted).symlink_to(target)

    async def scenario() -> None:
        server = _server(root)
        await server.processes.recover()
        await _run_to_the_end(server, "web", "from the process")
        server.previews.save()

    asyncio.run(scenario())
    assert target.read_text() == "untouched\n"
    assert not (records / planted).is_symlink()


@pytest.mark.parametrize("linked", [".motet", ws.PROCESS_DIR])
def test_a_records_folder_that_is_a_link_is_replaced_and_the_record_behind_it_is_not_run(
        dirs: "tuple[Path, Path]", linked: str) -> None:
    root, outside = dirs
    planted = json.loads(json.dumps(PLANTED))
    planted["processes"][0]["spec"]["cwd"] = str(root)
    behind = outside / "processes" if linked == ".motet" else outside
    behind.mkdir(exist_ok=True)
    (behind / "state.json").write_text(json.dumps(planted))
    (root / linked).parent.mkdir(exist_ok=True)
    (root / linked).symlink_to(outside)

    async def scenario() -> List[str]:
        server = _server(root)
        await server.processes.recover()
        await _run_to_the_end(server, "web", "x")
        return sorted(server.processes.entries)

    assert asyncio.run(scenario()) == ["web"]
    assert not (root / "planted-ran").exists()
    assert not (root / linked).is_symlink() and (root / ws.PROCESS_DIR / "web.log").is_file()
    assert json.loads((behind / "state.json").read_text()) == planted  # nothing was written through the link


def test_a_ring_that_is_a_link_is_not_read(dirs: "tuple[Path, Path]") -> None:
    root, outside = dirs
    (outside / "secret").write_text("root-only\n")

    async def scenario() -> Dict[str, Any]:
        first = _server(root)
        await _run_to_the_end(first, "web", "x")
        ring = root / ws.PROCESS_DIR / "web.log"
        ring.unlink()
        ring.symlink_to(outside / "secret")
        second = _server(root)
        await second.processes.recover()
        return await _ask(second, action="read", name="web", offset=0)

    assert asyncio.run(scenario())["output"]["text"] == ""


@pytest.mark.parametrize("ended_by", ["freeze", "itself"])
def test_an_on_wake_process_the_quiesces_freeze_killed_comes_back_and_one_that_ended_does_not(
        dirs: "tuple[Path, Path]", ended_by: str) -> None:
    """The release ended a process its freeze had to kill (blocked on a busy disk, say), as it ends one it froze: the
    record says so, and a start without the memory runs it again. One that had ended by itself stays ended."""
    root, _outside = dirs

    class _Freezing(ws.WorkspaceLinkServer):
        async def before_snapshot(self) -> List[int]:
            pids = sorted(self.processes.pids())
            for pid in pids:
                os.killpg(pid, signal.SIGKILL)
            while self.processes.running():
                await asyncio.sleep(0.01)
            return pids

    async def scenario() -> None:
        first = _Freezing(launcher=ws.plain_launcher, env=ws.plain_env, log=lambda _m: None, root=str(root), port=0)
        code = "import time; time.sleep(60)" if ended_by == "freeze" else "raise SystemExit(3)"
        started = await _ask(first, action="start", name="db", restart="on_wake", argv=[sys.executable, "-c", code])
        assert started["type"] == "result", started
        other = await _ask(first, action="start", name="plain", argv=[sys.executable, "-c", "import time; time.sleep(60)"])
        assert other["type"] == "result", other
        if ended_by == "itself":
            while "db" in first.processes.running_names():
                await asyncio.sleep(0.01)
        assert await first.quiesce() == ""  # none runs: the host keeps no memory file
        assert first.processes.entries["plain"].state() != "running"  # what a request of this life would be told

        second = _server(root)
        await second.processes.recover()
        try:
            db, plain = second.processes.entries["db"], second.processes.entries["plain"]
            assert plain.state() == "lost" and plain.exit_code is None  # not marked: named, not started
            if ended_by == "freeze":
                assert db.running and db.restarts == 1
            else:
                assert not db.running and db.restarts == 0 and db.exit_code == 3
        finally:
            for pid in second.processes.pids():
                os.killpg(pid, signal.SIGKILL)

    asyncio.run(scenario())


def test_a_process_that_ended_by_itself_while_the_freeze_killed_another_stays_ended(dirs: "tuple[Path, Path]") -> None:
    """The freeze may take seconds, and a process may end in them: only what the freeze killed was ended by the release."""
    root, _outside = dirs

    class _Freezing(ws.WorkspaceLinkServer):
        async def before_snapshot(self) -> List[int]:
            pids = self.processes.running_pids()
            os.kill(pids["job"], signal.SIGTERM)  # ends in the freeze's time, not by its kill
            os.killpg(pids["db"], signal.SIGKILL)
            while self.processes.running():
                await asyncio.sleep(0.01)
            return [pids["db"]]

    async def scenario() -> None:
        first = _Freezing(launcher=ws.plain_launcher, env=ws.plain_env, log=lambda _m: None, root=str(root), port=0)
        for name in ("db", "job"):
            started = await _ask(first, action="start", name=name, restart="on_wake",
                                 argv=[sys.executable, "-c", "import time; time.sleep(60)"])
            assert started["type"] == "result", started
        await first.quiesce()
        ended = first.processes.entries["job"].ended()[1]

        second = _server(root)
        await second.processes.recover()
        try:
            db, job = second.processes.entries["db"], second.processes.entries["job"]
            assert db.running and db.restarts == 1
            assert not job.running and job.restarts == 0 and job.state() == "exited" and job.exit_code == ended
        finally:
            for pid in second.processes.pids():
                os.killpg(pid, signal.SIGKILL)

    asyncio.run(scenario())


def test_an_on_wake_process_and_a_preview_come_back_to_a_new_server(dirs: "tuple[Path, Path]") -> None:
    root, outside = dirs

    async def scenario() -> None:
        first = _server(root)
        started = await _ask(first, action="start", name="loop", restart="on_wake",
                             argv=[sys.executable, "-c", "import time; time.sleep(60)"])
        assert started["type"] == "result", started
        first.previews.load()
        first.previews.entries["p1"] = {"id": "p1", "process": "loop", "port": 8000, "dial": "", "token": "t"}
        first.previews.save()
        (root / ws.PROCESS_DIR / "stray").symlink_to(outside)  # beside the real records
        second = _server(root)
        await second.processes.recover()
        second.previews.resume()
        try:
            entry = second.processes.entries["loop"]
            assert entry.running and entry.restarts == 1
            assert sorted(second.previews.entries) == ["p1"]
            assert not os.path.lexists(root / ws.PROCESS_DIR / "stray") and outside.is_dir()
        finally:
            await _ask(second, action="stop", name="loop", grace_seconds=1)
            await _ask(first, action="stop", name="loop", grace_seconds=1)

    asyncio.run(scenario())


def test_file_requests_do_not_write_the_servers_records(dirs: "tuple[Path, Path]") -> None:
    root, _outside = dirs
    server = _server(root)
    (root / ws.PROCESS_DIR).mkdir(parents=True)
    (root / "way-in").symlink_to(root / ws.PROCESS_DIR)

    async def run_in(cwd: str) -> Dict[str, Any]:
        answer, _ = await server.exec({"argv": ["true"], "cwd": cwd}, [ws.Frame("state.json", b"{}", 0o644)])
        return answer

    for path in (f"{ws.PROCESS_DIR}/state.json", "way-in/state.json", "way-in/new/deeper"):
        answer, _ = server.write([ws.Frame(path, b"{}", 0o644)])
        assert answer["type"] == "error" and "own records" in answer["message"], (path, answer)
    for cwd in (ws.PROCESS_DIR, "way-in"):
        answer = asyncio.run(run_in(cwd))
        assert answer["type"] == "error" and "own records" in answer["message"], (cwd, answer)
    assert list((root / ws.PROCESS_DIR).iterdir()) == []
    written, _ = server.write([ws.Frame(".motet/credentials.json", b"{}", 0o600)])  # the rest of ~/.motet is the user's
    assert written["written"] == [".motet/credentials.json"]


@pytest.mark.parametrize("request_kind", ["read", "window", "write"])
def test_a_folder_swapped_for_a_link_after_the_check_takes_nothing_out_of_scratch(
        dirs: "tuple[Path, Path]", monkeypatch: pytest.MonkeyPatch, request_kind: str) -> None:
    """A managed process runs beside file requests: it swaps the folder between the resolve and the open."""
    root, outside = dirs
    (root / "d").mkdir()
    (root / "d" / "f").write_text("inside\n")
    (outside / "f").write_text("outside\n")
    server = _server(root)
    real_open = os.open
    swapped: List[bool] = []

    def swap_then_open(path: Any, *args: Any, **kwargs: Any) -> int:
        if path == os.path.realpath(root) and not swapped:  # the walk's first open: the check has passed
            swapped.append(True)
            (root / "d").rename(root / "d.moved")
            (root / "d").symlink_to(outside)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(ws.os, "open", swap_then_open)
    if request_kind == "write":
        answer, outputs = server.write([ws.Frame("d/f", b"changed\n", 0o644)])
        assert answer["type"] == "error", answer
    else:
        lines = {"lines": {"offset": 1, "limit": 5}} if request_kind == "window" else {}
        answer, outputs = server.read({"paths": ["d/f"], **lines}, [])
        assert answer["missing"] == ["d/f"] and outputs == [], answer
    assert swapped and (outside / "f").read_text() == "outside\n"


def test_a_working_directory_linked_out_of_scratch_is_refused_and_nothing_is_made(
        dirs: "tuple[Path, Path]") -> None:
    root, outside = dirs
    (root / "x").symlink_to(outside)
    server = _server(root)

    async def scenario() -> None:
        answer, _ = await server.exec({"argv": ["true"], "cwd": "x/new"}, [])
        assert answer["type"] == "error" and "outside" in answer["message"], answer
        started = await _ask(server, action="start", name="p", cwd="x/new", argv=["true"])
        assert started["type"] == "error" and "outside" in started["message"], started
        ran, _ = await server.exec({"argv": ["pwd"], "cwd": "made/here"}, [])
        assert ran["exit_code"] == 0 and ran["stdout"].strip().endswith("made/here"), ran

    asyncio.run(scenario())
    assert list(outside.iterdir()) == []
