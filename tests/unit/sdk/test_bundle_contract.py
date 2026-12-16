"""
Motet - Bundle Contract, Scaffold And Tool Schema Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    The local checks refuse what publish (or the bundle process importing the
    bundle) refuses: ``motet_sdk.bundle_build.contract`` finds a name that is
    not in ``motet_sdk``, a ``@motet.tool`` without a description, and a
    manifest without ``name`` or ``version`` or with a name publish rejects;
    ``bundle lint`` fails on each. The manifest schema takes every shape of
    the ``events`` permission that the permission parser does. ``bundle init`` scaffolds a hosted bundle
    with permissions, an example command and tool, and tests, which passes
    the contract, ``bundle check --no-build`` and its own tests; check prints
    each event handler and what the platform would refuse about it. A tool's
    ``schema=`` model validates the call's parameters before the function
    runs, in ``LocalRuntime``, in the bundle process host and in the runtime's
    tool registry, with one message.

Dependencies:
    - motet_sdk.bundle_build.contract / check: the checks
    - motet_sdk.cli.bundle: init and lint through click
    - motet_sdk.local_runtime / motet_sdk.process.host: where a tool runs

Usage:
    pytest tests/unit/sdk/test_bundle_contract.py -q
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Dict

import pytest
from click.testing import CliRunner

from motet_sdk.bundle_build import check
from motet_sdk.bundle_build.contract import contract_errors
from motet_sdk.cli.bundle import bundle_group

pytestmark = pytest.mark.unit

MANIFEST = b"format_version: '1'\ntype: tools\nnamespace: notes\nname: notes\nversion: '0.1.0'\npermissions: {}\n"
GOOD_TOOL = b'''from typing import Any, Dict
from pydantic import BaseModel, Field
from motet_sdk import motet
from motet_sdk.testing import MockMotetContext


class P(BaseModel):
    """Params."""
    text: str = Field(..., description="Text")


@motet.tool(description="Upper-case text", schema=P)
def shout(params: Dict[str, Any]) -> Dict[str, Any]:
    """Shout."""
    return {"text": params["text"].upper()}
'''


def _messages(files: Dict[str, bytes]) -> list:
    return [f"{e['file']}:{e['line']} {e['message']}" for e in contract_errors(files)]


def test_a_correct_bundle_has_no_contract_findings() -> None:
    assert _messages({"manifest.yaml": MANIFEST, "tools/shout.py": GOOD_TOOL}) == []


def test_an_import_the_sdk_does_not_have_is_named_with_the_fix() -> None:
    files = {"manifest.yaml": MANIFEST, "tools/shout.py": b"from motet_sdk import tool, motet\nimport motet_sdk.nope\n"}
    found = _messages(files)
    assert len(found) == 2
    assert found[0].startswith("tools/shout.py:1 cannot import 'tool' from 'motet_sdk'")
    assert "@motet.tool(description=...)" in found[0]
    assert found[1] == "tools/shout.py:2 No module 'motet_sdk.nope' in motet-sdk " + found[1].split("motet-sdk ")[-1]


def test_a_misspelt_sdk_name_gets_a_suggestion() -> None:
    found = _messages({"manifest.yaml": MANIFEST, "commands/a.py": b"from motet_sdk import MockMotetContxt\n"})
    assert "did you mean" in found[0] and "MockMotetContext" in found[0]


def test_a_tool_without_a_description_is_refused() -> None:
    no_description = b"from motet_sdk import motet\n\n@motet.tool(name='x', schema=None)\ndef x(params):\n    return {}\n"
    bare = b"from motet_sdk import motet\n\n@motet.tool\ndef y(params):\n    return {}\n"
    empty = b"from motet_sdk import motet\n\n@motet.tool('  ')\ndef z(params):\n    return {}\n"
    found = _messages({"manifest.yaml": MANIFEST, "tools/a.py": no_description, "tools/b.py": bare, "tools/c.py": empty})
    assert [f.split(" ", 1)[0] for f in found] == ["tools/a.py:3", "tools/b.py:3", "tools/c.py:3"]
    assert "has no description" in found[0] and "must be called" in found[1] and "is empty" in found[2]


def test_routing_keywords_on_a_bundle_command_are_refused_in_the_sdk_and_the_platform_lint() -> None:
    """A bundle's commands run on its own seat; the decorator takes no routing keywords, and both linters say so."""
    from motet.core.bundles.bundle_lint import _lint_python_file
    from motet_sdk import motet
    from motet_sdk.bundle_build.contract import BUNDLE_ROUTING_RULE, ROUTING_KEYWORDS

    source = (b"from motet_sdk import motet\n\n"
              b"@motet.command(timeout_seconds=5,\n"
              b"               preferred_pool_type=None)\n"
              b"def run(data, motet):\n    \"\"\"Run.\"\"\"\n    return {}\n\n"
              b"@motet.command(timeout_seconds=5)\ndef fine(data, motet):\n    \"\"\"Fine.\"\"\"\n    return {}\n")
    found = _messages({"manifest.yaml": MANIFEST, "commands/run.py": source})
    assert [f.split(" ", 1)[0] for f in found] == ["commands/run.py:4"]
    assert "preferred_pool_type=...) is not allowed" in found[0] and BUNDLE_ROUTING_RULE in found[0]

    platform = [e for e in _lint_python_file("commands/run.py", source.decode()) if e.severity == "error"]
    assert [(e.line, e.message) for e in platform] == [(int(f.split(":")[1].split(" ")[0]), f.split(" ", 1)[1])
                                                         for f in found]
    for keyword in ROUTING_KEYWORDS:
        with pytest.raises(TypeError, match=keyword):
            motet.command(**{keyword: []})


