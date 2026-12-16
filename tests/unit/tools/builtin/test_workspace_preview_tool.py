"""
Motet - The workspace preview tool: core.code_preview

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    ``core.code_preview`` on a ``MemoryRedis`` store with the seat's
    ``preview`` request patched. Covered: it registers with a described
    schema and the description standard, comes with the exec pins and the
    loop prompt names it; ``open`` writes an open record for the
    conversation's owner, hands the seat the dial token and the relay's
    address, and answers the preview's url; a refusal by the seat forgets
    the record and is the tool's error; a turn for someone else, a call
    with no conversation, a stack with no relay, and a call missing its
    fields are refused with the cause; ``list`` shows the conversation's
    previews; ``close`` ends the record and wakes no workspace; ``link``
    mints a one-time address for the turn's principal, only for an open
    preview of this conversation.

Dependencies:
    - motet.core.tools.builtin.workspace_previews (``run_preview``, the store and the owner patched)
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/tools/builtin/test_workspace_preview_tool.py -q
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.conversations import ownership
from motet.core.execution.workspace_exec import Workspace
from motet.core.execution.workspace_seat_client import WorkspacePreviewError
from motet.core.previews.store import PreviewStore, RelaySettings, split_token
from motet.core.tools.builtin import workspace_previews
from motet.core.tools.registry import ToolRegistry
from motet_sdk.tool_description import description_problems, undescribed_parameters
from tests.fixtures.memory_redis import MemoryRedis

RELAY = RelaySettings(base_url="https://preview.example", dial="tls://motet.example:6395")


def _ctx(conversation_id: Optional[str] = "conv-1", principal_id: str = "u1") -> Any:
    return SimpleNamespace(tenant_id="acme", project_id="p1", principal_id=principal_id,
                           conversation_id=conversation_id, command_id="cmd-7", metadata={})


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    """The store on MemoryRedis with the relay announced; every seat request recorded; u1 owns conv-1."""
    store = PreviewStore(MemoryRedis())
    store.announce_relay(RELAY)
    calls: List[Dict[str, Any]] = []
    state: Dict[str, Any] = {"answer": {"type": "result"}, "ctx": _ctx()}

    def _run(workspace: Workspace, header: Dict[str, Any]) -> Dict[str, Any]:
        calls.append({"workspace": workspace, "header": header})
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return state["answer"]

    monkeypatch.setattr(workspace_previews, "run_preview", _run)
    monkeypatch.setattr(workspace_previews, "_store", lambda: store)
    monkeypatch.setattr(workspace_previews, "get_motet_context_optional", lambda: state["ctx"])
    monkeypatch.setattr(ownership, "get_conversation_owner_sync", lambda project, tenant, conversation: "u1")
    return SimpleNamespace(store=store, calls=calls, state=state)


def _call(params: Dict[str, Any]) -> Dict[str, Any]:
    return workspace_previews.run_preview_tool(params)


def test_it_registers_described_and_comes_with_the_exec_tools() -> None:
    import importlib

    from motet.core.reasoning.react import loop_discovery

    registry = ToolRegistry()
    workspace_previews.register(registry)
    tool = registry.get("core.code_preview")
    assert tool is not None
    schema = tool.tool_schema.model_json_schema()
    assert description_problems(tool.description) == [] and undescribed_parameters(schema) == []
    assert "core.code_preview" in loop_discovery._EXEC_PIN_TOOLS
    prompt = Path(importlib.import_module("motet.core.reasoning.react.agentic_loop").__file__).read_text()
    assert "`core.code_preview`" in prompt  # its exec rule


def test_open_writes_the_record_hands_the_seat_its_dial_token_and_answers_the_url(env) -> None:
    out = _call({"action": "open", "process": "web", "port": 5173})
    assert out["status"] == "success", out
    preview_id = out["result"]["id"]
    assert out["result"]["url"] == f"https://p-{preview_id}.preview.example/"
    assert out["result"]["state"] == "open" and "Only the person who owns" in out["result"]["text"]
    [call] = env.calls
    assert call["workspace"].conversation_id == "conv-1" and call["workspace"].kind == "conversation"
    header = call["header"]
    assert header["action"] == "open" and header["id"] == preview_id and header["port"] == 5173
    assert header["dial"] == RELAY.dial and split_token(header["token"])[0] == "acme"
    record = env.store.get("acme", preview_id)
    assert record.owner_id == "u1" and record.project_id == "p1" and record.process == "web"
    assert env.store.verify_dial(header["token"], preview_id) is not None


def test_a_seat_refusal_forgets_the_record_and_is_the_tools_error(env) -> None:
    env.state["answer"] = WorkspacePreviewError("web does not listen on port 5174 (it listens on 5173)")
    out = _call({"action": "open", "process": "web", "port": 5174})
    assert out["status"] == "error" and "listens on 5173" in out["error"]
    assert env.store.for_conversation("acme", "conv-1") == []


@pytest.mark.parametrize("params,ctx,cause", [
    ({"action": "open", "process": "web", "port": 5173}, _ctx(principal_id="u2"), "runs for someone else"),
    ({"action": "open", "process": "web", "port": 5173}, _ctx(principal_id=""), "runs for no person"),
    ({"action": "open", "process": "web", "port": 5173}, _ctx(conversation_id=None), "has no conversation"),
    ({"action": "open", "port": 5173}, _ctx(), "pass process and port"),
    ({"action": "close"}, _ctx(), "pass preview_id"),
    ({"action": "close", "preview_id": "abcdefghijklmnop"}, _ctx(), "has no preview"),
    ({"action": "share"}, _ctx(), "action"),
])
def test_calls_it_cannot_do_are_refused_with_the_cause(env, params, ctx, cause) -> None:
    env.state["ctx"] = ctx
    out = _call(params)
    assert out["status"] == "error" and cause in out["error"], out
    assert env.calls == []


def test_a_stack_with_no_relay_opens_no_preview(env) -> None:
    env.store.redis.delete("platform:preview_relay")
    out = _call({"action": "open", "process": "web", "port": 5173})
    assert out["status"] == "error" and "no preview relay" in out["error"]


def test_list_shows_the_conversations_previews_and_close_ends_one_without_the_seat(env) -> None:
    opened = _call({"action": "open", "process": "web", "port": 5173})["result"]
    env.calls.clear()
    listed = _call({"action": "list"})["result"]["previews"]
    assert [(p["id"], p["state"], p["port"]) for p in listed] == [(opened["id"], "open", 5173)]
    closed = _call({"action": "close", "preview_id": opened["id"]})["result"]
    assert closed["state"] == "ended" and closed["ended_because"] == "it was closed"
    assert env.calls == []
    assert _call({"action": "list"})["result"]["previews"][0]["state"] == "ended"


def test_link_mints_a_one_time_address_for_the_turns_principal_for_this_conversations_preview(env) -> None:
    from urllib.parse import parse_qs, urlsplit

    opened = _call({"action": "open", "process": "web", "port": 5173})["result"]
    out = _call({"action": "link", "preview_id": opened["id"], "path": "/about"})
    assert out["status"] == "success", out
    url = urlsplit(out["result"]["url"])
    assert url.netloc == f"p-{opened['id']}.preview.example" and url.path == "/__motet/enter"
    query = parse_qs(url.query)
    assert query["next"] == ["/about"] and out["result"]["expires_in"] == 120
    grant = env.store.spend_ticket(query["t"][0])
    assert (grant.preview_id, grant.principal_id) == (opened["id"], "u1")
    assert "Never give this address to the person" in out["result"]["text"]
    other, _ = env.store.create(tenant_id="acme", project_id="p1", conversation_id="conv-2", owner_id="u1",
                                process="web", port=5173)
    assert "has no preview" in _call({"action": "link", "preview_id": other.id})["error"]
    env.state["ctx"] = _ctx(principal_id="u2")
    assert "someone else" in _call({"action": "link", "preview_id": opened["id"]})["error"]
    env.state["ctx"] = _ctx()
    _call({"action": "close", "preview_id": opened["id"]})
    assert "ended: it was closed" in _call({"action": "link", "preview_id": opened["id"]})["error"]
