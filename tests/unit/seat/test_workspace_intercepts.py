"""
Motet - A person's credentials in a workspace: what the link server, the proxy and the gate hold

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    A request's ``intercepts`` are the Lockbox entries a person lets a
    workspace's code use: each credential's value, level, proxy part and
    leaf certificates, and the certificate of the workspace's authority.
    These tests hold the seat's side to its rules:

    - a workspace with no proxy refuses them and takes an empty hold;
    - on Firecracker (``NamespaceEgress``) the proxy holds them, a call in
      an open workspace is pointed at the proxy only while it does (the
      CA bundle bound into its view, the placeholders in its environment,
      never a value), a request that does not parse leaves nothing held,
      and a quiesce drops everything;
    - in a gated Docker workspace the gate takes them from a header that
      came over its proven link (TLS keyed on the link's secret; an owner
      without it fails the handshake) and passes on no value and no key,
      and its proxy holds them only once the request has its turn;
    - a credential a host answered 401 to is named in the call's answer;
    - a refresh with no command is taken only while the hold it names is
      the one held, on every holder, and every result names the hold in
      force;
    - bubblewrap binds the CA bundle under ``/run`` only.

Dependencies:
    - motet.core.seat.workspace_server, workspace_egress, workspace_gate, workspace
    - motet.core.execution.workspace_ca: an authority and leaves to send
    - motet_sdk.entry_rules: the ``github`` proxy part

Usage:
    PYTHONPATH=$PWD/motet-sdk/src pytest tests/unit/seat/test_workspace_intercepts.py -q

Notes:
    - No namespace and no bubblewrap run here; the forwarder runs in the
      test's own network on a free port.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import ssl
import sys
import tempfile
from typing import Any, Dict, List

import pytest

from motet.core.seat.link import client_context
from motet.core.execution.workspace_ca import LeafCache, mint_authority
from motet.core.seat import workspace as ws
from motet.core.seat import workspace_egress as egress
from motet.core.seat import workspace_server as server_mod
from motet.core.seat.workspace_server import CA_PATH, CallNetwork, CallNetworks, NetworkRefused
from motet.core.security.lockbox_services import proxy_part

VALUE = "ghp_" + "s3cret" * 6
OPEN_PROXIED = {"mode": "open", "proxied": True}
AUTHORITY = mint_authority("conversation:c1")
GITHUB = proxy_part("github", None)


def _intercepts(value: str = VALUE, level: str = "read", *, hold: str = "", refresh: bool = False) -> Dict[str, Any]:
    leaves = LeafCache().leaves(AUTHORITY, [rule.host for rule in GITHUB.rules])
    named = {**({server_mod.HOLD_KEY: hold} if hold else {}), **({server_mod.REFRESH_KEY: True} if refresh else {})}
    return {"authority": AUTHORITY.certificate_pem, "credentials": [{
        "name": "github", "entry": "github", "consumer": "conversation:c1", "access": level, "value": value,
        "part": GITHUB.as_dict(), "leaves": leaves}], **named}


@pytest.fixture
def short_dir():
    path = tempfile.mkdtemp(prefix="mwi", dir="/tmp")  # an AF_UNIX path is at most 104 bytes on macOS
    yield path
    shutil.rmtree(path)


def _image_root(directory: str) -> str:
    root = os.path.join(directory, "image")
    os.makedirs(os.path.join(root, "etc/ssl/certs"))
    with open(os.path.join(root, "etc/ssl/certs/ca-certificates.crt"), "w") as handle:
        handle.write("-----BEGIN CERTIFICATE-----\nIMAGEROOT\n-----END CERTIFICATE-----\n")
    return root


def test_the_seats_copy_of_the_placeholder_prefix_is_the_sdks_and_one_helper_reads_the_proxys_lines() -> None:
    from motet_sdk import entry_rules

    # The server runs flat in a workspace container, so it writes the prefix itself; it must not drift.
    assert server_mod.PLACEHOLDER_PREFIX == entry_rules.PLACEHOLDER_PREFIX
    # Both log sinks (the Firecracker proxy's and a Docker gate's) read a line through one helper.
    refused = server_mod.egress_report("bundle_egress_refused", {"host": "api.github.com", "port": 443,
                                                                 "reason": "access_level", "intercepted": True})
    assert refused == {"host": "api.github.com", "port": 443, "reason": "access_level"}
    assert server_mod.egress_report("bundle_egress", {"credential_rejected": "github"}) == {"rejected": "github"}
    assert server_mod.egress_report("bundle_egress", {"host": "api.github.com", "status": 200}) is None


def test_a_workspace_with_no_proxy_refuses_a_persons_credentials_and_takes_an_empty_hold() -> None:
    networks = CallNetworks()
    networks.hold(None, None)
    networks.hold(None, {"authority": "", "credentials": []})
    with pytest.raises(NetworkRefused, match="no proxy to add a person's credentials"):
        networks.hold(None, _intercepts())
    with pytest.raises(NetworkRefused, match="are a mapping"):
        networks.hold(None, ["github"])  # type: ignore[arg-type]
    assert networks.rejected_since(0) == []


def test_an_open_workspace_runs_behind_the_proxy_only_while_it_holds_a_persons_credentials(short_dir, monkeypatch) -> None:
    monkeypatch.setattr(egress, "FORWARDER_PORT", 0)
    logged: List[str] = []
    run_dir = os.path.join(short_dir, "run")
    networks = egress.NamespaceEgress(run_dir, log=logged.append, image_root=_image_root(short_dir))

    async def run():
        before = await networks.enter(OPEN_PROXIED)
        networks.hold(None, _intercepts())
        held = await networks.enter(OPEN_PROXIED)
        named_none = await networks.enter(None)
        listening, hosts = networks.proxy.listening, networks.proxy.hosts
        found = networks.proxy.intercepts.match("api.github.com")
        networks.hold(None, {"authority": "", "credentials": []})  # the person switched the use off
        after = await networks.enter(OPEN_PROXIED)
        still_listening = networks.proxy.listening
        networks.hold(None, _intercepts(level="write"))
        await networks.close()
        quiesced = (bool(networks.proxy.intercepts), networks.proxy.listening, await networks.enter(None))
        networks._open_forwarder.kill()
        await networks._open_forwarder.wait()
        return before, held, named_none, listening, hosts, found, after, still_listening, quiesced

    before, held, named_none, listening, hosts, found, after, still_listening, quiesced = asyncio.run(run())
    assert before == CallNetwork()  # nothing held: the guest's network, as before
    assert held.netns == "" and held.binds == ((os.path.join(run_dir, "ca.pem"), CA_PATH),)
    assert held.env["HTTPS_PROXY"].startswith("http://127.0.0.1:") and held.env["GH_TOKEN"] == "motet-placeholder-github"
    assert {held.env[name] for name in server_mod.CA_ENV_NAMES} == {CA_PATH}
    assert held.env["NODE_USE_ENV_PROXY"] == "1"  # Node's own fetch follows the proxy variables only when told to
    assert VALUE not in json.dumps(held.env) and named_none == held
    assert listening and hosts is None and found[0].access == "read" and found[0].value == VALUE
    bundle = open(os.path.join(run_dir, "ca.pem")).read()
    assert "IMAGEROOT" in bundle and AUTHORITY.certificate_pem.strip() in bundle and "PRIVATE KEY" not in bundle
    assert os.listdir(os.path.join(run_dir, "keys")) == []  # a leaf's key is on disk only while it loads
    # With the use switched off a call gets no proxy variables, and the proxy stays up for what was started behind it.
    assert after == CallNetwork() and still_listening
    # A quiesce drops the values and the leaf keys; the next request brings them again.
    assert quiesced[0] is False and quiesced[1] is False and quiesced[2] == CallNetwork()
    assert any(line.startswith("WORKSPACE_EGRESS open_forwarder pid=") for line in logged)
    assert VALUE not in repr(found[0]) and all(VALUE not in line for line in logged)


def test_a_request_whose_credentials_do_not_parse_is_refused_and_nothing_stays_held(short_dir) -> None:
    networks = egress.NamespaceEgress(os.path.join(short_dir, "run"), image_root=_image_root(short_dir))
    networks.hold(None, _intercepts())
    broken = _intercepts()
    broken["credentials"][0]["leaves"] = {}
    with pytest.raises(NetworkRefused, match="no leaf certificate for api.github.com") as refused:
        networks.hold(None, broken)
    assert VALUE not in str(refused.value) and not networks.proxy.intercepts
    with pytest.raises(NetworkRefused, match="without the workspace's certificate authority"):
        networks.hold(None, {**_intercepts(), "authority": ""})
    assert not networks.proxy.intercepts


def test_an_owners_wake_with_no_command_restarts_the_proxy_for_what_runs_behind_it(short_dir, monkeypatch) -> None:
    monkeypatch.setattr(egress, "FORWARDER_PORT", 0)
    networks = egress.NamespaceEgress(os.path.join(short_dir, "run"), image_root=_image_root(short_dir))

    async def run():
        networks.hold(None, _intercepts())
        await networks.enter(OPEN_PROXIED)
        await networks.close()  # the workspace sleeps: its processes keep their proxy variables
        networks.hold(None, _intercepts())  # its owner's wake brings the credentials with no command
        woke = networks.proxy.listening, networks.proxy.hosts, bool(networks.proxy.intercepts)
        await networks.close()
        networks._open_forwarder.kill()
        await networks._open_forwarder.wait()
        return woke

    assert asyncio.run(run()) == (True, None, True)


def test_a_credential_a_host_rejected_is_named_once_after_the_mark(short_dir) -> None:
    networks = egress.NamespaceEgress(os.path.join(short_dir, "run"))
    networks._proxy_log("info", "bundle_egress", host="api.github.com", credential_rejected="github", status=401)
    mark = networks.mark()
    networks._proxy_log("info", "bundle_egress", host="api.github.com", status=200)
    networks._proxy_log("info", "bundle_egress", host="api.github.com", credential_rejected="github", status=401)
    networks._proxy_log("info", "bundle_egress", host="github.com", credential_rejected="github", status=401)
    assert networks.rejected_since(mark) == ["github"] and networks.refused_since(mark) == []
    assert networks.rejected_since(networks.mark()) == []


class _Rejecting(CallNetworks):
    def rejected_since(self, mark: int) -> List[str]:
        return ["github"]


def test_a_calls_answer_names_the_credentials_a_host_rejected(tmp_path) -> None:
    server = server_mod.WorkspaceLinkServer(launcher=server_mod.plain_launcher, env=server_mod.plain_env,
                                            root=str(tmp_path), networks=_Rejecting())
    answer, _outputs = asyncio.run(server.exec({"argv": [sys.executable, "-c", "print(1)"], "cwd": str(tmp_path)}, []))
    assert answer["exit_code"] == 0 and answer["credential_rejected"] == ["github"]
    quiet = server_mod.WorkspaceLinkServer(launcher=server_mod.plain_launcher, env=server_mod.plain_env,
                                           root=str(tmp_path))
    answer, _outputs = asyncio.run(quiet.exec({"argv": [sys.executable, "-c", "print(1)"], "cwd": str(tmp_path)}, []))
    assert "credential_rejected" not in answer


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


def test_a_gated_workspaces_gate_takes_a_persons_credentials_and_the_workspace_sees_no_value_and_no_key(short_dir) -> None:
    from motet.core.seat.workspace_gate import WorkspaceGate

    net_dir, scratch = os.path.join(short_dir, "net"), os.path.join(short_dir, "scratch")
    os.makedirs(net_dir)
    os.makedirs(scratch)
    ca_path = os.path.join(short_dir, "view", "ca.pem")
    policy = {"mode": "open", "hosts": []}
    show_env = "import json, os; print(json.dumps(dict(os.environ)))"

    async def run():
        gate = WorkspaceGate(policy, secret="s3", net_dir=net_dir, port=0, key_dir=os.path.join(short_dir, "keys"))
        await gate.listen()
        networks = server_mod.GatedNetwork(policy, net_dir, ca_paths=(ca_path,))
        server = server_mod.WorkspaceLinkServer(
            launcher=server_mod.plain_launcher, env=server_mod.plain_env, root=scratch, networks=networks,
            link_socket=os.path.join(net_dir, server_mod.NET_LINK_SOCKET))
        await server.listen()  # behind its gate: no secret, the link on its socket
        port = gate.server.sockets[0].getsockname()[1]
        exec_ = {"type": "exec", "argv": [sys.executable, "-c", show_env], "cwd": scratch, "timeout": 10,
                 "network": OPEN_PROXIED, "intercepts": _intercepts()}
        ran = await _call(port, {**exec_, "secret": "s3"})
        held = gate.proxy.intercepts.match("github.com")
        try:
            forged = await _call(port, {**exec_, "secret": "wrong", "intercepts": _intercepts("attacker")})
        except (ssl.SSLError, ConnectionError) as exc:
            forged = exc
        after_forged = gate.proxy.intercepts.match("github.com")[0].value
        gate._log("info", "bundle_egress", host="api.github.com", credential_rejected="github", status=401)
        rejected = networks.rejected_since(0), networks.refused_since(0)
        broken = _intercepts()
        broken["credentials"][0]["access"] = "admin"
        refused = await _call(port, {**exec_, "secret": "s3", "intercepts": broken})
        nothing_held = bool(gate.proxy.intercepts)
        dropped = await _call(port, {**exec_, "secret": "s3", "intercepts": {"authority": "", "credentials": []}})
        server.server.close()
        await gate.close()
        return ran, held, forged, after_forged, rejected, refused, nothing_held, dropped, gate.proxy.hosts

    ran, held, forged, after_forged, rejected, refused, nothing_held, dropped, hosts = asyncio.run(run())
    env = json.loads(ran["stdout"])
    assert env["GH_TOKEN"] == "motet-placeholder-github" and env["SSL_CERT_FILE"] == ca_path
    assert env["HTTPS_PROXY"] == f"http://127.0.0.1:{server_mod.FORWARDER_PORT}"
    assert VALUE not in ran["stdout"] and "PRIVATE KEY" not in ran["stdout"]
    assert AUTHORITY.certificate_pem.strip() in open(ca_path).read()
    assert hosts is None and held[0].value == VALUE and held[1].host == "github.com"
    assert os.listdir(os.path.join(short_dir, "keys")) == []
    # An owner without the link's secret fails the gate's proof: the gate takes nothing, the workspace sees nothing.
    assert isinstance(forged, (ssl.SSLError, ConnectionError)) and after_forged == VALUE
    assert rejected == (["github"], [])
    # Credentials the gate cannot hold fail the request with the cause, and the gate then holds none.
    assert refused["type"] == "error" and "access level" in refused["message"] and not nothing_held
    assert not {"GH_TOKEN", "SSL_CERT_FILE", "NODE_USE_ENV_PROXY"} & set(json.loads(dropped["stdout"]))


def test_the_worker_names_the_hold_and_the_refresh_as_the_seat_reads_them() -> None:
    from motet.core.execution import workspace_entries

    assert (workspace_entries.HOLD_KEY, workspace_entries.REFRESH_KEY) == (server_mod.HOLD_KEY, server_mod.REFRESH_KEY)


def test_a_refresh_is_taken_only_while_the_hold_it_names_is_the_one_held() -> None:
    taken = server_mod.refresh_taken
    # A request's own hold is always taken, with or without a name (an owner that names none).
    assert taken(_intercepts(hold="h1"), "") and taken(_intercepts(), "h0") and taken(None, "")
    # A refresh renews the hold in force, and nothing else: not another, not one after a quiesce dropped it.
    assert taken(_intercepts(hold="h1", refresh=True), "h1")
    assert not taken(_intercepts(hold="h1", refresh=True), "h2")
    assert not taken(_intercepts(hold="h1", refresh=True), "")
    assert not taken(_intercepts(refresh=True), "")
    # A workspace with no proxy holds nothing, so it renews nothing; it still takes an empty hold.
    networks = CallNetworks()
    assert networks.hold(None, {"authority": "", "credentials": [], "hold": "h1"}) and networks.held_id == "h1"
    assert networks.hold(None, _intercepts(hold="h1", refresh=True)) is False


def test_on_firecracker_a_refresh_renews_the_hold_in_force_and_never_one_a_later_request_replaced(short_dir) -> None:
    networks = egress.NamespaceEgress(os.path.join(short_dir, "run"), image_root=_image_root(short_dir))

    async def run():
        assert networks.hold(None, _intercepts(hold="turn")) and networks.held_id == "turn"
        assert networks.hold(None, _intercepts("renewed", hold="turn", refresh=True))
        renewed = networks.proxy.intercepts.match("api.github.com")[0].value
        # A fire of a schedule nobody approved: its hold has no value and replaces the person's.
        assert networks.hold(None, _intercepts("", hold="fire"))
        late = networks.hold(None, _intercepts("stale-renewal", hold="turn", refresh=True))
        after_fire = (networks.held_id, networks.proxy.intercepts.match("api.github.com")[0].value)
        await networks.close()  # a quiesce drops the values and the hold with them
        after_quiesce = (networks.held_id, networks.hold(None, _intercepts(hold="fire", refresh=True)),
                         bool(networks.proxy.intercepts))
        return renewed, late, after_fire, after_quiesce

    renewed, late, after_fire, after_quiesce = asyncio.run(run())
    assert renewed == "renewed"
    assert late is False and after_fire == ("fire", "")
    assert after_quiesce == ("", False, False)


def test_a_result_names_the_hold_in_force_and_a_refresh_runs_nothing(short_dir, tmp_path) -> None:
    networks = egress.NamespaceEgress(os.path.join(short_dir, "run"), image_root=_image_root(short_dir))
    server = server_mod.WorkspaceLinkServer(launcher=server_mod.plain_launcher, env=server_mod.plain_env,
                                            root=str(tmp_path), networks=networks)
    server.secret = "s3"

    async def run():
        await server.listen()
        port = server.server.sockets[0].getsockname()[1]
        made = await _call(port, {"type": "process", "action": "list", "secret": "s3",
                                  "intercepts": _intercepts(hold="turn")})
        renewed = await _call(port, {"type": "process", "action": "list", "secret": "s3",
                                     "intercepts": _intercepts("renewed", hold="turn", refresh=True)})
        replaced = await _call(port, {"type": "process", "action": "list", "secret": "s3",
                                      "intercepts": _intercepts("", hold="fire")})
        stale = await _call(port, {"type": "process", "action": "list", "secret": "s3",
                                   "intercepts": _intercepts("late", hold="turn", refresh=True)})
        value = networks.proxy.intercepts.match("api.github.com")[0].value
        server.server.close()
        await networks.close()
        return made, renewed, replaced, stale, value

    made, renewed, replaced, stale, value = asyncio.run(run())
    assert (made["type"], made["hold"], made["running"]) == ("result", "turn", [])
    assert renewed["hold"] == "turn"
    # The refresh that came after the fire's hold is not taken, and the answer says which hold is in force.
    assert replaced["hold"] == "fire" and stale["hold"] == "fire" and value == ""


def test_a_gates_refresh_renews_only_the_hold_it_holds_and_the_workspace_answers_the_gates_hold(short_dir) -> None:
    from motet.core.seat.workspace_gate import WorkspaceGate

    net_dir, scratch = os.path.join(short_dir, "net"), os.path.join(short_dir, "scratch")
    os.makedirs(net_dir)
    os.makedirs(scratch)
    ca_path = os.path.join(short_dir, "view", "ca.pem")
    policy = {"mode": "open", "hosts": []}

    async def run():
        gate = WorkspaceGate(policy, secret="s3", net_dir=net_dir, port=0, key_dir=os.path.join(short_dir, "keys"))
        await gate.listen()
        networks = server_mod.GatedNetwork(policy, net_dir, ca_paths=(ca_path,))
        server = server_mod.WorkspaceLinkServer(
            launcher=server_mod.plain_launcher, env=server_mod.plain_env, root=scratch, networks=networks,
            link_socket=os.path.join(net_dir, server_mod.NET_LINK_SOCKET))
        await server.listen()  # behind its gate: no secret, the link on its socket
        port = gate.server.sockets[0].getsockname()[1]
        listing = {"type": "process", "action": "list", "secret": "s3"}
        made = await _call(port, {**listing, "intercepts": _intercepts(hold="turn")})
        renewed = await _call(port, {**listing, "intercepts": _intercepts("renewed", hold="turn", refresh=True)})
        value = gate.proxy.intercepts.match("github.com")[0].value
        await _call(port, {**listing, "intercepts": _intercepts("", hold="fire")})
        stale = await _call(port, {**listing, "intercepts": _intercepts("late", hold="turn", refresh=True)})
        after = (gate.proxy.intercepts.match("github.com")[0].value, gate.hold_id, networks.held_id)
        gate.hold_id = ""  # the gate restarted and holds nothing: the workspace's side must not answer a hold
        lost = await _call(port, {**listing, "intercepts": _intercepts("late", hold="fire", refresh=True)})
        server.server.close()
        await gate.close()
        return made, renewed, value, stale, after, lost

    made, renewed, value, stale, after, lost = asyncio.run(run())
    assert made["hold"] == "turn" and renewed["hold"] == "turn" and value == "renewed"
    assert stale["hold"] == "fire" and after == ("", "fire", "fire")
    assert "hold" not in lost


def test_a_gate_changes_nothing_for_a_running_command_until_a_requests_turn_and_a_stale_renewal_waits_for_none(
        short_dir) -> None:
    from motet.core.seat.workspace_gate import WorkspaceGate

    net_dir, scratch = os.path.join(short_dir, "net"), os.path.join(short_dir, "scratch")
    os.makedirs(net_dir)
    os.makedirs(scratch)
    policy = {"mode": "open", "hosts": []}

    async def run():
        gate = WorkspaceGate(policy, secret="s3", net_dir=net_dir, port=0, key_dir=os.path.join(short_dir, "keys"))
        await gate.listen()
        networks = server_mod.GatedNetwork(policy, net_dir, ca_paths=(os.path.join(short_dir, "view", "ca.pem"),))
        server = server_mod.WorkspaceLinkServer(
            launcher=server_mod.plain_launcher, env=server_mod.plain_env, root=scratch, networks=networks,
            link_socket=os.path.join(net_dir, server_mod.NET_LINK_SOCKET))
        await server.listen()
        port = gate.server.sockets[0].getsockname()[1]
        listing = {"type": "process", "action": "list", "secret": "s3", "lane": "b"}

        def held():
            return gate.hold_id, gate.proxy.intercepts.match("github.com")[0].value

        script = "import os, time; open('started', 'w').close()\nwhile not os.path.exists('go'): time.sleep(0.02)"
        running = asyncio.ensure_future(_call(port, {
            "type": "exec", "argv": [sys.executable, "-c", script], "cwd": scratch, "timeout": 20, "secret": "s3",
            "lane": "a", "intercepts": _intercepts(level="write", hold="turn")}))
        while not os.path.exists(os.path.join(scratch, "started")):
            await asyncio.sleep(0.02)
        # The same access with newer values, and a renewal that names another hold: neither waits for the command.
        same = await _call(port, {**listing, "intercepts": _intercepts("newer", "write", hold="turn2")})
        stale = await _call(port, {**listing, "intercepts": _intercepts("late", "write", hold="turn", refresh=True)})
        again = await _call(port, {**listing, "intercepts": _intercepts("newest", "write", hold="turn3")})
        before = held()
        # Another level waits for the command, and until then the gate's proxy serves the command as before.
        changing = asyncio.ensure_future(_call(port, {**listing, "intercepts": _intercepts("", "read", hold="fire")}))
        await asyncio.sleep(0.3)
        during, waited = held(), not changing.done() and not running.done()
        open(os.path.join(scratch, "go"), "w").close()
        ran, changed = await running, await changing
        after = held()
        # An owner that goes while its request waits leaves nothing held for it.
        await server._setup.acquire()
        _reader, owner = await asyncio.open_connection("127.0.0.1", port, ssl=client_context("s3"))
        request = {"type": "process", "action": "list", "lane": "b", "intercepts": _intercepts("gone", hold="gone")}
        owner.write(json.dumps(request).encode() + b'\n{"type": "run"}\n')
        while not server._setup._waiters:
            await asyncio.sleep(0.02)
        owner.close()
        await owner.wait_closed()
        await asyncio.sleep(0.2)
        server._setup.release()
        await asyncio.sleep(0.2)
        left = held()
        server.server.close()
        await gate.close()
        return same, stale, again, before, during, waited, ran, changed, after, left

    same, stale, again, before, during, waited, ran, changed, after, left = asyncio.run(run())
    assert (same["hold"], stale["hold"], again["hold"]) == ("turn2", "turn2", "turn3")
    assert before == ("turn3", "newest") and during == before and waited
    assert ran["exit_code"] == 0 and changed["hold"] == "fire" and after == ("fire", "")
    assert left == ("fire", "")


def test_what_a_gate_passes_on_before_the_turn_says_what_is_allowed_and_carries_no_value(tmp_path) -> None:
    from motet.core.seat.workspace_gate import WorkspaceGate

    gate = WorkspaceGate({"mode": "open"}, secret="s3", net_dir=str(tmp_path))

    def access(intercepts: Any) -> Any:
        line, brought = gate.relayed(json.dumps({"type": "read", "intercepts": intercepts,
                                                 "upstreams": [{"name": "deepl", "value": "k-secret"}]}).encode())
        assert VALUE not in line.decode() and "PRIVATE KEY" not in line.decode() and "k-secret" not in line.decode()
        assert brought["intercepts"] == intercepts and not gate.proxy.intercepts and not gate.proxy.upstreams
        return server_mod.request_access(json.loads(line))

    # The same words for it as a request that reaches a workspace with no gate.
    for one in (_intercepts(), _intercepts(level="write"), _intercepts(""), {"authority": "", "credentials": []}):
        direct = {"intercepts": one, "upstreams": [{"name": "deepl", "value": "k-secret"}]}
        assert access(one) == server_mod.request_access(direct)
    assert access(_intercepts("newer")) == access(_intercepts())
    assert "entries" not in access(_intercepts(hold="h", refresh=True))


def test_bubblewrap_binds_the_ca_bundle_into_a_tmpfs_under_run_and_nowhere_else() -> None:
    plain = ws.bwrap_argv(["true"], cwd="/scratch")
    assert "/run" not in plain
    argv = ws.bwrap_argv(["true"], cwd="/scratch", binds=(("/run/motet/workspace-egress/ca.pem", CA_PATH),))
    at = argv.index("/run")
    assert argv[at - 1] == "--tmpfs"
    assert argv[at + 1:at + 4] == ["--ro-bind", "/run/motet/workspace-egress/ca.pem", CA_PATH]
    assert at < argv.index("--chdir") and argv[-1] == "true"
    with pytest.raises(ValueError, match="goes under /run"):
        ws.bwrap_argv(["true"], cwd="/scratch", binds=(("/etc/shadow", "/scratch/x"),))
    with pytest.raises(ValueError, match="container's own files"):
        server_mod.plain_launcher(["true"], cwd="/scratch", binds=(("/a", "/run/b"),))
