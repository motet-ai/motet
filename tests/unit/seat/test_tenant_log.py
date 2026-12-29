"""
Motet - Seat tenant log tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-29

Description:
    The guest's tenant channel (ADR-0160): ``emit`` does nothing outside a
    seat; inside one, lines go to the slot's ``/log`` in batches with the
    values the guest resolved masked and the command id kept; a content
    line (bundle, MCP, workspace output) is sealed under the tenant's key
    before it leaves, and one the seat cannot seal is counted instead of
    sent; a batch the
    host refuses is counted and the count sent once the host takes lines
    again. The bundle process tags each line its code writes with the call
    on its thread; the launcher sends tagged lines with their command id,
    untagged ones as the bundle's stderr, and keeps the process's own lines
    out; none of the bundle's lines reach the runtime's log or the container
    log. The MCP server seat reads its child's stderr into the log, masks
    the credentials in the child's env, and on its exit writes one summary
    (exit code, exception type) that is the only line on the console; the
    worker writes a workspace command's line and output under the calling
    command. A command's failure line names
    its exception type and public code, never the message (it can quote
    the command's input); a cancellation writes none.

Dependencies:
    - pytest; motet.core.seat.tenant_log, mcp_server, workspace_server;
      motet.core.bundles.process.launcher; motet_sdk.process.host

Usage:
    pytest tests/unit/seat/test_tenant_log.py -q

Notes:
    - ``_LogServer`` is a local HTTP server standing in for the slot's
      identity server; ``_reset`` empties the module's queue and secrets.
    - ``only_flush_sends`` keeps the log's background sender out of a test,
      so what ``flush`` sends, and in how many batches, does not depend on
      timing. One test lets the background sender run.
"""

from __future__ import annotations

import asyncio
import io
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterator, List

import pytest

from motet.core.seat import tenant_log


class _LogServer:
    def __init__(self) -> None:
        self.lines: List[Dict[str, Any]] = []
        self.status = 204
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                if outer.status == 204:
                    outer.lines.extend(json.loads(line) for line in body.splitlines() if line.strip())
                self.send_response(outer.status)
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/log"


def _reset() -> None:
    with tenant_log._lock:
        tenant_log._queue.clear()
        tenant_log._secrets.clear()
        tenant_log._dropped = 0
        tenant_log._unsealed = 0
        tenant_log._tenant = tenant_log._sealer = tenant_log._handed = None


DEK = b"k" * 32


def _seal_for_acme() -> None:
    """A handed data key, as an owner gives a keyless seat (no encryption service needed)."""
    from motet.core.seat.log_seal import LineSealer

    assert tenant_log.set_handed_sealer(LineSealer("acme", DEK, {"k": "wrapped", "i": "iv"}).handoff())


def _text(entry: Dict[str, Any]) -> str:
    """A line as a reader sees it: a sealed one opened with the test key."""
    from motet.core.seat.log_seal import KeyCache, open_entry

    if "sealed" not in entry:
        return entry["line"]
    assert entry["line"] == ""
    cache = KeyCache()
    cache._keys["wrapped"] = DEK
    return open_entry(entry, tenant_id="acme", cache=cache)


@pytest.fixture
def only_flush_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    """The background sender wakes every half second and could take a test's first line before its second is queued.

    Its thread may already run (an earlier test's), so its sends are
    skipped rather than its start.
    """
    send = tenant_log._send_batch
    monkeypatch.setattr(tenant_log, "_send_batch",
                        lambda: threading.current_thread() is not tenant_log._thread and send())


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, only_flush_sends: None) -> Iterator[_LogServer]:
    _reset()
    log_server = _LogServer()
    monkeypatch.setenv("MOTET_TENANT_LOG_URL", log_server.url)
    yield log_server
    log_server.server.shutdown()
    _reset()


def test_outside_a_seat_nothing_is_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    _reset()
    monkeypatch.delenv("MOTET_TENANT_LOG_URL", raising=False)
    monkeypatch.setenv("MOTET_SEAT_LIFECYCLE_BACKEND", "docker")
    tenant_log.emit("not a seat", source="bundle")
    assert not tenant_log._queue
    monkeypatch.setenv("MOTET_SEAT_LIFECYCLE_BACKEND", "firecracker")
    assert tenant_log.enabled() and tenant_log.log_url().endswith(":16380/log")


