"""
Motet - core.skill_shell: a skill's commands in its workspace, from its folder

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    ``core.skill_shell`` resolves the turn's skill, its stack from the
    bundle's ``config/exec.yaml`` and its workspace from the call, then runs
    ``bash --norc -c <command>`` from ``/scratch/skills/<name>`` with the skill's
    files placed there: the skill workspace by default (keyed on the bundle
    and skill), a fresh one on the same stack when asked for or with no
    conversation, and a refusal with the cause for ``workspace: skill``
    with no conversation, a skill outside the turn's list, or capabilities
    no pinned stack has. The workspace runs the bundle's pinned exec image
    when its catalog has one, else the stack's. Nothing is installed at run
    time (the packages are in the exec image); input artifacts are placed;
    outputs carry the skill on their artifacts. The skill workspace carries
    the skill's network policy, and a result names what it refused.

Dependencies:
    - motet.core.tools.builtin.skill_shell, shell_common (run_in_workspace patched)
    - motet.core.skills.registry: a bundle skill registered from a temp folder

Usage:
    pytest tests/unit/tools/builtin/test_skill_shell.py -q

Notes:
    - Each test registers its own bundle slug and unregisters it, since the
      skill registry is process-wide.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from motet_sdk.exec_config import NetworkPolicy

from motet.core.execution.models import ExecutionResult
from motet.core.execution.workspace_exec import WorkspaceRun
from motet.core.skills.registry import RegisteredSkill, get_skill_registry
from motet.core.tools.builtin import shell_common, skill_shell


class _Store:
    def __init__(self) -> None:
        self.puts: List[Dict[str, Any]] = []

    def get_metadata(self, artifact_id: str) -> Any:
        return SimpleNamespace(content_type="application/pdf") if artifact_id == "art_pdf" else None

    def get(self, artifact_id: str) -> Any:
        return b"%PDF-1.7" if artifact_id == "art_pdf" else None

    def put(self, **kwargs: Any) -> str:
        self.puts.append(kwargs)
        return "art-out"


@pytest.fixture
def skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    """A bundle skill ``pdf`` in a fresh bundle; returns (bundle_root, make_context)."""
    for key in list(os.environ):
        if key.startswith("MOTET_IMAGE_STACK_") or key == "MOTET_WORKSPACE_DEFAULT_IMAGE_STACK":
            monkeypatch.delenv(key, raising=False)
    bundle_id = f"shell-{request.node.name[:40].replace('_', '-')}"
    bundle_root = tmp_path / bundle_id
    root = bundle_root / "skills" / "pdf"
    (root / "scripts").mkdir(parents=True)
    (bundle_root / "config").mkdir()
    md = root / "SKILL.md"
    md.write_text("---\nname: pdf\ndescription: Use this skill for PDFs.\n---\n\nRun scripts/inspect.py.\n", encoding="utf-8")
    (root / "scripts" / "inspect.py").write_text("print('ok')\n", encoding="utf-8")
    reg = get_skill_registry()
    reg.register(RegisteredSkill(skill_id=f"{bundle_id}.pdf", bundle_id=bundle_id, name="pdf",
                                 description="Use this skill for PDFs.", skill_md_path=md, source="bundle"))

    def _context(conversation_id: Optional[str] = "conv-a", skill_ids: Optional[List[str]] = None) -> Any:
        ctx = SimpleNamespace(tenant_id="tenant-a", principal_id="user-a", project_id="motet-a",
                              conversation_id=conversation_id, command_id="cmd-a", artifact_store=_Store(),
                              metadata={"turn_skill_ids": skill_ids if skill_ids is not None else [f"{bundle_id}.pdf"]})
        monkeypatch.setattr(skill_shell, "get_motet_context_optional", lambda: ctx)
        return ctx

    # The skill's install allows only DeepL (its bundle's policy, read from the tenant's registry).
    monkeypatch.setattr(skill_shell, "skill_network", lambda tenant, rec: NetworkPolicy("hosts", ("api.deepl.com",)))

    yield bundle_root, bundle_id, _context
    reg.unregister_bundle(bundle_id)


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch):
    calls: List[Dict[str, Any]] = []
    answer = {"result": ExecutionResult(exit_code=0, stdout="ok\n", backend="workspace-seat")}

    def _run(workspace: Any, argv: Any, **kwargs: Any) -> WorkspaceRun:
        calls.append({"workspace": workspace, "argv": list(argv), **kwargs})
        result = answer["result"]
        outputs = [(p, b'{"ok": 1}', None) for p in kwargs["output_paths"]] if result.exit_code == 0 and kwargs.get("output_paths") else None
        return WorkspaceRun(result=result, outputs=outputs)

    monkeypatch.setattr(shell_common, "run_in_workspace", _run)
    return calls, answer


def test_a_command_runs_from_the_skills_folder_in_its_workspace_with_its_files(skill, runs) -> None:
    bundle_root, bundle_id, context = skill
    (bundle_root / "config" / "exec.yaml").write_text("base_image_stack: python-minimal\n", encoding="utf-8")
    calls, _answer = runs
    ctx = context()
    out = skill_shell.run({"command": "python3 scripts/inspect.py /scratch/form.pdf",
                           "input_artifacts": [{"artifact_id": "art_pdf", "filename": "form.pdf"}],
                           "output_paths": ["/scratch/fields.json"]})
    assert out["status"] == "success"
    payload = out["result"]
    assert (payload["skill_id"], payload["process_status"], payload["workspace"], payload["working_directory"]) == (
        f"{bundle_id}.pdf", "succeeded", "skill", "/scratch/skills/pdf")
    call = calls[0]
    ws = call["workspace"]
    assert (ws.kind, ws.conversation_id, ws.bundle_id, ws.skill_name, ws.image_stack, ws.call_id) == (
        "skill", "conv-a", bundle_id, "pdf", "python-minimal", "")
    assert call["argv"] == ["bash", "--norc", "-c", "python3 scripts/inspect.py /scratch/form.pdf"]
    assert call["cwd"] == "/scratch/skills/pdf"
    placed = {f.path: f.content for f in call["input_files"]}
    assert placed["/scratch/skills/pdf/scripts/inspect.py"] == b"print('ok')\n"
    assert "/scratch/skills/pdf/SKILL.md" in placed and placed["/scratch/form.pdf"] == b"%PDF-1.7"
    meta = ctx.artifact_store.puts[0]["metadata"]
    assert (meta["tool_name"], meta["skill_id"], meta["bundle_id"], meta["source_artifact_ids"]) == (
        "core.skill_shell", f"{bundle_id}.pdf", bundle_id, ["art_pdf"])


def test_the_skill_workspace_carries_its_network_and_a_result_names_what_it_refused(skill, runs) -> None:
    _bundle_root, _bundle_id, context = skill
    calls, answer = runs
    context()
    refused = {"host": "example.com", "port": 443, "reason": "example.com refused: not one of the hosts allowed here"}
    answer["result"] = ExecutionResult(exit_code=7, stderr="curl: (56) CONNECT tunnel failed, response 403\n",
                                       backend="workspace-seat", network_refused=[refused])
    out = skill_shell.run({"command": "curl -sf https://example.com"})
    assert calls[0]["workspace"].network == {"mode": "hosts", "hosts": ["api.deepl.com"]}
    payload = out["result"]
    # Right after the return code, so a result clipped from the head keeps it.
    assert list(payload)[:5] == ["skill_id", "runtime_resolution", "process_status", "returncode", "network_refused"]
    assert payload["network_refused"] == [refused] and "do not retry" in payload["network_note"]


def test_a_fresh_call_runs_on_the_skills_stack_with_its_files(skill, runs) -> None:
    _bundle_root, bundle_id, context = skill
    calls, _answer = runs
    context(conversation_id=None)
    out = skill_shell.run({"command": "ls"})
    ws = calls[0]["workspace"]
    assert out["result"]["workspace"] == "fresh"
    assert (ws.kind, ws.call_id, ws.image_stack, ws.bundle_id, ws.skill_name) == ("fresh", "cmd-a", "python-minimal", bundle_id, "pdf")
    assert calls[0]["cwd"] == "/scratch/skills/pdf"
    assert "/scratch/skills/pdf/scripts/inspect.py" in {f.path for f in calls[0]["input_files"]}


def test_workspace_skill_with_no_conversation_is_refused_with_the_cause(skill, runs) -> None:
    *_, context = skill
    calls, _answer = runs
    context(conversation_id=None)
    out = skill_shell.run({"command": "ls", "workspace": "skill"})
    assert out["status"] == "error"
    assert out["error"] == "workspace: skill needs a conversation; pass workspace: fresh for a clean one"
    assert calls == []


def test_a_skill_outside_the_turns_list_is_refused(skill, runs) -> None:
    *_, context = skill
    calls, _answer = runs
    context(skill_ids=[])
    out = skill_shell.run({"command": "ls", "skill_id": "someone-else.pdf"})
    assert out["status"] == "error" and out["error"].startswith("Skill not available:") and calls == []


def test_the_stack_comes_from_runtime_capabilities_and_an_unmet_one_is_refused(skill, runs, monkeypatch) -> None:
    bundle_root, _bundle_id, context = skill
    calls, _answer = runs
    (bundle_root / "config" / "exec.yaml").write_text("runtime_capabilities:\n  - python\n  - cuda\n", encoding="utf-8")
    context()
    refused = skill_shell.run({"command": "true"})
    assert refused["status"] == "error" and "runtime_capabilities" in refused["error"] and calls == []
    monkeypatch.setenv("MOTET_IMAGE_STACK_PDF_TOOLS", "registry.example.com/motet/pdf-tools@sha256:" + "a" * 64)
    monkeypatch.setenv("MOTET_IMAGE_STACK_PDF_TOOLS_CAPABILITIES", "python,cuda")
    out = skill_shell.run({"command": "true"})
    assert calls[0]["workspace"].image_stack == "pdf-tools"
    assert calls[0]["workspace"].oci_image_ref.startswith("registry.example.com/motet/pdf-tools@sha256:")
    assert out["result"]["runtime_resolution"]["source"] == "config/exec.yaml:runtime_capabilities"


def test_the_workspace_runs_the_bundles_pinned_exec_image(skill, runs, monkeypatch) -> None:
    """The exec image publish pinned (the bundle's packages in /opt/bundle) wins over the stack's own image."""
    from motet.core.bundles import installed_commands

    bundle_root, bundle_id, context = skill
    calls, _answer = runs
    (bundle_root / "config" / "exec.yaml").write_text(
        "base_image_stack: python-minimal\nrequirements_path: exec/requirements.txt\n", encoding="utf-8")
    pinned = "localhost:5050/motet-bundle-exec-demo@sha256:" + "b" * 64
    asked: List[Any] = []

    def _catalog(redis_client: Any, tenant_id: str, bundle: str) -> Dict[str, Any]:
        asked.append((tenant_id, bundle))
        return {"bundle_id": bundle, "exec": {"base_image_stack": "python-minimal", "oci_image_ref": pinned}}

    monkeypatch.setattr(installed_commands, "installed_bundle_catalog", _catalog)
    context()
    out = skill_shell.run({"command": "python3 -c 'import pypdf'"})
    ws = calls[0]["workspace"]
    assert asked == [("tenant-a", bundle_id)]
    assert (ws.image_stack, ws.oci_image_ref) == ("python-minimal", pinned)
    assert out["result"]["runtime_resolution"] == {
        "source": "config/exec.yaml:base_image_stack", "image_stack": "python-minimal", "runtime_capabilities": [],
        "oci_image_ref": pinned, "image": "bundle"}


def test_a_bundle_with_no_exec_image_runs_the_stacks_image(skill, runs, monkeypatch) -> None:
    from motet.core.bundles import installed_commands

    bundle_root, _bundle_id, context = skill
    calls, _answer = runs
    (bundle_root / "config" / "exec.yaml").write_text("base_image_stack: python-minimal\n", encoding="utf-8")
    monkeypatch.setattr(installed_commands, "installed_bundle_catalog", lambda *_a: {"exec": {}})
    context()
    out = skill_shell.run({"command": "true"})
    assert calls[0]["workspace"].oci_image_ref == skill_shell.pinned_image_ref("python-minimal")
    assert "image" not in out["result"]["runtime_resolution"]


def test_nothing_is_installed_at_run_time(skill, runs, monkeypatch) -> None:
    """A skill's packages come from its exec image: neither requirements_path nor bootstrap_command reaches the command."""
    bundle_root, _bundle_id, context = skill
    calls, _answer = runs
    (bundle_root / "config" / "exec.yaml").write_text(
        "base_image_stack: python-minimal\nrequirements_path: exec/requirements.txt\nbootstrap_command: echo hi\n",
        encoding="utf-8")
    (bundle_root / "exec").mkdir()
    (bundle_root / "exec" / "requirements.txt").write_text("pypdf==4.3.1\n", encoding="utf-8")
    monkeypatch.setenv("MOTET_WORKSPACE_SHELL_BOOTSTRAP_ENABLED", "true")
    context()
    out = skill_shell.run({"command": "python3 scripts/inspect.py"})
    assert calls[0]["argv"] == ["bash", "--norc", "-c", "python3 scripts/inspect.py"]
    assert not any(f.path.endswith("requirements.txt") for f in calls[0]["input_files"])
    assert not {"requirements_path", "setup", "bootstrap"} & set(out["result"])


def test_a_failed_command_is_marked_failed_and_keeps_no_outputs(skill, runs) -> None:
    *_, context = skill
    calls, answer = runs
    answer["result"] = ExecutionResult(exit_code=2, stderr="bad args", backend="workspace-seat")
    ctx = context()
    out = skill_shell.run({"command": "python3 scripts/inspect.py", "output_paths": ["out.json"]})
    assert out["result"]["process_status"] == "failed" and out["result"]["returncode"] == 2
    assert out["result"]["output_capture_skipped"] == "command did not succeed" and ctx.artifact_store.puts == []


def test_files_the_command_wrote_and_did_not_keep_are_named_last(skill, runs) -> None:
    *_, context = skill
    calls, answer = runs
    answer["result"] = ExecutionResult(
        exit_code=0, backend="workspace-seat",
        written_files=["/scratch/skills/pdf/Motet.pptx", "/scratch/fields.json", "/scratch/skills/pdf/deck.py"],
    )
    context()
    out = skill_shell.run({"command": "python3 deck.py", "output_paths": ["/scratch/fields.json"]})
    payload = out["result"]
    assert calls[0]["list_written"] is True
    assert payload["unkept_files"] == ["/scratch/skills/pdf/Motet.pptx", "/scratch/skills/pdf/deck.py"]
    assert payload["unkept_note"] == shell_common.UNKEPT_NOTE and "unkept_files_truncated" not in payload
    assert list(payload)[-2:] == ["unkept_files", "unkept_note"]  # the shells' results are clipped from the head
    assert shell_common.shell_observation("skill_shell")(out) == "skill_shell(process_status=succeeded, rc=0, outputs=1, unkept=2)"


def test_a_fresh_workspace_says_its_unkept_files_are_gone(skill, runs) -> None:
    *_, context = skill
    _calls, answer = runs
    answer["result"] = ExecutionResult(exit_code=0, backend="workspace-seat", written_files=["/scratch/out.csv"],
                                       written_truncated=True)
    context()
    payload = skill_shell.run({"command": "python3 make.py", "workspace": "fresh"})["result"]
    assert payload["unkept_files"] == ["/scratch/out.csv"] and payload["unkept_files_truncated"] is True
    assert payload["unkept_note"] == shell_common.UNKEPT_FRESH_NOTE


def test_a_failed_command_or_a_seat_that_lists_nothing_names_no_unkept_files(skill, runs) -> None:
    *_, context = skill
    _calls, answer = runs
    context()
    answer["result"] = ExecutionResult(exit_code=1, backend="workspace-seat", written_files=["/scratch/half.pptx"])
    assert "unkept_files" not in skill_shell.run({"command": "python3 make.py"})["result"]
    answer["result"] = ExecutionResult(exit_code=0, backend="workspace-seat")
    assert "unkept_files" not in skill_shell.run({"command": "python3 make.py"})["result"]
