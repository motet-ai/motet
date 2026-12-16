"""
Motet - Preview relay: a workspace's preview served on its own origin to the conversation's owner

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    A host process on the main host, beside the device relay, shared by
    every tenant. Two listeners:

    - **The workspace port** (``listen``, TLS when ``tls_cert`` is set):
      a workspace's link server dials it for each open preview with that
      preview's dial token (``HELLO_PREVIEW``, the device relay's frames,
      ``motet_sdk.link.relay``; its protocol one of
      ``PREVIEW_SEAT_PROTOCOLS``). The relay checks the token against the
      preview's record and holds the connection; the record reads
      ``live`` while it does.
    - **The HTTP port** (``http_listen``, plain; nginx terminates TLS for
      ``*.<preview domain>`` in front of it): browsers. The ``Host`` names
      the preview (``p-<id>.<preview domain>``). ``/__motet/enter?t=``
      spends a one-time ticket the API (for the conversation's owner) or
      the tool (for the agent's browser) minted, and swaps it for an
      HttpOnly cookie on that preview's name alone, valid an hour from the
      last request. Every other request needs that cookie, for that
      preview, from the record's owner; a page load without one is sent to
      Motet to open the preview there. Each allowed request becomes a
      channel on the preview's workspace connection, spliced to the
      preview's port on the workspace's ``localhost``: HTTP/1.1 (one
      request per channel, ``Connection: close``) and WebSocket
      (``Upgrade``, then both ways until either end closes).

    What it answers instead of the app: an ended preview's page (and why),
    an "asleep" page while the workspace holds no connection (its **Wake
    it** opens Motet, where the owner wakes it; nothing here wakes
    anything), a "not answering" page when the app refuses the port, and a
    refusal for a forged, spent or another person's link or cookie.

    The request the app gets: ``Host: localhost:<port>`` (dev servers
    refuse names they do not know), ``X-Forwarded-Host`` and
    ``X-Forwarded-Proto`` with the preview's own, the preview cookie taken
    out of ``Cookie``, and ``Connection: close`` on anything but an
    upgrade. Nothing of Motet's sign-in reaches the preview origin: the
    ticket is spent at the first request and the session cookie names
    nothing but this preview.

    Each HTTP request through the relay counts as the tenant's activity
    (``touch``, at most once per ``activity_every_seconds`` a tenant) and
    as the preview's use (``last_request_at``); WebSocket frames do not.

Dependencies:
    - motet.core.previews.store: records, tickets, sessions, the announcement
    - motet_sdk.link.relay: the frames
    - .pages: the relay's own pages
    - asyncio / ssl (stdlib): the listeners

Usage:
    relay = PreviewRelay(PreviewRelayConfig.from_env(), store=PreviewStore(), touch=touch_tenant)
    await relay.serve_forever()

    # Tests: any free ports
    relay = PreviewRelay(PreviewRelayConfig(listen_port=0, http_port=0, public_url="http://preview.localhost:8095",
                                            dial="tcp://127.0.0.1:6395", motet_url="http://localhost:8000"), store=...)
    await relay.start()

Notes:
    - One workspace connection per preview: a newer one replaces the older.
    - The ping round (``ping_interval_seconds``) pings each workspace, drops
      a silent one, refuses (``REFUSED``, ``ended``) one whose record ended
      meanwhile, and loads a renewed certificate.
    - Store calls are blocking and run off the event loop.
    - With ``tls_cert`` set, a relay started before the files exist waits
      for them before it listens.
"""

from __future__ import annotations

import asyncio
import os
import ssl
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlsplit

import structlog

from motet.core.previews.store import ENDED_REASONS, Grant, PreviewRecord, PreviewStore, RelaySettings, preview_id_of_host
from motet_sdk.link import relay as proto

from .pages import page

logger = structlog.get_logger(__name__)

ENTER_PATH = "/__motet/enter"
COOKIE_NAME = "motet_preview"
SECURE_COOKIE_NAME = "__Host-motet_preview"
MAX_HEAD_BYTES = 64 << 10
# Headers the relay sets on the app's request itself.
_DROPPED_HEADERS = frozenset({"host", "connection", "keep-alive", "proxy-connection", "x-forwarded-host",
                              "x-forwarded-proto", "x-forwarded-for", "x-real-ip"})

Touch = Callable[[str], None]


