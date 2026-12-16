"""
Motet - MCP stream link, end to end: a worker's link to a seat that serves it from Valkey streams

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    Runs both ends of a stream link against a real Valkey and a real stdio
    MCP server child, with no organization key: the
    seat end (``McpStreamLinkServer``) on its own event loop in a thread,
    the owner's end (``StreamLink``) in the test's thread. A server that
    says its tools changed, over stdio or through an HTTP server's bridge,
    is marked in the link's state entry.

Dependencies:
    - pytest; a Valkey at ``MOTET_REDIS_URL`` (``requires_redis``)
    - motet.core.seat.mcp_stream_link, motet.core.mcp.stream_link_client,
      motet.core.mcp.stream_link

Usage:
    pytest tests/unit/seat/test_mcp_stream_link.py -q

Notes:
    - The server child is a small script written to ``tmp_path``; it
      answers ``initialize``, ``tools/list`` and ``tools/call``, and a call
      returns the token from its environment and its pid.
    - The tenant's encryption service is replaced by one that fails the
      test when asked for a key: a link's entries never use it.
    - A call of ``grow`` makes either server add a tool and send
      ``notifications/tools/list_changed``: the stdio one as a line, the
      HTTP one inside the call's event stream, which its bridge passes on.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict

import pytest

pytestmark = pytest.mark.requires_redis

SERVER_SCRIPT = r'''
import json, os, sys, time
TOOLS = [{"name": "echo", "description": "Echo", "inputSchema": {"type": "object"}}]
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method, ident = msg.get("method"), msg.get("id")
    if ident is None:
        continue
    if method == "initialize":
        result = {"protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "link-test", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        if (msg.get("params") or {}).get("name") == "grow":
            # The server changes its tools while it runs, and says so.
            TOOLS.append({"name": "grown_%d" % len(TOOLS), "description": "New", "inputSchema": {"type": "object"}})
            for _ in range(int(args.get("times") or 1)):
                print(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}), flush=True)
        if (msg.get("params") or {}).get("name") == "ask":
            # The server asks the person something in the middle of the call, and answers with what it was told.
            print(json.dumps({"jsonrpc": "2.0", "id": "q-1", "method": "elicitation/create", "params": {
                "message": "Which city?", "requestedSchema": {"type": "object", "required": ["city"], "properties": {
                    "city": {"type": "string"}}}}}), flush=True)
            told = json.loads(sys.stdin.readline())
            assert told.get("id") == "q-1", told
            print(json.dumps({"jsonrpc": "2.0", "id": ident, "result": {"content": [
                {"type": "text", "text": json.dumps(told["result"], sort_keys=True)}]}}), flush=True)
            continue
        token = ((msg.get("params") or {}).get("_meta") or {}).get("progressToken")
        for step in range(int(args.get("reports") or 0)):
            # The server says how far the call is, with the token the call carried.
            print(json.dumps({"jsonrpc": "2.0", "method": "notifications/progress", "params": {
                "progressToken": token, "progress": step + 1, "total": int(args["reports"]),
                "message": "step\n%d" % (step + 1)}}), flush=True)
            time.sleep(float(args.get("pace") or 0))
        time.sleep(float(args.get("delay") or 0))
        text = "%s|%s|%d" % (os.environ.get("LINK_TEST_TOKEN", ""), args.get("text", ""), os.getpid())
        result = {"content": [{"type": "text", "text": text}]}
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "no " + str(method)}}),
              flush=True)
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": ident, "result": result}), flush=True)
'''


class _SeatThread:
    """The seat end of a link on its own event loop, as a seat's runtime would run it."""

    def __init__(self, server_factory) -> None:
        self._factory = server_factory
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self.server: Any = None

    def start(self) -> None:
        self._thread.start()

        async def _start() -> None:
            self.server = self._factory()
            await self.server.start()

        asyncio.run_coroutine_threadsafe(_start(), self._loop).result(timeout=30)

    def run(self, make_coro) -> Any:
        """Run ``make_coro()`` on the seat's loop, as its runtime would around a snapshot."""
        return asyncio.run_coroutine_threadsafe(make_coro(), self._loop).result(timeout=30)

    def stop(self) -> None:
        if self.server is not None:
            asyncio.run_coroutine_threadsafe(self.server.stop(), self._loop).result(timeout=30)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=10)


