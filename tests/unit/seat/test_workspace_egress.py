"""
Motet - A skill's network in its workspace: the link server's side

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    A request's ``network`` (a skill's policy) decides where its call and
    managed processes run. A workspace whose calls share its network (the
    base ``CallNetworks``) refuses a limited policy with the cause, for an
    exec and a process start alike, and runs ``open`` or none named as
    before. On Firecracker (``NamespaceEgress``) a limited policy enters
    the workspace's namespace with the proxy settings, the proxy holds the
    request's hosts, a call answers the refusals made while it ran, and a
    managed process keeps its policy in its spec. The forwarder start
    reads its ready line; a forwarder that says anything else fails the
    request with what it said. A request's credentialed upstreams go to
    the proxy (Firecracker) or the gate (Docker), never into the call: the
    call gets ``MOTET_UPSTREAM_<NAME>`` and no value, a quiesce drops the
    values, the gate takes them only from a header with the link's secret,
    and a workspace with no proxy refuses them.

Dependencies:
    - motet.core.seat.workspace_server: WorkspaceLinkServer, CallNetworks, plain_launcher
    - motet.core.seat.workspace_egress: NamespaceEgress
    - motet.core.seat.workspace: the Firecracker link server (bubblewrap stubbed)

Usage:
    PYTHONPATH=$PWD/motet-sdk/src pytest tests/unit/seat/test_workspace_egress.py -q

Notes:
    - No namespace is made here: bubblewrap is a stub that runs what
      follows its ``--``, so the forwarder runs in the test's own network.
      The namespace itself is checked on a Firecracker host.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import ssl
import stat
import tempfile
from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet.core.seat.link import client_context
from motet.core.seat import workspace as ws
from motet.core.seat import workspace_egress as egress
from motet.core.seat import workspace_server as server_mod
from motet.core.seat.workspace_server import CallNetwork, CallNetworks, NetworkRefused, proxy_env

DEEPL = {"mode": "hosts", "hosts": ["api.deepl.com"]}


async def _call(port: int, header: Dict[str, Any]) -> Dict[str, Any]:
    """One request as the owner sends it: the link's proof keyed on ``header["secret"]`` (none: plaintext), then
    the header without it. A wrong secret raises at the handshake: nothing is sent."""
    header = dict(header)
    secret = header.pop("secret", "")
    tls = client_context(secret) if secret else None
    reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=tls)
    writer.write(json.dumps(header).encode() + b"\n" + b'{"type": "run"}\n')
    await writer.drain()
    answer = json.loads(await reader.readline())
    writer.close()
    return answer


def test_a_workspace_whose_calls_share_its_network_refuses_a_limited_policy(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("motet.core.seat.link.SEAT_LINK_PORT", 0)

    async def run():
        server = server_mod.WorkspaceLinkServer(launcher=server_mod.plain_launcher, env=server_mod.plain_env,
                                                root=str(tmp_path))
        await server.listen()
        port = server.server.sockets[0].getsockname()[1]
        exec_ = {"type": "exec", "argv": ["true"], "cwd": str(tmp_path), "timeout": 5}
        refused = await _call(port, {**exec_, "network": DEEPL})
        started = await _call(port, {"type": "process", "action": "start", "name": "web", "argv": ["sleep", "5"],
                                     "cwd": str(tmp_path), "network": {"mode": "none", "hosts": []}})
        opened = await _call(port, {**exec_, "network": {"mode": "open", "hosts": []}})
        plain = await _call(port, exec_)
        server.server.close()
        return refused, started, opened, plain

    refused, started, opened, plain = asyncio.run(run())
    assert refused == {"type": "error", "message": "this skill's install allows only api.deepl.com, and this "
                       "workspace cannot limit a call's network, so it runs none of the skill's commands"}
    assert started["type"] == "error" and "allows no network" in started["message"]
    assert opened["exit_code"] == 0 and plain["exit_code"] == 0 and "network_refused" not in plain


class _Networks(CallNetworks):
    """Firecracker's networks, minus the namespace: records what each request entered."""

    def __init__(self) -> None:
        self.entered: List[Any] = []
        self.refusals: List[Dict[str, Any]] = []

    async def enter(self, policy):
        self.entered.append(policy)
        if policy is None or policy.get("mode") == "open":
            return CallNetwork()
        return CallNetwork(netns="/proc/7/ns/net", env=proxy_env(egress.FORWARDER_PORT))

    def refused_since(self, mark: int):
        return self.refusals  # what the proxy refused while the call ran


