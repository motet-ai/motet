"""
Motet - A workspace's network on Firecracker: one namespace, a forwarder in it, the proxy outside

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    A conversation workspace whose person lets its code use an entry runs
    behind the proxy in the guest's own network (open mode, below). A
    skill whose install allows ``none`` or a list of hosts
    (``motet_sdk.exec_config``) runs its calls and its managed processes
    in one network namespace of the workspace's own, with only loopback.
    The link server makes it on the first request that names such a
    policy:

    - a forwarder (``motet_sdk.process.egress``, the bundle process's) runs
      in the namespace, made by bubblewrap ``--unshare-net``, and listens on
      ``127.0.0.1:FORWARDER_PORT``; each connection goes to the proxy's Unix
      socket;
    - the proxy (``motet_sdk.process.egress_proxy``) runs in the link
      server, in the guest's own network: it connects only to the hosts the
      request's policy lists (none for ``none``) and only at public
      addresses, and answers anything else 403 with the host and the
      reason;
    - each call and managed process enters the namespace (``nsenter
      --net``) before bubblewrap, and gets ``HTTP_PROXY``, ``HTTPS_PROXY``
      and ``ALL_PROXY`` naming the forwarder.

    Calls and managed processes of the workspace share the namespace's
    loopback, so a later call reaches a server the skill keeps running, as
    in a workspace with the guest's network. The seat's own egress policy
    stays underneath.

    A workspace whose person lets its code use a Lockbox entry runs in
    **open mode**: its calls keep the guest's network, and while the proxy
    holds the person's credentials (a request's ``intercepts``) their
    HTTP(S) is pointed at the proxy through a second forwarder in the
    guest's own network. The proxy admits any public host there, ends the
    TLS of the credentials' hosts with the leaves the request brought and
    adds the header (``motet_sdk.process.egress_intercept``). A call's
    view gets the CA bundle (the image's roots and the workspace's
    authority) at ``/run/motet/ca.pem``, the variables that point common
    clients at it, and each credential's placeholder; never a value. The
    held credentials are one hold (``held_id``): a refresh with no command
    renews them only while that hold is the one held
    (``workspace_server.refresh_taken``), and a quiesce drops it.

Dependencies:
    - motet_sdk.exec_config: NetworkPolicy, the request's policy
    - motet_sdk.process.egress: the forwarder, run as a stdlib-only script
    - motet_sdk.process.egress_proxy: the proxy with the policy's hosts
    - motet_sdk.process.egress_intercept: ``parse_intercepts``, a person's credentials as the proxy holds them
    - motet.core.bundles.process.egress: ``log_egress``, the runtime's log and the tenant's seat log
    - motet.core.seat.workspace_server: CallNetwork, CallNetworks (the link server's side)

Usage:
    egress = NamespaceEgress()
    egress.hold([{"name": "deepl", "host": "api.deepl.com", "header": "Authorization", "value": "DeepL-Auth-Key ..."}])
    net = await egress.enter({"mode": "hosts", "hosts": ["api.deepl.com"]})   # net.env has MOTET_UPSTREAM_DEEPL
    argv = ["nsenter", f"--net={net.netns}", "--", *bwrap_argv]      # bwrap_argv does this with netns=
    mark = egress.mark()
    ...                                                            # the call runs
    egress.refused_since(mark)   # [{"host": "example.com", "port": 443, "reason": "..."}]
    egress.hold(None, {"authority": ca_pem, "credentials": rows})    # a person's credentials, for open mode
    net = await egress.enter({"mode": "open", "proxied": True})      # net.binds has the CA bundle, net.env GH_TOKEN
    egress.rejected_since(mark)  # ["github"]: a host answered 401 to a held credential
    await egress.close()         # quiesce: the proxy's socket closes; the namespace stays

Notes:
    - The forwarder runs with the guest's Python, not the bundle's: it is
      the same for every image. On a workspace seat its bubblewrap is named
      by absolute path and it runs with the seat's fixed launcher
      environment (``launch_env``), never a call's.
    - A policy of ``open`` (or none named: the conversation workspace) runs
      with the guest's network. With no credentials of a person held and
      no open forwarder started, nothing else is touched.
    - Once the open forwarder runs, the proxy is started for every request
      of the workspace, with or without credentials held: a managed
      process started behind it keeps its proxy variables, and still
      reaches the internet (with no header added) after the person
      switches the use off. A request that brings credentials after a wake
      with no command starts the proxy too.
    - A request whose credentials do not parse is refused and leaves none
      held. A leaf's key is on disk under ``keys`` only while it loads.
    - Each request sets the proxy's hosts to its own policy; a managed
      process started earlier reaches the hosts the latest request named.
      Its credentialed upstreams the same way (``hold``): the proxy holds
      their values in the link server, outside every call's sandbox, and
      drops them at a quiesce so no value is in a snapshot; the next
      request brings them again.
    - The refusals a call answers are the ones the proxy made while it ran
      (``mark`` / ``refused_since``); a managed process's refusal during a
      call is among them. Every refusal goes to the tenant's seat log.
      ``rejected_since`` names the held credentials a host answered 401 to.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

from motet_sdk.exec_config import NETWORK_OPEN, NetworkPolicy
from motet_sdk.process import egress as _forwarder
from motet_sdk.process.egress_intercept import Intercepts, parse_intercepts
from motet_sdk.process.egress_proxy import EgressProxy, parse_upstreams

from motet.core.seat.workspace_server import (
    CA_PATH,
    CallNetwork,
    CallNetworks,
    NetworkRefused,
    ca_env,
    egress_report,
    hold_of,
    intercepts_key,
    intercept_parts,
    placeholder_env,
    proxy_env,
    refresh_taken,
    upstream_env,
    write_ca_bundle,
)

RUN_DIR = "/run/motet/workspace-egress"
FORWARDER_PORT = _forwarder.DEFAULT_EGRESS_PORT
FORWARDER_START_S = 10.0
REFUSALS_KEPT = 64
CA_FILE = "ca.pem"
KEY_DIR = "keys"


class NamespaceEgress(CallNetworks):
    """The proxy, a limited skill's namespace and the forwarders: what a Firecracker workspace's requests enter."""

    def __init__(self, run_dir: str = RUN_DIR, *, bwrap: str = "bwrap", python: str = sys.executable,
                 log: Any = print, image_root: str = "/", launch_env: Optional[Dict[str, str]] = None) -> None:
        self.run_dir = run_dir
        self.bwrap, self.python, self.log = bwrap, python, log
        # The forwarder's environment (bubblewrap and the forwarder run as the guest's root): a fixed one on a
        # workspace seat, never a call's; None keeps the server's own.
        self.launch_env = launch_env
        # Where the calls' image keeps its own root certificates (the bundle's root on a workspace seat).
        self.image_root = image_root
        self.proxy = EgressProxy(os.path.join(run_dir, "egress.sock"), hosts=(), log=self._proxy_log)
        self._forwarder: Optional[asyncio.subprocess.Process] = None
        self._netns = ""
        # The forwarder in the guest's own network, which an open workspace's calls are pointed at.
        self._open_forwarder: Optional[asyncio.subprocess.Process] = None
        # What the held credentials of a person add to a call: its environment and the CA bundle bound into it.
        self._intercept_env: Dict[str, str] = {}
        self._intercept_binds: Tuple[Tuple[str, str], ...] = ()
        self._held_set = ""  # the credentials held (``intercepts_key``)
        self._refused: Deque[Tuple[int, Dict[str, Any]]] = deque(maxlen=REFUSALS_KEPT)
        self._rejected: Deque[Tuple[int, str]] = deque(maxlen=REFUSALS_KEPT)
        self._seq = 0

    async def enter(self, policy: Optional[Dict[str, Any]]) -> CallNetwork:
        """The request's network.

        A limited policy runs in the namespace, the proxy holding its hosts.
        ``open`` (or none named) runs with the guest's network; while the
        proxy holds a person's credentials, the call's HTTP(S) is pointed
        at the proxy there (**open mode**: any public host, and the
        credentials' hosts with their header added).
        """
        parsed = None
        if policy is not None:
            try:
                parsed = NetworkPolicy.from_dict(policy)
            except ValueError as exc:
                raise NetworkRefused(str(exc)) from exc
        if parsed is None or parsed.mode == NETWORK_OPEN:
            return await self._enter_open()
        self.proxy.hosts = parsed.hosts
        os.makedirs(self.run_dir, exist_ok=True)
        self.proxy.start()
        netns = await self._namespace()
        return CallNetwork(netns=netns, binds=self._intercept_binds,
                           env={**proxy_env(FORWARDER_PORT), **upstream_env(self.upstream_names, FORWARDER_PORT),
                                **self._intercept_env})

    async def _enter_open(self) -> CallNetwork:
        """The guest's network; behind the proxy while it holds a person's credentials.

        A managed process started in open mode keeps its proxy variables,
        so once the forwarder runs the proxy is started for every request,
        with or without credentials held: that process still reaches the
        internet, with no header added, after the person removes the use.
        """
        opened = self._open_running
        if not self.proxy.intercepts and not opened:
            return CallNetwork()
        os.makedirs(self.run_dir, exist_ok=True)
        self._start_open_proxy()
        if not opened:
            self._open_forwarder, pid = await self._start_forwarder(unshare=False)
            self.log(f"WORKSPACE_EGRESS open_forwarder pid={pid}")
        if not self.proxy.intercepts:
            return CallNetwork()
        return CallNetwork(binds=self._intercept_binds, env={**proxy_env(FORWARDER_PORT), **self._intercept_env})

    @property
    def _open_running(self) -> bool:
        """Whether open mode's forwarder runs: some process may be pointed at the proxy."""
        return self._open_forwarder is not None and self._open_forwarder.returncode is None

    def _start_open_proxy(self) -> None:
        """The proxy for open mode: every public host, with a header added only for a held credential's."""
        self.proxy.hosts = None
        self.proxy.start()

    def _drop_intercepts(self) -> None:
        """Forget the person's credentials: their values, their leaves' contexts, what calls were told, and the
        hold they were."""
        self.proxy.intercepts, self._intercept_env, self._intercept_binds = Intercepts(), {}, ()
        self.held_id = self._held_set = ""

    def hold(self, upstreams: Optional[List[Dict[str, Any]]], intercepts: Optional[Dict[str, Any]] = None) -> bool:
        """The request's credentialed upstreams and a person's credentials, values and all, for the proxy (None:
        keep what it holds). False for a refresh of a hold that is no longer the one held, which changes nothing
        (``refresh_taken``)."""
        if upstreams is not None:
            try:
                self.proxy.upstreams = parse_upstreams(upstreams)
            except ValueError as exc:
                raise NetworkRefused(str(exc)) from exc
            self.upstream_names = tuple(self.proxy.upstreams)
        if intercepts is None:
            return True
        if not refresh_taken(intercepts, self.held_id):
            return False
        self._hold_intercepts(intercepts)
        self.held_id = hold_of(intercepts)
        return True

    def _hold_intercepts(self, intercepts: Dict[str, Any]) -> None:
        """A person's credentials for the proxy to add, the leaves it serves their hosts with, and the CA bundle
        the calls trust.

        The new set is built before it takes the place of the one held, so a
        command that runs meanwhile is never left without it, and the set
        already held is left as it is. Nothing is kept of a request that does
        not parse: the proxy then holds none."""
        try:
            authority, rows = intercept_parts(intercepts)
        except NetworkRefused:
            self._drop_intercepts()
            raise
        if not rows:
            self._drop_intercepts()
            return
        held_set = intercepts_key(authority, rows)
        if held_set == self._held_set:
            return
        try:
            held = parse_intercepts(rows, key_dir=os.path.join(self.run_dir, KEY_DIR))
            bundle = write_ca_bundle(authority, os.path.join(self.run_dir, CA_FILE), root=self.image_root)
        except (ValueError, OSError) as exc:
            self._drop_intercepts()
            raise NetworkRefused(f"cannot hold this request's credentials: {exc}") from exc
        self.proxy.intercepts = held
        self._intercept_env = {**ca_env(CA_PATH), **placeholder_env(rows)}
        self._intercept_binds = ((bundle, CA_PATH),)
        self._held_set = held_set
        if self._open_running:
            # A wake with no command: the processes that came back are pointed at the proxy already.
            self._start_open_proxy()

    async def _namespace(self) -> str:
        """The namespace's ``/proc/<pid>/ns/net``, starting the forwarder when none runs."""
        running = self._forwarder is not None and self._forwarder.returncode is None
        if running and os.path.exists(self._netns):
            return self._netns
        started = time.monotonic()
        self._forwarder, pid = await self._start_forwarder(unshare=True)
        self._netns = f"/proc/{pid}/ns/net"
        self.log(f"WORKSPACE_EGRESS forwarder pid={pid} seconds={time.monotonic() - started:.3f}")
        return self._netns

    async def _start_forwarder(self, *, unshare: bool) -> Tuple[asyncio.subprocess.Process, int]:
        """Start a forwarder to the proxy's socket and wait for its ready line: in a network namespace of its own
        (``unshare``), or in the guest's own network. The process and its pid."""
        what = "this skill's network" if unshare else "this workspace's proxy"
        wrap = [self.bwrap, "--unshare-net", "--dev-bind", "/", "/", "--die-with-parent", "--"] if unshare else []
        argv = [*wrap, self.python, "-I", _forwarder.__file__, "--socket", self.proxy.socket_path,
                "--port", str(FORWARDER_PORT)]
        try:
            process = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, start_new_session=True,
                env=dict(self.launch_env) if self.launch_env is not None else None)
        except OSError as exc:
            raise NetworkRefused(f"cannot start {what}: {exc}") from exc
        assert process.stdout is not None
        try:
            line = await asyncio.wait_for(process.stdout.readline(), FORWARDER_START_S)
        except asyncio.TimeoutError:
            line = b""
        pid = _forwarder.ready_pid(line.decode("utf-8", errors="replace"))
        if pid is None:
            # The first line of a traceback says nothing: take what the forwarder printed after it too.
            try:
                rest = await asyncio.wait_for(process.stdout.read(4096), 1.0)
            except asyncio.TimeoutError:
                rest = b""
            if process.returncode is None:
                process.kill()
            said = (line + rest).decode("utf-8", errors="replace").strip()
            raise NetworkRefused(f"cannot start {what}: the forwarder said {said[-400:]!r}")
        return process, pid

    def mark(self) -> int:
        return self._seq

    def refused_since(self, mark: int) -> List[Dict[str, Any]]:
        """The refusals the proxy made after ``mark``, each host and reason once."""
        seen: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for seq, row in self._refused:
            if seq > mark:
                seen.setdefault((row["host"], row["reason"]), row)
        return list(seen.values())

    def rejected_since(self, mark: int) -> List[str]:
        """The held credentials a host answered 401 to after ``mark``, by name, once each."""
        return list(dict.fromkeys(name for seq, name in self._rejected if seq > mark))

    def _proxy_log(self, level: str, event: str, **fields: Any) -> None:
        from motet.core.bundles.process.egress import log_egress

        report = egress_report(event, fields)
        if report is not None:
            self._seq += 1
            if "rejected" in report:
                self._rejected.append((self._seq, report["rejected"]))
            else:
                self._refused.append((self._seq, report))
        log_egress(level, event, **fields)

    async def close(self) -> None:
        """A quiesce: the proxy's socket and tunnels close, and its credential values and leaf keys go; the
        forwarders and the namespace stay with the guest."""
        self.proxy.close()
        self.proxy.upstreams = {}
        self._drop_intercepts()


__all__ = ["FORWARDER_PORT", "NamespaceEgress"]
