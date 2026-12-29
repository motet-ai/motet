"""
Motet - Workspace turn tests: which requests wait for which, a call's time limit, and what is replaced in one step

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    How the workspace link server takes requests that arrive while others
    run. Covered: a file or process request of another lane is answered
    while a command runs, one of the same lane waits; commands run one at a
    time and say how long they waited; a command whose turn comes after its
    call's time limit never runs, and one still running then is stopped; a
    request that would change the access a running command has, or start a
    process beside a command given a secret, waits for it, and newer values
    of the same access do not; a quiesce while a command runs leaves the
    turn free; a person's credentials are built before they replace the
    held ones, and the held set is left alone; a request that waits for the
    set-up hears ``waiting`` and is late or dropped as at any turn, so a
    quiesce leaves nothing held, entered or started after it; a process
    start keeps the set-up until its process runs; a call's limit is what
    is left of it when the request is sent; the lane and time limit a
    worker sends come from the running command, seen through a real
    ``core.tool_execution`` of ``core.code_shell``; and the shells say when
    the call's limit stopped a command.

Dependencies:
    - motet.core.seat.workspace_server, workspace_egress: the server and a Firecracker workspace's proxy
    - motet.core.execution.workspace_seat_client: request_turn and WorkspaceSeat, the worker's side

Usage:
    pytest tests/unit/seat/test_workspace_turns.py -q
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

from motet.core.seat import workspace_egress as egress
from motet.core.seat import workspace_server as ws

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")

Connection = Tuple[asyncio.StreamReader, asyncio.StreamWriter]


class _Holding(ws.CallNetworks):
    """Networks with a proxy that takes any credentials, for the turns around them."""

    def hold(self, upstreams: Optional[List[Dict[str, Any]]], intercepts: Optional[Dict[str, Any]] = None) -> bool:
        return True


class _Seat:
    """One workspace server on a loopback port, and its owner's side of the link."""

    def __init__(self, root: Path, networks: Optional[ws.CallNetworks] = None) -> None:
        self.root = root
        self.lines: List[str] = []
        self.server = ws.WorkspaceLinkServer(launcher=ws.plain_launcher, env=ws.plain_env, log=self.lines.append,
                                             root=str(root), port=0, networks=networks)

    async def __aenter__(self) -> "_Seat":
        await self.server.listen()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.server.quiesce()
        self.server.server.close()

    async def send(self, header: Dict[str, Any], files: Tuple[Tuple[str, bytes], ...] = ()) -> Connection:
        port = self.server.server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(json.dumps(header).encode() + b"\n")
        for path, content in files:
            writer.write(json.dumps({"type": "file", "path": path, "size": len(content)}).encode() + b"\n" + content)
        writer.write(b'{"type": "run"}\n')
        await writer.drain()
        return reader, writer

    def command(self, script: str, **header: Any) -> "asyncio.Task[Dict[str, Any]]":
        request = {"type": "exec", "argv": ["sh", "-c", script], "cwd": str(self.root), "timeout": 30, **header}

        async def run() -> Dict[str, Any]:
            return await answer(await self.send(request))

        return asyncio.ensure_future(run())

    async def ask(self, header: Dict[str, Any], files: Tuple[Tuple[str, bytes], ...] = ()) -> Dict[str, Any]:
        return await answer(await self.send(header, files))

    async def appears(self, name: str) -> None:
        async def poll() -> None:
            while not (self.root / name).exists():
                await asyncio.sleep(0.02)

        await asyncio.wait_for(poll(), 10)


async def answer(connection: Connection) -> Dict[str, Any]:
    """The answer line, after any ``waiting`` ones; a result's frames are read to ``done``."""
    reader, writer = connection
    while True:
        line = json.loads(await asyncio.wait_for(reader.readline(), 20))
        if line["type"] in ("waiting", "output"):
            continue
        if line["type"] == "result":
            while True:
                frame = json.loads(await asyncio.wait_for(reader.readline(), 20))
                if frame["type"] == "done":
                    break
                await reader.readexactly(frame["size"])
        writer.close()
        return line


