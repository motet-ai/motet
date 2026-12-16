"""
Motet - Bundle Image Bytecode Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    Holds a Python bundle's image to precompiled bytecode. The SDK's recipe
    (``motet_sdk/bundle_build/bundle.Dockerfile``) installs the bundle's
    packages into ``/opt/bundle`` with pip, which writes timestamp-based
    ``.pyc`` files (valid only while every source keeps its modification
    time); ``python_bytecode.py`` from the build context rewrites them as
    unchecked-hash bytecode on the base's own interpreter in the RUN that
    installs them, and the image stage checks them and that importing the
    SDK's host compiles nothing. These tests read the recipe, check the
    script reaches every build context and the content key, and run the
    script on a prefix laid out as pip leaves it.

Dependencies:
    - pytest
    - motet_sdk.bundle_build: the recipe, its context and its content key
    - motet_sdk/bundle_build/python_bytecode.py: run as a subprocess

Usage:
    pytest tests/unit/sdk/test_bundle_bytecode.py -q

Notes:
    - The recipe parse joins continuation lines and drops comments.
    - The script runs with ``--only-trees`` here, so a developer's own
      interpreter is never part of what is compiled or checked.
"""

from __future__ import annotations

import os
import py_compile
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

from motet_sdk import bundle_build

SCRIPT = bundle_build.BYTECODE_SCRIPT


def _stages(text: str) -> Dict[str, List[str]]:
    stages: Dict[str, List[str]] = {}
    current, name = "", ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        current = f"{current} {line}" if current else line
        if current.endswith("\\"):
            current = current[:-1].rstrip()
            continue
        if current.startswith("FROM "):
            name = current.split()[-1]
            stages[name] = []
        elif name:
            stages[name].append(current)
        current = ""
    return stages


def test_the_recipe_compiles_the_packages_where_it_installs_them_and_checks_them() -> None:
    recipe = _stages(bundle_build.BUNDLE_DOCKERFILE.read_text())
    resolve, image = recipe["bundle-resolve"], recipe[bundle_build.BUNDLE_TARGET]
    assert any(line.startswith("COPY ") and " python_bytecode.py " in line for line in resolve)
    (install,) = [line for line in resolve if "build_bundle_env.py --tools" in line]
    compile_step = "python3 /work/python_bytecode.py compile --only-trees /opt/bundle"
    assert compile_step in install and install.index(compile_step) > install.index("build_bundle_env.py --tools")
    (check,) = [line for line in image if "python_bytecode.py check" in line]
    assert "--mount=type=bind,source=python_bytecode.py" in check
    assert "--tree /opt/bundle --sys-path /opt/bundle motet_sdk.process.host motet_sdk.process.init" in check
    # Without --only-trees: the base's own library is held to its bytecode too.
    assert "--only-trees" not in check
    copies = [i for i, line in enumerate(image) if line.startswith("COPY --from=bundle-resolve")]
    assert copies and image.index(check) > max(copies)


def test_the_script_reaches_the_context_and_the_key(tmp_path: Path) -> None:
    assert SCRIPT.name == "python_bytecode.py" and SCRIPT.parent == bundle_build.BUILD_DIR
    assert SCRIPT in bundle_build.CONTEXT_FILES and SCRIPT in bundle_build.TOOLING_FILES
    bundle_build.write_context(tmp_path, b"")
    assert (tmp_path / SCRIPT.name).read_bytes() == SCRIPT.read_bytes()


def test_the_script_is_standard_library_only_and_runs_as_a_file() -> None:
    """The recipe runs it on an interpreter with nothing installed; nothing in the SDK imports it."""
    source = SCRIPT.read_text()
    imports = {line.split()[1].split(".")[0] for line in source.splitlines()
               if line.startswith(("import ", "from ")) and not line.startswith("from __future__")}
    assert imports <= set(sys.stdlib_module_names), imports - set(sys.stdlib_module_names)
    package = bundle_build.BUILD_DIR.parent
    for path in package.rglob("*.py"):
        if path != SCRIPT:
            assert "import python_bytecode" not in path.read_text() and \
                "bundle_build.python_bytecode" not in path.read_text(), path


def _run(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("PYTHONPYCACHEPREFIX", None)
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=120)


def test_pips_timestamp_bytecode_is_rewritten_unchecked(tmp_path: Path) -> None:
    """A prefix as ``pip install --target`` leaves it: timestamp .pyc beside every source."""
    prefix = tmp_path / "bundle"
    (prefix / "pkg").mkdir(parents=True)
    (prefix / "pkg" / "__init__.py").write_text("")
    (prefix / "pkg" / "mod.py").write_text("VALUE = 1\n")
    for source in (prefix / "pkg").glob("*.py"):
        py_compile.compile(str(source), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    check = ("check", "--only-trees", "--tree", str(prefix), "--sys-path", str(prefix), "pkg.mod")

    before = _run(*check, cwd=tmp_path)
    assert before.returncode == 1 and "not-unchecked-hash" in before.stderr, before.stderr
    compiled = _run("compile", "--only-trees", str(prefix), cwd=tmp_path)
    assert compiled.returncode == 0 and "2 written" in compiled.stdout, compiled.stdout + compiled.stderr
    after = _run(*check, cwd=tmp_path)
    assert after.returncode == 0, after.stdout + after.stderr
    # Unchecked-hash bytecode does not care when the source was written: a copy that loses times keeps it valid.
    os.utime(prefix / "pkg" / "mod.py", (0, 0))
    assert _run(*check, cwd=tmp_path).returncode == 0
