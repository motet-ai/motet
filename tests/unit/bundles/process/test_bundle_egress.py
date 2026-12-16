"""
Motet - Bundle Process Egress Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    The bundle process's only route out: the runtime's egress proxy reaches
    public addresses only, carries CONNECT and plain HTTP, closes every
    tunnel when the seat quiesces; with a host list (a skill workspace's)
    it refuses any other host, naming the list; a bundle seat's proxy is
    held to the hosts the bundle's ``config/exec.yaml`` declares, read
    again at a reload; a credentialed upstream
    gets its header from the proxy, for its host only, and no value shows
    in a log line or a repr; the SDK's loopback
    forwarder carries an ordinary HTTP client through it, and run as a
    script says where it listens; the launchers give the process no
    network and the proxy settings.

Dependencies:
    - motet.core.bundles.process.egress: the runtime's proxy
    - motet_sdk.process.egress_proxy: the destination policy and request parsing
    - motet_sdk.process.egress: the forwarder (run with the SDK on PYTHONPATH)

Usage:
    PYTHONPATH=$PWD/motet-sdk/src pytest tests/unit/bundles/process/test_bundle_egress.py -q

Notes:
    - The destination is a local HTTP server; the proxy is handed a resolver
      that names a public address and a connector that maps it to that
      server, so the policy runs as it would in a seat.
"""

from __future__ import annotations

import http.server
import os
import socket
import tempfile
import threading
import time
import urllib.request

import pytest

from motet.core.bundles.process import launcher as launcher_mod
from motet.core.bundles.process.egress import EgressProxy
from motet_sdk.process.egress_proxy import EgressProxy as SdkEgressProxy
from motet_sdk.process.egress_proxy import EgressRefused, destination_refusal, parse_request, parse_upstreams

PUBLIC = "93.184.216.34"