def test_a_line_is_sent_without_a_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    _reset()
    log_server = _LogServer()
    monkeypatch.setenv("MOTET_TENANT_LOG_URL", log_server.url)
    try:
        tenant_log.emit("sent on its own", source="runtime")
        deadline = time.monotonic() + 20.0
        while not log_server.lines and time.monotonic() < deadline:
            time.sleep(0.02)
        assert [e["line"] for e in log_server.lines] == ["sent on its own"]
    finally:
        log_server.server.shutdown()
        _reset()


def test_a_failure_line_names_the_error_never_its_message(server: _LogServer) -> None:
    tenant_log.emit_command_failure("notes.add", ValueError("note for Dr. Okafor about her biopsy"), command_id="c1")
    tenant_log.emit_command_failure("notes.add", RuntimeError("Task cancelled (wait)"), command_id="c2")

    class TaskCancelledError(Exception):
        pass

    tenant_log.emit_command_failure("notes.add", TaskCancelledError("stop"), command_id="c3")
    assert tenant_log.flush()
    lines = [(e["line"], e.get("command_id")) for e in server.lines]
    assert lines[0] == ("command notes.add failed: ValueError (internal_error)", "c1")
    assert "biopsy" not in json.dumps(server.lines)
    assert lines[1] == ("command notes.add failed: RuntimeError (cancelled)", "c2")
    assert len(lines) == 2  # a cancellation's own exception type writes no failure line


def test_lines_are_sent_masked_with_their_command(server: _LogServer) -> None:
    _seal_for_acme()
    tenant_log.register_secrets_from({"token": "ghp_secretvalue123", "nested": ["sk-another-secret"], "short": "abc"})
    tenant_log.emit("auth with ghp_secretvalue123 failed", source="mcp", stream="stderr")
    tenant_log.emit("using sk-another-secret and abc", source="bundle", command_id="cmd-1")
    tenant_log.emit("odd source", source="nonsense")
    assert tenant_log.flush()
    assert "using" not in json.dumps(server.lines) and "auth with" not in json.dumps(server.lines)  # sealed
    lines = [(e["source"], e["stream"], _text(e), e.get("command_id")) for e in server.lines]
    assert lines == [("mcp", "stderr", "auth with *** failed", None),
                     ("bundle", "stdout", "using *** and abc", "cmd-1"),
                     ("runtime", "stdout", "odd source", None)]


def test_a_refused_batch_is_counted_and_reported_later(server: _LogServer) -> None:
    _seal_for_acme()
    server.status = 429
    tenant_log.emit("lost", source="bundle")
    tenant_log.flush(timeout=0.5)
    server.status = 204
    tenant_log.emit("kept", source="bundle")
    assert tenant_log.flush()
    assert [_text(e) for e in server.lines] == ["1 tenant log lines dropped in the seat (queue full or refused)", "kept"]


def test_a_content_line_the_seat_cannot_seal_is_counted_never_sent(server: _LogServer) -> None:
    tenant_log.emit("the bundle's private output", source="bundle", command_id="cmd-1")
    tenant_log.emit("command x failed: ValueError (internal_error)", source="runtime")
    assert tenant_log.flush()
    tenant_log.emit("next", source="runtime")
    assert tenant_log.flush()
    assert "private output" not in json.dumps(server.lines)
    assert [e["line"] for e in server.lines] == [
        "command x failed: ValueError (internal_error)",
        "1 content log lines not recorded: this seat holds no key to seal them", "next"]


