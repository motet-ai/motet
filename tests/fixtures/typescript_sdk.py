"""
Motet - The TypeScript SDK for tests: Node, its locked dev dependencies, a linked package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    What a test that runs the TypeScript SDK (``motet-sdk/typescript``,
    npm ``@motet/sdk``) needs: a Node new enough to run ``.ts`` files
    (22.18), the package's locked dev dependencies (Zod for the host, the
    type checker), installed by ``npm ci`` once at a time under a lock file
    so parallel test workers share one install, and a bundle's
    ``node_modules/@motet/sdk`` linked to the package as npm links a
    ``file:`` dependency.

Dependencies:
    - node / npm on the PATH; a test that needs them skips without them

Usage:
    from tests.fixtures.typescript_sdk import PACKAGE, link_sdk, require_packages

    node = require_packages()                  # skips the test without Node 22.18 or the dev dependencies
    link_sdk(tmp_path / "packages")            # packages/node_modules/@motet/sdk -> motet-sdk/typescript

Notes:
    - The install writes ``motet-sdk/typescript/node_modules`` (ignored by
      git) and runs with ``--prefer-offline``, so a warm npm cache needs no
      network.
"""

from __future__ import annotations

import fcntl
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional, Tuple

import pytest

REPO = Path(__file__).resolve().parents[2]
PACKAGE = REPO / "motet-sdk" / "typescript"
MIN_NODE = (22, 18)


def node_version() -> Optional[Tuple[int, int]]:
    """The PATH's Node as (major, minor), or None when there is none."""
    node = shutil.which("node")
    if node is None:
        return None
    out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    match = re.match(r"v(\d+)\.(\d+)", out)
    return (int(match.group(1)), int(match.group(2))) if match else None


def require_node() -> str:
    """The PATH's Node; skips the test when it cannot run ``.ts`` files."""
    version = node_version()
    if version is None or version < MIN_NODE:
        pytest.skip(f"needs Node {MIN_NODE[0]}.{MIN_NODE[1]}+ on the PATH to run .ts files (found {version})")
    return str(shutil.which("node"))


def require_packages() -> str:
    """Node, with the package's locked dev dependencies installed (one ``npm ci`` at a time)."""
    node = require_node()
    npm = shutil.which("npm")
    if npm is None:
        pytest.skip("needs npm to install the locked dev dependencies")
    with open(PACKAGE / ".npm-install.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (PACKAGE / "node_modules" / ".bin" / "tsc").exists() or not (PACKAGE / "node_modules" / "zod").exists():
            installed = subprocess.run([npm, "ci", "--ignore-scripts", "--prefer-offline", "--no-audit", "--no-fund"],
                                       cwd=PACKAGE, capture_output=True, text=True, timeout=300)
            if installed.returncode != 0:
                pytest.skip(f"npm ci could not install the dev dependencies: {installed.stderr[-500:]}")
    return node


def link_sdk(directory: Path) -> Path:
    """``directory/node_modules/@motet/sdk`` linked to the package; ``directory``."""
    scope = directory / "node_modules" / "@motet"
    scope.mkdir(parents=True, exist_ok=True)
    (scope / "sdk").symlink_to(PACKAGE, target_is_directory=True)
    return directory
