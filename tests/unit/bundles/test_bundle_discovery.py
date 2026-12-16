"""
Motet - A bundle's source in the function-discovery catalog: tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    Unit tests for ``motet.core.bundles.bundle_discovery`` and the deploy
    path that writes it: a deploy that built a version's descriptors from
    its catalog writes them in every installing owner's catalog with no
    worker live and reports the outcome per catalog; publishing the same
    version again is ``present``; an older version than the owner runs is
    ``superseded`` and does not overwrite the newer source; a withdrawal
    tombstones the source and clears the marker; undeploy of a shared
    install withdraws only from the owners whose catalog holds a source; a
    held bundle lock is ``busy`` and an apply that does not complete is
    ``failed``, both named by ``deploy._discovery_failed``, with the marker
    unset; and ``core.tools_search`` finds the bundle's tool in the
    published catalog.

Dependencies:
    - tests.fixtures.memory_redis: MemoryRedis and pin_redis_manager (intents, markers, locks)
    - motet.core.bundles.bundle_discovery, deploy, tenant_proxies
    - motet.core.tools.function_discovery_vector_store: a store built with
      __new__ over a retriever that records writes and ranks nothing, so
      search runs on the keyword half
    - motet.core.tools.builtin.tools_search: the search a model calls

Usage:
    pytest tests/unit/bundles/test_bundle_discovery.py -q

Notes:
    - Installs are a dict behind ``bundle_registry.get_install``: what
      the owner runs is all the publisher reads from the registry.
    - The catalog writer runs for real (``persist_source_intent``,
      ``apply_source_intent``, ``publish_source_snapshot``) against one
      in-memory store per catalog, which plays the shared Valkey index.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

from motet.core.bundles import bundle_discovery as bd
from motet.core.bundles import bundle_registry, deploy
from motet.core.bundles.deploy_models import BundleTargeting
from motet.core.tools.catalog_publisher import source_intent_key
from motet.core.tools.function_discovery_vector_store import FunctionDiscoveryVectorStore
from tests.fixtures.memory_redis import MemoryRedis, pin_redis_manager

TENANT = "examples"
BUNDLE = "background-thinker"


def _descriptors(version: str = "v1") -> List[Dict[str, Any]]:
    return [
        {
            "kind": "tool",
            "name": f"{BUNDLE}.stop_thinking",
            "description": f"Stop thinking in the background and cancel the reflection schedule ({version})",
            "keywords": ["stop", "thinking", "background"],
            "category": "general",
            "schema": {"type": "object", "properties": {}},
            "scope_keys": ["*:*:*:*"],
        },
        {
            "kind": "command",
            "name": f"{BUNDLE}.reflect",
            "description": "Reflect on the conversation so far",
            "schema": {"type": "object", "properties": {"topic": {"type": "string"}}},
            "scope_keys": ["*:*:*:*"],
        },
    ]


class _Retriever:
    """Records document writes and removals; ranks nothing (search runs on keywords)."""

    def __init__(self) -> None:
        self.added: List[str] = []
        self.removed: List[str] = []

    def add_documents_batch(self, documents: List[str], *, doc_ids: List[str], mode: str) -> None:
        self.added.extend(doc_ids)

    def remove_documents_batch(self, doc_ids: List[str]) -> None:
        self.removed.extend(doc_ids)

    def query(self, **_kw: Any) -> Dict[str, Any]:
        return {"ids": [[]], "distances": [[]]}


def _store(tenant_id: Optional[str]) -> FunctionDiscoveryVectorStore:
    store = FunctionDiscoveryVectorStore.__new__(FunctionDiscoveryVectorStore)
    store.tenant_id = tenant_id
    store._initialized = True
    store._index_version = 0
    store._id_to_entry = {}
    store._removed_doc_ids = set()
    store._hybrid_retriever = _Retriever()
    store.embedding_model = "test-model"
    store._embedding_dim = 8
    store._save_manifest = lambda *args, **kwargs: None  # type: ignore[method-assign]
    store._load_existing_index = lambda *args, **kwargs: True  # type: ignore[method-assign]
    return store


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """One Redis, the owners' installs, one store per catalog."""
    redis = MemoryRedis()
    pin_redis_manager(monkeypatch, redis)
    installs: Dict[Tuple[str, str], str] = {}
    stores: Dict[Optional[str], FunctionDiscoveryVectorStore] = {}

    def _get_install(_redis: Any, owner: Any, name: str) -> Any:
        version = installs.get((bundle_registry.normalize_owner(owner), name))
        return SimpleNamespace(bundle_version=version) if version else None

    def _open(scope: Optional[str], **_kw: Any) -> FunctionDiscoveryVectorStore:
        return stores.setdefault(scope, _store(scope))

    monkeypatch.setattr(bundle_registry, "get_install", _get_install)
    monkeypatch.setattr("motet.core.tools.catalog_publisher.open_discovery_store", _open)
    monkeypatch.setattr(bd, "APPLY_RETRY_SECONDS", 0.0)
    yield SimpleNamespace(redis=redis, installs=installs, stores=stores)


