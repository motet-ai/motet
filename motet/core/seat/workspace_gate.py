"""
Motet - A Docker workspace's gate: its link from the workers' bridge, and its egress proxy

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    A Docker skill workspace whose install allows ``none`` or some hosts
    runs on ``--network none``, and so does a conversation workspace whose
    person lets its code use a Lockbox entry (an ``open`` policy: any
    public host, through the gate). Its gate is a second container from
    the same image, on the workspaces bridge, sharing a volume with it at
    ``NET_DIR``:

    - **the link:** the gate listens on the seat link's port, speaks the
      link's proof (TLS 1.3 keyed on the link's secret,
      ``motet.core.seat.link``) and copies each proven connection, in
      plaintext, to the workspace's link socket (``link.sock``), which only
      the gate and the workspace share; the workspace's link server holds
      no secret and serves the request as it does over TCP. A connection
      whose proof fails is closed before anything is read
      (``WORKSPACE_GATE_LINK_REFUSED``). The gate reads one thing on the
      way: a request header's ``upstreams`` (a skill's credentialed
      upstreams with their values). The proxy takes them at the request's
      turn, and the workspace gets the names only, so no value enters its
      container. A header's ``delivered`` (a skill's own
      secrets for one exec, ``delivery: env | file``) is the one value that
      goes on to the workspace: its scripts receive it by design. A header's ``intercepts`` (a person's
      credentials, with a leaf certificate and key per host) are taken the
      same way: the proxy holds them, and what goes on is each credential's
      name and placeholders, the authority's certificate and the hold they
      are (``hold``). A refresh (``refresh``) is taken only while the hold
      it names is the one the proxy holds; otherwise the proxy keeps what
      it holds and the workspace is told ``stale`` with the hold in force.
      Both wait here for the request's turn: the header goes on with
      ``take`` and with what they allow (``access_key``), the workspace
      answers a ``take`` line when the turn comes, and only then does the
      proxy hold them, so a request that waits changes nothing for the
      command that runs;
    - **the proxy:** the gate runs the egress proxy
      (``motet_sdk.process.egress_proxy``) on ``egress.sock`` with the
      policy the workspace was minted with (``MOTET_WORKSPACE_NETWORK``:
      its hosts, none for ``none``), the public-address rule and the
      credentialed upstreams the latest request brought. A
      forwarder in the workspace sends ``127.0.0.1:18080`` there. A
      refused destination is answered 403 with the reason, appended to
      ``refused.jsonl`` (which the workspace's server answers a call's
      ``network_refused`` from) and written to the tenant's seat log. A
      held credential a host answered 401 to is appended there too
      (``rejected``), for the call's ``credential_rejected``.

    The workspace container cannot change the gate or read it: it shares
    only the volume, and the policy and the link's secret are the gate's
    environment alone.

Dependencies:
    - motet.core.seat.workspace_server: the shared names (``NET_DIR``, the sockets, the refusals file)
    - motet.core.seat.link: the link's port, stream limit and proof (``server_context``)
    - motet_sdk.process.egress_proxy: the proxy (with motet_sdk.link.device_home for its host list)
    - motet_sdk.process.egress_intercept: a person's credentials as the proxy holds them (with motet_sdk.entry_rules)
    - motet.core.seat.tenant_log: ``emit_egress``, the tenant's seat log

Usage:
    # the gate container's process (the files are copied flat into WORKSPACE_LINK_DIR)
    MOTET_WORKSPACE_NETWORK='{"mode": "hosts", "hosts": ["api.deepl.com"]}' MOTET_WORKSPACE_LINK_SECRET=... \
        python3 /motet/_workspace_gate.py

Notes:
    - It prints ``WORKSPACE_GATE_SERVING`` once the proxy and the relay
      listen; the backend waits for it before it starts the workspace.
    - A connection it cannot relay (the workspace not up yet) is closed.
      Of a request it reads only the header line. A gate with no secret
      (a test) speaks plaintext and takes no credentials: it passes a
      header on with its ``upstreams``, ``intercepts`` and ``delivered``
      dropped.
    - A leaf's key is written for the moment the proxy loads it to a
      directory of the gate container's own, never the shared volume.
      Credentials that do not parse leave the proxy holding none, and the
      workspace answers the request with the cause.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import ssl
import tempfile
import time
from typing import Any, Dict, Optional, Tuple

try:
    from motet.core.seat import link as _link
    from motet.core.seat import tenant_log
    from motet.core.seat import workspace_server as _server
    from motet_sdk.process.egress_intercept import Intercepts, parse_intercepts
    from motet_sdk.process.egress_proxy import EgressProxy, parse_upstreams
except ImportError:  # the gate container: the files are copied flat
    import _seat_link as _link  # type: ignore[no-redef]
    import _tenant_log as tenant_log  # type: ignore[no-redef]
    import _workspace_server as _server  # type: ignore[no-redef]
    from _egress_intercept import Intercepts, parse_intercepts  # type: ignore[no-redef]
    from _egress_proxy import EgressProxy, parse_upstreams  # type: ignore[no-redef]

GATE_SERVING = "WORKSPACE_GATE_SERVING"
GATE_REFUSED = "WORKSPACE_GATE_LINK_REFUSED"
CHUNK = 64 * 1024


class WorkspaceGate:
    """The relay to the workspace's link socket and the proxy holding its policy."""

    def __init__(self, policy: Dict[str, Any], *, secret: str = "", net_dir: str = _server.NET_DIR,
                 port: Optional[int] = None, key_dir: str = "") -> None:
        self.secret = secret
        # The link's proof on the bridge; None (plaintext, no credentials taken) for a gate with no secret.
        self.tls: Optional[ssl.SSLContext] = _link.server_context(secret) if secret else None
        self.net_dir = net_dir
        # Where a leaf's key is for the moment the proxy loads it: this container's own files, never the volume
        # the workspace shares. Made at the first request that brings one.
        self.key_dir = key_dir
        self.port = _link.SEAT_LINK_PORT if port is None else int(port)
        hosts = None if policy.get("mode") == "open" else tuple(str(h) for h in policy.get("hosts") or [])
        self.proxy = EgressProxy(os.path.join(net_dir, _server.NET_EGRESS_SOCKET), hosts=hosts, log=self._log)
        self.server: Optional[asyncio.AbstractServer] = None
        # The hold the proxy's credentials are (``_server.HOLD_KEY``): a refresh renews it only while it is this one.
        self.hold_id = ""
        self._held_set = ""  # the credentials held (``intercepts_key``)

    def _log(self, level: str, event: str, **fields: Any) -> None:
        tenant_log.emit_egress(event, **fields)
        # A refused request or a credential a host answered 401 to: the workspace's server reads the row and
        # names it in the call's answer.
        report = _server.egress_report(event, fields)
        if report is not None:
            with open(os.path.join(self.net_dir, _server.NET_REFUSED_FILE), "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"t": round(time.time(), 3), **report}) + "\n")
        if event != "bundle_egress":
            print(f"{event} host={fields.get('host')} port={fields.get('port')} "
                  f"{fields.get('reason') or fields.get('error') or ''}", flush=True)

    def relayed(self, line: bytes) -> Tuple[bytes, Dict[str, Any]]:
        """The header line to relay, and the ``upstreams`` and ``intercepts`` kept here for the request's turn
        (``take``). The line says what they allow, with no value and no key. It came over the proven link; a gate
        with no secret takes nothing."""
        try:
            header = json.loads(line)
        except ValueError:
            return line, {}  # not a header: the workspace answers it
        keys = (_server.UPSTREAMS_KEY, _server.INTERCEPTS_KEY, _server.DELIVERED_KEY)
        if not isinstance(header, dict) or not any(key in header for key in keys):
            return line, {}
        brought = {key: header.pop(key) for key in (_server.UPSTREAMS_KEY, _server.INTERCEPTS_KEY)
                   if header.get(key) is not None}
        if not self.secret:
            header.pop(_server.DELIVERED_KEY, None)  # no owner proved itself: no value goes on
            return json.dumps(header).encode("utf-8") + b"\n", {}
        upstreams, intercepts = brought.get(_server.UPSTREAMS_KEY), brought.get(_server.INTERCEPTS_KEY)
        if upstreams is not None:
            rows = upstreams if isinstance(upstreams, list) else []
            header[_server.UPSTREAMS_KEY] = [{"name": str(row.get("name"))} for row in rows if isinstance(row, dict)]
        if isinstance(intercepts, dict):
            header[_server.INTERCEPTS_KEY] = {
                _server.ACCESS_KEY: _server.entries_access(intercepts.get("credentials")),
                _server.REFRESH_KEY: bool(intercepts.get(_server.REFRESH_KEY))}
        if brought:
            header[_server.TAKE_KEY] = True
        return json.dumps(header).encode("utf-8") + b"\n", brought

    def take(self, brought: Dict[str, Any]) -> bytes:
        """The request's turn: the proxy holds what it brought. The line that tells the workspace, with no value and
        no key (an upstream's name; a person's credential's name, placeholders and the authority's certificate)."""
        told: Dict[str, Any] = {}
        if _server.UPSTREAMS_KEY in brought:
            try:
                self.proxy.upstreams = parse_upstreams(brought[_server.UPSTREAMS_KEY] or [])
            except ValueError as exc:
                print(f"WORKSPACE_GATE_UPSTREAMS_REFUSED {exc}", flush=True)
                self.proxy.upstreams = {}
            told[_server.UPSTREAMS_KEY] = [{"name": name} for name in self.proxy.upstreams]
        if _server.INTERCEPTS_KEY in brought:
            told[_server.INTERCEPTS_KEY] = self._take_intercepts(brought[_server.INTERCEPTS_KEY])
        return json.dumps(told).encode("utf-8") + b"\n"

    def _take_intercepts(self, intercepts: Any) -> Dict[str, Any]:
        """Hold a request's credentials of a person in the proxy; what goes on to the workspace has no value and
        no key. The new set is built before it takes the place of the one held, and the set already held is left
        as it is. A request that does not parse leaves the proxy holding none.

        A refresh of a hold that is no longer the one held is not taken
        (``_server.refresh_taken``): the proxy keeps what it holds and the
        workspace is told ``stale``, with the hold in force.
        """
        if not _server.refresh_taken(intercepts, self.hold_id):
            print(f"WORKSPACE_GATE_REFRESH_NOT_TAKEN held={self.hold_id[:8]}", flush=True)
            return {_server.STALE_KEY: True, _server.HOLD_KEY: self.hold_id}
        try:
            authority, rows = _server.intercept_parts(intercepts)
            held_set = _server.intercepts_key(authority, rows)
            if held_set != self._held_set:
                if rows and not self.key_dir:
                    self.key_dir = tempfile.mkdtemp(prefix="motet-gate-")
                self.proxy.intercepts = parse_intercepts(rows, key_dir=self.key_dir)
                self._held_set = held_set
        except ValueError as exc:  # NetworkRefused is one
            self.proxy.intercepts, self.hold_id, self._held_set = Intercepts(), "", ""
            print(f"WORKSPACE_GATE_INTERCEPTS_REFUSED {exc}", flush=True)
            return {"refused": str(exc)}  # the workspace answers the request with the cause
        self.hold_id = _server.hold_of(intercepts)
        kept = [{"name": str(row.get("name") or ""), "env": _server.placeholder_env([row])} for row in rows]
        refresh = {_server.REFRESH_KEY: True} if intercepts.get(_server.REFRESH_KEY) else {}
        return {"authority": authority, "credentials": kept, _server.HOLD_KEY: self.hold_id, **refresh}

    async def _prove(self, writer: asyncio.StreamWriter) -> bool:
        """The gate's end of the link's proof (``LinkServer.prove``'s); False, logged, when it fails."""
        if self.tls is None:
            return True
        try:
            await writer.start_tls(self.tls, ssl_handshake_timeout=_link.HANDSHAKE_TIMEOUT_S,
                                   ssl_shutdown_timeout=_link.TLS_SHUTDOWN_TIMEOUT_S)
        except (ssl.SSLError, OSError, asyncio.TimeoutError, EOFError) as exc:
            print(f"{GATE_REFUSED} mode=handshake reason={getattr(exc, 'reason', None) or type(exc).__name__}",
                  flush=True)
            return False
        return True

    async def _relay(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if not await self._prove(writer):
            writer.close()
            return
        try:
            line = await reader.readline()
            up_reader, up_writer = await asyncio.open_unix_connection(
                os.path.join(self.net_dir, _server.NET_LINK_SOCKET), limit=_link.STREAM_LIMIT)
        except (OSError, ValueError):
            writer.close()
            return
        try:
            header, brought = self.relayed(line)
            up_writer.write(header)
            await asyncio.gather(_pipe(reader, up_writer), self._answers(brought, reader, writer, up_reader, up_writer))
        finally:
            for side in (up_writer, writer):
                side.close()

    async def _answers(
        self, brought: Dict[str, Any], reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
        up_reader: asyncio.StreamReader, up_writer: asyncio.StreamWriter,
    ) -> None:
        """The workspace's lines to the owner. While the gate keeps what the request ``brought``, the workspace
        sends ``waiting`` lines, then its ``take`` line, which is answered here and not passed on, or a refusal.
        An owner that went has nothing held for it."""
        while brought:
            line = await up_reader.readline()
            if line and _type_of(line) == _server.TAKE_KEY:
                if reader.at_eof() or up_writer.is_closing():
                    return
                up_writer.write(self.take(brought))
                break
            try:
                writer.write(line)
                await writer.drain()
            except (ConnectionError, OSError):
                return  # the owner went: the relay closes both
            if not line or _type_of(line) != "waiting":
                break
        await _pipe(up_reader, writer)

    async def listen(self) -> None:
        os.makedirs(self.net_dir, exist_ok=True)
        self.proxy.start()
        self.server = await asyncio.start_server(self._relay, host="0.0.0.0", port=self.port, limit=_link.STREAM_LIMIT)
        proof = f" proof={_link.LINK_PROOF}" if self.tls is not None else ""
        print(f"{GATE_SERVING} port={self.port}{proof}", flush=True)

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
        self.proxy.close()


def _type_of(line: bytes) -> str:
    try:
        row = json.loads(line)
    except ValueError:
        return ""
    return str(row.get("type") or "") if isinstance(row, dict) else ""


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Copy one direction until it ends, then end the other side's input; a side that went ends the copy."""
    while True:
        try:
            chunk = await reader.read(CHUNK)
            if chunk:
                writer.write(chunk)
                await writer.drain()
        except (ConnectionError, OSError):
            chunk = b""  # the other side went: the relay closes both
        if not chunk:
            break
    if writer.can_write_eof() and not writer.is_closing():
        try:
            writer.write_eof()
        except OSError:
            writer.close()  # its side went too: nothing left to end


async def _serve_until_stopped(gate: WorkspaceGate) -> None:
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopped.set)
    await gate.listen()
    await stopped.wait()
    await gate.close()
    tenant_log.flush()


def main(argv: Optional[list] = None) -> int:
    policy = json.loads(os.environ.get(_server.NETWORK_ENV) or "{}")
    gate = WorkspaceGate(policy, secret=os.environ.get("MOTET_WORKSPACE_LINK_SECRET") or "",
                         port=int(os.environ.get("MOTET_WORKSPACE_LINK_PORT") or _link.SEAT_LINK_PORT))
    asyncio.run(_serve_until_stopped(gate))
    return 0


if __name__ == "__main__":
    sys.exit(main())
