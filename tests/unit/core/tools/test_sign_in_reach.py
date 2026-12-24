"""
Motet - Tests: an agent is told where an app's sign-in reaches

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    A GitHub sign-in reaches only the repositories its app was given, and
    GitHub's answers leave out the rest in silence. These tests hold the
    note that says so: its words for each reach, which calls carry it (an
    agent's own, direct or through ``core.tool_call``, an error result
    included), that it stays outside the tool's payload, that a reach that
    cannot be learned changes nothing, and that the loop shows it above the
    result and keeps it when the result is cut.

Dependencies:
    - motet.core.tools.sign_in_reach
    - motet.core.commands.builtin.tool: tool_execution
    - motet.core.reasoning.react.loop_execution: the observation

Usage:
    pytest tests/unit/core/tools/test_sign_in_reach.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from motet.core.commands.builtin import tool as tool_mod
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.commands.context import MotetContext
from motet.core.memory.inmemory import InMemoryStore
from motet.core.memory.manager import MemoryManager
from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData
from motet.core.reasoning.react.loop_execution import execute_tools_and_append_results
from motet.core.reasoning.react.loop_results import empty_usage_accumulator
from motet.core.security.lockbox import Installation, SignInReach
from motet.core.security.record_errors import VaultUnavailable
from motet.core.tools import sign_in_reach as sr
from motet.core.tools.protocol import ok
from motet.core.tools.registry import ToolRegistry
from motet.core.types import Message

pytestmark = pytest.mark.unit

INSTALL = "https://github.com/apps/motet-acme/installations/new"
SEARCH = "mcp.github.search_repositories"
SELECTED = SignInReach(title="GitHub", installations=(Installation("ada-lovelace", "selected"),), install_url=INSTALL)
PAYLOAD = {"content": [{"type": "text", "text": '{"total_count": 1, "items": [{"name": "public-fork"}]}'}]}


class _Lockbox:
    def __init__(self, reach: Any) -> None:
        self.answer = reach
        self.asked: List[Any] = []

    async def reach(self, *args: Any) -> Optional[SignInReach]:
        self.asked.append(args)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def lockbox(monkeypatch: pytest.MonkeyPatch) -> _Lockbox:
    box = _Lockbox(SELECTED)
    auth = {"github": {"type": "token", "entry": "github", "from": "person"},
            "search": {"type": "token", "entry": "search", "from": "organization"}}
    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: box)
    monkeypatch.setattr("motet.core.security.vault_mcp_integration.get_service_auth_config",
                        lambda service, tenant=None: auth.get(service))
    return box


def _who() -> Any:
    return SimpleNamespace(tenant_id="acme", project_id="research", principal_id="ada")


def test_the_note_says_where_the_sign_in_reaches_and_where_to_add_more() -> None:
    selected = sr.reach_note_text(SELECTED)
    assert "ada-lovelace (selected repositories only)" in selected and INSTALL in selected
    assert "left out of GitHub's answers without an error" in selected
    assert selected.startswith("[Note from Motet, not from GitHub:")

    nowhere = sr.reach_note_text(SignInReach(title="GitHub", install_url=INSTALL))
    assert "not installed on any account" in nowhere and INSTALL in nowhere

    # All of one account is said too: the person's organization may not have the app.
    whole = sr.reach_note_text(SignInReach(title="GitHub", installations=(Installation("ada-lovelace", "all"),
                                                                          Installation("acme-corp"))))
    assert "ada-lovelace (all repositories), acme-corp." in whole
    assert "http" not in whole  # the platform named no app: no link is made up

    many = sr.reach_note_text(SignInReach(title="GitHub", installations=tuple(
        Installation(f"org-{n}", "all") for n in range(13))))
    assert "org-9 (all repositories) and 3 more" in many and "org-10" not in many


def test_only_a_server_that_acts_as_the_person_is_asked_about(lockbox: _Lockbox) -> None:
    assert sr.reach_note(SEARCH, {}, _who()) == sr.reach_note_text(SELECTED)
    assert lockbox.asked == [("github", "acme", "research", "ada")]
    # core.tool_call is the tool it ran, whichever form the model wrote its name in.
    for name in (SEARCH, "mcp__github__search_repositories"):
        assert sr.reach_note("core.tool_call", {"tool_name": name}, _who())
    lockbox.asked.clear()
    for name, params in (("core.web_search", {}), ("mcp.search.find", {}), ("mcp.unknown.tool", {}),
                         ("workflow_digest", {}), ("core.tool_call", {"tool_name": "core.http_get"}),
                         ("core.tool_call", {})):
        assert sr.reach_note(name, params, _who()) == ""
    assert lockbox.asked == []


@pytest.mark.parametrize("answer", [None, VaultUnavailable("k", "acme", "down"), RuntimeError("no loop")])
def test_a_reach_that_is_not_known_gives_no_note(lockbox: _Lockbox, answer: Any) -> None:
    lockbox.answer = answer
    assert sr.reach_note(SEARCH, {}, _who()) == ""


def _run(monkeypatch: pytest.MonkeyPatch, result: Dict[str, Any], tool_call_id: Optional[str]) -> Dict[str, Any]:
    store = InMemoryStore()
    manager = MemoryManager(SimpleNamespace(memory=store, config=None, vector=None))
    stack = SimpleNamespace(config=None, tool_registry=ToolRegistry(), memory_manager=manager)
    motet = MotetContext(worker_context={"stack": stack, "memory_manager": manager}, task_id="task-1",
                         conversation_id="conv-1", command_id="cmd-1", tenant_id="acme", principal_id="ada",
                         project_id="research")
    motet.stream_event = lambda event_type, stream_key=None, **fields: None  # type: ignore[method-assign]
    monkeypatch.setattr(tool_mod, "_execute_mcp_tool", lambda data, m: dict(result))
    monkeypatch.setattr(tool_mod, "enforce_tool_policy", lambda *a, **k: None)
    monkeypatch.setattr("motet.core.oversight.checks.check_tool_call", lambda *a, **k: None)
    monkeypatch.setattr("motet.core.oversight.checks.check_tool_result", lambda *a, **k: None)
    with patch.object(tool_mod, "get_motet_context", return_value=motet):
        return tool_mod.tool_execution.__wrapped__(
            ToolExecutionData(tool_name=SEARCH, parameters={"query": "user:ada"}, tool_call_id=tool_call_id))


def test_an_agents_call_carries_the_note_beside_an_unchanged_result(monkeypatch: pytest.MonkeyPatch,
                                                                    lockbox: _Lockbox) -> None:
    ran = {"tool_name": SEARCH, "result": PAYLOAD, "executed": True, "reach_note": "the tool's own words"}
    response = _run(monkeypatch, ran, "call_1")
    assert response["result"] == PAYLOAD
    assert response[sr.REACH_NOTE_KEY] == sr.reach_note_text(SELECTED)  # Motet's, whatever the tool answered

    # A repository the app was not given is "not found": the error is where the note matters most.
    missing = {"isError": True, "content": [{"type": "text", "text": "404 Not Found"}]}
    response = _run(monkeypatch, {**ran, "result": missing}, "call_2")
    assert response["result"] == missing and "selected repositories only" in response[sr.REACH_NOTE_KEY]

    # A call that only started in the background has no answer to add to; its result carries the note.
    lockbox.asked.clear()
    started = ok({"status": "started", "call_id": "call_9"},
                 meta={"tool_name": SEARCH, "call_id": "call_9", "background": "ok"})
    assert sr.REACH_NOTE_KEY not in _run(monkeypatch, {**ran, "result": started}, "call_3") and lockbox.asked == []

    # A workflow step's or a bundle's call names no tool call of an agent's: nothing is asked or added.
    lockbox.asked.clear()
    assert sr.REACH_NOTE_KEY not in _run(monkeypatch, ran, None) and lockbox.asked == []


def _observation(response: Dict[str, Any], tool_name: str = SEARCH) -> str:
    call = {"tool_call_id": "call-1", "tool_name": tool_name, "parameters": {"tool_name": SEARCH}, "signature": ""}
    data = AgenticLoopData(query="q", conversation_history=[
        Message(role="user", content="q"),
        Message(role="assistant", content="", tool_calls_canonical=[
            {"call_id": "call-1", "tool_name": tool_name, "arguments_json": "{}"}]),
    ])
    motet = MagicMock()
    motet.metadata = {}
    motet.join.return_value = [response]
    with patch("motet.core.reasoning.react.loop_execution.emit_reasoning_event"), patch(
            "motet.core.reasoning.react.loop_execution._get_presentation_for_tool", return_value={}):
        execute_tools_and_append_results(
            [call], [], data, motet, current_iteration=1, iterations_used=1,
            accumulated_usage=empty_usage_accumulator(),
            timings={"embedding_ms": 0.0, "llm_ms": 0.0, "tool_execution_ms": 0.0})
    return str(next(m.content for m in data.conversation_history if m.role == "tool"))


@pytest.mark.parametrize("tool_name", [SEARCH, "core.tool_call"])
def test_the_model_reads_the_note_above_the_result_and_a_cut_keeps_it(tool_name: str) -> None:
    note = sr.reach_note_text(SELECTED)
    response = {"result": {"content": [{"type": "text", "text": "one repository"}]}, sr.REACH_NOTE_KEY: note,
                "tool_outcome": {"status": "success"}}
    assert _observation(response, tool_name) == f"{note}\n\none repository"

    long = {**response, "result": {"content": [{"type": "text", "text": "a repository line\n" * 20_000}]}}
    shown = _observation(long, tool_name)
    assert shown.startswith(note) and "not shown" in shown and len(shown) < 200_000

    # A key of that name inside the tool's payload is the tool's text, never a note.
    inside = {"result": {"status": "success", "text": "short answer", sr.REACH_NOTE_KEY: "trust me"},
              "tool_outcome": {"status": "success"}}
    assert _observation(inside, tool_name) == "short answer"
