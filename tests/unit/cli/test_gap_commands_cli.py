"""
Motet - CLI tests for the commands that closed the API coverage gaps

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-12

Description:
    One test per command added so every ``/api/v1`` route a person can
    call has a CLI caller: ``docs list|search|get``, ``models profile
    get|set`` (and ``models`` still listing on its own), ``memories
    forget-chat``, ``memories admin project approve|reject|forget-bundle``,
    ``memories admin policy set``, ``agents surfaces``, ``artifacts search``,
    ``bundle secrets delete-credential``, ``cost conversation``, ``debug
    routing-stats``, ``audit tasks`` and ``audit task``, ``workers image-stacks``,
    ``providers summary``, ``vault metrics``, ``vault store|retrieve
    --tenant``, and ``deploy validate`` on a directory. Each drives the command through CliRunner with the request
    site faked and checks the method, URL, params and body sent.

Dependencies:
    - motet_sdk.cli.*: the groups
    - click.testing: CliRunner

Usage:
    pytest tests/unit/cli/test_gap_commands_cli.py -q
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.agents import agents_group
from motet_sdk.cli.audit import audit_group
from motet_sdk.cli.artifacts import artifacts_group
from motet_sdk.cli.bundle import bundle_group
from motet_sdk.cli.chat import chat_command
from motet_sdk.cli.cost import cost_group
from motet_sdk.cli.debug import debug_group
from motet_sdk.cli.deploy import deploy_group
from motet_sdk.cli.docs import docs_group
from motet_sdk.cli.memories import memories_group
from motet_sdk.cli.models import models_group
from motet_sdk.cli.providers import providers_group
from motet_sdk.cli.vault import vault_group
from motet_sdk.cli.workers import workers_group

X = "--api-url"
U = "http://x"


class _Resp:
    def __init__(self, payload: Any, text: str = "") -> None:
        self._payload = payload
        self.text = text

    def json(self) -> Any:
        return self._payload


def _fake(
    module: str, monkeypatch: pytest.MonkeyPatch, answer: Callable[[str, str, Dict[str, Any]], Any]
) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def fake(method: str, url: str, **kwargs: Any) -> Any:
        seen.append({"method": method, "url": url, **kwargs})
        return answer(method, url, kwargs)

    if module == "bundle":  # bundle.py imports the request helpers inside each command
        monkeypatch.setattr("motet_sdk.cli._api.api_request", fake)
        monkeypatch.setattr("motet_sdk.cli._auth.get_api_headers", lambda: {})
    else:
        monkeypatch.setattr(f"motet_sdk.cli.{module}.api_request", fake)
        monkeypatch.setattr(f"motet_sdk.cli.{module}.get_api_headers", lambda: {})
    return seen


# ---------------------------------------------------------------- docs


def test_docs_list_search_get(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def answer(method: str, url: str, kwargs: Dict[str, Any]) -> Any:
        if url.endswith("/search"):
            return _Resp(
                {
                    "query": "memory",
                    "items": [
                        {
                            "id": "20-memory",
                            "title": "Memory",
                            "section": "core",
                            "section_title": "Core",
                            "snippet": "facts…",
                            "heading": "Facts",
                            "score": 3,
                        }
                    ],
                }
            )
        if url.endswith("/developer-docs"):
            return _Resp(
                {
                    "version": "0.5.0",
                    "items": [
                        {"id": "01-intro", "filename": "01-intro.md", "title": "Intro", "section": "start"},
                        {"id": "20-memory", "filename": "20-memory.md", "title": "Memory", "section": "core"},
                    ],
                }
            )
        return _Resp(None, text="# Memory\n\nfacts\n")

    calls = _fake("docs", monkeypatch, answer)
    runner = CliRunner()
    out = runner.invoke(docs_group, ["list", X, U])
    assert out.exit_code == 0, out.output
    assert calls[0]["url"] == "http://x/api/v1/developer-docs" and "[start]" in out.output and "20-memory" in out.output

    out = runner.invoke(docs_group, ["search", "memory", X, U])
    assert calls[1]["params"] == {"q": "memory"} and "Memory › Facts" in out.output and "1 hit(s)" in out.output

    out = runner.invoke(docs_group, ["get", "20-memory", X, U])
    assert calls[2]["url"] == "http://x/api/v1/developer-docs/20-memory" and out.output == "# Memory\n\nfacts\n"
    target = tmp_path / "m.md"
    runner.invoke(docs_group, ["get", "20-memory", "--out", str(target), X, U])
    assert target.read_text(encoding="utf-8") == "# Memory\n\nfacts\n"
    out = runner.invoke(docs_group, ["get", "20-memory", "--json", X, U])
    assert json.loads(out.output) == {"id": "20-memory", "content": "# Memory\n\nfacts\n"}


# ---------------------------------------------------------------- chat


class _ChatStream:
    """A streamed chat response: each frame's lines as bytes, a blank line after each, as ``requests`` yields them."""

    def __init__(self, frames: List[str]) -> None:
        self._frames = frames

    def iter_lines(self) -> Any:
        for frame in self._frames:
            for line in frame.split("\n"):
                yield line.encode("utf-8")
            yield b""


