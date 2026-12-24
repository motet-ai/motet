"""
Motet - Tenants / Projects Catalog API Tests (ADR-0126)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Unit tests for /api/v1/tenants covering the authorization matrix (the
    platform admin, ``motet-admin`` in ``operator``; ops_dashboard,
    tenant_scope=global, a reserved ``admin`` and ``motet-admin`` outside
    ``operator`` (``platform`` included), none of which see the catalog;
    a tenant admin, who manages and deletes its own tenant's projects;
    and plain tenant principals) and the
    registry-error-to-HTTP-status mapping for tenant and project CRUD, and the
    disable-then-delete flow (a delete of an active tenant is 409; disabling
    releases the seats; the delete runs on the platform worker). A new
    organization is given the starter MCP servers its gallery offers, with
    their first review, or none when it asks for none. A project delete
    needs the project disabled, refuses the default project, writes its
    Audit row first (nothing is deleted when it cannot), and runs the purge
    on the platform worker, answering what was deleted and what is left.

Dependencies:
    - fastapi.testclient: exercises the router without a live Redis
    - motet.interfaces.api.v1.tenants: router under test
    - motet.core.tenancy.tenant_registry: patched to use an in-memory Redis fake

Usage:
    pytest tests/unit/interfaces/api/test_tenants_api.py -q

Notes:
    - The registry logic is exercised for real; only the Redis client is faked,
      so key layout and index cleanup stay covered end to end.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.tenancy import tenant_registry as tr
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal
from motet.interfaces.api.v1.tenants import router
from tests.fixtures.memory_redis import MemoryRedis


ADMIN = Principal(id="admin-user", roles=["motet-admin"], tenant_id="operator")
OPS_DASHBOARD = Principal(id="ops_dashboard", roles=[], tenant_id="platform")
GLOBAL_SCOPE = Principal(
    id="svc-global",
    roles=["user"],
    tenant_id="platform",
    claims={"tenant_scope": "global"},
)
RESERVED_ADMIN = Principal(id="old-admin", roles=["admin"], tenant_id="platform")
ACME_PLATFORM_ROLE = Principal(id="acme-root", roles=["motet-admin"], tenant_id="acme")
PLATFORM_TENANT_ROLE = Principal(id="platform-root", roles=["motet-admin"], tenant_id="platform")
ACME_USER = Principal(id="acme-user", roles=["user"], tenant_id="acme")
ACME_ADMIN = Principal(id="acme-admin", roles=["tenant-admin"], tenant_id="acme")
NO_TENANT_USER = Principal(id="stray-user", roles=["user"])


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    """Back every TenantRegistry instance with one shared in-memory store."""
    fake = MemoryRedis()
    monkeypatch.setattr(tr, "get_sync_redis_client", lambda _client_id: fake)
    return fake


@pytest.fixture(autouse=True)
def gallery(monkeypatch: pytest.MonkeyPatch) -> list:
    """The new organization's gallery offers the operator's google_workspace; installs are recorded here."""
    installed: list = []
    offered = {"google_workspace": {"server_id": "google_workspace", "publisher": "platform", "installed": None,
                                    "newest": {"version": "g1", "floor": {}, "tools": [
                                        {"name": "send_gmail_message"},
                                        {"name": "search_drive", "unfit": None},
                                        {"name": "export_everything", "unfit": "too large to offer"}]}}}

    async def install(deployer, tenant, server, tools, **kwargs):
        installed.append((tenant, server["server_id"], tools))

    monkeypatch.setattr("motet.core.mcp.gallery.gallery_server", lambda tenant, server_id: offered.get(server_id))
    monkeypatch.setattr("motet.core.mcp.gallery.install", install)
    return installed


def test_a_new_organization_starts_with_the_starter_servers_it_is_offered(admin_client: TestClient,
                                                                          gallery: list) -> None:
    created = admin_client.post("/api/v1/tenants", json={"id": "newco"})
    assert created.status_code == 201
    assert created.json()["starter_servers"] == {"google_workspace": "installed", "playwright": "not offered here"}
    assert gallery == [("newco", "google_workspace", [
        {"name": "send_gmail_message", "state": "offered", "rule": "none"},
        {"name": "search_drive", "state": "offered", "rule": "none"},
        {"name": "export_everything", "state": "unfit", "rule": "none"}])]
    none = admin_client.post("/api/v1/tenants", json={"id": "bare", "starter_servers": []})
    assert none.status_code == 201 and none.json()["starter_servers"] == {} and len(gallery) == 1


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


@pytest.fixture()
def admin_client() -> Iterator[TestClient]:
    yield _client(ADMIN)


@pytest.fixture()
def seeded(admin_client: TestClient) -> TestClient:
    """Catalog with acme/prod and globex/dev already created."""
    for tenant_id, name in (("acme", "Acme Corp"), ("globex", "Globex")):
        assert admin_client.post(
            "/api/v1/tenants", json={"id": tenant_id, "name": name}
        ).status_code == 201
    assert admin_client.post(
        "/api/v1/tenants/acme/projects", json={"id": "prod", "name": "Production"}
    ).status_code == 201
    assert admin_client.post(
        "/api/v1/tenants/globex/projects", json={"id": "dev", "name": "Development"}
    ).status_code == 201
    return admin_client


def test_admin_lists_all_tenants_with_nested_projects(seeded: TestClient) -> None:
    """include_projects=true nests each tenant's projects for the scope selector."""
    response = seeded.get("/api/v1/tenants", params={"include_projects": "true"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["is_platform_admin"] is True
    assert [t["id"] for t in body["tenants"]] == ["acme", "globex"]
    assert [p["id"] for p in body["tenants"][0]["projects"]] == ["default", "prod"]


def test_list_omits_projects_unless_requested(seeded: TestClient) -> None:
    """Default listing stays flat so scope-agnostic callers skip the extra reads."""
    body = seeded.get("/api/v1/tenants").json()

    assert body["tenants"]
    assert all(t["projects"] is None for t in body["tenants"])


def test_non_admin_sees_only_own_tenant(seeded: TestClient) -> None:
    """A plain principal's catalog view is filtered to its own tenant."""
    body = _client(ACME_USER).get("/api/v1/tenants").json()

    assert body["is_platform_admin"] is False
    assert [t["id"] for t in body["tenants"]] == ["acme"]


def test_principal_without_tenant_sees_empty_catalog(seeded: TestClient) -> None:
    """No tenant claim means nothing to scope to, not an error."""
    response = _client(NO_TENANT_USER).get("/api/v1/tenants")

    assert response.status_code == 200
    assert response.json() == {"tenants": [], "is_platform_admin": False}


@pytest.mark.parametrize(
    "principal", [OPS_DASHBOARD, GLOBAL_SCOPE, RESERVED_ADMIN, ACME_PLATFORM_ROLE, PLATFORM_TENANT_ROLE],
)
def test_only_the_platform_role_in_operator_sees_the_full_catalog(
    seeded: TestClient, principal: Principal
) -> None:
    """ops_dashboard, tenant_scope=global, a reserved name and motet-admin outside operator grant nothing."""
    client = _client(principal)
    body = client.get("/api/v1/tenants").json()

    assert body["is_platform_admin"] is False
    assert "globex" not in [t["id"] for t in body["tenants"]]
    assert client.post("/api/v1/tenants", json={"id": "initech", "name": "Initech"}).status_code == 403


def test_non_admin_cannot_read_other_tenant(seeded: TestClient) -> None:
    """Cross-tenant reads are refused for both tenants and their projects."""
    client = _client(ACME_USER)

    assert client.get("/api/v1/tenants/globex").status_code == 403
    assert client.get("/api/v1/tenants/globex/projects").status_code == 403
    assert client.get("/api/v1/tenants/acme").status_code == 200


def test_non_admin_cannot_mutate_catalog(seeded: TestClient) -> None:
    """Every mutation path requires admin, including its own tenant."""
    client = _client(ACME_USER)

    assert client.post("/api/v1/tenants", json={"id": "evil"}).status_code == 403
    assert client.patch("/api/v1/tenants/acme", json={"name": "x"}).status_code == 403
    assert client.delete("/api/v1/tenants/acme").status_code == 403
    assert client.post("/api/v1/tenants/acme/projects", json={"id": "qa"}).status_code == 403
    assert client.patch("/api/v1/tenants/acme/projects/prod", json={"name": "x"}).status_code == 403
    assert client.post("/api/v1/tenants/ensure-defaults").status_code == 403


def test_a_tenant_admin_manages_its_own_projects(seeded: TestClient) -> None:
    """Organization settings: create, rename, disable and enable, and delete once disabled."""
    client = _client(ACME_ADMIN)

    created = client.post("/api/v1/tenants/acme/projects", json={"id": "research", "name": "Research"})
    assert created.status_code == 201
    assert client.patch("/api/v1/tenants/acme/projects/research", json={"name": "Research US"}).json()["name"] == "Research US"
    assert client.patch("/api/v1/tenants/acme/projects/research", json={"status": "disabled"}).json()["status"] == "disabled"
    assert client.patch("/api/v1/tenants/acme/projects/research", json={"status": "active"}).json()["status"] == "active"
    assert created.json()["agent_accounts"] is False  # members cannot give agents' own code their accounts yet
    on = client.patch("/api/v1/tenants/acme/projects/research", json={"agent_accounts": True}).json()
    assert on["agent_accounts"] is True and on["name"] == "Research US"
    assert client.patch("/api/v1/tenants/acme/projects/research", json={"name": "R"}).json()["agent_accounts"] is True
    assert client.patch("/api/v1/tenants/acme/projects/research", json={"agent_accounts": False}).json()["agent_accounts"] is False
    listed = client.get("/api/v1/tenants/acme/projects").json()["projects"]
    assert {p["id"] for p in listed} == {"default", "prod", "research"}


def test_a_tenant_admin_cannot_touch_another_tenant_or_the_tenant_record(seeded: TestClient) -> None:
    client = _client(ACME_ADMIN)

    assert client.post("/api/v1/tenants/globex/projects", json={"id": "qa"}).status_code == 403
    assert client.patch("/api/v1/tenants/globex/projects/dev", json={"status": "disabled"}).status_code == 403
    assert client.delete("/api/v1/tenants/globex/projects/dev").status_code == 403
    assert client.patch("/api/v1/tenants/acme", json={"name": "x"}).status_code == 403
    assert client.post("/api/v1/tenants", json={"id": "evil"}).status_code == 403


def test_duplicate_tenant_conflicts_and_invalid_id_rejected(
    seeded: TestClient,
) -> None:
    """Conflicts map to 409 and slug violations to 400."""
    assert seeded.post("/api/v1/tenants", json={"id": "acme"}).status_code == 409
    assert seeded.post("/api/v1/tenants", json={"id": "Bad Id!"}).status_code == 400
    assert (
        seeded.post("/api/v1/tenants", json={"id": "acme", "status": "paused"}).status_code
        == 400
    )


def test_missing_tenant_and_project_return_404(seeded: TestClient) -> None:
    """Unknown ids are 404 rather than empty payloads."""
    assert seeded.get("/api/v1/tenants/nope").status_code == 404
    assert seeded.get("/api/v1/tenants/acme/projects/nope").status_code == 404
    assert (
        seeded.post("/api/v1/tenants/nope/projects", json={"id": "prod"}).status_code == 404
    )


def test_tenant_id_is_normalized_on_create(admin_client: TestClient) -> None:
    """Mixed-case ids are lowercased so scope values stay canonical."""
    created = admin_client.post("/api/v1/tenants", json={"id": "ACME"})

    assert created.status_code == 201
    assert created.json()["id"] == "acme"
    assert admin_client.get("/api/v1/tenants/acme").status_code == 200


def test_update_tenant_and_project_status(seeded: TestClient) -> None:
    """PATCH changes display fields and status without touching created_at."""
    original = seeded.get("/api/v1/tenants/acme").json()

    updated = seeded.patch(
        "/api/v1/tenants/acme", json={"name": "Acme Corporation", "status": "disabled"}
    ).json()
    assert updated["name"] == "Acme Corporation"
    assert updated["status"] == "disabled"
    assert updated["created_at"] == original["created_at"]

    motet = seeded.patch(
        "/api/v1/tenants/acme/projects/prod", json={"status": "disabled"}
    ).json()
    assert motet["status"] == "disabled"

    active = seeded.get("/api/v1/tenants", params={"status": "active"}).json()
    assert [t["id"] for t in active["tenants"]] == ["globex"]


@pytest.fixture()
def platform_calls(monkeypatch: pytest.MonkeyPatch, fake_redis: MemoryRedis):
    """Commands the API sends to the platform worker, answered here; status reads go to the fake."""
    from motet.interfaces.api.shared import lifecycle_dispatch

    class _Calls(list):
        """The calls, and for each command whether the route asked for it to run as the platform."""

        as_platform: dict = {}

    calls = _Calls()
    calls.as_platform = {}

    async def _run(command_type, payload, principal, *, timeout_seconds, action, as_platform=False):
        calls.append((command_type, dict(payload)))
        calls.as_platform[command_type] = as_platform
        if command_type == "core.delete_tenant":
            return {"tenant_id": payload["tenant_id"], "catalog_rows": {"catalog.tenants": 1}, "vault_rows": 3,
                    "errors": [], "note": "keycloak"}
        if command_type == "core.delete_project":
            failing = payload["project_id"] == "stuck"
            return {"tenant_id": payload["tenant_id"], "project_id": payload["project_id"], "deleted": not failing,
                    "errors": ["files: 2 could not be deleted"] if failing else [], "requested_by": "x",
                    "memory": {"vectors": 4}}
        return {}

    monkeypatch.setattr(lifecycle_dispatch, "run_lifecycle_command", _run)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: fake_redis)
    monkeypatch.setattr("motet.core.tenancy.tenant_purge.catalog_inventory",
                        lambda tid: {"installs_elsewhere": []})
    return calls


def test_disabling_releases_the_seats_and_a_delete_needs_it(seeded: TestClient, platform_calls) -> None:
    """An active tenant is not deleted; disabling it releases its seats; then the platform deletes it."""
    assert seeded.delete("/api/v1/tenants/acme").status_code == 409
    assert seeded.patch("/api/v1/tenants/acme", json={"status": "disabled"}).status_code == 200
    assert platform_calls == [("core.release_tenant_seats", {"tenant_id": "acme", "keep": 0, "reason": "tenant disabled"})]

    answer = seeded.delete("/api/v1/tenants/acme")
    assert answer.status_code == 200 and answer.json()["vault_rows"] == 3 and answer.json()["note"] == "keycloak"
    assert platform_calls[-1] == ("core.delete_tenant", {"tenant_id": "acme"})


def test_a_delete_is_refused_while_other_tenants_run_its_bundles(seeded: TestClient, platform_calls, monkeypatch) -> None:
    monkeypatch.setattr("motet.core.tenancy.tenant_purge.catalog_inventory",
                        lambda tid: {"installs_elsewhere": ["globex:sales"]})
    seeded.patch("/api/v1/tenants/acme", json={"status": "disabled"})
    answer = seeded.delete("/api/v1/tenants/acme")
    assert answer.status_code == 409 and "globex:sales" in answer.json()["detail"]
    assert [c for c, _ in platform_calls] == ["core.release_tenant_seats"]


def test_a_delete_that_stopped_part_way_is_finished_after_its_catalog_rows_went(
        seeded: TestClient, platform_calls, fake_redis: MemoryRedis) -> None:
    from motet.core.tenancy.tenant_purge import deleting_key

    assert seeded.delete("/api/v1/tenants/gone").status_code == 404
    fake_redis.set(deleting_key("gone"), "{}")
    answer = seeded.delete("/api/v1/tenants/gone")
    assert answer.status_code == 200 and platform_calls[-1] == ("core.delete_tenant", {"tenant_id": "gone"})


@pytest.mark.parametrize("tenant", ["platform", "operator"])
def test_the_stack_tenants_are_neither_disabled_nor_deleted(admin_client: TestClient, platform_calls, tenant) -> None:
    """``platform`` holds the platform's own work and ``operator`` the staff: losing either locks the stack."""
    admin_client.post("/api/v1/tenants", json={"id": tenant})
    assert admin_client.patch(f"/api/v1/tenants/{tenant}", json={"status": "disabled"}).status_code == 400
    assert admin_client.delete(f"/api/v1/tenants/{tenant}").status_code == 400


def test_ensure_defaults_is_idempotent(admin_client: TestClient) -> None:
    """Seeding twice creates nothing new but leaves the catalog populated."""
    first = admin_client.post("/api/v1/tenants/ensure-defaults").json()["created"]
    second = admin_client.post("/api/v1/tenants/ensure-defaults").json()["created"]

    assert first["tenants"] > 0 and first["projects"] > 0
    assert second == {"tenants": 0, "projects": 0}

    listed = admin_client.get(
        "/api/v1/tenants", params={"include_projects": "true"}
    ).json()["tenants"]
    by_id = {t["id"]: t for t in listed}
    assert {"platform", "operator", "acme"} <= set(by_id)
    assert "default" not in by_id
    assert "demo" not in by_id
    assert {m["id"] for m in by_id["platform"]["projects"]} == {"default"}
    assert {p["id"] for p in by_id["acme"]["projects"]} == {"default"}


def test_the_default_project_cannot_be_disabled(seeded: TestClient) -> None:
    """A request that names no project works in default, so disabling it would refuse them all."""
    refused = _client(ACME_ADMIN).patch("/api/v1/tenants/acme/projects/default", json={"status": "disabled"})
    assert refused.status_code == 400
    assert seeded.patch("/api/v1/tenants/acme/projects/default", json={"status": "disabled"}).status_code == 400
    renamed = _client(ACME_ADMIN).patch("/api/v1/tenants/acme/projects/default", json={"name": "General"})
    assert (renamed.json()["name"], renamed.json()["status"]) == ("General", "active")


def test_disabling_a_project_takes_effect_at_once(seeded: TestClient) -> None:
    from motet.interfaces.api.shared import projects

    assert projects.project_status("acme", "prod") == "active"
    assert seeded.patch("/api/v1/tenants/acme/projects/prod", json={"status": "disabled"}).status_code == 200
    assert projects.project_status("acme", "prod") == "disabled"


# --- a new tenant's organization and first admin in the identity provider -----


class _People:
    """The people client the create calls: organizations and the invitations sent."""

    def __init__(self) -> None:
        self.organizations: dict = {"acme": "org-acme"}
        self.invited: list = []
        self.down = False
        self.mail_works = True

    def ensure_organization(self, alias: str, description: str = "") -> tuple:
        from motet.core.security import keycloak_organizations as ko

        if self.down:
            raise ko.KeycloakPeopleError("connection refused")
        created = alias not in self.organizations
        self.organizations.setdefault(alias, f"org-{alias}")
        self.descriptions = {**getattr(self, "descriptions", {}), alias: description}
        return self.organizations[alias], created

    def organization_id(self, alias: str) -> str:
        return self.organizations[alias]

    def account_id(self, email: str) -> None:
        return None

    def members(self, org_id: str) -> list:
        return []

    def removed_members(self, org_id: str) -> list:
        return []

    def invite(self, org_id: str, email: str, **kwargs: object) -> bool:
        from motet.core.security import keycloak_organizations as ko

        if not self.mail_works:
            raise ko.KeycloakMailUnavailable("Failed to send invite email", status=500)
        self.invited.append((org_id, email))
        return False


@pytest.fixture()
def people(monkeypatch: pytest.MonkeyPatch) -> _People:
    from motet.core.audit import events
    from motet.core.security import keycloak_organizations as ko

    fake = _People()
    monkeypatch.setattr(ko, "people_client", lambda: fake)
    monkeypatch.setattr(events, "record_api_action", lambda envelope, strict=False: None)
    return fake


def test_a_new_tenant_gets_its_organization_and_its_first_admin_is_invited_as_admin(
    admin_client: TestClient, people: _People, memory_records: dict,
) -> None:
    created = admin_client.post("/api/v1/tenants", json={"id": "newco", "name": "New Co", "starter_servers": [],
                                                         "admin_email": "ada@newco.example"})
    assert created.status_code == 201, created.text
    body = created.json()
    assert (body["identity_organization"], body["admin_invitation"]) == ("created", "sent")
    assert people.organizations["newco"] == "org-newco" and people.descriptions["newco"] == "New Co"
    assert people.invited == [("org-newco", "ada@newco.example")]
    kept = memory_records["people_invitations"].get("newco", "ada@newco.example")
    assert kept.roles == ("tenant-admin",) and kept.invited_by == "admin-user"


def test_a_tenant_without_an_admin_email_still_gets_its_organization(admin_client: TestClient, people: _People) -> None:
    body = admin_client.post("/api/v1/tenants", json={"id": "quiet", "starter_servers": []}).json()
    assert (body["identity_organization"], body["admin_invitation"]) == ("created", None)
    assert people.invited == []


def test_where_a_tenant_has_its_own_valkey_creating_it_provisions_it_first(
    admin_client: TestClient, people: _People, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manage's Create organization on a stack of tenant Valkey seats: the Valkey and the catalog entry come from
    provisioning, then the entry takes the name asked for and the first admin is invited."""
    from motet.core.tenancy.tenant_domains import ensure_tenant_catalog
    from motet.interfaces.api.v1 import tenants as tenants_api

    steps: list = []
    monkeypatch.setattr(tenants_api, "_has_no_valkey_yet", lambda tenant_id: True)

    async def provision(tenant_id: str, body: Any, principal: Principal) -> None:
        steps.append(("provision", tenant_id, body.tier, principal.id))
        ensure_tenant_catalog(tenant_id)  # what core.provision_tenant does once the Valkey is up

    monkeypatch.setattr(tenants_api, "provision_tenant_domain", provision)
    made = admin_client.post("/api/v1/tenants", json={"id": "Orbit", "name": "Orbit Labs",
                                                      "description": "Rockets", "admin_email": "fay@orbit.example"})
    assert made.status_code == 201, made.text
    body = made.json()
    assert (body["id"], body["name"], body["description"], body["status"]) == ("orbit", "Orbit Labs", "Rockets", "active")
    assert steps == [("provision", "orbit", "standard", ADMIN.id)]
    assert (body["identity_organization"], body["admin_invitation"]) == ("created", "sent")
    # Nothing is provisioned for an id that is taken or not allowed.
    assert admin_client.post("/api/v1/tenants", json={"id": "orbit"}).status_code == 409
    assert admin_client.post("/api/v1/tenants", json={"id": "default"}).status_code == 400
    assert len(steps) == 1


def test_a_failed_provisioning_is_the_creates_answer(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from motet.interfaces.api.v1 import tenants as tenants_api

    monkeypatch.setattr(tenants_api, "_has_no_valkey_yet", lambda tenant_id: True)

    async def provision(tenant_id: str, body: Any, principal: Principal) -> None:
        raise HTTPException(status_code=500, detail="Tenant provisioning failed: no seat host")

    monkeypatch.setattr(tenants_api, "provision_tenant_domain", provision)
    refused = admin_client.post("/api/v1/tenants", json={"id": "orbit"})
    assert refused.status_code == 500 and "no seat host" in refused.json()["detail"]
    assert admin_client.get("/api/v1/tenants/orbit").status_code == 404


def test_the_tenant_is_created_whatever_the_identity_provider_does(
    admin_client: TestClient, people: _People, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.security import keycloak_organizations as ko

    people.mail_works = False
    no_mail = admin_client.post("/api/v1/tenants", json={"id": "nomail", "starter_servers": [],
                                                         "admin_email": "ada@nomail.example"})
    assert no_mail.status_code == 201
    assert no_mail.json()["identity_organization"] == "created"
    assert no_mail.json()["admin_invitation"].startswith("not sent: ")

    people.down = True
    down = admin_client.post("/api/v1/tenants", json={"id": "downco", "starter_servers": [],
                                                      "admin_email": "ada@downco.example"})
    assert down.status_code == 201 and down.json()["identity_organization"].startswith("failed: ")
    assert down.json()["admin_invitation"] == "not sent: the organization was not created"

    monkeypatch.setattr(ko, "people_client", lambda: None)
    unset = admin_client.post("/api/v1/tenants", json={"id": "unset", "starter_servers": [],
                                                       "admin_email": "ada@unset.example"})
    assert unset.status_code == 201 and unset.json()["identity_organization"] == "not configured"
    assert admin_client.get("/api/v1/tenants/unset").status_code == 200


@pytest.fixture()
def audit_rows(monkeypatch: pytest.MonkeyPatch) -> list:
    rows: list = []

    def _record(envelope, *, strict: bool = False) -> None:
        if rows and rows[-1] == "fail":
            rows.pop()
            raise ConnectionError("Valkey down")
        rows.append({**envelope, "strict": strict})

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _record)
    return rows


def test_a_tenant_admin_deletes_its_own_disabled_project_and_the_purge_runs_on_the_platform(
        seeded: TestClient, platform_calls, audit_rows) -> None:
    client = _client(ACME_ADMIN)
    assert client.delete("/api/v1/tenants/acme/projects/default").status_code == 400
    assert client.delete("/api/v1/tenants/acme/projects/prod").status_code == 409  # still active
    assert client.delete("/api/v1/tenants/acme/projects/nope").status_code == 404
    assert audit_rows == [] and not [c for c, _ in platform_calls if c == "core.delete_project"]
    assert client.patch("/api/v1/tenants/acme/projects/prod", json={"status": "disabled"}).status_code == 200
    answer = client.delete("/api/v1/tenants/acme/projects/prod")
    assert answer.status_code == 200, answer.text
    assert answer.json() == {"tenant_id": "acme", "project_id": "prod", "deleted": True, "errors": [],
                             "steps": {"memory": {"vectors": 4}}}
    assert platform_calls[-1] == ("core.delete_project", {"tenant_id": "acme", "project_id": "prod"})
    # The command is the platform's alone: the route has checked the admin, so it runs as the platform. Sent as
    # the organization it was refused by the router (503 no_worker_available, local stack 2026-12-10).
    assert platform_calls.as_platform["core.delete_project"] is True
    (row,) = audit_rows
    assert (row["command_type"], row["project_id"], row["principal_id"], row["strict"]) == (
        "api.project_delete", "prod", "acme-admin", True)
    assert _client(ACME_USER).delete("/api/v1/tenants/acme/projects/prod").status_code == 403


def test_a_purge_left_part_way_says_so_and_an_unrecorded_delete_deletes_nothing(
        seeded: TestClient, admin_client: TestClient, platform_calls, audit_rows) -> None:
    for project in ("stuck", "quiet"):
        assert admin_client.post("/api/v1/tenants/acme/projects", json={"id": project}).status_code == 201
        assert admin_client.patch(f"/api/v1/tenants/acme/projects/{project}",
                                  json={"status": "disabled"}).status_code == 200
    stuck = admin_client.delete("/api/v1/tenants/acme/projects/stuck")
    assert stuck.status_code == 200 and stuck.json()["deleted"] is False
    assert stuck.json()["errors"] == ["files: 2 could not be deleted"]
    audit_rows.append("fail")
    before = len(platform_calls)
    assert admin_client.delete("/api/v1/tenants/acme/projects/quiet").status_code == 503
    assert len(platform_calls) == before


def test_a_key_rotation_is_the_platforms_and_a_refusal_is_a_conflict(seeded: TestClient, platform_calls,
                                                                      monkeypatch) -> None:
    """Only the platform role rotates an organization's key; the platform worker's refusal answers 409."""
    from motet.interfaces.api.shared import lifecycle_dispatch

    rows: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: rows.append({**envelope, "strict": strict}))
    body = {"reason": "yearly rotation"}
    assert _client(ACME_ADMIN).post("/api/v1/tenants/acme/key/rotate", json=body).status_code == 403
    assert seeded.post("/api/v1/tenants/acme/key/rotate", json={}).status_code == 422  # a reason is required

    async def _rotated(command_type, payload, principal, *, timeout_seconds, action, as_platform=False):
        platform_calls.append((command_type, dict(payload)))
        return {"status": "rotated", "tenant_id": payload["tenant_id"], "emergency": payload["emergency"],
                "previous_version": 1, "version": 2, "derivation_version": 1, "seconds": 0.1}

    monkeypatch.setattr(lifecycle_dispatch, "run_lifecycle_command", _rotated)
    answer = seeded.post("/api/v1/tenants/acme/key/rotate", json=body)
    assert answer.status_code == 200 and answer.json()["version"] == 2 and answer.json()["derivation_version"] == 1
    assert platform_calls[-1] == ("core.rotate_tenant_key",
                                  {"tenant_id": "acme", "emergency": False, "reason": "yearly rotation"})
    # The organization's Audit record carries the kind and the reason, written before the rotation runs.
    assert [(r["command_type"], r["tenant_id"], r["detail"], r["strict"]) for r in rows] == [
        ("api.tenant_key_rotate", "acme", "routine: yearly rotation", True)]

    async def _refused(command_type, payload, principal, *, timeout_seconds, action, as_platform=False):
        return {"status": "refused", "reason": "a re-key of version 1 has not finished"}

    monkeypatch.setattr(lifecycle_dispatch, "run_lifecycle_command", _refused)
    refused = seeded.post("/api/v1/tenants/acme/key/rotate", json={**body, "emergency": True})
    assert refused.status_code == 409 and "re-key" in refused.json()["detail"]
    assert seeded.post("/api/v1/tenants/nobody/key/rotate", json=body).status_code == 404


def test_a_key_rotation_whose_audit_row_cannot_be_written_does_not_run(seeded: TestClient, platform_calls,
                                                                         monkeypatch) -> None:
    """No Audit row, no rotation: the route answers 503 and the platform worker is never asked."""
    from motet.interfaces.api.shared import lifecycle_dispatch

    def _down(envelope: Dict[str, Any], *, strict: bool = False) -> None:
        raise ConnectionError("Valkey down")

    async def _rotated(*_a: Any, **_kw: Any) -> Dict[str, Any]:
        platform_calls.append(("core.rotate_tenant_key", {}))
        return {"status": "rotated"}

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _down)
    monkeypatch.setattr(lifecycle_dispatch, "run_lifecycle_command", _rotated)
    before = len(platform_calls)
    answer = seeded.post("/api/v1/tenants/acme/key/rotate", json={"reason": "suspected leak", "emergency": True})
    assert answer.status_code == 503 and "nothing rotated" in answer.json()["detail"]
    assert len(platform_calls) == before
