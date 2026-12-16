"""
Motet - SDK Python Floor Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    ``motet-sdk`` promises bundle authors the Python its ``requires-python``
    names, which is older than the runtime's own. The runtime's tests run on
    the runtime's Python only, so nothing else notices SDK code that needs a
    newer one. These tests hold the SDK to its floor: the floor is the one
    recorded here, every SDK source file is valid syntax for that Python, and
    an interpreter of that version (when one is named) imports every SDK
    module.

Dependencies:
    - tomllib: reads ``motet-sdk/pyproject.toml``
    - ast: parses each source file with ``feature_version`` set to the floor
    - subprocess: the floor interpreter, when ``MOTET_SDK_FLOOR_PYTHON`` names one

Usage:
    pytest tests/unit/sdk/test_sdk_python_floor.py -q

    # with a floor interpreter that has the SDK's dependencies installed
    uv venv --python 3.11 .venv-sdk-floor
    uv pip install --python .venv-sdk-floor/bin/python "./motet-sdk[cli,link,shell]"
    MOTET_SDK_FLOOR_PYTHON=.venv-sdk-floor/bin/python pytest tests/unit/sdk/test_sdk_python_floor.py -q

Notes:
    - The syntax check runs everywhere. It finds syntax the floor lacks, not a
      standard-library name it lacks; the import check finds those at module
      level, and it runs only where ``MOTET_SDK_FLOOR_PYTHON`` is set (CI's
      unit job sets it).
    - The child interpreter imports this checkout's ``motet-sdk/src``, not an
      installed copy.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import textwrap
import tomllib
from pathlib import Path
from typing import List, Tuple

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]
SDK_ROOT = REPO / "motet-sdk"
SDK_SRC = SDK_ROOT / "src"

# The oldest Python a bundle author can install the SDK on. Raising it drops
# authors on that Python: change it here and in motet-sdk/pyproject.toml together.
SDK_FLOOR: Tuple[int, int] = (3, 11)

_CHILD = textwrap.dedent(
    """
    import importlib, json, pkgutil, sys

    sys.path.insert(0, sys.argv[1])
    import motet_sdk

    failed = {}
    for info in pkgutil.walk_packages(motet_sdk.__path__, prefix="motet_sdk."):
        try:
            importlib.import_module(info.name)
        except Exception as exc:
            failed[info.name] = f"{type(exc).__name__}: {exc}"
    print(json.dumps({"version": list(sys.version_info[:2]), "file": motet_sdk.__file__, "failed": failed}))
    """
)


def _sdk_sources() -> List[Path]:
    return sorted(path for path in SDK_SRC.rglob("*.py") if "egg-info" not in path.parts)


def test_the_sdk_declares_the_floor_this_test_holds_it_to() -> None:
    project = tomllib.loads((SDK_ROOT / "pyproject.toml").read_text())["project"]
    assert project["requires-python"] == f">={SDK_FLOOR[0]}.{SDK_FLOOR[1]}"


def test_every_sdk_source_file_is_valid_syntax_on_the_floor() -> None:
    sources = _sdk_sources()
    assert len(sources) > 50, "the SDK's source tree was not found"
    invalid = {}
    for path in sources:
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=SDK_FLOOR)
        except SyntaxError as exc:
            invalid[str(path.relative_to(REPO))] = f"line {exc.lineno}: {exc.msg}"
    assert not invalid, f"syntax newer than Python {SDK_FLOOR[0]}.{SDK_FLOOR[1]}: {invalid}"


def test_the_syntax_check_refuses_what_the_floor_lacks() -> None:
    with pytest.raises(SyntaxError):
        ast.parse("type Pair = tuple[int, int]\n", feature_version=SDK_FLOOR)


def test_the_floor_interpreter_imports_every_sdk_module() -> None:
    python = os.environ.get("MOTET_SDK_FLOOR_PYTHON", "").strip()
    if not python:
        pytest.skip("MOTET_SDK_FLOOR_PYTHON names no interpreter of the SDK's floor Python")
    env = {key: value for key, value in os.environ.items() if key not in ("PYTHONPATH", "VIRTUAL_ENV")}
    # The path is used as given: resolving it would follow a venv's link to its base interpreter.
    ran = subprocess.run([str(Path(python).absolute()), "-c", _CHILD, str(SDK_SRC)],
                         capture_output=True, text=True, timeout=120, env=env, cwd=str(SDK_ROOT))
    assert ran.returncode == 0, ran.stderr
    report = json.loads(ran.stdout.strip().splitlines()[-1])
    assert tuple(report["version"]) == SDK_FLOOR, f"{python} is Python {report['version']}, not the floor"
    assert Path(report["file"]).resolve().is_relative_to(SDK_SRC.resolve())
    assert report["failed"] == {}