def _resolver(table):
    def resolve(host, port, type=0):  # noqa: A002 - getaddrinfo's name
        if host not in table:
            raise socket.gaierror(f"unknown host {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, port)) for addr in table[host]]

    return resolve


@pytest.fixture
def short_dir():
    # An AF_UNIX path is at most 108 bytes: keep the socket out of pytest's long tmp paths.
    path = tempfile.mkdtemp(prefix="mbe", dir="/tmp")
    yield path
    for name in os.listdir(path):
        try:
            os.unlink(os.path.join(path, name))
        except OSError:
            pass
    os.rmdir(path)


@pytest.fixture
def origin():
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            body = f"hello {self.path}".encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address
    server.shutdown()


def _proxy(short_dir, origin, table=None):
    def connect(address, timeout=None):
        assert address[0] == PUBLIC, address
        return socket.create_connection(origin, timeout=timeout)

    proxy = EgressProxy(os.path.join(short_dir, "egress.sock"), bundle_id="hosted-demo",
                        resolve=_resolver(table or {"public.test": [PUBLIC]}), connect=connect)
    proxy.start()
    return proxy


def _raw(path: str, request: bytes) -> bytes:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(5)
    sock.connect(path)
    sock.sendall(request)
    data = b""
    try:
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    except socket.timeout:
        pass
    sock.close()
    return data


# --- policy -------------------------------------------------------------------


@pytest.mark.parametrize("address", ["10.0.0.5", "172.31.86.53", "192.168.127.1", "127.0.0.1", "169.254.169.254",
                                     "::1", "fd00::1", "100.64.0.1", "224.0.0.1",
                                     "2002:a9fe:a9fe::", "64:ff9b::a9fe:a9fe"])  # 6to4 and NAT64 of 169.254.169.254
def test_non_public_destinations_are_refused(address):
    reason, resolved = destination_refusal("x.test", 443, resolve=_resolver({"x.test": [address]}))
    assert reason and "non-public" in reason and resolved == [address]


def test_a_public_destination_is_allowed_and_a_mixed_name_is_not():
    assert destination_refusal("p.test", 443, resolve=_resolver({"p.test": [PUBLIC]})) == (None, [PUBLIC])
    reason, _ = destination_refusal("m.test", 443, resolve=_resolver({"m.test": [PUBLIC, "10.0.0.5"]}))
    assert reason and "10.0.0.5" in reason


def test_bad_ports_and_unknown_names_are_refused():
    assert destination_refusal("p.test", 0, resolve=_resolver({"p.test": [PUBLIC]}))[0]
    assert "does not resolve" in destination_refusal("nope.test", 443, resolve=_resolver({}))[0]


def test_requests_parse_to_connect_or_origin_form():
    assert parse_request(b"CONNECT api.example.com:443 HTTP/1.1\r\nHost: x\r\n\r\n")[:3] == ("CONNECT", "api.example.com", 443)
    method, host, port, upstream = parse_request(
        b"GET http://h.test:8080/a?b=1 HTTP/1.1\r\nHost: h.test\r\nProxy-Connection: keep-alive\r\n\r\n")
    assert (method, host, port) == ("GET", "h.test", 8080)
    assert upstream.startswith(b"GET /a?b=1 HTTP/1.1\r\n") and b"Proxy-Connection" not in upstream
    assert upstream.endswith(b"\r\nConnection: close\r\n\r\n")  # one request per connection
    for bad in (b"GET /relative HTTP/1.1\r\n\r\n", b"GET https://h.test/ HTTP/1.1\r\n\r\n", b"CONNECT nope HTTP/1.1\r\n\r\n",
                b"garbage\r\n\r\n"):
        with pytest.raises(EgressRefused):
            parse_request(bad)


# --- the proxy ------------------------------------------------------------------


def test_plain_http_and_connect_reach_a_public_destination(short_dir, origin):
    proxy = _proxy(short_dir, origin)
    try:
        answer = _raw(proxy.socket_path, b"GET http://public.test/x HTTP/1.1\r\nHost: public.test\r\nConnection: close\r\n\r\n")
        assert answer.startswith(b"HTTP/1.0 200") and answer.endswith(b"hello /x")
        answer = _raw(proxy.socket_path, b"CONNECT public.test:443 HTTP/1.1\r\n\r\n"
                                         b"GET /tunnelled HTTP/1.1\r\nHost: public.test\r\nConnection: close\r\n\r\n")
        assert answer.startswith(b"HTTP/1.1 200 Connection established") and answer.endswith(b"hello /tunnelled")
        deadline = time.monotonic() + 5  # a tunnel is counted as its copy threads finish, just after the reply
        while proxy.stats["tunnels"] < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert proxy.stats["tunnels"] == 2 and proxy.stats["refused"] == 0
    finally:
        proxy.close()


def test_a_non_public_destination_gets_403_and_no_connection(short_dir, origin):
    proxy = _proxy(short_dir, origin, {"identity.test": ["192.168.127.1"], "public.test": [PUBLIC]})
    try:
        answer = _raw(proxy.socket_path, b"CONNECT identity.test:16380 HTTP/1.1\r\n\r\n")
        assert answer.startswith(b"HTTP/1.1 403") and b"non-public" in answer
        answer = _raw(proxy.socket_path, b"CONNECT 10.77.3.2:7788 HTTP/1.1\r\n\r\n")
        assert answer.startswith(b"HTTP/1.1 403")
        assert proxy.stats["refused"] == 2 and proxy.stats["tunnels"] == 0
    finally:
        proxy.close()


def test_a_host_list_admits_its_hosts_and_refuses_any_other_naming_the_list(short_dir, origin):
    proxy = _proxy(short_dir, origin, {"public.test": [PUBLIC], "other.test": [PUBLIC],
                                       "169.254.169.254": ["169.254.169.254"]})
    proxy.hosts = ("public.test",)
    try:
        assert _raw(proxy.socket_path, b"GET http://public.test/x HTTP/1.1\r\nHost: public.test\r\n\r\n").endswith(b"hello /x")
        answer = _raw(proxy.socket_path, b"CONNECT other.test:443 HTTP/1.1\r\n\r\n")
        assert answer.startswith(b"HTTP/1.1 403 other.test refused: not one of the hosts allowed here (public.test)")
        # A listed host still resolves to public addresses only.
        proxy.hosts = ("169.254.169.254",)
        assert b"link-local" in _raw(proxy.socket_path, b"CONNECT 169.254.169.254:80 HTTP/1.1\r\n\r\n")
        proxy.hosts = ()
        assert b"no network is allowed here" in _raw(proxy.socket_path, b"CONNECT public.test:443 HTTP/1.1\r\n\r\n")
    finally:
        proxy.close()


def test_the_forwarder_run_as_a_script_says_where_it_listens(short_dir):
    import subprocess
    import sys

    from motet_sdk.process import egress

    child = subprocess.Popen([sys.executable, "-I", egress.__file__, "--socket", os.path.join(short_dir, "e.sock"),
                              "--port", "0"], stdout=subprocess.PIPE, text=True)
    try:
        line = child.stdout.readline()
        assert egress.ready_pid(line) == child.pid and " port=" in line
        assert egress.ready_pid("Traceback (most recent call last):") is None
    finally:
        child.kill()
        child.wait()


def test_close_ends_open_tunnels_and_removes_the_socket(short_dir, origin):
    proxy = _proxy(short_dir, origin)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(5)
    sock.connect(proxy.socket_path)
    sock.sendall(b"CONNECT public.test:443 HTTP/1.1\r\n\r\n")
    assert sock.recv(4096).startswith(b"HTTP/1.1 200")
    proxy.close()
    assert not os.path.exists(proxy.socket_path) and not proxy.listening
    assert sock.recv(4096) == b""  # the tunnel was closed under it
    sock.close()
    # The accept loop wakes and ends too (Linux does not wake a blocked accept on close alone).
    deadline = time.monotonic() + 5
    while any(t.name == "bundle-egress" for t in threading.enumerate()) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not any(t.name == "bundle-egress" for t in threading.enumerate())
    proxy.start()  # a wake opens it again
    assert os.path.exists(proxy.socket_path)
    proxy.close()


# --- the SDK forwarder ----------------------------------------------------------------


def test_an_http_client_goes_out_through_the_forwarder_and_the_proxy(short_dir, origin):
    from motet_sdk.process.egress import EgressForwarder

    proxy = _proxy(short_dir, origin)
    forwarder = EgressForwarder(proxy.socket_path, port=0).start()
    try:
        address = f"http://127.0.0.1:{forwarder.port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": address, "https": address}))
        with opener.open("http://public.test/through", timeout=5) as resp:
            assert resp.read() == b"hello /through"
        with pytest.raises(urllib.error.HTTPError) as refused:
            opener2 = urllib.request.build_opener(urllib.request.ProxyHandler({"http": address}))
            opener2.open("http://unknown.test/", timeout=5)
        assert refused.value.code == 403
    finally:
        forwarder.close()
        proxy.close()


