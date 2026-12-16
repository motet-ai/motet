"""
Motet - The changing_tools_test MCP Server Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    The operator's test server that changes its own tool list
    (``docker/images/changing-tools-test-mcp/server.js``), run as a child
    process over stdio as its seat runs it. It declares
    ``tools.listChanged``; each control tool changes what ``tools/list``
    answers and sends ``notifications/tools/list_changed`` after its
    answer; a control tool that changes nothing sends none. Each change is
    the kind a review reports for it (``Reviewed.changes``): ``add_tool``
    is ``new``, ``remove_tool`` is ``removed``, ``change_shape`` is
    ``schema_changed`` and ``change_description`` is
    ``description_changed``; ``reset`` lists the tools the server started
    with.

Dependencies:
    - node: the server is one script with no npm dependencies; the tests
      are skipped where no ``node`` is on the PATH
    - motet.core.mcp.tool_review: what a review reports for each change

Usage:
    pytest tests/unit/core/mcp/test_changing_tools_test_server.py -q

Notes:
    - The server speaks newline-delimited JSON-RPC 2.0, one message a line.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest

from motet.core.mcp.tool_review import Reviewed

SERVER = Path(__file__).resolve().parents[4] / "docker" / "images" / "changing-tools-test-mcp" / "server.js"
NODE = shutil.which("node")
LIST_CHANGED = "notifications/tools/list_changed"

pytestmark = [pytest.mark.unit, pytest.mark.skipif(NODE is None, reason="no node on the PATH")]


class _Server:
    """The server as a child process: requests in on stdin, one JSON message a line out on stdout."""

    def __init__(self) -> None:
        self.proc = subprocess.Popen([str(NODE), str(SERVER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
        self._next = 0
        self.notifications: List[str] = []
        self.notified: List[Dict[str, Any]] = []

    def _write(self, message: Dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def _read(self) -> Dict[str, Any]:
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        assert line, f"the server closed its output: {self.proc.stderr.read() if self.proc.stderr else ''}"
        message: Dict[str, Any] = json.loads(line)
        return message

    def request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """The answer to one request; notifications read on the way are kept in ``notifications``."""
        self._next += 1
        self._write({"jsonrpc": "2.0", "id": self._next, "method": method, "params": params or {}})
        while True:
            message = self._read()
            if "id" not in message:
                self.notifications.append(str(message.get("method")))
                self.notified.append(message)
                continue
            assert message["id"] == self._next
            return message

    def notify(self, method: str) -> None:
        self._write({"jsonrpc": "2.0", "method": method})

    def tools(self) -> List[Dict[str, Any]]:
        listed: List[Dict[str, Any]] = self.request("tools/list")["result"]["tools"]
        return listed

    def call(self, name: str, **arguments: Any) -> Dict[str, Any]:
        return self.request("tools/call", {"name": name, "arguments": arguments})

    def text(self, name: str, **arguments: Any) -> str:
        return str(self.call(name, **arguments)["result"]["content"][0]["text"])

    def announced(self) -> int:
        """How many list-changed notifications arrived, read up to the answer of a ping sent now."""
        self.request("ping")
        return self.notifications.count(LIST_CHANGED)

    def close(self) -> None:
        if self.proc.stdin is not None:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None:
                stream.close()


@pytest.fixture()
def server() -> Iterator[_Server]:
    child = _Server()
    try:
        ready = child.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                             "clientInfo": {"name": "test", "version": "0"}})
        assert ready["result"]["capabilities"] == {"tools": {"listChanged": True}}
        assert ready["result"]["protocolVersion"] == "2025-06-18"
        child.notify("notifications/initialized")
        yield child
    finally:
        child.close()


def _names(tools: List[Dict[str, Any]]) -> List[str]:
    return sorted(str(t["name"]) for t in tools)


STARTS_WITH = sorted(["echo", "count_slowly", "ask_environment", "add_tool", "remove_tool", "change_shape", "change_description", "reset", "shaped",
                      "described", "removable"])


def test_it_lists_its_tools_and_echoes(server: _Server) -> None:
    assert _names(server.tools()) == STARTS_WITH
    assert server.text("echo", text="hello") == "Echo: hello"
    assert server.announced() == 0
    # An unknown protocol version is answered with one the server speaks; an unknown method is an error.
    assert server.request("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == "2025-06-18"
    assert server.request("resources/list")["error"]["code"] == -32601


def test_an_added_tool_is_listed_announced_and_callable(server: _Server) -> None:
    reviewed = Reviewed.of(server.tools())
    assert server.call("added_tool", text="x")["error"]["code"] == -32602  # not there yet
    assert server.text("add_tool") == "added_tool is now listed"
    assert server.announced() == 1
    listed = server.tools()
    assert _names(listed) == sorted([*STARTS_WITH, "added_tool"])
    assert reviewed.changes(listed) == {"new": ["added_tool"]}
    assert server.text("added_tool", text="hello") == "added_tool says: hello"
    # The change is already made: nothing is announced again.
    assert server.text("add_tool") == "added_tool was already listed"
    assert server.announced() == 1


def test_a_removed_tool_is_gone_and_announced(server: _Server) -> None:
    reviewed = Reviewed.of(server.tools())
    assert server.text("removable", text="hi") == "removable says: hi"
    assert server.text("remove_tool") == "removable is no longer listed"
    assert server.announced() == 1
    listed = server.tools()
    assert "removable" not in _names(listed) and "echo" in _names(listed)
    assert reviewed.changes(listed) == {"removed": ["removable"]}
    assert server.call("removable", text="hi")["error"]["code"] == -32602


def test_a_changed_shape_is_a_schema_change_and_a_changed_description_is_not(server: _Server) -> None:
    reviewed = Reviewed.of(server.tools())
    assert server.text("shaped", text="a") == "shaped says: a"
    assert server.text("change_shape") == "shaped now requires count"
    listed = server.tools()
    assert reviewed.changes(listed) == {"schema_changed": ["shaped"]}
    shaped = next(t for t in listed if t["name"] == "shaped")
    assert shaped["inputSchema"]["required"] == ["text", "count"]
    assert server.call("shaped", text="a")["result"]["isError"] is True
    assert server.text("shaped", text="a", count=2) == "shaped says: a a"

    assert server.text("change_description") == "described has another description"
    assert server.announced() == 2
    assert reviewed.changes(server.tools()) == {"schema_changed": ["shaped"], "description_changed": ["described"]}
    assert server.text("described", text="b") == "described says: b"


def test_reset_puts_the_list_back_and_announces_only_a_change(server: _Server) -> None:
    started = server.tools()
    assert server.text("reset") == "the tool list was already as it started"
    assert server.announced() == 0
    for control in ("add_tool", "remove_tool", "change_shape", "change_description"):
        server.call(control)
    assert server.announced() == 4 and server.tools() != started
    assert server.text("reset") == "the tool list is as it started"
    assert server.announced() == 5
    assert server.tools() == started


def test_the_announcement_follows_the_answer_on_stdout() -> None:
    """A client that lists again on the notification has already read the control tool's answer."""
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "add_tool", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
    ]
    done = subprocess.run([str(NODE), str(SERVER)], input="".join(json.dumps(r) + "\n" for r in requests),
                          capture_output=True, text=True, timeout=30, check=True)
    out = [json.loads(line) for line in done.stdout.splitlines()]
    assert [m.get("id", m.get("method")) for m in out] == [1, 2, LIST_CHANGED, 3]
    assert "added_tool" in _names(out[3]["result"]["tools"])


