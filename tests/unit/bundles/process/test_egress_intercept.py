"""
Motet - Egress Intercept Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    The egress proxy's intercept path, end to end over real TLS on both
    sides. A workspace's client connects through the proxy to a host a
    held credential names: the proxy ends the TLS with that host's leaf,
    drops what the client put in the credential's header, sets the real
    one and sends each request to the real host on a kept-alive
    connection. ``read`` refuses a write, a mutation and a push before
    anything is sent; ``write`` admits them. A chunked upload with
    ``Expect: 100-continue`` is relayed; a credential with no value, or
    past its expiry, answers 403 naming it; a 401 from the host is named
    for the worker; a host no credential names is tunneled unopened; a
    client that does not trust the workspace's authority gets nothing; a
    quiesce closes an intercepted connection; no log line holds a value
    or a header. A person's Google sign-in goes to any one host under
    ``*.googleapis.com``, on a request that carried the placeholder and
    no other; ``read`` refuses a write and a method override; and a
    request that names another host, in its target or its ``Host``, never
    leaves with the credential.

Dependencies:
    - motet_sdk.process.egress_proxy / egress_intercept: the proxy and its intercept path
    - motet.core.security.lockbox_templates: the shipped ``github`` and ``google_workspace`` proxy parts
    - motet.core.execution.workspace_ca: the workspace's authority and leaves, and the origin's

Usage:
    pytest tests/unit/bundles/process/test_egress_intercept.py -q

Notes:
    - The origin is a local HTTPS server that picks its certificate by the
      name the proxy asks for; the proxy is handed a resolver that names a
      public address and a connector that maps it to that server, so the
      address rule runs as it would in a seat.
"""

from __future__ import annotations

import http.client
import http.server
import json
import os
import socket
import ssl
import tempfile
import threading
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional

import pytest

from motet.core.execution.workspace_ca import mint_authority, mint_leaf
from motet.core.security.lockbox_services import proxy_part
from motet_sdk.process.egress_intercept import HeldCredential, Intercepts, parse_intercepts
from motet_sdk.process.egress_proxy import EgressProxy

pytestmark = pytest.mark.unit

PUBLIC = "93.184.216.34"
TOKEN = "ghp_secretsecretsecret4f2a"
GOOGLE_TOKEN = "ya29.secretsecretsecret77c1"
PLACEHOLDER = {"Authorization": "Bearer motet-placeholder-google"}
HOSTS = ("api.github.com", "uploads.github.com", "github.com", "example.com", "gmail.googleapis.com",
         "www.googleapis.com", "bucket.storage.googleapis.com")
GITHUB = proxy_part("github", None)
GOOGLE = proxy_part("google_workspace", None)
QUERY = json.dumps({"query": "query { viewer { login } }"}).encode()
MUTATION = json.dumps({"query": "mutation { addStar(input: {starrableId: 1}) { clientMutationId } }"}).encode()


def _resolver(host: str, port: int, type: int = 0) -> List[Any]:  # noqa: A002 - getaddrinfo's name
    if host not in HOSTS:
        raise socket.gaierror(f"unknown host {host}")
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, port))]


