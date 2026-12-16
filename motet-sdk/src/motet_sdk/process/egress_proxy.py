"""
Motet SDK - The egress proxy a bundle process reaches the internet through

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    The bundle process's only way out of its seat. The process runs with
    no network of its own (bubblewrap ``--unshare-net`` in a Firecracker
    guest, ``--network none`` for the Docker bundle container); the SDK
    forwards ``127.0.0.1`` inside the sandbox to this proxy's Unix socket
    in the seat's socket directory (``motet_sdk.process.egress``), and
    advertises it as ``HTTP_PROXY`` / ``HTTPS_PROXY``. The proxy answers
    ``CONNECT host:port`` (HTTPS and any TLS) and absolute-form plain HTTP
    requests, resolves the name itself, and connects only to public
    addresses: never private ranges, loopback or link-local, so never the
    seat's own services or the platform's endpoints. Everything the
    bundle's code needs from the platform goes through upcalls.

    ``hosts`` narrows it to a list in the device's host syntax
    (``motet_sdk.link.device_home.host_allowed``): a skill workspace whose
    install allows only some hosts, or none (an empty list), runs its
    calls behind one, and any other host is answered 403 with the reason.
    ``None``, the bundle process's, admits any public host.

    ``upstreams`` are a skill's credentialed upstreams (``Upstream``: a
    name, one host, one header and the value the owning worker resolved
    for the call). A script sends a plain request to
    ``http://127.0.0.1:<port>/<name>/<path>``; the proxy is the HTTPS
    client to ``https://<host>/<path>``, with the header set to the value,
    so the script never holds the secret and the header goes to that host
    only. The host must also be one the proxy's ``hosts`` admit.

    ``intercepts`` are the credentials a workspace holds for a person
    (``motet_sdk.process.egress_intercept``): for a ``CONNECT`` to port
    443 of a host one of them names, the proxy ends the TLS itself with
    that host's leaf certificate and carries each request to the real
    host with the credential's header set and its access level checked.
    Every other host is the plain tunnel, unopened. The address rule,
    the host list, the connection limit and the quiesce apply to an
    intercepted connection as to any other.

    The seat's runtime serves it (``motet.core.bundles.process.egress``),
    and so does the local runtime stand-in (``motet_sdk.local_runtime``),
    so code that assumed a raw network fails on a laptop as it would in a
    seat. The device's network proxy (``motet_device.network``) uses its
    address rule (``refused_address``) and request parser
    (``parse_request``).

Dependencies:
    - socket, threading, ipaddress (stdlib): one thread per direction per tunnel
    - ssl (stdlib): the HTTPS client to a credentialed upstream, with the system's CA store
    - motet_sdk.link.device_home: ``host_allowed``, the listed-host rule (``_device_home`` when
      the files are copied flat into a Docker workspace's gate)
    - motet_sdk.process.egress_intercept: the intercept path (``_egress_intercept`` when copied flat)

Usage:
    proxy = EgressProxy("/run/motet/bundle/egress.sock", bundle_id="hosted-demo")
    proxy.start()
    listed = EgressProxy("/run/motet/workspace-egress/egress.sock", hosts=("api.deepl.com",))
    listed.hosts = ()      # set per request: the next connection is refused "no network"
    listed.upstreams = parse_upstreams([{"name": "deepl", "host": "api.deepl.com",
                                         "header": "Authorization", "value": "DeepL-Auth-Key ..."}])
    listed.intercepts = parse_intercepts(rows, key_dir="/run/motet/gate")   # a person's credentials, by host
    ...
    proxy.close()          # quiesce or stop: no socket survives into a snapshot

Notes:
    - ``destination_refusal`` is the policy; every resolved address of a
      name must be public (``refused_address``: not loopback, link-local,
      private, CGNAT, multicast or reserved, also inside an IPv4-mapped,
      6to4 or NAT64 IPv6 address), so a name that resolves to both kinds is
      refused.
    - ``parse_request`` carries one request per connection: a plain HTTP
      request goes upstream with ``Connection: close``, so a client cannot
      send a second request for another host down the same tunnel.
    - Limits: ``MOTET_BUNDLE_EGRESS_MAX_TUNNELS`` (default 64) open tunnels,
      a 10 s connect timeout, and tunnels idle past
      ``MOTET_BUNDLE_EGRESS_IDLE_SECONDS`` (default 300) are closed.
    - ``close`` closes the listener and every open tunnel; ``start`` binds a
      fresh listener (a wake after a snapshot).
    - A credentialed request is one request per connection too: the body
      goes up by its ``Content-Length`` (a chunked body is answered 411),
      any header of the upstream's name the script sent is dropped, and the
      answer comes back as the upstream sends it. Nothing logs a request
      head or a value; ``repr(Upstream)`` hides the value.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import ssl
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple
from urllib.parse import urlsplit

try:
    from motet_sdk.link.device_home import host_allowed
    from motet_sdk.process.egress_intercept import InterceptError, Intercepts, serve_intercepted
except ImportError:  # a Docker workspace's gate: the files are copied flat
    from _device_home import host_allowed  # type: ignore[no-redef]
    from _egress_intercept import InterceptError, Intercepts, serve_intercepted  # type: ignore[no-redef]

_logger = logging.getLogger("motet_sdk.egress")


def _stdlib_log(level: str, event: str, **fields: object) -> None:
    getattr(_logger, level, _logger.info)("%s %s", event, " ".join(f"{k}={v}" for k, v in fields.items()))


EGRESS_SOCKET_NAME = "egress.sock"
ENV_MAX_TUNNELS = "MOTET_BUNDLE_EGRESS_MAX_TUNNELS"
ENV_IDLE_SECONDS = "MOTET_BUNDLE_EGRESS_IDLE_SECONDS"
DEFAULT_MAX_TUNNELS = 64
DEFAULT_IDLE_S = 300.0
CONNECT_TIMEOUT_S = 10.0
MAX_HEAD_BYTES = 16 * 1024
CHUNK = 64 * 1024
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
UPSTREAM_PORT = 443
# A credentialed upstream's name: the first segment of the script's path and
# the ``MOTET_UPSTREAM_<NAME>`` variable that names its base URL.
UPSTREAM_NAME = re.compile(r"[a-z0-9][a-z0-9_]{0,63}")
_UPSTREAM_HOST = re.compile(r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
_HEADER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
# Headers a credential may not set: the proxy owns the request's framing and its host.
RESERVED_HEADERS = frozenset({
    "host", "connection", "keep-alive", "content-length", "transfer-encoding", "te", "trailer", "upgrade",
    "expect", "proxy-authorization", "proxy-connection",
})


class EgressRefused(Exception):
    """A request the proxy will not carry; ``status`` is the HTTP status it answers."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


