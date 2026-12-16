"""
Motet - The workspace link server's previews: a managed process's port, checked and kept

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    The ``preview`` request on a real link server with real managed
    processes (``sys.executable -m http.server``). Covered: ``open`` is
    refused for a process that does not run, a port it does not listen on,
    and the link's own port, each with the cause; an opened preview is
    listed, kept in ``previews.json`` and read back by a server started
    again on the volume; ``close`` drops it; past ``MAX_PREVIEWS`` the
    oldest goes. ``listening_ports`` is checked against ``/proc`` on Linux
    (the test-runner); elsewhere the port check is the injected one.

Dependencies:
    - motet.core.seat.workspace_server: WorkspaceLinkServer, PreviewTable, listening_ports

Usage:
    pytest tests/unit/seat/test_workspace_previews.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

from motet.core.seat import workspace_server as ws

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")

LINUX = sys.platform.startswith("linux") and os.path.isdir("/proc/self/fd")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _server(root: Path, *, link_port: int = 7777) -> ws.WorkspaceLinkServer:
    server = ws.WorkspaceLinkServer(launcher=ws.plain_launcher, env=ws.plain_env, log=lambda _m: None,
                                    root=str(root), port=link_port)
    if not LINUX:
        # No /proc here: the port check sees what the test says the process listens on.
        server.previews.ports = lambda roots: set(server.previews.fake_ports)  # type: ignore[attr-defined]
        server.previews.fake_ports = set()  # type: ignore[attr-defined]
    return server


async def _start_web(server: ws.WorkspaceLinkServer, port: int) -> Dict[str, Any]:
    started = await server.process({"type": "process", "action": "start", "name": "web", "ready_port": port,
                                    "argv": [sys.executable, "-u", "-m", "http.server", str(port), "--bind",
                                             "127.0.0.1"]}, [])
    assert started["type"] == "result" and started["ready"] is True, started
    if not LINUX:
        server.previews.fake_ports = {port}  # type: ignore[attr-defined]
    return started


async def _ask(server: ws.WorkspaceLinkServer, **header: Any) -> Dict[str, Any]:
    return await server.preview({"type": "preview", **header})


def test_open_is_refused_with_the_cause_for_anything_but_a_running_processs_own_port(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = _server(tmp_path, link_port=7777)
        port = _free_port()
        refused = await _ask(server, action="open", id="p1", process="web", port=port)
        assert refused["type"] == "error" and "no managed process named 'web' is running" in refused["message"]
        await _start_web(server, port)
        other = await _ask(server, action="open", id="p1", process="web", port=port + 1)
        assert other["type"] == "error" and f"does not listen on port {port + 1}" in other["message"]
        assert f"listens on {port}" in other["message"]
        link = await _ask(server, action="open", id="p1", process="web", port=7777)
        assert link["type"] == "error" and "the workspace's own link" in link["message"]
        bad = await _ask(server, action="open", id="p1", process="web", port=0)
        assert bad["type"] == "error" and "port must be from 1 to 65535" in bad["message"]
        assert (await _ask(server, action="open", process="web", port=port))["message"].startswith("open names")
        await server.process({"type": "process", "action": "stop", "name": "web", "grace_seconds": 2}, [])

    asyncio.run(scenario())


def test_an_open_preview_is_listed_kept_on_the_volume_and_closed(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = _server(tmp_path)
        port = _free_port()
        await _start_web(server, port)
        opened = await _ask(server, action="open", id="p1", process="web", port=port, dial="tcp://relay:6395",
                            token="acme.secret")
        assert opened == {"type": "result", "preview": {"id": "p1", "process": "web", "port": port}}
        saved = json.loads((tmp_path / ".motet" / "processes" / "previews.json").read_text())
        assert saved["previews"][0]["dial"] == "tcp://relay:6395" and saved["previews"][0]["token"] == "acme.secret"
        again = _server(tmp_path)
        assert (await _ask(again, action="list"))["previews"] == [{"id": "p1", "process": "web", "port": port}]
        assert (await _ask(server, action="close", id="p1")) == {"type": "result", "closed": True}
        assert (await _ask(server, action="list"))["previews"] == []
        assert (await _ask(server, action="close", id="p1"))["closed"] is False
        assert (await _ask(server, action="peek", id="p1"))["message"].startswith("action must be open, close or list")
        await server.process({"type": "process", "action": "stop", "name": "web", "grace_seconds": 2}, [])

    asyncio.run(scenario())


def test_past_the_cap_the_oldest_preview_goes(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = _server(tmp_path)
        port = _free_port()
        await _start_web(server, port)
        for n in range(ws.MAX_PREVIEWS + 1):
            assert (await _ask(server, action="open", id=f"p{n}", process="web", port=port))["type"] == "result"
        ids = [row["id"] for row in (await _ask(server, action="list"))["previews"]]
        assert ids == [f"p{n}" for n in range(1, ws.MAX_PREVIEWS + 1)]
        await server.process({"type": "process", "action": "stop", "name": "web", "grace_seconds": 2}, [])

    asyncio.run(scenario())


@pytest.mark.skipif(not LINUX, reason="reads /proc")
def test_listening_ports_finds_a_processs_own_listening_socket_and_no_other(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = _server(tmp_path)
        port = _free_port()
        started = await _start_web(server, port)
        with socket.socket() as mine:
            mine.bind(("127.0.0.1", 0))
            mine.listen()
            own = mine.getsockname()[1]
            found = ws.listening_ports({started["process"]["pid"]})
            assert port in found and own not in found
        await server.process({"type": "process", "action": "stop", "name": "web", "grace_seconds": 2}, [])

    asyncio.run(scenario())