def test_the_forwarder_starts_only_when_the_runtime_names_a_socket():
    from motet_sdk.process.egress import start_from_environment

    assert start_from_environment({}) is None


# --- the launchers --------------------------------------------------------------


def test_bwrap_gives_the_process_no_network_and_the_proxy_settings(tmp_path):
    spec = launcher_mod.LaunchSpec(bundle_id="hosted-demo", bundle_dir=str(tmp_path), socket_path="/run/motet/bundle/s.sock",
                                    slots=8, packages=str(tmp_path), runtime="python3.14")
    launcher = launcher_mod.BwrapLauncher(bwrap="/usr/bin/bwrap", userns=True)
    argv = launcher.argv(spec)
    assert "--unshare-net" in argv
    env = launcher_mod.egress_env(launcher_mod.SANDBOX_SOCKET_DIR)
    assert env["MOTET_BUNDLE_EGRESS_SOCKET"] == "/run/motet/egress.sock"
    assert env["HTTPS_PROXY"] == env["HTTP_PROXY"] == f"http://127.0.0.1:{launcher_mod.EGRESS_PORT}"
    assert launcher.network_isolated and launcher_mod.AttachLauncher.network_isolated
    assert not launcher_mod.PlainLauncher.network_isolated


def test_the_manager_serves_egress_only_for_an_isolated_launcher(short_dir, tmp_path):
    from motet.core.bundles.process.manager import BundleProcess

    plain = BundleProcess("hosted-demo", tmp_path, launcher=launcher_mod.PlainLauncher(),
                          socket_path=os.path.join(short_dir, "s.sock"))
    plain._ensure_egress()
    assert plain._egress is None

    class Isolated(launcher_mod.PlainLauncher):
        network_isolated = True

    isolated = BundleProcess("hosted-demo", tmp_path, launcher=Isolated(), socket_path=os.path.join(short_dir, "s.sock"))
    isolated._ensure_egress()
    try:
        assert isolated._egress is not None and isolated._egress.listening
        assert isolated._egress.socket_path == os.path.join(short_dir, "egress.sock")
    finally:
        isolated._close_egress()
    assert not isolated._egress.listening


def _bundle_tree(root, exec_yaml=None):
    """A bundle's tree with ``config/exec.yaml`` as given (none written for None)."""
    (root / "config").mkdir(parents=True, exist_ok=True)
    if exec_yaml is not None:
        (root / "config" / "exec.yaml").write_text(exec_yaml, encoding="utf-8")
    return root