@pytest.mark.parametrize(
    "manifest, expected",
    [
        (b"format_version: '1'\ndescription: x\n", "name: Field required; version: Field required"),
        (b"format_version: '1'\ntype: tools\nnamespace: notes\nname: notes\n", "version: Field required"),
        (b"format_version: '1'\ntype: tools\nnamespace: My_Notes\nname: My_Notes\nversion: '1'\n", "must be lowercase letters, digits and hyphens"),
        (b"- not\n- a mapping\n", "must be a mapping"),
    ],
)
def test_the_manifest_is_read_with_the_sdk_schema(manifest: bytes, expected: str) -> None:
    found = _messages({"manifest.yaml": manifest})
    assert any(expected in f for f in found), found


@pytest.mark.parametrize(
    "events",
    [
        b"none",
        b"publish_observe",
        b"true",
        b"{observe: ['core.tool_execution_*'], observe_scope: tenant}",
        b"{publish: true, observe: true, publishes: [{kind: order_placed, schema: schemas/order_placed.json}]}",
    ],
)
def test_the_manifest_schema_takes_every_events_shape_the_permissions_do(events: bytes) -> None:
    manifest = b"format_version: '1'\ntype: app\nnamespace: notes\nname: notes\nversion: '0.1.0'\npermissions:\n  events: " + events + b"\n"
    assert _messages({"manifest.yaml": manifest}) == []


def test_the_manifest_schema_refuses_an_unknown_events_key() -> None:
    manifest = b"format_version: '1'\ntype: tools\nnamespace: notes\nname: notes\nversion: '0.1.0'\npermissions:\n  events: {observe: true, scope: tenant}\n"
    assert any("permissions.events" in f for f in _messages({"manifest.yaml": manifest}))