def refused_address(address: str) -> Optional[str]:
    """Why ``address`` is not a public destination, or None when it is."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            return refused_address(str(embedded))
    if ip.is_loopback:
        return "a loopback address"
    if ip.is_link_local:
        return "a link-local address (cloud metadata lives there)"
    if ip.is_private:
        return "a private address"
    if ip.is_multicast or not ip.is_global:
        return "not a public address"
    return None


def destination_refusal(host: str, port: int, *, resolve=socket.getaddrinfo) -> Tuple[Optional[str], List[str]]:
    """(why ``host:port`` is refused or None, the addresses it resolved to)."""
    if not host or not (0 < int(port) < 65536):
        return f"no destination in {host!r}:{port}", []
    try:
        infos = resolve(host, int(port), type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        return f"{host!r} does not resolve ({exc})", []
    addresses = sorted({info[4][0] for info in infos})
    if not addresses:
        return f"{host!r} does not resolve", []
    for text in addresses:
        try:
            why = refused_address(text)
        except ValueError:
            return f"{host!r} resolved to {text!r}", addresses
        if why:
            return f"{host!r} resolves to a non-public address ({text}, {why})", addresses
    return None, addresses


def listed_refusal(host: str, hosts: Optional[Tuple[str, ...]]) -> Optional[str]:
    """Why ``host`` is not one of ``hosts``; None when it is, or when no list applies (``hosts`` is None)."""
    if hosts is None or host_allowed(host, hosts):
        return None
    if not hosts:
        return f"{host} refused: no network is allowed here"
    return f"{host} refused: not one of the hosts allowed here ({', '.join(hosts)})"


class Upstream:
    """A credentialed upstream: ``https://host`` with ``header: value`` added. The value never shows in a repr."""

    __slots__ = ("name", "host", "header", "value")

    def __init__(self, name: str, host: str, header: str, value: str) -> None:
        self.name, self.host, self.header, self.value = name, host, header, value

    def __repr__(self) -> str:
        return (f"Upstream(name={self.name!r}, host={self.host!r}, header={self.header!r}, "
                f"value={'<set>' if self.value else '<not set>'})")


