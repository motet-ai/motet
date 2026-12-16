"""
Motet - A bundle's discovery entries written where they are missing: tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-18

Description:
    The deploy is the one writer of a bundle's discovery source, and two
    paths have it write the source where it is missing:

    - ``core.propagate_bundle`` writes each installed version's discovery
      descriptors, built from the version's catalog and files, in its
      owners' catalogs whether or not any worker of theirs is live, and
      names the catalogs it could not write in ``discovery_failed``;
    - a tenant that a seat start gives the platform's shared bundles
      (``tenant._ensure_shared_bundles``) has one ``core.propagate_bundle``
      sent per bundle installed, for that tenant alone, as the platform and
      the ``system:shared-installs`` principal, without waiting; a send that
      fails is logged and the seat start goes on.

Dependencies:
    - motet.core.bundles.deploy: propagate_bundle, _propagate_version
    - motet.core.distributed.seats.tenant: _ensure_shared_bundles
    - tests.fixtures.memory_redis.MemoryRedis: the bundle registries
    - tests.fixtures.bundle_installs: install_bundle

Usage:
    pytest tests/unit/bundles/test_discovery_repair.py -q

Notes:
    - The discovery publish (``deploy._publish_bundle_discovery``) is a
      recorder: what it is handed is what the catalog writer would write.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.bundles import deploy as deploy_mod
from motet.core.bundles import deploy_models
from motet.core.bundles.hosting import HOSTED_DESCRIPTORS_KEY
from motet.core.distributed.seats import tenant as seat_tenant
from motet.core.security.system_principals import SYSTEM_PRINCIPAL_SHARED_INSTALLS
from tests.fixtures.bundle_installs import install_bundle
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

BUNDLE = "sales"
_PLATFORM = SimpleNamespace(tenant_id="platform")
LOOKUP = {"kind": "command", "name": f"{BUNDLE}.lookup", "description": "Look up a deal",
          "schema": {"type": "object", "properties": {}}, "scope_keys": ["*:*:*:*"]}
CATALOG: Dict[str, Any] = {"type": "tools", "namespace": BUNDLE, "commands": [f"{BUNDLE}.lookup"], HOSTED_DESCRIPTORS_KEY: [LOOKUP]}
WORKFLOW = "workflow_id: forecast\nname: Forecast\ndescription: Forecast next quarter's revenue\nsteps: []\n"


def _bundle_tree(root: Path) -> Path:
    (root / "commands").mkdir(parents=True)
    (root / "workflows").mkdir()
    (root / "manifest.yaml").write_text(f"format_version: '1'\ntype: tools\nnamespace: {BUNDLE}\nname: {BUNDLE}\nversion: '0.1.0'\n")
    (root / "commands" / "lookup.py").write_text("# the bundle's code; never imported here\n")
    (root / "workflows" / "forecast.yaml").write_text(WORKFLOW)
    return root


@pytest.fixture
def deployer(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The platform worker's deploy commands over MemoryRedis, with no live worker and a recorded discovery publish."""
    redis = MemoryRedis()
    published: List[Dict[str, Any]] = []
    notices: List[Any] = []
    outcomes: Dict[str, str] = {}

    def _publish(bundle_id: str, targeting: Any, *, bundle_version: str, owners: List[str],
                 descriptors: List[Dict[str, Any]], redis_client: Any = None) -> Dict[str, str]:
        published.append({"bundle_id": bundle_id, "bundle_version": bundle_version, "owners": list(owners),
                          "descriptors": descriptors, "redis": redis_client})
        return {scope: outcomes.get(scope, "published") for scope in ("" if o == "platform" else o for o in owners)}

    def _no_converge(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no worker is live: nothing converges")

    monkeypatch.setattr(deploy_mod, "get_motet_context", lambda: SimpleNamespace(redis=redis))
    monkeypatch.setattr(deploy_mod, "_resolve_live_targeted_workers", lambda *_a, **_k: [])
    monkeypatch.setattr(deploy_mod, "_publish_bundle_discovery", _publish)
    monkeypatch.setattr(deploy_mod, "_converge", _no_converge)
    monkeypatch.setattr(deploy_mod, "_notify",
                        lambda _r, owners, *, bundle_id, reason: notices.append((reason, list(owners))) or {})
    return SimpleNamespace(redis=redis, published=published, notices=notices, outcomes=outcomes)


def test_a_propagate_writes_each_owners_discovery_with_no_live_worker(deployer: SimpleNamespace,
                                                                      tmp_path: Path) -> None:
    root = _bundle_tree(tmp_path / BUNDLE)
    install_bundle(deployer.redis, BUNDLE, "v1", tenants=["acme", "globex"], catalog=CATALOG, hosted=True,
                   source_fingerprint=f"hot:{root}")

    result = deploy_mod.propagate_bundle.__wrapped__(deploy_models.PropagateBundleData(bundle_id=BUNDLE), _PLATFORM)

    [call] = deployer.published
    assert (call["bundle_id"], call["bundle_version"], call["owners"]) == (BUNDLE, "v1", ["acme", "globex"])
    assert call["redis"] is deployer.redis
    # The describe descriptors from the catalog, then the version's workflow from its files.
    assert [d["name"] for d in call["descriptors"]] == [f"{BUNDLE}.lookup", f"{BUNDLE}.forecast"]
    assert call["descriptors"][0] == LOOKUP
    # The owners' workers adopt the catalog on their next notice; no worker was there to converge.
    assert deployer.notices == [("discovery", ["acme", "globex"])]
    assert result["deploy_status"] == deploy_models.BundleDeployStatus.FAILED.value
    assert result["acked_workers"] == [] and result["discovery_failed"] == []


def test_a_catalog_the_propagate_could_not_write_is_named(deployer: SimpleNamespace, tmp_path: Path) -> None:
    root = _bundle_tree(tmp_path / BUNDLE)
    install_bundle(deployer.redis, BUNDLE, "v1", tenants=["acme", "globex"], catalog=CATALOG, hosted=True,
                   source_fingerprint=f"hot:{root}")
    deployer.outcomes.update({"acme": "busy", "globex": "present"})

    result = deploy_mod.propagate_bundle.__wrapped__(deploy_models.PropagateBundleData(bundle_id=BUNDLE), _PLATFORM)

    assert result["discovery_failed"] == ["acme"]
    # Nothing was written, so no worker is told to adopt anything.
    assert deployer.notices == []


def test_propagating_one_version_from_its_artifact_writes_its_discovery_first(
        deployer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """An artifact install: the version's files come from its package, its catalog from the registry."""
    files = {"manifest.yaml": b"format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '0.1.0'\n",
             "workflows/forecast.yaml": WORKFLOW.encode()}
    read: List[Any] = []
    monkeypatch.setattr(deploy_mod, "_fetch_artifact",
                        lambda _r, bundle_id, version, owner="": read.append(("artifact", bundle_id, version, owner))
                        or b"package")
    monkeypatch.setattr(deploy_mod, "_artifact_to_bundle_files", lambda payload: files if payload == b"package" else {})
    monkeypatch.setattr(deploy_mod, "_get_catalog",
                        lambda _r, bundle_id, owner="": read.append(("catalog", bundle_id, owner)) or dict(CATALOG))
    deployer.outcomes[""] = "failed"
    entry = {"bundle_version": "v3", "tenant_ids": ["platform", "acme"], "owner": "platform",
             "source_fingerprint": "sha", "mode": "artifact", "targeting": {}}

    outcome = deploy_mod._propagate_version(None, deployer.redis, BUNDLE, entry)

    assert read == [("artifact", BUNDLE, "v3", "platform"), ("catalog", BUNDLE, "platform")]
    [call] = deployer.published
    assert call["owners"] == ["platform", "acme"]
    assert [d["name"] for d in call["descriptors"]] == [f"{BUNDLE}.lookup", f"{BUNDLE}.forecast"]
    assert outcome["discovery_failed"] == ["platform"]
    assert (outcome["acked"], outcome["failed"], outcome["pending"]) == ([], [], [])
    assert deployer.notices == [("discovery", ["platform", "acme"])]


# --- a tenant that gets the platform's shared bundles at its seat's start ---


class _Logger:
    def __init__(self) -> None:
        self.errors: List[Dict[str, Any]] = []

    def error(self, event: str, **kw: Any) -> None:
        self.errors.append({"event": event, **kw})

    def warning(self, *_a: Any, **_k: Any) -> None:
        pass

    info = debug = warning


@pytest.fixture
def seat_start(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """``_ensure_shared_bundles``' collaborators: the shared installs it makes, the invoker it sends to, its log."""
    redis = MemoryRedis()
    portal = object()
    state = SimpleNamespace(installed=[], ensured=[], sent=[], send_error=None, log=_Logger(), current=False,
                            asked=[])

    def _current(client: Any, tenant_id: str) -> bool:
        # Asked with the portal-aware client: this read may wait for the tenant's Valkey to wake.
        assert client is portal
        state.asked.append(tenant_id)
        return bool(state.current)

    def _ensure(client: Any, tenant_id: str) -> List[str]:
        assert client is redis
        state.ensured.append(tenant_id)
        return list(state.installed)

    def _send(command: Any) -> str:
        if state.send_error is not None:
            raise state.send_error
        state.sent.append(command)
        return f"cmd-{len(state.sent)}"

    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: portal)
    monkeypatch.setattr("motet.core.bundles.bundle_registry_ops.shared_installs_current", _current)
    monkeypatch.setattr("motet.core.bundles.bundle_registry_ops.ensure_shared_installs", _ensure)
    monkeypatch.setattr("motet.core.workers.command_invoker.new_global_invoker", SimpleNamespace(send=_send))
    monkeypatch.setattr(seat_tenant, "logger", state.log)
    return state


def test_each_shared_bundle_a_seat_start_installs_has_its_discovery_propagated(seat_start: SimpleNamespace) -> None:
    seat_start.installed = ["sales", "crm"]

    seat_tenant._ensure_shared_bundles("acme")

    assert seat_start.ensured == ["acme"]
    assert [c.get_command_type() for c in seat_start.sent] == ["core.propagate_bundle"] * 2
    assert [(c.data.bundle_id, c.data.tenant_ids) for c in seat_start.sent] == [("sales", ["acme"]),
                                                                               ("crm", ["acme"])]
    for command in seat_start.sent:
        context = command.distributed_context
        assert (context.tenant_id, context.principal_id) == ("platform", SYSTEM_PRINCIPAL_SHARED_INSTALLS)
    assert SYSTEM_PRINCIPAL_SHARED_INSTALLS == "system:shared-installs"
    assert seat_start.log.errors == []


def test_a_seat_start_that_installs_nothing_sends_nothing(seat_start: SimpleNamespace) -> None:
    seat_tenant._ensure_shared_bundles("acme")

    assert seat_start.ensured == ["acme"] and seat_start.sent == [] and seat_start.log.errors == []


def test_a_tenant_that_is_up_to_date_is_asked_off_the_loop_and_takes_no_install_path(
        seat_start: SimpleNamespace) -> None:
    """The first read of a tenant's own Valkey in a seat start may wait for that Valkey to wake. It is asked with
    the portal-aware client, so the wait is not the worker's loop's, and the blocking client is not used at all."""
    seat_start.current = True

    seat_tenant._ensure_shared_bundles("acme")

    assert seat_start.asked == ["acme"] and seat_start.ensured == [] and seat_start.sent == []
    assert seat_start.log.errors == []


def test_a_tenant_that_is_behind_is_asked_first_and_then_installed_for(seat_start: SimpleNamespace) -> None:
    seat_start.installed = ["sales"]

    seat_tenant._ensure_shared_bundles("acme")

    assert seat_start.asked == ["acme"] and seat_start.ensured == ["acme"]
    assert [c.data.bundle_id for c in seat_start.sent] == ["sales"]


def test_a_send_that_fails_is_logged_and_the_seat_start_goes_on(seat_start: SimpleNamespace) -> None:
    seat_start.installed = ["sales", "crm"]
    seat_start.send_error = ConnectionError("broker down")

    seat_tenant._ensure_shared_bundles("acme")

    assert [(e["event"], e["bundle_id"], e["error_type"]) for e in seat_start.log.errors] == [
        ("shared_bundle_discovery_send_failed", "sales", "ConnectionError"),
        ("shared_bundle_discovery_send_failed", "crm", "ConnectionError"),
    ]
    assert all(e["tenant_id"] == "acme" for e in seat_start.log.errors)