@pytest.mark.parametrize("exec_yaml, hosts", [
    (None, None),                                                   # no exec.yaml: any public host
    ("runtime: python3.14\n", None),                                # no declaration
    ("network: open\n", None),
    ("network: none\n", ()),
    ("network:\n  hosts: [api.crm.example, '*.files.example']\n", ("api.crm.example", "*.files.example")),
    ("network:\n  hosts: []\n", ()),                                # does not read: no network
    ("network: [oops\n", ()),                                       # not YAML: no network
    ("- a list\n", ()),
])
def test_the_declared_network_is_read_from_the_bundles_exec_file(tmp_path, exec_yaml, hosts):
    from motet.core.bundles.process.manager import bundle_network

    assert bundle_network(_bundle_tree(tmp_path, exec_yaml)) == hosts


def test_a_bundle_seats_proxy_is_held_to_the_hosts_the_bundle_declares(short_dir, tmp_path, origin):
    from motet.core.bundles.process.manager import BundleProcess

    class Isolated(launcher_mod.PlainLauncher):
        network_isolated = True

    def connect(address, timeout=None):
        return socket.create_connection(origin, timeout=timeout)

    listed = _bundle_tree(tmp_path / "v1", "network:\n  hosts: [public.test]\n")
    process = BundleProcess("crm-tools", listed, launcher=Isolated(), socket_path=os.path.join(short_dir, "s.sock"))
    process._ensure_egress()
    try:
        proxy = process._egress
        assert proxy.hosts == ("public.test",)
        proxy._resolve, proxy._connect = _resolver({"public.test": [PUBLIC], "other.test": [PUBLIC]}), connect
        assert _raw(proxy.socket_path, b"GET http://public.test/x HTTP/1.1\r\nHost: public.test\r\n\r\n").endswith(b"hello /x")
        answer = _raw(proxy.socket_path, b"CONNECT other.test:443 HTTP/1.1\r\n\r\n")
        assert answer.startswith(b"HTTP/1.1 403 other.test refused: not one of the hosts allowed here (public.test)")
        # Asked again for the same tree, the file is not read again.
        (listed / "config" / "exec.yaml").write_text("network: open\n", encoding="utf-8")
        process._ensure_egress()
        assert proxy.hosts == ("public.test",)
        # A reload names the new code's tree: the same proxy holds its list from the next connection.
        process.bundle_dir, process._network_dir = _bundle_tree(tmp_path / "v2", "network: none\n"), None
        process._ensure_egress()
        assert process._egress is proxy and proxy.hosts == ()
        assert b"no network is allowed here" in _raw(proxy.socket_path, b"CONNECT public.test:443 HTTP/1.1\r\n\r\n")
        # A version that declares none reaches any public host again.
        process.bundle_dir, process._network_dir = _bundle_tree(tmp_path / "v3"), None
        process._ensure_egress()
        assert proxy.hosts is None
    finally:
        process._close_egress()


def test_a_launcher_that_leaves_the_process_the_seats_network_cannot_hold_it_to_a_list(short_dir, tmp_path):
    import structlog.testing

    from motet.core.bundles.process.manager import BundleProcess

    tree = _bundle_tree(tmp_path, "network:\n  hosts: [api.crm.example]\n")
    plain = BundleProcess("crm-tools", tree, launcher=launcher_mod.PlainLauncher(),
                          socket_path=os.path.join(short_dir, "s.sock"))
    with structlog.testing.capture_logs() as logs:
        plain._ensure_egress()
        plain._ensure_egress()
    assert plain._egress is None
    said = [line for line in logs if line["event"] == "bundle_network_not_enforced"]
    assert len(said) == 1 and said[0]["hosts"] == ["api.crm.example"] and said[0]["log_level"] == "warning"


def test_a_refused_or_failed_destination_is_a_line_on_the_tenants_seat_log(monkeypatch):
    from motet.core.bundles.process import egress as runtime_egress
    from motet.core.seat import tenant_log

    told = []
    monkeypatch.setattr(tenant_log, "emit", lambda line, **kw: told.append((line, kw)))
    runtime_egress.log_egress("warning", "bundle_egress_refused", bundle_id="sales", method="CONNECT", host="10.0.0.5",
                        port=443, status=403, reason="not a public address")
    runtime_egress.log_egress("info", "bundle_egress_failed", bundle_id="sales", host="example.com", port=443,
                        error="timed out")
    runtime_egress.log_egress("info", "bundle_egress_allowed", bundle_id="sales", host="example.com", port=443)
    assert told == [
        ("egress refused: CONNECT 10.0.0.5:443 (403 not a public address)", {"source": "egress", "stream": "stderr"}),
        ("egress failed: example.com:443 could not be reached (timed out)", {"source": "egress", "stream": "stderr"}),
    ]


