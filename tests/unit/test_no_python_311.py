"""
Motet - Nothing names Python 3.11 as what Motet runs on (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-09

Description:
    Motet's own Python, its images, its stacks and its bundle runtimes are
    CPython 3.14. This test reads every tracked file that says what Motet
    runs on or is built from (Dockerfiles and build scripts, the runtime and
    deployer code, the SDK's code, compose files and deployer templates, CI
    workflows, the project's Python files, shipping docs) and fails on a
    line that names 3.11: ``python:3.11``, ``python3.11``,
    ``lib/python3.11``, ``py311``, ``cp311``, a ``>=3.11`` floor, a
    ``Python :: 3.11`` classifier, a quoted ``"3.11"``, a ``python-version``
    of 3.11, or "Python 3.11" in prose.

    ``ALLOWED`` lists the mentions that stay, each with its reason. A hit
    that is not listed fails with its file, line and text: change the line,
    or add an entry here with the reason it is not something Motet runs on.

Dependencies:
    - git ls-files (the tracked files)

Usage:
    pytest tests/unit/test_no_python_311.py -q
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import List, Tuple

import pytest

from tests.fixtures.repo_git import require_repo_git

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]

# What names a Python 3.11 as an image, an interpreter, a build target, a floor or a version.
PATTERN = re.compile(
    r"python:3\.11\b"
    r"|python3\.11\b"
    r"|\bpy311\b|\bcp311\b"
    r"|>=\s*3\.11\b"
    r"|Python :: 3\.11\b"
    r"|['\"]3\.11['\"]"
    r"|python[-_]version\W{0,8}3\.11\b"
    r"|^\s*3\.11(\.\d+)?\s*$"
    r"|\bC?Python 3\.11\b"
)

# The tracked files the test reads (git pathspecs).
SCANNED = (
    "*Dockerfile", "*.Dockerfile", "*.dockerfile",
    "docker/*", "scripts/*", "config/*",
    "hosting/*", "motet/*.py", "motet-sdk/src/*", "motet-sdk/pyproject.toml", "motet-sdk/npm/*",
    "motet-sdk/typescript/*.md", "motet-sdk/*.md",
    "docker-compose*.yml", ".github/workflows/*",
    "pyproject.toml", ".python-version", "*.md",
)
# Never read: history, product notes, tests and test data, lockfiles, the vendored submodule.
SKIPPED_PREFIXES = (
    "docs/architecture/decisions/", "docs/architecture/design-notes/", "docs/architecture/reports/",
    "docs/architecture/adr-companions/", "docs/product/", "tests/", "hosting/firecracker/tests/",
    "external/", "docker/locked/",
)
SKIPPED_NAMES = ("CHANGELOG.md", "uv.lock", "package-lock.json")
SKIPPED_SUFFIXES = (".svg", ".png", ".jpg", ".ico", ".woff", ".woff2", ".lock")
# Another session owns it; its 3.11 lines are its CI process notes and changelog (history).
SKIPPED_FILES = ("AGENTS.md",)

# (file, text the line must contain, why the mention stays)
ALLOWED: Tuple[Tuple[str, str, str], ...] = (
    ("docker/images/google-workspace-mcp/Dockerfile", "python:3.11-slim",
     "the sidecar installs the third-party workspace-mcp lockfile, whose pins have no CPython 3.14 wheels"),
    ("docker/README.md", "`google-workspace-mcp` defaults to `python:3.11-slim`",
     "documents the google-workspace-mcp sidecar's base"),
    ("hosting/deployer/images.py", 'GOOGLE_WORKSPACE_MCP_PYTHON_IMAGE = "python:3.11-slim"',
     "the google-workspace-mcp sidecar's base (its third-party lockfile)"),
    ("motet-sdk/pyproject.toml", 'requires-python = ">=3.11"',
     "the SDK's floor is a promise to bundle authors, not the Python Motet runs on"),
    ("motet-sdk/pyproject.toml", '"Programming Language :: Python :: 3.11"', "the SDK's floor"),
    ("motet-sdk/src/motet_sdk/bundle_build/sdk_wheel.py", 'REQUIRES_PYTHON = ">=3.11"',
     "the packed SDK wheel carries the SDK's own floor"),
    ("hosting/firecracker/pyproject.toml", 'requires-python = ">=3.11"',
     "the host agent runs on the seat host's system Python (3.12); its floor is not a guest's Python"),
    ("hosting/firecracker/README.md", "and Python 3.11 or", "the host agent's floor"),
    ("hosting/motet-host/pyproject.toml", 'requires-python = ">=3.11"',
     "motet-host is the operator's CLI and runs on the operator's own Python"),
    ("scripts/firecracker-local/seat_footprint.py", "Python 3.11+ standard library only",
     "runs on the seat host's system Python, under the host agent's floor"),
    ("docs/developer_onboarding/your-first-bundle.md", "Python 3.11 or newer for the SDK and CLI alone", "the SDK's floor for bundle authors"),
    ("docs/developer_onboarding/get-started.md", "It needs Python 3.11 or newer", "the SDK's floor for bundle authors"),
    ("motet-sdk/npm/create-motet-bundle/README.md", "Python 3.11 or later", "the SDK's floor for bundle authors"),
)

# Files whose 3.11 another change moves to 3.14; each is checked on its own and expected to fail until then.
def _tracked() -> List[str]:
    files = subprocess.run(["git", "ls-files", "--", *SCANNED], cwd=REPO,
                           capture_output=True, text=True, check=True).stdout.splitlines()
    assert files, "git ls-files found nothing to read"
    return sorted({
        f for f in files
        if not f.startswith(SKIPPED_PREFIXES) and Path(f).name not in SKIPPED_NAMES
        and not f.endswith(SKIPPED_SUFFIXES) and f not in SKIPPED_FILES and (REPO / f).is_file()
    })


def _hits(path: str) -> List[str]:
    """Each line of ``path`` that names 3.11 and no ``ALLOWED`` entry covers, as ``file:line: text``."""
    try:
        text = (REPO / path).read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return []
    allowed = [needle for file, needle, _ in ALLOWED if file == path]
    return [f"{path}:{number}: {line.strip()}" for number, line in enumerate(text.splitlines(), 1)
            if PATTERN.search(line) and not any(needle in line for needle in allowed)]


def test_nothing_names_python_311() -> None:
    require_repo_git()  # the files are the ones git tracks
    hits = [hit for path in _tracked() for hit in _hits(path)]
    assert hits == [], "Python 3.11 named as what Motet runs on:\n" + "\n".join(hits)


def test_every_allowed_mention_is_still_there() -> None:
    """An entry whose line is gone is dead weight: remove it."""
    stale = []
    for path, needle, _ in ALLOWED:
        target = REPO / path
        if not target.is_file() or not any(needle in line and PATTERN.search(line)
                                            for line in target.read_text(encoding="utf-8").splitlines()):
            stale.append(f"{path}: {needle}")
    assert stale == []
