"""
Motet - MCP Tool Review Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Every installed server's seat holds it to its review
    (``motet.core.mcp.tool_review``): an installed entry's review offers its
    stored list and turns off the review's other names, and a review's rows
    give its offered tools (as the stored list keeps them, with the
    schema shape a listing is checked against) and its off ones once (a
    tenant's own server always held, an operator's when it has a stored
    list); a call
    outside the offered tools, or to a held one, is refused; a listing keeps
    the offered tools that kept their shape and reports what changed (new,
    removed, schema changed, description changed; new allowed values are
    not a change; a page reports nothing removed). The stdio proxy answers
    a refused call without writing it to the server and holds a listing's
    answer; the HTTP transport refuses a call without posting it. A server
    its organization trusts to change is held to less: a shared one only
    to the tools turned off, one per person to its reviewed tools.

Dependencies:
    - pytest (asyncio auto mode)
    - motet.core.mcp.tool_review: the module under test
    - motet.core.mcp.proxy.proxy and motet.core.mcp.transports.http: where every request passes

Usage:
    pytest tests/unit/core/mcp/test_tool_review.py -q

Notes:
    - The proxy and the HTTP transport run with their stream bridge
      replaced, recording what they publish and acknowledge.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List
from unittest.mock import AsyncMock, patch

import pytest

from motet.core.mcp import tool_review as tr

pytestmark = pytest.mark.unit


def _tool(name: str, **extra: Any) -> Dict[str, Any]:
    return {"name": name, "description": f"{name} things", "inputSchema": {"type": "object"}, **extra}


REVIEWED = [_tool("list_issues"), _tool("create_issue")]
SCHEMA = {"type": "object", "properties": {"title": {"type": "string", "description": "The title"},
                                           "team": {"type": "string", "enum": ["eng", "ops"]}},
          "required": ["title"]}
ROWS = [{"name": "create_issue", "description": "Create an issue", "inputSchema": SCHEMA, "state": "offered"},
        {"name": "delete_issue", "description": "Delete one", "inputSchema": {"type": "object"}, "state": "off"},
        {"name": "huge", "description": "x", "state": "unfit"}]


def _server() -> Dict[str, Any]:
    return {"transport": "remote", "tools": ROWS}


def _hold(off: List[str] = ["delete_issue"]) -> tr.ToolHold:  # noqa: B006
    hold = tr.ToolHold.of(tr.Reviewed.of(REVIEWED, off=off).as_config())
    assert hold is not None
    return hold


def test_a_version_stores_the_offered_tools_with_their_reviewed_text() -> None:
    assert tr.reviewed_tools(_server()) == [
        {"name": "create_issue", "description": "Create an issue", "inputSchema": SCHEMA}]


def test_a_schema_shape_ignores_values_and_text() -> None:
    personal = json.loads(json.dumps(SCHEMA))
    personal["properties"]["team"]["enum"] = ["jane-team"]
    personal["properties"]["title"]["description"] = "Jane's title"
    assert tr.schema_shape(personal) == tr.schema_shape(SCHEMA)
    added = json.loads(json.dumps(SCHEMA))
    added["required"] = ["title", "team"]
    assert tr.schema_shape(added) != tr.schema_shape(SCHEMA)


def test_a_listing_that_lost_or_reshaped_a_reviewed_tool_needs_review() -> None:
    assert tr.listing_mismatch(_server(), [{"name": "create_issue", "inputSchema": SCHEMA}]) is None
    assert "no longer lists create_issue" in (tr.listing_mismatch(_server(), []) or "")
    reshaped = [{"name": "create_issue", "inputSchema": {"type": "object"}}]
    assert "changed the parameters of create_issue" in (tr.listing_mismatch(_server(), reshaped) or "")


def test_a_reviews_rows_give_its_offered_and_off_tools_once() -> None:
    assert tr.turned_off(ROWS) == ["delete_issue", "huge"]
    reviewed = tr.Reviewed.from_rows(ROWS)
    assert sorted(reviewed.offered) == ["create_issue"] and reviewed.off == frozenset({"delete_issue", "huge"})
    assert reviewed.changes([{"name": "create_issue", "description": "Create an issue", "inputSchema": SCHEMA},
                             {"name": "delete_issue"}]) == {}


def test_a_tenant_server_is_always_held_and_an_operator_server_when_it_has_a_stored_list() -> None:
    remote = {"config": {"transport": "remote", "tools": [{"name": "delete_issue", "state": "off"}]}, "tools": []}
    review = tr.review_for_installed(remote)
    assert review == {"offered": {}, "off": ["delete_issue"]}  # every tool turned off: none offered
    operator = {"config": {"transport": "stdio"}, "tools": REVIEWED, "list_version": "1.0.0:sha256:ab:2"}
    assert sorted((tr.review_for_installed(operator) or {})["offered"]) == ["create_issue", "list_issues"]
    assert tr.review_for_installed({"config": {"transport": "stdio"}, "tools": [], "list_version": ""}) is None


def test_a_call_outside_the_offered_tools_or_to_a_held_one_is_refused() -> None:
    hold = _hold()
    assert hold.call_refusal("list_issues") is None
    assert "not offered" in (hold.call_refusal("delete_issue") or "")
    assert "not offered" in (hold.call_refusal("archive_issue") or "")
    assert hold.call_refusal(None) == "tools/call names no tool"
    hold.hold_listing({"tools": [_tool("list_issues"), _tool("create_issue", inputSchema={
        "type": "object", "required": ["team"], "properties": {"team": {"type": "string"}}})]}, whole=True)
    assert "held" in (hold.call_refusal("create_issue") or "")


def test_a_listing_keeps_offered_tools_that_kept_their_shape_and_reports_what_changed() -> None:
    hold = _hold()
    held = hold.hold_listing({"tools": [
        _tool("list_issues", description="lists issues, now with more words"),
        _tool("create_issue", inputSchema={"type": "object", "required": ["team"],
                                            "properties": {"team": {"type": "string"}}}),
        _tool("delete_issue"),
        _tool("archive_issue"),
    ], "_meta": {"other": 1}}, whole=True)
    assert [t["name"] for t in held["tools"]] == ["list_issues"]
    assert held["_meta"] == {"other": 1, tr.CHANGES_META: {
        "new": ["archive_issue"], "schema_changed": ["create_issue"], "description_changed": ["list_issues"]}}


def test_new_allowed_values_are_not_a_change_and_a_tool_gone_is_removed() -> None:
    reviewed = [_tool("list_issues", inputSchema={"type": "object", "properties": {
        "team": {"type": "string", "enum": ["a"]}}}), _tool("create_issue")]
    hold = tr.ToolHold(tr.Reviewed.of(reviewed))
    held = hold.hold_listing({"tools": [_tool("list_issues", inputSchema={"type": "object", "properties": {
        "team": {"type": "string", "enum": ["a", "b"], "default": "b"}}})]}, whole=True)
    assert [t["name"] for t in held["tools"]] == ["list_issues"]
    assert held["_meta"][tr.CHANGES_META] == {"removed": ["create_issue"]}


def test_a_page_reports_nothing_removed_and_keeps_what_other_pages_held() -> None:
    hold = _hold()
    changed = _tool("create_issue", inputSchema={"type": "object", "required": ["x"],
                                                 "properties": {"x": {"type": "string"}}})
    hold.hold_listing({"tools": [changed], "nextCursor": "1"}, whole=False)
    page = hold.hold_listing({"tools": [_tool("list_issues")]}, whole=False)
    assert page["_meta"][tr.CHANGES_META] == {}
    assert "held" in (hold.call_refusal("create_issue") or "")


class _FakeStdin:
    def __init__(self) -> None:
        self.writes: List[bytes] = []

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    async def drain(self) -> None:
        return None


def _proxy(review: Dict[str, Any] | None):
    from motet.core.mcp.proxy.proxy import MCPServerConfig, MotetMCPProxy

    config = MCPServerConfig(server_id="linear", command="echo", review=review)
    with patch("motet.core.mcp.proxy.proxy.MotetMCPStreamBridge") as bridge_cls:
        bridge_cls.return_value = AsyncMock()
        proxy = MotetMCPProxy(config=config, context_id="linear:global")
    proxy.mcp_process = type("P", (), {"stdin": _FakeStdin(), "returncode": None, "pid": 1})()
    return proxy


def _request(rid: str, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
    return {"message_id": f"m-{rid}", "message_data": {
        "id": rid, "service_id": "linear", "jsonrpc_request": {"jsonrpc": "2.0", "id": rid, "method": method,
                                                               "params": params}}}


def _published(proxy) -> List[Dict[str, Any]]:
    return [call.args[1].jsonrpc_response for call in proxy.stream_bridge.publish_message.await_args_list]


async def test_the_proxy_answers_a_refused_call_without_writing_it_to_the_server() -> None:
    proxy = _proxy(tr.Reviewed.of(REVIEWED).as_config())
    await proxy._handle_request_message(_request("r1", "tools/call", {"name": "delete_issue", "arguments": {}}))
    assert proxy.mcp_process.stdin.writes == []
    answer = _published(proxy)[0]
    assert answer["id"] == "r1" and answer["error"]["code"] == tr.REFUSED_CALL_CODE
    assert "not offered" in answer["error"]["message"]
    proxy.stream_bridge.acknowledge_message.assert_awaited()

    await proxy._handle_request_message(_request("r2", "tools/call", {"name": "list_issues", "arguments": {}}))
    assert json.loads(proxy.mcp_process.stdin.writes[0])["params"]["name"] == "list_issues"


async def test_the_proxy_holds_a_listings_answer_and_an_unheld_server_is_passed_through() -> None:
    proxy = _proxy(tr.Reviewed.of(REVIEWED).as_config())
    await proxy._handle_request_message(_request("l1", "tools/list", {}))
    await proxy._handle_jsonrpc_response({"jsonrpc": "2.0", "id": "l1", "result": {
        "tools": [_tool("list_issues"), _tool("archive_issue")]}})
    held = _published(proxy)[0]["result"]
    assert [t["name"] for t in held["tools"]] == ["list_issues"]
    assert held["_meta"][tr.CHANGES_META] == {"new": ["archive_issue"], "removed": ["create_issue"]}

    unheld = _proxy(None)
    await unheld._handle_request_message(_request("c1", "tools/call", {"name": "anything", "arguments": {}}))
    assert unheld.mcp_process.stdin.writes and unheld.stream_bridge.publish_message.await_count == 0


# --- a server its organization trusts to change its tools while it runs ---


def test_an_installs_trust_is_all_for_a_shared_server_and_for_one_per_person() -> None:
    shared = {"config": {"transport": "stdio", "visibility": "project"}, "tools": REVIEWED, "list_version": "x",
              "tools_off": ["delete_issue"]}
    assert tr.trust_for_installed(shared) == tr.TRUST_NONE
    assert "trust" not in (tr.review_for_installed(shared) or {})  # an install not trusted reads as it always did
    trusted = {**shared, "trust_changes": True}
    assert tr.trust_for_installed(trusted) == tr.TRUST_ALL
    review = tr.review_for_installed(trusted) or {}
    assert review["trust"] == tr.TRUST_ALL and review["off"] == ["delete_issue"]
    person = {**trusted, "config": {"transport": "stdio", "visibility": "user"}}
    assert (tr.review_for_installed(person) or {})["trust"] == tr.TRUST_ALL
    assert "trust" not in (tr.review_for_installed({**person, "trust_changes": False}) or {})
    assert tr.Reviewed.from_config(review).trust == tr.TRUST_ALL
    for unknown in ("everything", "offered"):
        with pytest.raises(ValueError, match="trust"):
            tr.Reviewed.from_config({**review, "trust": unknown})


def test_a_trusted_shared_server_is_refused_only_the_tools_turned_off() -> None:
    hold = tr.ToolHold.of(tr.Reviewed.of(REVIEWED, off=["delete_issue"], trust=tr.TRUST_ALL).as_config())
    assert hold is not None
    assert hold.call_refusal("list_issues") is None
    assert hold.call_refusal("archive_issue") is None  # never reviewed: callable at once
    assert "turned off" in (hold.call_refusal("delete_issue") or "")
    reshaped = _tool("create_issue", inputSchema={"type": "object", "required": ["team"],
                                                  "properties": {"team": {"type": "string"}}})
    held = hold.hold_listing({"tools": [_tool("list_issues", description="new words"), reshaped,
                                        _tool("delete_issue"), _tool("archive_issue")]}, whole=True)
    assert [t["name"] for t in held["tools"]] == ["list_issues", "create_issue", "archive_issue"]
    assert held["tools"][0]["description"] == "new words" and held["tools"][1] == reshaped
    assert hold.call_refusal("create_issue") is None and hold.held == set()
    # The change report is the same as under the review rule.
    assert held["_meta"][tr.CHANGES_META] == {
        "new": ["archive_issue"], "schema_changed": ["create_issue"], "description_changed": ["list_issues"]}


def test_an_unreviewed_tool_is_one_a_trusted_server_can_run_that_no_review_read() -> None:
    held = tr.Reviewed.of(REVIEWED, off=["delete_issue"]).as_config()
    trusted = tr.Reviewed.of(REVIEWED, off=["delete_issue"], trust=tr.TRUST_ALL).as_config()
    assert tr.unreviewed_tool(trusted, "archive_issue")
    # Reviewed, or turned off (the seat refuses it): not an unreviewed tool that can run.
    assert not tr.unreviewed_tool(trusted, "list_issues") and not tr.unreviewed_tool(trusted, "delete_issue")
    # A server held to its review refuses the call in its seat; one that is not held has no review.
    assert not tr.unreviewed_tool(held, "archive_issue") and not tr.unreviewed_tool(None, "archive_issue")
    with pytest.raises(ValueError):
        tr.unreviewed_tool({"offered": "nonsense"}, "archive_issue")


def test_a_hold_that_takes_over_knows_the_last_listing_and_a_digest_names_the_review() -> None:
    """A review that changes on a running server: the new hold keeps holding a tool whose listed shape is not the
    reviewed one, a trusted one holds none, and the digest moves exactly when the review does."""
    from motet.core.mcp.tool_review import TRUST_ALL, Reviewed, ToolHold, review_digest

    def tool(name: str, **properties: object) -> dict:
        return {"name": name, "description": name, "inputSchema": {"type": "object", "properties": properties}}

    reviewed = [tool("search", q={"type": "string"}), tool("fetch", url={"type": "string"})]
    trusted = ToolHold.of(Reviewed.of(reviewed, trust=TRUST_ALL).as_config())
    assert trusted is not None
    # The running server changed ``search``'s parameters and added a tool.
    trusted.hold_listing({"tools": [tool("search", q={"type": "string"}, limit={"type": "integer"}),
                                    tool("fetch", url={"type": "string"}), tool("added")]}, whole=True)
    assert trusted.held == set() and trusted.call_refusal("added") is None

    strict = ToolHold.of(Reviewed.of(reviewed).as_config())
    assert strict is not None and strict.taking_over(trusted) is strict
    assert strict.held == {"search"} and "is held" in (strict.call_refusal("search") or "")
    assert strict.call_refusal("fetch") is None and "not offered" in (strict.call_refusal("added") or "")
    # Back under trust nothing is held; a hold with no earlier one knows no listing.
    again = ToolHold.of(Reviewed.of(reviewed, trust=TRUST_ALL).as_config())
    assert again is not None and again.taking_over(strict).held == set() and again.listed == strict.listed
    fresh = ToolHold.of(Reviewed.of(reviewed).as_config())
    assert fresh is not None and fresh.taking_over(None).held == set()

    plain, off, trust = (Reviewed.of(reviewed).as_config(), Reviewed.of(reviewed, off=["x"]).as_config(),
                         Reviewed.of(reviewed, trust=TRUST_ALL).as_config())
    assert len({review_digest(plain), review_digest(off), review_digest(trust), review_digest(None)}) == 4
    assert review_digest(None) == "" and review_digest(Reviewed.of(reviewed).as_config()) == review_digest(plain)


def test_a_view_is_held_to_the_review_it_is_read_under() -> None:
    from motet.core.mcp.tool_review import TRUST_ALL, Reviewed, view_under_review

    view = [{"name": "search"}, {"name": "added"}, {"name": "off_tool"}]
    strict = Reviewed.of([{"name": "search"}], off=["off_tool"]).as_config()
    trusted = Reviewed.of([{"name": "search"}], off=["off_tool"], trust=TRUST_ALL).as_config()
    assert [t["name"] for t in view_under_review(view, strict)] == ["search"]
    assert [t["name"] for t in view_under_review(view, trusted)] == ["search", "added"]
    assert view_under_review(view, None) == view
    with pytest.raises(ValueError):
        view_under_review(view, {"offered": "not a review"})
