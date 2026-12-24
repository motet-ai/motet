"""
Motet - Workspace Seat Client Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The worker's calls into a workspace seat over the seat link. Against a
    fake link server on localhost that speaks the link's proof (TLS 1.3
    keyed on the secret): an exec goes out, after the handshake, as one
    JSON line with no secret plus input frames and comes back as an
    ExecutionResult that names the seat backend; a seat that does not hold
    the link's secret gets no header, and the link is forgotten and
    ensured once more; a link that names no proof is never dialled; a read returns bytes under the paths
    asked for; an exec that asks for the files it wrote gets them under
    /scratch; a failed
    link is reported and forgotten so the next call re-ensures; an output
    beyond the ceiling is refused; a fresh workspace is ensured for its call
    with the call id, never cached, and discarded when its session ends,
    even when the call fails.

Dependencies:
    - motet.core.execution.workspace_seat_client: open_workspace_seat,
      exec_in_seat, read_in_seat, WorkspaceSeatBroker
    - _FakeSeat / _Handler: a socketserver fake of the seat's link server on 127.0.0.1
      that completes the link's proof with its secret (``motet.core.seat.link.server_context``),
      records the header and input frames and answers per test

Usage:
    pytest tests/unit/core/execution/test_workspace_seat_client.py -q

Notes:
    - The linked fixture patches the module broker so every workspace
      resolves to the fake seat's port with secret "s3" and the proof; it returns the list
      of forgotten workspace keys.
    - MAX_OUTPUT_FILE_BYTES is lowered to 0 in one test; the fake declares a
      size it never sends and the client refuses before reading it.
    - The seat fixture shuts every server down at teardown.
"""

from __future__ import annotations

import json
import socket
import socketserver
import ssl
import threading
import time
from typing import Any, Callable, Dict, List

import pytest

from motet.core.execution import workspace_seat_client as wsc
from motet.core.execution.models import ExecutionInputFile, ExecutionRequest
from motet.core.seat.link import server_context


SCOPE = dict(tenant_id="acme", conversation_id="c1", image_stack="x", bundle_id="b", skill_name="s")


def _exec(request: ExecutionRequest, **scope: Any):
    with wsc.open_workspace_seat(**{**SCOPE, **scope}) as session:
        return wsc.exec_in_seat(session, request)


def _read(paths: List[str]):
    with wsc.open_workspace_seat(**SCOPE) as session:
        return wsc.read_in_seat(session, paths)