def test_a_limited_skill_runs_in_its_namespace_behind_the_proxy_and_answers_what_was_refused(
        tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "scratch"
    root.mkdir()
    monkeypatch.setattr(ws, "SCRATCH_ROOT", str(root))
    monkeypatch.setattr("motet.core.seat.link.SEAT_LINK_PORT", 0)
    launched: List[Dict[str, Any]] = []

    def launcher(cmd, *, cwd, netns="", binds=(), bwrap="bwrap", env=None):
        launched.append({"cmd": cmd, "netns": netns})
        # The call's environment is set inside the sandbox (bubblewrap's --setenv); here env -i stands in for it.
        return ["/usr/bin/env", "-i", *[f"{k}={v}" for k, v in (env or {}).items()], *cmd]

    monkeypatch.setattr(ws, "bwrap_argv", launcher)
    monkeypatch.setattr(ws, "child_env", lambda extra=None: {"PATH": "/usr/bin:/bin", **(extra or {})})
    monkeypatch.setattr(ws, "_log", lambda s: None)
    networks = _Networks()
    refusal = {"host": "example.com", "port": 443, "reason": "example.com refused: not one of the hosts allowed here"}

    async def run():
        seat = ws._WorkspaceSeat()
        seat.networks = seat.processes.networks = networks
        seat.secret = "s3"  # a Firecracker workspace seat never listens without one
        await seat.listen()
        port = seat.server.sockets[0].getsockname()[1]
        networks.refusals = [refusal]
        ran = await _call(port, {"type": "exec", "secret": "s3", "argv": ["sh", "-c", "echo $HTTPS_PROXY"], "cwd": str(root),
                                 "timeout": 5, "network": DEEPL})
        started = await _call(port, {"type": "process", "action": "start", "secret": "s3", "name": "web", "argv": ["sleep", "30"],
                                     "cwd": str(root), "network": DEEPL})
        await seat.processes.entries["web"].process.stop(0.1)
        seat.server.close()
        return ran, started

    ran, started = asyncio.run(run())
    assert ran["stdout"] == f"http://127.0.0.1:{egress.FORWARDER_PORT}\n" and ran["network_refused"] == [refusal]
    assert launched[0]["netns"] == "/proc/7/ns/net" and started["type"] == "result"
    # The process kept its policy: a restart on wake enters the same network.
    assert launched[1]["netns"] == "/proc/7/ns/net" and networks.entered == [DEEPL, DEEPL]
    assert json.loads((root / ".motet/processes/state.json").read_text())["processes"][0]["spec"]["network"] == DEEPL


@pytest.fixture
def short_dir():
    path = tempfile.mkdtemp(prefix="mwe", dir="/tmp")  # an AF_UNIX path is at most 104 bytes on macOS
    yield path
    shutil.rmtree(path)


def _stub_bwrap(directory: str) -> str:
    """A bubblewrap that runs what follows its ``--`` in the test's own network."""
    path = os.path.join(directory, "bwrap")
    with open(path, "w") as handle:
        handle.write('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n')
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    return path


def test_the_namespace_holds_the_requests_hosts_and_records_what_the_proxy_refused(short_dir, monkeypatch) -> None:
    monkeypatch.setattr(egress, "FORWARDER_PORT", 0)
    logged: List[str] = []
    networks = egress.NamespaceEgress(os.path.join(short_dir, "run"), bwrap=_stub_bwrap(short_dir), log=logged.append)

    async def run():
        assert await networks.enter(None) == CallNetwork()
        assert await networks.enter({"mode": "open", "hosts": []}) == CallNetwork()
        net = await networks.enter(DEEPL)
        mark = networks.mark()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(networks.proxy.socket_path)
        sock.sendall(b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
        answer = await asyncio.get_running_loop().run_in_executor(None, sock.recv, 4096)
        sock.close()
        refused = networks.refused_since(mark)
        await networks.enter({"mode": "none", "hosts": []})
        hosts = networks.proxy.hosts
        await networks.close()
        networks._forwarder.kill()
        await networks._forwarder.wait()
        return net, answer, refused, hosts

    net, answer, refused, hosts = asyncio.run(run())
    assert net.netns.startswith("/proc/") and net.netns.endswith("/ns/net") and net.env["HTTPS_PROXY"].startswith("http://127.0.0.1:")
    assert answer.startswith(b"HTTP/1.1 403 example.com refused: not one of the hosts allowed here (api.deepl.com)")
    assert refused == [{"host": "example.com", "port": 443,
                        "reason": "example.com refused: not one of the hosts allowed here (api.deepl.com)"}]
    assert hosts == () and not os.path.exists(networks.proxy.socket_path)  # a quiesce closes the proxy's socket
    assert logged[0].startswith("WORKSPACE_EGRESS forwarder pid=")


def test_a_forwarder_that_does_not_start_fails_the_request_with_what_it_said(short_dir) -> None:
    broken = os.path.join(short_dir, "bwrap")
    with open(broken, "w") as handle:
        handle.write("#!/bin/sh\necho 'bwrap: No permissions to create new namespace'\n")
    os.chmod(broken, 0o755)
    networks = egress.NamespaceEgress(os.path.join(short_dir, "run"), bwrap=broken)
    with pytest.raises(NetworkRefused, match="No permissions to create new namespace"):
        asyncio.run(networks.enter(DEEPL))
    networks.proxy.close()
    # A forwarder that dies with a traceback: the refusal carries its last line, not only the first.
    with open(broken, "w") as handle:
        handle.write("#!/bin/sh\necho 'Traceback (most recent call last):'\necho 'OSError: address in use'\n")
    crashed = egress.NamespaceEgress(os.path.join(short_dir, "run2"), bwrap=broken)
    with pytest.raises(NetworkRefused, match="OSError: address in use"):
        asyncio.run(crashed.enter(DEEPL))
    crashed.proxy.close()
    with pytest.raises(NetworkRefused, match="not a network policy"):
        asyncio.run(networks.enter({"mode": "everything"}))


def test_a_gated_docker_workspace_answers_through_its_gate_and_names_what_the_gates_proxy_refused(short_dir) -> None:
    """The gate relays the owner's link to the workspace's socket; a call's refused destination comes back with it."""
    import sys

    from motet.core.seat.workspace_gate import WorkspaceGate

    net_dir = os.path.join(short_dir, "net")
    os.makedirs(net_dir)
    scratch = os.path.join(short_dir, "scratch")
    os.makedirs(scratch)
    probe = ("import socket; s = socket.socket(socket.AF_UNIX); s.connect(%r); "
             "s.sendall(b'CONNECT example.com:443 HTTP/1.1\\r\\n\\r\\n'); print(s.recv(200).split(b'\\r\\n')[0].decode())"
             % os.path.join(net_dir, server_mod.NET_EGRESS_SOCKET))

    async def run():
        gate = WorkspaceGate(DEEPL, net_dir=net_dir, port=0)
        await gate.listen()
        server = server_mod.WorkspaceLinkServer(
            launcher=server_mod.plain_launcher, env=server_mod.plain_env, root=scratch,
            networks=server_mod.GatedNetwork(DEEPL, net_dir), link_socket=os.path.join(net_dir, server_mod.NET_LINK_SOCKET))
        await server.listen()  # behind its gate: no secret, the link on its socket
        port = gate.server.sockets[0].getsockname()[1]
        exec_ = {"type": "exec", "argv": [sys.executable, "-c", probe], "cwd": scratch, "timeout": 10}
        ran = await _call(port, {**exec_, "network": DEEPL})
        other = await _call(port, {**exec_, "network": {"mode": "none", "hosts": []}})
        server.server.close()
        await gate.close()
        return ran, other

    ran, other = asyncio.run(run())
    reason = "example.com refused: not one of the hosts allowed here (api.deepl.com)"
    assert ran["stdout"].strip() == f"HTTP/1.1 403 {reason}"
    assert [(r["host"], r["reason"]) for r in ran["network_refused"]] == [("example.com", reason)]
    # A request for another policy than the one it was made with is refused: the owner ensures it again.
    assert other["type"] == "error" and "made to reach only api.deepl.com" in other["message"]


UPSTREAM = {"name": "deepl", "host": "api.deepl.com", "header": "Authorization", "value": "DeepL-Auth-Key s3cret-key"}


def test_a_workspace_with_no_proxy_refuses_a_skills_credentials(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("motet.core.seat.link.SEAT_LINK_PORT", 0)

    async def run():
        server = server_mod.WorkspaceLinkServer(launcher=server_mod.plain_launcher, env=server_mod.plain_env,
                                                root=str(tmp_path))
        await server.listen()
        port = server.server.sockets[0].getsockname()[1]
        answer = await _call(port, {"type": "exec", "argv": ["true"], "cwd": str(tmp_path), "timeout": 5,
                                    "upstreams": [UPSTREAM]})
        server.server.close()
        return answer

    answer = asyncio.run(run())
    assert answer["type"] == "error" and "has no proxy to add them" in answer["message"]


def test_the_namespace_proxy_holds_a_requests_credentials_and_a_call_gets_only_their_names(short_dir, monkeypatch) -> None:
    monkeypatch.setattr(egress, "FORWARDER_PORT", 18080)
    networks = egress.NamespaceEgress(os.path.join(short_dir, "run"), bwrap=_stub_bwrap(short_dir), log=lambda s: None)

    async def run():
        networks.hold([UPSTREAM])
        net = await networks.enter(DEEPL)
        held = dict(networks.proxy.upstreams)
        networks.hold(None)  # a request with none (a file read) keeps them
        kept = dict(networks.proxy.upstreams)
        await networks.close()
        networks._forwarder.kill()
        await networks._forwarder.wait()
        return net, held, kept

    net, held, kept = asyncio.run(run())
    assert net.env["MOTET_UPSTREAM_DEEPL"] == "http://127.0.0.1:18080/deepl"
    assert "s3cret" not in json.dumps(net.env) and held["deepl"].value == "DeepL-Auth-Key s3cret-key" and kept == held
    # A quiesce drops the values (no secret in a snapshot); the names stay for a process restarted on wake.
    assert networks.proxy.upstreams == {} and networks.upstream_names == ("deepl",)
    with pytest.raises(NetworkRefused, match="is not one lowercase host name"):
        networks.hold([{**UPSTREAM, "host": "10.0.0.5"}])


def test_a_gated_docker_workspaces_gate_takes_the_credentials_and_the_call_sees_only_their_names(short_dir) -> None:
    import sys

    from motet.core.seat.workspace_gate import WorkspaceGate

    net_dir = os.path.join(short_dir, "net")
    os.makedirs(net_dir)
    scratch = os.path.join(short_dir, "scratch")
    os.makedirs(scratch)
    show_env = "import json, os; print(json.dumps(dict(os.environ)))"

    async def run():
        gate = WorkspaceGate(DEEPL, secret="s3", net_dir=net_dir, port=0)
        await gate.listen()
        server = server_mod.WorkspaceLinkServer(
            launcher=server_mod.plain_launcher, env=server_mod.plain_env, root=scratch,
            networks=server_mod.GatedNetwork(DEEPL, net_dir), link_socket=os.path.join(net_dir, server_mod.NET_LINK_SOCKET))
        await server.listen()  # behind its gate: no secret, the link on its socket
        port = gate.server.sockets[0].getsockname()[1]
        exec_ = {"type": "exec", "argv": [sys.executable, "-c", show_env], "cwd": scratch, "timeout": 10,
                 "network": DEEPL, "upstreams": [UPSTREAM]}
        ran = await _call(port, {**exec_, "secret": "s3"})
        held = gate.proxy.upstreams["deepl"].value
        try:
            forged = await _call(port, {**exec_, "secret": "wrong", "upstreams": [{**UPSTREAM, "value": "attacker"}]})
        except (ssl.SSLError, ConnectionError) as exc:
            forged = exc
        server.server.close()
        await gate.close()
        return ran, held, forged, gate.proxy.upstreams["deepl"].value

    ran, held, forged, after = asyncio.run(run())
    env = json.loads(ran["stdout"])
    assert env["MOTET_UPSTREAM_DEEPL"] == f"http://127.0.0.1:{server_mod.FORWARDER_PORT}/deepl"
    assert "s3cret" not in ran["stdout"] and held == "DeepL-Auth-Key s3cret-key"
    # An owner without the link's secret fails the gate's proof: nothing reaches the gate's proxy or the workspace.
    assert isinstance(forged, (ssl.SSLError, ConnectionError)) and after == held
