"""
Motet - Tenant Compute Domain Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Pins the tenant compute domain contract:

    - worker_eligible_for_tenant is fail-closed: a provisioned tenant routes
      only to its own workers; platform workers never serve product traffic;
      blank checkout-pool workers are never selected.
    - TenantDomainFilter applies those rules to routing worker sets and lets
      explicit worker targeting (control-plane fan-out) pass through.
    - worker_assignment resolves the boot assignment from environment
      variables and rejects invalid ids. Claim on a blank worker sets
      ``MOTET_MCP_ENABLED=true`` before starting the tenant MCP watcher.
    - materialize_tenant_catalog writes a tenant manifest of the tenant's
      own tools and the tenant's copy of the platform blob, drops any
      platform doc a tenant catalog still holds, and rewrites nothing a
      second time.
    - ensure_tenant_index adopts a published tenant catalog and writes it
      on a platform process when missing.
    - Tenant-scoped stores may not write or remove origin=platform docs.

Dependencies:
    - motet.core.workers.worker_assignment: assignment resolution under test
    - motet.core.workers.routing.filters.tenant: eligibility + filter under test
    - motet.core.tools.tenant_catalog: catalog materialization under test
    - motet.core.tools.function_discovery_vector_store: tenant store under test
    - pytest: test runner

Usage:
    pytest tests/unit/workers/test_tenant_compute_domains.py -v

Notes:
    - No Redis, Valkey, embedding service, or Taskiq worker is required; the
      fakes implement only GET/SET/SCAN/COPY and the pipeline subset the
      materializer uses.
    - The provision tests stub create_tenant_indexes: an index is a Valkey
      Search FT.CREATE, which no in-memory fake covers. They assert the
      command asks for the tenant's indexes and never marks ready a tenant
      that lacks one.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.tools.function_discovery_vector_store import FunctionDiscoveryVectorStore
from motet.core.tools import tenant_catalog
from tests.fixtures.memory_redis import MemoryRedis
from motet.core.workers.routing.filters.tenant import (
    TenantDomainFilter,
    worker_eligible_for_tenant,
)
from motet.core.workers.routing.worker_router import (
    lifecycle_worker_allowed_for_command,
)


# ---------------------------------------------------------------------------
# worker_eligible_for_tenant
# ---------------------------------------------------------------------------


class TestWorkerEligibility:
    def test_blank_pool_worker_is_never_eligible(self):
        assert not worker_eligible_for_tenant("unassigned", "acme")
        assert not worker_eligible_for_tenant("unassigned", None)

    def test_tenant_worker_serves_only_its_tenant(self):
        assert worker_eligible_for_tenant("acme", "acme")
        assert not worker_eligible_for_tenant("acme", "globex")

    def test_platform_worker_never_serves_product_traffic(self):
        assert not worker_eligible_for_tenant("platform", "acme")
        assert worker_eligible_for_tenant("platform", None)

    def test_the_platform_tenant_routes_as_platform_work(self):
        # ``platform`` is the platform's own tenant (system work, no people), not a product pool.
        assert worker_eligible_for_tenant("platform", "platform")
        assert not worker_eligible_for_tenant("acme", "platform")
        assert not worker_eligible_for_tenant("unassigned", "platform")

    def test_no_tenant_command_stays_off_tenant_pools(self):
        assert not worker_eligible_for_tenant("acme", None)

    def test_a_row_with_no_assignment_serves_nothing(self):
        """No worker takes every tenant's work: a row naming no assignment is eligible for nothing."""
        for tenant in ("acme", "platform", None):
            assert not worker_eligible_for_tenant(None, tenant)
            assert not worker_eligible_for_tenant("", tenant)
            assert not worker_eligible_for_tenant("None", tenant)