class _FakeSeat(socketserver.ThreadingTCPServer):
    """Holds ``secret``: each connection's handshake is keyed on it, and one that fails is counted, never read."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, answer, secret: str = "s3"):
        self.seen: List[Dict[str, Any]] = []
        self.answer = answer
        self.accepted = 0
        self.refused = 0
        self.tls = server_context(secret)
        super().__init__(("127.0.0.1", 0), _Handler)

    def finish_request(self, request: socket.socket, client_address: Any) -> None:
        self.accepted += 1
        request.settimeout(5)
        try:
            request = self.tls.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            self.refused += 1
            return
        super().finish_request(request, client_address)


class _Handler(socketserver.StreamRequestHandler):
    """A fake seat: header, input frames up to ``run``; then the answer, output frames, ``done``."""

    def handle(self) -> None:
        header = json.loads(self.rfile.readline())
        files = []
        while True:
            line = json.loads(self.rfile.readline() or b"{}")
            if line.get("type") == "run":
                break
            assert line.get("type") == "file", line
            files.append({"path": line["path"], "mode": line["mode"], "content": self.rfile.read(int(line["size"]))})
        self.server.seen.append({**header, "files": files})  # type: ignore[attr-defined]
        answer = self.server.answer(header)  # type: ignore[attr-defined]
        if answer is None:
            return
        outputs = answer.pop("outputs", [])
        self.wfile.write(json.dumps(answer).encode() + b"\n")
        if answer.get("type") == "result":
            for path, content in outputs:
                self.wfile.write(json.dumps({"type": "file", "path": path, "size": len(content), "mode": 0o644}).encode() + b"\n")
                self.wfile.write(content)
            self.wfile.write(b'{"type": "done"}\n')


@pytest.fixture()
def seat():
    servers: List[_FakeSeat] = []

    def _start(answer, secret: str = "s3"):
        server = _FakeSeat(answer, secret)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server

    yield _start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture()
def linked(monkeypatch: pytest.MonkeyPatch):
    """A broker that resolves every workspace to the given seat, without the platform worker."""
    forgotten: List[str] = []

    def _bind(server: _FakeSeat):
        broker = wsc.WorkspaceSeatBroker()
        link = {"workspace_key": "k1", "seat_id": "workspace_k1", "generation": 1, "host": "127.0.0.1",
                "port": server.server_address[1], "secret": "s3", "proof": "tls-psk", "volume_id": "ws-acme-k1",
                "tenant_id": "acme"}
        monkeypatch.setattr(broker, "resolve", lambda **kw: link)
        monkeypatch.setattr(broker, "forget", lambda key: forgotten.append(key))
        monkeypatch.setattr(wsc, "_broker", broker)
        return forgotten

    return _bind


def test_an_exec_crosses_the_link_as_a_header_and_frames_and_comes_back_the_same_way(seat, linked) -> None:
    big = bytes(range(256)) * (5 * 1024 * 4)  # 5 MiB, more than one frame
    server = seat(lambda h: {"type": "result", "exit_code": 0, "stdout": "hi\n", "stderr": "", "timed_out": False,
                             "outputs": [("out/report.csv", b"a,b\n1,2\n"), ("out/big.bin", big)]})
    linked(server)
    request = ExecutionRequest(argv=["python", "job.py"], cwd="/scratch", timeout_seconds=30, network={"mode": "hosts", "hosts": ["api.deepl.com"]},
                               input_files=[ExecutionInputFile(path="job.py", content=b"print('hi')"), ExecutionInputFile(path="data.bin", content=big)])
    result = _exec(request)
    assert result.exit_code == 0 and result.stdout == "hi\n" and result.backend == "workspace-seat" and result.backend_ref == "workspace_k1"
    sent = server.seen[0]
    assert sent["type"] == "exec" and sent["argv"] == ["python", "job.py"] and sent["cwd"] == "/scratch"
    assert "secret" not in sent  # the handshake is the proof; the header carries no secret
    assert sent["network"] == {"mode": "hosts", "hosts": ["api.deepl.com"]}  # the skill's policy reaches the seat
    assert [f["path"] for f in sent["files"]] == ["job.py", "data.bin"] and sent["files"][1]["content"] == big  # whole, framed
    # Outputs come back as files for the caller to store; the seat has no store.
    assert [(f.path, f.content) for f in result.output_files] == [("out/report.csv", b"a,b\n1,2\n"), ("out/big.bin", big)]


def test_a_call_the_workspace_killed_carries_the_cause(seat, linked) -> None:
    server = seat(lambda h: {"type": "result", "exit_code": -9, "stdout": "", "stderr": "", "timed_out": False,
                             "killed": {"for": "memory", "note": "killed: out of memory (its 1.00 GiB limit)",
                                        "memory_limit_bytes": 1 << 30}})
    linked(server)
    result = _exec(ExecutionRequest(argv=["python", "big.py"], cwd="/scratch"))
    assert result.exit_code == -9 and result.killed_for == "memory" and result.killed_note == "killed: out of memory (its 1.00 GiB limit)"


def test_a_kept_workspaces_scratch_is_on_the_result_and_recorded_with_its_call(seat, linked, monkeypatch) -> None:
    noted: List[Any] = []
    monkeypatch.setattr(wsc, "note_usage", lambda *args, running: noted.append((*args, running)))
    scratch = {"used_bytes": 3 << 30, "total_bytes": 4 << 30}
    server = seat(lambda h: {"type": "result", "exit_code": 0, "stdout": "", "stderr": "", "scratch": scratch,
                             "running": ["web"]})
    linked(server)
    result = _exec(ExecutionRequest(argv=["true"], cwd="/scratch"))
    assert result.scratch is not None and result.scratch.used_fraction == 0.75
    _read(["/scratch/a.txt"])
    assert noted == [("acme", "workspace_k1", scratch, ["web"])] * 2  # every request's answer, not only an exec


def test_a_fresh_workspaces_scratch_is_not_recorded(seat, monkeypatch) -> None:
    noted: List[Any] = []
    monkeypatch.setattr(wsc, "note_usage", lambda *args, **kw: noted.append(args))
    server = seat(lambda h: {"type": "result", "exit_code": 0, "stdout": "", "stderr": "",
                             "scratch": {"used_bytes": 1, "total_bytes": 2}})
    broker = wsc.WorkspaceSeatBroker()
    monkeypatch.setattr(broker, "resolve", lambda **kw: {
        "workspace_key": "f1", "seat_id": "workspace_f1", "generation": 1, "host": "127.0.0.1",
        "port": server.server_address[1], "secret": "s3", "proof": "tls-psk", "tenant_id": "acme"})
    monkeypatch.setattr(broker, "send_discard", lambda link: "w")
    monkeypatch.setattr(wsc, "_broker", broker)
    result = _exec(ExecutionRequest(argv=["true"], cwd="/scratch"), call_id="cmd-1")
    assert result.scratch is not None and noted == []  # discarded after its call: nothing to keep


def test_an_exec_asks_for_the_files_it_wrote_and_gets_them_under_scratch(seat, linked) -> None:
    server = seat(lambda h: {"type": "result", "exit_code": 0, "stdout": "", "stderr": "",
                             "written": ["skills/pptx/Motet.pptx"], "written_truncated": True})
    linked(server)
    listed = _exec(ExecutionRequest(argv=["true"], cwd="/scratch", list_written=True))
    assert server.seen[0]["list_written"] is True
    assert listed.written_files == ["/scratch/skills/pptx/Motet.pptx"] and listed.written_truncated is True
    plain = _exec(ExecutionRequest(argv=["true"], cwd="/scratch"))
    assert "list_written" not in server.seen[1] and plain.written_files == []  # not asked, not read


def test_a_streamed_exec_hands_each_output_line_on_before_the_answer(seat, linked) -> None:
    class _Streaming(_Handler):
        def handle(self) -> None:  # two output lines, then the answer
            header = json.loads(self.rfile.readline())
            self.rfile.readline()  # run
            self.server.seen.append(header)  # type: ignore[attr-defined]
            for line in ({"stream": "stdout", "text": "building\n", "skipped": 0},
                         {"stream": "stderr", "text": "warn\n", "skipped": 12}, {"truncated": True}):
                self.wfile.write(json.dumps({"type": "output", **line}).encode() + b"\n")
            self.wfile.write(json.dumps({"type": "result", "exit_code": 0, "stdout": "building\n", "stderr": "warn\n"})
                             .encode() + b"\n" + b'{"type": "done"}\n')

    server = seat(lambda h: None)
    server.RequestHandlerClass = _Streaming
    linked(server)
    got: List[tuple] = []

    class _Sink:
        def __call__(self, stream: str, text: str, skipped: int = 0) -> None:
            got.append((stream, text, skipped))

        def truncated(self) -> None:
            got.append(("truncated",))

    result = wsc_exec_streamed(_Sink())
    assert server.seen[0]["stream_output"] is True
    assert got == [("stdout", "building\n", 0), ("stderr", "warn\n", 12), ("truncated",)]  # the cap arrives in-band
    assert result.exit_code == 0 and result.stdout == "building\n"

    class _Broken(_Sink):
        def __call__(self, stream: str, text: str, skipped: int = 0) -> None:
            raise ValueError("sink down")

    assert wsc_exec_streamed(_Broken()).exit_code == 0  # a failing sink never fails the exec


def wsc_exec_streamed(sink: Any):
    with wsc.open_workspace_seat(**SCOPE) as session:
        return wsc.exec_in_seat(session, ExecutionRequest(argv=["make"], cwd="/scratch"), on_output=sink)


def test_a_read_asks_for_paths_and_returns_bytes_under_the_paths_asked_for(seat, linked) -> None:
    server = seat(lambda h: {"type": "result", "exit_code": 0, "stdout": "", "stderr": "", "missing": ["/scratch/none"],
                             "outputs": [("job1/a.json", b'{"ok": 1}')]})
    linked(server)
    answer = _read(["/scratch/job1/a.json", "/scratch/none"])
    assert server.seen[0]["type"] == "read" and server.seen[0]["paths"] == ["/scratch/job1/a.json", "/scratch/none"]
    assert "secret" not in server.seen[0] and server.seen[0]["files"] == []
    assert answer == [("/scratch/job1/a.json", b'{"ok": 1}', None), ("/scratch/none", None, "/scratch/none is not in the workspace")]
    # A refusal is an error with every path missing.
    server.answer = lambda h: {"type": "error", "message": "path '/etc/passwd' is not under /scratch"}
    refused = _read(["/etc/passwd"])
    assert len(refused) == 1 and refused[0][:2] == ("/etc/passwd", None) and "not under" in refused[0][2]


def _eventually(check: Callable[[], bool], timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while not check() and time.monotonic() < deadline:
        time.sleep(0.01)
    return check()


def test_a_refused_or_broken_link_is_reported_and_forgotten(seat, linked) -> None:
    server = seat(lambda h: {"type": "result", "exit_code": 0}, secret="another life")
    forgotten = linked(server)
    request = ExecutionRequest(argv=["true"], cwd="/scratch")
    result = _exec(request)
    # A seat that does not hold the link's secret is a stale link (a reused address, a new life): nothing is sent,
    # and it is forgotten and tried once more against a fresh ensure (still refused here).
    assert result.exit_code == -1 and "did not prove its link" in result.error and forgotten == ["k1", "k1"]
    # The server thread counts a refused handshake after the client has given up on it.
    assert server.seen == [] and _eventually(lambda: server.refused == 2)

    silent = seat(lambda h: None)  # closes without a word
    forgotten = linked(silent)
    result = _exec(request)
    # Delivered, then no answer: forgotten (the next call re-ensures) but not retried, since an exec may have run.
    assert result.exit_code == -1 and "without an answer" in result.error and forgotten == ["k1", "k1", "k1"]
    assert len(silent.seen) == 1


@pytest.mark.parametrize("proof", ["", "plaintext"], ids=["no_proof", "another_protocol"])
def test_a_link_that_names_no_proof_is_never_dialled_even_for_a_seat_that_speaks_it(seat, monkeypatch, proof) -> None:
    """No downgrade: the owner decides from the link the platform answered, never from what the wire says."""
    server = seat(lambda h: {"type": "result", "exit_code": 0})
    link = {"workspace_key": "k1", "seat_id": "workspace_k1", "generation": 1, "host": "127.0.0.1",
            "port": server.server_address[1], "secret": "s3", "tenant_id": "acme", **({"proof": proof} if proof else {})}
    with pytest.raises(wsc.LinkUnproven):
        wsc._exchange(link, {"type": "exec", "argv": ["true"]}, (), timeout_s=5)
    with pytest.raises(wsc.LinkUnproven):
        wsc._exchange({**link, "proof": "tls-psk", "secret": ""}, {"type": "exec"}, (), timeout_s=5)
    assert server.accepted == 0 and server.seen == []


def test_an_output_beyond_the_ceiling_is_refused_and_the_link_forgotten(seat, linked) -> None:
    server = seat(lambda h: {"type": "result", "exit_code": 0, "outputs": [("huge", b"")]})
    server.answer = lambda h: {"type": "result", "exit_code": 0, "outputs": []}
    forgotten = linked(server)
    # The fake declares a size it never sends; the client refuses before reading a byte of it.
    def _lying(h):
        return {"type": "result", "exit_code": 0, "outputs": [("huge", b"x")]}
    server.answer = _lying
    wsc.MAX_OUTPUT_FILE_BYTES, saved = 0, wsc.MAX_OUTPUT_FILE_BYTES
    try:
        request = ExecutionRequest(argv=["true"], cwd="/scratch")
        result = _exec(request)
    finally:
        wsc.MAX_OUTPUT_FILE_BYTES = saved
    assert result.exit_code == -1 and "the limit is" in result.error and forgotten == ["k1"]


def _fresh_broker(monkeypatch: pytest.MonkeyPatch, server: _FakeSeat, *, discard: Any = None):
    """A broker whose ensure answers ``server``'s link for any key; records ensures, caches and discards."""
    broker = wsc.WorkspaceSeatBroker()
    seen: Dict[str, List[Any]] = {"ensured": [], "discarded": []}

    def _dispatch(factory, data, *, tenant_id, timeout_seconds, identity=None):
        if factory.__name__ == "ensure_workspace_seat":
            seen["ensured"].append(data)
            return {"seat_id": f"workspace_{data.call_id or 'kept'}", "generation": 3,
                    "link": {"host": "127.0.0.1", "port": server.server_address[1], "secret": "s3", "proof": "tls-psk"}}
        seen["discarded"].append(data)
        if discard is not None:
            return discard(data)
        return {"success": True}

    def _send(factory, data, *, tenant_id, timeout_seconds):
        seen["discarded"].append(data)
        if discard is not None:
            discard(data)
        return "platform_1"

    monkeypatch.setattr(broker, "_dispatch", _dispatch)
    monkeypatch.setattr(broker, "_send", _send)
    monkeypatch.setattr(wsc, "_broker", broker)
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "core_owner")
    return broker, seen


