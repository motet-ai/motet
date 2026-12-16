"""
Motet - Bundle Surfaces Deploy Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Unit tests for config/surfaces.yaml extraction (``id`` / ``display_name``
    / ``description``; bare ids only), registration in each owner's catalog
    as ``<bundle>.<id>`` (set to exactly the version's surfaces), the
    qualification of an agent's ``allowed_surface_ids`` that name the
    bundle's own surfaces, and the catalog's MCP service ids from
    ``config/mcp.yaml``.

Usage:
    pytest tests/unit/core/test_bundle_surfaces.py -q
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from motet.core.bundles import bundle_catalog
from motet.core.bundles import bundle_manifest
from motet.core.surfaces import registry as sr
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    fake = MemoryRedis()
    monkeypatch.setattr(sr, "_redis", lambda: fake)
    return fake


def test_extract_bundle_surfaces_from_yaml() -> None:
    files = {
        "config/surfaces.yaml": b"""
surfaces:
  - id: partner_portal
    display_name: Partner Portal
    description: Partner channel
  - id: memo_review
    display_name: Memo Review
"""
    }
    surfaces = bundle_manifest._extract_bundle_surfaces("acme", files, strict=True)
    assert [s["id"] for s in surfaces] == ["memo_review", "partner_portal"]
    assert surfaces[1]["display_name"] == "Partner Portal"
    assert surfaces[1]["namespace"] == "acme"


def test_extract_bundle_surfaces_invalid_id_strict() -> None:
    # Dots are rejected (the catalog adds the bundle's); hyphens are valid (kebab-case product surfaces).
    files = {"config/surfaces.yaml": b"surfaces:\n  - id: bad.id\n"}
    with pytest.raises(ValueError, match="Invalid bundle surface"):
        bundle_manifest._extract_bundle_surfaces("acme", files, strict=True)


def test_extract_bundle_surfaces_reads_id_and_display_name_only() -> None:
    # ``surface_id`` is not an id and ``name`` is not a display name.
    files = {"config/surfaces.yaml": b"surfaces:\n  - surface_id: partner_portal\n"}
    with pytest.raises(ValueError, match="requires id"):
        bundle_manifest._extract_bundle_surfaces("acme", files, strict=True)
    files = {"config/surfaces.yaml": b"surfaces:\n  - id: partner_portal\n    name: Partner Portal\n"}
    surfaces = bundle_manifest._extract_bundle_surfaces("acme", files, strict=True)
    assert surfaces[0]["display_name"] == "partner_portal"


def test_register_bundle_surfaces_sets_each_owners_catalog(memory_records: Dict[str, Any]) -> None:
    surfaces = [{"id": "partner_portal", "display_name": "Partner Portal", "description": "v1", "namespace": "acme"}]
    first = bundle_manifest._register_bundle_surfaces("acme", surfaces, ["acme", "globex"])
    assert first["acme"]["created"] == 1 and first["globex"]["created"] == 1

    record = sr.SurfaceRegistry("globex").get("acme.partner_portal")
    assert (record.display_name, record.bundle_id, record.created_by) == ("Partner Portal", "acme", "bundle:acme")
    assert not sr.SurfaceRegistry("initech").exists("acme.partner_portal")

    # A new version's display name is the catalog's; a surface it drops goes.
    surfaces[0]["display_name"] = "Partner Portal v2"
    second = bundle_manifest._register_bundle_surfaces("acme", surfaces, ["acme"])
    assert second == {"acme": {"created": 0, "updated": 1, "removed": 0, "unchanged": 0}}
    assert sr.SurfaceRegistry("acme").get("acme.partner_portal").display_name == "Partner Portal v2"
    bundle_manifest._register_bundle_surfaces("acme", [], ["acme"])
    assert not sr.SurfaceRegistry("acme").exists("acme.partner_portal")


def test_an_agents_own_surfaces_are_qualified() -> None:
    files = {
        "config/surfaces.yaml": b"surfaces:\n  - id: cursor_ide\n",
        "config/agents.yaml": (b"agents:\n  - agent_id: backend\n    system_prompt: hi\n    allowed_roles: ['*']\n"
                               b"    allowed_surface_ids: [cursor_ide, openai_compat, partner_portal]\n"),
    }
    configs = bundle_manifest._extract_bundle_agents_configs("cursor", files, strict=True)
    assert configs[0]["allowed_surface_ids"] == ["cursor.cursor_ide", "openai_compat", "partner_portal"]


def test_a_workers_load_qualifies_an_agents_own_surfaces(tmp_path: Any) -> None:
    from motet.core.agents import get_agent_registry
    from motet.core.bundles.bundle_reload import _merge_agents_config

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "surfaces.yaml").write_text("surfaces:\n  - id: cursor_ide\n")
    agents = tmp_path / "config" / "agents.yaml"
    agents.write_text("agents:\n  - agent_id: backend\n    system_prompt: hi\n    allowed_roles: ['*']\n"
                      "    allowed_surface_ids: [cursor_ide, demo_chat]\n")
    registry = get_agent_registry()
    try:
        assert _merge_agents_config("cursorx", agents, "cursorx") == ["cursorx.backend"]
        assert registry.get("cursorx.backend").allowed_surface_ids == ["cursorx.cursor_ide", "demo_chat"]
    finally:
        registry.unregister_bundle("cursorx")


def test_catalog_includes_surfaces() -> None:
    files = {
        "manifest.yaml": b"name: acme\nversion: 0.0.1\n",
        "config/surfaces.yaml": b"surfaces:\n  - id: partner_portal\n",
    }
    catalog = bundle_catalog._extract_bundle_catalog("acme", files)
    assert catalog["surfaces"][0]["id"] == "partner_portal"


def test_a_catalog_names_no_mcp_servers_from_config_mcp_yaml() -> None:
    """An MCP server is an mcp bundle: a config/mcp.yaml is not read for servers (lint refuses its services:)."""
    files = {
        "manifest.yaml": b"name: acme\nversion: 0.0.1\n",
        "config/mcp.yaml": b"services:\n  - service_id: weather\n    command: npx\n",
    }
    assert bundle_catalog._extract_bundle_catalog("acme", files)["mcp_servers"] == []
