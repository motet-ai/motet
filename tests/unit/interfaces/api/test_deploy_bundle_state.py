"""
Motet - An install's one state, and who sees the workers behind it

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    ``registry_views.bundle_state`` folds the workers' reports into the one
    state an organization sees (installed, starting, failed with its
    reason). ``GET /api/v1/deploy`` and ``/{bundle_id}/status`` carry it for
    everyone and the per-worker rows (``worker_state``) for a platform admin
    only.

Dependencies:
    - motet.core.bundles.registry_views
    - motet.interfaces.api.v1.deploy (through TestClient; registry reads patched)

Usage:
    pytest tests/unit/interfaces/api/test_deploy_bundle_state.py -q
"""

from __future__ import annotations

from typing import Any, Dict, Iterator
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from motet.core.bundles.registry_views import bundle_state
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.http import app

client = TestClient(app)


def _held(version: str, status: str, error: str = "") -> Dict[str, Any]:
    return {"bundle_version": version, "status": status, **({"error": error} if error else {})}


@pytest.mark.parametrize("workers, state, error", [
    ({}, "installed", ""),                                               # asleep: nothing holds it now
    ({"w1": _held("v2", "loaded")}, "installed", ""),
    ({"w1": _held("v2", "failed", "ImportError: no module x"), "w2": _held("v2", "loaded")}, "installed", ""),
    ({"w1": _held("v2", "failed", "ImportError: no module x")}, "failed", "ImportError: no module x"),
    ({"w1": _held("v1", "loaded")}, "starting", ""),                     # only the old version so far
])
def test_one_state_for_an_install(workers: Dict[str, Any], state: str, error: str) -> None:
    assert bundle_state(workers, "v2") == {"state": state, "state_error": error}


WORKERS = {"core_seat-acme-1": _held("v2", "failed", "ImportError: no module x")}
ENTRY = {"bundle_id": "acme.demo", "bundle_version": "v2", "status": "complete", "targeting": {},
         "deployed_at": "1700000000", "deploy_job_id": "job-1"}


@pytest.fixture
def as_who() -> Iterator[Any]:
    def _set(roles: list, tenant: str = "acme") -> None:
        app.dependency_overrides[get_current_principal] = lambda: Principal(
            id="u1", roles=roles, tenant_id=tenant, project_id="default")

    patches = [
        patch("motet.core.distributed.redis_manager.get_sync_redis_client", return_value=object()),
        patch("motet.core.bundles.bundle_registry_ops._list_all_bundles", return_value=[dict(ENTRY)]),
        patch("motet.core.bundles.bundle_registry_ops._get_registry_entry", return_value=dict(ENTRY)),
        patch("motet.core.bundles.bundle_catalog._get_catalog", return_value={}),
        patch("motet.core.bundles.bundle_catalog._get_worker_state", return_value=dict(WORKERS)),
        patch("motet.core.bundles.registry_views.worker_states",
              side_effect=lambda redis, bundle_ids, tenant_id: {b: dict(WORKERS) for b in bundle_ids}),
        patch("motet.interfaces.api.v1.bundles.needs_setup", return_value={}),
    ]
    for p in patches:
        p.start()
    yield _set
    for p in patches:
        p.stop()
    app.dependency_overrides.pop(get_current_principal, None)


def test_an_organization_sees_the_state_not_the_workers(as_who: Any) -> None:
    as_who(["tenant-admin"])
    listed = client.get("/api/v1/deploy").json()["bundles"][0]
    status = client.get("/api/v1/deploy/acme.demo/status").json()
    for body in (listed, status):
        assert (body["state"], body["state_error"], body["worker_state"]) == ("failed", "ImportError: no module x", {})


def test_a_platform_admin_sees_the_workers_too(as_who: Any) -> None:
    as_who(["motet-admin"], tenant="operator")
    listed = client.get("/api/v1/deploy", params={"tenant_id": "acme"}).json()["bundles"][0]
    status = client.get("/api/v1/deploy/acme.demo/status", params={"tenant_id": "acme"}).json()
    for body in (listed, status):
        assert body["state"] == "failed" and body["worker_state"] == WORKERS


# --- every organization's bundles, in one list ---


def _install(record: Any, owner: str, name: str, *, shared: bool = False, depends_on: Any = ()) -> None:
    def fn(tx: Any) -> None:
        tx.put_package(name, "v2", {"name": name, "bundle_version": "v2", "publisher": "platform",
                                    "catalog": {"bundle_version": "", "agents": ["a"], "depends_on": list(depends_on)}}, 1.0)
        tx.put_install(name, {"name": name, "bundle_version": "v2", "publisher": "platform", "shared": shared})

    record.write(owner, fn)


@pytest.fixture
def every(as_who: Any, memory_bundle_record: Any) -> Iterator[Any]:
    _install(memory_bundle_record, "platform", "weather", shared=True)
    _install(memory_bundle_record, "acme", "weather", shared=True)
    _install(memory_bundle_record, "acme", "crm", depends_on=["weather", "ledger"])
    _install(memory_bundle_record, "operator", "github")
    read: list = []

    def _reports(_redis: Any, owner: str, _workers: Any) -> Dict[str, Any]:
        read.append(owner)
        held = {"bundle_version": "v2", "load_status": "failed", "error": "boom"}
        return {"core_acme-1": {"bundles": {"crm": held}}} if owner == "acme" else {}

    with patch("motet.core.bundles.registry_views.live_workers", return_value=["core_acme-1"]), \
            patch("motet.core.bundles.registry_views.reports", side_effect=_reports), \
            patch("motet.core.distributed.tenant_valkey_sleep.awake_only",
                  side_effect=lambda owners: [o for o in owners if o != "operator"]):
        yield read


def test_a_platform_admin_lists_every_organizations_bundles(as_who: Any, every: Any) -> None:
    """2026-12-28: with every organization in scope the list was the operator's alone, beside an Undeploy for all."""
    as_who(["motet-admin"], tenant="operator")
    answer = client.get("/api/v1/deploy", params={"tenant_id": "__all__"}).json()
    rows = {(b["tenant_id"], b["bundle_id"]): b for b in answer["bundles"]}
    # The operator's Valkey sleeps: its bundle is listed, and its registry is not read.
    assert set(rows) == {("platform", "weather"), ("acme", "weather"), ("acme", "crm"), ("operator", "github")}
    assert answer["total"] == 4 and every == ["acme", "platform"]
    crm = rows[("acme", "crm")]
    assert (crm["state"], crm["state_error"], list(crm["worker_state"])) == ("failed", "boom", ["core_acme-1"])
    assert crm["missing_dependencies"] == ["ledger"] and crm["catalog"]["agents"] == ["a"]
    assert (crm["bundle_version"], crm["catalog"]["bundle_version"]) == ("v2", "v2")  # the version the page shows
    assert rows[("operator", "github")]["state"] == "installed" and rows[("platform", "weather")]["shared"] is True


def test_anyone_elses_every_organization_is_its_own(as_who: Any, every: Any) -> None:
    as_who(["tenant-admin"])
    listed = client.get("/api/v1/deploy", params={"tenant_id": "__all__"}).json()["bundles"]
    assert [b["bundle_id"] for b in listed] == [ENTRY["bundle_id"]] and "tenant_id" not in listed[0]