def upstream_problem(name: Any, host: Any, header: Any) -> Optional[str]:
    """Why ``name``, ``host`` and ``header`` cannot be a credentialed upstream, or None when they can."""
    if not isinstance(name, str) or not UPSTREAM_NAME.fullmatch(name):
        return f"{name!r} is not a credential name (lowercase letters, digits and _, at most 64)"
    if not isinstance(host, str) or not _UPSTREAM_HOST.fullmatch(host):
        return f"credential {name}: host {host!r} is not one lowercase host name (api.example.com; no *. or address)"
    if not isinstance(header, str) or not _HEADER_NAME.fullmatch(header):
        return f"credential {name}: header {header!r} is not a header name (Authorization, X-Api-Key)"
    if header.lower() in RESERVED_HEADERS or header.lower().startswith("proxy-"):
        return f"credential {name}: the proxy sets {header} itself; name the header the service reads the key from"
    return None


def parse_upstreams(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Upstream]:
    """The wire's ``[{"name", "host", "header", "value"}]`` by name; ValueError with the cause for a row it cannot use."""
    out: Dict[str, Upstream] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError(f"not a credentialed upstream: {type(row).__name__}")
        name, host, header, value = row.get("name"), row.get("host"), row.get("header"), row.get("value") or ""
        problem = upstream_problem(name, host, header) or (None if isinstance(value, str) else
                                                           f"credential {name}: its value is not text")
        if problem:
            raise ValueError(problem)
        out[str(name)] = Upstream(str(name), str(host), str(header), str(value))
    return out


def _read_head(conn: socket.socket) -> Tuple[bytes, bytes]:
    """The request head (through the blank line) and any bytes read past it."""
    data = b""
    while b"\r\n\r\n" not in data:
        if len(data) > MAX_HEAD_BYTES:
            raise EgressRefused(431, "request head too large")
        chunk = conn.recv(4096)
        if not chunk:
            raise EgressRefused(400, "connection closed before the request head")
        data += chunk
    head, rest = data.split(b"\r\n\r\n", 1)
    return head + b"\r\n\r\n", rest


def parse_request(head: bytes) -> Tuple[str, str, int, bytes]:
    """(method, host, port, the head to send upstream: b"" for CONNECT; a plain request with ``Connection: close``)."""
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3:
        raise EgressRefused(400, "malformed request line")
    method, target, version = parts
    if method.upper() == "CONNECT":
        host, _, port = target.rpartition(":")
        host = host.strip("[]")
        if not host or not port.isdigit():
            raise EgressRefused(400, f"CONNECT target {target!r} is not host:port")
        return "CONNECT", host, int(port), b""
    url = urlsplit(target)
    if url.scheme != "http" or not url.hostname:
        raise EgressRefused(400, "only CONNECT and absolute http:// requests are proxied")
    path = url.path or "/"
    if url.query:
        path += "?" + url.query
    kept = [f"{method} {path} {version}"] + [
        line for line in lines[1:]
        if line and not line.lower().startswith(("proxy-connection:", "proxy-authorization:", "connection:", "keep-alive:"))
    ] + ["Connection: close"]
    upstream = ("\r\n".join(kept) + "\r\n\r\n").encode("latin-1")
    return method.upper(), url.hostname, int(url.port or 80), upstream


_ORIGIN_TARGET = re.compile(r"/([^/?]*)(.*)")


def _upstream_target(target: str) -> Tuple[str, str]:
    """(the credential's name, the path to send its host) of an origin-form target ``/<name>/<path>``."""
    match = _ORIGIN_TARGET.fullmatch(target)
    name, path = (match.group(1), match.group(2)) if match else ("", "")
    return name, path if path.startswith("/") else "/" + path


