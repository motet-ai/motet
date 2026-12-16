"""
Motet - Tenant / Project Catalog Registry Unit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    Unit tests for TenantRegistry catalog CRUD on the in-memory record (every
    tenant has the project ``default``, which cannot be deleted or disabled), and the
    tenant projection: the index holds every tenant with a catalog row or
    a domain, the reconcile rebuilds a flushed projection and drops ghosts,
    and an older projection never overwrites a newer one.

Usage:
    pytest tests/unit/core/test_tenant_registry.py -q
"""

from __future__ import annotations

import pytest

from motet.core.tenancy import tenant_registry as tr
from motet.core.tenancy.tenant_registry import (
    ProjectNotFoundError,
    TenantConflictError,
    TenantNotFoundError,
    TenantRegistry,
    TenantValidationError,
)
from motet.core.tenancy.tenant_projection import TENANT_INDEX_KEY, project_tenant, reconcile_tenant_projection, revision_key
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> TenantRegistry:
    fake = MemoryRedis()
    monkeypatch.setattr(tr, "get_sync_redis_client", lambda _cid: fake)
    return TenantRegistry()


def test_create_list_get_tenant_and_project(registry: TenantRegistry) -> None:
    tenant = registry.create_tenant(tenant_id="Acme", name="Acme Corp")
    assert tenant.id == "acme"
    project = registry.create_project(
        tenant_id="acme",
        project_id="Research",
        name="Research",
    )
    assert project.id == "research"
    assert project.tenant_id == "acme"

    listed = registry.list_tenants(include_projects=True)
    assert len(listed) == 1
    assert listed[0].id == "acme"
    assert listed[0].projects is not None
    assert [p.id for p in listed[0].projects] == ["default", "research"]

    fetched = registry.get_project("acme", "research")
    assert fetched.name == "Research"