class TestTenantDomainFilter:
    def _workers(self) -> List[Dict[str, Any]]:
        return [
            {"worker_id": "w-acme", "assigned_tenant_id": "acme"},
            {"worker_id": "w-globex", "assigned_tenant_id": "globex"},
            {"worker_id": "w-platform", "assigned_tenant_id": "platform"},
            {"worker_id": "w-blank", "assigned_tenant_id": "unassigned"},
            {"worker_id": "w-none", "assigned_tenant_id": None},
        ]

    def test_a_tenant_routes_only_to_its_pool(self):
        f = TenantDomainFilter()
        ctx = SimpleNamespace(tenant_id="acme", target_worker_id=None, require_specific_worker=False)
        ids = [w["worker_id"] for w in f.filter_workers(self._workers(), ctx)]
        assert ids == ["w-acme"]

    def test_a_tenant_with_no_worker_gets_none(self):
        f = TenantDomainFilter()
        ctx = SimpleNamespace(tenant_id="initech", target_worker_id=None, require_specific_worker=False)
        assert f.filter_workers(self._workers(), ctx) == []

    def test_explicit_target_outside_tenant_pool_is_still_filtered(self):
        """A tenant caller pinning another pool's worker gets nothing, not that worker."""
        f = TenantDomainFilter()
        for target in ("w-platform", "w-globex", "w-blank", "w-none"):
            ctx = SimpleNamespace(
                tenant_id="acme",
                target_worker_id=target,
                require_specific_worker=True,
                component="core",
                command_type="core.agent_turn",
            )
            ids = [w["worker_id"] for w in f.filter_workers(self._workers(), ctx)]
            assert target not in ids
            assert ids == ["w-acme"]

    def test_explicit_target_exempt_only_for_platform_control_plane_commands(self, monkeypatch):
        """Review item 6: a product tenant's command pinned to the lifecycle worker, or asking for a
        control-plane capability, skipped tenant filtering and could run the deploy commands there."""
        f = TenantDomainFilter()
        pin = dict(target_worker_id="platform", require_specific_worker=True, command_type="core.x")
        for component in ("platform", "core"):
            platform = SimpleNamespace(tenant_id="platform", component=component, **pin)
            assert f.filter_workers(self._workers(), platform) == self._workers()
            acme = SimpleNamespace(tenant_id="acme", component=component, **pin)
            assert f.filter_workers(self._workers(), acme) != self._workers()  # kept to its own pool

    def test_blank_claim_exempt_only_as_platform_tenant(self, monkeypatch):
        f = TenantDomainFilter()
        claim = dict(
            target_worker_id="w-blank",
            require_specific_worker=True,
            component="core",
            command_type="core.claim_tenant_worker",
        )
        assert f.filter_workers(self._workers(), SimpleNamespace(tenant_id="platform", **claim)) == self._workers()
        assert f.filter_workers(self._workers(), SimpleNamespace(tenant_id=None, **claim)) == self._workers()
        # The platform sends the claim under the claimed tenant: a whole-fleet process routes it.
        monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
        assert f.filter_workers(self._workers(), SimpleNamespace(tenant_id="acme", **claim)) == self._workers()
        # A tenant's seat routing the same claim keeps the tenant check.
        monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)
        ids = [w["worker_id"] for w in f.filter_workers(self._workers(), SimpleNamespace(tenant_id="acme", **claim))]
        assert "w-blank" not in ids

    def test_the_platform_tenant_keeps_to_platform_workers(self):
        f = TenantDomainFilter()
        ctx = SimpleNamespace(
            tenant_id="platform",
            target_worker_id=None,
            require_specific_worker=False,
        )
        ids = [w["worker_id"] for w in f.filter_workers(self._workers(), ctx)]
        assert ids == ["w-platform"]


class TestLifecycleWorkerGate:
    def test_product_tenant_excludes_lifecycle_worker(self):
        assert not lifecycle_worker_allowed_for_command("acme")

    def test_operator_and_system_work_may_use_lifecycle_worker_and_product_tenants_never(self):
        assert lifecycle_worker_allowed_for_command("platform")
        assert lifecycle_worker_allowed_for_command(None)
        assert lifecycle_worker_allowed_for_command("platform", command_type="core.deploy_bundle")
        # Review item 6: naming a platform command or the worker does not let a product tenant in.
        assert not lifecycle_worker_allowed_for_command("acme", command_type="core.deploy_bundle")
        assert not lifecycle_worker_allowed_for_command("acme", command_type="core.release_tenant_seats")
        assert not lifecycle_worker_allowed_for_command("acme", target_worker_id="platform")
        # A tenant's own seat request, addressed to the platform role, is the exception.
        pinned = dict(target_worker_id="platform")
        assert lifecycle_worker_allowed_for_command("acme", command_type="core.ensure_tenant_seat", **pinned)
        assert not lifecycle_worker_allowed_for_command("acme", command_type="core.deploy_bundle", **pinned)
        assert not lifecycle_worker_allowed_for_command("acme", command_type="core.ensure_tenant_seat")


# ---------------------------------------------------------------------------
# worker_assignment environment resolution
# ---------------------------------------------------------------------------


@pytest.fixture()
def clean_assignment(monkeypatch):
    """Reset the module-level assignment cache around each test."""
    from motet.core.workers import worker_assignment as wa

    monkeypatch.delenv(wa.ENV_ASSIGNED_TENANT, raising=False)
    monkeypatch.delenv(wa.ENV_BLANK_POOL, raising=False)
    monkeypatch.setattr(wa, "_assignment", wa._UNRESOLVED)
    yield wa
    monkeypatch.setattr(wa, "_assignment", wa._UNRESOLVED)