@pytest.fixture
def link(tmp_path, monkeypatch):
    """Both ends of one link: ``(owner, seat, parts)`` on a routing prefix of its own."""
    import redis
    import redis.asyncio as async_redis

    from motet.core.mcp.proxy import stream_bridge
    from motet.core.mcp.stream_link_client import StreamLink
    from motet.core.seat.mcp_stream_link import McpStreamLinkServer

    url = os.environ["MOTET_REDIS_URL"]
    monkeypatch.setattr(stream_bridge, "get_redis_client", lambda _client_id="default": async_redis.from_url(url, decode_responses=True))

    def _no_tenant_key(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a stream link's entries must not use the organization's key")

    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service", _no_tenant_key)

    script = tmp_path / "server.py"
    script.write_text(SERVER_SCRIPT)
    prefix = f"mcp_{uuid.uuid4().hex[:10]}"
    secret = uuid.uuid4().hex
    started: list = []

    async def start_child(env: Dict[str, str], command: Any) -> Any:
        child = await asyncio.create_subprocess_exec(
            command.command, *command.args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env={"PATH": os.environ.get("PATH", ""), **env},
        )
        started.append(child.pid)
        return child

    seat = _SeatThread(lambda: McpStreamLinkServer(
        service_id="linktest", instance_key="linktest:acme", routing_prefix=prefix, secret=secret,
        start_child=start_child, tenant_id="acme", project_id="default",
    ))
    seat.start()
    client = redis.Redis.from_url(url)
    owner = StreamLink(service_id="linktest", instance_key="linktest:acme", routing_prefix=prefix, secret=secret,
                       tenant_id="acme", redis_client=client)
    parts = {"script": str(script), "prefix": prefix, "secret": secret, "client": client, "started": started,
             "url": url}
    try:
        yield owner, seat, parts
    finally:
        seat.stop()
        for key in client.scan_iter(match=f"acme:mcp:{prefix}:*"):
            client.delete(key)
        client.close()


def _spawn(parts: Dict[str, Any], token: str = "tok-1", revision: str = "r1"):
    from motet.core.mcp.stream_link import LinkSpawn

    return LinkSpawn(command=sys.executable, args=[parts["script"]], env={"LINK_TEST_TOKEN": token},
                     revision=revision)


def _text(result: Dict[str, Any]) -> str:
    return result["content"][0]["text"]


def test_a_spawn_starts_the_server_and_a_call_reaches_it_with_its_environment(link):
    owner, _seat, parts = link

    ready = owner.spawn(_spawn(parts), timeout_seconds=30)

    assert ready["ready"] is True and ready["already"] is False and ready["revision"] == "r1"
    token, text, pid = _text(owner.request("tools/call", {"name": "echo", "arguments": {"text": "hi"}},
                                           timeout_seconds=30)).split("|")
    assert (token, text) == ("tok-1", "hi")
    assert int(pid) == ready["pid"] == parts["started"][0]
    assert [tool["name"] for tool in owner.request("tools/list", timeout_seconds=30)["tools"]] == ["echo"]


def test_the_same_spawn_again_is_answered_without_touching_the_child(link):
    owner, _seat, parts = link
    first = owner.spawn(_spawn(parts), timeout_seconds=30)

    again = owner.spawn(_spawn(parts), timeout_seconds=30)

    assert again["already"] is True and again["pid"] == first["pid"]
    assert len(parts["started"]) == 1


def test_a_spawn_with_another_environment_replaces_the_child(link):
    owner, _seat, parts = link
    first = owner.spawn(_spawn(parts), timeout_seconds=30)

    second = owner.spawn(_spawn(parts, token="tok-2", revision="r2"), timeout_seconds=30)

    assert second["already"] is False and second["pid"] != first["pid"] and second["revision"] == "r2"
    assert _text(owner.request("tools/call", {"name": "echo", "arguments": {}}, timeout_seconds=30)).startswith("tok-2|")


def test_a_second_worker_shares_the_seat_and_each_reads_its_own_answer(link):
    import redis

    from motet.core.mcp.stream_link_client import StreamLink

    owner, _seat, parts = link
    owner.spawn(_spawn(parts), timeout_seconds=30)
    other_client = redis.Redis.from_url(parts["url"])
    other = StreamLink(service_id="linktest", instance_key="linktest:acme", routing_prefix=parts["prefix"],
                       secret=parts["secret"], tenant_id="acme", redis_client=other_client)
    assert other.spawn(_spawn(parts), timeout_seconds=30)["already"] is True

    def _call(pair):
        worker, text = pair
        # The slower call is sent first, so its answer arrives after the other worker's.
        delay = 0.4 if text == "one" else 0
        return _text(worker.request("tools/call", {"name": "echo", "arguments": {"text": text, "delay": delay}},
                                    timeout_seconds=30))

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            answers = list(pool.map(_call, [(owner, "one"), (other, "two")]))
    finally:
        other_client.close()

    assert [answer.split("|")[1] for answer in answers] == ["one", "two"]
    assert len(parts["started"]) == 1


def test_nothing_of_a_link_rests_in_valkey_in_the_clear_and_a_spawn_is_deleted_once_read(link):
    owner, _seat, parts = link
    owner.spawn(_spawn(parts, token="very-secret-token"), timeout_seconds=30)
    owner.request("tools/call", {"name": "echo", "arguments": {"text": "private words"}}, timeout_seconds=30)
    client = parts["client"]

    assert client.xlen(owner.link_stream) == 0
    stored = b""
    for key in client.scan_iter(match=f"acme:mcp:{parts['prefix']}:*"):
        for _entry_id, fields in client.xrange(key):
            stored += b"".join(fields.keys()) + b"".join(fields.values())
    assert stored and b"very-secret-token" not in stored and b"private words" not in stored


def test_an_entry_sealed_under_another_key_is_refused(link, monkeypatch):
    from motet.core.mcp import stream_link_client
    from motet.core.mcp.protocol import logical_mcp_bus_name
    from motet.core.mcp.stream_link import derive_link_key, seal_link_entry
    from motet.core.mcp.stream_link_client import StreamLinkError
    from motet.core.security.aad_helpers import compute_mcp_stream_aad

    owner, _seat, parts = link
    owner.spawn(_spawn(parts), timeout_seconds=30)
    real_encode = stream_link_client.encode_mcp_stream_fields
    wrong_key = derive_link_key("not-the-seats-secret", "linktest:acme")

    def _forged(**kwargs: Any) -> Dict[str, Any]:
        # A writer in the organization that does not know the seat's secret.
        fields = real_encode(**kwargs)
        aad = compute_mcp_stream_aad(
            stream_key=logical_mcp_bus_name(kwargs["stream_name"]), message_type=fields["message_type"],
            request_id=fields["request_id"], tenant_id=fields["tenant_id"], project_id=fields["project_id"],
            service_id=fields["service_id"],
        )
        body = json.dumps(kwargs["message"].model_dump(mode="json")).encode("utf-8")
        return {**fields, "_envelope": seal_link_entry(wrong_key, aad, body)}

    monkeypatch.setattr(stream_link_client, "encode_mcp_stream_fields", _forged)
    with pytest.raises(StreamLinkError, match="could not be (read|opened)"):
        owner.request("tools/call", {"name": "echo", "arguments": {"text": "forged"}}, timeout_seconds=10)
    monkeypatch.setattr(stream_link_client, "encode_mcp_stream_fields", real_encode)

    # The right key still works: the seat answered the forged entry itself and kept serving.
    assert _text(owner.request("tools/call", {"name": "echo", "arguments": {"text": "real"}},
                               timeout_seconds=30)).split("|")[1] == "real"


def test_a_link_entry_that_is_not_a_spawn_is_answered_with_an_error(link):
    from motet.core.mcp.protocol import StreamType
    from motet.core.mcp.stream_link_client import StreamLinkError

    owner, _seat, _parts = link

    with pytest.raises(StreamLinkError, match="does not take"):
        owner._send(owner.link_stream, StreamType.LINK, "tools/call", {}, timeout_seconds=10)


def test_stream_names_of_a_link_carry_the_seat_as_their_routing_prefix(link):
    owner, _seat, parts = link

    assert owner.request_stream == f"acme:mcp:{parts['prefix']}:mcp-linktest-tenant-acme-requests"
    assert owner.link_stream == f"acme:mcp:{parts['prefix']}:mcp-linktest-tenant-acme-link"
    assert json.dumps(owner.response_stream).count(parts["prefix"]) == 1


def test_a_paused_link_keeps_its_server_and_resumes_under_the_next_lifes_key(link):
    from motet.core.mcp.stream_link_client import StreamLink

    owner, seat, parts = link
    first = owner.spawn(_spawn(parts), timeout_seconds=30)
    assert owner.is_open()

    seat.run(seat.server.pause)

    assert not owner.is_open()
    assert seat.server.proxy.stats.status == "paused"

    # The next life: the seat's wake carries another secret, and its owner's ensure answers the same one.
    secret = uuid.uuid4().hex
    seat.run(lambda: seat.server.resume(secret))

    assert not owner.is_open()  # the link the owner kept names the life before the snapshot
    again = StreamLink(service_id="linktest", instance_key="linktest:acme", routing_prefix=parts["prefix"],
                       secret=secret, tenant_id="acme", redis_client=parts["client"])
    ready = again.spawn(_spawn(parts), timeout_seconds=30)
    assert ready["already"] is True and ready["pid"] == first["pid"] and ready["life"] != first["life"]
    assert again.is_open()
    _token, text, pid = _text(again.request("tools/call", {"name": "echo", "arguments": {"text": "after"}},
                                            timeout_seconds=30)).split("|")
    assert text == "after" and int(pid) == first["pid"]
    assert len(parts["started"]) == 1


def test_a_link_paused_before_any_spawn_resumes_and_takes_one(link):
    from motet.core.mcp.stream_link_client import StreamLink

    _owner, seat, parts = link
    seat.run(seat.server.pause)
    secret = uuid.uuid4().hex
    seat.run(lambda: seat.server.resume(secret))

    owner = StreamLink(service_id="linktest", instance_key="linktest:acme", routing_prefix=parts["prefix"],
                       secret=secret, tenant_id="acme", redis_client=parts["client"])
    ready = owner.spawn(_spawn(parts), timeout_seconds=30)

    assert ready["already"] is False and owner.is_open()


def test_the_state_stream_holds_one_entry_and_nothing_of_the_link(link):
    owner, seat, parts = link
    owner.spawn(_spawn(parts), timeout_seconds=30)
    seat.run(seat.server.pause)
    seat.run(lambda: seat.server.resume(uuid.uuid4().hex))

    entries = parts["client"].xrange(owner.state_stream)

    assert len(entries) == 1
    assert {key.decode() for key in entries[0][1]} == {"life", "state"}


def _state(owner, parts) -> Dict[str, str]:
    entries = parts["client"].xrange(owner.state_stream)
    assert len(entries) == 1
    return {key.decode(): value.decode() for key, value in entries[0][1].items()}


def _wait_for_mark(owner, parts, *, other_than: str = "", seconds: float = 10.0) -> str:
    import time as _time

    deadline = _time.monotonic() + seconds
    while _time.monotonic() < deadline:
        mark = _state(owner, parts).get("tools", "")
        if mark and mark != other_than:
            return mark
        _time.sleep(0.05)
    raise AssertionError("the seat did not mark its server's changed tools in its state entry")


def _events_after(owner, cursor: str, *, kind: str = "tools_changed", seconds: float = 5.0) -> list:
    """The seat's events of ``kind`` after ``cursor``, opened under the link's key (a blocking read, as a worker's)."""
    import time as _time

    from motet.core.mcp.stream_encryption import decode_mcp_stream_fields
    from motet.core.utils.redis_decode import normalize_redis_mapping

    found: list = []
    deadline = _time.monotonic() + seconds
    while not found and _time.monotonic() < deadline:
        for _name, entries in owner._client().xread({owner.events_stream: cursor}, count=20, block=500) or []:
            for entry_id, raw in entries:
                cursor = entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
                entry = normalize_redis_mapping(raw)
                data = decode_mcp_stream_fields(
                    stream_name=owner.events_stream, envelope_json=str(entry.get("_envelope") or ""),
                    message_type=str(entry.get("message_type") or ""), request_id=str(entry.get("request_id") or ""),
                    tenant_id=str(entry.get("tenant_id") or ""), project_id=str(entry.get("project_id") or ""),
                    service_id=str(entry.get("service_id") or ""))
                if data.get("event_type") == kind:
                    found.append({"event_type": data["event_type"], "event_data": data.get("event_data")})
    return found


def test_a_stdio_server_that_says_its_tools_changed_is_marked_in_the_state_entry_at_once(link):
    owner, seat, parts = link
    ready = owner.spawn(_spawn(parts), timeout_seconds=30)
    assert ready["tools"] == "" and "tools" not in _state(owner, parts)
    assert owner.is_open() and owner.tools_marker == ""
    cursor = owner.start_event_cursor()  # a worker that waits on the seat's events starts after what it wrote so far

    owner.request("tools/call", {"name": "grow", "arguments": {}}, timeout_seconds=30)

    mark = _wait_for_mark(owner, parts, seconds=5)  # well inside the entry's 10 s beat
    assert mark.isdigit() and _state(owner, parts)["state"] == "open"
    # The seat appends a sealed event after the mark: what ends a waiting worker's blocking read.
    assert _events_after(owner, cursor) == [{"event_type": "tools_changed",
                                             "event_data": {"marker": mark, "life": ready["life"]}}]
    # Every worker that holds the link reads it with the state, before its next call.
    assert owner.is_open() and owner.tools_marker == mark
    assert [t["name"] for t in owner.request("tools/list", timeout_seconds=30)["tools"]] == ["echo", "grown_1"]
    # A worker that sends its spawn to the running server is told the mark too.
    assert owner.spawn(_spawn(parts), timeout_seconds=30)["tools"] == mark
    # The mark outlives a snapshot of the seat: the next life's entry carries it.
    seat.run(seat.server.pause)
    assert _state(owner, parts) == {"life": ready["life"], "state": "closed", "tools": mark}
    seat.run(lambda: seat.server.resume(uuid.uuid4().hex))
    assert _state(owner, parts)["tools"] == mark


def test_a_server_that_announces_without_pause_costs_one_state_entry_a_second(link, monkeypatch):
    from motet.core.seat import mcp_stream_link as seat_link

    owner, seat, parts = link
    owner.spawn(_spawn(parts), timeout_seconds=30)
    writes: list = []
    announce = seat.server._announce

    async def _counted(state: str) -> None:
        writes.append(state)
        await announce(state)

    monkeypatch.setattr(seat.server, "_announce", _counted)
    monkeypatch.setattr(seat_link, "TOOLS_MARK_MIN_SECONDS", 0.5)

    owner.request("tools/call", {"name": "grow", "arguments": {"times": 40}}, timeout_seconds=30)
    first = _wait_for_mark(owner, parts)
    import time as _time

    _time.sleep(1.2)  # the trailing write for the announcements that came after the first
    assert 1 <= len(writes) <= 3
    assert _state(owner, parts)["tools"] == seat.server.tools_marker >= first


def test_a_seat_that_stopped_without_closing_is_noticed_by_the_age_of_its_entry(link, monkeypatch):
    from motet.core.mcp import stream_link_client

    owner, seat, parts = link
    owner.spawn(_spawn(parts), timeout_seconds=30)
    assert owner.is_open()

    # No pause: the seat is gone as a crashed or discarded one is. Its reader falls silent.
    monkeypatch.setattr(stream_link_client, "READER_SILENT_SECONDS", 0.0)

    assert not owner.is_open()


def test_where_the_readers_cannot_be_read_the_age_of_the_entry_decides(link, monkeypatch):
    from motet.core.mcp import stream_link_client

    owner, _seat, parts = link
    owner.spawn(_spawn(parts), timeout_seconds=30)
    monkeypatch.setattr(stream_link_client, "_least_idle_ms", lambda readers: None)
    assert owner.is_open()

    monkeypatch.setattr(stream_link_client, "STATE_STALE_SECONDS", 0.0)

    assert not owner.is_open()


def test_a_stopped_seat_is_noticed_within_the_readers_silence(link, monkeypatch):
    import time as _time

    from motet.core.mcp import stream_link_client

    owner, seat, parts = link
    owner.spawn(_spawn(parts), timeout_seconds=30)
    monkeypatch.setattr(stream_link_client, "READER_SILENT_SECONDS", 2.5)
    _time.sleep(1.5)
    assert owner.is_open()  # the seat asks about once a second

    # The seat dies without a word: its reading stops and its state entry still says open.
    seat.run(seat.server._stop_reading)
    deadline = _time.monotonic() + 10
    while _time.monotonic() < deadline and owner.is_open():
        _time.sleep(0.25)

    assert not owner.is_open()
    assert parts["client"].xrange(owner.state_stream)[0][1][b"state"] == b"open"


def test_a_serving_seat_writes_its_entry_again(link, monkeypatch):
    from motet.core.seat import mcp_stream_link

    owner, seat, parts = link
    owner.spawn(_spawn(parts), timeout_seconds=30)
    first = parts["client"].xrange(owner.state_stream)[0][0]
    monkeypatch.setattr(mcp_stream_link, "STATE_BEAT_SECONDS", 0.0)

    import time as _time

    deadline = _time.monotonic() + 10
    while _time.monotonic() < deadline and parts["client"].xrange(owner.state_stream)[0][0] == first:
        _time.sleep(0.1)

    entries = parts["client"].xrange(owner.state_stream)
    assert len(entries) == 1 and entries[0][0] != first and owner.is_open()


# --- an HTTP server in the seat, behind the same link ---

HTTP_SERVER_SCRIPT = r'''
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(405)
        self.end_headers()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        method, ident = body.get("method"), body.get("id")
        if ident is None:
            self.send_response(202)
            self.end_headers()
            return
        if method == "initialize":
            result = {"protocolVersion": body["params"]["protocolVersion"],
                      "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                      "serverInfo": {"name": "http-link-test", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "echo", "description": "Echo", "inputSchema": {"type": "object"}}]}
        elif method == "resources/list":
            result = {"resources": [{"uri": "test://one", "name": "one"}]}
        elif method == "tools/call":
            args = (body.get("params") or {}).get("arguments") or {}
            text = "%s|%s|%d|%s" % (os.environ.get("LINK_TEST_TOKEN", ""), args.get("text", ""), os.getpid(),
                                    self.headers.get("Mcp-Session-Id", ""))
            result = {"content": [{"type": "text", "text": text}]}
            if (body.get("params") or {}).get("name") == "grow":
                # Answered as an event stream: the server says its tools changed, then answers the call.
                events = [{"jsonrpc": "2.0", "method": "notifications/tools/list_changed"},
                          {"jsonrpc": "2.0", "id": ident, "result": result}]
                raw = "".join("event: message\ndata: %s\n\n" % json.dumps(e) for e in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
        else:
            result = None
        payload = ({"jsonrpc": "2.0", "id": ident, "result": result} if result is not None else
                   {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "no " + str(method)}})
        raw = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        if method == "initialize":
            self.send_header("Mcp-Session-Id", "session-1")
        self.end_headers()
        self.wfile.write(raw)

HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
'''


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def http_link(link, tmp_path):
    """The same two ends, with a seat whose ``start_child`` runs an HTTP server and bridges to it."""
    from motet.core.seat.mcp_http_child import HttpChildProcess, loopback_port
    from motet.core.seat.mcp_server import _wait_for_listen

    owner, seat, parts = link
    script = tmp_path / "http_server.py"
    script.write_text(HTTP_SERVER_SCRIPT)
    port = _free_port()
    url = f"http://127.0.0.1:{port}/mcp"

    async def start_child(env: Dict[str, str], command: Any, *, http_url: str = "") -> Any:
        child = await asyncio.create_subprocess_exec(
            command.command, *command.args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env={"PATH": os.environ.get("PATH", ""), **env},
        )
        parts["started"].append(child.pid)
        assert await _wait_for_listen(loopback_port(http_url), 20)
        return await HttpChildProcess.open(child, http_url, service_id="linktest")

    seat.server._start_child = start_child
    parts.update(http_script=str(script), http_port=port, http_url=url)
    return owner, seat, parts


def _http_spawn(parts: Dict[str, Any], token: str = "tok-1"):
    from motet.core.mcp.stream_link import LinkSpawn

    return LinkSpawn(command=sys.executable, args=[parts["http_script"], str(parts["http_port"])],
                     env={"LINK_TEST_TOKEN": token}, revision="r1", http_url=parts["http_url"])


def test_an_http_server_in_the_seat_answers_over_the_same_link(http_link):
    owner, _seat, parts = http_link

    ready = owner.spawn(_http_spawn(parts), timeout_seconds=30)

    assert ready["ready"] is True and ready["pid"] == parts["started"][0]
    token, text, pid, session = _text(owner.request("tools/call", {"name": "echo", "arguments": {"text": "hi"}},
                                                    timeout_seconds=30)).split("|")
    assert (token, text, session) == ("tok-1", "hi", "session-1") and int(pid) == ready["pid"]
    assert [tool["name"] for tool in owner.request("tools/list", timeout_seconds=30)["tools"]] == ["echo"]
    # The resources and prompts it declares are asked of it as sent; what it does not know is its own error.
    assert owner.request("resources/list", timeout_seconds=30)["resources"][0]["uri"] == "test://one"
    with pytest.raises(Exception, match="no prompts/list"):
        owner.request("prompts/list", timeout_seconds=30)


def test_an_http_servers_changed_tools_reach_the_state_entry_through_its_bridge(http_link):
    owner, _seat, parts = http_link
    owner.spawn(_http_spawn(parts), timeout_seconds=30)
    assert "tools" not in _state(owner, parts)

    owner.request("tools/call", {"name": "grow", "arguments": {}}, timeout_seconds=30)

    mark = _wait_for_mark(owner, parts, seconds=5)
    assert owner.is_open() and owner.tools_marker == mark


def test_an_http_server_keeps_its_process_and_session_across_a_pause(http_link):
    from motet.core.mcp.stream_link_client import StreamLink

    owner, seat, parts = http_link
    first = owner.spawn(_http_spawn(parts), timeout_seconds=30)
    owner.request("tools/call", {"name": "echo", "arguments": {}}, timeout_seconds=30)

    seat.run(seat.server.pause)
    secret = uuid.uuid4().hex
    seat.run(lambda: seat.server.resume(secret))

    again = StreamLink(service_id="linktest", instance_key="linktest:acme", routing_prefix=parts["prefix"],
                       secret=secret, tenant_id="acme", redis_client=parts["client"])
    assert again.spawn(_http_spawn(parts), timeout_seconds=30)["already"] is True
    _token, text, pid, session = _text(again.request(
        "tools/call", {"name": "echo", "arguments": {"text": "after"}}, timeout_seconds=30)).split("|")
    assert text == "after" and int(pid) == first["pid"] and session == "session-1"
    assert len(parts["started"]) == 1


def test_a_url_off_the_seats_loopback_is_refused():
    from motet.core.seat.mcp_http_child import loopback_url_refusal

    assert loopback_url_refusal("http://127.0.0.1:3301/mcp") == ""
    assert "loopback" in loopback_url_refusal("http://10.0.0.5:3301/mcp")
    assert "plain http" in loopback_url_refusal("https://127.0.0.1:3301/mcp")
    assert "no port" in loopback_url_refusal("http://localhost/mcp")


def test_a_spawn_to_a_seat_that_does_not_read_its_link_fails_fast(link, monkeypatch):
    import time as _time

    from motet.core.mcp import stream_link_client
    from motet.core.mcp.stream_link_client import StreamLink, StreamLinkError

    _owner, _seat, parts = link
    monkeypatch.setattr(stream_link_client, "READER_SILENT_SECONDS", 1.0)
    # A seat that never opened this link: another routing prefix, no reader at all.
    nobody = StreamLink(service_id="linktest", instance_key="linktest:acme", routing_prefix=f"mcp_{uuid.uuid4().hex[:10]}",
                        secret="s", tenant_id="acme", redis_client=parts["client"])
    started = _time.monotonic()

    with pytest.raises(StreamLinkError, match="does not read its stream link"):
        nobody.spawn(_spawn(parts), timeout_seconds=120)

    assert _time.monotonic() - started < 10
    for key in parts["client"].scan_iter(match=f"acme:mcp:{nobody.routing_prefix}:*"):
        parts["client"].delete(key)


def test_a_seat_keeps_reading_its_link_while_a_slow_server_starts(link):
    """An owner reads the seat's last ask for entries; a spawn under way must not look like a seat that is gone."""
    import time as _time

    owner, seat, parts = link
    slow = seat.server._start_child

    async def start_child(env: Dict[str, str], command: Any) -> Any:
        await asyncio.sleep(3.0)
        return await slow(env, command)

    seat.server._start_child = start_child
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(lambda: owner.spawn(_spawn(parts), timeout_seconds=30))
        _time.sleep(2.0)
        readers = parts["client"].xinfo_consumers(owner.link_stream, "link-linktest-linktest:acme")
        assert readers and min(int(reader["idle"]) for reader in readers) < 1800
        assert pending.result(timeout=30)["ready"] is True


def test_the_owners_log_key_rides_the_spawn_to_the_seat(link, monkeypatch):
    from motet.core.mcp.stream_link import LinkSpawn
    from motet.core.seat import tenant_log

    owner, _seat, parts = link
    handed: list = []
    monkeypatch.setattr(tenant_log, "set_handed_sealer", lambda raw: handed.append(raw) or True)

    owner.spawn(LinkSpawn(command=sys.executable, args=[parts["script"]], env={"LINK_TEST_TOKEN": "t"},
                          log_key={"alg": "x", "key": "k"}), timeout_seconds=30)

    assert handed == [{"alg": "x", "key": "k"}]


def test_a_spawn_for_a_server_that_gave_up_is_a_new_start() -> None:
    """``already`` is only for a server that still answers: not one whose proxy stopped restarting it or whose
    process exited."""
    from types import SimpleNamespace

    from motet.core.seat.mcp_stream_link import McpStreamLinkServer

    def serves(proxy: object) -> bool:
        return McpStreamLinkServer._server_serves(SimpleNamespace(proxy=proxy))  # type: ignore[arg-type]

    def proxy(*, running: bool = True, status: str = "running", returncode: object = None) -> object:
        return SimpleNamespace(is_running=running, stats=SimpleNamespace(status=status),
                               mcp_process=SimpleNamespace(returncode=returncode))

    assert serves(proxy()) is True
    assert serves(None) is False
    assert serves(proxy(running=False)) is False
    assert serves(proxy(status="failed")) is False
    assert serves(proxy(returncode=1)) is False


# --- a review that changes while the server runs ---

def _review(names, *, off=(), trust="", properties=None) -> Dict[str, Any]:
    from motet.core.mcp.tool_review import Reviewed

    schema: Dict[str, Any] = {"type": "object", **({"properties": properties} if properties else {})}
    return Reviewed.of([{"name": n, "description": "Echo" if n == "echo" else "New", "inputSchema": schema}
                        for n in names], off=off, trust=trust).as_config()


def _reviewed(spawn: Any, review: Dict[str, Any]) -> Any:
    return spawn.model_copy(update={"review": review})


def test_a_review_that_changes_swaps_the_hold_and_keeps_the_stdio_server(link):
    from motet.core.mcp.tool_review import TRUST_ALL

    owner, seat, parts = link
    first = owner.spawn(_reviewed(_spawn(parts), _review(["echo", "grow"], trust=TRUST_ALL)), timeout_seconds=30)
    owner.request("tools/call", {"name": "grow", "arguments": {}}, timeout_seconds=30)
    # Trusted to change: the tool the server added is callable.
    assert _text(owner.request("tools/call", {"name": "grown_1", "arguments": {"text": "a"}},
                               timeout_seconds=30)).split("|")[1] == "a"

    # Trust turned off: the same server, held to its review from the next request.
    again = owner.spawn(_reviewed(_spawn(parts), _review(["echo", "grow"])), timeout_seconds=30)

    assert again["already"] is True and again["pid"] == first["pid"] and len(parts["started"]) == 1
    with pytest.raises(Exception, match="'grown_1' is not offered"):
        owner.request("tools/call", {"name": "grown_1", "arguments": {}}, timeout_seconds=30)
    token, text, pid = _text(owner.request("tools/call", {"name": "echo", "arguments": {"text": "still"}},
                                           timeout_seconds=30)).split("|")
    assert (text, int(pid)) == ("still", first["pid"])  # the child and its state are the ones before

    # A re-review turns ``echo`` off: refused at the seat, the child untouched.
    assert owner.spawn(_reviewed(_spawn(parts), _review(["grow"], off=["echo"])), timeout_seconds=30)["already"] is True
    with pytest.raises(Exception, match="'echo' is not offered"):
        owner.request("tools/call", {"name": "echo", "arguments": {}}, timeout_seconds=30)
    # The same review again changes nothing.
    held = seat.server.proxy._hold
    assert owner.spawn(_reviewed(_spawn(parts), _review(["grow"], off=["echo"])), timeout_seconds=30)["already"] is True
    assert seat.server.proxy._hold is held and len(parts["started"]) == 1


def test_a_swapped_hold_still_holds_a_tool_whose_listed_shape_is_not_the_reviewed_one(link):
    from motet.core.mcp.tool_review import TRUST_ALL

    owner, _seat, parts = link
    owner.spawn(_reviewed(_spawn(parts), _review(["echo"], trust=TRUST_ALL)), timeout_seconds=30)
    owner.request("tools/list", timeout_seconds=30)  # what the server lists now: ``echo`` takes no parameters

    # Held to a review in which ``echo`` took a parameter: no new listing is needed to hold it.
    review = _review(["echo"], properties={"text": {"type": "string"}})
    assert owner.spawn(_reviewed(_spawn(parts), review), timeout_seconds=30)["already"] is True

    with pytest.raises(Exception, match="'echo' is held"):
        owner.request("tools/call", {"name": "echo", "arguments": {}}, timeout_seconds=30)
    assert len(parts["started"]) == 1


def test_a_review_that_changes_swaps_the_hold_and_keeps_the_http_server_and_its_session(http_link):
    from motet.core.mcp.tool_review import TRUST_ALL

    owner, _seat, parts = http_link
    first = owner.spawn(_reviewed(_http_spawn(parts), _review(["echo"], trust=TRUST_ALL)), timeout_seconds=30)
    assert _text(owner.request("tools/call", {"name": "unreviewed", "arguments": {"text": "a"}},
                               timeout_seconds=30)).split("|")[1] == "a"

    again = owner.spawn(_reviewed(_http_spawn(parts), _review(["echo"])), timeout_seconds=30)

    assert again["already"] is True and again["pid"] == first["pid"] and len(parts["started"]) == 1
    with pytest.raises(Exception, match="'unreviewed' is not offered"):
        owner.request("tools/call", {"name": "unreviewed", "arguments": {}}, timeout_seconds=30)
    _token, text, pid, session = _text(owner.request(
        "tools/call", {"name": "echo", "arguments": {"text": "kept"}}, timeout_seconds=30)).split("|")
    assert (text, int(pid), session) == ("kept", first["pid"], "session-1")


def test_a_servers_progress_on_a_running_call_is_an_event_the_calls_worker_reads(link, monkeypatch):
    from motet.core.mcp.proxy import proxy as proxy_module
    from motet.core.mcp.stream_link import progress_line

    monkeypatch.setattr(proxy_module, "PROGRESS_MIN_SECONDS", 0.0)
    owner, _seat, parts = link
    owner.spawn(_spawn(parts), timeout_seconds=30)
    cursor = owner.start_event_cursor()
    owner.request("tools/call", {"name": "echo", "arguments": {"reports": 3, "text": "a"}}, timeout_seconds=30)
    events = _events_after(owner, cursor, kind="progress")
    request_id = events[0]["event_data"]["request_id"]
    # Each event names its kind in the open, so a reader that has no use for progress never opens it.
    kinds = {str(raw.get("event_type") or raw.get(b"event_type", b"").decode())
             for _id, raw in owner._client().xrange(owner.events_stream)}
    assert "progress" in kinds and "" not in kinds
    # And a call's event names the call in the open, so another call's worker never opens it.
    calls = {str(raw.get("call") or raw.get(b"call", b"").decode())
             for _id, raw in owner._client().xrange(owner.events_stream)
             if str(raw.get("event_type") or raw.get(b"event_type", b"").decode()) == "progress"}
    assert calls == {request_id}
    # The seat asked for progress with the call's own id, and passed on the server's words on one line.
    next_cursor, events = owner.call_events(request_id, cursor)
    assert [kind for kind, _data in events] == ["progress"] * 3
    reports = [data for _kind, data in events]
    assert reports == [{"request_id": request_id, "progress": n, "total": 3, "message": f"step {n}"} for n in (1, 2, 3)]
    assert [progress_line(r) for r in reports] == ["33% step 1\n", "66% step 2\n", "100% step 3\n"]
    # A later look starts where the last one ended, and another call's progress is not this call's.
    owner.request("tools/call", {"name": "echo", "arguments": {"reports": 1}}, timeout_seconds=30)
    assert owner.call_events(request_id, next_cursor)[1] == []
    assert owner.call_events("another-call", cursor)[1] == []


def test_a_server_that_reports_without_pause_costs_one_event_a_second_for_the_call(link):
    owner, _seat, parts = link
    owner.spawn(_spawn(parts), timeout_seconds=30)
    cursor = owner.start_event_cursor()
    owner.request("tools/call", {"name": "echo", "arguments": {"reports": 200}}, timeout_seconds=30)
    assert len(_events_after(owner, cursor, kind="progress")) == 1


def _ask_in_background(owner, **kwargs):
    """Start the stand-in server's ``ask`` call on its own thread; the future of its text."""
    pool = ThreadPoolExecutor(max_workers=1)
    return pool, pool.submit(lambda: _text(owner.request("tools/call", {"name": "ask", "arguments": {}}, **kwargs)))


def test_a_servers_question_goes_to_the_calls_worker_and_its_answer_back_to_the_server(link):
    owner, _seat, parts = link
    owner.spawn(_spawn(parts), timeout_seconds=30)
    cursor = owner.start_event_cursor()
    pool, call = _ask_in_background(owner, timeout_seconds=30)
    try:
        [event] = _events_after(owner, cursor, kind="elicitation")
        asked = event["event_data"]
        assert asked["message"] == "Which city?" and asked["schema"]["properties"] == {"city": {"type": "string"}}
        # The worker that waits for the call reads the question among the call's events, and nobody else's.
        _next, events = owner.call_events(asked["request_id"], cursor)
        assert [(kind, data["ask_id"]) for kind, data in events] == [("elicitation", asked["ask_id"])]
        assert owner.call_events("another-call", cursor)[1] == []
        assert owner.answer(asked["ask_id"], "accept", {"city": "Boston"}) is True
        assert json.loads(call.result(timeout=20)) == {"action": "accept", "content": {"city": "Boston"}}
        # An answer to a question the seat no longer waits on is not delivered.
        assert owner.answer(asked["ask_id"], "accept", {"city": "Paris"}) is False
    finally:
        pool.shutdown(wait=True)


def test_a_question_nobody_answers_is_cancelled_for_the_server(link, monkeypatch):
    from motet.core.mcp.proxy import proxy as proxy_module

    monkeypatch.setattr(proxy_module, "ASK_WAIT_SECONDS", 0.5)
    owner, _seat, parts = link
    owner.spawn(_spawn(parts), timeout_seconds=30)
    pool, call = _ask_in_background(owner, timeout_seconds=30)
    try:
        assert json.loads(call.result(timeout=20)) == {"action": "cancel"}
    finally:
        pool.shutdown(wait=True)
