"""
Motet - Remote MCP Server Bridge Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    The bridge against a Streamable HTTP MCP server running in the test
    (``aiohttp.web`` on loopback): a listing is every tool the server lists
    (every page), a call reaches the server, the credential reaches it as
    its header, redirects and oversized messages are refused, an expired MCP
    session is replaced, a refused URL is answered with its reason, and the
    stdio loop answers each request line. Holding a listing and a call to
    the review is the proxy's (``tests/unit/core/mcp/test_tool_review.py``).

Dependencies:
    - pytest (asyncio auto mode), aiohttp.test_utils.TestServer
    - motet.core.mcp.remote_bridge: the module under test
    - motet.core.security.endpoint_urls: the pinned session (private
      addresses allowed, since the test server is on loopback)

Usage:
    pytest tests/unit/core/mcp/test_remote_bridge.py -q

Notes:
    - The address cases themselves are in
      tests/unit/core/security/test_endpoint_urls.py; here a refused URL is
      checked through the bridge's start.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from motet.core.mcp import remote_bridge as rb
from motet.core.security.endpoint_urls import pinned_session


def _tool(name: str, **extra: Any) -> Dict[str, Any]:
    return {"name": name, "description": f"{name} things", "inputSchema": {"type": "object"}, **extra}


class FakeServer:
    """A Streamable HTTP MCP server with switches for the cases under test."""

    def __init__(self) -> None:
        self.tools: List[Dict[str, Any]] = [_tool("list_issues"), _tool("create_issue"), _tool("delete_issue")]
        self.page_size = 0
        self.redirect = False
        self.huge = False
        self.expire_next_list = False
        self.sse = False
        self.headers_seen: List[Dict[str, str]] = []
        self.queries_seen: List[str] = []
        self.calls: List[Dict[str, Any]] = []
        self.sessions = 0
        self.capabilities: Dict[str, Any] = {"tools": {}}
        self.passed: Dict[str, Dict[str, Any]] = {}
        self.passed_seen: List[Any] = []

    async def handle(self, request: web.Request) -> web.StreamResponse:
        self.headers_seen.append(dict(request.headers))
        self.queries_seen.append(request.query_string)
        if self.redirect:
            raise web.HTTPTemporaryRedirect("https://elsewhere.example/mcp")
        body = await request.json()
        method, rid = body.get("method"), body.get("id")
        if rid is None:
            return web.Response(status=202)
        if method == "initialize":
            self.sessions += 1
            result: Dict[str, Any] = {"protocolVersion": "2025-11-25", "capabilities": self.capabilities,
                                      "serverInfo": {"name": "fake-linear", "version": "9.9"}}
            return web.json_response({"jsonrpc": "2.0", "id": rid, "result": result},
                                     headers={"mcp-session-id": f"s{self.sessions}"})
        if method == "tools/list":
            if self.expire_next_list and request.headers.get("mcp-session-id"):
                self.expire_next_list = False
                return web.Response(status=404)
            if self.huge:
                return web.Response(body=b'{"jsonrpc":"2.0","id":"x","result":{"tools":[],"pad":"'
                                    + b"a" * (9 * 1024 * 1024) + b'"}}', content_type="application/json")
            tools, cursor = self.tools, (body.get("params") or {}).get("cursor")
            result = {"tools": tools}
            if self.page_size:
                start = int(cursor or 0)
                result = {"tools": tools[start:start + self.page_size]}
                if start + self.page_size < len(tools):
                    result["nextCursor"] = str(start + self.page_size)
            return self._reply(rid, result)
        if method == "tools/call":
            self.calls.append(body["params"])
            return self._reply(rid, {"content": [{"type": "text", "text": f"did {body['params']['name']}"}]})
        if method in self.passed:
            self.passed_seen.append((method, body.get("params") or {}))
            return self._reply(rid, self.passed[method])
        return web.json_response({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "no"}})

    def _reply(self, rid: Any, result: Dict[str, Any]) -> web.StreamResponse:
        message = {"jsonrpc": "2.0", "id": rid, "result": result}
        if self.sse:
            return web.Response(text=f"event: message\ndata: {json.dumps(message)}\n\n",
                                content_type="text/event-stream")
        return web.json_response(message)


@pytest.fixture
async def server():
    fake = FakeServer()
    app = web.Application(client_max_size=20 * 1024 * 1024)
    app.router.add_post("/mcp", fake.handle)
    test_server = TestServer(app, host="127.0.0.1")
    await test_server.start_server()
    fake.url = str(test_server.make_url("/mcp"))
    yield fake
    await test_server.close()


async def _bridge(fake: FakeServer, *, credential="tok", key_header="") -> rb.RemoteBridge:
    client = rb.RemoteMCPClient(fake.url, session=pinned_session(allow_private=True),
                                credential=credential, key_header=key_header, service_id="linear")
    return rb.RemoteBridge(client)


async def _ask(bridge: rb.RemoteBridge, method: str, params: Dict[str, Any] | None = None) -> Dict[str, Any]:
    reply = await bridge.handle({"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}})
    assert reply is not None and reply["id"] == 7
    return reply


async def _close(bridge: rb.RemoteBridge) -> None:
    assert bridge._client is not None
    await bridge._client.close()


async def test_initialize_answers_with_the_servers_name_and_motets_capabilities(server) -> None:
    bridge = await _bridge(server)
    reply = await _ask(bridge, "initialize", {"protocolVersion": "2025-06-18"})
    await _close(bridge)
    assert reply["result"]["serverInfo"] == {"name": "fake-linear", "version": "9.9"}
    assert reply["result"]["protocolVersion"] == "2025-06-18"
    assert reply["result"]["capabilities"] == {"tools": {"listChanged": True}}


async def test_a_listing_is_every_tool_the_server_lists_and_every_call_reaches_it(server) -> None:
    """The proxy holds both to the review; a tool too large to offer is the review's to mark unfit."""
    server.tools.append(_tool("huge_tool", description="x" * (rb.MAX_DESCRIPTION_CHARS + 1)))
    bridge = await _bridge(server)
    listed = await _ask(bridge, "tools/list")
    called = await _ask(bridge, "tools/call", {"name": "delete_issue", "arguments": {}})
    await _close(bridge)
    assert [t["name"] for t in listed["result"]["tools"]] == ["list_issues", "create_issue", "delete_issue",
                                                              "huge_tool"]
    assert "_meta" not in listed["result"]
    assert rb.tool_fit_problem(server.tools[-1]) is not None
    assert called["result"]["content"][0]["text"] == "did delete_issue"


