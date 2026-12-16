"""
Motet - Bundle run_as tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Unit tests for the principals a bundle's code may act as: the namespace
    rule, the manifest declaration, the lint on a manifest's ``run_as``
    entries, ``motet.schedules.create(run_as=...)`` refusing a principal
    before it creates anything, and ``permissions.forget`` dropping the
    cached declaration when the bundle is unloaded.

Dependencies:
    - motet.core.bundles.run_as: the rule and the manifest reader
    - motet.core.bundles.permissions: the manifest cache and ``forget``
    - motet.core.bundles.bundle_lint: the manifest lint
    - motet.core.commands.context: MotetContext and its schedules helper

Usage:
    pytest tests/unit/bundles/test_bundle_run_as.py -q

Notes:
    - The manifest is read from ``PLUGIN_ROOT/<bundle>/manifest.yaml``; the
      tests point ``PLUGIN_ROOT`` at a temporary directory.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet.core.bundles import bundle_reload, permissions, run_as
from motet.core.bundles.bundle_lint import _lint_bundle
from motet.core.commands.context import MotetContext
from motet.core.commands.context.state import running_bundle_tool
from motet.core.commands.response_models import CommandExecutionError


@pytest.fixture
def plugin_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", tmp_path)
    permissions._declared_cache.clear()
    return tmp_path


def _write_manifest(root: Path, bundle_id: str, entries: Any) -> Path:
    import yaml

    bundle_dir = root / bundle_id
    bundle_dir.mkdir(parents=True, exist_ok=True)
    manifest: Dict[str, Any] = {"format_version": "1", "type": "tools", "namespace": bundle_id, "name": bundle_id,
                                "version": "0.1.0"}
    if entries is not None:
        manifest["run_as"] = entries
    path = bundle_dir / "manifest.yaml"
    path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return path


def test_the_namespace_is_the_bundles_name_and_names_under_it() -> None:
    assert run_as.in_namespace("app-builder", "app-builder")
    assert run_as.in_namespace("app-builder", "app-builder/web")
    assert not run_as.in_namespace("app-builder", "app-builder/")
    assert not run_as.in_namespace("app-builder", "app-builder-evil/web")
    assert not run_as.in_namespace("app-builder", "acme-user")
    assert not run_as.in_namespace("app-builder", "plan-mode/web")
    assert not run_as.in_namespace("", "app-builder")


def test_a_declared_principal_is_allowed(plugin_root: Path) -> None:
    _write_manifest(plugin_root, "app-builder", ["app-builder", "app-builder/*"])

    assert run_as.check_run_as("app-builder", "app-builder") is None
    assert run_as.check_run_as("app-builder", "app-builder/web") is None


def test_a_principal_outside_the_namespace_is_refused_whatever_the_manifest_says(plugin_root: Path) -> None:
    _write_manifest(plugin_root, "app-builder", ["acme-user", "*", "plan-mode/x", "app-builder/*"])

    assert run_as.declared_run_as("app-builder") == ("app-builder/*",)
    for principal in ("acme-user", "plan-mode/x", "service:platform", "app-builder-evil/x"):
        assert "may not act as" in (run_as.check_run_as("app-builder", principal) or "")


def test_an_undeclared_principal_is_refused(plugin_root: Path) -> None:
    _write_manifest(plugin_root, "app-builder", ["app-builder/web"])

    assert "does not declare" in (run_as.check_run_as("app-builder", "app-builder/api") or "")
    assert "does not declare" in (run_as.check_run_as("app-builder", "app-builder") or "")
    _write_manifest(plugin_root, "plan-mode", None)
    assert "does not declare" in (run_as.check_run_as("plan-mode", "plan-mode") or "")


def test_a_bundle_without_a_manifest_on_this_worker_declares_nothing(plugin_root: Path) -> None:
    assert run_as.declared_run_as("missing") == ()
    assert "is not on this worker" in (run_as.check_run_as("missing", "missing/x") or "")


def test_a_requested_principal_is_a_name_not_a_pattern(plugin_root: Path) -> None:
    _write_manifest(plugin_root, "app-builder", ["app-builder/*"])

    assert "not a principal name" in (run_as.check_run_as("app-builder", "app-builder/*") or "")
    assert "not a principal name" in (run_as.check_run_as("app-builder", "app-builder/a b") or "")
    assert "needs a principal" in (run_as.check_run_as("app-builder", "") or "")


def test_code_outside_a_bundle_may_not_run_as(plugin_root: Path) -> None:
    assert "not registered by one" in (run_as.check_run_as(None, "core/x") or "")
    assert "not registered by one" in (run_as.check_run_as("core", "core/x") or "")


def test_the_manifest_is_read_again_when_it_changes(plugin_root: Path) -> None:
    import os

    path = _write_manifest(plugin_root, "app-builder", ["app-builder/web"])
    assert run_as.check_run_as("app-builder", "app-builder/api") is not None

    _write_manifest(plugin_root, "app-builder", ["app-builder/*"])
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    assert run_as.check_run_as("app-builder", "app-builder/api") is None


def test_forget_on_unload_drops_what_run_as_read(plugin_root: Path) -> None:
    import os

    path = _write_manifest(plugin_root, "app-builder", ["app-builder/web"])
    assert run_as.declared_run_as("app-builder") == ("app-builder/web",)
    assert permissions.declared("app-builder").to_dict() == permissions.declared(None).to_dict()

    # Same mtime, new entries: the cache answers until the bundle is forgotten.
    stat = path.stat()
    _write_manifest(plugin_root, "app-builder", ["app-builder/*"])
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert run_as.declared_run_as("app-builder") == ("app-builder/web",)

    permissions.forget("app-builder")

    assert not permissions._declared_cache
    assert run_as.declared_run_as("app-builder") == ("app-builder/*",)


def _lint(manifest: str) -> List[str]:
    passed, errors = _lint_bundle({"manifest.yaml": manifest.encode("utf-8")})
    return [e.message for e in errors if e.severity == "error"]


def test_lint_accepts_principals_in_the_namespace() -> None:
    messages = _lint(
        'format_version: "1"\ntype: tools\nnamespace: app-builder\nname: app-builder\nversion: "0.1.0"\n'
        "run_as:\n  - app-builder\n  - app-builder/*\n  - app-builder/web\n"
    )

    assert [m for m in messages if "run_as" in m] == []


def test_lint_refuses_principals_outside_the_namespace() -> None:
    messages = _lint(
        'format_version: "1"\ntype: tools\nnamespace: app-builder\nname: app-builder\nversion: "0.1.0"\n'
        'run_as:\n  - acme-user\n  - "*"\n  - plan-mode/x\n  - app-builder/ok\n'
    )

    refused = [m for m in messages if "outside the bundle's namespace" in m]
    assert len(refused) == 3
    assert not any("app-builder/ok" in m for m in messages)


def test_lint_refuses_a_run_as_that_is_not_a_list() -> None:
    messages = _lint('format_version: "1"\ntype: tools\nnamespace: app-builder\nname: app-builder\nversion: "0.1.0"\nrun_as: app-builder\n')

    assert "run_as is a list of principal names" in messages


class _Recorder:
    """Stands in for motet.do: records the command it was handed."""

    def __init__(self) -> None:
        self.commands: List[Any] = []

    def __call__(self, command: Any, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        self.commands.append(command)
        return {"schedule_id": "s1"}


def _context(monkeypatch: pytest.MonkeyPatch, bundle_id: str = "app-builder") -> tuple:
    motet = MotetContext(
        task_id="t1", command_id="c1", tenant_id="acme", project_id="sales",
        principal_id="user-1", conversation_id="conv-1", bundle_id=bundle_id,
    )
    recorder = _Recorder()
    monkeypatch.setattr(motet, "do", recorder, raising=False)
    return motet, recorder


def _create(motet: MotetContext, **kwargs: Any) -> Any:
    return motet.schedules.create(
        "app-builder.index_docs", {"force": False}, "recurring",
        name="docs", interval_seconds=3600, **kwargs,
    )


def test_a_schedule_runs_as_the_caller_by_default(plugin_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    motet, recorder = _context(monkeypatch)

    _create(motet)

    assert recorder.commands[0].distributed_context.principal_id == "user-1"


def test_a_schedule_runs_as_a_declared_principal(plugin_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_manifest(plugin_root, "app-builder", ["app-builder/*"])
    motet, recorder = _context(monkeypatch)

    _create(motet, run_as="app-builder/web")

    context = recorder.commands[0].distributed_context
    assert context.principal_id == "app-builder/web"
    assert context.tenant_id == "acme"


def test_a_refused_principal_creates_nothing(plugin_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_manifest(plugin_root, "app-builder", ["app-builder/*"])
    motet, recorder = _context(monkeypatch)

    for principal in ("user-2", "plan-mode/web", "app-builder/*"):
        with pytest.raises(CommandExecutionError) as raised:
            _create(motet, run_as=principal)
        assert raised.value.error_type == "RunAsNotAllowed"
    assert recorder.commands == []


def test_a_tool_runs_as_its_own_bundles_principals(plugin_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_manifest(plugin_root, "app-builder", ["app-builder/*"])
    _write_manifest(plugin_root, "plan-mode", ["plan-mode/*"])
    # A tool runs inside core.tool_execution: the command's bundle is core.
    motet, recorder = _context(monkeypatch, bundle_id="core")

    with running_bundle_tool("plan-mode"):
        _create(motet, run_as="plan-mode/nightly")
        with pytest.raises(CommandExecutionError):
            _create(motet, run_as="app-builder/web")

    assert [c.distributed_context.principal_id for c in recorder.commands] == ["plan-mode/nightly"]