def test_bundle_lint_fails_on_contract_findings_and_prints_them_as_json(tmp_path: Path,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check, "_platform_lint", lambda files, image=None: {
        "name": "lint", "ok": True, "where": "stub", "errors": []})
    (tmp_path / "tools").mkdir()
    (tmp_path / "manifest.yaml").write_bytes(b"format_version: '1'\ndescription: no name\n")
    (tmp_path / "tools" / "shout.py").write_bytes(b"from motet_sdk import tool\n")
    text = CliRunner().invoke(bundle_group, ["lint", str(tmp_path)])
    assert text.exit_code == 1
    assert "cannot import 'tool'" in text.output and "name: Field required" in text.output
    as_json = CliRunner().invoke(bundle_group, ["lint", str(tmp_path), "--json"])
    assert as_json.exit_code == 1
    report = json.loads(as_json.output)
    messages = [e["message"] for e in report["errors"]]
    assert report["ok"] is False and any("cannot import 'tool'" in m for m in messages)
    assert any("name: Field required" in m for m in messages)


# --- bundle init (the scaffold) ---


@pytest.fixture()
def scaffold(tmp_path: Path) -> Path:
    root = tmp_path / "my-notes"
    result = CliRunner().invoke(bundle_group, ["init", str(root), "--description", 'Notes "and" more'])
    assert result.exit_code == 0, result.output
    return root


def test_init_scaffolds_a_hosted_bundle_with_permissions_examples_and_tests(scaffold: Path) -> None:
    import yaml

    files = check.bundle_files(scaffold)
    assert {"manifest.yaml", "config/exec.yaml", "worker/requirements.txt", "commands/hello.py", "tools/shout.py",
            "tests/test_hello.py"} <= set(files)
    manifest = yaml.safe_load(files["manifest.yaml"])
    assert manifest["name"] == "my-notes" and manifest["permissions"] == {}
    assert check.hosted_requirements(files) == "worker/requirements.txt"
    assert contract_errors(files) == []


def test_the_scaffold_passes_check_without_a_build(scaffold: Path) -> None:
    report = check.run_check(scaffold, check.bundle_files(scaffold), build=False)
    assert report["ok"], report
    assert report["hosted"] is True


def test_the_scaffolds_own_tests_pass(scaffold: Path) -> None:
    import motet_sdk

    env = {**os.environ, "PYTHONPATH": str(Path(motet_sdk.__file__).resolve().parents[1])}
    ran = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(scaffold / "tests")],
                         capture_output=True, text=True, timeout=120, cwd=str(scaffold), env=env)
    assert ran.returncode == 0, ran.stdout[-3000:] + ran.stderr[-3000:]
    assert "2 passed" in ran.stdout


@pytest.mark.parametrize("kind, part", [("skills", "skills/hello/SKILL.md"), ("app", "agents/agents.yaml")])
def test_init_scaffolds_each_type_under_its_namespace(tmp_path: Path, kind: str, part: str) -> None:
    import yaml

    root = tmp_path / "sales-extra"
    result = CliRunner().invoke(bundle_group, ["init", str(root), "--type", kind, "--namespace", "sales"])
    assert result.exit_code == 0, result.output
    files = check.bundle_files(root)
    manifest = yaml.safe_load(files["manifest.yaml"])
    assert (manifest["type"], manifest["namespace"], manifest["name"]) == (kind, "sales", "sales-extra")
    assert part in files and "commands/hello.py" not in files
    assert contract_errors(files) == []


def test_init_refuses_a_reserved_namespace(tmp_path: Path) -> None:
    result = CliRunner().invoke(bundle_group, ["init", str(tmp_path / "x"), "--namespace", "core"])
    assert result.exit_code != 0 and "reserved" in result.output