class TestWorkerAssignmentEnv:
    def test_no_assignment_is_a_fleet_process_and_a_worker_refuses_it(self, clean_assignment):
        wa = clean_assignment
        assert wa.get_worker_assignment() is None  # the API, the scheduler
        assert wa.assigned_product_tenant_id() is None
        assert wa.worker_event_channels() is None  # the fleet process's wildcard PSUBSCRIBE
        with pytest.raises(RuntimeError, match="has no assignment"):
            wa.require_worker_assignment()

    def test_every_assignment_satisfies_a_worker_boot(self, clean_assignment, monkeypatch):
        wa = clean_assignment
        for env, value, want in ((wa.ENV_ASSIGNED_TENANT, "acme", "acme"),
                                 (wa.ENV_ASSIGNED_TENANT, "platform", "platform"),
                                 (wa.ENV_BLANK_POOL, "1", "unassigned")):
            monkeypatch.setattr(wa, "_assignment", wa._UNRESOLVED)
            monkeypatch.delenv(wa.ENV_ASSIGNED_TENANT, raising=False)
            monkeypatch.delenv(wa.ENV_BLANK_POOL, raising=False)
            monkeypatch.setenv(env, value)
            assert wa.require_worker_assignment() == want

    def test_tenant_assignment(self, clean_assignment, monkeypatch):
        wa = clean_assignment
        monkeypatch.setenv(wa.ENV_ASSIGNED_TENANT, "Acme")
        assert wa.get_worker_assignment() == "acme"
        assert wa.assigned_product_tenant_id() == "acme"
        channels = wa.worker_event_channels()
        assert channels == ["acme:events:channel", "motet:events:channel"]

    def test_blank_pool_flag_wins(self, clean_assignment, monkeypatch):
        wa = clean_assignment
        monkeypatch.setenv(wa.ENV_BLANK_POOL, "true")
        monkeypatch.setenv(wa.ENV_ASSIGNED_TENANT, "acme")
        assert wa.get_worker_assignment() == wa.ASSIGNMENT_UNASSIGNED
        assert wa.is_blank_pool_worker()
        assert wa.assigned_product_tenant_id() is None
        assert wa.worker_event_channels() == ["motet:events:channel"]

    def test_platform_assignment(self, clean_assignment, monkeypatch):
        wa = clean_assignment
        monkeypatch.setenv(wa.ENV_ASSIGNED_TENANT, "platform")
        assert wa.is_platform_worker()
        assert wa.assigned_product_tenant_id() is None
        assert wa.worker_event_channels() == ["motet:events:channel"]

    def test_invalid_tenant_id_refuses_to_start(self, clean_assignment, monkeypatch):
        """Review item 25: a worker meant for one tenant quietly served every tenant."""
        wa = clean_assignment
        monkeypatch.setenv(wa.ENV_ASSIGNED_TENANT, "not a slug!!")
        with pytest.raises(RuntimeError, match="not a usable tenant id"):
            wa.get_worker_assignment()

    def test_a_domain_that_cannot_be_read_enforces_isolation_and_is_not_cached(self, monkeypatch):
        """Review item 26: a Redis error (or a record that does not validate) read as "no domain" for
        15 s; a failed lookup counts as a domain (the wake decides) and is not cached."""
        import motet.core.tenancy.tenant_domains as td

        td.invalidate_domain_cache()
        calls = []

        class _Down:
            def get_domain(self, tid):
                calls.append(tid)
                raise RuntimeError("redis down")

        monkeypatch.setattr(td, "TenantDomainRegistry", _Down)
        assert td.tenant_domain_is_enforced("acme") is True  # counts as a domain
        assert td.get_tenant_domain("acme") is None  # callers that want the record get none
        assert len(calls) == 2  # the failure was not cached

        class _Empty:
            def get_domain(self, tid):
                return None

        monkeypatch.setattr(td, "TenantDomainRegistry", _Empty)
        td.invalidate_domain_cache()
        assert td.tenant_domain_is_enforced("acme") is False  # no domain: a routing miss is no wake
        td.invalidate_domain_cache()


    def test_a_tenant_whose_valkey_is_going_to_sleep_is_answered_from_its_record(self, monkeypatch):
        """A page over tenants reads a tenant falling asleep: its Valkey answers ASLEEP, so the stored record answers
        (no error, no wake), and that answer is cached like any other."""
        import motet.core.tenancy.tenant_domains as td

        td.invalidate_domain_cache()
        stored = SimpleNamespace(tenant_id="acme", requests_per_minute=7)
        calls = []
        errors = []

        class _Asleep:
            def get_domain(self, tid):
                calls.append(("projection", tid))
                raise RuntimeError("ASLEEP tenant 'acme''s Valkey is going to sleep")

            def stored_domains(self, tids):
                calls.append(("record", tuple(tids)))
                return {"acme": stored}

        monkeypatch.setattr(td, "TenantDomainRegistry", _Asleep)
        monkeypatch.setattr(td.logger, "error", lambda *a, **k: errors.append((a, k)))
        assert td.get_tenant_domain("acme") is stored
        assert td.get_tenant_domain("acme") is stored  # cached
        assert calls == [("projection", "acme"), ("record", ("acme",))] and errors == []
        td.invalidate_domain_cache()


# ---------------------------------------------------------------------------
# tenant_catalog materialization
# ---------------------------------------------------------------------------


def _platform_manifest(entries: Dict[str, Dict[str, Any]]) -> str:
    payload = {
        "embedding_model": "google/embeddinggemma-2",
        "entry_schema_version": FunctionDiscoveryVectorStore._ENTRY_SCHEMA_VERSION,
        "index_name": "imf_function_discovery_idx",
        "index_version": len(entries),
        "id_to_entry": entries,
    }
    return FunctionDiscoveryVectorStore._encode_manifest(payload)


def _catalog_redis(monkeypatch: pytest.MonkeyPatch, platform: Dict[str, List[float]]) -> MemoryRedis:
    """One keyspace for the materializer and the blob's binary client, holding a platform catalog of ``platform``."""
    from array import array

    r = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_binary_redis_client", lambda *_a, **_k: r)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: r)
    monkeypatch.setattr(tenant_catalog, "_ensure_tenant_ft_index", lambda *a, **k: None)
    if platform:
        r.set("motet:function_discovery:manifest", _platform_manifest({d: {"name": d} for d in platform}))
        for doc_id, vector in platform.items():
            r.hset(f"motet:fd:{doc_id}", mapping={"doc_id": doc_id, "embedding": array("f", vector).tobytes()})
    return r