def upstream_request(head: bytes, upstreams: Mapping[str, Upstream]) -> Tuple[str, Upstream, bytes, int]:
    """(method, the upstream, the head to send it, the body's length) for ``METHOD /<name>/<path>``; ``EgressRefused`` else."""
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3:
        raise EgressRefused(400, "malformed request line")
    method, target, version = parts
    name, path = _upstream_target(target)
    upstream = upstreams.get(name)
    if upstream is None:
        raise EgressRefused(403, f"/{name} refused: no credential named {name!r} is approved for this skill")
    if not upstream.value:
        raise EgressRefused(403, f"{upstream.host} refused: the credential {name!r} is not set "
                                 f"(an admin sets the bundle's secret {name!r})")
    kept: List[str] = []
    length = 0
    dropped = ("host:", "connection:", "keep-alive:", "proxy-", upstream.header.lower() + ":")
    for line in lines[1:]:
        lowered = line.lower()
        if not line or lowered.startswith(dropped):
            continue
        if lowered.startswith("transfer-encoding:"):
            raise EgressRefused(411, "send the request body with a Content-Length")
        if lowered.startswith("content-length:"):
            try:
                length = int(line.split(":", 1)[1].strip())
            except ValueError:
                raise EgressRefused(400, "Content-Length is not a number") from None
        kept.append(line)
    sent = [f"{method} {path} {version}", f"Host: {upstream.host}", *kept,
            f"{upstream.header}: {upstream.value}", "Connection: close"]
    return method.upper(), upstream, ("\r\n".join(sent) + "\r\n\r\n").encode("latin-1"), max(length, 0)


def _origin_name(head: bytes) -> Optional[str]:
    """The credential a request line names (``GET /name/...``, the form a credentialed upstream takes); None for another form."""
    first = head.split(b"\r\n", 1)[0].split(b" ")
    if len(first) != 3 or not first[1].startswith(b"/"):
        return None
    return _upstream_target(first[1].decode("latin-1"))[0]


def _tls_client(sock: socket.socket, host: str) -> socket.socket:
    """``sock`` as a TLS client of ``host``, verified against the system's CA store."""
    return ssl.create_default_context().wrap_socket(sock, server_hostname=host)