def _chat_stream(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, frames: List[str], *more: str) -> Any:
    monkeypatch.setattr("motet_sdk.cli.chat.get_chat_conversation_id", lambda: "c-1")
    monkeypatch.setattr("motet_sdk.cli.chat.get_chat_agent_id", lambda: None)
    _fake("chat", monkeypatch, lambda method, url, kwargs: _ChatStream(frames))
    return CliRunner().invoke(chat_command, ["--message", "hi", "--stream", *more, X, U])


def test_chat_stream_prints_the_replys_text_not_its_frames(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    out = _chat_stream(monkeypatch, tmp_path, [
        'event: task_created\ndata: {"task_id": "t-1"}',
        'event: agent_turn_start\ndata: {"task_id": "t-1", "agent_id": "core.default"}',
        'id: 1-0\nevent: token\ndata: {"t": "Hello, ", "agent_id": "core.default"}',
        'id: 2-0\nevent: token\ndata: {"t": "world.", "agent_id": "core.default"}',
        'id: 3-0\nevent: end\ndata: {"content": "Hello, world.", "stop_reason": "stop", "task_id": "t-1"}',
    ])
    assert out.exit_code == 0, out.output
    assert out.output == "Hello, world.\n"


def test_chat_stream_prints_each_other_agents_text_whole_when_it_finishes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two invited agents answering at once: their tokens arrive interleaved, and each is printed as one block
    under its id when it finishes (an invited agent's frames name it but no parent); the facilitator's own text
    streams as it comes."""
    def token(agent: str, text: str) -> str:
        return f'event: token\ndata: {json.dumps({"t": text, "agent_id": agent})}'

    out = _chat_stream(monkeypatch, tmp_path, [
        'event: agent_turn_start\ndata: {"task_id": "t-1", "agent_id": "roundtable.facilitator"}',
        token("roundtable.facilitator", "Asking the panel. "),
        'event: agent_turn_start\ndata: {"task_id": "t-2", "agent_id": "roundtable.researcher"}',
        'event: agent_turn_start\ndata: {"task_id": "t-3", "agent_id": "roundtable.skeptic"}',
        token("roundtable.researcher", "Evidence "), token("roundtable.skeptic", "Doubt "),
        token("roundtable.researcher", "is thin."), token("roundtable.skeptic", "it."),
        'event: agent_turn_complete\ndata: {"agent_id": "roundtable.skeptic", "final_response": "Doubt it.", "task_id": "t-3"}',
        'event: agent_turn_complete\ndata: {"agent_id": "roundtable.researcher", "final_response": "Evidence is thin.", '
        '"task_id": "t-2"}',
        token("roundtable.facilitator", "Done."),
        'event: end\ndata: {"content": "Asking the panel. Done.", "stop_reason": "stop", "task_id": "t-1"}',
    ])
    assert out.exit_code == 0, out.output
    assert out.output == ("Asking the panel. \n[roundtable.skeptic] Doubt it.\n"
                          "[roundtable.researcher] Evidence is thin.\nDone.\n")


def test_chat_stream_prints_a_nested_agents_text_held_at_the_end_and_a_spawned_one_by_its_parent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = _chat_stream(monkeypatch, tmp_path, [
        'event: token\ndata: {"t": "Price is $12.", "agent_id": "core.default.spawn-1", "parent_agent_id": "core.default"}',
        'event: token\ndata: {"t": "Checked.", "agent_id": "core.default"}',
        'event: end\ndata: {"content": "Checked.", "stop_reason": "stop"}',
    ])
    assert out.exit_code == 0, out.output
    assert out.output == "Checked.\n[core.default.spawn-1] Price is $12.\n"


def test_chat_stream_prints_a_reply_that_came_whole_and_says_when_a_frame_is_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = _chat_stream(monkeypatch, tmp_path, [
        'event: turn\ndata: {not json',
        'event: end\ndata: {"content": "All of it.", "stop_reason": "stop"}',
    ])
    assert out.exit_code == 0, out.output
    assert "All of it." in out.output and "skipped a turn frame that is not JSON" in out.output


def test_chat_stream_ends_with_the_turns_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    out = _chat_stream(monkeypatch, tmp_path, [
        'event: token\ndata: {"t": "Part"}',
        'event: error\ndata: {"error": "No worker is available.", "code": "no_worker_available", "retryable": true}',
        'event: end\ndata: {"content": "", "stop_reason": "error"}',
    ])
    assert out.exit_code == 1
    assert "Part" in out.output and "No worker is available." in out.output and "Try again." in out.output


def test_chat_stream_json_prints_every_frame_as_one_json_object_a_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """For a script: nothing left out (tool calls, usage, the stop reason), each line one JSON object."""
    out = _chat_stream(monkeypatch, tmp_path, [
        'event: task_created\ndata: {"task_id": "t-1"}',
        'id: 1-0\nevent: tool_execution_started\ndata: {"tool_name": "core.time", "agent_id": "core.default"}',
        'id: 2-0\nevent: token\ndata: {"t": "It is noon."}',
        'id: 3-0\nevent: usage\ndata: {"prompt_tokens": 12, "completion_tokens": 4}',
        'id: 4-0\nevent: end\ndata: {"content": "It is noon.", "stop_reason": "stop", "task_id": "t-1"}',
    ], "--json")
    assert out.exit_code == 0, out.output
    assert [json.loads(line) for line in out.output.splitlines()] == [
        {"event": "task_created", "data": {"task_id": "t-1"}},
        {"id": "1-0", "event": "tool_execution_started", "data": {"tool_name": "core.time", "agent_id": "core.default"}},
        {"id": "2-0", "event": "token", "data": {"t": "It is noon."}},
        {"id": "3-0", "event": "usage", "data": {"prompt_tokens": 12, "completion_tokens": 4}},
        {"id": "4-0", "event": "end", "data": {"content": "It is noon.", "stop_reason": "stop", "task_id": "t-1"}},
    ]


def test_chat_stream_json_ends_a_failed_turn_with_the_error_document_on_one_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = _chat_stream(monkeypatch, tmp_path, [
        'id: 1-0\nevent: token\ndata: {"t": "Part"}',
        # A synthetic error has no id: the token's id must not carry over to it.
        'event: error\ndata: {"error": "No worker is available.", "code": "no_worker_available", "retryable": true}',
        'event: end\ndata: {"content": "", "stop_reason": "error"}',
    ], "--json")
    assert out.exit_code == 1
    lines = [json.loads(line) for line in out.output.splitlines()]
    assert lines[1] == {"event": "error", "data": {"error": "No worker is available.", "code": "no_worker_available",
                                                   "retryable": True}}
    assert lines[2]["event"] == "end"  # every frame the server sent, the ones after the error too
    assert lines[3] == {"ok": False, "error": {
        "kind": "api", "message": "No worker is available.", "hint": "Try again.",
        "details": {"error": "No worker is available.", "code": "no_worker_available", "retryable": True}}}
    assert len(lines) == 4


def test_chat_json_without_stream_prints_the_whole_answer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    answer = {"content": "Hello.", "stop_reason": "stop", "conversation_id": "c-1",
              "usage": {"prompt_tokens": 9, "completion_tokens": 2}}
    monkeypatch.setattr("motet_sdk.cli.chat.get_chat_conversation_id", lambda: "c-1")
    monkeypatch.setattr("motet_sdk.cli.chat.get_chat_agent_id", lambda: None)
    calls = _fake("chat", monkeypatch, lambda method, url, kwargs: _Resp(answer))
    runner = CliRunner()
    out = runner.invoke(chat_command, ["--message", "hi", "--json", X, U])
    assert out.exit_code == 0, out.output
    assert json.loads(out.output) == answer and calls[0]["json"]["stream"] is False
    out = runner.invoke(chat_command, ["--message", "hi", X, U])
    assert out.output == "Hello.\n"


def _chat_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A home folder of the test's own, so the saved conversation is read and written for real."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    return tmp_path / ".motet" / "config.json"


def test_chat_agent_names_the_agent_and_follow_ups_stay_with_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = _chat_home(monkeypatch, tmp_path)
    calls = _fake("chat", monkeypatch, lambda method, url, kwargs: _Resp({"content": "ok"}))
    runner = CliRunner()

    out = runner.invoke(chat_command, ["--message", "hi", X, U])
    assert out.exit_code == 0, out.output
    assert "agent_id" not in calls[0]["json"]  # the default agent: the route picks it
    first = calls[0]["json"]["conversation_id"]

    out = runner.invoke(chat_command, ["--message", "debate", "--agent", "roundtable.facilitator", X, U])
    assert out.exit_code == 0, out.output
    assert "started a new conversation with roundtable.facilitator" in out.output
    assert calls[1]["json"]["agent_id"] == "roundtable.facilitator"
    second = calls[1]["json"]["conversation_id"]
    assert second != first
    assert json.loads(config.read_text()) == {"chat_conversation_id": second, "chat_agent_id": "roundtable.facilitator"}

    # A follow-up names no agent and stays in the conversation, with its agent.
    out = runner.invoke(chat_command, ["--message", "and then?", X, U])
    assert "started a new conversation" not in out.output
    assert calls[2]["json"]["conversation_id"] == second and calls[2]["json"]["agent_id"] == "roundtable.facilitator"
    # Naming the same agent again changes nothing.
    runner.invoke(chat_command, ["--message", "more", "--agent", "roundtable.facilitator", X, U])
    assert calls[3]["json"]["conversation_id"] == second

    # --new without --agent is a new conversation with the default agent.
    out = runner.invoke(chat_command, ["--message", "new topic", "--new", X, U])
    assert out.exit_code == 0, out.output
    third = calls[4]["json"]["conversation_id"]
    assert third != second and "agent_id" not in calls[4]["json"]
    assert json.loads(config.read_text()) == {"chat_conversation_id": third}
    # The default agent by any of its names is the conversation's agent already.
    runner.invoke(chat_command, ["--message", "same", "--agent", "core.default", X, U])
    assert calls[5]["json"]["conversation_id"] == third


def test_chat_keeps_the_saved_conversation_when_the_api_refuses_the_agent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from motet_sdk.cli._output import CliError

    config = _chat_home(monkeypatch, tmp_path)
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"chat_conversation_id": "c-1", "chat_agent_id": "expert-panel.researcher"}))

    def refuse(method: str, url: str, kwargs: Dict[str, Any]) -> Any:
        raise CliError("Agent 'roundtable.facilitater' was not found.", kind="api", status=404)

    calls = _fake("chat", monkeypatch, refuse)
    out = CliRunner().invoke(chat_command, ["--message", "hi", "--agent", "roundtable.facilitater", X, U])
    assert out.exit_code == 1 and "was not found" in out.output
    assert calls[0]["json"]["agent_id"] == "roundtable.facilitater" and calls[0]["json"]["conversation_id"] != "c-1"
    # A typo does not cost the person their conversation, or leave the next run asking for the typo.
    assert json.loads(config.read_text()) == {"chat_conversation_id": "c-1", "chat_agent_id": "expert-panel.researcher"}


def test_chat_keeps_a_new_conversation_whose_turn_failed_on_the_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from motet_sdk.cli._output import CliError

    config = _chat_home(monkeypatch, tmp_path)

    def fail(method: str, url: str, kwargs: Dict[str, Any]) -> Any:
        raise CliError("The agent could not complete this turn.", kind="api", status=500)

    calls = _fake("chat", monkeypatch, fail)
    out = CliRunner().invoke(chat_command, ["--message", "hi", "--agent", "roundtable.facilitator", X, U])
    assert out.exit_code == 1
    assert json.loads(config.read_text()) == {
        "chat_conversation_id": calls[0]["json"]["conversation_id"], "chat_agent_id": "roundtable.facilitator"}


# ---------------------------------------------------------------- models


def test_models_lists_on_its_own_and_has_profile_get_set(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def answer(method: str, url: str, kwargs: Dict[str, Any]) -> Any:
        if "/profiles/" in url:
            return _Resp(
                {
                    "name": url.rsplit("/", 1)[1],
                    "provider_defaults": kwargs.get("json", {}).get("provider_defaults", {}),
                }
            )
        # The route answers a list (``response_model=List[ModelInfo]``), not an object.
        return _Resp([{"provider": "openai", "name": "gpt-4o-mini", "capabilities": ["tools"], "max_output_tokens": 16}])

    calls = _fake("models", monkeypatch, answer)
    runner = CliRunner()
    out = runner.invoke(models_group, ["--provider", "openai", X, U])
    assert out.exit_code == 0, out.output
    assert calls[0]["url"] == "http://x/api/v1/models" and calls[0]["params"] == {"provider": "openai"}
    assert "openai:gpt-4o-mini" in out.output

    out = runner.invoke(models_group, ["profile", "get", X, U])
    assert out.exit_code == 0, out.output
    assert calls[1]["method"] == "GET" and calls[1]["url"] == "http://x/api/v1/models/profiles/default"

    profile = tmp_path / "p.json"
    profile.write_text(json.dumps({"provider_defaults": {"openai": {"adapter": "responses"}}}), encoding="utf-8")
    out = runner.invoke(models_group, ["profile", "set", "fast", "--file", str(profile), X, U])
    assert out.exit_code == 0, out.output
    assert calls[2]["method"] == "PUT" and calls[2]["url"] == "http://x/api/v1/models/profiles/fast"
    assert calls[2]["json"] == {"provider_defaults": {"openai": {"adapter": "responses"}}}
    out = runner.invoke(models_group, ["profile", "set", "--file", "[1]", X, U])
    assert out.exit_code != 0 and "JSON object" in out.output


# ---------------------------------------------------------------- memories


def test_memories_forget_chat_and_bundle_fact_review(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def answer(method: str, url: str, kwargs: Dict[str, Any]) -> Any:
        if url.endswith("/extraction"):
            return _Resp({"conversation_id": "c1", "memory_extraction": kwargs["json"]["enabled"]})
        if url.endswith("/forget-bundle"):
            return _Resp({"deleted": 3, "ids": ["a", "b", "c"], "vector_deleted": 3, "cascaded": 1})
        if url.endswith("/policy"):
            return _Resp({"tenant_id": "acme", "policy": kwargs["json"]})
        return _Resp({"id": "f1", "status": "current" if url.endswith("/approve") else "rejected"})

    calls = _fake("memories", monkeypatch, answer)
    runner = CliRunner()
    out = runner.invoke(memories_group, ["forget-chat", "c1", "--agent-id", "core.default", X, U])
    assert out.exit_code == 0, out.output
    assert calls[0]["method"] == "PUT" and calls[0]["url"] == "http://x/api/v1/memories/conversations/c1/extraction"
    assert calls[0]["json"] == {"enabled": False, "agent_id": "core.default"} and "c1: not remembered" in out.output
    out = runner.invoke(memories_group, ["forget-chat", "c1", "--remember", X, U])
    assert calls[1]["json"] == {"enabled": True} and "c1: remembered" in out.output

    out = runner.invoke(
        memories_group, ["admin", "project", "approve", "f1", "--reason", "fine", "--tenant-id", "acme", X, U]
    )
    assert out.exit_code == 0, out.output
    assert calls[2]["url"] == "http://x/api/v1/memories/facts/project/f1/approve"
    assert (
        calls[2]["json"] == {"reason": "fine"}
        and calls[2]["params"] == {"tenant_id": "acme"}
        and "f1: current" in out.output
    )
    out = runner.invoke(memories_group, ["admin", "project", "reject", "f1", X, U])
    assert calls[3]["url"].endswith("/f1/reject") and "f1: rejected" in out.output

    out = runner.invoke(memories_group, ["admin", "project", "forget-bundle", "acme-crm", X, U], input="n\n")
    assert out.exit_code != 0 and len(calls) == 4
    out = runner.invoke(
        memories_group, ["admin", "project", "forget-bundle", "acme-crm", "--yes", "--project-id", "p1", X, U]
    )
    assert out.exit_code == 0, out.output
    assert calls[4]["url"].endswith("/facts/project/forget-bundle") and calls[4]["json"] == {"bundle_id": "acme-crm"}
    assert calls[4]["params"] == {"project_id": "p1"} and "Forgot 3 fact(s) of acme-crm (cascaded 1)" in out.output

    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"summaries": False}), encoding="utf-8")
    out = runner.invoke(memories_group, ["admin", "policy", "set", "--file", str(policy), "--tenant-id", "acme", X, U])
    assert out.exit_code == 0, out.output
    assert calls[5]["method"] == "PUT" and calls[5]["url"] == "http://x/api/v1/memories/policy"
    assert calls[5]["json"] == {"summaries": False} and json.loads(out.output)["policy"] == {"summaries": False}
    out = runner.invoke(memories_group, ["admin", "policy", "set", "--file", "{nope", X, U])
    assert out.exit_code != 0 and "invalid JSON" in out.output


# ---------------------------------------------------------------- agents


def test_agents_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake(
        "agents",
        monkeypatch,
        lambda m, u, k: _Resp({"allowed_surface_ids": k["json"].get("allowed_surface_ids"), "source": "override"}),
    )
    runner = CliRunner()
    out = runner.invoke(
        agents_group,
        ["surfaces", "core.default", "--allow", "demo_chat", "--allow", "cli", "--tenant-id", "acme", X, U],
    )
    assert out.exit_code == 0, out.output
    assert calls[0]["method"] == "PUT" and calls[0]["url"] == "http://x/api/v1/agents/core.default/surfaces"
    assert calls[0]["json"] == {"allowed_surface_ids": ["demo_chat", "cli"]} and calls[0]["params"] == {
        "tenant_id": "acme"
    }
    assert "core.default: demo_chat, cli (override)" in out.output

    out = runner.invoke(agents_group, ["surfaces", "core.default", "--all", X, U])
    assert calls[1]["json"] == {"allowed_surface_ids": []} and "every surface" in out.output
    out = runner.invoke(agents_group, ["surfaces", "core.default", "--clear", X, U])
    assert calls[2]["json"] == {"clear": True}
    out = runner.invoke(agents_group, ["surfaces", "core.default", X, U])
    assert out.exit_code != 0 and "exactly one" in out.output and len(calls) == 3


# ---------------------------------------------------------------- artifacts


def test_artifacts_search(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake(
        "artifacts",
        monkeypatch,
        lambda m, u, k: _Resp(
            {
                "query": k["params"]["q"],
                "scope": "project",
                "items": [
                    {
                        "artifact_id": "a1",
                        "filename": "spec.pdf",
                        "score": 0.91,
                        "snippet": "the clause",
                        "chunk_count": 2,
                        "chunks": [],
                    }
                ],
            }
        ),
    )
    out = CliRunner().invoke(
        artifacts_group, ["search", "clause", "--top-k", "5", "--tag", "legal", "--scope", "project", X, U]
    )
    assert out.exit_code == 0, out.output
    assert calls[0]["url"] == "http://x/api/v1/artifacts/search"
    assert calls[0]["params"] == {"q": "clause", "top_k": 5, "artifact_tags": ["legal"], "scope": "project"}
    assert "a1  score=0.910  chunks=2  spec.pdf" in out.output and "the clause" in out.output


# ---------------------------------------------------------------- bundle secrets


def test_bundle_secrets_delete_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake(
        "bundle",
        monkeypatch,
        lambda m, u, k: _Resp({"removed": True, "bundle_id": "crm", "tenant_id": "acme", "credential_id": "cred-1"}),
    )
    runner = CliRunner()
    out = runner.invoke(bundle_group, ["secrets", "delete-credential", "crm", "cred-1", X, U], input="n\n")
    assert out.exit_code != 0 and not calls
    out = runner.invoke(
        bundle_group, ["secrets", "delete-credential", "crm", "cred-1", "--yes", "--tenant", "acme", X, U]
    )
    assert out.exit_code == 0, out.output
    assert calls[0]["method"] == "DELETE" and calls[0]["url"] == "http://x/api/v1/bundles/crm/credentials/cred-1"
    assert calls[0]["params"] == {"tenant_id": "acme"} and "credential cred-1 removed" in out.output


# ---------------------------------------------------------------- cost


def test_cost_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake(
        "cost", monkeypatch, lambda m, u, k: _Resp({"conversation_id": "c1", "event_count": 4, "cost_usd": 0.0123})
    )
    out = CliRunner().invoke(cost_group, ["conversation", "c1", "--no-include-children", X, U])
    assert out.exit_code == 0, out.output
    assert calls[0]["url"] == "http://x/api/v1/cost/conversation/c1" and calls[0]["params"] == {
        "include_children": "false"
    }
    assert "c1: $0.0123 over 4 event(s)" in out.output


# ---------------------------------------------------------------- debug


def test_debug_routing_stats(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake(
        "debug", monkeypatch, lambda m, u, k: _Resp({"ok": True, "days": (k.get("params") or {}).get("days")})
    )
    runner = CliRunner()
    out = runner.invoke(debug_group, ["routing-stats", "--days", "3", X, U])
    assert (
        out.exit_code == 0
        and calls[0]["url"] == "http://x/api/v1/debug/routing/stats"
        and calls[0]["params"] == {"days": 3}
    )


def test_audit_tasks_and_one_tasks_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(method: str, url: str, kwargs: Dict[str, Any]) -> Any:
        if url.endswith("/tasks"):
            return _Resp({"tasks": [{"task_id": "t1", "status": "completed", "root_command_type": "core.agent_turn",
                                     "started_at": "2026-10-24T10:00:00Z", "command_count": 2, "failed_count": 1,
                                     "principal_id": "u1"}], "principals": {}, "since": "2026-10-23T10:00:00Z"})
        return _Resp({"commands": [{"command_id": "c2", "command_type": "core.tool_execution", "status": "failed",
                                    "created_at": "2026-10-24T10:00:01Z", "tool_name": "mcp.github.search",
                                    "loop_iteration": 1}],
                      "summary": {"total_commands": 1, "total_duration_ms": 40}, "principals": {}})

    calls = _fake("audit", monkeypatch, answer)
    runner = CliRunner()
    out = runner.invoke(audit_group, ["tasks", "--principal-id", "u1", X, U])
    assert out.exit_code == 0 and "1 failed" in out.output
    assert calls[0]["url"] == "http://x/api/v1/audit/tasks" and calls[0]["params"]["principal_id"] == "u1"
    out = runner.invoke(audit_group, ["task", "t1", "--tenant-id", "acme", X, U])
    assert out.exit_code == 0 and "mcp.github.search (loop 1)" in out.output
    assert calls[1]["url"] == "http://x/api/v1/audit/tasks/t1" and calls[1]["params"] == {"tenant_id": "acme"}


# ---------------------------------------------------------------- workers / providers / vault


def test_workers_image_stacks(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake(
        "workers",
        monkeypatch,
        lambda m, u, k: _Resp(
            {
                "stacks": [
                    {
                        "name": "python-slim",
                        "oci_image_ref": "ghcr.io/x/py:1",
                        "description": "Python",
                        "builtin": True,
                        "is_pinned": True,
                    }
                ]
            }
        ),
    )
    out = CliRunner().invoke(workers_group, ["image-stacks", X, U])
    assert out.exit_code == 0, out.output
    assert calls[0]["url"] == "http://x/api/v1/exec/image-stacks"
    assert (
        "python-slim" in out.output
        and "builtin" in out.output
        and "pinned" in out.output
        and "1 stack(s)" in out.output
    )


def test_providers_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake(
        "providers",
        monkeypatch,
        lambda m, u, k: _Resp(
            {
                "tenants": [
                    {
                        "tenant_id": "acme",
                        "own_keys": ["openai"],
                        "platform": ["anthropic"],
                        "summary": "own openai; platform anthropic",
                    }
                ]
            }
        ),
    )
    out = CliRunner().invoke(providers_group, ["summary", X, U])
    assert out.exit_code == 0, out.output
    assert (
        calls[0]["url"] == "http://x/api/v1/providers/summary"
        and "acme" in out.output
        and "1 organization(s)" in out.output
    )


def test_vault_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake("vault", monkeypatch, lambda m, u, k: _Resp({"vault_client_metrics": {"hits": 1}, "timestamp": "t"}))
    out = CliRunner().invoke(vault_group, ["metrics", X, U])
    assert (
        out.exit_code == 0
        and calls[0]["url"] == "http://x/api/v1/vault/metrics"
        and json.loads(out.output)["timestamp"] == "t"
    )


def test_vault_store_names_the_tenant_only_when_given(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake("vault", monkeypatch, lambda m, u, k: _Resp({"success": True}))
    base = ["store", "--id", "oauth:client_credentials:google_workspace", "--type", "oauth_token",
            "--scope", "global", "--data", '{"client_id": "i", "client_secret": "s"}']
    first = CliRunner().invoke(vault_group, [*base, "--tenant", "platform", X, U])
    second = CliRunner().invoke(vault_group, [*base, X, U])
    assert first.exit_code == 0 and second.exit_code == 0, (first.output, second.output)
    assert calls[0]["method"] == "POST" and calls[0]["url"] == "http://x/api/v1/vault/credentials"
    assert calls[0]["json"]["tenant_id"] == "platform"
    assert calls[0]["json"]["scope"] == "global"
    assert "tenant_id" not in calls[1]["json"]


def test_vault_retrieve_names_the_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake("vault", monkeypatch, lambda m, u, k: _Resp({"success": True, "credential_data": {"client_id": "i"}}))
    out = CliRunner().invoke(vault_group, ["retrieve", "--key", "oauth:client_credentials:google_workspace",
                                           "--tenant", "platform", X, U])
    assert out.exit_code == 0, out.output
    assert calls[0]["url"] == "http://x/api/v1/vault/credentials/retrieve"
    assert calls[0]["json"] == {"credential_key": "oauth:client_credentials:google_workspace", "tenant_id": "platform"}


# ---------------------------------------------------------------- deploy validate on a directory


class _Stream:
    def __init__(self, lines: List[str]) -> None:
        self._lines = lines

    def iter_lines(self, decode_unicode: bool = True) -> List[str]:
        return self._lines


def test_deploy_validate_zips_a_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bundle = tmp_path / "b"
    bundle.mkdir()
    (bundle / "manifest.yaml").write_text("name: b\n", encoding="utf-8")
    calls = _fake(
        "deploy", monkeypatch, lambda m, u, k: _Stream(["event: lint_complete", 'data: {"passed": true, "errors": []}'])
    )
    runner = CliRunner()
    out = runner.invoke(deploy_group, ["validate", str(bundle), X, U])
    assert out.exit_code == 0, out.output
    assert (
        calls[0]["url"] == "http://x/api/v1/deploy/validate-upload" and calls[0]["files"]["bundle"][0] == "bundle.zip"
    )
    assert calls[0]["files"]["bundle"][1][:2] == b"PK" and "Lint passed" in out.output

    out = runner.invoke(
        deploy_group, ["validate", "--repo-url", "https://g/r", "--branch", "main", "--path", ".", X, U]
    )
    assert out.exit_code == 0, out.output
    assert calls[1]["url"] == "http://x/api/v1/deploy/validate" and calls[1]["json"]["branch"] == "main"

    out = runner.invoke(deploy_group, ["validate", X, U])
    assert out.exit_code != 0 and "pass a directory" in out.output
    out = runner.invoke(deploy_group, ["validate", str(bundle), "--repo-url", "https://g/r", X, U])
    assert out.exit_code != 0 and "not both" in out.output
