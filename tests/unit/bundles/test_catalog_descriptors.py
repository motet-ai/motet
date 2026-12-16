"""
Motet - A bundle version's discovery descriptors from its catalog: tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    ``catalog_descriptors`` builds what a bundle version puts in the
    function-discovery catalog without a worker: a hosted bundle's describe
    output, each workflow namespaced as a worker registers it, each skill
    as a ``skill`` descriptor of its id (titled and described by its
    ``SKILL.md``). A version with command or tool code but no describe
    output in its catalog raises ``ValueError`` (nothing imports its code to
    describe it); a bundle without code gives its workflows and skills.

Dependencies:
    - motet.core.bundles.catalog_descriptors: the builders under test
    - motet.core.bundles.bundle_catalog: _extract_bundle_catalog (the catalog publish stores)

Usage:
    pytest tests/unit/bundles/test_catalog_descriptors.py -q
"""

from __future__ import annotations

from typing import Dict

import pytest

from motet.core.bundles.bundle_catalog import _extract_bundle_catalog
from motet.core.bundles.catalog_descriptors import (
    skill_descriptors,
    version_descriptors,
    workflow_descriptors,
)
from motet.core.bundles.hosting import HOSTED_DESCRIPTORS_KEY

pytestmark = pytest.mark.unit

BUNDLE = "sales"
MANIFEST = b"format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '0.1.0'\n"
WORKFLOW = b"""workflow_id: forecast
name: Forecast
description: Forecast next quarter's revenue
keywords: [revenue, forecast]
use_for: [tool]
steps:
  - id: fetch
    command: sales.lookup
"""
SKILL = b"---\nname: report-skill\ndescription: Builds a sales report.\n---\n\n# Report\n"
COMMAND = b"from motet_sdk import motet\n\n@motet.command()\ndef lookup(data, motet):\n    return {}\n"
DESCRIBED = [{"kind": "command", "name": "sales.lookup", "description": "Look up a deal",
              "schema": {"type": "object", "properties": {}}, "scope_keys": ["*:*:*:*"]}]


def _files(**extra: bytes) -> Dict[str, bytes]:
    files = {"manifest.yaml": MANIFEST, "workflows/forecast.yaml": WORKFLOW, "workflows/_partial.yaml": b"steps: []\n",
             "skills/report-skill/SKILL.md": SKILL,
             "skills/report-skill/scripts/render.py": b"print('ok')\n"}
    files.update(extra)
    return files


def test_a_workflow_is_described_under_its_bundle_and_a_partial_file_is_not() -> None:
    [desc] = workflow_descriptors(BUNDLE, _files(), BUNDLE)
    assert desc == {
        "kind": "workflow", "name": "sales.forecast", "title": "Forecast",
        "description": "Forecast next quarter's revenue", "keywords": ["revenue", "forecast"],
        "use_for": ["tool"], "metadata": {}, "scope_keys": ["*:*:*:*"],
    }


def test_a_workflow_that_does_not_parse_is_left_out() -> None:
    assert workflow_descriptors(BUNDLE, _files(**{"workflows/forecast.yaml": b"steps: [unclosed\n"}), BUNDLE) == []


def test_a_skill_is_described_by_its_id_name_and_description() -> None:
    [desc] = skill_descriptors(_extract_bundle_catalog(BUNDLE, _files()))
    assert desc == {"kind": "skill", "name": "sales.report-skill", "title": "report-skill",
                    "description": "Builds a sales report.", "scope_keys": ["*:*:*:*"]}


def test_a_bundle_without_code_is_described_by_its_workflows_and_skills() -> None:
    files = {**_files(), "manifest.yaml": MANIFEST.replace(b"type: tools", b"type: app")}
    names = [d["name"] for d in version_descriptors(BUNDLE, _extract_bundle_catalog(BUNDLE, files), files)]
    assert names == ["sales.forecast", "sales.report-skill"]


def test_a_hosted_bundle_adds_what_describe_reported() -> None:
    files = _files(**{"commands/lookup.py": COMMAND})
    catalog = _extract_bundle_catalog(BUNDLE, files)
    assert catalog["type"] == "tools"
    catalog[HOSTED_DESCRIPTORS_KEY] = DESCRIBED
    names = [d["name"] for d in version_descriptors(BUNDLE, catalog, files)]
    assert names == ["sales.lookup", "sales.forecast", "sales.report-skill"]


def test_code_without_describe_output_is_refused() -> None:
    files = _files(**{"commands/lookup.py": COMMAND})
    catalog = _extract_bundle_catalog(BUNDLE, files)
    assert catalog["commands"] and HOSTED_DESCRIPTORS_KEY not in catalog
    with pytest.raises(ValueError, match="no describe output"):
        version_descriptors(BUNDLE, catalog, files)