def test_a_tenant_with_no_valkey_of_its_own_yet_is_refused_and_nothing_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each tenant has its own Valkey on a stack of tenant Valkey seats, and a new one has none until it is
    provisioned: creating it first left a record with no working state and no encryption key."""
    from motet.core.distributed.plane_router import TenantValkeyUnmapped

    class Unmapped(MemoryRedis):
        def exists(self, *keys: str) -> int:
            if any(":orbit:" in key or key.startswith("orbit:") or "{orbit}" in key for key in keys):
                raise TenantValkeyUnmapped("tenant 'orbit' has no Valkey of its own (it is not provisioned)")
            return super().exists(*keys)

    monkeypatch.setattr(tr, "get_sync_redis_client", lambda _cid: Unmapped())
    registry = TenantRegistry()
    with pytest.raises(TenantValkeyUnmapped):
        registry.create_tenant(tenant_id="orbit", name="Orbit Labs")
    assert registry.record.get_tenant("orbit") is None
    with pytest.raises(TenantNotFoundError):
        registry.get_tenant("orbit")
    assert registry.create_tenant(tenant_id="acme").id == "acme"


def test_a_new_tenants_id_is_checked_before_anything_is_started(registry: TenantRegistry) -> None:
    assert registry.check_new_tenant("Orbit") == "orbit"
    registry.create_tenant(tenant_id="orbit")
    with pytest.raises(TenantConflictError):
        registry.check_new_tenant("orbit")
    with pytest.raises(TenantValidationError):
        registry.check_new_tenant("default")
    with pytest.raises(TenantValidationError):
        registry.check_new_tenant("fresh", "paused")


def test_a_new_tenant_has_its_default_project_which_cannot_be_deleted(registry: TenantRegistry) -> None:
    registry.create_tenant(tenant_id="acme")
    default = registry.get_project("acme", tr.DEFAULT_PROJECT_ID)
    assert (default.id, default.name, default.status) == ("default", "Default", "active")
    with pytest.raises(TenantValidationError, match="default project"):
        registry.delete_project("acme", "default")
    with pytest.raises(TenantValidationError, match="default project cannot be disabled"):
        registry.update_project("acme", "default", status="disabled")
    registry.create_project(tenant_id="acme", project_id="research")
    registry.delete_project("acme", "research")
    assert [p.id for p in registry.list_projects("acme")] == ["default"]


def test_ensure_default_project_restores_a_missing_default(registry: TenantRegistry) -> None:
    registry.create_tenant(tenant_id="acme")
    registry.record.delete_project("acme", "default")
    assert registry.ensure_default_project("acme") is True
    assert registry.ensure_default_project("acme") is False
    assert registry.get_project("acme", "default").status == "active"
    with pytest.raises(TenantNotFoundError):
        registry.ensure_default_project("globex")


def test_conflict_and_not_found(registry: TenantRegistry) -> None:
    registry.create_tenant(tenant_id="acme")
    with pytest.raises(TenantConflictError):
        registry.create_tenant(tenant_id="acme")
    with pytest.raises(TenantNotFoundError):
        registry.get_tenant("missing")
    with pytest.raises(ProjectNotFoundError):
        registry.get_project("acme", "research")


def test_update_and_status_filter(registry: TenantRegistry) -> None:
    registry.create_tenant(tenant_id="acme", name="Acme")
    registry.create_project(tenant_id="acme", project_id="research")
    registry.update_tenant("acme", status="disabled")
    registry.update_project("acme", "research", name="Research US", status="disabled")

    assert registry.list_tenants(status="active") == []
    disabled = registry.list_tenants(status="disabled")
    assert len(disabled) == 1
    assert [p.name for p in registry.list_projects("acme", status="disabled")] == ["Research US"]
    assert [p.id for p in registry.list_projects("acme", status="active")] == ["default"]


def test_invalid_id(registry: TenantRegistry) -> None:
    with pytest.raises(TenantValidationError):
        registry.create_tenant(tenant_id="Bad Id!")


def test_reserved_product_prefix_tenant_id_rejected(registry: TenantRegistry) -> None:
    """``motet`` would collide with ``motet:`` shared keys and ``~motet:*`` ACL."""
    with pytest.raises(TenantValidationError, match="Reserved"):
        registry.create_tenant(tenant_id="motet")
    with pytest.raises(TenantValidationError, match="Reserved"):
        registry.create_tenant(tenant_id="IMF")
    with pytest.raises(TenantValidationError, match="Reserved"):
        registry.create_tenant(tenant_id="mcp")
    registry.create_tenant(tenant_id="acme")
    assert registry.create_project(tenant_id="acme", project_id="motet").id == "motet"


def test_ensure_defaults_idempotent(registry: TenantRegistry) -> None:
    first = registry.ensure_defaults()
    second = registry.ensure_defaults()
    assert first["tenants"] >= 1
    assert first["projects"] >= 1
    assert second["tenants"] == 0
    assert second["projects"] == 0
    by_id = {t.id: t for t in registry.list_tenants()}
    assert {"platform", "acme"} <= set(by_id)
    assert "default" not in by_id
    assert "demo" not in by_id
    assert {p.id for p in registry.list_projects("platform")} == {"default"}
    assert {p.id for p in registry.list_projects("acme")} == {"default"}


def test_seed_product_domain_writes_catalog_and_ready_domain(
    registry: TenantRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    import motet.core.tenancy.tenant_domains as td

    monkeypatch.setattr(td, "get_sync_redis_client", lambda _cid: registry._r)
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry, seed_product_domain

    record = seed_product_domain("acme", name="Acme")
    assert record.status == "ready"
    assert record.desired_workers == 2
    assert registry.get_tenant("acme").name == "Acme"
    assert registry.get_project("acme", "default").id == "default"
    again = seed_product_domain("acme")
    assert again.status == "ready"
    stored = TenantDomainRegistry(redis_client=registry._r).get_domain("acme")
    assert stored is not None and "manager_id" not in stored.to_dict()


def test_platform_tenant_is_labelled_as_a_tenant_not_a_scope(
    registry: TenantRegistry,
) -> None:
    """platform must not read as 'all tenants' in the scope selector."""
    registry.ensure_defaults()

    platform = registry.get_tenant("platform")
    assert platform.name == "Motet Platform"
    assert "global" not in platform.name.lower()


def test_platform_catalog_id_cannot_be_a_product_compute_domain(
    registry: TenantRegistry,
) -> None:
    """platform is a catalog tenant; provision/claim still reject that slug."""
    from motet.core.tenancy.tenant_domains import (
        TenantDomainValidationError,
        normalize_domain_tenant_id,
    )
    from motet.core.tenancy.tenant_registry import validate_catalog_id

    assert validate_catalog_id("platform", field_name="tenant_id") == "platform"
    with pytest.raises(TenantDomainValidationError):
        normalize_domain_tenant_id("platform")
    with pytest.raises(TenantDomainValidationError):
        normalize_domain_tenant_id("default")


def test_catch_all_tenant_id_cannot_be_created(registry: TenantRegistry) -> None:
    with pytest.raises(TenantValidationError, match="real organization slug"):
        registry.create_tenant(tenant_id="default")


def test_create_tenant_mints_the_tenants_kek(registry: TenantRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    """Vault note §6.4: a lease-mode seat cannot mint a KEK, so provisioning must."""
    from motet.core.security import encryption_service as enc_mod
    from motet.core.tenancy import tenant_registry as reg_mod

    minted: list = []
    monkeypatch.delenv("MOTET_VAULT_RESOLVE_URL", raising=False)
    monkeypatch.setattr(enc_mod, "get_encryption_service", lambda *a, **k: type("S", (), {"get_tenant_key": lambda self, tid: minted.append(tid) or b"k" * 32})())
    registry.create_tenant(tenant_id="kektenant")
    assert minted == ["kektenant"]
    # A process in lease mode (a seat) has no key to mint with: it skips.
    monkeypatch.setenv("MOTET_VAULT_RESOLVE_URL", "http://api/api/v1/vault/resolve")
    assert reg_mod._mint_tenant_kek("other") is False and minted == ["kektenant"]
    # A vault failure never blocks the catalog entry.
    monkeypatch.delenv("MOTET_VAULT_RESOLVE_URL", raising=False)
    monkeypatch.setattr(enc_mod, "get_encryption_service", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("vault down")))
    registry.create_tenant(tenant_id="kektenant2")
    assert registry.get_tenant("kektenant2") is not None


def test_the_tenant_index_follows_the_record(registry: TenantRegistry, memory_tenant_catalog) -> None:
    """The index holds every tenant with a catalog row or a domain; seats and idle release walk it."""
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry

    fake = registry._r
    registry.create_tenant(tenant_id="acme", name="Acme")
    TenantDomainRegistry(redis_client=fake).upsert_domain(tenant_id="globex", status="ready")
    assert fake.smembers(TENANT_INDEX_KEY) == {"acme", "globex"}
    assert [t.id for t in registry.list_tenants()] == ["acme"]  # the listing is the catalog rows

    registry.create_tenant(tenant_id="globex")
    for tid in ("globex", "acme"):  # the record's own row delete, projected as a write would be
        registry.record.delete_tenant(tid)
        project_tenant(fake, registry.record, tid)
        if tid == "globex":
            assert fake.smembers(TENANT_INDEX_KEY) == {"acme", "globex"}  # its domain keeps it in the index
    assert fake.smembers(TENANT_INDEX_KEY) == {"globex"}


def test_the_reconcile_rebuilds_a_flushed_projection_and_drops_ghosts(registry: TenantRegistry) -> None:
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry
    from motet.core.tenancy.tenant_projection import DOMAIN_LOGICAL
    from motet.core.distributed.tenant_keys import tenant_key

    fake = registry._r
    registry.create_tenant(tenant_id="acme")
    TenantDomainRegistry(redis_client=fake).upsert_domain(tenant_id="acme", status="ready", desired_workers=3)
    fake.flushdb()
    fake.sadd(TENANT_INDEX_KEY, "ghost")

    report = reconcile_tenant_projection(fake, registry.record)

    assert report["after_flush"] is True and report["rebuilt"] == ["acme"] and report["dropped_from_index"] == ["ghost"]
    assert fake.smembers(TENANT_INDEX_KEY) == {"acme"}
    assert fake.hgetall(tenant_key("acme", DOMAIN_LOGICAL))["desired_workers"] == "3"
    assert reconcile_tenant_projection(fake, registry.record) == {"status": "skipped"}  # sentinel set, pass recent


def test_an_older_projection_never_overwrites_a_newer_one(registry: TenantRegistry) -> None:
    from motet.core.records.cache import ProjectionOp, project
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry
    from motet.core.tenancy.tenant_projection import DOMAIN_LOGICAL
    from motet.core.distributed.tenant_keys import tenant_key

    fake = registry._r
    TenantDomainRegistry(redis_client=fake).upsert_domain(tenant_id="acme", status="ready", desired_workers=3)
    current = int(fake.get(revision_key("acme")))
    key = tenant_key("acme", DOMAIN_LOGICAL)
    assert project(fake, revision_key("acme"), current - 1, [ProjectionOp.hash(key, {"desired_workers": "1"})]) is False
    assert fake.hgetall(key)["desired_workers"] == "3"
    assert project(fake, revision_key("acme"), current + 1, [ProjectionOp.hash(key, None)]) is True
    assert fake.hgetall(key) == {}


def test_each_projects_sharing_settings_are_projected_for_seats(registry: TenantRegistry) -> None:
    from motet.core.tenancy.project_sharing import ProjectSharing, SharedKind, projected_sharing

    fake = registry._r
    files, workflows = SharedKind.FILES, SharedKind.WORKFLOWS
    registry.create_tenant(tenant_id="acme")
    registry.create_project(tenant_id="acme", project_id="legal", file_sharing=ProjectSharing.ADMINS,
                            workflow_sharing=ProjectSharing.OFF)
    default = registry.get_project("acme", "default")
    assert default.file_sharing is ProjectSharing.MEMBERS and default.workflow_sharing is ProjectSharing.MEMBERS

    registry.update_project("acme", "default", file_sharing=ProjectSharing.OFF)
    registry.update_project("acme", "legal", workflow_sharing=ProjectSharing.ADMINS)

    assert projected_sharing(fake, "acme", "default", files) is ProjectSharing.OFF
    assert projected_sharing(fake, "acme", "default", workflows) is ProjectSharing.MEMBERS  # each setting its own
    assert projected_sharing(fake, "acme", "legal", files) is ProjectSharing.ADMINS
    assert projected_sharing(fake, "acme", "legal", workflows) is ProjectSharing.ADMINS
    assert projected_sharing(fake, "acme", "nope", workflows) is None
    assert registry.get_project("acme", "default").to_dict()["file_sharing"] == "off"
    assert registry.get_project("acme", "legal").to_dict()["workflow_sharing"] == "admins"
    fake.flushdb()
    assert projected_sharing(fake, "acme", "default", files) is None  # until the reconcile, a share is refused


def test_each_projects_agent_accounts_setting_is_projected_for_seats(registry: TenantRegistry) -> None:
    from motet.core.tenancy.agent_accounts import projected_agent_accounts

    fake = registry._r
    registry.create_tenant(tenant_id="acme")
    registry.create_project(tenant_id="acme", project_id="legal", agent_accounts=True)
    assert registry.get_project("acme", "default").agent_accounts is False  # off unless an admin turns it on
    assert projected_agent_accounts(fake, "acme", "default") is False
    assert projected_agent_accounts(fake, "acme", "legal") is True

    registry.update_project("acme", "default", agent_accounts=True)
    registry.update_project("acme", "legal", name="Legal")  # a change of something else keeps the setting

    assert projected_agent_accounts(fake, "acme", "default") is True
    assert projected_agent_accounts(fake, "acme", "legal") is True
    assert projected_agent_accounts(fake, "acme", "nope") is None
    assert registry.get_project("acme", "default").to_dict()["agent_accounts"] is True
    registry.update_project("acme", "default", agent_accounts=False)
    assert projected_agent_accounts(fake, "acme", "default") is False
    fake.flushdb()
    assert projected_agent_accounts(fake, "acme", "legal") is None  # nothing projected reads as off


def test_an_unknown_agent_accounts_value_is_refused_not_read_as_on() -> None:
    from motet.core.tenancy.agent_accounts import parse_agent_accounts

    assert parse_agent_accounts("") is False and parse_agent_accounts(None) is False
    assert parse_agent_accounts("on") is True and parse_agent_accounts("off") is False
    with pytest.raises(ValueError):
        parse_agent_accounts("yes")


SUPABASE_RECORD = {"resource": "https://mcp.supabase.com/mcp", "authorization_endpoint": "https://api.supabase.com/auth",
                   "token_endpoint": "https://api.supabase.com/token", "scopes": ["projects:read"]}


def test_an_organizations_definition_is_written_projected_raised_and_removed(registry: TenantRegistry,
                                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """A remote server's sign-in is the organization's definition: stored with its server, projected for its seats,
    its revision raised only when where a credential goes changes, its narrowing kept, and removed with the server."""
    from motet.core.security import lockbox_services as reader
    from motet.core.security.lockbox_services import Narrowing, remote_definition

    fake = registry._r
    monkeypatch.setattr(reader, "_redis", lambda: fake)
    registry.create_tenant(tenant_id="acme", name="Acme")
    definition = remote_definition("supabase", SUPABASE_RECORD)
    stored = registry.set_service_definition("acme", "org_supabase", definition, mcp_server="supabase",
                                             updated_by="acme-admin")
    assert (stored.revision, stored.mcp_server, stored.updated_by) == (1, "supabase", "acme-admin")
    assert len(stored.generation) == 32  # minted when the definition is made
    found = reader.service_definition("org_supabase", "acme")
    assert found.generation == stored.generation
    assert (found.source, found.mcp_server, found.revision, found.title) == ("organization", "supabase", 1, "Supabase")
    # The same sign-in again writes nothing; a new scope raises the revision; a new title does not.
    rev = fake.get(revision_key("acme"))
    assert registry.set_service_definition("acme", "org_supabase", definition, mcp_server="supabase",
                                           updated_by="x").updated_by == "acme-admin"
    assert fake.get(revision_key("acme")) == rev
    wider = {**definition, "sign_in": {**definition["sign_in"], "scopes": ["projects:read", "projects:write"]}}
    raised = registry.set_service_definition("acme", "org_supabase", wider, mcp_server="supabase",
                                             updated_by="acme-admin")
    assert raised.revision == 2 and raised.generation == stored.generation  # a change keeps the generation
    assert registry.set_service_definition("acme", "org_supabase", {**wider, "title": "Supabase prod"},
                                           mcp_server="supabase", updated_by="acme-admin").revision == 2
    assert reader.service_definition("org_supabase", "acme").revision == 2
    # A narrowing the record holds is kept by a new definition.
    record = registry.service_records("acme")["org_supabase"]
    registry.record.put_service("acme", "org_supabase", reader.OrganizationRecord(
        service_id="org_supabase", narrowing=Narrowing(not_offered=True), definition=record.definition,
        revision=record.revision, mcp_server="supabase").to_json(), "x")
    assert registry.set_service_definition("acme", "org_supabase", definition, mcp_server="supabase",
                                           updated_by="acme-admin").narrowing.not_offered
    # Only the server's own removal removes it; the projection follows.
    with pytest.raises(TenantValidationError, match="sign-in of the remote server supabase"):
        registry.remove_service_definition("acme", "org_supabase")
    with pytest.raises(TenantValidationError, match="sign-in of the remote server supabase"):
        registry.remove_service_definition("acme", "org_supabase", mcp_server="linear")
    assert registry.remove_service_definition("acme", "org_supabase", mcp_server="supabase") is True
    assert reader.service_definition("org_supabase", "acme") is None
    assert registry.remove_service_definition("acme", "org_supabase", mcp_server="supabase") is False
    # Made again under the same id, it is another generation, so nothing given to the first one holds for it.
    again = registry.set_service_definition("acme", "org_supabase", definition, mcp_server="supabase",
                                            updated_by="acme-admin")
    assert again.revision == 1 and again.generation not in ("", stored.generation)


def test_a_definition_is_refused_outside_the_organizations_space_or_when_it_is_not_a_template(
        registry: TenantRegistry) -> None:
    from motet.core.security.lockbox_services import remote_definition

    registry.create_tenant(tenant_id="acme", name="Acme")
    definition = remote_definition("supabase", SUPABASE_RECORD)
    for service_id in ("supabase", "github", "google_workspace"):
        with pytest.raises(TenantValidationError, match="not an id"):
            registry.set_service_definition("acme", service_id, definition, mcp_server="supabase", updated_by="a")
    with pytest.raises(TenantValidationError, match="not valid"):
        registry.set_service_definition("acme", "org_supabase", {**definition, "proxy": {"hosts": ["x.example"]}},
                                        mcp_server="supabase", updated_by="a")
    with pytest.raises(TenantValidationError, match="not valid"):
        registry.set_service_definition("acme", "org_supabase", {"title": "x", "kinds": ["sign_in"]},
                                        mcp_server="supabase", updated_by="a")
    with pytest.raises(TenantNotFoundError):
        registry.set_service_definition("globex", "org_supabase", definition, mcp_server="supabase", updated_by="a")
    with pytest.raises(TenantValidationError):
        registry.remove_service_definition("acme", "github")  # a platform service's narrowing is never removed here
    assert registry.service_records("acme") == {}
