"""
Motet - One positioning sentence everywhere

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    Motet describes itself in one sentence. The root ``pyproject.toml``
    description holds it (the docs site's summary and ``llms.txt`` read it
    from there); the README's first paragraph and the description of
    ``motet-ai``, the PyPI package that installs the SDK, carry the same words. A change to the
    sentence changes all three, or this fails.

Dependencies:
    - tomllib: reads the two pyproject files

Usage:
    pytest tests/unit/docs/test_positioning_sentence.py -q

Notes:
    - GitHub's repository description and the PyPI pages are set by hand
      from the same sentence; nothing here can check them.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]

pytestmark = pytest.mark.unit


def _description(pyproject: Path) -> str:
    return str(tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["description"])


def test_the_readme_and_the_motet_ai_package_use_the_runtimes_sentence() -> None:
    sentence = _description(REPO / "pyproject.toml")
    paragraphs = (REPO / "README.md").read_text(encoding="utf-8").split("\n\n")
    assert paragraphs[0] == "# Motet" and paragraphs[1] == sentence
    assert _description(REPO / "pypi-motet-ai" / "pyproject.toml") == sentence
