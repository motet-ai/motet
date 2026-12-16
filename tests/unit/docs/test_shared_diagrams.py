"""
Motet - Shared Documentation Diagrams

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-09

Description:
    A picture that explains one idea is drawn once in
    docs/developer_onboarding/ and linked from the other pages that need
    it. The documentation's front page is the one place that shows a
    picture another page owns: the three layers, which belong to
    what-motet-is.md. This test holds Home's drawing equal to that page's,
    so the two cannot drift apart.

Dependencies:
    - pytest: skips when the docs directory is not present

Usage:
    pytest tests/unit/docs/test_shared_diagrams.py -q

Notes:
    - The comparison is on the Mermaid source of each page's first diagram.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

DOCS_DIR = Path(__file__).resolve().parents[3] / "docs" / "developer_onboarding"
_MERMAID_RE = re.compile(r"```mermaid\n(.*?)```", re.DOTALL)


def _first_diagram(page: str) -> str:
    path = DOCS_DIR / page
    if not path.exists():
        pytest.skip(f"{page} not present")
    match = _MERMAID_RE.search(path.read_text(encoding="utf-8"))
    assert match, f"{page} has no Mermaid diagram"
    return match.group(1)


def test_home_draws_the_three_layers_as_what_motet_is_does() -> None:
    """Home shows what-motet-is.md's picture of the three layers, box for box."""
    assert _first_diagram("home.md") == _first_diagram("what-motet-is.md")