@pytest.fixture
def origin(tmp_path: Any) -> Iterator[SimpleNamespace]:
    """The real hosts: one HTTPS server that presents the certificate of the name it is asked for."""
    authority = mint_authority("the-internet")
    contexts: Dict[str, ssl.SSLContext] = {}
    for host in HOSTS:
        leaf = tmp_path / f"origin-{host}.pem"
        leaf.write_text(mint_leaf(authority, host), encoding="ascii")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(leaf))
        contexts[host] = context
    seen: List[Dict[str, Any]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:
            return

        def _body(self) -> bytes:
            if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                body = b""
                while True:
                    size = int(self.rfile.readline().split(b";")[0].strip(), 16)
                    if size == 0:
                        while self.rfile.readline() not in (b"\r\n", b""):
                            pass
                        return body
                    body += self.rfile.read(size)
                    self.rfile.read(2)
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def _serve(self) -> None:
            body = self._body() if self.command not in ("GET", "HEAD") else b""
            seen.append({"method": self.command, "path": self.path, "host": self.headers.get("Host"),
                         "authorization": self.headers.get("Authorization"), "body": body,
                         "headers": {k.lower(): v for k, v in self.headers.items()},
                         "connection": id(self.connection)})
            if self.path.startswith("/revoked"):
                answer, status = json.dumps({"message": "Bad credentials"}).encode(), 401
            else:
                answer, status = json.dumps({"login": "octocat", "path": self.path, "bytes": len(body)}).encode(), 200
            self.send_response(status)
            if self.path.startswith("/stream"):
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for piece in (answer[:10], answer[10:]):
                    self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")
                return
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(answer)

        do_GET = do_POST = do_DELETE = do_HEAD = do_PUT = _serve

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    base = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    base.load_cert_chain(str(tmp_path / "origin-example.com.pem"))

    def pick(sslobj: Any, name: Optional[str], _context: Any) -> None:
        if name in contexts:
            sslobj.context = contexts[name]

    base.sni_callback = pick
    server.socket = base.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield SimpleNamespace(address=server.server_address, seen=seen, authority=authority)
    server.shutdown()


@pytest.fixture
def workspace(origin: SimpleNamespace) -> Iterator[SimpleNamespace]:
    """A workspace's proxy holding the person's GitHub credential, and the workspace's own authority."""
    # An AF_UNIX path is at most 108 bytes: keep the socket out of pytest's long tmp paths.
    run_dir = tempfile.mkdtemp(prefix="mei", dir="/tmp")
    authority = mint_authority("conv-1")
    logs: List[Dict[str, Any]] = []
    trusts_origin = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    trusts_origin.load_verify_locations(cadata=origin.authority.certificate_pem)

    def connect(address: Any, timeout: Optional[float] = None) -> socket.socket:
        assert address == (PUBLIC, 443), address
        return socket.create_connection(origin.address, timeout=timeout)

    proxy = EgressProxy(os.path.join(run_dir, "egress.sock"), bundle_id="conv-1", resolve=_resolver, connect=connect,
                        log=lambda level, event, **fields: logs.append({"level": level, "event": event, **fields}),
                        tls=lambda sock, host: trusts_origin.wrap_socket(sock, server_hostname=host))

    def hold(level: str = "read", value: Optional[str] = TOKEN, **more: Any) -> None:
        proxy.intercepts = parse_intercepts([{
            "name": "github", "entry": "github", "consumer": "conversation:conv-1", "access": level, "value": value,
            "part": GITHUB.as_dict(), "leaves": {rule.host: mint_leaf(authority, rule.host) for rule in GITHUB.rules},
            **more}], key_dir=os.path.join(run_dir, "keys"))

    hold()
    proxy.start()
    yield SimpleNamespace(proxy=proxy, authority=authority, logs=logs, hold=hold, run_dir=run_dir,
                          keys=os.path.join(run_dir, "keys"))
    proxy.close()
    for root, dirs, files in os.walk(run_dir, topdown=False):
        for name in files:
            os.unlink(os.path.join(root, name))
        for name in dirs:
            os.rmdir(os.path.join(root, name))
    os.rmdir(run_dir)


def _lines(workspace: SimpleNamespace, event: str, count: int) -> List[Dict[str, Any]]:
    """The proxy's ``event`` lines, once it has written ``count`` of them (a line follows its answer)."""
    import time

    deadline = time.monotonic() + 5
    while True:
        found = [line for line in workspace.logs if line["event"] == event]
        if len(found) >= count or time.monotonic() > deadline:
            return found
        time.sleep(0.01)


def _tunnel(workspace: SimpleNamespace, host: str, trust_pem: Optional[str] = None) -> ssl.SSLSocket:
    """A client in the workspace: CONNECT through the proxy, then TLS to ``host`` trusting ``trust_pem``."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(10)
    sock.connect(workspace.proxy.socket_path)
    sock.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode())
    answer = b""
    while b"\r\n\r\n" not in answer:
        piece = sock.recv(4096)
        assert piece, answer
        answer += piece
    assert answer.startswith(b"HTTP/1.1 200"), answer
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=trust_pem or workspace.authority.certificate_pem)
    context.set_alpn_protocols(["h2", "http/1.1"])
    return context.wrap_socket(sock, server_hostname=host)


def _client(workspace: SimpleNamespace, host: str, trust_pem: Optional[str] = None) -> http.client.HTTPSConnection:
    connection = http.client.HTTPSConnection(host)
    connection.sock = _tunnel(workspace, host, trust_pem)
    return connection


def _ask(connection: http.client.HTTPSConnection, method: str, path: str, body: Any = None,
         headers: Optional[Dict[str, str]] = None) -> SimpleNamespace:
    connection.request(method, path, body=body, headers=headers or {})
    response = connection.getresponse()
    raw = response.read()
    return SimpleNamespace(status=response.status, refused=response.getheader("X-Motet-Refused"), raw=raw,
                           json=json.loads(raw) if raw[:1] == b"{" else None)


def test_a_request_leaves_with_the_persons_credential_and_the_client_never_holds_it(
        workspace: SimpleNamespace, origin: SimpleNamespace) -> None:
    client = _client(workspace, "api.github.com")
    assert client.sock.selected_alpn_protocol() == "http/1.1"  # the only protocol the leaf's TLS offers
    # What the client sends in the header is its placeholder; the proxy drops it and sets the real one.
    first = _ask(client, "GET", "/user", headers={"Authorization": "token motet-placeholder-github"})
    second = _ask(client, "GET", "/repos/acme/site/pulls?state=open")  # the same kept-alive connection, no header
    assert (first.status, first.json["login"], second.status) == (200, "octocat", 200)
    assert [r["authorization"] for r in origin.seen] == [f"token {TOKEN}", f"token {TOKEN}"]
    assert [r["host"] for r in origin.seen] == ["api.github.com", "api.github.com"]
    assert origin.seen[0]["connection"] == origin.seen[1]["connection"]  # the proxy kept its connection too
    # One line per request: who, where and how much. Never a header, a query string or the value.
    lines = _lines(workspace, "bundle_egress", 2)
    assert [(l["method"], l["host"], l["path"], l["status"]) for l in lines] == [
        ("GET", "api.github.com", "/user", 200), ("GET", "api.github.com", "/repos/acme/site/pulls", 200)]
    assert lines[0]["credential"] == "github" and lines[0]["consumer"] == "conversation:conv-1"
    assert lines[0]["port"] == 443  # the sinks read the port from the line, as from the proxy's own
    assert lines[0]["intercepted"] is True and lines[0]["access"] == "read" and lines[0]["credential_sent"] is True
    assert TOKEN not in json.dumps(workspace.logs) and "state=open" not in json.dumps(workspace.logs)
    assert "placeholder" not in json.dumps(workspace.logs)
    client.close()


def test_git_gets_its_credential_on_a_request_it_sent_none_with(workspace: SimpleNamespace,
                                                                origin: SimpleNamespace) -> None:
    import base64

    client = _client(workspace, "github.com")
    refs = _ask(client, "GET", "/acme/site.git/info/refs?service=git-upload-pack")
    pack = _ask(client, "POST", "/acme/site.git/git-upload-pack", body=b"0032want deadbeef\n",
                headers={"Content-Type": "application/x-git-upload-pack-request"})
    assert (refs.status, pack.status, pack.json["bytes"]) == (200, 200, 18)
    basic = "Basic " + base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert [r["authorization"] for r in origin.seen] == [basic, basic]
    client.close()


def test_read_refuses_a_write_before_anything_is_sent(workspace: SimpleNamespace, origin: SimpleNamespace) -> None:
    for host, method, path, body in (
            ("api.github.com", "DELETE", "/repos/acme/site", None),
            ("api.github.com", "POST", "/repos/acme/site/issues", b'{"title": "x"}'),
            ("api.github.com", "POST", "/graphql", MUTATION),
            ("api.github.com", "GET", "/graphql?query=mutation%7Bx%7D", None),
            ("github.com", "POST", "/acme/site.git/git-receive-pack", b"0000"),
            ("github.com", "GET", "/acme/site.git/info/refs?service=git-receive-pack", None),
            ("uploads.github.com", "POST", "/repos/acme/site/releases/1/assets?name=a.zip", b"zip")):
        client = _client(workspace, host)
        refused = _ask(client, method, path, body=body)
        client.close()  # a refused client that hangs up is not waited on
        assert (refused.status, refused.refused) == (403, "access_level"), (method, path)
        assert refused.json["refused_by"] == "motet"
        # The row came with no ``level_note``: the refusal ends on who decides, and names no place.
        assert "this command has read-only access to github" in refused.json["message"]
        assert refused.json["message"].endswith("Only the person the workspace acts as can change that.")
    assert origin.seen == []  # no request reached GitHub
    # Who can raise the level, and where, is the worker's sentence: the proxy repeats it and decides nothing.
    from motet_sdk.process.egress_intercept import LEVEL_NOTE_CHARS, _level_words

    note = "The person can change that for this schedule in the Lockbox."
    held = HeldCredential("github", "github", "conversation:conv-1", "read", TOKEN, GITHUB, level_note=note)
    assert _level_words(held, "POST /x is not a read") == (
        f"this command has read-only access to github: POST /x is not a read. {note}")
    row = {"name": "github", "entry": "github", "consumer": "bundle:reviews", "access": "read", "value": TOKEN,
           "part": GITHUB.as_dict(), "level_note": f"  {note}\n" + "x" * 1000,
           "leaves": {rule.host: mint_leaf(workspace.authority, rule.host) for rule in GITHUB.rules}}
    kept = parse_intercepts([row], key_dir=workspace.keys).match("github.com")[0].level_note
    assert kept.startswith(note + " x") and "\n" not in kept and len(kept) == LEVEL_NOTE_CHARS
    # A refused request reads it.
    workspace.hold(level_note=note)
    client = _client(workspace, "api.github.com")
    refused = _ask(client, "DELETE", "/repos/acme/site")
    client.close()
    assert refused.refused == "access_level" and refused.json["message"].endswith(note)
    said = _lines(workspace, "bundle_egress_refused", 8)
    assert len(said) == 8 and {line["reason"] for line in said} == {"access_level"}
    # A query, a clone and a REST read pass under the same grant.
    assert _ask(_client(workspace, "api.github.com"), "POST", "/graphql", body=QUERY).status == 200
    assert origin.seen[-1]["body"] == QUERY and origin.seen[-1]["authorization"] == f"token {TOKEN}"
    assert _lines(workspace, "bundle_egress", 1)[-1]["graphql"] == "query"


def test_write_admits_what_read_refuses(workspace: SimpleNamespace, origin: SimpleNamespace) -> None:
    workspace.hold("write")
    assert _ask(_client(workspace, "api.github.com"), "DELETE", "/repos/acme/site").status == 200
    assert _ask(_client(workspace, "api.github.com"), "POST", "/graphql", body=MUTATION).status == 200
    assert _ask(_client(workspace, "github.com"), "POST", "/acme/site.git/git-receive-pack", body=b"0000").status == 200
    assert [r["method"] for r in origin.seen] == ["DELETE", "POST", "POST"]
    assert origin.seen[1]["body"] == MUTATION  # a body the level did not need to read is relayed as it was


def test_a_chunked_upload_that_waits_for_100_continue_is_relayed(workspace: SimpleNamespace,
                                                                 origin: SimpleNamespace) -> None:
    workspace.hold("write")
    sock = _tunnel(workspace, "github.com")
    sock.sendall(b"POST /acme/site.git/git-receive-pack HTTP/1.1\r\nHost: github.com\r\n"
                 b"Transfer-Encoding: chunked\r\nExpect: 100-continue\r\n\r\n")
    assert sock.recv(4096) == b"HTTP/1.1 100 Continue\r\n\r\n"  # the proxy answers it, after the level check
    payload = os.urandom(300_000)
    for start in range(0, len(payload), 70_000):
        piece = payload[start:start + 70_000]
        sock.sendall(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
    sock.sendall(b"0\r\n\r\n")
    answer = b""
    while b"\r\n\r\n" not in answer or not answer.rstrip().endswith(b"}"):
        answer += sock.recv(65536)
    assert answer.startswith(b"HTTP/1.1 200") and b'"bytes": 300000' in answer
    assert origin.seen[-1]["body"] == payload and "expect" not in origin.seen[-1]["headers"]
    sock.close()
    # A refused upload is never asked for: the 403 comes in place of the 100.
    workspace.hold("read")
    sock = _tunnel(workspace, "github.com")
    sock.sendall(b"POST /acme/site.git/git-receive-pack HTTP/1.1\r\nHost: github.com\r\n"
                 b"Content-Length: 1000000\r\nExpect: 100-continue\r\n\r\n")
    assert sock.recv(4096).startswith(b"HTTP/1.1 403 Forbidden")
    sock.close()
    assert len(origin.seen) == 1


def test_a_chunked_answer_comes_back_in_its_own_framing(workspace: SimpleNamespace, origin: SimpleNamespace) -> None:
    client = _client(workspace, "api.github.com")
    streamed = _ask(client, "GET", "/stream/events")
    after = _ask(client, "HEAD", "/user")  # the connection is still in step after a chunked answer and a HEAD
    again = _ask(client, "GET", "/user")
    assert (streamed.status, streamed.json["path"], after.status, after.raw, again.json["login"]) == (
        200, "/stream/events", 200, b"", "octocat")
    client.close()


def test_a_credential_with_no_value_or_past_its_expiry_answers_403_naming_it(workspace: SimpleNamespace,
                                                                             origin: SimpleNamespace) -> None:
    workspace.hold(value="")
    unset = _ask(_client(workspace, "api.github.com"), "GET", "/user")
    assert (unset.status, unset.refused, unset.json["message"]) == (403, "credential_not_set",
                                                                    "the credential github is not set")
    workspace.hold(expires_at="2020-01-01T00:00:00")
    expired = _ask(_client(workspace, "api.github.com"), "GET", "/user")
    assert (expired.status, expired.refused) == (403, "credential_expired")
    assert "any workspace command refreshes it" in expired.json["message"]
    workspace.hold(expires_at="2999-01-01T00:00:00+00:00")
    assert _ask(_client(workspace, "api.github.com"), "GET", "/user").status == 200
    assert len(origin.seen) == 1  # never a request without the credential


def test_a_401_from_the_host_is_named_for_the_worker(workspace: SimpleNamespace, origin: SimpleNamespace) -> None:
    rejected = _ask(_client(workspace, "api.github.com"), "GET", "/revoked")
    assert (rejected.status, rejected.json["message"]) == (401, "Bad credentials")  # GitHub's own answer reaches the caller
    line = _lines(workspace, "bundle_egress", 1)[-1]
    assert line["status"] == 401 and line["credential_rejected"] == "github"
    ok = _ask(_client(workspace, "api.github.com"), "GET", "/user")
    assert ok.status == 200 and "credential_rejected" not in _lines(workspace, "bundle_egress", 2)[-1]


def test_a_host_no_credential_names_is_tunneled_unopened(workspace: SimpleNamespace, origin: SimpleNamespace) -> None:
    # The client sees the real host's certificate, which the workspace's authority did not sign.
    with pytest.raises(ssl.SSLCertVerificationError):
        _tunnel(workspace, "example.com")
    plain = _client(workspace, "example.com", trust_pem=origin.authority.certificate_pem)
    answer = _ask(plain, "GET", "/anything", headers={"Authorization": "token motet-placeholder-github"})
    assert answer.status == 200
    assert origin.seen[-1]["authorization"] == "token motet-placeholder-github"  # nothing was added or dropped
    assert origin.seen[-1]["host"] == "example.com"
    plain.close()


def test_a_client_that_does_not_trust_the_workspaces_authority_gets_nothing(workspace: SimpleNamespace,
                                                                            origin: SimpleNamespace) -> None:
    with pytest.raises(ssl.SSLCertVerificationError):
        _tunnel(workspace, "api.github.com", trust_pem=origin.authority.certificate_pem)
    with pytest.raises(ssl.SSLCertVerificationError):
        _tunnel(workspace, "api.github.com", trust_pem=mint_authority("conv-2").certificate_pem)
    assert origin.seen == []  # it fails closed: nothing is tunneled to a host a credential names
    assert all(line.get("intercepted") for line in _lines(workspace, "bundle_egress_failed", 2))


def test_an_upgrade_is_refused_and_a_quiesce_closes_an_intercepted_connection(workspace: SimpleNamespace,
                                                                              origin: SimpleNamespace) -> None:
    refused = _ask(_client(workspace, "api.github.com"), "GET", "/socket",
                   headers={"Upgrade": "websocket", "Connection": "Upgrade"})
    assert (refused.status, refused.refused) == (501, "upgrade")
    client = _client(workspace, "api.github.com")
    assert _ask(client, "GET", "/user").status == 200
    workspace.proxy.close()
    with pytest.raises((OSError, http.client.HTTPException)):
        _ask(client, "GET", "/user")
    assert len(origin.seen) == 1


def test_what_the_worker_sent_is_parsed_or_refused_with_the_cause(workspace: SimpleNamespace) -> None:
    leaves = {rule.host: mint_leaf(workspace.authority, rule.host) for rule in GITHUB.rules}
    row = {"name": "github", "entry": "github", "consumer": "conversation:conv-1", "access": "read", "value": TOKEN,
           "part": GITHUB.as_dict(), "leaves": leaves}
    held = parse_intercepts([row], key_dir=workspace.keys)
    assert held.match("api.github.com")[0].name == "github" and held.match("codeload.github.com") is None
    credential = held.match("github.com")[0]
    assert isinstance(credential, HeldCredential) and TOKEN not in repr(credential) and "<set>" in repr(credential)
    assert os.listdir(workspace.keys) == []  # no leaf key is left on disk
    assert not parse_intercepts(None, key_dir=workspace.keys) and not Intercepts()
    for bad, why in (
            ("github", "a list of at most 16"),
            ([row] * 17, "a list of at most 16"),
            ([{**row, "name": ""}], "has no name"),
            ([{**row, "access": "admin"}], "an access level that is not one of read, write"),
            ([{**row, "value": 7}], "a value that is not text"),
            ([{**row, "part": {"entry": "github"}}], "between 1 and 8 rules"),
            ([{**row, "leaves": None}], "came with no leaf certificates"),
            ([{**row, "leaves": {"api.github.com": leaves["api.github.com"]}}], "no leaf certificate for uploads.github.com"),
            ([{**row, "leaves": {**leaves, "github.com": "-----BEGIN CERTIFICATE-----\nnope\n-----END CERTIFICATE-----\n"
                                                         "-----BEGIN PRIVATE KEY-----\nnope\n-----END PRIVATE KEY-----\n"}}],
             "does not load"),
            ([row, {**row, "name": "github2"}], "both name the host api.github.com")):
        with pytest.raises(ValueError, match=why) as refused:
            parse_intercepts(bad, key_dir=workspace.keys)
        assert TOKEN not in str(refused.value)
    assert os.listdir(workspace.keys) == []


def _hold_google(workspace: SimpleNamespace, level: str = "read", value: Optional[str] = GOOGLE_TOKEN,
                 **more: Any) -> None:
    """The workspace's proxy holds a person's Google sign-in for a skills bundle, as the worker sends it."""
    workspace.proxy.intercepts = parse_intercepts([{
        "name": "google", "entry": "google_workspace", "consumer": "bundle:gws-skills", "access": level, "value": value,
        "part": GOOGLE.as_dict(), "leaves": {rule.host: mint_leaf(workspace.authority, rule.host) for rule in GOOGLE.rules},
        **more}], key_dir=workspace.keys)


def _raw(workspace: SimpleNamespace, host: str, request: bytes) -> bytes:
    """What the proxy answers one request written byte by byte, on a connection opened to ``host``."""
    client = _tunnel(workspace, host)
    client.sendall(request)
    answer = b""
    try:
        while True:
            piece = client.recv(65536)
            if not piece:
                return answer
            answer += piece
    except OSError:
        return answer
    finally:
        client.close()


@pytest.mark.parametrize("host", ["gmail.googleapis.com", "www.googleapis.com"])
def test_a_google_request_leaves_with_the_persons_sign_in_on_any_api_host(
        workspace: SimpleNamespace, origin: SimpleNamespace, host: str) -> None:
    _hold_google(workspace)
    answer = _ask(_client(workspace, host), "GET", "/gmail/v1/users/me/messages?maxResults=5", headers=PLACEHOLDER)
    assert answer.status == 200 and GOOGLE_TOKEN.encode() not in answer.raw
    [seen] = origin.seen
    assert (seen["host"], seen["authorization"]) == (host, f"Bearer {GOOGLE_TOKEN}")
    assert "motet-placeholder-google" not in json.dumps(seen["headers"])
    [line] = _lines(workspace, "bundle_egress", 1)
    assert (line["credential"], line["consumer"], line["access"], line["credential_sent"]) == (
        "google", "bundle:gws-skills", "read", True)
    assert GOOGLE_TOKEN not in json.dumps(workspace.logs, default=str)


def test_a_request_with_no_placeholder_goes_with_no_credential_whatever_the_sign_in_says(
        workspace: SimpleNamespace, origin: SimpleNamespace) -> None:
    # gws fetches each API's discovery document with no credential, on purpose.
    for held in ({}, {"value": ""}, {"expires_at": "2020-01-01T00:00:00"}):
        _hold_google(workspace, **held)
        assert _ask(_client(workspace, "www.googleapis.com"), "GET", "/discovery/v1/apis/drive/v3/rest").status == 200
    assert [seen["authorization"] for seen in origin.seen] == [None, None, None]
    assert [line["credential_sent"] for line in _lines(workspace, "bundle_egress", 3)] == [False, False, False]


def test_read_lets_only_a_get_or_a_head_with_no_method_override_carry_the_google_sign_in(
        workspace: SimpleNamespace, origin: SimpleNamespace) -> None:
    _hold_google(workspace)
    host = "gmail.googleapis.com"
    assert _ask(_client(workspace, host), "HEAD", "/gmail/v1/users/me/profile", headers=PLACEHOLDER).status == 200
    assert len(origin.seen) == 1
    note = "Only the person the workspace acts as can change that."
    for method, path, more in (("POST", "/gmail/v1/users/me/messages/send", {}),
                               ("POST", "/batch/gmail/v1", {}),  # a batch of reads is still a POST
                               ("PUT", "/drive/v3/files/1", {}), ("PATCH", "/drive/v3/files/1", {}),
                               ("DELETE", "/drive/v3/files/1", {}),
                               ("GET", "/drive/v3/files/1", {"X-HTTP-Method-Override": "DELETE"}),
                               ("GET", "/drive/v3/files/1", {"x-http-method-override": "PATCH"})):
        refused = _ask(_client(workspace, host), method, path, body=b"{}" if method != "GET" else None,
                       headers={**PLACEHOLDER, **more})
        assert (refused.status, refused.refused) == (403, "access_level"), (method, path, more)
        assert refused.json["message"].endswith(note)
    assert len(origin.seen) == 1  # nothing refused reached Google


def test_write_lets_the_google_sign_in_change_things(workspace: SimpleNamespace, origin: SimpleNamespace) -> None:
    _hold_google(workspace, "write")
    answer = _ask(_client(workspace, "gmail.googleapis.com"), "POST", "/gmail/v1/users/me/messages/send", body=b"{}",
                  headers=PLACEHOLDER)
    assert answer.status == 200 and origin.seen[0]["authorization"] == f"Bearer {GOOGLE_TOKEN}"


def test_a_google_sign_in_with_no_value_or_past_its_expiry_is_refused_by_name_and_never_sent(
        workspace: SimpleNamespace, origin: SimpleNamespace) -> None:
    _hold_google(workspace, value="")
    unset = _ask(_client(workspace, "gmail.googleapis.com"), "GET", "/gmail/v1/users/me/profile", headers=PLACEHOLDER)
    assert (unset.status, unset.refused) == (403, "credential_not_set")
    _hold_google(workspace, expires_at="2020-01-01T00:00:00")
    expired = _ask(_client(workspace, "gmail.googleapis.com"), "GET", "/gmail/v1/users/me/profile", headers=PLACEHOLDER)
    assert (expired.status, expired.refused) == (403, "credential_expired")
    assert expired.json["message"] == ("the sign-in the credential google uses expired; any workspace command "
                                       "refreshes it")
    assert origin.seen == []
    # The expiry a refresh wrote, naive UTC as a token row keeps it, is one the proxy reads.
    _hold_google(workspace, expires_at="2999-01-01T00:00:00.123456")
    assert _ask(_client(workspace, "gmail.googleapis.com"), "GET", "/x", headers=PLACEHOLDER).status == 200


def test_the_wildcard_covers_one_label_and_a_deeper_host_is_tunneled_with_no_credential(
        workspace: SimpleNamespace) -> None:
    _hold_google(workspace)
    held = workspace.proxy.intercepts
    assert held.match("gmail.googleapis.com")[0].name == "google" and held.match("GMAIL.googleapis.com.")
    assert held.match("bucket.storage.googleapis.com") is None and held.match("googleapis.com") is None


@pytest.mark.parametrize("level", ["read", "write"])
@pytest.mark.parametrize("request_head, why", [
    (b"GET / HTTP/1.1\r\nHost: attacker.example\r\n", "Host header"),
    (b"GET / HTTP/1.1\r\nHost: gmail.googleapis.com\r\nHost: attacker.example\r\n", "Host header"),
    (b"GET https://attacker.example/ HTTP/1.1\r\nHost: gmail.googleapis.com\r\n", "a path as its target"),
    (b"TRACE / HTTP/1.1\r\nHost: gmail.googleapis.com\r\n", "answers with the request itself"),
])
def test_a_request_that_could_send_the_credential_elsewhere_or_echo_it_is_refused(
        workspace: SimpleNamespace, origin: SimpleNamespace, level: str, request_head: bytes, why: str) -> None:
    _hold_google(workspace, level)
    answer = _raw(workspace, "gmail.googleapis.com",
                  request_head + b"Authorization: Bearer motet-placeholder-google\r\nConnection: close\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 403") and b"X-Motet-Refused: request_form" in answer and why.encode() in answer
    assert origin.seen == [] and GOOGLE_TOKEN.encode() not in answer


def test_a_header_smuggled_behind_a_bare_line_ending_ends_the_connection(
        workspace: SimpleNamespace, origin: SimpleNamespace) -> None:
    _hold_google(workspace, "write")
    answer = _raw(workspace, "gmail.googleapis.com",
                  b"GET / HTTP/1.1\r\nHost: gmail.googleapis.com\r\nX-A: 1\nHost: attacker.example\r\n"
                  b"Authorization: Bearer motet-placeholder-google\r\n\r\n")
    assert answer == b"" and origin.seen == []


def test_the_host_a_connection_was_opened_to_may_be_written_with_its_port_or_in_capitals(
        workspace: SimpleNamespace, origin: SimpleNamespace) -> None:
    _hold_google(workspace)
    answer = _raw(workspace, "gmail.googleapis.com",
                  b"GET /x HTTP/1.1\r\nHost: GMAIL.googleapis.com:443\r\n"
                  b"Authorization: Bearer motet-placeholder-google\r\nConnection: close\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 200") and origin.seen[0]["authorization"] == f"Bearer {GOOGLE_TOKEN}"
