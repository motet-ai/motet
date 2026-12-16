"""
Motet - Exec image build context tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    A skills bundle's exec image is built from
    ``docker/images/bundle-exec-from-requirements/Dockerfile``, whose
    ``resolve`` stage copies a fixed list of files from the build context.
    ``motet_sdk.bundle_build.write_exec_context`` writes that context. These
    tests hold the two together: every file the stage copies is in the
    context, for a bundle whose skill scripts carry inline dependencies and
    for one that has only a requirements file (whose ``inline.json`` lists no
    scripts, so the inline step is a no-op).

Dependencies:
    - motet_sdk.bundle_build: write_exec_context, EXEC_CONTEXT_FILES, EMPTY_INLINE_INDEX
    - motet.core.bundles.bundle_image_build: the exec Dockerfile's path

Usage:
    pytest tests/unit/sdk/test_exec_build_context.py -q

Notes:
    - Reads the Dockerfile's first ``COPY`` into ``/work/`` of the ``resolve`` stage.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import List

import pytest

from motet_sdk import bundle_build

ROOT = Path(__file__).resolve().parents[3]
EXEC_DOCKERFILE = ROOT / "docker" / "images" / "bundle-exec-from-requirements" / "Dockerfile"


def _resolve_stage_copies() -> List[str]:
    """The files the exec Dockerfile's ``resolve`` stage copies from the context into ``/work/``."""
    text = EXEC_DOCKERFILE.read_text(encoding="utf-8")
    stage = text.split("AS resolve", 1)[1].split("\nFROM ", 1)[0]
    match = re.search(r"^COPY\s+(.+?)\s+/work/\s*$", stage, re.MULTILINE)
    assert match, "the resolve stage copies its inputs into /work/"
    return match.group(1).split()


@pytest.mark.parametrize("index", [None, json.dumps({"scripts": [{"path": "s.py", "block": "", "lock": ""}]}).encode()])
def test_the_exec_context_holds_every_file_the_resolve_stage_copies(tmp_path: Path, index) -> None:
    bundle_build.write_exec_context(tmp_path, b"humanize\n", index)
    missing = [name for name in _resolve_stage_copies() if not (tmp_path / name).is_file()]
    assert missing == []


def test_a_requirements_only_bundle_gets_an_inline_index_that_lists_no_scripts(tmp_path: Path) -> None:
    bundle_build.write_exec_context(tmp_path, b"humanize\n")
    assert json.loads((tmp_path / "inline.json").read_bytes()) == {"scripts": []}
    assert (tmp_path / "inline.json").read_bytes() == bundle_build.EMPTY_INLINE_INDEX


def test_a_bundle_with_inline_scripts_gets_its_own_index(tmp_path: Path) -> None:
    index = b'{"scripts": []}\n'
    bundle_build.write_exec_context(tmp_path, b"humanize\n", index)
    assert (tmp_path / "inline.json").read_bytes() == index


def test_every_tool_the_exec_build_needs_is_an_exec_context_file() -> None:
    assert bundle_build.INLINE_ENV_SCRIPT in bundle_build.EXEC_CONTEXT_FILES