def test_where_the_sealing_module_cannot_load_content_is_counted_and_the_other_lines_still_go(
        server: _LogServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """A batch is never lost whole to the sealer: a line that is not content needs none."""
    import builtins

    real_import = builtins.__import__

    def no_sealing(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "motet.core.seat.log_seal":
            raise ModuleNotFoundError("No module named 'motet'")
        return real_import(name, *args, **kwargs)

    tenant_log.set_tenant("acme")
    unsealed_before = tenant_log.stats["unsealed"]
    monkeypatch.setattr(builtins, "__import__", no_sealing)
    tenant_log.emit_egress("bundle_egress_refused", host="evil.example", port=443, status=403, reason="not allowed")
    tenant_log.emit("its output", source="workspace", command_id="cmd-1")
    assert tenant_log.flush()
    monkeypatch.undo()
    assert [e["line"] for e in server.lines if e["source"] == "egress"] == [
        "egress refused: CONNECT evil.example:443 (403 not allowed)"]
    assert not [e for e in server.lines if e["source"] == "workspace"]
    assert tenant_log.stats["unsealed"] == unsealed_before + 1


def test_a_seat_with_a_tenant_seals_with_its_own_data_key(server: _LogServer, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.seat import log_seal

    wrapped: List[str] = []

    class _Service:
        def wrap_key(self, dek: bytes, tenant_id: str) -> Dict[str, str]:
            wrapped.append(tenant_id)
            return {"wrapped_key": "w-" + tenant_id, "iv": "iv"}

        def unwrap_key(self, blob: Dict[str, str]) -> bytes:
            raise AssertionError("a seat never unwraps")

    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service", lambda: _Service())
    tenant_log.set_tenant("acme")
    tenant_log.emit("hello", source="bundle", command_id="cmd-1")
    tenant_log.emit("again", source="bundle", command_id="cmd-1")
    assert tenant_log.flush()
    assert wrapped == ["acme"]  # one data key for the seat, not one per line
    assert all(e["sealed"]["k"] == "w-acme" and e["line"] == "" for e in server.lines)
    assert tenant_log.handoff()["tenant_id"] == "acme"  # what it hands an MCP server seat it starts
    # One list of which sources are content: the log's own, which the sealing module reads.
    assert log_seal.CONTENT_SOURCES is tenant_log.CONTENT_SOURCES == frozenset({"bundle", "mcp", "workspace"})


def test_the_bundle_process_tags_each_line_with_the_call_on_its_thread() -> None:
    from types import SimpleNamespace

    from motet_sdk.command import bound_context
    from motet_sdk.process.host import OUTPUT_MARKER, TaggedOutput

    target = io.StringIO()
    out = TaggedOutput(target, "stdout")
    with bound_context(SimpleNamespace(command_id="cmd-7")):
        out.write("hello ")
        out.write("world\nsecond line\npartial")
        out.flush()
    out.write("outside a call\n")
    entries = [json.loads(line[len(OUTPUT_MARKER):]) for line in target.getvalue().splitlines()]
    assert entries == [
        {"stream": "stdout", "line": "hello world", "command_id": "cmd-7"},
        {"stream": "stdout", "line": "second line", "command_id": "cmd-7"},
        {"stream": "stdout", "line": "partial", "command_id": "cmd-7"},
        {"stream": "stdout", "line": "outside a call"},
    ]


def test_the_launcher_sends_the_bundles_lines_and_keeps_its_own_out(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles.process.launcher import Launched
    from motet_sdk.process.host import OUTPUT_MARKER

    sent: List[Dict[str, Any]] = []
    monkeypatch.setattr(tenant_log, "emit", lambda line, **kw: sent.append({"line": line, **kw}))

    class _Proc:
        pid = 4242
        stderr = None
        stdout = io.BytesIO("\n".join([
            OUTPUT_MARKER + json.dumps({"stream": "stderr", "line": "Traceback (most recent call last):",
                                        "command_id": "cmd-9"}),
            'BUNDLE_PROCESS imported bundle="demo"',
            "a child process wrote this",
        ]).encode() + b"\n")

        def poll(self) -> None:
            return None

    logged: List[str] = []
    launched = Launched(_Proc(), log=logged.append)
    launched._pump.join(timeout=5)
    assert sent == [
        {"line": "Traceback (most recent call last):", "source": "bundle", "stream": "stderr", "command_id": "cmd-9"},
        {"line": "a child process wrote this", "source": "bundle", "stream": "stderr"},
    ]
    assert logged == ['BUNDLE_PROCESS imported bundle="demo"']  # the bundle's lines never reach the runtime's log
    assert launched.stderr_tail[0] == "Traceback (most recent call last):"  # kept in memory for the exit summary


def test_the_mcp_seat_reads_its_childs_stderr_and_masks_its_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.seat import mcp_server

    sent: List[Dict[str, Any]] = []
    monkeypatch.setattr(tenant_log, "emit", lambda line, **kw: sent.append({"line": tenant_log.mask(line), **kw}))
    _reset()
    mcp_server._register_env_secrets({"GITHUB_TOKEN": "ghp_abcdefghijkl", "LOG_LEVEL": "debugging-verbose"})

    async def _run() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(b"starting\nbad credentials: ghp_abcdefghijkl\nlevel debugging-verbose\n")
        reader.feed_data(b"ValueError: bad credentials ghp_abcdefghijkl\n")
        reader.feed_eof()

        class _Child:
            stderr = reader

            async def wait(self) -> int:
                return 1

        await mcp_server._drain_stderr(_Child(), "github")

    console: List[str] = []
    monkeypatch.setattr(mcp_server, "_log", console.append)
    asyncio.run(_run())
    _reset()
    assert [(s["line"], s["source"], s["stream"]) for s in sent] == [
        ("starting", "mcp", "stderr"), ("bad credentials: ***", "mcp", "stderr"),
        ("level debugging-verbose", "mcp", "stderr"), ("ValueError: bad credentials ***", "mcp", "stderr"),
        ("MCP server github exited (exit 1): ValueError", "runtime", "stderr")]
    # The console gets the exit summary only, never a line the server wrote.
    assert console == ["MCP_SERVER_CHILD_EXITED service=github MCP server github exited (exit 1): ValueError"]


def test_a_workspace_command_goes_in_under_its_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.execution import workspace_seat_client
    from motet.core.seat import workspace_server

    sent: List[Dict[str, Any]] = []
    monkeypatch.setattr(tenant_log, "emit", lambda line, **kw: sent.append({"line": line, **kw}))
    monkeypatch.setattr(workspace_seat_client, "TENANT_LOG_MAX_LINES", 2)
    workspace_seat_client.log_exec(["python", "-c", "print(1)"], 0, 0.42, "a\nb\nc\n", "warn\n", "cmd-3")
    assert not hasattr(workspace_server, "_tenant_log")  # the workspace seat holds no key and writes nothing
    assert [(s["line"], s["stream"], s["command_id"]) for s in sent] == [
        ("$ python -c 'print(1)'  (exit 0, 0.42s)", "stdout", "cmd-3"),
        ("a", "stdout", "cmd-3"), ("b", "stdout", "cmd-3"), ("... 1 more stdout lines", "stdout", "cmd-3"),
        ("warn", "stderr", "cmd-3")]


def test_a_docker_seat_appends_to_its_inbox_by_day_and_stops_at_the_cap(
        monkeypatch: pytest.MonkeyPatch, tmp_path, only_flush_sends: None) -> None:
    _reset()
    monkeypatch.delenv("MOTET_TENANT_LOG_URL", raising=False)
    monkeypatch.delenv("MOTET_SEAT_LIFECYCLE_BACKEND", raising=False)
    monkeypatch.setenv("MOTET_TENANT_LOG_DIR", str(tmp_path))
    assert tenant_log.enabled()
    _seal_for_acme()
    tenant_log.register_secret("ghp_secretvalue123")
    tenant_log.emit("token ghp_secretvalue123 refused", source="mcp", stream="stderr")
    tenant_log.emit("formatting", source="bundle", command_id="cmd-1")
    assert tenant_log.flush()
    path = tenant_log.day_file(str(tmp_path))
    lines = [json.loads(text) for text in open(path).read().splitlines()]
    assert [(e["source"], _text(e), e.get("command_id")) for e in lines] == [
        ("mcp", "token *** refused", None), ("bundle", "formatting", "cmd-1")]
    assert all(e["w"] >= e["t"] for e in lines)
    monkeypatch.setattr(tenant_log, "FILE_MAX_BYTES", 10)
    tenant_log.emit("past the cap", source="bundle")
    tenant_log.flush(timeout=0.5)
    assert len(open(path).read().splitlines()) == 2 and tenant_log._dropped == 1
    _reset()


def test_a_docker_bundle_pairs_output_reaches_the_runtime_through_the_shared_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """The bundle container's init appends the process's output; the runtime follows it from its end."""
    import os
    import subprocess
    import sys

    from motet.core.bundles.process.launcher import OutputFollower
    from motet_sdk.process import init as bundle_init
    from motet_sdk.process.host import OUTPUT_MARKER

    sent: List[Dict[str, Any]] = []
    monkeypatch.setattr(tenant_log, "emit", lambda line, **kw: sent.append({"line": line, **kw}))
    path = tmp_path / "bundle-output.log"
    path.write_bytes(b"from before the runtime attached\n")
    logged: List[str] = []
    follower = OutputFollower(str(path), log=logged.append)
    assert follower.poll() == 0  # starts at the end

    # The init's copy: a real child's output, appended to the file and echoed to its stderr.
    child = subprocess.Popen([sys.executable, "-c", (
        "import json,sys; print('%s' + json.dumps({'stream': 'stdout', 'line': 'format_table: 1 rows', "
        "'command_id': 'cmd-1'})); print('BUNDLE_PROCESS session_open'); sys.stdout.flush()") % OUTPUT_MARKER],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    monkeypatch.setattr(bundle_init.sys, "stderr", io.TextIOWrapper(io.BytesIO()))  # the container's log
    bundle_init._copy_output(child.stdout, str(path))
    child.wait(5)
    with open(path, "ab") as handle:
        handle.write(b"half a li")  # not routed until its newline arrives
    assert follower.poll() == 2
    assert sent == [{"line": "format_table: 1 rows", "source": "bundle", "stream": "stdout", "command_id": "cmd-1"}]
    assert logged == ["BUNDLE_PROCESS session_open"]
    stderr_copy = bundle_init.sys.stderr.buffer.getvalue()
    assert b"BUNDLE_PROCESS session_open" in stderr_copy and b"format_table" not in stderr_copy

    # Past the cap the init moves the file aside; the follower starts the new one from 0.
    os.replace(path, str(path) + ".1")
    path.write_bytes(b"a child process wrote this\n" + b"x" * 400 + b"\n")  # larger than the old offset
    assert follower.poll() == 2
    assert sent[-2] == {"line": "a child process wrote this", "source": "bundle", "stream": "stderr"}


def test_a_bundle_process_exit_is_one_summary_with_its_exception_type(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """The init's exit line becomes the summary; the traceback's message stays the bundle's content."""
    from motet.core.bundles.process.launcher import OutputFollower
    from motet_sdk.process.host import OUTPUT_MARKER

    sent: List[Dict[str, Any]] = []
    monkeypatch.setattr(tenant_log, "emit", lambda line, **kw: sent.append({"line": line, **kw}))
    path = tmp_path / "bundle-output.log"
    path.write_bytes(b"")
    logged: List[str] = []
    follower = OutputFollower(str(path), log=logged.append, bundle_id="notes")
    follower.poll()
    traceback_line = OUTPUT_MARKER + json.dumps({"stream": "stderr", "line": "KeyError: 'ada@example.com'"})
    path.write_bytes(f"{traceback_line}\nBUNDLE_INIT exited code=1; starting again in 1.0s\n".encode())

    follower.poll()

    assert logged == ["bundle process notes exited (exit 1): KeyError"]
    assert sent[-1] == {"line": "bundle process notes exited (exit 1): KeyError", "source": "runtime",
                        "stream": "stderr"}
    assert "ada@example.com" not in logged[0]


def test_a_worker_hands_an_mcp_server_seat_its_data_key_and_the_seat_takes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.mcp import stream_link_client

    _reset()
    assert stream_link_client._log_key() is None  # no key to give: the seat's lines are counted, never sent in clear
    assert tenant_log.set_handed_sealer(None) is False
    handed = {"tenant_id": "acme", "dek": "a2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2s=", "k": "w", "i": "iv"}
    assert tenant_log.set_handed_sealer(handed) is True
    assert stream_link_client._log_key() == handed  # what the spawn carries as ``log_key``
    _reset()


def test_a_worker_seat_seals_under_the_tenant_it_is_assigned(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import worker_assignment

    told: List[Any] = []
    monkeypatch.setattr(tenant_log, "set_tenant", told.append)
    worker_assignment._tell_tenant_log("acme")
    worker_assignment._tell_tenant_log(worker_assignment.ASSIGNMENT_PLATFORM)
    worker_assignment._tell_tenant_log(worker_assignment.ASSIGNMENT_UNASSIGNED)
    assert told == ["acme", None, None]