async def test_a_listing_reads_every_page(server) -> None:
    server.page_size = 2
    bridge = await _bridge(server)
    reply = await _ask(bridge, "tools/list")
    await _close(bridge)
    assert [t["name"] for t in reply["result"]["tools"]] == ["list_issues", "create_issue", "delete_issue"]


async def test_a_call_carries_the_bearer_credential(server) -> None:
    bridge = await _bridge(server, credential="secret-token")
    reply = await _ask(bridge, "tools/call", {"name": "create_issue", "arguments": {"title": "t"}})
    await _close(bridge)
    assert reply["result"]["content"][0]["text"] == "did create_issue"
    assert server.calls == [{"name": "create_issue", "arguments": {"title": "t"}}]
    assert all(h.get("Authorization") == "Bearer secret-token" for h in server.headers_seen)


async def test_a_named_key_header_carries_the_raw_key(server) -> None:
    bridge = await _bridge(server, credential="k-123", key_header="X-API-Key")
    await _ask(bridge, "tools/list")
    await _close(bridge)
    assert server.headers_seen[-1].get("X-API-Key") == "k-123"
    assert "Authorization" not in server.headers_seen[-1]


async def test_an_event_stream_answer_is_read(server) -> None:
    server.sse = True
    bridge = await _bridge(server)
    reply = await _ask(bridge, "tools/list")
    await _close(bridge)
    assert [t["name"] for t in reply["result"]["tools"]] == ["list_issues", "create_issue", "delete_issue"]


