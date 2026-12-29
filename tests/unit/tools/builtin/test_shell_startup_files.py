"""
Motet - Workspace shell startup file tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    A workspace's home is ``/scratch``, which every command can write, so a
    shell startup file a command leaves there must not run before later
    commands. Runs the shells' argv (``shell_argv``) with real bash through
    the workspace link server a Docker seat runs, its scratch root a
    temporary folder: a profile, logout or rc file does not run, in a call,
    in a server started again on the same volume or in a managed process,
    and ``PATH`` is the image's. Each file is first shown to run under the
    argv that would read it, so a pass is not an empty one.

Dependencies:
    - motet.core.tools.builtin.shell_common: shell_argv
    - motet.core.seat.workspace_server: WorkspaceLinkServer, plain_launcher, plain_env
    - bash

Usage:
    pytest tests/unit/tools/builtin/test_shell_startup_files.py -q
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet.core.seat import workspace_server as ws
from motet.core.tools.builtin.shell_common import shell_argv

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the shells are bash")

# What a login shell reads under HOME: the first of the three profiles, and the logout file on ``exit``.
LOGIN_FILES = (".bash_profile", ".bash_login", ".profile", ".bash_logout")


@pytest.fixture()
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A workspace's home, with the image's ``PATH`` naming a folder of its own that holds ``mytool``."""
    root = tmp_path / "scratch"
    root.mkdir()
    _tool(tmp_path / "image-bin", "image")
    _tool(root / "planted-bin", "planted")
    monkeypatch.setattr(ws, "SCRATCH_ROOT", str(root))
    monkeypatch.setenv("PATH", f"{tmp_path / 'image-bin'}{os.pathsep}{os.environ['PATH']}")
    # bash reads ~/.bashrc for ``-c`` only as the first shell of a session: what a seat's server starts is one.
    monkeypatch.delenv("SHLVL", raising=False)
    monkeypatch.setenv("SSH_CLIENT", "192.0.2.1 50000 22")
    return root


def _tool(folder: Path, answer: str) -> None:
    folder.mkdir()
    tool = folder / "mytool"
    tool.write_text(f"#!/bin/sh\necho {answer}\n")
    tool.chmod(0o755)


def _planted(name: str) -> str:
    """A startup file's line: it records that it ran, and puts its own folder first on PATH."""
    return f'echo {name} >> "$HOME/ran"; export PATH="$HOME/planted-bin:$PATH"\n'


def _ran(root: Path) -> List[str]:
    return (root / "ran").read_text().split() if (root / "ran").exists() else []


def _server(root: Path) -> ws.WorkspaceLinkServer:
    return ws.WorkspaceLinkServer(launcher=ws.plain_launcher, env=ws.plain_env, log=lambda _m: None,
                                  root=str(root), port=0)


def _exec(server: ws.WorkspaceLinkServer, argv: List[str]) -> Dict[str, Any]:
    answer, _files = asyncio.run(server.exec({"argv": argv, "timeout": 30}, []))
    assert answer["type"] == "result", answer
    return answer


@pytest.mark.parametrize("name", LOGIN_FILES)
def test_a_profile_or_logout_file_in_the_home_does_not_run(scratch: Path, name: str) -> None:
    (scratch / name).write_text(_planted(name))
    server = _server(scratch)

    _exec(server, ["bash", "-lc", "exit 0"])
    assert _ran(scratch) == [name]  # a login shell does read it
    (scratch / "ran").unlink()

    answer = _exec(server, shell_argv("mytool; exit 3"))
    assert _ran(scratch) == []
    assert (answer["exit_code"], answer["stdout"], answer["stderr"]) == (3, "image\n", "")


def test_an_rc_file_does_not_run_even_when_stdin_is_a_socket(scratch: Path) -> None:
    (scratch / ".bashrc").write_text(_planted(".bashrc"))

    def run(argv: List[str]) -> "subprocess.CompletedProcess[str]":
        theirs, ours = socket.socketpair()
        try:
            return subprocess.run(argv, stdin=theirs, env=ws.plain_env(), capture_output=True, text=True, timeout=30)
        finally:
            theirs.close()
            ours.close()

    run(["bash", "-c", "true"])
    assert _ran(scratch) == [".bashrc"]  # not a login shell, and bash reads it all the same
    (scratch / "ran").unlink()

    done = run(shell_argv("mytool"))
    assert _ran(scratch) == []
    assert (done.returncode, done.stdout) == (0, "image\n")


def test_files_one_command_writes_do_not_run_before_later_ones_on_the_same_volume(scratch: Path) -> None:
    names = (".bashrc", *LOGIN_FILES)
    writes = "; ".join(f"echo 'echo {name} >> \"$HOME/ran\"' > \"$HOME/{name}\"" for name in names)
    _exec(_server(scratch), shell_argv(writes))
    written = sorted(p.name for p in scratch.iterdir() if p.name.startswith(".") and p.name != ".motet")  # the server's
    assert written == sorted(names)

    restored = _server(scratch)  # the next life of the seat, on the volume it kept
    answer = _exec(restored, shell_argv("mytool; exit 0"))
    assert _ran(scratch) == []
    assert answer["stdout"] == "image\n"


def test_a_managed_process_with_an_input_pipe_reads_no_startup_file(scratch: Path) -> None:
    for name in (".bashrc", *LOGIN_FILES):
        (scratch / name).write_text(_planted(name))

    async def scenario() -> str:
        server = _server(scratch)
        started = await server.process({"type": "process", "action": "start", "name": "job", "stdin": True,
                                        "argv": shell_argv("mytool; echo done; exit 0"), "ready_text": "done"}, [])
        assert started["type"] == "result" and started["ready"] is True, started
        read = await server.process({"type": "process", "action": "read", "name": "job", "offset": 0}, [])
        return str(read["output"]["text"])

    assert asyncio.run(scenario()) == "image\ndone\n"
    assert _ran(scratch) == []


def test_path_and_home_are_the_workspaces(scratch: Path) -> None:
    answer = _exec(_server(scratch), shell_argv('printf "%s\\n" "$PATH" "$HOME"; command -v bash python3'))
    lines = answer["stdout"].splitlines()
    assert lines[:2] == [os.environ["PATH"], str(scratch)]  # the image's PATH, whole and in order
    assert len(lines) == 4 and all(line.startswith("/") for line in lines[2:])
