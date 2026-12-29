"""
Motet - core.code_shell: the workspace a call runs in, its files in and out

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    ``core.code_shell`` resolves its workspace from the call and runs
    ``bash --norc -c <command>`` there through ``workspace_exec.run_in_workspace``:
    the conversation's workspace on the ``code`` stack by default, a fresh
    one keyed on the command id when asked for or when the call has no
    conversation, and a refusal with the cause for ``workspace:
    conversation`` with no conversation. ``input_artifacts`` are read from
    the store and placed under ``/scratch``; ``output_paths`` are saved as
    the caller's artifacts after a successful run only.

Dependencies:
    - motet.core.tools.builtin.code_shell, shell_common (run_in_workspace patched)
    - motet.core.execution.workspace_exec: WorkspaceRun

Usage:
    pytest tests/unit/tools/builtin/test_code_shell.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.execution.image_stacks import CODE_STACK
from motet.core.execution.models import ExecutionResult
from motet.core.execution.workspace_exec import WorkspaceRun
from motet.core.tools.builtin import code_shell, shell_common
from motet.core.workers.components import component_of


class _Store:
    def __init__(self, artifacts: Optional[Dict[str, bytes]] = None) -> None:
        self.artifacts = artifacts or {}
        self.puts: List[Dict[str, Any]] = []

    def get_metadata(self, artifact_id: str) -> Any:
        return SimpleNamespace(content_type="text/csv") if artifact_id in self.artifacts else None

    def get(self, artifact_id: str) -> Any:
        return self.artifacts.get(artifact_id)

    def put(self, **kwargs: Any) -> str:
        self.puts.append(kwargs)
        return f"art-out-{len(self.puts)}"


def _ctx(conversation_id: Optional[str] = "conv-1", store: Optional[_Store] = None) -> Any:
    return SimpleNamespace(tenant_id="acme", conversation_id=conversation_id, command_id="cmd-7",
                           artifact_store=store if store is not None else _Store())


class _Runs(list):
    """The recorded calls, and the result the next ones answer."""

    answer: Dict[str, ExecutionResult]


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch):
    """Every run_in_workspace call (workspace, argv, kwargs); answers exit 0 with any outputs read."""
    calls = _Runs()
    answer = {"result": ExecutionResult(exit_code=0, stdout="ok", backend="workspace-seat", backend_ref="workspace_k")}

    def _run(workspace: Any, argv: Any, **kwargs: Any) -> WorkspaceRun:
        calls.append({"workspace": workspace, "argv": list(argv), **kwargs})
        result = answer["result"]
        succeeded = result.exit_code == 0 and not result.timed_out and not result.error
        under = kwargs.get("keep_written_under")
        wanted = [*(kwargs.get("output_paths") or []), *(p for p in result.written_files if under and p.startswith(under + "/"))]
        outputs = [(p, b"rows,1", None) for p in wanted] if succeeded and wanted else None
        return WorkspaceRun(result=result, outputs=outputs)

    monkeypatch.setattr(shell_common, "run_in_workspace", _run)
    calls.answer = answer
    return calls


def _use(monkeypatch: pytest.MonkeyPatch, ctx: Any) -> None:
    monkeypatch.setattr(code_shell, "get_motet_context_optional", lambda: ctx)


def test_the_tool_is_a_core_tool() -> None:
    assert component_of("core.tool_execution", {"tool_name": "core.code_shell"}) == "core"


def test_a_call_with_a_conversation_runs_in_its_workspace_on_the_code_stack(runs, monkeypatch) -> None:
    _use(monkeypatch, _ctx())
    out = code_shell.run({"command": "cd src && python3 -m pytest -q | tail -3"})
    assert out["status"] == "success"
    result = out["result"]
    assert (result["process_status"], result["returncode"], result["stdout"], result["workspace"]) == (
        "succeeded", 0, "ok", "conversation")
    call = runs[0]
    ws = call["workspace"]
    assert (ws.kind, ws.tenant_id, ws.conversation_id, ws.image_stack, ws.bundle_id, ws.skill_name, ws.call_id) == (
        "conversation", "acme", "conv-1", CODE_STACK, "", "", "")
    assert call["argv"] == ["bash", "--norc", "-c", "cd src && python3 -m pytest -q | tail -3"]
    assert call["cwd"] == "/scratch" and call["correlation_id"] == "cmd-7"


def test_a_call_with_no_conversation_runs_in_a_fresh_workspace_keyed_on_the_call(runs, monkeypatch) -> None:
    _use(monkeypatch, _ctx(conversation_id=None))
    out = code_shell.run({"command": "echo hi"})
    ws = runs[0]["workspace"]
    assert out["result"]["workspace"] == "fresh" and (ws.kind, ws.call_id, ws.image_stack) == ("fresh", "cmd-7", CODE_STACK)


def test_workspace_fresh_gives_a_clean_workspace_inside_a_conversation(runs, monkeypatch) -> None:
    _use(monkeypatch, _ctx())
    code_shell.run({"command": "ls", "workspace": "fresh"})
    ws = runs[0]["workspace"]
    assert (ws.kind, ws.call_id, ws.conversation_id) == ("fresh", "cmd-7", "conv-1")


def test_a_kept_workspace_with_no_conversation_is_refused_with_the_cause(runs, monkeypatch) -> None:
    _use(monkeypatch, _ctx(conversation_id=None))
    out = code_shell.run({"command": "ls", "workspace": "conversation"})
    assert out["status"] == "error"
    assert out["error"] == "workspace: conversation needs a conversation; pass workspace: fresh for a clean one"
    assert runs == []


@pytest.mark.parametrize("params, cause", [
    ({"command": "ls", "workspace": "skill"}, "workspace must be 'conversation' or 'fresh'"),
    ({"command": "ls", "workspace": True}, "workspace must be 'conversation' or 'fresh', not True"),
    ({"command": "  "}, "command must be a non-empty string"),
    ({"command": "ls\x00"}, "null bytes"),
    ({"command": "ls", "max_output_bytes": 10}, "max_output_bytes must be >= 1024"),
    ({"command": "ls", "timeout_seconds": "soon"}, "timeout_seconds must be an integer"),
    ({"command": "ls", "output_paths": ["../etc/passwd"]}, "must resolve under /scratch"),
])
def test_bad_input_is_refused_before_anything_runs(runs, monkeypatch, params, cause) -> None:
    _use(monkeypatch, _ctx())
    out = code_shell.run(params)
    assert out["status"] == "error" and cause in out["error"] and runs == []


def test_a_call_outside_a_command_context_is_refused(runs, monkeypatch) -> None:
    _use(monkeypatch, None)
    out = code_shell.run({"command": "ls"})
    assert out["status"] == "error" and "tenant" in out["error"] and runs == []


def test_input_artifacts_are_placed_under_scratch_before_the_command(runs, monkeypatch) -> None:
    store = _Store({"art-1": b"a,b\n1,2\n", "art-2": b"{}"})
    _use(monkeypatch, _ctx(store=store))
    out = code_shell.run({"command": "uv run analyse.py data.csv", "input_artifacts": [
        {"artifact_id": "art-1", "filename": "uploads/data.csv"}, {"artifact_id": "art-2", "path": "in/meta.json"}]})
    *files, marker = runs[0]["input_files"]
    assert [(f.path, f.content) for f in files] == [("/scratch/data.csv", b"a,b\n1,2\n"), ("/scratch/in/meta.json", b"{}")]
    assert (marker.path, marker.content, marker.if_absent) == ("/scratch/outputs/.keep", b"", True)  # the folder exists
    assert [(m["artifact_id"], m["path"], m["bytes"]) for m in out["result"]["materialized_inputs"]] == [
        ("art-1", "/scratch/data.csv", 8), ("art-2", "/scratch/in/meta.json", 2)]


def test_an_input_artifact_the_call_cannot_see_refuses_the_call(runs, monkeypatch) -> None:
    _use(monkeypatch, _ctx(store=_Store({"art-1": b"x"})))
    out = code_shell.run({"command": "cat x", "input_artifacts": [{"artifact_id": "art-404", "filename": "x"}]})
    assert out["status"] == "error" and out["error"] == "artifact not found or not visible: art-404" and runs == []
    out = code_shell.run({"command": "cat x", "input_artifacts": [{"artifact_id": "art-1"}]})
    assert out["status"] == "error" and "path or filename" in out["error"]


def test_outputs_of_a_successful_run_are_kept_as_the_callers_artifacts(runs, monkeypatch) -> None:
    store = _Store({"art-1": b"x"})
    _use(monkeypatch, _ctx(store=store))
    out = code_shell.run({"command": "make report", "output_paths": ["report.csv"],
                          "input_artifacts": [{"artifact_id": "art-1", "filename": "in.csv"}]})
    assert runs[0]["output_paths"] == ["/scratch/report.csv"]
    saved = out["result"]["output_artifacts"]
    assert [(a["artifact_id"], a["path"], a["content_type"], a["preview"]) for a in saved] == [
        ("art-out-1", "/scratch/report.csv", "text/csv", "rows,1")]
    put = store.puts[0]
    assert put["source_artifact_id"] == "art-1"
    meta = put["metadata"]
    assert (meta["tool_name"], meta["conversation_id"], meta["command_id"], meta["source_artifact_ids"]) == (
        "core.code_shell", "conv-1", "cmd-7", ["art-1"])


def test_files_written_to_the_outputs_folder_are_kept_and_go_with_the_reply(runs, monkeypatch) -> None:
    store = _Store()
    _use(monkeypatch, _ctx(store=store))
    runs.answer["result"] = ExecutionResult(
        exit_code=0, backend="workspace-seat",
        written_files=["/scratch/outputs/chart.png", "/scratch/outputs/q3/report.csv", "/scratch/build.py", "/scratch/notes.md"],
    )
    out = code_shell.run({"command": "python3 build.py", "output_paths": ["notes.md"]})
    assert runs[0]["keep_written_under"] == "/scratch/outputs" and runs[0]["list_written"] is True
    saved = {a["path"]: a["artifact_id"] for a in out["result"]["output_artifacts"]}
    assert set(saved) == {"/scratch/notes.md", "/scratch/outputs/chart.png", "/scratch/outputs/q3/report.csv"}
    # Only the outputs folder goes with the reply; an output_paths file is kept without it.
    assert out["media"] == [
        {"type": "media", "media_type": "image", "mime_type": "image/png",
         "artifact_id": saved["/scratch/outputs/chart.png"], "filename": "chart.png"},
        {"type": "media", "media_type": "file", "mime_type": "text/csv",
         "artifact_id": saved["/scratch/outputs/q3/report.csv"], "filename": "q3/report.csv"},  # its path in the folder
    ]
    assert out["result"]["unkept_files"] == ["/scratch/build.py"]
    assert "/scratch/outputs" in out["result"]["unkept_note"]


def test_a_file_a_managed_process_wrote_goes_with_the_reply_once_a_call_names_it(runs, monkeypatch) -> None:
    """A process's files are not kept by themselves: the call wrote nothing, and names the file in output_paths."""
    _use(monkeypatch, _ctx(store=_Store()))
    out = code_shell.run({"command": "ls -l /scratch/outputs", "output_paths": ["/scratch/outputs/talk.mp4"]})
    saved = out["result"]["output_artifacts"]
    assert [a["path"] for a in saved] == ["/scratch/outputs/talk.mp4"]
    assert [(m["artifact_id"], m["filename"]) for m in out["media"]] == [(saved[0]["artifact_id"], "talk.mp4")]


