"""
Motet - The workspace process tools: core.code_process and core.skill_process

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    The process tools are one implementation by place: ``core.code_process``
    lands in the conversation's workspace on the ``code`` stack with a cwd
    from ``/scratch``; ``core.skill_process`` needs a ``skill_id`` in the
    turn's list, lands in that skill's workspace with a cwd from its folder,
    and a ``start`` places the skill's files there over what is there, as
    ``core.skill_shell`` does. Covered: both register with described
    schemas and the description standard, are in the skill's workspace
    tools and the exec pins, and the loop prompt names them; each action
    becomes the seat's ``process`` request (``bash --norc -c`` for a start, its
    readiness, a read's offset and wait, a write's text and close, a stop's
    grace); a call missing a field, with no conversation, or with both
    readiness checks is refused with the cause; the seat's refusal is the
    tool's error; a read's text leads with the process's state and ends
    with the next offset.

Dependencies:
    - motet.core.tools.builtin.workspace_processes (``run_process`` patched)
    - motet.core.tools.builtin.skill_shell, workspace_files: the skill's workspace (patched)

Usage:
    pytest tests/unit/tools/builtin/test_workspace_process_tools.py -q
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.execution.image_stacks import CODE_STACK
from motet.core.execution.workspace_exec import SKILL, Workspace
from motet.core.execution.workspace_seat_client import WorkspaceProcessError
from motet.core.skills.turn_skills import SKILL_PROCESS_TOOL, SKILL_WORKSPACE_TOOLS, SkillRefused
from motet.core.tools.builtin import skill_shell, workspace_files, workspace_processes
from motet.core.tools.registry import ToolRegistry
from motet_sdk.tool_description import description_problems, undescribed_parameters

RUNNING = {"name": "web", "argv": ["bash", "--norc", "-c", "npm run dev"], "cwd": "/scratch/app", "stdin": False,
           "state": "running", "pid": 41, "started_at": 1_790_000_000.0, "ended_at": None, "exit_code": None,
           "cpu_seconds": 0.4, "rss_bytes": 1 << 20, "output_bytes": 120, "input_open": False,
           "log": ".motet/processes/web.log"}


def _ctx(conversation_id: Optional[str] = "conv-1") -> Any:
    return SimpleNamespace(tenant_id="acme", conversation_id=conversation_id, command_id="cmd-7", metadata={})


@pytest.fixture
def seat(monkeypatch: pytest.MonkeyPatch):
    """Every process request (workspace, header, files); the seat answers ``answer`` (or raises it)."""
    calls: List[Dict[str, Any]] = []
    state: Dict[str, Any] = {"answer": {"type": "result", "process": RUNNING, "ready": True, "ready_note": "port 5173"}}

    def _run(workspace: Workspace, header: Dict[str, Any], files: Any = ()) -> Dict[str, Any]:
        calls.append({"workspace": workspace, "header": header, "files": files})
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return state["answer"]

    monkeypatch.setattr(workspace_processes, "run_process", _run)
    monkeypatch.setattr(workspace_processes, "get_motet_context_optional", lambda: _ctx())
    return SimpleNamespace(calls=calls, state=state)


def _code(params: Dict[str, Any]) -> Dict[str, Any]:
    return workspace_processes.run_process_tool(workspace_processes.CODE, params)


def _skill(params: Dict[str, Any]) -> Dict[str, Any]:
    return workspace_processes.run_process_tool(workspace_processes.SKILL_PLACE, params)


def test_two_tools_register_with_described_schemas_and_reach_the_turn() -> None:
    registry = ToolRegistry()
    workspace_processes.register(registry)
    for name in ("core.code_process", "core.skill_process"):
        tool = registry.get(name)
        assert tool is not None, name
        assert description_problems(tool.description) == [], name
        schema = tool.tool_schema.model_json_schema()
        assert undescribed_parameters(schema) == [], name
        assert set(schema["properties"]["action"]["enum"]) == set(workspace_processes.ACTIONS)
        assert ("skill_id" in schema.get("required", [])) == (name == "core.skill_process"), name
    assert SKILL_PROCESS_TOOL == "core.skill_process" and SKILL_PROCESS_TOOL in SKILL_WORKSPACE_TOOLS
    import importlib

    from motet.core.reasoning.react import loop_discovery

    assert "core.code_process" in loop_discovery._EXEC_PIN_TOOLS
    prompt = Path(importlib.import_module("motet.core.reasoning.react.agentic_loop").__file__).read_text()  # its exec rule
    assert "`core.code_process`" in prompt and "`core.skill_process`" in prompt


def test_agents_are_told_to_run_a_long_command_as_a_process_that_others_need_not_wait_for() -> None:
    """A workspace runs one shell command at a time. A process's files are not sent by themselves, and a timing
    run beside other commands measures them too."""
    from motet.core.tools.builtin import code_shell, skill_shell

    registry = ToolRegistry()
    for module in (code_shell, skill_shell, workspace_processes):
        module.register(registry)
    for shell, process in (("core.code_shell", "core.code_process"), ("core.skill_shell", "core.skill_process")):
        told = [registry.get(name).description for name in (shell, process)]
        assert all("30 seconds" in text and "5 minutes" in " ".join(text.split()) for text in told), shell
        assert process in told[0] and shell in told[1]
        assert "until_exit" in told[1] and "output_paths" in told[1] and "timing run" in told[1]
        assert all("you are a sub-agent" not in text for text in told)  # one its parent waits for holds nobody up
    assert "timing run" in registry.get("core.code_shell").description


def test_a_read_waits_for_the_end_of_a_command_longer_than_for_new_output(seat) -> None:
    seat.state["answer"] = {"type": "result", "process": {**RUNNING, "state": "exited", "pid": None, "exit_code": 0},
                            "output": {"text": "ok\n", "offset": 0, "next_offset": 3, "skipped": 0}}
    out = _code({"action": "read", "name": "web", "until_exit": True})
    assert seat.calls[-1]["header"] == {"action": "read", "name": "web", "offset": None, "wait_seconds": 240.0,
                                        "until_exit": True}
    assert out["result"]["text"].splitlines()[0] == "[web: exited, exit code 0]"
    # An ended process's read says how its files reach the person; a running one's does not.
    note = out["result"]["files_note"]
    assert "core__code_shell with output_paths" in note and out["result"]["text"].splitlines()[-1] == f"[{note}]"
    seat.state["answer"] = {"type": "result", "process": RUNNING, "output": {"text": "", "offset": 3, "next_offset": 3}}
    running = _code({"action": "read", "name": "web"})["result"]
    assert "files_note" not in running and "output_paths" not in running["text"]
    _code({"action": "read", "name": "web", "until_exit": True, "wait_seconds": 90})
    assert seat.calls[-1]["header"]["wait_seconds"] == 90
    _code({"action": "read", "name": "web"})
    assert seat.calls[-1]["header"] == {"action": "read", "name": "web", "offset": None, "wait_seconds": 0.0}
    assert "less than or equal to 240" in _code({"action": "read", "name": "web", "until_exit": True, "wait_seconds": 241})["error"]


def test_a_start_runs_bash_in_the_conversation_workspace_with_its_readiness(seat) -> None:
    out = _code({"action": "start", "name": "web", "command": "npm run dev", "cwd": "app", "ready_port": 5173})
    assert out["status"] == "success", out
    call = seat.calls[0]
    assert call["header"] == {"action": "start", "name": "web", "argv": ["bash", "--norc", "-c", "npm run dev"], "stdin": False,
                              "cwd": "/scratch/app", "ready_port": 5173}
    assert call["files"] == ()
    ws = call["workspace"]
    assert (ws.kind, ws.conversation_id, ws.image_stack, ws.bundle_id) == ("conversation", "conv-1", CODE_STACK, "")
    result = out["result"]
    assert result["ready"] is True and result["ready_note"] == "port 5173"
    # The agent can tell the person what a process does while they are away, and where unattended work belongs.
    assert "about 30 minutes" in result["pause_note"] and "core__schedule_command" in result["pause_note"]
    assert "offer_keep_running" in result["pause_note"] and "Keep running" in result["pause_note"]
    assert result["process"] == {
        "name": "web", "state": "running", "command": "npm run dev", "cwd": "/scratch/app", "pid": 41,
        "started_at": "2026-09-21T14:13:20Z", "cpu_seconds": 0.4, "rss_bytes": 1 << 20, "output_bytes": 120,
        "stdin": False, "input_open": False, "log": "/scratch/.motet/processes/web.log"}
    _code({"action": "start", "name": "py", "command": "python3 -i", "stdin": True, "ready_text": ">>>",
           "ready_timeout_seconds": 10, "restart": "on_wake"})
    assert seat.calls[-1]["header"] == {"action": "start", "name": "py", "argv": ["bash", "--norc", "-c", "python3 -i"],
                                        "stdin": True, "cwd": "/scratch", "ready_text": ">>>", "ready_timeout": 10,
                                        "restart": "on_wake"}


def test_read_write_stop_and_list_become_the_seats_requests(seat) -> None:
    seat.state["answer"] = {"type": "result", "process": RUNNING,
                            "output": {"text": "VITE ready\n", "offset": 0, "next_offset": 11, "skipped": 0}}
    out = _code({"action": "read", "name": "web", "wait_seconds": 5})
    assert seat.calls[-1]["header"] == {"action": "read", "name": "web", "offset": None, "wait_seconds": 5}
    assert out["result"]["text"] == "[web: running, pid 41]\nVITE ready\n[core.code_process: next_offset=11]"
    assert out["result"]["output"] == "VITE ready\n" and out["result"]["next_offset"] == 11
    seat.state["answer"] = {"type": "result", "process": {**RUNNING, "state": "exited", "pid": None, "exit_code": 1},
                            "output": {"text": "", "offset": 900, "next_offset": 900, "skipped": 400}}
    text = _code({"action": "read", "name": "web", "offset": 500})["result"]["text"]
    assert text.splitlines() == ["[web: exited, exit code 1]", "[400 bytes before this were skipped]",
                                 "[no new output]", "[core.code_process: next_offset=900]",
                                 f"[{workspace_processes.files_note(workspace_processes.CODE)}]"]
    seat.state["answer"] = {"type": "result", "process": RUNNING, "offset": 77, "bytes_written": 13}
    wrote = _code({"action": "write", "name": "py", "text": "print(6 * 7)\n"})
    assert seat.calls[-1]["header"] == {"action": "write", "name": "py", "text": "print(6 * 7)\n", "close": False}
    assert wrote["result"]["next_offset"] == 77 and wrote["result"]["bytes_written"] == 13
    _code({"action": "write", "name": "py", "close": True})
    assert seat.calls[-1]["header"] == {"action": "write", "name": "py", "text": "", "close": True}
    _code({"action": "stop", "name": "web", "grace_seconds": 2})
    assert seat.calls[-1]["header"] == {"action": "stop", "name": "web", "grace_seconds": 2}
    seat.state["answer"] = {"type": "result", "processes": [RUNNING]}
    listed = _code({"action": "list"})
    assert seat.calls[-1]["header"] == {"action": "list", "name": None}
    assert [p["name"] for p in listed["result"]["processes"]] == ["web"]


def test_calls_are_refused_with_the_cause(seat, monkeypatch) -> None:
    for params, cause in (
        ({"action": "read"}, "read names the process"),
        ({"action": "start", "name": "web"}, "start runs a command"),
        ({"action": "start", "name": "web", "command": "x", "ready_port": 1, "ready_text": "y"}, "not both"),
        ({"action": "write", "name": "py"}, "write sends text"),
        ({"action": "start", "name": "web", "command": "x", "cwd": "/etc"}, "/scratch"),
        ({"action": "read", "name": "web", "wait_seconds": 31}, "wait_seconds"),
        ({"action": "dance"}, "action"),
    ):
        out = _code(params)
        assert out["status"] == "error" and cause in out["error"], (params, out)
    assert seat.calls == []
    seat.state["answer"] = WorkspaceProcessError("this workspace runs at most 8 managed processes")
    assert "at most 8" in _code({"action": "start", "name": "n", "command": "x"})["error"]
    monkeypatch.setattr(workspace_processes, "get_motet_context_optional", lambda: _ctx(None))
    assert "has no conversation" in _code({"action": "list"})["error"]


@pytest.fixture
def skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    folder = tmp_path / "ocr"
    folder.mkdir()
    (folder / "SKILL.md").write_text("---\nname: ocr\n---\nStart serve.py with core.skill_process.\n")
    (folder / "serve.py").write_text("print('listening')\n")
    rec = SimpleNamespace(skill_id="acme.ocr", name="ocr", bundle_id="acme", skill_md_path=folder / "SKILL.md",
                          files_ready=lambda: folder / "SKILL.md")

    class _Turn:
        def resolve(self, skill_id: str) -> Any:
            if skill_id != "acme.ocr":
                raise SkillRefused(f"{skill_id!r} is not in this turn's skills")
            return rec

    monkeypatch.setattr(workspace_files, "turn_skills_for", lambda _m: _Turn())
    monkeypatch.setattr(skill_shell, "skill_workspace", lambda motet, r, choice, *a: (Workspace(
        kind=choice, tenant_id="acme", conversation_id="conv-1", image_stack="python-minimal", bundle_id=r.bundle_id,
        skill_name=r.name), {}))


def test_a_skill_start_places_the_skills_files_in_its_workspace_from_its_folder(seat, skill) -> None:
    assert "Skill not available" in _skill({"action": "list", "skill_id": "other.x"})["error"]
    out = _skill({"action": "start", "name": "model", "command": "python3 serve.py", "ready_text": "listening",
                  "skill_id": "acme.ocr"})
    assert out["status"] == "success", out
    call = seat.calls[-1]
    assert call["header"]["cwd"] == "/scratch/skills/ocr"
    assert (call["workspace"].kind, call["workspace"].skill_name) == (SKILL, "ocr")
    placed = {f.path: f for f in call["files"]}
    assert set(placed) == {"/scratch/skills/ocr/SKILL.md", "/scratch/skills/ocr/serve.py"}
    assert not any(f.if_absent for f in placed.values())  # placed over what is there, as core.skill_shell does
    _skill({"action": "read", "name": "model", "skill_id": "acme.ocr"})
    assert seat.calls[-1]["files"] == ()  # only a start places files


def test_status_names_no_process_and_reads_the_disk_the_largest_paths_processes_and_previews(seat) -> None:
    seat.state["answer"] = {
        "type": "result", "scratch": {"used_bytes": 3 << 30, "total_bytes": 4 << 30},
        "largest": [{"path": "/scratch/app", "bytes": 2 << 30, "kind": "folder"}], "largest_complete": False,
        "processes": [RUNNING], "previews": [{"id": "p1", "process": "web", "port": 5173}],
    }
    out = _code({"action": "status"})
    assert out["status"] == "success", out
    assert seat.calls[0]["header"] == {"action": "status", "name": None}
    result = out["result"]
    assert result["disk"] == {"used_bytes": 3 << 30, "total_bytes": 4 << 30, "used_percent": 75,
                              "text": "3.00 GiB of 4.00 GiB used"}
    assert result["largest"] == [{"path": "/scratch/app", "bytes": 2 << 30, "kind": "folder", "size": "2.00 GiB"}]
    assert "lower bound" in result["largest_note"]
    assert [p["name"] for p in result["processes"]] == ["web"]
    assert result["previews"] == [{"id": "p1", "process": "web", "port": 5173}]


def test_the_pause_note_follows_the_platforms_idle_ttl(monkeypatch) -> None:
    from motet.core.tools.builtin import workspace_processes

    monkeypatch.setenv("MOTET_TENANT_IDLE_TTL_SECONDS", "3600")
    assert "about 60 minutes" in workspace_processes.pause_note()
    monkeypatch.setenv("MOTET_TENANT_IDLE_TTL_SECONDS", "0")
    assert "when this organization goes quiet" in workspace_processes.pause_note()