class TestMaterializeTenantCatalog:
    def test_a_tenant_gets_an_index_its_own_manifest_and_the_platform_blob(self, monkeypatch):
        from motet.core.tools import catalog_blob

        r = _catalog_redis(monkeypatch, {"tool:web_search": [1.0, 0.0], "command:core.help": [0.0, 1.0]})

        stats = tenant_catalog.materialize_tenant_catalog("acme", redis_client=r, embedding_dim=2)

        assert stats["manifest_written"] is True and stats["index_version"] == 0 and stats["blob_version"]
        tenant_payload = FunctionDiscoveryVectorStore._decode_manifest(r.get("acme:function_discovery:manifest"))
        assert tenant_payload["index_name"] == tenant_catalog.tenant_index_name("acme")
        assert tenant_payload["id_to_entry"] == {}  # the platform's entries are not the tenant catalog's
        version, blob = catalog_blob.load_tenant_blob("acme", redis_client=r)
        assert version == stats["blob_version"] and blob is not None
        assert sorted(blob.ids) == ["command:core.help", "tool:web_search"]
        assert all(entry["origin"] == "platform" for entry in blob.entries.values())
        assert not any(key.startswith("acme:fd:") for key in r.scan_iter("acme:fd:*"))  # no platform doc copied

    def test_platform_docs_left_in_a_tenant_catalog_are_dropped_and_tenant_tools_kept(self, monkeypatch):
        r = _catalog_redis(monkeypatch, {"tool:web_search": [1.0, 0.0]})
        r.set("acme:function_discovery:manifest", _platform_manifest({
            "tool:web_search": {"name": "web_search", "origin": "platform"},
            "tool:acme_special": {"name": "acme_special", "origin": "tenant"},
        }))
        r.hset("acme:fd:tool:web_search", mapping={"doc_id": "tool:web_search"})
        r.hset("acme:fd:tool:acme_special", mapping={"doc_id": "tool:acme_special"})

        stats = tenant_catalog.materialize_tenant_catalog("acme", redis_client=r, embedding_dim=2)

        assert stats["platform_docs_dropped"] == 1 and stats["index_version"] == 1
        kept = FunctionDiscoveryVectorStore._decode_manifest(r.get("acme:function_discovery:manifest"))
        assert list(kept["id_to_entry"]) == ["tool:acme_special"]
        assert not r.exists("acme:fd:tool:web_search") and r.exists("acme:fd:tool:acme_special")

    def test_a_second_run_rewrites_nothing(self, monkeypatch):
        r = _catalog_redis(monkeypatch, {"tool:web_search": [1.0, 0.0]})
        first = tenant_catalog.materialize_tenant_catalog("acme", redis_client=r, embedding_dim=2)
        manifest = r.get("acme:function_discovery:manifest")
        second = tenant_catalog.materialize_tenant_catalog("acme", redis_client=r, embedding_dim=2)
        assert second["manifest_written"] is False and second["blob_version"] == first["blob_version"]
        assert r.get("acme:function_discovery:manifest") == manifest

    def test_without_a_platform_catalog_the_tenant_still_gets_its_manifest(self, monkeypatch):
        r = _catalog_redis(monkeypatch, {})
        stats = tenant_catalog.materialize_tenant_catalog("acme", redis_client=r, embedding_dim=2)
        assert stats["manifest_written"] is True and stats["blob_version"] == ""

    def test_reserved_tenant_id_is_rejected(self):
        with pytest.raises(ValueError):
            tenant_catalog.materialize_tenant_catalog("platform", redis_client=MemoryRedis())


# ---------------------------------------------------------------------------
# ensure_tenant_index boot path
# ---------------------------------------------------------------------------


def _tenant_store(tenant_id: str = "acme") -> FunctionDiscoveryVectorStore:
    store = FunctionDiscoveryVectorStore.__new__(FunctionDiscoveryVectorStore)
    store.tenant_id = tenant_id
    store._initialized = False
    store._index_version = 0
    store._id_to_entry = {}
    store._removed_doc_ids = set()
    store._keyword_index_cache = None
    store.embedding_model = "google/embeddinggemma-2"
    store.persist_dir = "/nonexistent"
    store._manifest_path = ""
    store._redis_client = None
    store._embedding_dim = 384
    store._valkey_index_name = f"imf_function_discovery_idx_{tenant_id}"
    store._valkey_key_prefix = f"{tenant_id}:fd:"
    store._shared_manifest_key = f"{tenant_id}:function_discovery:manifest"
    store._initialize_hybrid_retriever = lambda: None  # type: ignore[method-assign]
    return store


class TestEnsureTenantIndex:
    def test_adopts_published_tenant_catalog(self, monkeypatch):
        store = _tenant_store()
        monkeypatch.setattr(store, "_load_existing_index", lambda: True)
        outcome = store.ensure_tenant_index(
            None, None, lock_factory=lambda: None, sleep_fn=lambda _s: None
        )
        assert outcome == "loaded"

    def test_materializes_when_publisher_has_not_run(self, monkeypatch):
        store = _tenant_store()
        loads = iter([False, True])  # miss before the catalog is ready, adopt after
        monkeypatch.setattr(store, "_load_existing_index", lambda: next(loads))
        monkeypatch.setattr(
            tenant_catalog,
            "materialize_tenant_catalog",
            lambda tid, **kw: {"manifest_written": True, "index_version": 3, "platform_docs_dropped": 0,
                               "blob_version": "v1"},
        )
        outcome = store.ensure_tenant_index(
            None,
            None,
            lock_factory=lambda: None,
            wait_timeout_seconds=0.0,
            sleep_fn=lambda _s: None,
        )
        assert outcome == "materialized"

    def test_missing_without_canonical_catalog_does_not_rebuild(self, monkeypatch):
        store = _tenant_store()
        monkeypatch.setattr(store, "_load_existing_index", lambda: False)
        monkeypatch.setattr(
            tenant_catalog,
            "materialize_tenant_catalog",
            lambda tid, **kw: {"manifest_written": False, "index_version": 0, "platform_docs_dropped": 0,
                               "blob_version": ""},
        )
        seen: Dict[str, Any] = {}

        def _fake_rebuild(*args: Any, **kwargs: Any) -> None:
            seen["called"] = True

        monkeypatch.setattr(store, "_initialize_hybrid_retriever", _fake_rebuild)
        outcome = store.ensure_tenant_index(
            None,
            None,
            lock_factory=lambda: None,
            wait_timeout_seconds=0.0,
            sleep_fn=lambda _s: None,
        )
        assert outcome == "missing"
        assert seen.get("called") is not True

    def test_requires_tenant_scope(self):
        store = _tenant_store()
        store.tenant_id = None
        with pytest.raises(RuntimeError):
            store.ensure_tenant_index(None, None, lock_factory=lambda: None, sleep_fn=lambda _s: None)