async def test_a_redirect_is_refused_naming_the_target(server) -> None:
    server.redirect = True
    bridge = await _bridge(server)
    reply = await _ask(bridge, "tools/list")
    await _close(bridge)
    assert "elsewhere.example" in reply["error"]["message"]
    assert len(server.headers_seen) == 1


async def test_a_message_over_8_mib_is_refused(server) -> None:
    bridge = await _bridge(server)
    await _ask(bridge, "initialize")
    server.huge = True
    reply = await _ask(bridge, "tools/list")
    await _close(bridge)
    assert "larger than" in reply["error"]["message"]


async def test_more_than_500_tools_is_refused(server) -> None:
    server.tools = [_tool(f"t{i}") for i in range(rb.MAX_TOOLS + 1)]
    bridge = await _bridge(server)
    reply = await _ask(bridge, "tools/list")
    await _close(bridge)
    assert f"more than {rb.MAX_TOOLS}" in reply["error"]["message"]


async def test_an_expired_session_gets_a_new_one_and_the_request_again(server) -> None:
    bridge = await _bridge(server)
    await _ask(bridge, "initialize")
    server.expire_next_list = True
    reply = await _ask(bridge, "tools/list")
    await _close(bridge)
    assert len(reply["result"]["tools"]) == 3
    assert server.sessions == 2


async def test_other_methods_are_not_found(server) -> None:
    bridge = await _bridge(server)
    reply = await _ask(bridge, "resources/list")
    await _close(bridge)
    assert reply["error"]["code"] == rb.METHOD_NOT_FOUND


async def test_resources_and_prompts_the_server_offers_are_passed_to_it(server) -> None:
    server.capabilities = {"tools": {}, "resources": {"subscribe": False}, "logging": {}}
    server.passed = {"resources/read": {"contents": [{"uri": "doc://1", "text": "hello"}]},
                     "prompts/list": {"prompts": [{"name": "summarize"}]}}
    bridge = await _bridge(server)
    told = await _ask(bridge, "initialize")
    read = await _ask(bridge, "resources/read", {"uri": "doc://1"})
    prompts = await _ask(bridge, "prompts/list")
    await _close(bridge)
    assert told["result"]["capabilities"] == {"resources": {"subscribe": False}, "tools": {"listChanged": True}}
    assert read["result"] == {"contents": [{"uri": "doc://1", "text": "hello"}]}
    assert server.passed_seen == [("resources/read", {"uri": "doc://1"})]
    # The server declared no prompts, so the bridge does not ask it for them.
    assert prompts["error"]["code"] == rb.METHOD_NOT_FOUND


async def test_a_refused_url_is_answered_with_its_reason(monkeypatch) -> None:
    monkeypatch.delenv("MOTET_MCP_REMOTE_ALLOW_PRIVATE", raising=False)
    bridge = rb.bridge_from_environment({rb.ENV_URL: "https://169.254.169.254/mcp"})
    reply = await _ask(bridge, "initialize")
    assert "non-public" in reply["error"]["message"]
    assert (await _ask(bridge, "ping"))["result"] == {}


def test_the_operators_deny_list_refuses_a_public_host() -> None:
    config = SimpleNamespace(mcp_remote_allow_private=False, mcp_remote_allow_domains=None,
                             mcp_remote_deny_domains="mcp.bad.example")
    public = lambda host, port, type=0, family=0: [(2, 1, 6, "", ("8.8.8.8", port))]  # noqa: E731
    assert "host list" in (rb.remote_url_refusal("https://mcp.bad.example/mcp", config=config, resolver=public) or "")
    assert rb.remote_url_refusal("https://mcp.ok.example/mcp", config=config, resolver=public) is None


def test_the_call_timeout_comes_from_the_environment() -> None:
    assert rb.call_timeout_seconds({rb.ENV_CALL_TIMEOUT: "9000"}) == rb.MAX_CALL_TIMEOUT_SECONDS
    assert rb.call_timeout_seconds({}) == rb.DEFAULT_CALL_TIMEOUT_SECONDS