def test_a_fresh_workspace_is_ensured_for_its_call_never_cached_and_discarded_after(seat, monkeypatch) -> None:
    server = seat(lambda h: {"type": "result", "exit_code": 0, "stdout": "ok\n", "stderr": "", "outputs": []})
    broker, seen = _fresh_broker(monkeypatch, server)
    request = ExecutionRequest(argv=["true"], cwd="/scratch")
    for call in ("cmd-1", "cmd-2"):
        with wsc.open_workspace_seat(**SCOPE, call_id=call) as session:
            assert wsc.exec_in_seat(session, request).exit_code == 0
            assert wsc.read_in_seat(session, ["/scratch/a"]) == [("/scratch/a", None, "/scratch/a is not in the workspace")]  # the same seat, no second ensure
    assert [d.call_id for d in seen["ensured"]] == ["cmd-1", "cmd-2"]
    assert [(d.seat_id, d.generation) for d in seen["discarded"]] == [("workspace_cmd-1", 3), ("workspace_cmd-2", 3)]
    assert broker._links == {}  # no link of a call key is kept
    # A kept workspace is ensured once and cached.
    _exec(request)
    _exec(request)
    assert [d.call_id for d in seen["ensured"][2:]] == [""] and len(broker._links) == 1


def test_a_kept_link_is_ensured_again_for_a_new_exec_image(seat, monkeypatch) -> None:
    """A republish pins a new exec image: the cached link is the old seat's, so the next call ensures again."""
    server = seat(lambda h: {"type": "result", "exit_code": 0, "stdout": "", "stderr": "", "outputs": []})
    broker, seen = _fresh_broker(monkeypatch, server)
    scope = {"tenant_id": "acme", "conversation_id": "conv-1", "bundle_id": "demo", "skill_name": "pdf",
             "image_stack": "python-minimal"}
    old, new = "reg/exec-demo@sha256:" + "a" * 64, "reg/exec-demo@sha256:" + "b" * 64
    broker.resolve(**scope, oci_image_ref=old)
    broker.resolve(**scope, oci_image_ref=old)
    broker.resolve(**scope, oci_image_ref=new)
    broker.resolve(**scope, oci_image_ref=new)
    assert [d.oci_image_ref for d in seen["ensured"]] == [old, new]
    assert [link["oci_image_ref"] for link in broker._links.values()] == [new]


