"""
Motet - Runtime code does not name the hosting CLI (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    ``motet-host`` lives under ``hosting/``, which a published snapshot
    leaves out; the runtime's file headers and strings ship. A runtime file
    describes the step ("after the seat roll", "before new goldens are
    cut"), not the private command that runs it. The snapshot smoke test
    reads only Markdown, so this holds the Python.

Dependencies:
    - git ls-files (the tracked runtime files)

Usage:
    pytest tests/unit/docs/test_runtime_names_no_hosting_cli.py -q
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests.fixtures.repo_git import require_repo_git

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]


def test_no_runtime_python_file_names_motet_host() -> None:
    require_repo_git()  # the files are the ones git tracks
    files = subprocess.run(["git", "ls-files", "motet/*.py", "motet-sdk/src/*.py"], cwd=REPO,
                           capture_output=True, text=True, check=True).stdout.split()
    assert files, "git ls-files found no runtime files"
    naming = [f for f in files if "motet-host" in (REPO / f).read_text(encoding="utf-8")]
    assert naming == []
