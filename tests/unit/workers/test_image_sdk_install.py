"""
Motet - Image SDK Install Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Every image that copies the Motet runtime (``COPY motet /app/motet``)
    also installs ``motet-sdk``: the runtime imports ``motet_sdk`` at module
    level (shared vault ids, the permission policy), so an image without it
    crash-loops on start. Local compose puts the SDK source on PYTHONPATH,
    which hides a missing install until a deploy. The test runner is the
    exception: it always runs on the mounted checkout with the SDK source on
    PYTHONPATH.

Dependencies:
    - docker/images/*/Dockerfile: the images checked

Usage:
    pytest tests/unit/workers/test_image_sdk_install.py -q

Notes:
    - The image profile tests check each image's dependency group; this
      checks the SDK, which is installed from the tree, not the lock.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List

import pytest

ROOT = Path(__file__).resolve().parents[3]
IMAGES = ROOT / "docker" / "images"


MOUNTED = {"test-runner"}


def _runtime_images() -> List[Path]:
    return sorted(
        p for p in IMAGES.glob("*/Dockerfile")
        if p.parent.name not in MOUNTED and re.search(r"^COPY motet /app/motet\b", p.read_text(), re.M)
    )


def test_runtime_images_are_found() -> None:
    names = {p.parent.name for p in _runtime_images()}
    assert {"api", "seat-runtime", "scheduler", "embedding-server", "worker"} <= names


@pytest.mark.parametrize("dockerfile", _runtime_images(), ids=lambda p: p.parent.name)
def test_each_runtime_image_installs_the_sdk(dockerfile: Path) -> None:
    text = dockerfile.read_text()
    assert re.search(r"^RUN pip install [^\n]*--no-deps[^\n]*(/app/motet-sdk|/tmp/motet-sdk)", text, re.M), (
        f"{dockerfile.parent.name} copies the Motet runtime but does not install motet-sdk"
    )
