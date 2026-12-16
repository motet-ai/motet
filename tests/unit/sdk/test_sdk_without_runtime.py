"""
Motet - SDK Without The Runtime Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``pip install "motet-sdk[cli]"`` without the Motet runtime must give a
    working ``motet``. A fresh interpreter whose import system refuses
    ``motet`` and every ``motet.*`` module imports every module of
    ``motet_sdk.cli`` and ``motet_sdk.bundle_build``, builds the CLI's
    command tree, runs ``--version`` and ``bundle init``, and runs the SDK's
    contract checks on the scaffold. A static scan of the SDK's source finds
    no import of the runtime at all, lazy or not.

Dependencies:
    - subprocess: a clean interpreter per run
    - ast: the static scan of motet-sdk/src

Usage:
    pytest tests/unit/sdk/test_sdk_without_runtime.py -q

Notes:
    - The child interpreter puts this checkout's ``motet-sdk/src`` first on
      ``sys.path`` and drops the repository root, so the SDK under test is
      this tree's and the runtime cannot come from the working directory.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]
SDK_SRC = REPO / "motet-sdk" / "src"

_CHILD = textwrap.dedent(
    """
    import importlib, importlib.abc, json, pkgutil, sys, tempfile
    from pathlib import Path

    class _NoRuntime(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path, target=None):
            if name == "motet" or name.startswith("motet."):
                raise ModuleNotFoundError(f"No module named {name!r}", name=name)
            return None

    sys.meta_path.insert(0, _NoRuntime())
    sys.path[:] = [sys.argv[1]] + [p for p in sys.path if p and Path(p).resolve() != Path(sys.argv[2]).resolve()]

    imported, failed = [], {}
    for package in ("motet_sdk.cli", "motet_sdk.bundle_build"):
        root = importlib.import_module(package)
        for info in pkgutil.walk_packages(root.__path__, prefix=package + "."):
            try:
                importlib.import_module(info.name)
                imported.append(info.name)
            except Exception as exc:
                failed[info.name] = f"{type(exc).__name__}: {exc}"

    from click.testing import CliRunner
    from motet_sdk.cli import main_group

    version = CliRunner().invoke(main_group, ["--version"])
    with tempfile.TemporaryDirectory() as tmp:
        init = CliRunner().invoke(main_group, ["bundle", "init", str(Path(tmp) / "fresh")])
        from motet_sdk.bundle_build.check import bundle_files
        from motet_sdk.bundle_build.contract import contract_errors

        errors = contract_errors(bundle_files(Path(tmp) / "fresh"))
    print(json.dumps({
        "imported": imported, "failed": failed,
        "runtime_loaded": sorted(m for m in sys.modules if m == "motet" or m.startswith("motet.")),
        "version": [version.exit_code, version.output], "init": [init.exit_code, init.output],
        "contract_errors": errors, "groups": sorted(main_group.commands),
        "sdk_file": importlib.import_module("motet_sdk").__file__,
    }))
    """
)


def _run_child() -> dict:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    ran = subprocess.run(
        [sys.executable, "-I", "-c", _CHILD, str(SDK_SRC), str(REPO)],
        capture_output=True, text=True, timeout=120, env=env, cwd=str(SDK_SRC),
    )
    assert ran.returncode == 0, ran.stderr[-4000:]
    return json.loads(ran.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def child() -> dict:
    return _run_child()


def test_every_cli_and_bundle_build_module_imports_without_the_runtime(child: dict) -> None:
    assert child["failed"] == {}
    assert "motet_sdk.cli.service_accounts" in child["imported"]
    assert "motet_sdk.cli.traces" in child["imported"]
    assert "motet_sdk.bundle_build.check" in child["imported"]
    assert child["runtime_loaded"] == []
    assert Path(child["sdk_file"]).resolve().is_relative_to(SDK_SRC.resolve())


def test_the_cli_runs_and_scaffolds_without_the_runtime(child: dict) -> None:
    code, output = child["version"]
    assert code == 0 and "motet" in output
    code, output = child["init"]
    assert code == 0, output
    assert child["contract_errors"] == []
    assert {"bundle", "service-account", "traces", "tools", "command"} <= set(child["groups"])


def _runtime_imports(path: Path) -> list:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [f"{path}:{node.lineno} import {a.name}" for a in node.names
                      if a.name == "motet" or a.name.startswith("motet.")]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module and (
                node.module == "motet" or node.module.startswith("motet.")):
            found.append(f"{path}:{node.lineno} from {node.module}")
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) in (
                "import_module", "__import__") and node.args and isinstance(node.args[0], ast.Constant) \
                and str(node.args[0].value).split(".")[0] == "motet":
            found.append(f"{path}:{node.lineno} import_module({node.args[0].value!r})")
    return found


def test_no_sdk_module_imports_the_runtime() -> None:
    found = [hit for path in sorted(SDK_SRC.rglob("*.py")) for hit in _runtime_imports(path)]
    assert found == []
