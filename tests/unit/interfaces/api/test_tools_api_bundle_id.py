"""
Motet - Tools API Bundle Column Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    ``GET /api/v1/tools`` names the bundle of every tool an installed
    catalog declares: a tool a worker listed keeps its own description and
    schema and gains the catalog's ``bundle_id``, and a tool only the
    catalog names is listed with it.

Dependencies:
    - motet.interfaces.api.v1.tools: _merge_catalog_tools

Usage:
    pytest tests/unit/interfaces/api/test_tools_api_bundle_id.py -q
"""

from __future__ import annotations

import pytest

from motet.interfaces.api.v1.tools import _merge_catalog_tools

pytestmark = pytest.mark.unit


def test_listed_and_catalog_only_tools_name_their_bundle() -> None:
    out = {"sales.lookup": {"description": "Look up", "schema": {"type": "object"}},
           "core.web_search": {"description": "Search", "schema": None}}
    _merge_catalog_tools(out, {
        "sales.lookup": {"description": "", "schema": None, "bundle_id": "sales-tools"},
        "sales.report": {"description": "", "schema": None, "bundle_id": "sales-tools"},
    })
    assert out["sales.lookup"] == {"description": "Look up", "schema": {"type": "object"}, "bundle_id": "sales-tools"}
    assert out["sales.report"]["bundle_id"] == "sales-tools"
    assert "bundle_id" not in out["core.web_search"]