# ---------------------------------------------------------------------------
# Ownership guard
# ---------------------------------------------------------------------------


class TestOriginOwnership:
    def test_tenant_store_cannot_write_platform_docs(self):
        store = _tenant_store()
        store._id_to_entry = {
            "tool:web_search": {"name": "web_search", "origin": "platform"},
            "tool:acme_special": {"name": "acme_special", "origin": "tenant"},
        }
        assert not store._may_write_doc("tool:web_search")
        assert store._may_write_doc("tool:acme_special")
        assert store._may_write_doc("tool:brand_new")  # new doc → tenant extra

    def test_platform_store_owns_everything(self):
        store = _tenant_store()
        store.tenant_id = None
        store._id_to_entry = {"tool:web_search": {"origin": "platform"}}
        assert store._may_write_doc("tool:web_search")

    def test_owned_origin_tag(self):
        store = _tenant_store()
        assert store._owned_origin() == "tenant"
        store.tenant_id = None
        assert store._owned_origin() == "platform"


# ---------------------------------------------------------------------------
# Fleet: provision command, one-way checkout, tenant rate budget, slot sizing
# ---------------------------------------------------------------------------


class _FakeDomainRegistry:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    records: Dict[str, SimpleNamespace] = {}
    statuses: Dict[str, str] = {}

    def upsert_domain(self, *, tenant_id: str, **kwargs: Any) -> SimpleNamespace:
        record = SimpleNamespace(
            tenant_id=tenant_id,
            tier=kwargs.get("tier", "standard"),
            to_dict=lambda: {"tenant_id": tenant_id, "status": "ready"},
        )
        type(self).records[tenant_id] = record
        return record

    def set_status(self, tenant_id: str, status: str) -> None:
        type(self).statuses[tenant_id] = status

    def get_domain(self, tenant_id: str) -> Any:
        return type(self).records.get(tenant_id)


