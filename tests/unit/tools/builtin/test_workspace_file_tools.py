"""
Motet - The workspace file tools and the shells' reset

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    ``core.code_file_*`` and ``core.skill_file_*`` are one implementation
    by place: the code tools land in the conversation's workspace on the
    ``code`` stack with paths from ``/scratch``; the skill tools need a
    ``skill_id`` in the turn's list, land in that skill's workspace with
    paths from its folder, and place the skill's files where none are. A
    call with no conversation is refused with the cause, and so is a path
    outside ``/scratch``. A read shows numbered lines held to one
    observation, with a footer naming the next offset, and refuses binary;
    an image is kept as the caller's artifact and staged for the model's
    next step instead, up to 5 MiB.
    ``reset: true`` on either shell discards the kept workspace before the
    command and is refused with ``workspace: fresh``.

Dependencies:
    - motet.core.tools.builtin.workspace_files (the file functions patched)
    - motet.core.tools.builtin.code_shell, skill_shell, shell_common (reset and run_in_workspace patched)
    - motet.core.tools.registry: the six registrations

Usage:
    pytest tests/unit/tools/builtin/test_workspace_file_tools.py -q
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.execution.image_stacks import CODE_STACK
from motet.core.execution.models import ExecutionResult
from motet.core.execution.workspace_exec import SKILL, Workspace, WorkspaceRun
from motet.core.execution.workspace_seat_client import LineWindow, WorkspaceFileError
from motet.core.skills.turn_skills import SKILL_FILE_TOOLS, SKILL_WORKSPACE_TOOLS, SkillRefused
from motet.core.tools.builtin import code_shell, shell_common, skill_shell, workspace_files
from motet.core.tools.registry import ToolRegistry
from motet.core.tools.windowing import WINDOW_MAX_CHARS
from motet_sdk.tool_description import description_problems, undescribed_parameters


def _ctx(conversation_id: Optional[str] = "conv-1") -> Any:
    return SimpleNamespace(tenant_id="acme", conversation_id=conversation_id, command_id="cmd-7", metadata={})


class _Calls(list):
    """The recorded calls, and what the next read answers."""

    answer: Dict[str, Any]


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch):
    """Every file function call (op, workspace, path, kwargs); a read answers the window in ``answer``."""
    calls = _Calls()
    answer: Dict[str, Any] = {"window": LineWindow(b"a\nb\n", 1, 2, 2, 4, False, None)}

    def _read(workspace: Workspace, path: str, **kw: Any) -> LineWindow:
        calls.append({"op": "read", "workspace": workspace, "path": path, **kw})
        if isinstance(answer["window"], Exception):
            raise answer["window"]
        return answer["window"]

    def _write(workspace: Workspace, path: str, content: bytes, **kw: Any) -> None:
        calls.append({"op": "write", "workspace": workspace, "path": path, "content": content, **kw})

    def _edit(workspace: Workspace, path: str, old: str, new: str, **kw: Any) -> int:
        calls.append({"op": "edit", "workspace": workspace, "path": path, "old": old, "new": new, **kw})
        return 1

    monkeypatch.setattr(workspace_files, "read_file_lines", _read)
    monkeypatch.setattr(workspace_files, "write_file", _write)
    monkeypatch.setattr(workspace_files, "edit_file", _edit)
    monkeypatch.setattr(workspace_files, "get_motet_context_optional", lambda: _ctx())
    calls.answer = answer
    return calls


def _code(op: str, params: Dict[str, Any]) -> Dict[str, Any]:
    return workspace_files.run_file_tool(workspace_files.CODE, op, params)


def _skill(op: str, params: Dict[str, Any]) -> Dict[str, Any]:
    return workspace_files.run_file_tool(workspace_files.SKILL_PLACE, op, params)


def test_six_tools_register_with_described_schemas_and_the_description_standard() -> None:
    registry = ToolRegistry()
    workspace_files.register(registry)
    names = [f"core.{family}_file_{op}" for family in ("code", "skill") for op in workspace_files.OPS]
    assert tuple(names[3:]) == SKILL_FILE_TOOLS and set(SKILL_FILE_TOOLS) < set(SKILL_WORKSPACE_TOOLS)
    for name in names:
        tool = registry.get(name)
        assert tool is not None, name
        assert description_problems(tool.description) == [], name
        schema = tool.tool_schema.model_json_schema()
        assert undescribed_parameters(schema) == [], name
        assert ("skill_id" in schema.get("required", [])) == name.startswith("core.skill_"), name
    assert registry.get("core.code_file_read").presentation["offload_result"] is False


def test_a_code_file_call_lands_in_the_conversation_workspace_with_paths_from_scratch(files) -> None:
    out = _code("write", {"path": "src/app.py", "content": "print(1)\n"})
    assert out["status"] == "success", out
    call = files[0]
    assert call["path"] == "/scratch/src/app.py" and call["content"] == b"print(1)\n" and call["files"] == ()
    ws = call["workspace"]
    assert (ws.kind, ws.conversation_id, ws.image_stack, ws.bundle_id, ws.skill_name) == (
        "conversation", "conv-1", CODE_STACK, "", "")
    assert _code("edit", {"path": "/scratch/a", "old_string": "x", "new_string": "y"})["result"]["replacements"] == 1


def test_a_call_with_no_conversation_or_a_path_outside_scratch_is_refused(files, monkeypatch) -> None:
    out = _code("read", {"path": "/scratch/../etc/passwd"})
    assert out["status"] == "error" and "under /scratch" in out["error"]
    monkeypatch.setattr(workspace_files, "get_motet_context_optional", lambda: _ctx(None))
    out = _code("read", {"path": "a.txt"})
    assert out["status"] == "error"
    assert "no conversation" in out["error"] and "core.code_shell" in out["error"] and "fresh" in out["error"]
    assert files == []


def test_a_read_shows_numbered_lines_and_a_footer_naming_the_next_offset(files) -> None:
    files.answer["window"] = LineWindow(b"alpha\nbeta\n", 40, 2, 90, 900, False, 42)
    out = _code("read", {"path": "log.txt", "offset": 40, "limit": 2})["result"]
    assert out["text"].startswith("    40\talpha\n    41\tbeta\n")
    assert "lines 40-41 of 90; continue with offset=42" in out["text"]
    assert (out["next_offset"], out["truncated"], out["total_lines"]) == (42, True, 90)
    assert files[0]["offset"] == 40 and files[0]["limit"] == 2 and files[0]["max_bytes"] == WINDOW_MAX_CHARS


def test_a_window_that_would_pass_the_budget_as_numbered_stops_early(files) -> None:
    line = b"y" * 999 + b"\n"
    count = WINDOW_MAX_CHARS // len(line)  # fits the byte budget the seat holds a window to, not once numbered
    files.answer["window"] = LineWindow(line * count, 1, count, count, len(line) * count, False, None)
    out = _code("read", {"path": "wide.txt"})["result"]
    assert len(out["text"]) <= WINDOW_MAX_CHARS + 256
    assert out["lines"] < count and out["next_offset"] == out["lines"] + 1 and out["truncated"]


def test_a_binary_or_empty_file_reads_as_such(files) -> None:
    files.answer["window"] = LineWindow(b"PK\x03\x04\x00\x00", 1, 1, 1, 6, False, None)
    assert "binary" in _code("read", {"path": "bundle.zip"})["error"]
    files.answer["window"] = LineWindow(b"\xff\xfe", 1, 1, 1, 2, False, None)
    assert "not UTF-8" in _code("read", {"path": "x.bin"})["error"]
    files.answer["window"] = LineWindow(b"", 1, 0, 0, 0, False, None)
    assert _code("read", {"path": "empty.txt"})["result"]["text"] == "[/scratch/empty.txt is empty]"
    files.answer["window"] = WorkspaceFileError("/scratch/gone is not a file in the workspace")
    assert "not a file" in _code("read", {"path": "gone"})["error"]


class _Store:
    def __init__(self) -> None:
        self.puts: List[Dict[str, Any]] = []

    def put(self, **kwargs: Any) -> str:
        self.puts.append(kwargs)
        return f"art-{len(self.puts)}"


def test_an_image_is_kept_and_staged_for_the_next_step_not_read_as_text(files, monkeypatch) -> None:
    store = _Store()
    ctx = SimpleNamespace(**vars(_ctx()), artifact_store=store)
    monkeypatch.setattr(workspace_files, "get_motet_context_optional", lambda: ctx)
    read: List[str] = []
    monkeypatch.setattr(workspace_files, "read_file", lambda ws, path, **kw: read.append(path) or b"\x89PNG fake")
    out = _code("read", {"path": "out/slide-1.png"})
    assert out["status"] == "success" and read == ["/scratch/out/slide-1.png"] and files == []  # no line window
    assert out["staged_media"] == [
        {"type": "media", "media_type": "image", "mime_type": "image/png", "artifact_id": "art-1"}]
    assert "media" not in out  # shown to the model, not sent to the user
    assert out["result"]["artifact_id"] == "art-1" and "arrives on your next step" in out["result"]["text"]
    assert store.puts[0]["metadata"]["tool_name"] == "core.code_file_read"
    monkeypatch.setattr(workspace_files, "read_file", lambda ws, path, **kw: b"x" * (workspace_files.MAX_VIEW_IMAGE_BYTES + 1))
    assert "smaller copy" in _code("read", {"path": "big.jpg"})["error"]
    monkeypatch.setattr(workspace_files, "get_motet_context_optional", lambda: _ctx())
    assert "no artifact store" in _code("read", {"path": "a.webp"})["error"]


def test_a_cut_line_says_to_use_the_shell_and_loses_only_a_split_character(files) -> None:
    files.answer["window"] = LineWindow("é".encode() * 10 + b"\xc3", 1, 1, 3, 500, True, 2)
    out = _code("read", {"path": "min.js"})["result"]
    assert out["line_cut"] is True and "é" * 10 in out["text"] and "core.code_shell" in out["text"]


@pytest.fixture
def skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    folder = tmp_path / "pdf"
    (folder / "references").mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: pdf\n---\n")
    (folder / "references" / "forms.md").write_text("fill\n")
    rec = SimpleNamespace(skill_id="acme.pdf", name="pdf", bundle_id="acme", skill_md_path=folder / "SKILL.md",
                          files_ready=lambda: folder / "SKILL.md")
    resolved: List[str] = []

    class _Turn:
        def resolve(self, skill_id: str) -> Any:
            resolved.append(skill_id)
            if skill_id != "acme.pdf":
                raise SkillRefused(f"{skill_id!r} is not in this turn's skills")
            return rec

    monkeypatch.setattr(workspace_files, "turn_skills_for", lambda _m: _Turn())
    monkeypatch.setattr(skill_shell, "skill_workspace", lambda motet, r, choice, *a: (Workspace(
        kind=choice, tenant_id="acme", conversation_id="conv-1", image_stack="python-minimal", bundle_id=r.bundle_id,
        skill_name=r.name), {}))
    return resolved


def test_a_skill_file_call_needs_a_listed_skill_and_lands_in_its_workspace_from_its_folder(files, skill) -> None:
    assert "pass skill_id" in _skill("read", {"path": "SKILL.md"})["error"]
    assert "Skill not available" in _skill("read", {"path": "SKILL.md", "skill_id": "other.x"})["error"]
    out = _skill("read", {"path": "references/forms.md", "skill_id": "acme.pdf"})
    assert out["status"] == "success", out
    call = files[-1]
    assert call["path"] == "/scratch/skills/pdf/references/forms.md"
    assert (call["workspace"].kind, call["workspace"].skill_name) == (SKILL, "pdf")
    # The skill's files are placed where the workspace has none, never over the model's changes.
    placed = {f.path: f for f in call["files"]}
    assert set(placed) == {"/scratch/skills/pdf/SKILL.md", "/scratch/skills/pdf/references/forms.md"}
    assert all(f.if_absent for f in placed.values())
    # An absolute path elsewhere under /scratch is the skill workspace's too.
    _skill("write", {"path": "/scratch/out/report.md", "content": "x", "skill_id": "acme.pdf"})
    assert files[-1]["path"] == "/scratch/out/report.md"


# --- reset on the shells ---


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch):
    calls: List[Any] = []

    def _run(workspace: Any, argv: Any, **kwargs: Any) -> WorkspaceRun:
        calls.append(("run", workspace.kind))
        return WorkspaceRun(result=ExecutionResult(exit_code=0, stdout="ok", backend="workspace-seat", backend_ref="w"))

    def _reset(workspace: Any) -> None:
        calls.append(("reset", workspace.kind, workspace.conversation_id))

    monkeypatch.setattr(shell_common, "run_in_workspace", _run)
    monkeypatch.setattr(shell_common, "reset", _reset)
    monkeypatch.setattr(code_shell, "get_motet_context_optional", lambda: SimpleNamespace(
        tenant_id="acme", conversation_id="conv-1", command_id="cmd-7", artifact_store=None))
    return calls


def test_reset_discards_the_kept_workspace_before_the_command(runs) -> None:
    out = code_shell.run({"command": "ls", "reset": True})
    assert out["status"] == "success" and out["result"]["reset"] is True
    assert runs == [("reset", "conversation", "conv-1"), ("run", "conversation")]
    runs.clear()
    assert "reset" not in code_shell.run({"command": "ls"})["result"]
    assert runs == [("run", "conversation")]


def test_reset_with_a_fresh_workspace_or_a_bad_value_is_refused(runs) -> None:
    out = code_shell.run({"command": "ls", "reset": True, "workspace": "fresh"})
    assert out["status"] == "error" and "already empty" in out["error"]
    assert "true or false" in code_shell.run({"command": "ls", "reset": "yes"})["error"]
    assert runs == []


def test_a_reset_that_fails_stops_the_command_with_the_cause(runs, monkeypatch) -> None:
    def _fail(_w: Any) -> None:
        raise RuntimeError("the workspace could not be reset: volume held")

    monkeypatch.setattr(shell_common, "reset", _fail)
    out = code_shell.run({"command": "ls", "reset": True})
    assert out["status"] == "error" and "volume held" in out["error"] and runs == []


def test_a_reset_waits_for_the_inputs_so_a_refused_call_leaves_the_workspace(runs) -> None:
    out = code_shell.run({"command": "ls", "reset": True, "input_artifacts": [{"artifact_id": "a1", "filename": "x"}]})
    assert out["status"] == "error" and "artifact store" in out["error"] and runs == []