def test_a_fresh_workspace_is_discarded_when_the_call_fails_and_a_discard_not_sent_keeps_the_answer(seat, monkeypatch) -> None:
    server = seat(lambda h: None)  # the call breaks mid-exchange
    _broker, seen = _fresh_broker(monkeypatch, server)
    result = _exec(ExecutionRequest(argv=["true"], cwd="/scratch"), call_id="cmd-9")
    assert result.exit_code == -1 and "without an answer" in result.error
    assert [d.seat_id for d in seen["discarded"]] == ["workspace_cmd-9"]

    def _raise(data):
        raise RuntimeError("platform unreachable")

    ok_server = seat(lambda h: {"type": "result", "exit_code": 0, "stdout": "fine", "stderr": "", "outputs": []})
    _broker, seen = _fresh_broker(monkeypatch, ok_server, discard=_raise)
    assert _exec(ExecutionRequest(argv=["true"], cwd="/scratch"), call_id="cmd-10").stdout == "fine"


def test_a_fresh_discard_is_started_on_the_platform_and_never_waited_for(monkeypatch) -> None:
    started: List[Any] = []

    class _Invoker:
        def initialize(self) -> None:
            pass

        def start(self, cmd, target_worker_id=None):
            started.append((cmd, target_worker_id))
            return "platform_1"

        def execute_command(self, *a, **kw):
            raise AssertionError("a fresh discard is not waited for")

    monkeypatch.setattr("motet.core.workers.command_invoker.new_global_invoker", _Invoker())
    broker = wsc.WorkspaceSeatBroker()
    assert broker.send_discard({"seat_id": "workspace_k9", "tenant_id": "acme", "generation": 4}) == "platform_1"
    (cmd, target), = started
    assert cmd.data.seat_id == "workspace_k9" and cmd.data.generation == 4 and target == "platform"
    assert cmd.distributed_context.tenant_id == "acme"


