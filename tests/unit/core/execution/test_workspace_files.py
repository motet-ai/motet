"""
Motet - Workspace files over the seat link: the real link server and the real client

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    The workspace file functions (``workspace_exec.read_file_lines``,
    ``write_file``, ``edit_file``) against the seat's own link server
    (``WorkspaceLinkServer``) on localhost, so both ends of the one frame
    codec are the shipped code: a write makes parents and keeps an existing
    file's mode; a read returns a window of lines with the file's line
    count and the next offset, cuts a line longer than the window, and
    names a missing file; an edit replaces exactly one occurrence, refuses
    none or several (unless ``replace_all``) and a file changed since its
    read; ``if_absent`` frames leave a file already there; a path outside
    ``/scratch`` is refused; a fresh workspace is refused; and a reset
    discards the kept workspace by its derived seat id with no generation.
    Two calls that reach one workspace at once both run, the later one
    waiting its turn on the link. A managed process (``run_process``) is
    started with its frames placed under its cwd, read, listed and stopped
    over the same link, a refusal raising ``WorkspaceProcessError`` with the
    seat's cause; a process request's link waits its own bound (a start's
    readiness, a read's wait, a stop's grace) and a fresh workspace is
    refused.

Dependencies:
    - motet.core.seat.workspace_server: WorkspaceLinkServer on 127.0.0.1, its root a temp folder
    - motet.core.execution.workspace_seat_client: the broker, resolving every workspace to that server
    - motet.core.execution.workspace_exec: the file functions and reset

Usage:
    pytest tests/unit/core/execution/test_workspace_files.py -q

Notes:
    - ``/scratch`` in a path maps onto the temp root (``safe_scratch_path``
      patched), as the seat's own filesystem has it.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest

from motet.core.execution import workspace_exec as wx
from motet.core.execution import workspace_seat_client as wsc
from motet.core.execution.models import ExecutionInputFile
from motet.core.seat import workspace_server as ws

WORKSPACE = wx.Workspace(kind=wx.CONVERSATION, tenant_id="acme", conversation_id="c1", image_stack="code")


@pytest.fixture()
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A live workspace link server whose /scratch is a temp folder; every workspace resolves to it."""
    root = tmp_path / "scratch"
    root.mkdir()
    real = ws.safe_scratch_path

    def mapped(raw: str, base: Any = None) -> Any:
        text = (raw or "").strip()
        if text == "/scratch" or text.startswith("/scratch/"):
            text = str(root) + text[len("/scratch"):]
        return real(text, base)

    monkeypatch.setattr(ws, "safe_scratch_path", mapped)
    server = ws.WorkspaceLinkServer(launcher=ws.plain_launcher, env=ws.plain_env,
                                    log=lambda _m: None, root=str(root), port=0)
    server.secret = "s3"
    loop = asyncio.new_event_loop()
    up = threading.Event()

    def _serve() -> None:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(server.listen())
        up.set()
        loop.run_forever()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    assert up.wait(5)
    assert server.server is not None
    port = server.server.sockets[0].getsockname()[1]
    broker = wsc.WorkspaceSeatBroker()
    link = {"workspace_key": "k1", "seat_id": "workspace_k1", "generation": 1, "host": "127.0.0.1", "port": port,
            "secret": "s3", "proof": "tls-psk", "attach": False, "volume_id": "ws-acme-k1", "tenant_id": "acme"}
    monkeypatch.setattr(broker, "resolve", lambda **_kw: link)
    monkeypatch.setattr(wsc, "_broker", broker)
    yield root
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)


def test_a_write_makes_its_folders_and_an_existing_file_keeps_its_mode(scratch: Path) -> None:
    wx.write_file(WORKSPACE, "/scratch/src/app.py", b"print(1)\n")
    target = scratch / "src" / "app.py"
    assert target.read_bytes() == b"print(1)\n"
    assert target.stat().st_mode & 0o777 == wx.NEW_FILE_MODE
    os.chmod(target, 0o755)
    wx.write_file(WORKSPACE, "/scratch/src/app.py", b"print(2)\n")
    assert target.read_bytes() == b"print(2)\n" and target.stat().st_mode & 0o777 == 0o755