class TestProvisionTenantCommand:
    def test_provision_writes_record_and_materializes_catalog(self, monkeypatch):
        import motet.core.tenancy.search_indexes as search_indexes
        import motet.core.tenancy.tenant_domains as td
        import motet.core.tools.tenant_catalog as tc
        from motet.core.commands.builtin.tenancy import provision_tenant
        from motet.core.commands.command_data_classes import ProvisionTenantData

        _FakeDomainRegistry.records = {}
        _FakeDomainRegistry.statuses = {}
        monkeypatch.setattr(td, "TenantDomainRegistry", _FakeDomainRegistry)
        materialized: Dict[str, Any] = {}

        def _fake_materialize(tenant_id: str, **kwargs: Any) -> Dict[str, Any]:
            materialized["tenant_id"] = tenant_id
            return {"manifest_written": True, "index_version": 5, "platform_docs_dropped": 0, "blob_version": "v1"}

        monkeypatch.setattr(tc, "materialize_tenant_catalog", _fake_materialize)
        indexed: List[str] = []

        def _fake_create_indexes(tenant_ids: Any, **kwargs: Any) -> Dict[str, Dict[str, str]]:
            indexed.extend(tenant_ids)
            return {tid: {"artifact_index": "ready", "memory_index": "ready"} for tid in tenant_ids}

        monkeypatch.setattr(search_indexes, "create_tenant_indexes", _fake_create_indexes)

        result = provision_tenant.__wrapped__(
            data=ProvisionTenantData(tenant_id="acme", requested_by="admin"),
            motet=SimpleNamespace(tenant_id="platform"),
        )

        assert materialized["tenant_id"] == "acme"
        assert indexed == ["acme"]
        assert _FakeDomainRegistry.statuses["acme"] == "ready"
        assert result["catalog"]["blob_version"] == "v1"
        assert result["catalog"]["artifact_index"] == "ready"
        assert result["catalog"]["memory_index"] == "ready"

    @pytest.mark.parametrize("failed", ["artifact_index", "memory_index"])
    def test_a_tenant_without_one_of_its_indexes_is_never_ready(self, monkeypatch, failed):
        import motet.core.tenancy.search_indexes as search_indexes
        import motet.core.tenancy.tenant_domains as td
        import motet.core.tools.tenant_catalog as tc
        from motet.core.commands.builtin.tenancy import provision_tenant
        from motet.core.commands.command_data_classes import ProvisionTenantData

        _FakeDomainRegistry.records = {}
        _FakeDomainRegistry.statuses = {}
        monkeypatch.setattr(td, "TenantDomainRegistry", _FakeDomainRegistry)
        monkeypatch.setattr(tc, "materialize_tenant_catalog", lambda _tid, **_k: {})
        outcome = {"artifact_index": "ready", "memory_index": "ready", failed: "failed: ConnectionError"}
        monkeypatch.setattr(search_indexes, "create_tenant_indexes", lambda tids, **_k: {t: outcome for t in tids})

        with pytest.raises(RuntimeError, match=f"{failed}.*ConnectionError"):
            provision_tenant.__wrapped__(data=ProvisionTenantData(tenant_id="acme"),
                                         motet=SimpleNamespace(tenant_id="platform"))
        assert "acme" not in _FakeDomainRegistry.statuses

    def test_provision_fails_loudly_when_catalog_copy_fails(self, monkeypatch):
        import motet.core.tenancy.tenant_domains as td
        import motet.core.tools.tenant_catalog as tc
        from motet.core.commands.builtin.tenancy import provision_tenant
        from motet.core.commands.command_data_classes import ProvisionTenantData

        _FakeDomainRegistry.records = {}
        _FakeDomainRegistry.statuses = {}
        monkeypatch.setattr(td, "TenantDomainRegistry", _FakeDomainRegistry)

        def _boom(tenant_id: str, **kwargs: Any) -> Dict[str, Any]:
            raise RuntimeError("redis down")

        monkeypatch.setattr(tc, "materialize_tenant_catalog", _boom)

        with pytest.raises(RuntimeError, match="materialization failed"):
            provision_tenant.__wrapped__(
                data=ProvisionTenantData(tenant_id="acme"),
                motet=SimpleNamespace(tenant_id="platform"),
            )

    def test_tenancy_commands_refuse_product_tenant_envelopes(self, monkeypatch):
        """No trusted roles reach a command; the envelope's tenant is the gate."""
        import motet.core.tenancy.tenant_domains as td
        from motet.core.commands.builtin.tenancy import (
            claim_tenant_worker,
            ensure_tenant_seat,
            provision_tenant,
        )
        from motet.core.commands.command_data_classes import (
            ClaimTenantWorkerData,
            EnsureTenantSeatData,
            ProvisionTenantData,
        )

        monkeypatch.setattr(td, "TenantDomainRegistry", _FakeDomainRegistry)
        _FakeDomainRegistry.records = {}
        _FakeDomainRegistry.statuses = {}
        acme = SimpleNamespace(tenant_id="acme")
        with pytest.raises(PermissionError, match="core.provision_tenant is a platform operation"):
            provision_tenant.__wrapped__(data=ProvisionTenantData(tenant_id="acme"), motet=acme)
        # A tenant's envelope reaches only its own tenant: a claim or wake for another is refused,
        # and a tenant's own wake may not pick the seat.
        with pytest.raises(PermissionError, match="core.claim_tenant_worker"):
            claim_tenant_worker.__wrapped__(data=ClaimTenantWorkerData(tenant_id="globex"), motet=acme)
        with pytest.raises(PermissionError, match="core.ensure_tenant_seat"):
            ensure_tenant_seat.__wrapped__(data=EnsureTenantSeatData(tenant_id="globex"), motet=acme)
        with pytest.raises(PermissionError, match="core.ensure_tenant_seat"):
            ensure_tenant_seat.__wrapped__(data=EnsureTenantSeatData(tenant_id="acme", worker_id="mcp_x"), motet=acme)
        with pytest.raises(PermissionError, match="'\\(none\\)'"):
            provision_tenant.__wrapped__(
                data=ProvisionTenantData(tenant_id="acme"), motet=SimpleNamespace(tenant_id="")
            )
        # Domain stays in provisioning — never silently ready without a catalog.
        assert "acme" not in _FakeDomainRegistry.statuses
        # Review item 24: the domain list names every tenant's sizing and workers.
        from motet.core.commands.builtin.tenancy import tenant_domain_list
        from motet.core.commands.command_data_classes import TenantDomainListData

        with pytest.raises(PermissionError, match="core.tenant_domain_list is a platform operation"):
            tenant_domain_list.__wrapped__(data=TenantDomainListData(), motet=acme)
        monkeypatch.setattr(td, "TenantDomainRegistry", lambda: SimpleNamespace(list_domains=lambda: []))
        listed = tenant_domain_list.__wrapped__(data=TenantDomainListData(), motet=SimpleNamespace(tenant_id="platform"))
        assert listed["domains"] == []


class TestClaimUnderTheClaimedTenant:
    def test_ensure_sends_the_claim_under_the_tenant_it_claims_for(self, monkeypatch):
        """A leased seat is refused the platform's key: a platform-tenant claim could not be answered."""
        import motet.core.distributed.seats.tenant as seats_tenant
        import motet.core.workers.worker_utils as wu
        from motet.core.commands.builtin.tenancy import ensure_tenant_seat
        from motet.core.commands.command_data_classes import EnsureTenantSeatData

        monkeypatch.setattr(wu, "get_worker_id", lambda: "platform_a")
        monkeypatch.setattr("motet.core.workers.worker_assignment.is_platform_worker", lambda: True)
        monkeypatch.setattr(seats_tenant, "ensure_tenant_seat",
                            lambda **kw: kw["claim_blank"]("core_a1b2c3d4", kw["tenant_id"]))
        sent = []
        platform = SimpleNamespace(
            tenant_id="platform", task_id="t1", conversation_id="c1", principal_id="svc", project_id="default",
            command_id="parent-1", do=lambda child, **kw: sent.append(child) or {"claimed": True},
        )
        assert ensure_tenant_seat.__wrapped__(data=EnsureTenantSeatData(tenant_id="acme"), motet=platform) == {"claimed": True}
        child = sent[0]
        assert child.distributed_context.tenant_id == "acme"
        assert child.distributed_context.target_worker_id == "core_a1b2c3d4"
        assert child.data.tenant_id == "acme"


