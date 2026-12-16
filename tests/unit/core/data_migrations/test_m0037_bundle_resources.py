"""
Motet - Stored-data migration 0037 tests: stored package versions gain their resources

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    A version stored before publish wrote ``resources`` gains them from
    its stored catalog (an mcp server's ``x-seat``, another bundle's
    ``exec.size_class``); a version that has them is left alone; a plan
    run writes nothing.

Dependencies:
    - motet.core.data_migrations.m0037_bundle_resources

Usage:
    pytest tests/unit/core/data_migrations/test_m0037_bundle_resources.py -q

Notes:
    - The registry is faked: the migration reads and writes through its functions only.
"""

from __future__ import annotations

from typing import Any, Dict, Tuple

import pytest

from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0037_bundle_resources as m37

pytestmark = pytest.mark.unit


class _Package:
    def __init__(self, catalog: Dict[str, Any]) -> None:
        self.catalog, self.publisher = catalog, "platform"


def test_resources_come_from_the_stored_catalog() -> None:
    assert m37.stored_resources({"type": "mcp", "server": {"x-seat": {"size_class": "large"}}}) == {"min_size": "large"}
    assert m37.stored_resources({"type": "skills", "exec": {"size_class": "medium"}}) == {"min_size": "medium"}
    assert m37.stored_resources({"type": "tools"}) == {"min_size": "", "max_seats": 1}
    assert m37.stored_resources({"type": "app"}) == {}
    assert m37.stored_resources({"type": "mcp", "server": {"x-seat": {"size_class": "xlarge"}}}) == {"min_size": ""}


def test_a_version_without_resources_gains_them_and_a_plan_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import bundle_registry as registry

    stored: Dict[Tuple[str, str, str], Dict[str, Any]] = {
        ("platform", "playwright", "1"): {"type": "mcp", "server": {"x-seat": {"size_class": "large"}}},
        ("platform", "playwright", "2"): {"type": "mcp", "resources": {"min_size": "large"}},
        ("acme", "sales", "1"): {"type": "app"},
    }
    monkeypatch.setattr(registry, "list_packages", lambda r, o: sorted({n for (w, n, _v) in stored if w == o}))
    monkeypatch.setattr(registry, "list_versions", lambda r, o, n: sorted(v for (w, m, v) in stored if (w, m) == (o, n)))
    monkeypatch.setattr(registry, "get_package", lambda r, o, n, v: _Package(dict(stored[(o, n, v)])))
    writes = []
    monkeypatch.setattr(registry, "update_package_catalog",
                        lambda r, o, n, v, catalog, publisher=None: writes.append((o, n, v, catalog["resources"])))

    planned = m37.add_resources(object(), ["platform", "acme"], apply=False)
    assert [(r["key"], r["status"]) for r in planned] == [("platform/playwright@1", "would_add"),
                                                           ("acme/sales@1", "would_add")]
    assert writes == []
    m37.add_resources(object(), ["platform", "acme"], apply=True)
    assert writes == [("platform", "playwright", "1", {"min_size": "large"}), ("acme", "sales", "1", {})]


def test_it_is_registered_in_the_expand_phase() -> None:
    assert m37.MIGRATION in REGISTRY and m37.MIGRATION.phase == "expand"
