"""
Motet - A bundle's surfaces are the platform's to register

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    A seat cannot write a tenant's surface catalog (its keys are read-only
    to seats, and the record needs the catalog login), so a worker's load
    never touches it: propagate sets a version's surfaces in each owner's
    catalog, as publish and hot deploy do.

Dependencies:
    - motet.core.bundles.bundle_reload: _load_bundle
    - motet.core.bundles.deploy: propagate_bundle
    - tests.unit.bundles.test_discovery_repair: the deployer fixture with no live worker

Usage:
    pytest tests/unit/bundles/test_bundle_surfaces_platform.py -q
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.bundles import deploy as deploy_mod
from motet.core.bundles import deploy_models
from tests.fixtures.bundle_installs import install_bundle
from tests.unit.bundles.test_discovery_repair import _PLATFORM, deployer  # noqa: F401  (fixture)
from tests.unit.test_bundle_loading import isolate_registries  # noqa: F401  (autouse: registries restored)

pytestmark = pytest.mark.unit

SURFACES = "surfaces:\n  - id: demo_chat\n    display_name: Demo Chat\n    description: The demo chat\n"
AGENTS = ("agents:\n  - agent_id: guide\n    display_name: Guide\n    description: A guide\n"
          "    system_prompt: You guide.\n    allowed_roles: ['*']\n")


def _no_code_bundle(root: Path, name: str) -> Path:
    (root / "config").mkdir(parents=True)
    (root / "manifest.yaml").write_text(f"format_version: '1'\ntype: tools\nnamespace: {name}\nname: {name}\nversion: '0.1.0'\n")
    (root / "config" / "surfaces.yaml").write_text(SURFACES)
    (root / "config" / "agents.yaml").write_text(AGENTS)
    return root


def test_a_workers_load_never_writes_the_surfaces_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import hosting
    from motet.core.bundles.bundle_reload import _load_bundle
    from motet.core.surfaces import registry as sr

    def _refused(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("a seat may not write the surface catalog")

    monkeypatch.setattr(sr, "set_bundle_surfaces", _refused)
    monkeypatch.setattr(sr, "get_surface_record", _refused)
    loaded = _load_bundle("guide", _no_code_bundle(tmp_path / "guide", "guide"), None, "v1",
                          mode=hosting.LOAD_DECLARATIVE)
    assert loaded["agents"] == ["guide.guide"]


def test_a_propagate_registers_the_versions_surfaces(deployer: SimpleNamespace, tmp_path: Path,  # noqa: F811
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    registered: List[Any] = []
    surfaces: List[Dict[str, Any]] = [{"id": "demo_chat", "display_name": "Demo Chat", "description": "The demo chat"}]
    monkeypatch.setattr(deploy_mod, "_register_bundle_surfaces",
                        lambda bundle_id, entries, owners: registered.append((bundle_id, entries, list(owners))) or {})
    root = _no_code_bundle(tmp_path / "guide", "guide")
    install_bundle(deployer.redis, "guide", "v1", tenants=["acme"], catalog={"surfaces": surfaces},
                   source_fingerprint=f"hot:{root}")

    deploy_mod.propagate_bundle.__wrapped__(deploy_models.PropagateBundleData(bundle_id="guide"), _PLATFORM)

    assert registered == [("guide", surfaces, ["acme"])]