@dataclass(frozen=True, kw_only=True)
class PreviewRelayConfig:
    """Where the relay listens and what it announces."""

    listen_port: int
    http_port: int
    listen_host: str = "0.0.0.0"
    http_host: str = "0.0.0.0"
    public_url: str = ""  # the preview base URL; empty serves no previews
    dial: str = ""  # what workspaces dial (tls:// or tcp://), announced with public_url
    motet_url: str = ""  # Motet's own origin, where the owner opens and wakes a preview
    tls_cert: str = ""
    tls_key: str = ""
    hello_timeout_seconds: float = 10.0
    head_timeout_seconds: float = 30.0
    attach_timeout_seconds: float = 10.0
    ping_interval_seconds: float = 30.0
    missed_pings: int = 3
    activity_every_seconds: float = 30.0
    # How often a relay waiting for its certificate looks again.
    certificate_wait_seconds: float = 30.0

    @property
    def secure(self) -> bool:
        return self.public_url.startswith("https://")

    @property
    def cookie_name(self) -> str:
        return SECURE_COOKIE_NAME if self.secure else COOKIE_NAME

    @classmethod
    def from_env(cls) -> "PreviewRelayConfig":
        """The config from ``MOTET_PREVIEW_RELAY_*``. Raises ``ValueError`` for a listen address that is not host:port."""
        host, port = proto.parse_host_port(os.environ.get("MOTET_PREVIEW_RELAY_LISTEN", "0.0.0.0:6395"),
                                           what="MOTET_PREVIEW_RELAY_LISTEN")
        http_host, http_port = proto.parse_host_port(os.environ.get("MOTET_PREVIEW_RELAY_HTTP_LISTEN", "0.0.0.0:8095"),
                                                     what="MOTET_PREVIEW_RELAY_HTTP_LISTEN")
        return cls(
            listen_host=host, listen_port=port, http_host=http_host, http_port=http_port,
            public_url=os.environ.get("MOTET_PREVIEW_RELAY_PUBLIC_URL", "").strip().rstrip("/"),
            dial=os.environ.get("MOTET_PREVIEW_RELAY_DIAL", "").strip(),
            motet_url=os.environ.get("MOTET_PREVIEW_RELAY_MOTET_URL", "").strip().rstrip("/"),
            tls_cert=os.environ.get("MOTET_PREVIEW_RELAY_TLS_CERT", ""),
            tls_key=os.environ.get("MOTET_PREVIEW_RELAY_TLS_KEY", ""),
            ping_interval_seconds=float(os.environ.get("MOTET_PREVIEW_RELAY_PING_SECONDS", "30")),
        )

    def ssl_context(self) -> Optional[ssl.SSLContext]:
        if not self.tls_cert:
            return None
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(self.tls_cert, self.tls_key or None)
        return ctx


@dataclass
class _Channel:
    browser: asyncio.StreamWriter
    opened: "asyncio.Future[bool]"


@dataclass(eq=False)
class _Workspace:
    """One preview's workspace connection and the browser channels on it."""

    preview_id: str
    tenant_id: str
    port: int
    frames: proto.FrameWriter
    channels: Dict[int, _Channel] = field(default_factory=dict)
    last_seen: float = field(default_factory=time.monotonic)

    def close(self) -> None:
        for channel in self.channels.values():
            if not channel.opened.done():
                channel.opened.set_result(False)
            channel.browser.close()
        self.channels.clear()
        self.frames.close()


@dataclass
class _Head:
    """A browser request's head as it arrived."""

    method: str
    target: str
    version: str
    headers: List[Tuple[str, str]]

    def header(self, name: str) -> str:
        wanted = name.lower()
        return next((value for key, value in self.headers if key.lower() == wanted), "")

    @property
    def path(self) -> str:
        return urlsplit(self.target).path

    @property
    def query(self) -> Dict[str, List[str]]:
        return parse_qs(urlsplit(self.target).query)

    @property
    def upgrade(self) -> bool:
        return bool(self.header("upgrade")) and "upgrade" in self.header("connection").lower()

    @property
    def navigation(self) -> bool:
        return self.method == "GET" and "text/html" in self.header("accept")


def _cookies(header: str) -> List[Tuple[str, str]]:
    pairs = []
    for part in header.split(";"):
        name, eq, value = part.strip().partition("=")
        if eq and name:
            pairs.append((name, value))
    return pairs