async def test_the_stdio_loop_answers_each_request_line(server) -> None:
    bridge = await _bridge(server)
    reader = asyncio.StreamReader()
    for message in ({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}):
        reader.feed_data((json.dumps(message) + "\n").encode())
    reader.feed_data(b"not json\n")
    reader.feed_eof()
    written: List[Dict[str, Any]] = []
    await rb.serve_stdio(bridge, reader, written.append)
    await _close(bridge)
    by_id = {m.get("id"): m for m in written}
    assert by_id[1]["result"]["serverInfo"]["name"] == "fake-linear"
    assert len(by_id[2]["result"]["tools"]) == 3
    assert by_id[None]["error"]["code"] == -32700


async def test_the_compiled_bridge_runs_as_a_process_over_stdio(server, monkeypatch) -> None:
    """The stdio service a remote server.yaml compiles to, run as a process with this interpreter."""
    import os
    import sys
    from pathlib import Path

    from motet.core.mcp.remote_servers import compile_remote_service

    monkeypatch.setenv("MOTET_MCP_REMOTE_ALLOW_PRIVATE", "true")
    compiled = compile_remote_service("linear", {
        "transport": "remote", "remote": {"url": server.url, "auth": "key"}, "visibility": "tenant",
        "tools": [{**_tool("create_issue"), "state": "offered"}, {"name": "delete_issue", "state": "off"}]})
    assert compiled["command"] == "python"  # a seat runs it with its own interpreter; so does this test
    assert "MOTET_REMOTE_MCP_TOOLS" not in compiled["env"]  # the seat's proxy holds the review
    root = Path(__file__).resolve().parents[4]
    # The seat's own path (``/app``) plus this checkout's runtime and SDK, which a test image does not install.
    env = {"PATH": os.environ.get("PATH", ""), **compiled["env"], "MOTET_REMOTE_MCP_CREDENTIAL": "proc-key",
           "PYTHONPATH": os.pathsep.join([compiled["env"].get("PYTHONPATH", ""), str(root),
                                          str(root / "motet-sdk" / "src")])}
    proc = await asyncio.create_subprocess_exec(sys.executable, *compiled["args"], env=env,
                                                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    assert proc.stdin is not None and proc.stdout is not None

    async def ask(rid: int, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n").encode())
        await proc.stdin.drain()
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=30)
        if not line:  # the bridge exited: say why
            assert proc.stderr is not None
            raise AssertionError(f"the bridge exited: {(await proc.stderr.read()).decode()[-2000:]}")
        return json.loads(line)

    try:
        assert (await ask(1, "initialize", {}))["result"]["serverInfo"]["name"] == "fake-linear"
        listed = await ask(2, "tools/list", {})
        assert len(listed["result"]["tools"]) == 3
        called = await ask(3, "tools/call", {"name": "create_issue", "arguments": {"title": "x"}})
        assert called["result"]["content"][0]["text"] == "did create_issue"
    finally:
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(), timeout=15)
    assert server.headers_seen[-1].get("Authorization") == "Bearer proc-key"
    assert server.calls == [{"name": "create_issue", "arguments": {"title": "x"}}]


async def test_a_url_with_settings_in_its_query_is_used_as_given(server) -> None:
    client = rb.RemoteMCPClient(f"{server.url}?read_only=true&project_ref=abc",
                                session=pinned_session(allow_private=True), service_id="supabase")
    bridge = rb.RemoteBridge(client)
    listed = await _ask(bridge, "tools/list")
    await _close(bridge)
    assert listed["result"]["tools"] and set(server.queries_seen) == {"read_only=true&project_ref=abc"}


def test_a_remote_url_may_carry_settings_but_not_a_credential() -> None:
    config = SimpleNamespace(mcp_remote_allow_private=False, mcp_remote_allow_domains=None, mcp_remote_deny_domains=None)
    public = lambda host, port, type=0, family=0: [(2, 1, 6, "", ("8.8.8.8", port))]  # noqa: E731
    assert rb.remote_url_refusal("https://mcp.supabase.com/mcp?read_only=true", config=config, resolver=public) is None
    why = rb.remote_url_refusal("https://mcp.example.com/mcp?access_token=t", config=config, resolver=public)
    assert why and "credential" in why