def _intent(redis: MemoryRedis, scope: Optional[str]) -> Dict[str, Any]:
    raw = redis.get(source_intent_key(scope, f"bundle:{BUNDLE}"))
    return json.loads(raw) if raw else {}


def _docs(catalog: SimpleNamespace, scope: Optional[str] = TENANT) -> List[str]:
    store = catalog.stores.get(scope)
    return sorted(store._id_to_entry) if store is not None else []


def _publish(catalog: SimpleNamespace, version: str, owners: List[str],
             targeting: Optional[BundleTargeting] = None, descriptors_of: str = "") -> Dict[str, str]:
    return deploy._publish_bundle_discovery(
        BUNDLE, targeting, bundle_version=version, owners=owners,
        descriptors=_descriptors(descriptors_of or version), redis_client=catalog.redis,
    )


def test_a_deploy_publishes_the_version_from_its_catalog_with_no_worker(catalog: SimpleNamespace) -> None:
    catalog.installs[(TENANT, BUNDLE)] = "v1"

    outcomes = _publish(catalog, "v1", [TENANT], BundleTargeting(tenant_ids=[TENANT]))

    assert outcomes == {TENANT: bd.PUBLISHED}
    assert deploy._discovery_failed(BUNDLE, outcomes) == []
    assert deploy._discovery_changed(outcomes)
    assert bd.published_version(catalog.redis, TENANT, BUNDLE) == "v1"
    intent = _intent(catalog.redis, TENANT)
    assert intent["status"] == "applied" and not intent["tombstone"]
    assert {d["name"] for d in intent["descriptors"]} == {f"{BUNDLE}.stop_thinking", f"{BUNDLE}.reflect"}
    assert _docs(catalog) == [f"command:{BUNDLE}.reflect", f"tool:{BUNDLE}.stop_thinking"]
    # The tenant's catalog reader (a hosted bundle's proxies) now sees them.
    from motet.core.bundles.tenant_proxies import bundle_descriptors

    assert [d["name"] for d in bundle_descriptors(TENANT, BUNDLE, catalog.redis)] == [
        f"{BUNDLE}.stop_thinking", f"{BUNDLE}.reflect"]


def test_a_shared_install_reaches_every_owners_catalog(catalog: SimpleNamespace) -> None:
    """Descriptors built from the version's catalog go to the platform's catalog and each follower's."""
    owners = ["platform", TENANT, "acme"]
    for owner in owners:
        catalog.installs[(owner, BUNDLE)] = "v1"

    outcomes = _publish(catalog, "v1", owners)

    assert outcomes == {"": bd.PUBLISHED, TENANT: bd.PUBLISHED, "acme": bd.PUBLISHED}
    for scope in (None, TENANT, "acme"):
        assert bd.published_version(catalog.redis, scope, BUNDLE) == "v1"
        assert _docs(catalog, scope) == [f"command:{BUNDLE}.reflect", f"tool:{BUNDLE}.stop_thinking"]