class PreviewRelay:
    """The relay process: workspaces dial in per preview, browsers reach them through it."""

    def __init__(self, config: PreviewRelayConfig, *, store: PreviewStore, touch: Optional[Touch] = None) -> None:
        self.config = config
        self.store = store
        self._touch = touch
        self._workspaces: Dict[str, _Workspace] = {}
        self._next_channel = 0
        self._touched: Dict[str, float] = {}
        self._used: Dict[str, float] = {}
        self._servers: List[asyncio.base_events.Server] = []
        self._ssl: Optional[ssl.SSLContext] = None
        self._certificate: tuple = ()
        self._pinger: Optional["asyncio.Future[None]"] = None
        self.listen_port = 0
        self.http_port = 0

    # --- lifecycle ---

    async def start(self) -> None:
        """Announce the relay (or withdraw it with no public URL), then listen on both ports."""
        if self.config.public_url and self.config.dial:
            await asyncio.to_thread(self.store.announce_relay,
                                    RelaySettings(base_url=self.config.public_url, dial=self.config.dial))
        else:
            await asyncio.to_thread(self.store.withdraw_relay)
            logger.warning("preview_relay_serves_no_previews", reason="MOTET_PREVIEW_RELAY_PUBLIC_URL or _DIAL unset")
        if self.config.tls_cert and not self._certificate_stamp():
            logger.warning("preview_relay_waiting_for_certificate", cert=self.config.tls_cert)
            while not self._certificate_stamp():
                await asyncio.sleep(self.config.certificate_wait_seconds)
        self._ssl = self.config.ssl_context()
        self._certificate = self._certificate_stamp()
        workspaces = await asyncio.start_server(self._serve_workspace, self.config.listen_host,
                                                self.config.listen_port, ssl=self._ssl)
        browsers = await asyncio.start_server(self._serve_http, self.config.http_host, self.config.http_port,
                                              limit=MAX_HEAD_BYTES)
        self._servers = [workspaces, browsers]
        self.listen_port = workspaces.sockets[0].getsockname()[1]
        self.http_port = browsers.sockets[0].getsockname()[1]
        self._pinger = asyncio.ensure_future(self._ping_loop())
        logger.info("preview_relay_listening", listen_port=self.listen_port, http_port=self.http_port,
                    tls=bool(self._ssl), public_url=self.config.public_url)

    async def serve_forever(self) -> None:
        if not self._servers:
            await self.start()
        await self._servers[1].serve_forever()

    async def close(self) -> None:
        if self._pinger is not None:
            self._pinger.cancel()
        for server in self._servers:
            server.close()
        for workspace in list(self._workspaces.values()):
            workspace.close()

    def snapshot(self) -> Dict[str, int]:
        return {"previews": len(self._workspaces), "channels": sum(len(w.channels) for w in self._workspaces.values())}

    def _certificate_stamp(self) -> tuple:
        try:
            return tuple((st.st_mtime_ns, st.st_size) for st in map(os.stat, [p for p in (self.config.tls_cert,
                                                                                           self.config.tls_key) if p]))
        except OSError:
            return ()

    def _reload_certificate_if_changed(self) -> None:
        stamp = self._certificate_stamp()
        if self._ssl is None or not stamp or stamp == self._certificate:
            return
        try:
            self._ssl.load_cert_chain(self.config.tls_cert, self.config.tls_key or None)
        except (OSError, ssl.SSLError) as exc:  # a half-written renewal: keep the loaded one, try next round
            logger.error("preview_relay_certificate_reload_failed", error=str(exc), error_type=type(exc).__name__)
            return
        self._certificate = stamp
        logger.info("preview_relay_certificate_reloaded")

    # --- the workspace side ---

    async def _refuse(self, writer: asyncio.StreamWriter, reason: str, *, ended: bool = False) -> None:
        frames = proto.FrameWriter(writer)
        try:
            await frames.send_json(proto.REFUSED, {"reason": reason, "ended": ended})
        except (ConnectionError, OSError) as exc:
            logger.info("preview_relay_refusal_not_delivered", reason=reason, error_type=type(exc).__name__)
        frames.close()

    async def _serve_workspace(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            hello = await asyncio.wait_for(proto.read_frame(reader), self.config.hello_timeout_seconds)
        except (asyncio.TimeoutError, proto.RelayError):
            writer.close()
            return
        if hello is None or hello.kind != proto.HELLO_PREVIEW:
            await self._refuse(writer, "the first frame must be a preview hello")
            return
        try:
            body = hello.json()
        except ValueError:
            await self._refuse(writer, "a hello that is not JSON")
            return
        if body.get("protocol") not in proto.PREVIEW_SEAT_PROTOCOLS:
            await self._refuse(writer, f"this relay speaks {proto.PREVIEW_PROTOCOL}")
            return
        preview_id = str(body.get("preview_id") or "")
        record = await asyncio.to_thread(self.store.verify_dial, str(body.get("token") or ""), preview_id)
        if record is None:
            logger.warning("preview_relay_workspace_refused", preview_id=preview_id)
            await self._refuse(writer, "this preview is not open, or the token is not its", ended=True)
            return
        workspace = _Workspace(preview_id=preview_id, tenant_id=record.tenant_id, port=record.port,
                               frames=proto.FrameWriter(writer))
        previous = self._workspaces.get(preview_id)
        if previous is not None:
            previous.close()
        self._workspaces[preview_id] = workspace
        await workspace.frames.send(proto.WELCOME)
        await asyncio.to_thread(self.store.update, record.tenant_id, preview_id, live=True)
        logger.info("preview_relay_workspace_connected", preview_id=preview_id, tenant_id=record.tenant_id)
        try:
            while True:
                frame = await proto.read_frame(reader)
                if frame is None:
                    break
                workspace.last_seen = time.monotonic()
                channel = workspace.channels.get(frame.channel)
                if frame.kind == proto.ENDED:
                    reason = str(frame.json().get("reason") or "process_stopped")
                    if reason not in ENDED_REASONS:
                        reason = "process_stopped"
                    await asyncio.to_thread(self.store.end, record.tenant_id, preview_id, reason)
                    await workspace.frames.send_json(proto.REFUSED, {"reason": reason, "ended": True})
                    break
                if channel is None:
                    continue  # a channel already over
                if frame.kind == proto.ATTACHED and not channel.opened.done():
                    channel.opened.set_result(True)
                elif frame.kind == proto.DATA:
                    channel.browser.write(frame.payload)
                    await channel.browser.drain()
                elif frame.kind == proto.DETACHED:
                    workspace.channels.pop(frame.channel, None)
                    if channel.opened.done():
                        channel.browser.close()
                    else:  # refused before it opened: the browser side answers its 502 page and closes
                        channel.opened.set_result(False)
        except (proto.RelayError, ConnectionError, OSError, ValueError) as exc:
            logger.info("preview_relay_workspace_connection_lost", preview_id=preview_id, error=str(exc),
                        error_type=type(exc).__name__)
        finally:
            workspace.close()
            if self._workspaces.get(preview_id) is workspace:
                del self._workspaces[preview_id]
                await asyncio.to_thread(self.store.update, record.tenant_id, preview_id, live=False)
            logger.info("preview_relay_workspace_disconnected", preview_id=preview_id)

    # --- the browser side ---

    async def _serve_http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(self._read_head(reader), self.config.head_timeout_seconds)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError,
                ConnectionError):
            writer.close()
            return
        try:
            await self._route(head, reader, writer)
        except (ConnectionError, OSError) as exc:
            logger.info("preview_relay_browser_connection_lost", error_type=type(exc).__name__)
        finally:
            writer.close()

    @staticmethod
    async def _read_head(reader: asyncio.StreamReader) -> _Head:
        raw = await reader.readuntil(b"\r\n\r\n")
        lines = raw.decode("latin-1").split("\r\n")
        method, target, version = lines[0].split(" ", 2)
        headers = []
        for line in lines[1:]:
            if line:
                name, _, value = line.partition(":")
                headers.append((name.strip(), value.strip()))
        return _Head(method, target, version, headers)

    async def _answer(self, writer: asyncio.StreamWriter, status: str, body: bytes, *,
                      headers: Tuple[Tuple[str, str], ...] = (), content_type: str = "text/html; charset=utf-8") -> None:
        lines = [f"HTTP/1.1 {status}", f"Content-Type: {content_type}", f"Content-Length: {len(body)}",
                 "Cache-Control: no-store", "X-Content-Type-Options: nosniff", "Referrer-Policy: no-referrer",
                 "Connection: close", *[f"{k}: {v}" for k, v in headers]]
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)
        await writer.drain()

    def _motet(self, path: str) -> str:
        return f"{self.config.motet_url}{path}"

    def _open_link(self, preview_id: str, target: str, *, wake: bool = False) -> str:
        """Motet's page that opens (or wakes, then opens) this preview for the signed-in owner."""
        extra = "&wake=1" if wake else ""
        return self._motet(f"/chat?open_preview={preview_id}{extra}&path={quote(target, safe='')}")

    async def _route(self, head: _Head, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        preview_id = preview_id_of_host(head.header("host"), self.config.public_url) if self.config.public_url else None
        if preview_id is None:
            await self._answer(writer, "404 Not Found", page("No preview here", "This address is not a preview."))
            return
        if head.path == ENTER_PATH:
            await self._enter(head, writer, preview_id)
            return
        cookie = next((v for k, v in _cookies(head.header("cookie")) if k == self.config.cookie_name), "")
        grant = await asyncio.to_thread(self.store.session, cookie) if cookie else None
        if grant is None or grant.preview_id != preview_id:
            if head.navigation:
                await self._answer(writer, "302 Found", b"", headers=(("Location", self._open_link(preview_id, head.target)),))
            else:
                await self._answer(writer, "401 Unauthorized", b"open this preview from Motet\n",
                                   content_type="text/plain; charset=utf-8")
            return
        record = await asyncio.to_thread(self.store.get, grant.tenant_id, preview_id)
        if not await self._may_serve(writer, record, grant):
            return
        assert record is not None
        workspace = self._workspaces.get(preview_id)
        if workspace is None:
            await self._answer(writer, "503 Service Unavailable", page(
                "This preview is asleep",
                f"The chat's workspace was put to sleep, so {record.process} is not running right now. Wake it to "
                "carry on; it starts again as it was.",
                link=("Wake it", self._open_link(preview_id, head.target, wake=True))))
            return
        await self._used_now(record)
        await self._splice(head, reader, writer, workspace, record)

    async def _may_serve(self, writer: asyncio.StreamWriter, record: Optional[PreviewRecord], grant: Grant) -> bool:
        """Answer an ended, gone or another person's preview; True when the request may go on."""
        back = ("Back to Motet", self._motet("/chat"))
        if record is None:
            await self._answer(writer, "410 Gone", page("This preview ended", "It no longer exists.", link=back))
            return False
        if not record.is_open:
            why = ENDED_REASONS.get(record.ended_reason, "it ended")
            await self._answer(writer, "410 Gone", page("This preview ended", f"It ended because {why}.", link=back))
            return False
        if record.owner_id != grant.principal_id or record.tenant_id != grant.tenant_id:
            logger.warning("preview_relay_session_refused", preview_id=record.id, reason="not the owner")
            await self._answer(writer, "403 Forbidden", page("Not your preview",
                                                             "Only the person who owns this chat can open it."))
            return False
        return True

    async def _enter(self, head: _Head, writer: asyncio.StreamWriter, preview_id: str) -> None:
        """Spend a one-time ticket for a session cookie on this preview's name; then the page it names."""
        ticket = (head.query.get("t") or [""])[0]
        grant = await asyncio.to_thread(self.store.spend_ticket, ticket) if ticket else None
        if grant is None or grant.preview_id != preview_id:
            logger.warning("preview_relay_ticket_refused", preview_id=preview_id, spent_or_forged=True)
            await self._answer(writer, "403 Forbidden", page(
                "This link does not open the preview", "It was used already, has expired, or is not this "
                "preview's. Open the preview again from Motet.", link=("Open it from Motet",
                                                                       self._open_link(preview_id, "/"))))
            return
        record = await asyncio.to_thread(self.store.get, grant.tenant_id, preview_id)
        if not await self._may_serve(writer, record, grant):
            return
        cookie = await asyncio.to_thread(self.store.open_session, grant)
        target = (head.query.get("next") or ["/"])[0]
        if not target.startswith("/") or target.startswith("//") or "\\" in target:
            target = "/"
        attributes = "Path=/; HttpOnly; SameSite=Lax" + ("; Secure" if self.config.secure else "")
        logger.info("preview_relay_session_opened", preview_id=preview_id, tenant_id=grant.tenant_id)
        await self._answer(writer, "302 Found", b"", headers=(
            ("Location", target), ("Set-Cookie", f"{self.config.cookie_name}={cookie}; {attributes}")))

    async def _used_now(self, record: PreviewRecord) -> None:
        """The request counts as the tenant's activity and the preview's use, each at most once a period."""
        now = time.time()
        every = self.config.activity_every_seconds
        if now - self._used.get(record.id, 0.0) >= every:
            self._used[record.id] = now
            await asyncio.to_thread(self.store.update, record.tenant_id, record.id, last_request_at=now)
        if self._touch is not None and now - self._touched.get(record.tenant_id, 0.0) >= every:
            self._touched[record.tenant_id] = now
            try:
                await asyncio.to_thread(self._touch, record.tenant_id)
            except Exception as exc:  # the request is still served; the idle clock is a best effort per period
                logger.error("preview_relay_activity_failed", tenant_id=record.tenant_id, error=str(exc),
                             error_type=type(exc).__name__)

    def _app_head(self, head: _Head, port: int) -> bytes:
        """The head the app gets: its own Host, the preview's as X-Forwarded-*, the preview cookie taken out."""
        lines = [f"{head.method} {head.target} {head.version}"]
        for name, value in head.headers:
            lower = name.lower()
            if lower in _DROPPED_HEADERS:
                continue
            if lower == "cookie":
                value = "; ".join(f"{k}={v}" for k, v in _cookies(value) if k not in (COOKIE_NAME, SECURE_COOKIE_NAME))
                if not value:
                    continue
            lines.append(f"{name}: {value}")
        scheme = "https" if self.config.secure else "http"
        lines += [f"Host: localhost:{port}", f"X-Forwarded-Host: {head.header('host')}", f"X-Forwarded-Proto: {scheme}",
                  "Connection: Upgrade" if head.upgrade else "Connection: close"]
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")

    async def _splice(self, head: _Head, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                      workspace: _Workspace, record: PreviewRecord) -> None:
        self._next_channel += 1
        channel_id = self._next_channel
        channel = _Channel(browser=writer, opened=asyncio.get_running_loop().create_future())
        workspace.channels[channel_id] = channel
        try:
            await workspace.frames.send(proto.ATTACHED, channel_id)
            try:
                opened = await asyncio.wait_for(asyncio.shield(channel.opened), self.config.attach_timeout_seconds)
            except asyncio.TimeoutError:
                opened = False
            if not opened:
                await self._answer(writer, "502 Bad Gateway", page(
                    "The app is not answering", f"Nothing in the workspace answers on port {record.port}. The agent "
                    f"can check that {record.process} is running."))
                return
            await workspace.frames.send(proto.DATA, channel_id, self._app_head(head, record.port))
            while True:
                data = await reader.read(proto.MAX_PAYLOAD)
                if not data or channel_id not in workspace.channels:
                    break
                await workspace.frames.send(proto.DATA, channel_id, data)
            # The browser stopped sending: wait for the app to finish its answer (the workspace detaches).
            while channel_id in workspace.channels and not writer.is_closing():
                await asyncio.sleep(0.05)
        finally:
            if workspace.channels.pop(channel_id, None) is not None:
                try:
                    await workspace.frames.send(proto.DETACHED, channel_id)
                except (ConnectionError, OSError) as exc:  # the workspace connection is going; it ends every channel
                    logger.info("preview_relay_detach_not_delivered", preview_id=record.id,
                                error_type=type(exc).__name__)

    # --- liveness ---

    async def _ping_loop(self) -> None:
        interval = self.config.ping_interval_seconds
        while True:
            await asyncio.sleep(interval)
            self._reload_certificate_if_changed()
            cutoff = time.monotonic() - interval * self.config.missed_pings
            for workspace in list(self._workspaces.values()):
                if workspace.last_seen < cutoff:
                    logger.info("preview_relay_workspace_silent", preview_id=workspace.preview_id)
                    workspace.close()
                    continue
                record = await asyncio.to_thread(self.store.get, workspace.tenant_id, workspace.preview_id)
                try:
                    if record is None or not record.is_open:
                        await workspace.frames.send_json(proto.REFUSED, {"reason": "ended", "ended": True})
                        workspace.close()
                    else:
                        await workspace.frames.send(proto.PING)
                except (ConnectionError, OSError) as exc:
                    logger.info("preview_relay_ping_failed", preview_id=workspace.preview_id,
                                error_type=type(exc).__name__)
                    workspace.close()


__all__ = ["COOKIE_NAME", "ENTER_PATH", "PreviewRelay", "PreviewRelayConfig", "SECURE_COOKIE_NAME"]