def test_a_fresh_ensure_that_fails_is_the_calls_error_and_nothing_is_discarded(seat, monkeypatch) -> None:
    server = seat(lambda h: {"type": "result", "exit_code": 0, "outputs": []})
    broker, seen = _fresh_broker(monkeypatch, server)

    def _refuse(**kw):
        raise RuntimeError("host admission: no room for a workspace")

    monkeypatch.setattr(broker, "resolve", _refuse)
    result = _exec(ExecutionRequest(argv=["true"], cwd="/scratch"), call_id="cmd-11")
    assert result.exit_code == -1 and result.error == "host admission: no room for a workspace"
    assert seen["discarded"] == [] and server.seen == []


def test_a_stale_link_is_re_ensured_once_and_the_call_goes_through(seat, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review item 8: a seat that no longer holds the cached secret (a new life after a wake or re-mint, or another
    seat on a reused address) or no listener (a parked seat) kept the cached link, and calls failed until the process
    restarted."""
    fresh = seat(lambda h: {"type": "result", "exit_code": 0, "stdout": "ok\n", "stderr": "", "timed_out": False, "outputs": []},
                 secret="new")
    stale = seat(lambda h: {"type": "result", "exit_code": 0}, secret="a later life")
    broker = wsc.WorkspaceSeatBroker()
    links = [
        {"workspace_key": "k1", "seat_id": "workspace_k1", "host": "127.0.0.1", "port": stale.server_address[1],
         "secret": "old", "proof": "tls-psk"},
        {"workspace_key": "k1", "seat_id": "workspace_k1", "host": "127.0.0.1", "port": fresh.server_address[1],
         "secret": "new", "proof": "tls-psk"},
    ]
    resolved: List[dict] = []
    monkeypatch.setattr(broker, "resolve", lambda **kw: resolved.append(kw) or links[min(len(resolved), 2) - 1])
    monkeypatch.setattr(broker, "forget", lambda key: None)
    monkeypatch.setattr(wsc, "_broker", broker)
    request = ExecutionRequest(argv=["true"], cwd="/scratch")
    result = _exec(request)
    assert result.exit_code == 0 and result.stdout == "ok\n" and len(resolved) == 2
    assert stale.seen == [] and stale.refused == 1  # the other seat got no header
    # A parked seat (nothing listening) is re-ensured the same way.
    import socket as _socket

    closed = _socket.socket(); closed.bind(("127.0.0.1", 0)); dead_port = closed.getsockname()[1]; closed.close()
    links[0] = {**links[0], "port": dead_port}
    resolved.clear()
    result = _exec(request)
    assert result.exit_code == 0 and len(resolved) == 2



def test_delivered_secrets_ride_the_exec_and_are_scrubbed_from_all_it_hands_back(seat, linked, monkeypatch) -> None:
    secret = "pg-secret-0123456789"
    delivered = [{"name": "db_password", "delivery": "env", "env": "PGPASSWORD", "value": secret}]

    class _Streaming(_Handler):
        def handle(self) -> None:
            header = json.loads(self.rfile.readline())
            self.rfile.readline()  # run
            self.server.seen.append(header)  # type: ignore[attr-defined]
            for text in ("pw=" + secret[:6], secret[6:] + "\n"):
                self.wfile.write(json.dumps({"type": "output", "stream": "stdout", "text": text}).encode() + b"\n")
            answer = {"type": "result", "exit_code": 1, "stdout": f"pw={secret}\n", "stderr": f"auth {secret} refused"}
            self.wfile.write(json.dumps(answer).encode() + b"\n")
            content = f"dsn=postgres://app:{secret}@db".encode()
            self.wfile.write(json.dumps({"type": "file", "path": "out/dsn.txt", "size": len(content), "mode": 0o644})
                             .encode() + b"\n" + content + b'{"type": "done"}\n')

    logged: List[Any] = []
    monkeypatch.setattr(wsc, "log_exec", lambda argv, code, duration, out, err, cid: logged.append((out, err)))
    server = seat(lambda h: None)
    server.RequestHandlerClass = _Streaming
    linked(server)
    streamed: List[str] = []

    class _Sink:
        def __call__(self, stream: str, text: str, skipped: int = 0) -> None:
            streamed.append(text)

        def truncated(self) -> None:
            pass

    with wsc.open_workspace_seat(**SCOPE) as session:
        result = wsc.exec_in_seat(session, ExecutionRequest(argv=["psql"], cwd="/scratch"), on_output=_Sink(),
                                  delivered=delivered)
    assert server.seen[0]["delivered"] == delivered  # on this request's header
    assert "".join(streamed) == "pw=***\n"
    assert (result.stdout, result.stderr) == ("pw=***\n", "auth *** refused")
    assert [f.content for f in result.output_files] == [b"dsn=postgres://app:***@db"]
    assert logged == [("pw=***\n", "auth *** refused")]  # the tenant's seat log never sees it either
    # A request with none carries no key.
    server.RequestHandlerClass = _Handler
    server.answer = lambda h: {"type": "result", "exit_code": 0, "stdout": "", "stderr": ""}
    _exec(ExecutionRequest(argv=["true"], cwd="/scratch"))
    assert "delivered" not in server.seen[1]
