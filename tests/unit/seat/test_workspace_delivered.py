"""
Motet - Workspace delivered secrets tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    A skill's own secret with ``delivery: env | file`` is given to one
    ``exec`` of its workspace and to nothing else. Against the real link
    server on a loopback port with the plain launcher (a Docker
    workspace's): an ``env`` secret is a variable of that call only; a
    ``file`` secret is a file written for that call whose path the variable
    names, gone when the call ends, on success, failure and timeout alike;
    the next call sees neither; a managed process's ``start`` (or any other
    request) that carries one is refused with the cause and keeps nothing;
    the proxy's and the CA's variables cannot be replaced by one; a quiesce
    kills a call that holds one and removes every file before the snapshot.
    A guest's server binds each file into the call's view instead
    (``bind_root``). The Docker gate passes ``delivered`` on from a header
    that came over its proven link, and a gate with no secret (no owner
    proved itself) drops it.

Dependencies:
    - motet.core.seat.workspace_server: WorkspaceLinkServer, plain_launcher, plain_env
    - motet_sdk.process.delivered: DeliveredFiles with a test directory taken as memory
    - motet.core.seat.workspace_gate: WorkspaceGate.take_credentials

Usage:
    pytest tests/unit/seat/test_workspace_delivered.py -q

Notes:
    - ``DeliveredFiles(..., in_memory=lambda _p: True)`` stands in for a
      ``tmpfs``; the module's own tests cover the refusal of a disk.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from motet.core.seat.link import client_context
from motet.core.seat import workspace_server as ws
from motet_sdk.process.delivered import DeliveredFiles

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")

DB = {"name": "db_password", "delivery": "env", "env": "PGPASSWORD", "value": "pg-secret-0123456789"}
KEY = {"name": "gcp_sa", "delivery": "file", "env": "GOOGLE_APPLICATION_CREDENTIALS",
       "value": '{"private_key": "-----BEGIN KEY-----abcdef0123456789"}'}


def _server(tmp_path: Path, **kwargs: Any) -> Tuple[ws.WorkspaceLinkServer, Path]:
    root, place = tmp_path / "scratch", tmp_path / "shm"
    root.mkdir()
    launcher = kwargs.pop("launcher", ws.plain_launcher)
    files = DeliveredFiles(str(place), in_memory=lambda _p: True, **kwargs)
    server = ws.WorkspaceLinkServer(launcher=launcher, env=ws.plain_env,
                                    log=lambda _m: None, root=str(root), port=0, delivered_files=files)
    return server, place


async def _call(port: int, header: Dict[str, Any]) -> Dict[str, Any]:
    """One request as the owner sends it: the link's proof keyed on ``header["secret"]`` (none: plaintext), then
    the header without it. A wrong secret raises at the handshake: nothing is sent."""
    header = dict(header)
    secret = header.pop("secret", "")
    tls = client_context(secret) if secret else None
    reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=tls)
    writer.write(json.dumps(header).encode() + b"\n")
    writer.write(b'{"type": "run"}\n')
    await writer.drain()
    answer = json.loads(await reader.readline())
    if answer.get("type") == "result":
        while json.loads(await reader.readline())["type"] != "done":
            pass
    writer.close()
    return answer


def _exec(script: str, **extra: Any) -> Dict[str, Any]:
    return {"type": "exec", "argv": ["sh", "-c", script], "cwd": ".", "timeout": 10, "max_output_bytes": 10_000,
            **extra}


def _left(place: Path) -> List[str]:
    return sorted(str(p.relative_to(place)) for p in place.rglob("*")) if place.exists() else []


def test_an_env_secret_is_a_variable_of_that_call_only(tmp_path: Path) -> None:
    async def scenario() -> Tuple[Dict[str, Any], Dict[str, Any]]:
        server, _place = _server(tmp_path)
        await server.listen()
        port = server.server.sockets[0].getsockname()[1]
        first = await _call(port, _exec('printf "%s" "$PGPASSWORD"', delivered=[DB]))
        second = await _call(port, _exec('printf "[%s]" "${PGPASSWORD:-}"'))
        server.server.close()
        return first, second

    first, second = asyncio.run(scenario())
    assert first["type"] == "result" and first["stdout"] == DB["value"]  # the seat hands it over as given
    assert second["stdout"] == "[]"  # the next call has no trace of it


def test_a_request_a_quiesce_overtakes_runs_nothing_and_keeps_no_value_after_the_cleanup(tmp_path: Path) -> None:
    """The review's race: a request taken just before a quiesce must not re-hold credentials or write delivered
    files after the quiesce dropped them (they would be in the memory snapshot)."""
    launched: List[Any] = []
    held: List[str] = []

    class _Networks(ws.CallNetworks):
        def hold(self, upstreams: Any = None, intercepts: Any = None) -> bool:
            held.append("hold" if intercepts else "none")
            return True

        async def close(self) -> None:
            held.append("close")

    def launcher(cmd: List[str], **kwargs: Any) -> List[str]:
        launched.append(cmd)
        return list(cmd)

    async def scenario() -> Tuple[Any, List[str]]:
        server, place = _server(tmp_path, launcher=launcher)
        server.networks = server.processes.networks = _Networks()
        server.secret = "s3"
        await server.listen()
        port = server.server.sockets[0].getsockname()[1]
        real_recover = server.processes.recover

        async def recover_then_quiesce() -> None:  # the request is taken; the host's hibernate arrives now
            await real_recover()
            await server.quiesce()

        server.processes.recover = recover_then_quiesce  # type: ignore[method-assign]
        try:
            answer = await _call(port, {**_exec("echo ran", delivered=[KEY]), "secret": "s3",
                                        "intercepts": {"authority": "", "credentials": []}})
        except (ConnectionError, OSError, ValueError) as exc:
            answer = exc
        await asyncio.sleep(0.05)
        await server.shutdown()
        return answer, _left(place)

    answer, left = asyncio.run(scenario())
    assert launched == [] and left == []  # nothing ran, no delivered file was written
    assert held == ["hold", "close"]  # nothing held again after the quiesce dropped it
    assert not isinstance(answer, dict) or answer.get("type") == "error"


def test_a_file_secret_is_written_for_the_call_and_removed_when_it_ends(tmp_path: Path) -> None:
    async def scenario() -> Tuple[Dict[str, Any], ...]:
        server, place = _server(tmp_path)
        await server.listen()
        port = server.server.sockets[0].getsockname()[1]
        ran = await _call(port, _exec('cat "$GOOGLE_APPLICATION_CREDENTIALS"; echo; '
                                      'stat -c %a "$GOOGLE_APPLICATION_CREDENTIALS" 2>/dev/null '
                                      '|| stat -f %Lp "$GOOGLE_APPLICATION_CREDENTIALS"; '
                                      'echo "$GOOGLE_APPLICATION_CREDENTIALS"', delivered=[KEY, DB]))
        after = _left(place)
        failed = await _call(port, _exec('test -f "$GOOGLE_APPLICATION_CREDENTIALS"; exit 7', delivered=[KEY]))
        after_failed = _left(place)
        timed = await _call(port, {**_exec("sleep 30", delivered=[KEY]), "timeout": 0.5})
        after_timeout = _left(place)
        server.server.close()
        return ran, after, failed, after_failed, timed, after_timeout

    ran, after, failed, after_failed, timed, after_timeout = asyncio.run(scenario())
    content, mode, path = ran["stdout"].splitlines()
    assert content == KEY["value"] and mode == "600"
    assert path.startswith(str(tmp_path / "shm") + "/") and path.endswith("/gcp_sa")  # a directory of the call's own
    assert not str(path).startswith(str(tmp_path / "scratch"))  # never on the volume a snapshot keeps
    assert after == [] and failed["exit_code"] == 7 and after_failed == []
    assert timed["timed_out"] is True and after_timeout == []


def test_a_request_other_than_an_exec_that_carries_one_is_refused_and_keeps_nothing(tmp_path: Path) -> None:
    async def scenario() -> List[Dict[str, Any]]:
        server, place = _server(tmp_path)
        await server.listen()
        port = server.server.sockets[0].getsockname()[1]
        answers = [
            await _call(port, {"type": "process", "action": "start", "name": "web", "argv": ["sleep", "5"],
                               "delivered": [KEY]}),
            await _call(port, {"type": "read", "paths": ["a.txt"], "delivered": [DB]}),
            await _call(port, {"type": "process", "action": "list"}),
        ]
        assert _left(place) == []
        server.server.close()
        return answers

    start, read, listed = asyncio.run(scenario())
    assert start["type"] == "error" and "one exec only" in start["message"] and "managed process" in start["message"]
    assert read["type"] == "error" and "one exec only" in read["message"]
    assert listed["type"] == "result" and listed["processes"] == []  # the refused start started nothing


def test_one_that_cannot_be_given_is_refused_before_anything_runs(tmp_path: Path) -> None:
    async def scenario() -> List[Dict[str, Any]]:
        server, _place = _server(tmp_path)
        await server.listen()
        port = server.server.sockets[0].getsockname()[1]
        marker = tmp_path / "scratch" / "ran"
        answers = [await _call(port, _exec(f"touch {marker}", delivered=[{**DB, "env": env}]))
                   for env in ("HTTPS_PROXY", "SSL_CERT_FILE", "PATH", "MOTET_UPSTREAM_X", "LD_PRELOAD", "lower")]
        answers.append(await _call(port, _exec(f"touch {marker}", delivered=[{**DB, "delivery": "socket"}])))
        assert not marker.exists()
        server.server.close()
        return answers

    for answer in asyncio.run(scenario()):
        assert answer["type"] == "error" and "credential" in answer["message"]


def test_the_networks_variables_win_over_a_delivered_one(tmp_path: Path) -> None:
    # A call's proxy and certificates are the network's: even a name that slipped past the rule cannot change them.
    async def scenario() -> Dict[str, Any]:
        server, _place = _server(tmp_path)

        class _Net(ws.CallNetworks):
            async def enter(self, policy: Any) -> ws.CallNetwork:
                return ws.CallNetwork(env={"SECRET_PROXY": "the-networks-own"})

        server.networks = _Net()
        given = await server.exec(_exec('printf "%s" "$SECRET_PROXY"'), [], None,
                                  delivered=ws.parse_delivered([{**DB, "env": "SECRET_PROXY"}]))
        return given[0]

    assert asyncio.run(scenario())["stdout"] == "the-networks-own"


def test_a_guest_binds_each_file_into_the_calls_view(tmp_path: Path) -> None:
    seen: List[Dict[str, Any]] = []

    def launcher(cmd: List[str], *, cwd: str, netns: str = "", binds: Any = ()) -> List[str]:
        seen.append({"binds": list(binds), "contents": [Path(source).read_text() for source, _dest in binds]})
        return list(cmd)

    async def scenario() -> Dict[str, Any]:
        server, place = _server(tmp_path, bind_root="/run/motet/secrets", launcher=launcher)
        answer, _outputs = await server.exec(_exec('printf "%s" "$GOOGLE_APPLICATION_CREDENTIALS"'), [], None,
                                             delivered=ws.parse_delivered([KEY]))
        assert _left(place) == []
        return answer

    answer = asyncio.run(scenario())
    assert answer["stdout"] == "/run/motet/secrets/gcp_sa"  # the path inside the call's view
    (source, destination), = seen[0]["binds"]
    assert destination == "/run/motet/secrets/gcp_sa" and seen[0]["contents"] == [KEY["value"]]


def test_a_quiesce_kills_a_call_holding_one_and_removes_every_file_first(tmp_path: Path) -> None:
    async def scenario() -> Tuple[Dict[str, Any], List[str], List[str]]:
        server, place = _server(tmp_path)
        running = asyncio.ensure_future(server.exec(_exec('sleep 30'), [], None,
                                                    delivered=ws.parse_delivered([KEY, DB])))
        for _ in range(200):
            if server.delivered_call is not None:
                break
            await asyncio.sleep(0.01)
        during = _left(place)
        await server.quiesce()
        after = _left(place)
        answer, _outputs = await asyncio.wait_for(running, 10)
        return answer, during, after

    answer, during, after = asyncio.run(scenario())
    assert len(during) == 2 and during[1].endswith("/gcp_sa")  # the call's directory and its file, while it ran
    assert after == []  # gone before the snapshot
    assert answer["exit_code"] != 0 and answer["timed_out"] is False  # killed, not left running with the value


def test_the_gate_passes_delivered_on_only_over_its_proven_link(tmp_path: Path) -> None:
    from motet.core.seat.workspace_gate import WorkspaceGate

    gate = WorkspaceGate({"mode": "hosts", "hosts": ["api.example.com"]}, secret="s3", net_dir=str(tmp_path))
    open_gate = WorkspaceGate({"mode": "hosts", "hosts": ["api.example.com"]}, net_dir=str(tmp_path))
    good = json.loads(gate.take_credentials(json.dumps({"type": "exec", "delivered": [DB]}).encode()))
    bad = json.loads(open_gate.take_credentials(json.dumps({"type": "exec", "delivered": [DB]}).encode()))
    assert good["delivered"] == [DB]  # the one value that reaches the workspace: its scripts receive it by design
    assert "delivered" not in bad
    assert os.listdir(tmp_path) in ([], ["egress.sock"])  # the gate writes nothing of it