def test_a_publish_targeting_the_platform_writes_the_platform_catalog_not_a_tenant_named_platform(
        catalog: SimpleNamespace) -> None:
    """``tenant_ids: [platform]`` is the platform's own catalog (the shared one every tenant's seats receive), never
    an index named for a tenant ``platform``, which no seat reads and the gateway refuses."""
    catalog.installs[("platform", BUNDLE)] = "v1"

    outcomes = _publish(catalog, "v1", ["platform"], BundleTargeting(tenant_ids=["platform", "acme"]))

    assert set(outcomes) == {"", "acme"} and outcomes[""] == bd.PUBLISHED
    assert bd.published_version(catalog.redis, None, BUNDLE) == "v1"
    assert deploy._catalog_tenants_for_bundle(BundleTargeting(tenant_ids=["platform", "platform", "acme"])) == [
        None, "acme"]


def test_publishing_the_same_version_again_is_present(catalog: SimpleNamespace) -> None:
    owners = ["platform", TENANT]
    for owner in owners:
        catalog.installs[(owner, BUNDLE)] = "v1"
    _publish(catalog, "v1", owners)
    revision = _intent(catalog.redis, TENANT)["desired_revision"]

    outcomes = _publish(catalog, "v1", owners)

    assert outcomes == {"": bd.PRESENT, TENANT: bd.PRESENT}
    assert not deploy._discovery_changed(outcomes)
    assert deploy._discovery_failed(BUNDLE, outcomes) == []
    assert _intent(catalog.redis, TENANT)["desired_revision"] == revision


def test_an_older_version_cannot_overwrite_the_newer_installs_source(catalog: SimpleNamespace) -> None:
    catalog.installs[(TENANT, BUNDLE)] = "v2"
    assert _publish(catalog, "v2", [TENANT]) == {"": bd.SUPERSEDED, TENANT: bd.PUBLISHED}

    # A late publish of v1 (the owner has moved on to v2).
    outcomes = _publish(catalog, "v1", [TENANT])

    assert outcomes[TENANT] == bd.SUPERSEDED
    assert bd.published_version(catalog.redis, TENANT, BUNDLE) == "v2"
    assert all("(v2)" in d["description"] for d in _intent(catalog.redis, TENANT)["descriptors"] if d["kind"] == "tool")
    # Superseded is final for that version: nothing for the deploy to report.
    assert deploy._discovery_failed(BUNDLE, outcomes) == []


def test_an_upgrade_publishes_the_new_version(catalog: SimpleNamespace) -> None:
    catalog.installs[(TENANT, BUNDLE)] = "v1"
    _publish(catalog, "v1", [TENANT], BundleTargeting(tenant_ids=[TENANT]))
    catalog.installs[(TENANT, BUNDLE)] = "v2"

    assert _publish(catalog, "v2", [TENANT], BundleTargeting(tenant_ids=[TENANT])) == {TENANT: bd.PUBLISHED}
    assert bd.published_version(catalog.redis, TENANT, BUNDLE) == "v2"


def test_withdrawal_removes_the_source_and_a_late_publish_does_not_write_it_back(catalog: SimpleNamespace) -> None:
    from motet.core.bundles.tenant_proxies import bundle_descriptors

    catalog.installs[(TENANT, BUNDLE)] = "v1"
    _publish(catalog, "v1", [TENANT], BundleTargeting(tenant_ids=[TENANT]))
    assert _docs(catalog)

    # Undeploy: the install goes, then the source is withdrawn.
    del catalog.installs[(TENANT, BUNDLE)]
    scopes = deploy._withdraw_bundle_discovery(BUNDLE, BundleTargeting(tenant_ids=[TENANT]), [TENANT],
                                               redis_client=catalog.redis)

    assert scopes == [TENANT]
    intent = _intent(catalog.redis, TENANT)
    assert intent["tombstone"] and intent["status"] == "applied"
    assert _docs(catalog) == []
    assert bd.published_version(catalog.redis, TENANT, BUNDLE) == ""
    assert bundle_descriptors(TENANT, BUNDLE, catalog.redis) == []

    # A publish of v1 that arrives after the undeploy finds no install and writes nothing.
    assert _publish(catalog, "v1", [TENANT], BundleTargeting(tenant_ids=[TENANT])) == {TENANT: bd.SUPERSEDED}
    assert _intent(catalog.redis, TENANT)["tombstone"]