def test_check_prints_each_handler_and_what_the_platform_would_refuse(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    (root / "commands").mkdir(parents=True)
    (root / "manifest.yaml").write_bytes(MANIFEST)
    (root / "commands" / "watch.py").write_text(
        "from motet_sdk import MotetContext, motet\n"
        "from motet_sdk.events import CommandFailed, EventBatch\n\n\n"
        "@motet.on(\"core.tool_execution_failed\")\n"
        "def on_fail(events: EventBatch[CommandFailed], motet: MotetContext) -> None:\n"
        "    return None\n"
    )
    result = CliRunner().invoke(bundle_group, ["check", str(root), "--no-build"])
    assert "❌ handlers: notes.on_fail" in result.output, result.output
    assert "events: observe" in result.output.split("❌ handlers:", 1)[1], result.output


def test_init_refuses_a_name_publish_would_refuse(tmp_path: Path) -> None:
    result = CliRunner().invoke(bundle_group, ["init", str(tmp_path / "x"), "--name", "Bad.Name"])
    assert result.exit_code == 1 and "lowercase letters, digits and hyphens" in result.output
    assert not (tmp_path / "x").exists()


def test_init_derives_a_valid_name_from_the_directory(tmp_path: Path) -> None:
    result = CliRunner().invoke(bundle_group, ["init", str(tmp_path / "My_Notes Bundle")])
    assert result.exit_code == 0, result.output
    assert "name: my-notes-bundle" in result.output


# --- a tool's schema= model ---


def test_checked_params_validates_and_fills_defaults() -> None:
    from pydantic import BaseModel

    from motet_sdk.motet_namespace import ToolInputError, ToolSpec

    class Params(BaseModel):
        """Params."""

        text: str
        times: int = 1

    spec = ToolSpec(name="b.t", function=lambda p: p, description="d", schema=Params, category="general")
    assert spec.checked_params({"text": "hi"}) == {"text": "hi", "times": 1}
    with pytest.raises(ToolInputError, match=r"tool 'b.t' input does not match Params: text: Field required"):
        spec.checked_params({})
    with pytest.raises(ToolInputError, match=r"times: Input should be a valid integer"):
        spec.checked_params({"text": "x", "times": "many"})
    untyped = ToolSpec(name="b.u", function=lambda p: p, description="d", schema=None, category="general")
    assert untyped.checked_params({"anything": 1}) == {"anything": 1}


def test_local_runtime_refuses_a_tool_call_its_schema_rejects(scaffold: Path) -> None:
    from motet_sdk.testing import LocalRuntime

    with LocalRuntime(scaffold, launcher="in-process", fresh=True) as rt:
        ok = rt.call("shout", {"text": "hi"}, kind="tool")
        missing = rt.call("shout", {}, kind="tool")
    assert ok.ok and ok.data["text"] == "HI"
    assert not missing.ok
    assert "ToolInputError" in missing.error["message"] and "text: Field required" in missing.error["message"]


def test_the_process_host_validates_before_the_tool_runs() -> None:
    from pydantic import BaseModel

    from motet_sdk import motet_namespace
    from motet_sdk.motet_namespace import ToolInputError
    from motet_sdk.process.host import Host

    class Params(BaseModel):
        """Params."""

        text: str

    ran: list = []
    with motet_namespace.active_namespace("schema-host"):
        motet_namespace.motet.tool(description="Echo", schema=Params)(lambda params: ran.append(params) or params)
    name = next(n for n in motet_namespace.registered_tools() if n.startswith("schema-host."))
    try:
        fake_host = SimpleNamespace(bundle_id="schema-host")
        assert Host._invoke(fake_host, "tool", name, {"text": "a"}, None) == {"text": "a"}
        with pytest.raises(ToolInputError, match="text: Field required"):
            Host._invoke(fake_host, "tool", name, {}, None)
        assert ran == [{"text": "a"}]
    finally:
        motet_namespace.clear_registrations("schema-host")


def test_the_runtime_registry_reports_a_mismatch_as_the_sdk_does() -> None:
    from pydantic import BaseModel

    from motet.core.tools.registry import ToolRegistry

    class Params(BaseModel):
        """Params."""

        text: str

    reg = ToolRegistry()
    reg.register("notes.shout", description="Shout", func=lambda p: {"status": "success", **p}, tool_schema=Params)
    assert reg.execute("notes.shout", {}) == {
        "status": "validation_error",
        "error": "tool 'notes.shout' input does not match Params: text: Field required",
    }
    assert reg.execute("notes.shout", {"text": "hi"})["text"] == "hi"
