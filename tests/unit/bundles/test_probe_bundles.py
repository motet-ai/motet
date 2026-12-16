"""
Motet - Probe Test Bundles

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    The probe bundles under ``tests/bundles`` that dev stack checks publish
    (``media-probe``: a bundle seat's call to a media command;
    ``projfacts-demo``: a bundle writing a project fact) pass the platform's
    lint, and their publish catalog says what the checks rely on: one type,
    their namespace, their names under it and the permissions they declare.
    A change to the bundle contract fails here before it fails on a stack.

Dependencies:
    - motet.core.bundles.bundle_lint: the platform's lint gate
    - motet.core.bundles.bundle_catalog: the catalog a publish stores

Usage:
    pytest tests/unit/bundles/test_probe_bundles.py -q
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

pytestmark = pytest.mark.unit

BUNDLES = Path(__file__).resolve().parents[2] / "bundles"

PROBES: Dict[str, Dict[str, Any]] = {
    "media-probe": {
        "commands": ["media-probe.derive_probe"],
        "tools": ["media-probe.derive_probe_tool"],
        "permissions": {"commands": ["core.derive_video_visuals"], "artifacts": "own"},
    },
    "projfacts-demo": {
        "commands": ["projfacts-demo.write_fact"],
        "tools": [],
        "permissions": {"memory": "project_write"},
    },
}


def _files(name: str) -> Dict[str, bytes]:
    root = BUNDLES / name
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts}


@pytest.mark.parametrize("name", sorted(PROBES))
def test_a_probe_bundle_passes_the_platforms_lint(name: str) -> None:
    from motet.core.bundles.bundle_lint import _lint_bundle

    passed, problems = _lint_bundle(_files(name))
    errors: List[str] = [f"{p.file}: {p.message}" for p in problems if p.severity == "error"]
    assert passed and not errors, errors


@pytest.mark.parametrize("name", sorted(PROBES))
def test_a_probe_bundles_catalog_names_what_the_checks_call(name: str) -> None:
    from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

    expected = PROBES[name]
    catalog = _extract_bundle_catalog(name, _files(name))

    assert catalog["type"] == "tools" and catalog["namespace"] == name
    assert sorted(catalog["commands"]) == expected["commands"]
    assert sorted(catalog["tools"]) == expected["tools"]
    for area, value in expected["permissions"].items():
        assert catalog["permissions"][area] == value, area