def test_a_read_is_a_window_of_lines_with_the_count_and_the_next_offset(scratch: Path) -> None:
    (scratch / "log.txt").write_text("".join(f"line {i}\n" for i in range(1, 11)))
    window = wx.read_file_lines(WORKSPACE, "/scratch/log.txt", offset=3, limit=4, max_bytes=10_000)
    assert window.content == b"line 3\nline 4\nline 5\nline 6\n"
    assert (window.offset, window.lines, window.total_lines, window.next_offset) == (3, 4, 10, 7)
    tail = wx.read_file_lines(WORKSPACE, "/scratch/log.txt", offset=9, limit=100, max_bytes=10_000)
    assert tail.content == b"line 9\nline 10\n" and tail.next_offset is None
    # The byte budget ends a window early, at a line boundary.
    short = wx.read_file_lines(WORKSPACE, "/scratch/log.txt", offset=1, limit=100, max_bytes=15)
    assert short.content == b"line 1\nline 2\n" and short.next_offset == 3
    past = wx.read_file_lines(WORKSPACE, "/scratch/log.txt", offset=50, limit=5, max_bytes=100)
    assert past.lines == 0 and past.total_lines == 10 and past.next_offset is None


def test_a_line_longer_than_the_window_is_cut_and_the_window_moves_on(scratch: Path) -> None:
    (scratch / "min.js").write_bytes(b"x" * 100 + b"\nnext\n")
    window = wx.read_file_lines(WORKSPACE, "/scratch/min.js", offset=1, limit=10, max_bytes=40)
    assert window.content == b"x" * 40 and window.cut and window.next_offset == 2


def test_a_missing_file_and_a_path_outside_scratch_are_refused_with_the_cause(scratch: Path) -> None:
    with pytest.raises(wsc.WorkspaceFileError, match="not a file in the workspace"):
        wx.read_file_lines(WORKSPACE, "/scratch/none.txt", offset=1, limit=5, max_bytes=100)
    (scratch / "dir").mkdir()
    with pytest.raises(wsc.WorkspaceFileError, match="not a file in the workspace"):
        wx.read_file_lines(WORKSPACE, "/scratch/dir", offset=1, limit=5, max_bytes=100)
    with pytest.raises(wsc.WorkspaceFileError, match="not under"):
        wx.write_file(WORKSPACE, "/etc/passwd", b"x")
    with pytest.raises(wsc.WorkspaceFileError, match="not under"):
        wx.read_file_lines(WORKSPACE, "/etc/passwd", offset=1, limit=5, max_bytes=100)


def test_a_link_out_of_scratch_is_neither_read_nor_written_through(scratch: Path, tmp_path: Path) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("keep\n")
    (scratch / "leak.txt").symlink_to(outside)
    with pytest.raises(wsc.WorkspaceFileError):
        wx.read_file_lines(WORKSPACE, "/scratch/leak.txt", offset=1, limit=5, max_bytes=100)
    with pytest.raises(wsc.WorkspaceFileError):
        wx.write_file(WORKSPACE, "/scratch/leak.txt", b"overwritten")
    assert outside.read_text() == "keep\n"


def test_an_edit_replaces_one_exact_occurrence(scratch: Path) -> None:
    (scratch / "conf.py").write_text('DEBUG = True\nNAME = "a"\n')
    assert wx.edit_file(WORKSPACE, "/scratch/conf.py", "DEBUG = True", "DEBUG = False") == 1
    assert (scratch / "conf.py").read_text() == 'DEBUG = False\nNAME = "a"\n'


@pytest.mark.parametrize("old, replace_all, cause", [
    ("missing", False, "does not occur"),
    ("x", False, "occurs 3 times"),
])
def test_an_edit_that_does_not_match_exactly_once_is_refused_and_writes_nothing(scratch: Path, old: str,
                                                                                 replace_all: bool, cause: str) -> None:
    (scratch / "f.txt").write_text("x x x\n")
    with pytest.raises(wsc.WorkspaceFileError, match=cause):
        wx.edit_file(WORKSPACE, "/scratch/f.txt", old, "y", replace_all=replace_all)
    assert (scratch / "f.txt").read_text() == "x x x\n"