class EgressProxy:
    """A CONNECT and plain-HTTP proxy on a Unix socket, to public addresses only."""

    def __init__(self, socket_path: str, *, bundle_id: str = "", hosts: Optional[Iterable[str]] = None,
                 resolve=socket.getaddrinfo, connect=socket.create_connection,
                 log: Optional[Callable[..., None]] = None,
                 tls: Callable[[socket.socket, str], socket.socket] = _tls_client) -> None:
        self.socket_path = socket_path
        self.bundle_id = bundle_id
        # The hosts it connects to (the device's syntax); None admits any public host.
        self.hosts: Optional[Tuple[str, ...]] = tuple(hosts) if hosts is not None else None
        # The credentialed upstreams a path names (``parse_upstreams``); set per request like ``hosts``.
        self.upstreams: Dict[str, Upstream] = {}
        # The credentials held for a person, by the hosts they are sent to (``parse_intercepts``); set like ``hosts``.
        self.intercepts: Intercepts = Intercepts()
        self._tls = tls
        # log(level, event, **fields): the runtime passes its structured logger; the default is stdlib logging.
        self._log = log or _stdlib_log
        self._resolve = resolve
        self._connect = connect
        self._listener: Optional[socket.socket] = None
        self._lock = threading.Lock()
        self._open: Set[socket.socket] = set()
        self._closed = threading.Event()
        self.max_tunnels = int(os.environ.get(ENV_MAX_TUNNELS) or DEFAULT_MAX_TUNNELS)
        self.idle_s = float(os.environ.get(ENV_IDLE_SECONDS) or DEFAULT_IDLE_S)
        self.stats: Dict[str, int] = {"tunnels": 0, "refused": 0, "bytes_out": 0, "bytes_in": 0}

    # --- lifecycle ---

    @property
    def listening(self) -> bool:
        return self._listener is not None

    def start(self) -> None:
        with self._lock:
            if self._listener is not None:
                return
            try:
                os.unlink(self.socket_path)
            except FileNotFoundError:
                pass
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(self.socket_path)
            # The sandbox runs as nobody: it must be able to connect.
            os.chmod(self.socket_path, 0o666)
            listener.listen(64)
            self._listener = listener
            self._closed.clear()
        threading.Thread(target=self._accept_loop, args=(listener,), daemon=True, name="bundle-egress").start()

    def close(self) -> None:
        """Close the listener and every tunnel (a quiesce keeps no socket into the snapshot)."""
        with self._lock:
            listener, self._listener = self._listener, None
            sockets, self._open = list(self._open), set()
            self._closed.set()
        for sock in ([listener] if listener is not None else []) + sockets:
            _shut(sock)
        try:
            os.unlink(self.socket_path)
        except FileNotFoundError:
            pass

    # --- serving ---

    def _accept_loop(self, listener: socket.socket) -> None:
        while not self._closed.is_set():
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True, name="bundle-egress-conn").start()

    def _track(self, *socks: socket.socket) -> bool:
        with self._lock:
            if self._closed.is_set():
                return False
            self._open.update(socks)
            return True

    def _untrack(self, *socks: socket.socket) -> None:
        with self._lock:
            for sock in socks:
                self._open.discard(sock)
        for sock in socks:
            try:
                sock.close()
            except OSError:
                pass

    def _answer(self, conn: socket.socket, status: int, reason: str) -> None:
        body = (reason + "\n").encode()
        try:
            conn.sendall(f"HTTP/1.1 {status} {reason[:200]}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                         + body)
        except OSError:
            pass

    def _serve(self, conn: socket.socket) -> None:
        if not self._track(conn):
            conn.close()
            return
        started = time.monotonic()
        host, port, method, name = "", 0, "", ""
        upstream: Optional[socket.socket] = None
        try:
            conn.settimeout(CONNECT_TIMEOUT_S)
            head, rest = _read_head(conn)
            credentialed: Optional[Upstream] = None
            length = 0
            named = _origin_name(head)
            if named is not None:
                known = self.upstreams.get(named)
                # A refusal names the host the credential is for, when it is one.
                name, host, port = named, known.host if known else "", UPSTREAM_PORT if known else 0
                method, credentialed, upstream_head, length = upstream_request(head, self.upstreams)
            else:
                method, host, port, upstream_head = parse_request(head)
            with self._lock:
                busy = len(self._open) // 2 >= self.max_tunnels
            if busy:
                raise EgressRefused(503, f"more than {self.max_tunnels} open connections")
            unlisted = listed_refusal(host, self.hosts)
            if unlisted:
                raise EgressRefused(403, unlisted)
            refusal, addresses = destination_refusal(host, port, resolve=self._resolve)
            if refusal:
                raise EgressRefused(403, refusal)
            held = self.intercepts.match(host) if method == "CONNECT" and port == UPSTREAM_PORT else None
            if held is not None:
                if rest:
                    raise EgressRefused(400, "data was sent before the connection was established")
                sent = self._intercept(conn, host, addresses[0], held)
                self.stats["tunnels"] += 1
                self.stats["bytes_out"] += sent[0]
                self.stats["bytes_in"] += sent[1]
                return
            upstream = self._connect((addresses[0], port), timeout=CONNECT_TIMEOUT_S)
            if credentialed is not None:
                upstream = self._tls(upstream, host)
            if not self._track(upstream):
                raise EgressRefused(503, "the seat is quiescing")
            conn.settimeout(self.idle_s)
            upstream.settimeout(self.idle_s)
            if credentialed is not None:
                sent = self._forward_once(conn, upstream, upstream_head, rest, length)
            else:
                if method == "CONNECT":
                    conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                else:
                    upstream.sendall(upstream_head)
                if rest:
                    upstream.sendall(rest)
                sent = self._pipe(conn, upstream)
            self.stats["tunnels"] += 1
            self.stats["bytes_out"] += sent[0]
            self.stats["bytes_in"] += sent[1]
            self._log("info", "bundle_egress", bundle_id=self.bundle_id, method=method, host=host, port=port,
                      **({"upstream": name} if name else {}),
                      bytes_out=sent[0], bytes_in=sent[1], seconds=round(time.monotonic() - started, 3))
        except EgressRefused as exc:
            self.stats["refused"] += 1
            self._log("warning", "bundle_egress_refused", bundle_id=self.bundle_id, method=method, host=host, port=port,
                      **({"upstream": name} if name else {}), status=exc.status, reason=exc.reason)
            self._answer(conn, exc.status, exc.reason)
        except OSError as exc:
            self._log("info", "bundle_egress_failed", bundle_id=self.bundle_id, host=host, port=port, error=str(exc))
            self._answer(conn, 502, f"could not reach {host}:{port}")
        finally:
            if upstream is not None:
                self._untrack(upstream)
            self._untrack(conn)

    def _intercept(self, conn: socket.socket, host: str, address: str, held: Any) -> Tuple[int, int]:
        """One connection to a host a held credential names: end its TLS here and carry its requests.

        The address is the one the address rule already admitted; each
        upstream connection is this proxy's verified TLS to it, tracked so
        a quiesce closes it. A handshake the client does not finish (it
        does not trust the workspace's CA) ends the connection: nothing is
        tunneled to a host a credential names.
        """
        credential, rule, context = held
        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        client: Optional[socket.socket] = None

        def connect() -> socket.socket:
            upstream = self._tls(self._connect((address, UPSTREAM_PORT), timeout=CONNECT_TIMEOUT_S), host)
            upstream.settimeout(self.idle_s)
            if not self._track(upstream):
                _shut(upstream)
                raise OSError("the seat is quiescing")
            return upstream

        try:
            client = context.wrap_socket(conn, server_side=True)
            if not self._track(client):
                return 0, 0
            client.settimeout(self.idle_s)
            return serve_intercepted(client, host, credential, rule, connect=connect, release=self._untrack,
                                     log=self._log, bundle_id=self.bundle_id, port=UPSTREAM_PORT)
        except (OSError, InterceptError) as exc:
            # ssl.SSLError is an OSError: a failed handshake, a reset, a peer that broke the framing.
            self._log("info", "bundle_egress_failed", bundle_id=self.bundle_id, host=host, port=UPSTREAM_PORT,
                      intercepted=True, credential=credential.name, error=str(exc)[:200],
                      error_type=type(exc).__name__)
            return 0, 0
        finally:
            if client is not None:
                self._untrack(client)

    def _forward_once(self, conn: socket.socket, upstream: socket.socket, head: bytes, rest: bytes,
                      length: int) -> Tuple[int, int]:
        """One credentialed request: the head and ``length`` body bytes up, then the answer down until it ends.

        In turn on one thread: a TLS socket is not read and written from two at once.
        """
        upstream.sendall(head)
        body = rest[:length]
        if body:
            upstream.sendall(body)
        out = len(head) + len(body)
        while out - len(head) < length:
            chunk = conn.recv(min(CHUNK, length - (out - len(head))))
            if not chunk:
                break
            upstream.sendall(chunk)
            out += len(chunk)
        back = 0
        while True:
            chunk = upstream.recv(CHUNK)
            if not chunk:
                break
            conn.sendall(chunk)
            back += len(chunk)
        return out, back

    def _pipe(self, a: socket.socket, b: socket.socket) -> Tuple[int, int]:
        """Copy both ways until either side closes; (bytes a→b, bytes b→a)."""
        counts = [0, 0]

        def _copy(src: socket.socket, dst: socket.socket, index: int) -> None:
            try:
                while True:
                    chunk = src.recv(CHUNK)
                    if not chunk:
                        break
                    dst.sendall(chunk)
                    counts[index] += len(chunk)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        back = threading.Thread(target=_copy, args=(b, a, 1), daemon=True, name="bundle-egress-in")
        back.start()
        _copy(a, b, 0)
        back.join(self.idle_s)
        return counts[0], counts[1]


def _shut(sock: socket.socket) -> None:
    """Shut a socket down, then close it.

    On Linux ``close()`` alone neither wakes a thread blocked in ``recv`` or
    ``accept`` on the socket nor sends the peer an end of stream, so a tunnel
    would outlive a quiesce. ``shutdown`` does both.
    """
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


__all__ = ["EGRESS_SOCKET_NAME", "EgressProxy", "EgressRefused", "RESERVED_HEADERS", "UPSTREAM_NAME", "UPSTREAM_PORT",
           "Upstream", "destination_refusal", "listed_refusal", "parse_request", "parse_upstreams", "refused_address",
           "upstream_problem", "upstream_request"]
