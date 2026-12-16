"""
Motet - Repository git guard for tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    ``require_repo_git()`` for the tests that ask git about this repository
    (``git ls-files``, ``git rev-parse`` with the repository as the working
    directory). It skips the calling test, with the reason, where git cannot
    read the repository: the Docker test runner started from a git worktree
    mounts the worktree at ``/app``, whose ``.git`` is a file naming a
    directory on the host that the container does not have.

Dependencies:
    - pytest: the skip
    - git: the probe (``git rev-parse --git-dir``)

Usage:
    from tests.fixtures.repo_git import require_repo_git

    def test_every_tracked_file_has_a_header() -> None:
        require_repo_git()
        files = subprocess.run(["git", "ls-files"], cwd=REPO_ROOT, ...)

Notes:
    - A machine with no git at all still fails the calling test: only the
      unreadable-repository case is skipped.
    - The same tests run where the repository is readable: the unit suite on
      a developer machine, and the Docker runner started from the main
      checkout.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def require_repo_git() -> None:
    """Skip the calling test when git cannot read this repository from its root."""
    probe = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=REPO_ROOT, capture_output=True, text=True)
    if probe.returncode != 0:
        pytest.skip(f"git cannot read the repository at {REPO_ROOT} (a worktree mounted without its "
                    f"git directory): {probe.stderr.strip()}")