def test_replace_all_replaces_every_occurrence(scratch: Path) -> None:
    (scratch / "f.txt").write_text("x x x\n")
    assert wx.edit_file(WORKSPACE, "/scratch/f.txt", "x", "y", replace_all=True) == 3
    assert (scratch / "f.txt").read_text() == "y y y\n"


def test_an_edit_of_binary_or_missing_text_is_refused(scratch: Path) -> None:
    (scratch / "b.bin").write_bytes(b"\xff\xfe\x00")
    with pytest.raises(wsc.WorkspaceFileError, match="not UTF-8"):
        wx.edit_file(WORKSPACE, "/scratch/b.bin", "a", "b")
    with pytest.raises(wsc.WorkspaceFileError, match="not in the workspace"):
        wx.edit_file(WORKSPACE, "/scratch/none.txt", "a", "b")


def test_a_write_over_a_file_changed_since_its_read_is_refused_and_leaves_it(scratch: Path) -> None:
    (scratch / "f.txt").write_text("changed\n")
    stale = hashlib.sha256(b"as read\n").hexdigest()
    with wx._session(WORKSPACE) as seat:
        with pytest.raises(wsc.WorkspaceFileChanged, match="changed since it was read"):
            wsc.write_in_seat(seat, [ExecutionInputFile(path="/scratch/f.txt", content=b"edited\n",
                                                        expect_sha256=stale)])
    assert (scratch / "f.txt").read_text() == "changed\n"


def test_if_absent_frames_leave_a_file_already_there(scratch: Path) -> None:
    (scratch / "skills" / "pdf").mkdir(parents=True)
    (scratch / "skills" / "pdf" / "SKILL.md").write_text("edited by the model\n")
    placed = [ExecutionInputFile(path="/scratch/skills/pdf/SKILL.md", content=b"published\n", if_absent=True),
              ExecutionInputFile(path="/scratch/skills/pdf/scripts/run.py", content=b"print()\n", if_absent=True)]
    window = wx.read_file_lines(WORKSPACE, "/scratch/skills/pdf/SKILL.md", offset=1, limit=5, max_bytes=100,
                                files=placed)
    assert window.content == b"edited by the model\n"
    assert (scratch / "skills" / "pdf" / "scripts" / "run.py").read_bytes() == b"print()\n"


def test_a_fresh_workspace_has_no_files_to_open() -> None:
    fresh = wx.Workspace(kind=wx.FRESH, tenant_id="acme", conversation_id="", image_stack="code", call_id="cmd-1")
    with pytest.raises(wx.WorkspaceRefused, match="output_paths"):
        wx.read_file_lines(fresh, "/scratch/a", offset=1, limit=1, max_bytes=1)
    with pytest.raises(wx.WorkspaceRefused):
        wx.reset(fresh)


def test_a_reset_discards_the_derived_seat_with_no_generation_and_forgets_its_link(monkeypatch) -> None:
    from motet.core.distributed.seats.tenant import workspace_names

    broker = wsc.WorkspaceSeatBroker()
    sent: List[Dict[str, Any]] = []
    forgotten: List[str] = []
    monkeypatch.setattr(broker, "_dispatch", lambda factory, data, **kw: sent.append({"data": data, **kw}) or {
        "success": True, "seat_id": data.seat_id})
    monkeypatch.setattr(broker, "forget", forgotten.append)
    monkeypatch.setattr(wsc, "_broker", broker)
    skill = wx.Workspace(kind=wx.SKILL, tenant_id="acme", conversation_id="c1", image_stack="x", bundle_id="b",
                         skill_name="s")
    wx.reset(skill)
    names = workspace_names(tenant_id="acme", conversation_id="c1", bundle_id="b", skill_name="s")
    assert forgotten == [names["workspace_key"]]
    assert sent[0]["data"].seat_id == names["seat_id"] and sent[0]["data"].generation == 0
    assert sent[0]["tenant_id"] == "acme" and sent[0]["identity"] is None
    # The person's reset carries who asked.
    wsc.reset_workspace(tenant_id="acme", conversation_id="c1", identity={"project_id": "p", "principal_id": "u"})
    assert sent[1]["identity"] == {"project_id": "p", "principal_id": "u"}