def test_another_lanes_file_and_process_requests_do_not_wait_for_a_command(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("here\n")

    async def scenario() -> None:
        async with _Seat(tmp_path) as seat:
            running = seat.command("touch started; sleep 3", lane="parent")
            await seat.appears("started")
            read = await seat.ask({"type": "read", "paths": [str(tmp_path / "notes.txt")], "lane": "child"})
            wrote = await seat.ask({"type": "write", "lane": "child"}, ((str(tmp_path / "made.txt"), b"x"),))
            listed = await seat.ask({"type": "process", "action": "list", "lane": "child"})
            unlaned = await seat.ask({"type": "read", "paths": [str(tmp_path / "made.txt")]})
            assert not running.done()
            assert [a["type"] for a in (read, wrote, listed, unlaned)] == ["result"] * 4
            assert (await running)["exit_code"] == 0

    asyncio.run(scenario())


def test_one_lanes_requests_run_one_at_a_time(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _Seat(tmp_path) as seat:
            running = seat.command("touch started; sleep 1; echo made > later", lane="parent")
            await seat.appears("started")
            read = await seat.ask({"type": "read", "paths": [str(tmp_path / "later")], "lane": "parent"})
            assert read["missing"] == [] and running.done()
            assert seat.server._lanes == {}

    asyncio.run(scenario())


def test_commands_of_two_lanes_take_turns_and_say_how_long_they_waited(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _Seat(tmp_path) as seat:
            first = seat.command("echo first >> order; touch started; sleep 1; echo first-end >> order", lane="a")
            await seat.appears("started")
            second = seat.command("echo second >> order", lane="b")
            one, two = await first, await second
            assert (tmp_path / "order").read_text().split() == ["first", "first-end", "second"]
            assert one["waited_s"] == 0 and two["waited_s"] >= 0.5 and two["waited_own_s"] == 0
            logged = [line for line in seat.lines if line.startswith("WORKSPACE_COMMAND ")]
            assert len(logged) == 2 and "outcome=ran waited_s=0.000" in logged[0]
            assert f"waited_s={two['waited_s']:.3f}" in logged[1]
            assert logged[0].split()[1] != logged[1].split()[1]  # the two lanes

    asyncio.run(scenario())


@pytest.mark.parametrize("lane", ["a", "b"])
def test_a_command_whose_turn_comes_after_its_calls_limit_never_runs(tmp_path: Path, lane: str) -> None:
    """Behind its own lane's command (``a``) or another's (``b``)."""

    async def scenario() -> None:
        async with _Seat(tmp_path) as seat:
            running = seat.command("touch started; sleep 2", lane="a")
            await seat.appears("started")
            late = await seat.command("touch ran-late", lane=lane, limit_s=0.5)
            assert not running.done()
            assert late["type"] == "error" and late["not_started"] is True and "has not run" in late["message"]
            assert late["waited_own_s" if lane == "a" else "waited_s"] >= 0.4
            await running
            await asyncio.sleep(0.3)
            assert not (tmp_path / "ran-late").exists()
            assert any("outcome=not_started" in line for line in seat.lines)

    asyncio.run(scenario())


def test_a_running_command_is_stopped_when_its_calls_limit_ends(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _Seat(tmp_path) as seat:
            stopped = await seat.command("sleep 3; touch ran-late", lane="a", limit_s=0.5)
            assert stopped["timed_out"] is True and stopped["stopped_at_call_limit"] is True
            own = await seat.command("sleep 3", lane="a", limit_s=20, timeout=0.5)
            assert own["timed_out"] is True and "stopped_at_call_limit" not in own
            await asyncio.sleep(3)
            assert not (tmp_path / "ran-late").exists()

    asyncio.run(scenario())


class _Recording(ws.CallNetworks):
    """Networks with a proxy, recording in order whose credentials were held and whose were in force at an entry."""

    def __init__(self) -> None:
        self.events: List[Tuple[str, str]] = []

    def hold(self, upstreams: Optional[List[Dict[str, Any]]], intercepts: Optional[Dict[str, Any]] = None) -> bool:
        if intercepts is not None:
            self.held_id = ws.hold_of(intercepts)
            self.events.append(("hold", self.held_id))
        return True

    async def enter(self, policy: Optional[Dict[str, Any]]) -> ws.CallNetwork:
        self.events.append(("enter", self.held_id))
        return ws.CallNetwork()


async def _until(true: Any) -> None:
    async def poll() -> None:
        while not true():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 10)


@pytest.mark.parametrize("header", [{"type": "exec", "argv": ["true"]}, {"type": "process", "action": "list"}])
def test_a_quiesce_while_a_request_waits_for_the_set_up_leaves_no_credentials_held(tmp_path: Path, header: Any) -> None:
    async def scenario() -> None:
        networks = _Recording()
        async with _Seat(tmp_path, networks) as seat:
            server = seat.server
            await server._setup.acquire()  # another request starts a process
            reader, writer = await seat.send({**header, "lane": "b", "intercepts": _entries()})
            await _until(lambda: server._setup._waiters)
            await server.quiesce()
            server._setup.release()
            assert await asyncio.wait_for(reader.read(), 5) == b""  # dropped with the waiting ones
            await _until(lambda: not server._setup.locked() and not server._commands.locked())
            assert networks.events == []
            writer.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("header", [
    {"type": "exec", "argv": ["touch", "ran"]}, {"type": "process", "action": "start", "name": "web", "argv": ["touch", "ran"]},
])
def test_a_quiesce_while_files_are_placed_enters_no_network_and_starts_nothing(tmp_path: Path, header: Any) -> None:
    async def scenario() -> None:
        networks = _Recording()
        async with _Seat(tmp_path, networks) as seat:
            with ws._PLACING:  # the placement waits on its thread
                _reader, writer = await seat.send({**header, "cwd": str(tmp_path)}, (("f.txt", b"x"),))
                await _until(lambda: seat.server._file_work)
                pausing = asyncio.ensure_future(seat.server.quiesce())
                await _until(lambda: seat.server.paused)
            await asyncio.wait_for(pausing, 5)
            await asyncio.sleep(0.1)
            assert networks.events == [] and not seat.server.processes.entries
            assert not (tmp_path / "ran").exists() and not seat.server._setup.locked()
            writer.close()

    asyncio.run(scenario())


def test_a_read_that_waits_for_its_process_holds_up_no_other_lanes_request(tmp_path: Path) -> None:
    """An agent waits for a command it started as a process; the others' file and process requests go on."""
    (tmp_path / "notes.txt").write_text("here\n")

    async def scenario() -> None:
        async with _Seat(tmp_path) as seat:
            start = {"type": "process", "action": "start", "name": "job", "cwd": str(tmp_path), "lane": "a",
                     "argv": ["sh", "-c", "echo one; sleep 1.5; echo two; exit 3"], "ready_text": "one"}
            assert (await seat.ask(start))["ready"] is True
            to_end = asyncio.ensure_future(seat.ask(
                {"type": "process", "action": "read", "name": "job", "lane": "a", "until_exit": True,
                 "wait_seconds": 20}))
            for_output = asyncio.ensure_future(seat.ask(
                {"type": "process", "action": "read", "name": "job", "lane": "c", "offset": 4, "wait_seconds": 20}))
            await asyncio.sleep(0.3)  # both reads wait now
            began = asyncio.get_running_loop().time()
            listed = await seat.ask({"type": "process", "action": "list", "lane": "b"})
            read = await seat.ask({"type": "read", "paths": [str(tmp_path / "notes.txt")], "lane": "b"})
            assert asyncio.get_running_loop().time() - began < 1 and not to_end.done() and not for_output.done()
            assert [p["state"] for p in listed["processes"]] == ["running"] and read["type"] == "result"
            mine = seat.ask({"type": "process", "action": "list", "lane": "a"})  # its own lane's next request waits
            ended, output, own = await asyncio.gather(to_end, for_output, mine)
            assert ended["process"]["state"] == "exited" and ended["process"]["exit_code"] == 3
            assert ended["output"]["text"] == "one\ntwo\n" and output["output"]["text"] == "two\n"
            assert [p["state"] for p in own["processes"]] == ["exited"]
            assert not seat.server._requests.locked()

    asyncio.run(scenario())


def test_waiting_for_the_set_up_is_told_and_ends_with_the_calls_limit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(ws._link, "LINK_WAIT_NOTICE_S", 0.05)

    async def scenario() -> None:
        async with _Seat(tmp_path) as seat:
            await seat.server._setup.acquire()  # a restarted workspace waits for its processes to be ready
            late = await seat.command("touch ran-late", lane="a", limit_s=0.3)
            assert late["not_started"] is True
            reader, writer = await seat.send({"type": "process", "action": "list", "lane": "b"})
            assert json.loads(await asyncio.wait_for(reader.readline(), 5)) == {"type": "waiting"}
            seat.server._setup.release()
            assert (await answer((reader, writer)))["processes"] == []
            assert not (tmp_path / "ran-late").exists()

    asyncio.run(scenario())


def test_a_process_starts_with_the_credentials_its_own_request_brought(tmp_path: Path) -> None:
    async def scenario() -> None:
        networks = _Recording()
        async with _Seat(tmp_path, networks) as seat:
            start = {"type": "process", "action": "start", "name": "web", "argv": ["sleep", "5"], "cwd": str(tmp_path),
                     "lane": "a", "ready_text": "never", "ready_timeout": 1, "intercepts": {**_entries(), "hold": "mine"}}
            with ws._PLACING:
                started = asyncio.ensure_future(seat.ask(start, (("f.txt", b"x"),)))
                await _until(lambda: seat.server._file_work)
                other = seat.command("true", lane="b", intercepts={"authority": "", "credentials": [], "hold": "other"})
                await _until(lambda: seat.server._setup._waiters)
            assert (await other)["exit_code"] == 0
            assert not started.done()  # the start's readiness wait holds nothing up
            assert networks.events == [("hold", "mine"), ("enter", "mine"), ("hold", "other"), ("enter", "other")]
            assert (await started)["ready"] is False
            await seat.ask({"type": "process", "action": "stop", "name": "web", "grace_seconds": 0})

    asyncio.run(scenario())


def test_a_start_that_is_refused_frees_the_set_up(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _Seat(tmp_path) as seat:
            refused = await seat.ask({"type": "process", "action": "start", "name": "web", "argv": []})
            assert refused == {"type": "error", "message": "empty argv"} and not seat.server._setup.locked()

    asyncio.run(scenario())


def _entries(level: str = "read", value: str = "v1", *, refresh: bool = False) -> Dict[str, Any]:
    rows = [{"name": "github", "entry": "github", "access": level, "value": value}]
    return {"authority": "CERTIFICATE", "credentials": rows, **({ws.REFRESH_KEY: True} if refresh else {})}


def test_a_request_that_changes_access_waits_for_the_running_command(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _Seat(tmp_path, _Holding()) as seat:
            running = seat.command("touch started; sleep 2", lane="a", intercepts=_entries())
            await seat.appears("started")
            target = str(tmp_path / "f")
            for same in (_entries(value="newer"), _entries("write", refresh=True)):
                wrote = await seat.ask({"type": "write", "lane": "b", "intercepts": same}, ((target, b"1"),))
                assert wrote["type"] == "result" and not running.done()
            changed = await seat.ask({"type": "write", "lane": "b", "intercepts": _entries("write")}, ((target, b"2"),))
            assert changed["type"] == "result" and running.done()

    asyncio.run(scenario())


def test_starting_or_feeding_a_process_waits_for_a_command_given_a_secret(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = _Seat(tmp_path).server
        assert not server._must_follow("process", {"action": "start"}, {})  # nothing runs
        async with server._commands:
            assert not server._must_follow("process", {"action": "start"}, {})
            server._secret_command = True
            assert server._must_follow("process", {"action": "start"}, {})
            assert server._must_follow("process", {"action": "write"}, {})
            assert not server._must_follow("process", {"action": "list"}, {})
            assert not server._must_follow("write", {}, {})

    asyncio.run(scenario())


def test_the_access_a_request_brings_leaves_out_values_and_says_when_there_is_none() -> None:
    header = {"type": "exec", "intercepts": _entries(), "upstreams": [{"name": "deepl", "value": "k"}],
              "network": {"mode": "hosts", "hosts": ["b.example", "a.example"]}}
    access = ws.request_access(header)
    assert access["upstreams"] == ("deepl",) and access["network"] == ("hosts", ("a.example", "b.example"))
    assert ws.request_access({"intercepts": _entries(value="other")})["entries"] == access["entries"]
    assert ws.request_access({"intercepts": _entries(value="")})["entries"] != access["entries"]  # its hosts answer 403
    assert ws.request_access({"intercepts": _entries("write")})["entries"] != access["entries"]
    assert ws.request_access({"intercepts": _entries(refresh=True)}) == {}
    assert ws.request_access({"type": "read"}) == {}


def test_a_quiesce_while_a_command_runs_leaves_the_turn_free(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _Seat(tmp_path) as seat:
            running = seat.command("touch started; sleep 1", lane="a")
            await seat.appears("started")
            await seat.server.quiesce()
            await seat.server.listen()
            after = await asyncio.wait_for(seat.command("true", lane="b"), 10)
            assert after["exit_code"] == 0
            running.cancel()

    asyncio.run(scenario())


def test_a_persons_credentials_are_built_before_they_replace_the_held_ones(monkeypatch, tmp_path: Path) -> None:
    from tests.unit.seat.test_workspace_intercepts import _image_root, _intercepts

    networks = egress.NamespaceEgress(str(tmp_path / "run"), image_root=_image_root(str(tmp_path)))
    first = _intercepts()
    networks.hold(None, first)
    held = networks.proxy.intercepts
    networks.hold(None, first)
    assert networks.proxy.intercepts is held  # the same set is left alone

    build, still_held = egress.parse_intercepts, []

    def watched(rows: Any, **kwargs: Any) -> Any:
        still_held.append(networks.proxy.intercepts is held)
        return build(rows, **kwargs)

    monkeypatch.setattr(egress, "parse_intercepts", watched)
    networks.hold(None, _intercepts("renewed"))
    assert still_held == [True] and networks.proxy.intercepts is not held and networks.proxy.intercepts
    networks.hold(None, {"authority": "", "credentials": []})
    networks.hold(None, first)  # held again after it was dropped
    assert networks.proxy.intercepts


def test_a_calls_limit_is_what_is_left_of_it_when_the_request_is_sent(tmp_path: Path, monkeypatch) -> None:
    """The workspace takes a while to start, and its first link has gone stale."""
    from motet.core.execution import workspace_seat_client as client

    seen: List[float] = []

    class _Server(ws.WorkspaceLinkServer):
        async def dispatch(self, kind: Any, header: Dict[str, Any], reader: Any, writer: Any) -> None:
            seen.append(header[ws.LIMIT_KEY])
            await super().dispatch(kind, header, reader, writer)

    async def scenario() -> None:
        server = _Server(launcher=ws.plain_launcher, env=ws.plain_env, log=lambda _line: None, root=str(tmp_path), port=0)
        server.secret = "life"
        await server.listen()
        link = {"host": "127.0.0.1", "port": server.server.sockets[0].getsockname()[1], "secret": "life",
                "proof": "tls-psk", "seat_id": "workspace_t", "tenant_id": "acme", "workspace_key": "k"}
        links = [{**link, "secret": "an earlier life"}, link]

        def resolve(**_scope: Any) -> Dict[str, Any]:
            time.sleep(0.4)
            return links.pop(0)

        broker = SimpleNamespace(resolve=resolve, forget=lambda _key: None)
        monkeypatch.setattr(client, "get_workspace_seat_broker", lambda: broker)
        monkeypatch.setattr(client, "note_usage", lambda *a, **kw: None)
        monkeypatch.setattr(client, "request_turn", lambda kind: {ws.LANE_KEY: "a", ws.LIMIT_KEY: 10.0})
        seat = client.WorkspaceSeat({})
        header = {"type": "exec", "argv": ["true"], "cwd": str(tmp_path), "timeout": 5}
        _link, answered, _files = await asyncio.to_thread(seat.exchange, header, (), timeout_s=10)
        assert answered["exit_code"] == 0
        await server.quiesce()
        server.server.close()

    asyncio.run(scenario())
    assert len(seen) == 1 and 5.0 < seen[0] <= 9.2


def test_the_lane_and_time_limit_a_request_carries_come_from_the_running_command(monkeypatch) -> None:
    from motet.core.commands.command_data_classes import ToolExecutionData
    from motet.core.commands.context import core
    from motet.core.execution.workspace_seat_client import BACKGROUND_CALL_KEY, request_turn

    command = SimpleNamespace(data=ToolExecutionData(tool_name="core.code_shell", parameters={}),
                              distributed_context=SimpleNamespace(timeout_seconds=100), distribution_started_at=None)
    motet = SimpleNamespace(_command=command, conversation_id="c1", metadata={})
    monkeypatch.setattr(core, "get_motet_context_optional", lambda: motet)
    assert request_turn("exec") == {"lane": "c1", "limit_s": 98.0}
    assert request_turn("read") == {"lane": "c1"}
    motet.metadata[BACKGROUND_CALL_KEY] = "call_9"
    assert request_turn("write") == {"lane": "c1:call_9"}
    command.data = SimpleNamespace()  # a command that is no tool call: a preview the person opens
    assert request_turn("preview") == {}
    monkeypatch.setattr(core, "get_motet_context_optional", lambda: None)
    assert request_turn("exec") == {}


@pytest.mark.parametrize("skill,process", [(False, "core__code_process"), (True, "core__skill_process")])
def test_the_agent_is_told_when_its_calls_limit_stopped_the_command(skill: bool, process: str) -> None:
    from motet.core.execution.models import ExecutionResult
    from motet.core.tools.builtin import shell_common

    result = {"process_status": "timed_out", "returncode": -1, "stdout": ""}
    stopped = ExecutionResult(exit_code=-1, timed_out=True, stopped_at_call_limit=True, waited_s=12.4)
    told = shell_common._lead(result, stopped, skill=skill)
    assert list(told)[:3] == ["process_status", "returncode", "timeout_note"]
    assert "waited 12 s" in told["timeout_note"] and process in told["timeout_note"]
    own = ExecutionResult(exit_code=-1, timed_out=True)
    assert "timeout_note" not in shell_common._lead(result, own, skill=skill)


@pytest.mark.parametrize("metadata,lane", [({}, "conv-lane"), ({"workspace_background_call": "call_1"}, "conv-lane:call_1")])
def test_a_real_tool_call_of_the_shell_sends_its_lane_and_time_limit(
    monkeypatch, metadata: Dict[str, str], lane: str,
) -> None:
    from motet.core.commands.builtin.tool import tool_execution
    from motet.core.commands.command_data_classes import ToolExecutionData
    from motet.core.execution import workspace_seat_client as client
    from motet.core.memory.inmemory import InMemoryStore
    from motet.core.memory.manager import MemoryManager
    from motet.core.tools.builtin.code_shell import register as register_code_shell
    from motet.core.tools.registry import ToolRegistry

    sent: List[Dict[str, Any]] = []

    def seat_answers(scope, header, files, until, **_kwargs):
        sent.append({**header, "left": until - time.monotonic()})
        return ({"seat_id": "workspace_test"}, {"type": "result", "exit_code": 0, "stdout": "hi\n"}, [])

    monkeypatch.setattr(client, "_linked_exchange", seat_answers)
    command = tool_execution(
        task_id="t-lane", conversation_id="conv-lane", tenant_id="acme", principal_id="u1", project_id="default",
        data=ToolExecutionData(tool_name="core.code_shell", parameters={"command": "echo hi"}), metadata=metadata,
        timeout_seconds=120,
    )
    registry = ToolRegistry()
    register_code_shell(registry)
    memory = MemoryManager(SimpleNamespace(memory=InMemoryStore(), config=None, vector=None))
    stack = SimpleNamespace(config=None, tool_registry=registry, memory_manager=memory)
    answer = command.execute({"stack": stack, "memory_manager": memory, "tool_registry": registry})
    assert [h["type"] for h in sent] == ["exec"], answer
    assert sent[0]["lane"] == lane and 0 < sent[0]["left"] <= 118
