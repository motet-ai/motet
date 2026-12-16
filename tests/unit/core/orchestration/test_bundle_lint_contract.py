"""
Motet - Bundle lint: the bundle contract

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Unit tests for the lint rules that keep bundle code on the SDK: an
    import of the runtime package is an error, ``motet.redis`` on the
    context is an error, and the example bundles pass both.

Dependencies:
    - motet.core.bundles.bundle_lint: _lint_python_file

Usage:
    pytest tests/unit/core/orchestration/test_bundle_lint_contract.py -q

Notes:
    - The rules read the AST, so a name in a comment or a string is not a
      finding.
"""

from __future__ import annotations

from pathlib import Path
from typing import List

import pytest

from motet.core.bundles.bundle_lint import _lint_python_file

ROOT = Path(__file__).resolve().parents[4]
EXAMPLE_BUNDLES = ROOT / "motet-sdk" / "examples" / "bundles"


def _errors(source: str) -> List[str]:
    return [e.message for e in _lint_python_file("commands/x.py", source) if e.severity == "error"]


@pytest.mark.parametrize(
    "line",
    [
        "import motet",
        "import motet.core.commands",
        "from motet import motet",
        "from motet.core.commands.builtin.schedule import ScheduleCommand",
        "def f():\n    from motet.core.config import Config\n",
    ],
)
def test_a_runtime_import_is_an_error(line: str) -> None:
    assert any("Import of the Motet runtime" in m for m in _errors(line))


@pytest.mark.parametrize(
    "line",
    [
        "import motet_sdk",
        "from motet_sdk import motet, MotetContext",
        "from motet_sdk.testing import MockMotetContext",
        "from . import motet_helpers",
        "from .motet import thing",
        "import motetlike",
    ],
)
def test_the_sdk_and_a_bundles_own_modules_are_not_runtime_imports(line: str) -> None:
    assert not any("Import of the Motet runtime" in m for m in _errors(line))


@pytest.mark.parametrize(
    "line",
    [
        "x = motet.redis.get('k')",
        "r = ctx.redis",
        "r = context.redis",
        "r = get_motet_context().redis",
        "r = getattr(motet, 'redis', None)",
        "r = getattr(ctx, 'redis')",
    ],
)
def test_context_redis_is_an_error(line: str) -> None:
    assert any("motet.redis is not part of the bundle contract" in m for m in _errors(line))


@pytest.mark.parametrize(
    "line",
    [
        "import redis\nclient = redis.Redis()",
        "r = self.redis",
        "r = settings.redis",
        "# motet.redis was here",
        "note = 'use motet.redis'",
        "v = motet.state.get('k')",
    ],
)
def test_other_redis_names_are_not_findings(line: str) -> None:
    assert not any("motet.redis is not part of the bundle contract" in m for m in _errors(line))


def test_the_concurrency_hints_name_the_sdk() -> None:
    findings = _lint_python_file("commands/x.py", "import threading\nlock = threading.Lock()\n")

    hints = [e.message for e in findings if "Pool-incompatible" in e.message]
    assert hints and all("motet_sdk" in m and "motet.core" not in m for m in hints)


def test_the_example_bundles_keep_the_contract() -> None:
    findings = []
    for path in sorted(EXAMPLE_BUNDLES.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        for error in _lint_python_file(str(path.relative_to(EXAMPLE_BUNDLES)), path.read_text(encoding="utf-8")):
            if "Import of the Motet runtime" in error.message or "motet.redis" in error.message:
                findings.append(f"{error.file}:{error.line} {error.message}")

    assert findings == []


def test_depends_on_names_other_bundles_by_slug() -> None:
    from motet.core.bundles.bundle_lint import _lint_manifest_depends_on
    from motet.core.bundles.bundle_catalog import declared_dependencies

    def _files(depends_on: str) -> dict:
        return {"manifest.yaml": f"format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '1.0.0'\n{depends_on}".encode()}

    assert _lint_manifest_depends_on(_files("depends_on:\n  - crm\n  - Billing\n")) == []
    assert declared_dependencies(_files("depends_on:\n  - crm\n  - Billing\n  - crm\n")) == ["crm", "billing"]
    assert declared_dependencies(_files("")) == []
    problems = [e.message for e in _lint_manifest_depends_on(_files("depends_on:\n  - sales\n  - 'a.b'\n"))]
    assert any("names the bundle itself" in p for p in problems) and any("not a bundle name" in p for p in problems)
    assert [e.message for e in _lint_manifest_depends_on(_files("depends_on: crm\n"))] == ["depends_on is a list of bundle names"]
