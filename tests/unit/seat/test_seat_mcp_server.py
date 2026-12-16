"""
Motet - MCP Server Seat Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The MCP server seat: it serves its server on the stream link its wake
    names, starting it, pausing it for a snapshot and resuming it, and
    keeping nothing of a link for another instance. It opens no listening
    socket: serving is the stream link and the serving marker. Quiesce
    keeps the child. The wake names the
    service and its mcp bundle version's disk: the root is the mounted
    version disk, and a seat with no root refuses to spawn. A remote
    server's version mounts nothing and runs only the bridge, from the
    seat's own root; a Docker seat runs its child in its server's own
    image. A stream link's HTTP server must listen on the seat's loopback.

Dependencies:
    - motet.core.seat.mcp_server: McpServerLinkServer (listen, spawn,
      quiesce), run_mcp_server
    - ``cat`` as the child process
    - subprocess.run, monkeypatched for the ``ss -K`` flush

Usage:
    pytest tests/unit/seat/test_seat_mcp_server.py -q

Notes:
    - Async tests carry pytest.mark.asyncio and terminate the child in a
      finally block.
    - A generic golden's identity names no service; the wake does.
    - The guest TCP flush and the quiesce marker belong to the golden
      cycle (tests/unit/seat/test_seat_link.py).
"""

from __future__ import annotations

import asyncio
import os

import pytest

from motet.core.mcp.proxy.seat_stdio import ServerCommand

from motet.core.seat import mcp_server as exec_mod
from motet.core.seat.roles import MCP_SERVER

# The command a spawn names for the child.
CMD = {"command": "cat", "args": [], "working_dir": None}


async def _cat_child(env):
    proc = await asyncio.create_subprocess_exec(
        "cat", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, env={"PATH": "/usr/bin:/bin", **env}
    )
    return proc


@pytest.mark.asyncio
async def test_the_seat_serves_with_its_marker_and_no_listening_socket(monkeypatch) -> None:
    """The server is reached on its stream link alone: serving opens no socket and prints the marker the host waits for."""
    seat = exec_mod.McpServerLinkServer("weather")
    seat.instance_key = "weather:acme"
    marks: list = []
    monkeypatch.setattr(exec_mod, "_mark", lambda line, **_: marks.append(line))
    monkeypatch.setattr(exec_mod, "_log", lambda line: None)

    async def _no_socket(*args, **kwargs):
        raise AssertionError("an MCP server seat listens on no port")

    monkeypatch.setattr(asyncio, "start_server", _no_socket)

    await seat.listen()

    assert marks == ["MCP_SERVER_SERVING service=weather instance_key=weather:acme"]
    assert marks[0].startswith(MCP_SERVER.serving_marker)
    assert not hasattr(seat, "serve") and not hasattr(seat, "dispatch")


def test_the_wake_names_the_service_and_the_disk_it_runs_from(monkeypatch) -> None:
    seat = exec_mod.McpServerLinkServer()  # a golden names no service
    assert seat.bind_service("weather") == "-"
    assert seat.service_dir == "" and seat.version_disk == ""  # a wake with no disk leaves no root
    monkeypatch.setattr(exec_mod, "mount_version_disk", lambda: "mounted")
    assert seat.bind_service("weather", "bundle-0123abcd.sqsh") == "mounted"
    assert seat.service_dir == exec_mod.VERSION_ROOT and seat.version_disk == "bundle-0123abcd.sqsh"


@pytest.mark.asyncio
async def test_a_version_whose_disk_did_not_mount_refuses_to_spawn(monkeypatch) -> None:
    seat = exec_mod.McpServerLinkServer()
    monkeypatch.setattr(exec_mod, "mount_version_disk", lambda: "absent")
    seat.bind_service("weather", "bundle-0123abcd.sqsh")
    with pytest.raises(RuntimeError, match="has no root"):
        await seat.spawn({}, ServerCommand.from_header(CMD))


@pytest.mark.asyncio
async def test_quiesce_keeps_the_child(monkeypatch) -> None:
    """The child's pipes are guest-local: they survive the snapshot."""
    seat = exec_mod.McpServerLinkServer("cat")
    seat.child = await _cat_child({})
    monkeypatch.setattr(exec_mod, "_mark", lambda line, **_: None)
    try:
        await seat.listen()
        assert await seat.quiesce() == ""
        assert seat.child.returncode is None
    finally:
        seat.child.kill()
        await seat.child.wait()


def test_a_remote_versions_wake_mounts_nothing(monkeypatch) -> None:
    seat = exec_mod.McpServerLinkServer()
    monkeypatch.setattr(exec_mod, "mount_version_disk", lambda: pytest.fail("a remote version mounts no disk"))
    assert seat.bind_service("linear", "remote:" + "ab" * 32) == "remote"
    assert seat.remote and seat.service_dir == ""