def test_a_run_inside_a_tool_call_streams_its_output_to_the_calls_card(runs, monkeypatch) -> None:
    import json

    from motet.core.commands import context as motet_context
    from motet.core.tools.tool_output import running_tool_call

    events: List[Dict[str, Any]] = []
    ctx = _ctx()
    ctx.stream_event = lambda name, **f: events.append({"name": name, **json.loads(f["data"])})
    _use(monkeypatch, ctx)
    monkeypatch.setattr(motet_context, "get_motet_context_optional", lambda: ctx)
    with running_tool_call("core.code_shell", "call-9"):
        code_shell.run({"command": "npm install"})
    sink = runs[0]["on_output"]
    assert sink is not None
    sink("stdout", "added 212 packages\n")  # what the seat streams while the command runs
    sink.truncated()  # and its cap line
    assert [(e["tool_call_id"], e.get("stream"), e.get("text"), e.get("truncated")) for e in events] == [
        ("call-9", "stdout", "added 212 packages\n", None), ("call-9", None, None, True)]


def test_a_run_outside_a_tool_call_streams_nothing(runs, monkeypatch) -> None:
    _use(monkeypatch, _ctx())
    code_shell.run({"command": "ls"})
    assert runs[0]["on_output"] is None


def test_a_failed_run_keeps_nothing(runs, monkeypatch) -> None:
    store = _Store()
    _use(monkeypatch, _ctx(store=store))
    runs.answer["result"] = ExecutionResult(exit_code=2, stderr="boom", backend="workspace-seat")
    out = code_shell.run({"command": "false", "output_paths": ["a.txt"]})
    assert out["result"]["process_status"] == "failed" and out["result"]["returncode"] == 2
    assert out["result"]["output_capture_skipped"] == "command did not succeed" and store.puts == []
    assert "media" not in out


def test_a_workspace_that_cannot_run_the_command_is_an_error_with_its_kind(runs, monkeypatch) -> None:
    _use(monkeypatch, _ctx())
    runs.answer["result"] = ExecutionResult(exit_code=-1, backend="workspace-seat", error="ensure_workspace_seat timed out")
    out = code_shell.run({"command": "ls"})
    assert out["status"] == "error" and out["error"] == "ensure_workspace_seat timed out"
    assert out["meta"]["workspace"] == "conversation"
