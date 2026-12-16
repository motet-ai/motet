"""
Motet - Catalog republish tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    ``catalog_republish`` writes each known tenant's bundle and user
    workflow discovery sources again and rebuilds its catalog, skips the
    platform tenant, and reports a tenant that fails without stopping the
    others.

Dependencies:
    - motet.core.tools.catalog_republish
    - pytest monkeypatch: the deploy, workflow and catalog calls are fakes

Usage:
    pytest tests/unit/tools/test_catalog_republish.py -q

Notes:
    - No Valkey or Postgres: every call the module makes is replaced.
"""

from __future__ import annotations

from typing import Any, List

import pytest

from motet.core.tools import catalog_republish

pytestmark = pytest.mark.unit


def test_each_known_tenant_is_republished_and_a_failure_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import deploy
    from motet.core.tenancy import tenant_catalog_record
    from motet.core.tools import catalog_publisher
    from motet.core.workflow import user_catalog

    synced: List[Any] = []

    def _republish(_redis: Any, tenant_id: str) -> List[str]:
        if tenant_id == "broken":
            raise RuntimeError("no install record")
        return [f"{tenant_id}.files"]

    class _Record:
        def indexed_ids(self) -> List[str]:
            return ["platform", "globex", "acme", "broken"]

    monkeypatch.setattr(tenant_catalog_record, "get_tenant_catalog_record", lambda: _Record())
    monkeypatch.setattr(deploy, "republish_tenant_discovery", _republish)
    monkeypatch.setattr(user_catalog, "list_user_workflow_ids", lambda tid: ["wf1"] if tid == "acme" else [])
    monkeypatch.setattr(user_catalog, "sync_user_workflow_discovery", lambda *a: synced.append(a))
    monkeypatch.setattr(catalog_publisher, "rebuild_catalog_if_missing", lambda tid, lock_owner: {"status": "present"})

    report = catalog_republish.republish_every_tenant()
    assert report["republished"] == {
        "acme": {"bundles": ["acme.files"], "workflows": 1, "catalog": "present"},
        "globex": {"bundles": ["globex.files"], "workflows": 0, "catalog": "present"},
    }
    assert list(report["errors"]) == ["broken"]
    assert synced == [("register", "wf1", "acme")]
    assert catalog_republish.main(["globex"]) == 0