class TestOneWayCheckout:
    def test_claim_refused_on_non_blank_worker(self, clean_assignment, monkeypatch):
        wa = clean_assignment
        monkeypatch.setenv(wa.ENV_ASSIGNED_TENANT, "acme")
        import motet.core.tenancy.tenant_domains as td

        monkeypatch.setattr(
            td, "get_tenant_domain", lambda tid: SimpleNamespace(tenant_id="globex")
        )
        with pytest.raises(RuntimeError, match="one-way"):
            wa.claim_tenant_assignment("globex", worker_id="w1")

    def test_claim_refused_without_provisioned_domain(self, clean_assignment, monkeypatch):
        wa = clean_assignment
        monkeypatch.setenv(wa.ENV_BLANK_POOL, "true")
        import motet.core.tenancy.tenant_domains as td

        monkeypatch.setattr(td, "get_tenant_domain", lambda tid: None)
        with pytest.raises(RuntimeError, match="no provisioned domain"):
            wa.claim_tenant_assignment("acme", worker_id="w1")

    def test_claim_enables_mcp_before_watcher(self, clean_assignment, monkeypatch):
        import os

        wa = clean_assignment
        monkeypatch.setenv(wa.ENV_BLANK_POOL, "true")
        monkeypatch.delenv("MOTET_MCP_ENABLED", raising=False)
        import motet.core.tenancy.tenant_domains as td

        monkeypatch.setattr(
            td, "get_tenant_domain",
            lambda tid: SimpleNamespace(tenant_id="acme"),
        )

        class _Ready:
            def move_to_tenant(self, worker_id, tid):
                return True

        import motet.core.distributed.worker_readiness as wr
        import motet.core.workers.taskiq_app as tq

        monkeypatch.setattr(wr, "get_readiness_service", lambda: _Ready())
        # The claim's stream move: listen on the tenant stream, move the rows (``then``), carry over.
        monkeypatch.setattr(tq, "move_listen_stream", lambda worker_id, tid, then=None: then() or {"moved": 0})

        class _Obs:
            def request_resubscribe(self, channels):
                return None

        import motet.core.workers.event_observer_manager as eom

        monkeypatch.setattr(eom, "get_event_observer_manager", lambda: _Obs())

        seen: dict = {}

        def _watch(worker_id, tool_registry):
            seen["enabled"] = os.environ.get("MOTET_MCP_ENABLED")
            seen["manager"] = os.environ.get("MOTET_MCP_MANAGER_ID")
            seen["tenant"] = os.environ.get(wa.ENV_ASSIGNED_TENANT)

        import motet.core.workers.mcp_watcher as mcp

        monkeypatch.setattr(mcp, "ensure_mcp_watcher_started", _watch)

        import motet.core.workers.tasks as tasks

        monkeypatch.setattr(
            tasks, "_worker_context_cache", {os.getpid(): {"tool_registry": object()}}
        )
        monkeypatch.setattr(
            tasks, "activate_tenant_discovery_store", lambda tid: {"ok": True}
        )
        monkeypatch.setattr(tasks, "reconcile_function_discovery", lambda wid: None)

        import motet.core.bundles.bundle_reload as br

        monkeypatch.setattr(br, "sync_installs", lambda reason: {})

        steps = wa.claim_tenant_assignment("acme", worker_id="w1")
        assert seen["enabled"] == "true"
        # The watcher finds its tenant from the assignment; the claim names no MCP manager.
        assert seen["manager"] is None and seen["tenant"] == "acme" and "manager_id" not in steps
        assert steps["mcp_watcher"] == "started"
        assert os.environ["MOTET_MCP_ENABLED"] == "true"

    def test_claim_starts_watcher_after_bundle_catchup(self, clean_assignment, monkeypatch):
        """The MCP watcher starts last so its background catch-up (parallel
        list_tools + registration) cannot starve bundle loading of CPU."""
        import os

        wa = clean_assignment
        monkeypatch.setenv(wa.ENV_BLANK_POOL, "true")
        import motet.core.tenancy.tenant_domains as td

        monkeypatch.setattr(
            td, "get_tenant_domain",
            lambda tid: SimpleNamespace(tenant_id="acme"),
        )

        class _Ready:
            def move_to_tenant(self, worker_id, tid):
                return True

        import motet.core.distributed.worker_readiness as wr
        import motet.core.workers.taskiq_app as tq

        monkeypatch.setattr(wr, "get_readiness_service", lambda: _Ready())
        # The claim's stream move: listen on the tenant stream, move the rows (``then``), carry over.
        monkeypatch.setattr(tq, "move_listen_stream", lambda worker_id, tid, then=None: then() or {"moved": 0})

        class _Obs:
            def request_resubscribe(self, channels):
                return None

        import motet.core.workers.event_observer_manager as eom

        monkeypatch.setattr(eom, "get_event_observer_manager", lambda: _Obs())

        order: list = []

        import motet.core.workers.mcp_watcher as mcp

        monkeypatch.setattr(
            mcp, "ensure_mcp_watcher_started",
            lambda worker_id, tool_registry: order.append("mcp_watcher"),
        )

        import motet.core.workers.tasks as tasks

        monkeypatch.setattr(
            tasks, "_worker_context_cache", {os.getpid(): {"tool_registry": object()}}
        )
        monkeypatch.setattr(
            tasks, "activate_tenant_discovery_store",
            lambda tid: order.append("discovery_activate") or "adopted",
        )
        monkeypatch.setattr(
            tasks, "reconcile_function_discovery",
            lambda wid: order.append("discovery_reconcile"),
        )

        import motet.core.bundles.bundle_reload as br

        monkeypatch.setattr(
            br, "sync_installs",
            lambda reason: order.append("bundle_catchup") or {},
        )

        steps = wa.claim_tenant_assignment("acme", worker_id="w1")
        assert order == [
            "discovery_activate",
            "bundle_catchup",
            "discovery_reconcile",
            "mcp_watcher",
        ]
        assert steps["mcp_watcher"] == "started"