def test_undeploy_of_a_shared_install_withdraws_from_the_owners_that_hold_a_source(
        catalog: SimpleNamespace) -> None:
    catalog.installs[(TENANT, BUNDLE)] = "v1"
    _publish(catalog, "v1", [TENANT], BundleTargeting(tenant_ids=[TENANT]))
    del catalog.installs[(TENANT, BUNDLE)]

    scopes = deploy._withdraw_bundle_discovery(BUNDLE, None, ["platform", TENANT, "acme"],
                                               redis_client=catalog.redis)

    # The platform's catalog is the targeting's; acme never had a source, so none is written for it.
    assert scopes == [None, TENANT]
    assert _intent(catalog.redis, TENANT)["tombstone"]
    assert _intent(catalog.redis, None)["tombstone"]
    assert _intent(catalog.redis, "acme") == {}


def test_a_held_lock_is_busy_and_named_by_the_deploy(catalog: SimpleNamespace,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bd, "DEPLOY_LOCK_WAIT_SECONDS", 0.0)
    for owner in ("platform", TENANT):
        catalog.installs[(owner, BUNDLE)] = "v1"
    catalog.redis.set(bd.lock_key(TENANT, BUNDLE), "another-deploy", ex=60)

    outcomes = _publish(catalog, "v1", ["platform", TENANT])

    assert outcomes == {"": bd.PUBLISHED, TENANT: bd.BUSY}
    assert deploy._discovery_failed(BUNDLE, outcomes) == [TENANT]
    assert bd.published_version(catalog.redis, TENANT, BUNDLE) == ""

    # The next publish (or propagate) of the version writes it.
    catalog.redis.delete(bd.lock_key(TENANT, BUNDLE))
    assert _publish(catalog, "v1", ["platform", TENANT]) == {"": bd.PRESENT, TENANT: bd.PUBLISHED}


def test_an_apply_that_does_not_complete_is_failed_and_leaves_the_marker_unset(
        catalog: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    catalog.installs[("platform", BUNDLE)] = "v1"
    monkeypatch.setattr("motet.core.tools.catalog_publisher.acquire_distributed_lock_sync", lambda *a, **k: None)

    outcomes = _publish(catalog, "v1", ["platform"])

    assert outcomes == {"": bd.FAILED}
    assert deploy._discovery_failed(BUNDLE, outcomes) == ["platform"]
    assert bd.published_version(catalog.redis, None, BUNDLE) == ""
    assert catalog.redis.get(bd.lock_key(None, BUNDLE)) is None


def test_tools_search_finds_the_published_bundles_tool(catalog: SimpleNamespace,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tools.builtin import tools_search
    from motet.core.tools.registry import ToolRegistry

    catalog.installs[(TENANT, BUNDLE)] = "v1"
    _publish(catalog, "v1", [TENANT], BundleTargeting(tenant_ids=[TENANT]))
    store = catalog.stores[TENANT]

    hits = store.search_functions("stop thinking", top_k=5, search_types=["tool"], tenant_id=TENANT)
    assert hits and hits[0]["name"] == f"{BUNDLE}.stop_thinking"

    # The worker holds the bundle's tool proxy; the search ranks it from the catalog.
    registry = ToolRegistry()
    registry.register(
        name=f"{BUNDLE}.stop_thinking",
        description="Stop thinking in the background and cancel the reflection schedule",
        func=lambda **_kw: {"status": "success"},
    )
    motet = SimpleNamespace(function_discovery_store=store, tenant_id=TENANT, project_id=None, principal_id=None,
                            metadata={})
    monkeypatch.setattr(tools_search, "get_motet_context_optional", lambda: motet)

    found = tools_search.run(registry, {"query": "stop thinking", "limit": 5})

    assert found["status"] == "success"
    assert [item["name"] for item in found["result"]][:1] == [f"{BUNDLE}.stop_thinking"]
    # Ranked by the catalog (the semantic path), not the registry scan.
    assert "similarity_score" in found["result"][0]