# --- credentialed upstreams ---------------------------------------------------------


@pytest.fixture
def echo_origin():
    """An origin that answers with the path, Host, Authorization and body it was sent."""
    import json

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def _answer(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.dumps({"path": self.path, "host": self.headers.get("Host"),
                               "auth": self.headers.get_all("Authorization"),
                               "body": self.rfile.read(length).decode()}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _answer

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address
    server.shutdown()


DEEPL = {"name": "deepl", "host": "api.deepl.com", "header": "Authorization", "value": "DeepL-Auth-Key s3cret-key"}


def _credentialed_proxy(short_dir, origin, logged):
    def connect(address, timeout=None):
        assert address == (PUBLIC, 443), address
        return socket.create_connection(origin, timeout=timeout)

    proxy = SdkEgressProxy(os.path.join(short_dir, "egress.sock"), hosts=("api.deepl.com",),
                           resolve=_resolver({"api.deepl.com": [PUBLIC]}), connect=connect,
                           log=lambda level, event, **fields: logged.append((event, fields)),
                           tls=lambda sock, host: sock)  # the origin speaks plain HTTP; TLS is the stdlib's
    proxy.upstreams = parse_upstreams([DEEPL])
    proxy.start()
    return proxy


def test_a_credentialed_upstream_gets_its_header_from_the_proxy_for_its_host_only(short_dir, echo_origin):
    import json

    logged = []
    proxy = _credentialed_proxy(short_dir, echo_origin, logged)
    try:
        answer = _raw(proxy.socket_path, b"POST /deepl/v2/translate?x=1 HTTP/1.1\r\nHost: 127.0.0.1:18080\r\n"
                                         b"Authorization: forged\r\nContent-Length: 5\r\n\r\nhello")
        sent = json.loads(answer.split(b"\r\n\r\n", 1)[1])
        # The script's path under its name, to the declared host, with the tenant's value and none of its own.
        assert sent == {"path": "/v2/translate?x=1", "host": "api.deepl.com",
                        "auth": ["DeepL-Auth-Key s3cret-key"], "body": "hello"}
        assert json.loads(_raw(proxy.socket_path, b"GET /deepl HTTP/1.1\r\n\r\n").split(b"\r\n\r\n", 1)[1])["path"] == "/"

        assert b"no credential named 'other'" in _raw(proxy.socket_path, b"GET /other/x HTTP/1.1\r\n\r\n")
        assert _raw(proxy.socket_path, b"POST /deepl/x HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n").startswith(
            b"HTTP/1.1 411")
        # A host the policy does not list is refused even for a declared credential.
        proxy.hosts = ("other.test",)
        assert b"not one of the hosts allowed here" in _raw(proxy.socket_path, b"GET /deepl/x HTTP/1.1\r\n\r\n")
        # A secret the admin has not set: the request is answered with the cause and sent nowhere.
        proxy.hosts = ("api.deepl.com",)
        proxy.upstreams = parse_upstreams([{**DEEPL, "value": ""}])
        assert b"the credential 'deepl' is not set" in _raw(proxy.socket_path, b"GET /deepl/x HTTP/1.1\r\n\r\n")
    finally:
        proxy.close()
    refused = [fields for event, fields in logged if event == "bundle_egress_refused"]
    assert [(f["upstream"], f["host"], f["port"]) for f in refused] == [
        ("other", "", 0)] + [("deepl", "api.deepl.com", 443)] * 3
    assert ("bundle_egress", logged[0][1]) == ("bundle_egress", {**logged[0][1], "upstream": "deepl", "port": 443})
    assert "s3cret" not in repr(logged) and "s3cret" not in repr(parse_upstreams([DEEPL]))


@pytest.mark.parametrize("row, cause", [
    ({**DEEPL, "name": "Deep-L"}, "is not a credential name"),
    ({**DEEPL, "host": "*.deepl.com"}, "is not one lowercase host name"),
    ({**DEEPL, "host": "10.0.0.5"}, "is not one lowercase host name"),
    ({**DEEPL, "header": "Host"}, "the proxy sets Host itself"),
    ({**DEEPL, "header": "Proxy-Authorization"}, "the proxy sets Proxy-Authorization itself"),
    ({**DEEPL, "value": 7}, "its value is not text"),
])
def test_an_upstream_it_cannot_use_is_refused_with_the_cause(row, cause):
    with pytest.raises(ValueError, match=cause):
        parse_upstreams([row])