class TestTenantRateBudget:
    def _limiter(self):
        from motet.core.security.ratelimit import RateLimiter

        return RateLimiter(backend="memory", limit_per_minute=1000, window_seconds=60)

    def test_budget_enforced_from_domain_record(self, monkeypatch):
        from fastapi import HTTPException
        import motet.core.tenancy.tenant_domains as td

        monkeypatch.setattr(
            td, "get_tenant_domain", lambda tid: SimpleNamespace(requests_per_minute=2)
        )
        limiter = self._limiter()
        limiter.check_tenant("acme")
        limiter.check_tenant("acme")
        with pytest.raises(HTTPException) as exc:
            limiter.check_tenant("acme")
        assert exc.value.status_code == 429

    def test_no_budget_means_no_aggregate_cap(self, monkeypatch):
        import motet.core.tenancy.tenant_domains as td

        monkeypatch.setattr(
            td, "get_tenant_domain", lambda tid: SimpleNamespace(requests_per_minute=0)
        )
        limiter = self._limiter()
        for _ in range(50):
            limiter.check_tenant("acme")  # never raises

    def test_missing_domain_skips_check(self, monkeypatch):
        import motet.core.tenancy.tenant_domains as td

        monkeypatch.setattr(td, "get_tenant_domain", lambda tid: None)
        self._limiter().check_tenant("acme")


class TestTieredWorkerSizing:
    def test_tenant_worker_advertises_domain_slots(self, clean_assignment, monkeypatch):
        wa = clean_assignment
        monkeypatch.setenv(wa.ENV_ASSIGNED_TENANT, "acme")
        monkeypatch.delenv("MOTET_WORKER_CONCURRENCY", raising=False)
        import motet.core.tenancy.tenant_domains as td

        monkeypatch.setattr(
            td, "get_tenant_domain", lambda tid: SimpleNamespace(slots_per_worker=100)
        )
        from motet.core.workers.parent_coordinator import get_worker_concurrency_from_args

        assert get_worker_concurrency_from_args() == 100

    def test_explicit_env_wins_over_domain(self, clean_assignment, monkeypatch):
        wa = clean_assignment
        monkeypatch.setenv(wa.ENV_ASSIGNED_TENANT, "acme")
        monkeypatch.setenv("MOTET_WORKER_CONCURRENCY", "42")
        from motet.core.workers.parent_coordinator import get_worker_concurrency_from_args

        assert get_worker_concurrency_from_args() == 42


def test_discovery_instance_key_ignores_product_motet_env(monkeypatch):
    """A discovery instance's key names the discovery project, whatever project the process runs in."""
    monkeypatch.setenv("MOTET_PROJECT_ID", "prod")
    from motet.core.mcp.protocol import (
        MCP_DISCOVERY_PROJECT_ID,
        MCP_DISCOVERY_TENANT_ID,
        LifecycleDuration,
        Visibility,
        generate_instance_key,
    )

    assert MCP_DISCOVERY_PROJECT_ID == "default"
    key = generate_instance_key(
        service_id="weather",
        visibility=Visibility.PROJECT,
        lifecycle_duration=LifecycleDuration.PERMANENT,
        project_id=MCP_DISCOVERY_PROJECT_ID,
        tenant_id=MCP_DISCOVERY_TENANT_ID,
    )
    assert key == "weather:discovery-tenant:default"
    assert "prod" not in key


class TestGhostRowsAreNotPublished:
    """A minted seat's roster row that no fresh host observation lists takes a command into a
    timeout instead of a wake (dev-ec2, after a recut killed the seats). The roster publisher
    leaves it out; the tenant filter does not judge it."""

    def _rows(self) -> List[Dict[str, Any]]:
        return [
            {"worker_id": "core_alive", "assigned_tenant_id": "acme", "lifecycle_backend": "firecracker"},
            {"worker_id": "core_gone", "assigned_tenant_id": "acme", "lifecycle_backend": "firecracker"},
            {"worker_id": "core_compose", "assigned_tenant_id": "acme", "lifecycle_backend": None},
        ]

    def test_ghost_rows_are_left_out_when_the_hosts_have_been_observed(self):
        from motet.core.distributed.tenant_roster import is_ghost_row

        kept = [r["worker_id"] for r in self._rows() if not is_ghost_row(r, {"core_alive"})]
        assert kept == ["core_alive", "core_compose"]

    def test_unknown_observation_keeps_every_row(self):
        from motet.core.distributed.tenant_roster import is_ghost_row

        assert not any(is_ghost_row(r, None) for r in self._rows())

    def test_the_tenant_filter_keeps_every_row_of_the_tenant(self):
        chosen = TenantDomainFilter().filter_workers(self._rows(), SimpleNamespace(tenant_id="acme"))
        assert [w["worker_id"] for w in chosen] == ["core_alive", "core_gone", "core_compose"]