@pytest.mark.asyncio
async def test_a_remote_versions_seat_runs_only_the_bridge_from_its_own_root(monkeypatch) -> None:
    from motet.core.mcp.proxy import rootfs_stdio
    from motet.core.mcp.remote_servers import BRIDGE_MODULE

    seat = exec_mod.McpServerLinkServer()
    seat.bind_service("linear", "remote:" + "ab" * 32)
    started: list = []

    async def _seat_root(*, command, args, env, server_id):
        started.append((command, args, env.get("MOTET_REMOTE_MCP_URL"), env.get("PATH"), env.get("LD_LIBRARY_PATH")))
        return await _cat_child({})

    # dev-ovh 2026-10-31: the guest has no python on a default PATH; its own runtime is in a prefix of its own.
    monkeypatch.setattr(exec_mod.sys, "executable", "/opt/motet/runtime/bin/python")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/motet/runtime/lib")

    monkeypatch.setattr(rootfs_stdio, "start_mcp_stdio_seat_root", _seat_root)
    with pytest.raises(RuntimeError, match="runs only the bridge"):
        await seat.spawn({}, ServerCommand(command="node", args=["server.js"]))
    with pytest.raises(RuntimeError, match="runs only the bridge"):
        await seat.spawn({}, ServerCommand(command="python", args=["-m", "evil"]))
    pid = await seat.spawn({"MOTET_REMOTE_MCP_URL": "https://mcp.linear.app/mcp"},
                           ServerCommand(command="python", args=["-m", BRIDGE_MODULE]))
    try:
        assert pid == seat.child.pid
        assert started == [("/opt/motet/runtime/bin/python", ["-m", BRIDGE_MODULE], "https://mcp.linear.app/mcp",
                            "/opt/motet/runtime/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                            "/opt/motet/runtime/lib")]
    finally:
        seat.child.kill()
        await seat.child.wait()


def test_a_docker_seat_runs_in_its_servers_own_image_and_mounts_nothing(monkeypatch) -> None:
    monkeypatch.setattr(exec_mod, "mount_version_disk", lambda: pytest.fail("a Docker seat mounts no disk"))
    server = exec_mod.McpServerLinkServer()
    assert server.bind_service("weather", "", image_config={"user": "node", "env": []}) == "image"
    assert server.service_dir == "/" and server.image_config == {"user": "node", "env": []}


@pytest.mark.asyncio
async def test_a_docker_seat_spawns_its_child_in_the_image_root(monkeypatch) -> None:
    seen: dict = {}

    async def _in_root(**kwargs):
        seen.update(kwargs)
        return await _cat_child(kwargs["env"])

    from motet.core.mcp.proxy import rootfs_stdio

    monkeypatch.setattr(rootfs_stdio, "start_mcp_stdio_in_root", _in_root)
    monkeypatch.setattr(rootfs_stdio, "start_mcp_stdio_rootfs", lambda **k: pytest.fail("no bubblewrap on Docker"))
    server = exec_mod.McpServerLinkServer()
    server.bind_service("weather", "", image_config={"user": "node"})
    pid = await server.spawn({"API_KEY": "k"}, ServerCommand.from_header({"command": "node", "args": ["s.js"], "working_dir": None}))
    try:
        assert pid > 0 and seen["command"] == "node" and seen["args"] == ["s.js"] and seen["config"] == {"user": "node"}
    finally:
        server.child.terminate()
        await server.child.wait()


# --- a seat that serves its own stream link ---

class _FakeStreamLink:
    made: list = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.service_id, self.instance_key = kwargs["service_id"], kwargs["instance_key"]
        self.routing_prefix = kwargs["routing_prefix"]
        self.proxy = None
        self.started = self.stopped = self.paused = False
        self.resumed_with: list = []
        _FakeStreamLink.made.append(self)

    async def start(self) -> None:
        self.started = True

    async def pause(self) -> None:
        self.paused = True

    async def resume(self, secret: str) -> None:
        self.resumed_with.append(secret)

    async def stop(self) -> None:
        self.stopped = True


@pytest.mark.asyncio
async def test_a_wake_that_names_a_stream_link_starts_it_and_a_snapshot_pauses_and_resumes_it(monkeypatch) -> None:
    from motet.core.seat import mcp_stream_link

    _FakeStreamLink.made = []
    monkeypatch.setattr(mcp_stream_link, "McpStreamLinkServer", _FakeStreamLink)
    seat = exec_mod.McpServerLinkServer("weather")
    seat.secret = "seat-secret"
    seat.seat_id = "mcp_0a1b2c3d4e"
    seat.instance_key = "weather:acme"
    seat.stream_link_wake = {"redis_url": "redis://mcp_0a1b2c3d4e:sl_x@gw:6390/1", "tenant_id": "acme"}

    await seat.listen()

    (link,) = _FakeStreamLink.made
    assert link.started and seat.stream_link is link
    assert {k: link.kwargs[k] for k in ("service_id", "instance_key", "routing_prefix", "secret", "tenant_id")} == {
        "service_id": "weather", "instance_key": "weather:acme", "routing_prefix": "mcp_0a1b2c3d4e",
        "secret": "seat-secret", "tenant_id": "acme"}
    # The link's child is this seat's own spawn, with its stderr left to the proxy.
    spawned: dict = {}

    async def _spawn(env, command, *, drain_stderr=True):
        spawned.update(env=env, drain_stderr=drain_stderr)
        seat.child = "the child"
        return 7

    monkeypatch.setattr(seat, "spawn", _spawn)
    assert await link.kwargs["start_child"]({"A": "1"}, ServerCommand(command="cat")) == "the child"
    assert spawned == {"env": {"A": "1"}, "drain_stderr": False}

    monkeypatch.setenv("MOTET_REDIS_URL", "redis://mcp_0a1b2c3d4e:sl_x@gw:6390/1")

    await seat.quiesce()

    # The link is kept for the next life, paused; the lease in its address is not in the snapshot.
    assert link.paused and not link.stopped and seat.stream_link is link
    assert "MOTET_REDIS_URL" not in os.environ

    seat.secret = "the-next-lifes-secret"
    await seat.listen()

    assert link.resumed_with == ["the-next-lifes-secret"] and _FakeStreamLink.made == [link]


@pytest.mark.asyncio
async def test_a_wake_for_another_instance_keeps_nothing_of_the_link_before(monkeypatch) -> None:
    from motet.core.seat import mcp_stream_link

    _FakeStreamLink.made = []
    monkeypatch.setattr(mcp_stream_link, "McpStreamLinkServer", _FakeStreamLink)
    seat = exec_mod.McpServerLinkServer("weather")
    seat.secret = "seat-secret"
    seat.seat_id = "mcp_0a1b2c3d4e"
    seat.instance_key = "weather:acme"
    seat.stream_link_wake = {"redis_url": "redis://mcp_0a1b2c3d4e:sl_x@gw:6390/1", "tenant_id": "acme"}
    await seat.listen()
    await seat.quiesce()

    seat.instance_key = "weather:globex"
    await seat.listen()

    first, second = _FakeStreamLink.made
    assert first.stopped and not first.resumed_with
    assert second.started and second.instance_key == "weather:globex" and seat.stream_link is second


@pytest.mark.asyncio
async def test_a_wake_without_a_stream_link_starts_none(monkeypatch) -> None:
    from motet.core.seat import mcp_stream_link

    _FakeStreamLink.made = []
    monkeypatch.setattr(mcp_stream_link, "McpStreamLinkServer", _FakeStreamLink)
    seat = exec_mod.McpServerLinkServer("weather")

    await seat.listen()
    await seat.quiesce()

    assert _FakeStreamLink.made == [] and seat.stream_link is None


@pytest.mark.asyncio
async def test_a_stream_links_http_server_must_listen_on_the_seats_loopback(monkeypatch) -> None:
    from motet.core.seat import mcp_stream_link

    _FakeStreamLink.made = []
    monkeypatch.setattr(mcp_stream_link, "McpStreamLinkServer", _FakeStreamLink)
    seat = exec_mod.McpServerLinkServer("everything")
    seat.secret = "seat-secret"
    seat.seat_id = "mcp_0a1b2c3d4e"
    seat.instance_key = "everything:acme"
    seat.stream_link_wake = {"redis_url": "redis://mcp_0a1b2c3d4e:sl_x@gw:6390/1", "tenant_id": "acme"}
    await seat.listen()
    (link,) = _FakeStreamLink.made
    spawned: list = []

    async def _spawn(env, command, *, drain_stderr=True):
        spawned.append(command.command)
        return 7

    monkeypatch.setattr(seat, "spawn", _spawn)

    with pytest.raises(RuntimeError, match="loopback"):
        await link.kwargs["start_child"]({}, ServerCommand(command="srv"), http_url="http://10.0.0.9:3301/mcp")
    assert spawned == []  # refused before anything starts

    monkeypatch.setattr(exec_mod, "_wait_for_listen", lambda port, timeout: _never_listens())
    with pytest.raises(RuntimeError, match="did not listen on 3301"):
        await link.kwargs["start_child"]({}, ServerCommand(command="srv"), http_url="http://127.0.0.1:3301/mcp")
    assert spawned == ["srv"]


async def _never_listens() -> bool:
    return False


@pytest.mark.asyncio
async def test_a_seat_whose_stream_link_does_not_start_never_says_it_serves(monkeypatch, capsys) -> None:
    from motet.core.seat import mcp_stream_link

    class _Refused(_FakeStreamLink):
        async def start(self) -> None:
            raise PermissionError("key is outside the seat's stream link")

    _FakeStreamLink.made = []
    monkeypatch.setattr(mcp_stream_link, "McpStreamLinkServer", _Refused)
    seat = exec_mod.McpServerLinkServer("weather")
    seat.secret = "seat-secret"
    seat.seat_id = "mcp_0a1b2c3d4e"
    seat.instance_key = "weather:acme"
    seat.stream_link_wake = {"redis_url": "redis://mcp_0a1b2c3d4e:sl_x@gw:6390/1", "tenant_id": "acme"}

    with pytest.raises(PermissionError):
        await seat.listen()

    out = capsys.readouterr().out
    assert "MCP_SERVER_STREAM_LINK_FAILED" in out and "MCP_SERVER_SERVING" not in out and seat.stream_link is None