def test_a_reset_the_platform_could_not_do_is_an_error_with_its_cause(monkeypatch) -> None:
    broker = wsc.WorkspaceSeatBroker()
    monkeypatch.setattr(broker, "_dispatch", lambda *a, **kw: {"success": False, "error": "volume held"})
    monkeypatch.setattr(wsc, "_broker", broker)
    with pytest.raises(RuntimeError, match="volume held"):
        wx.reset(WORKSPACE)


def test_a_full_window_still_counts_every_line_including_an_open_last_one(scratch: Path) -> None:
    (scratch / "big.txt").write_bytes(b"row\n" * 300_000 + b"tail")
    window = wx.read_file_lines(WORKSPACE, "/scratch/big.txt", offset=2, limit=3, max_bytes=1000)
    assert window.content == b"row\nrow\nrow\n" and window.total_lines == 300_001 and window.next_offset == 5


def test_two_calls_at_once_in_one_workspace_take_turns(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Siblings sharing a workspace: the second waits on the link (hearing ``waiting``) instead of failing."""
    import sys

    from motet.core.seat import link as link_mod

    monkeypatch.setattr(link_mod, "LINK_WAIT_NOTICE_S", 0.05)
    results: Dict[str, Any] = {}

    def _run(name: str, code: str) -> None:
        results[name] = wx.run_in_workspace(WORKSPACE, [sys.executable, "-c", code], cwd=str(scratch)).result

    first = threading.Thread(target=_run, args=("first", "import time; time.sleep(0.5); open('a.txt', 'w').write('a')"))
    first.start()
    import time

    time.sleep(0.15)
    _run("second", "import os; print(os.path.exists('a.txt'))")
    first.join(5)
    assert results["first"].exit_code == 0 and not results["first"].error
    # The second ran after the first finished, in the same /scratch.
    assert results["second"].exit_code == 0 and results["second"].stdout.strip() == "True"


# --- managed processes over the same link ---


def test_a_managed_process_over_the_link_is_started_read_and_stopped(scratch: Path) -> None:
    started = wx.run_process(WORKSPACE, {"action": "start", "name": "echo", "argv": ["sh", "-c", "cat in.txt; sleep 30"],
                                         "cwd": "/scratch/app", "ready_text": "hello"},
                             [ExecutionInputFile(path="in.txt", content=b"hello\n", mode=0o644)])
    assert started["ready"] is True and started["process"]["state"] == "running"
    assert (scratch / "app" / "in.txt").read_bytes() == b"hello\n"
    read = wx.run_process(WORKSPACE, {"action": "read", "name": "echo"})
    assert read["output"]["text"] == "hello\n" and read["output"]["next_offset"] == 6
    assert [p["name"] for p in wx.run_process(WORKSPACE, {"action": "list"})["processes"]] == ["echo"]
    stopped = wx.run_process(WORKSPACE, {"action": "stop", "name": "echo", "grace_seconds": 1})
    assert stopped["process"]["state"] == "stopped"
    with pytest.raises(wsc.WorkspaceProcessError, match="no managed process is named 'nope'"):
        wx.run_process(WORKSPACE, {"action": "read", "name": "nope"})


def test_a_process_request_waits_its_own_bound_and_a_fresh_workspace_has_none(monkeypatch) -> None:
    seen: List[float] = []

    class _Seat:
        conversation_id = "c1"

        def exchange(self, header: Dict[str, Any], files: Any, *, timeout_s: float) -> Any:
            seen.append(timeout_s)
            return {}, {"type": "result", "process": {}}, []

    for header, room in (({"action": "start"}, 30.0), ({"action": "start", "ready_timeout": 100}, 100.0),
                         ({"action": "read", "wait_seconds": 20}, 20.0), ({"action": "stop", "grace_seconds": 5}, 5.0),
                         ({"action": "list"}, 0.0)):
        wsc.process_in_seat(_Seat(), header)  # type: ignore[arg-type]
        assert seen[-1] == room + wsc.PROCESS_REQUEST_TIMEOUT_S, header
    fresh = wx.Workspace(kind=wx.FRESH, tenant_id="acme", conversation_id="", image_stack="code", call_id="cmd-1")
    with pytest.raises(wx.WorkspaceRefused, match="kept workspace"):
        wx.run_process(fresh, {"action": "list"})
