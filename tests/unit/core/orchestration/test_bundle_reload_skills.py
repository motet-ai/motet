"""
Motet - Bundle reload test for a skills-only bundle.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    Drives ``_load_bundle`` in declarative mode against the on-disk
    basic-skill-example bundle (no commands/ or tools/ code, so no catalog
    read) and verifies that its skill registers and that it adds no tools:
    a skill is ``SKILL.md`` and its scripts, run with ``core.skill_shell``.
    This is the closest unit-level test to a real deploy: the only thing
    skipped is the artifact-fetch / unpack path.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterator
from unittest.mock import patch

import pytest

from motet.core.bundles.bundle_reload import (
    _load_bundle,
    _remove_tree_if_present,
    _unregister_bundle_skills,
)
from motet.core.bundles.hosting import LOAD_DECLARATIVE
from motet.core.skills.registry import get_skill_registry


REPO_ROOT = Path(__file__).resolve().parents[4]
BUNDLE_DIR = REPO_ROOT / "tests" / "bundles" / "basic-skill-example"
BUNDLE_ID = "basic-skill-example"
SKILL_ID = f"{BUNDLE_ID}.basic-script-skill"


@pytest.fixture(autouse=True)
def cleanup_skills() -> Iterator[None]:
    """Make sure the test does not leak the registered skill to siblings."""
    yield
    _unregister_bundle_skills(BUNDLE_ID)


def test_load_bundle_registers_the_skill_and_no_tools() -> None:
    assert BUNDLE_DIR.is_dir(), "expected on-disk basic-skill-example bundle"

    loaded = _load_bundle(
        bundle_id=BUNDLE_ID,
        bundle_dir=BUNDLE_DIR,
        targeting_raw=None,
        bundle_version="0.1.0",
        mode=LOAD_DECLARATIVE,
    )

    assert loaded["commands"] == []
    assert loaded["tools"] == []
    assert loaded["skills"] == [SKILL_ID]
    assert get_skill_registry().get(SKILL_ID) is not None


def test_remove_tree_if_present_tolerates_concurrent_removal(tmp_path: Path) -> None:
    path = tmp_path / "bundle"
    path.mkdir()

    with patch("motet.core.bundles.bundle_reload.shutil.rmtree", side_effect=FileNotFoundError("assets")):
        _remove_tree_if_present(path)