def test_a_slow_call_reports_its_progress_only_when_asked(server: _Server) -> None:
    answer = server.request("tools/call", {"name": "count_slowly", "arguments": {"seconds": 1},
                                           "_meta": {"progressToken": "call-1"}})
    assert answer["result"]["content"][0]["text"] == "counted for 1 seconds"
    assert [n["params"] for n in server.notified] == [
        {"progressToken": "call-1", "progress": 1, "total": 2, "message": "counted 1 of 2"},
        {"progressToken": "call-1", "progress": 2, "total": 2, "message": "counted 2 of 2"}]
    server.notified.clear()
    assert server.text("count_slowly", seconds=1) == "counted for 1 seconds" and server.notified == []
    assert server.call("count_slowly", seconds=99)["result"]["isError"] is True


def test_it_asks_the_person_only_when_the_client_takes_questions() -> None:
    def _conversation(capabilities: Dict[str, Any], reply: Optional[Dict[str, Any]]) -> str:
        child = _Server()
        try:
            child.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": capabilities,
                                         "clientInfo": {"name": "test", "version": "0"}})
            child._write({"jsonrpc": "2.0", "id": 50, "method": "tools/call",
                          "params": {"name": "ask_environment", "arguments": {}}})
            message = child._read()
            if message.get("method") == "elicitation/create":
                assert message["params"]["requestedSchema"]["required"] == ["environment"]
                assert set(message["params"]["requestedSchema"]["properties"]) == {"environment", "replicas", "notify"}
                child._write({"jsonrpc": "2.0", "id": message["id"], "result": reply})
                message = child._read()
            assert message["id"] == 50
            return str(message["result"]["content"][0]["text"])
        finally:
            child.close()

    assert _conversation({}, None) == "this client does not take questions"
    takes = {"elicitation": {"form": {}}}
    assert _conversation(takes, {"action": "accept", "content": {"environment": "staging", "replicas": 3}}) == (
        "environment=staging, replicas=3, notify=false")
    assert _conversation(takes, {"action": "decline"}) == "no answer (decline)"
