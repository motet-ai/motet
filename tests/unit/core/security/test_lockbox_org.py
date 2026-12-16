"""
Motet - The organization's lockbox: its entries, uses, shares, check, audit row and seats-end moment

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    The store of ADR-0210's O1 slice, against the acceptance tests it can
    hold on its own: a service principal with no share is refused and the
    refusal is kept for the admin (OL1); a share with it uses the
    organization's entry, with one audit row naming the organization and
    the principal (OL2); a person never gets it (OL3); removing the share
    stops it (OL4); a share for a name no installed bundle declares is
    refused (OL5); replacing a token ends the seats of the servers that act
    as the organization with it and no other (OL6); a refused check marks
    the entry and a new token clears it (OL7); no description carries the
    value and the vault's raw routes refuse its id (OL8); a server's key row
    is listed as an entry used by that server (OL9's listing part).

Dependencies:
    - motet.core.security.lockbox_org, lockbox_shares, lockbox_uses, lockbox
    - motet.core.bundles.run_as: which service principals installed bundles declare
    - httpx.MockTransport: the service's check endpoint, answered in this process
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/core/security/test_lockbox_org.py -q

Notes:
    - The in-memory vault gives a tenant row to any principal of its tenant,
      and deletes it only for the principal that stored it, as the vault
      does: the organization's rows are stored and removed as ``_org``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest

from motet.core.security import lockbox as lb
from motet.core.security import lockbox_org as org
from motet.core.security import lockbox_shares as shares
from motet.core.security import lockbox_templates as templates
from motet.core.security import lockbox_uses as uses
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

TOKEN = "ghp_orgsecretsecretvalue4f2a"
NEW_TOKEN = "ghp_orgreplacementvalue9c1d"
BOT = "triage/bot"


@pytest.fixture(autouse=True)
def _shipped_templates() -> Any:
    templates.reload_templates(Path(__file__).resolve().parents[4] / "config" / "lockbox_templates.yaml")
    yield
    templates.reload_templates()


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: client)
    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "true")
    client.set("acme:tenant:catalog_rev", "1")
    return client


class _Vault:
    """Tenant rows by id: read by any principal of the tenant, deleted only by the one that stored them."""

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.owners: Dict[str, str] = {}
        self.stored_with: Dict[str, Dict[str, Any]] = {}

    def store_credential(self, *, credential_key: str, credential_data: Dict[str, Any], context: Any,
                         **kw: Any) -> bool:
        self.rows[credential_key] = dict(credential_data)
        self.owners[credential_key] = context.principal_id
        self.stored_with[credential_key] = kw
        return True

    def get_credential(self, *, credential_key: str, context: Any, **_kw: Any) -> Optional[Dict[str, Any]]:
        self.read_for = dict(getattr(context, "metadata", None) or {})
        row = self.rows.get(credential_key)
        return dict(row) if row is not None and context.tenant_id == "acme" else None

    def delete_credential(self, *, credential_key: str, context: Any, **_kw: Any) -> bool:
        if self.owners.get(credential_key) != context.principal_id:
            return False
        self.owners.pop(credential_key)
        return self.rows.pop(credential_key, None) is not None

    def tenant_credential_ids(self, tenant: str, prefix: str = "") -> List[str]:
        return sorted(cid for cid in self.rows if cid.startswith(prefix) and f":{tenant}:" in cid)


class _GitHub:
    def __init__(self) -> None:
        self.status = 200
        self.login = "acme-bot"
        self.requests: List[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = {"login": self.login} if self.status == 200 else {"message": "Bad credentials"}
        return httpx.Response(self.status, json=body)


class _World:
    def __init__(self, redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
        self.vault = _Vault()
        self.github = _GitHub()
        self.redis = redis
        self.ended: List[str] = []
        self.declared: Dict[str, Any] = {}
        self.users: Dict[str, List[Dict[str, str]]] = {
            "github": [{"server_id": "github", "title": "GitHub", "as": "caller"},
                       {"server_id": "gh-org", "title": "GitHub (organization)", "as": "organization"}]}
        self.box = org.OrganizationLockbox(vault=self.vault, redis=redis, transport=httpx.MockTransport(self.github),
                                           vault_service=self.vault, registry=redis)
        from motet.core.bundles.run_as import DeclaredRunAs

        self.declared["triage"] = DeclaredRunAs(namespace="triage", entries=(BOT,))
        monkeypatch.setattr("motet.core.bundles.run_as.installed_run_as", lambda tenant_id, redis=None: self.declared)
        monkeypatch.setattr(org, "entry_users", lambda tenant_id: self.users)
        monkeypatch.setattr(org, "organization_entry_servers", lambda tenant_id: {
            e: [s for s in servers if s["as"] == "organization"] for e, servers in self.users.items()})
        monkeypatch.setattr("motet.core.mcp.server_control.end_seats",
                            lambda tenant, server, **_k: self.ended.append(server) or 0.0)
        monkeypatch.setattr("motet.core.workers.events.global_bus.publish", lambda event: None)


@pytest.fixture
def world(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(redis, monkeypatch)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _audit_rows(redis: MemoryRedis, tenant: str = "acme") -> List[Dict[str, Any]]:
    from motet.core.audit.events import audit_stream_key

    return [fields for _id, fields in redis.xrange(audit_stream_key(tenant))]


def _saved(world: _World, token: str = TOKEN, project: Optional[str] = None) -> org.OrgEntryDescription:
    return _run(world.box.save_token("github", "acme", "u-admin", token, project=project))


# ------------------------------------------------------------------ ids and who


def test_an_organization_entry_is_a_tenant_row_no_person_can_name() -> None:
    assert org.org_entry_vault_id("github", "acme") == "lockbox:org:github:acme:_all"
    assert org.org_entry_vault_id("github", "acme", "research") == "lockbox:org:github:acme:research"
    assert org.is_organization_entry_credential("lockbox:org:github:acme:_all")
    assert not org.is_organization_entry_credential("lockbox:entry:github:acme:_all:ada")
    for tenant in ("", None, "platform"):
        with pytest.raises(ValueError):
            org.org_entry_vault_id("github", tenant)
    # The organization's principal is no person: it has no person's entries and is never a person's caller.
    assert lb.person_refusal("acme", org.ORGANIZATION_PRINCIPAL) == "organization"
    from motet_sdk.vault_ids import vault_platform_refusal

    assert "organization's Lockbox entry" in (vault_platform_refusal("get_credential", "lockbox:org:github:acme:_all")
                                              or "")


# ------------------------------------------------------------------ the store


def test_a_token_is_checked_and_stored_for_the_organization_and_never_described_with_its_value(
        world: _World) -> None:
    described = _saved(world)
    vault_id = org.org_entry_vault_id("github", "acme")
    assert world.vault.owners[vault_id] == org.ORGANIZATION_PRINCIPAL
    assert world.vault.stored_with[vault_id]["scope"].value == "tenant"
    assert world.vault.rows[vault_id]["made_by"] == "u-admin"
    assert (described.state, described.account, described.last4, described.scope) == (
        lb.STATE_CONNECTED, "acme-bot", "4f2a", org.SCOPE_ORGANIZATION)
    assert world.github.requests[0].headers["Authorization"].endswith(TOKEN)
    assert TOKEN not in str(described.to_dict())  # OL8: no description carries the value
    assert _audit_rows(world.redis) == []  # saving and describing are not uses


def test_a_token_the_service_refuses_is_not_stored(world: _World) -> None:
    world.github.status = 401
    with pytest.raises(lb.TokenRefused):
        _saved(world)
    world.github.status = 502
    with pytest.raises(lb.CheckUnavailable):
        _saved(world)
    assert world.vault.rows == {}


def test_a_service_that_takes_no_token_has_no_organization_entry(world: _World) -> None:
    with pytest.raises(lb.LockboxError):
        _run(world.box.save_token("google_workspace", "acme", "u-admin", TOKEN))


# ------------------------------------------------------------------ uses as the organization


def test_a_server_acting_as_the_organization_uses_it_only_once_its_use_is_on(world: _World) -> None:
    _saved(world)
    first = _run(world.box.use("github", "acme", "default", "mcp:gh-org"))
    assert (first.state, first.value) == (lb.STATE_NEEDS_CONSENT, None)
    world.box.set_use("github", "acme", "default", "mcp:gh-org", on=True)
    used = _run(world.box.use("github", "acme", "default", "mcp:gh-org"))
    assert (used.state, used.value, used.account) == (lb.STATE_CONNECTED, TOKEN, "acme-bot")
    [row] = _audit_rows(world.redis)
    assert row["command_type"] == "credential_read:lockbox:github"
    assert (row["principal_id"], row["side"]) == (org.ORGANIZATION_PRINCIPAL, "mcp:gh-org")
    assert "owner=organization" in row["detail"] and TOKEN not in str(row)
    # Allowed project by project.
    assert _run(world.box.use("github", "acme", "research", "mcp:gh-org")).state == lb.STATE_NEEDS_CONSENT
    with pytest.raises(ValueError):
        world.box.set_use("github", "acme", "default", "bundle:crm-tools", on=True)


def test_a_use_that_cannot_be_recorded_does_not_happen(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _saved(world)
    world.box.set_use("github", "acme", "default", "mcp:gh-org", on=True)

    def _down(*_a: Any, **_k: Any) -> None:
        raise ConnectionError("audit down")

    monkeypatch.setattr("motet.core.audit.events._emit_sync", _down)
    with pytest.raises(lb.LockboxError):
        _run(world.box.use("github", "acme", "default", "mcp:gh-org"))


# ------------------------------------------------------------------ shares (OL1 to OL5)


def test_ol1_a_service_principal_with_no_share_is_refused_and_the_admin_is_told(world: _World) -> None:
    _saved(world)
    used = _run(world.box.use("github", "acme", "default", "mcp:github", principal=BOT, run_as_bundle="triage"))
    assert (used.state, used.reason, used.value) == (lb.STATE_NEEDS_CONSENT, org.REASON_NOT_SHARED, None)
    [refused] = shares.refusals("acme", redis=world.redis)
    assert (refused["entry"], refused["principal"], refused["consumer"], refused["bundle"]) == (
        "github", BOT, "mcp:github", "triage")
    assert _audit_rows(world.redis) == []


def test_ol2_a_shared_entry_is_used_as_the_service_principal_with_one_audit_row(world: _World) -> None:
    _saved(world)
    _run(world.box.use("github", "acme", "default", "mcp:github", principal=BOT, run_as_bundle="triage"))
    made = world.box.set_share("github", "acme", "default", BOT, by="u-admin")
    assert made["bundle"] == "triage"
    assert shares.refusals("acme", redis=world.redis) == []  # "needs you" is answered
    # A share names who and switches on no server: the server's use is the admin's own answer.
    assert uses.record("acme", "github", "default", org.ORGANIZATION_PRINCIPAL, "mcp:github",
                       redis=world.redis) is None
    assert _run(world.box.use("github", "acme", "default", "mcp:github", principal=BOT, run_as_bundle="triage")).state == \
        lb.STATE_NEEDS_CONSENT
    world.box.set_use("github", "acme", "default", "mcp:github", on=True, by="u-admin")
    assert uses.record("acme", "github", "default", org.ORGANIZATION_PRINCIPAL, "mcp:github",
                       redis=world.redis)["by"] == "u-admin"
    used = _run(world.box.use("github", "acme", "default", "mcp:github", principal=BOT, run_as_bundle="triage"))
    assert (used.state, used.value, used.account) == (lb.STATE_CONNECTED, TOKEN, "acme-bot")
    [row] = _audit_rows(world.redis)
    assert (row["principal_id"], row["side"]) == (BOT, "mcp:github") and "owner=organization" in row["detail"]
    # The row is read for the server the call goes through: a seat's resolve sends it, and the vault judges it.
    assert world.vault.read_for == {org.LOCKBOX_CONSUMER: "mcp:github"}
    # Through any other server, none is used: the lockbox holds a service principal to a caller server, as the
    # vault's resolve does.
    elsewhere = _run(world.box.use("github", "acme", "default", "mcp:elsewhere", principal=BOT, run_as_bundle="triage"))
    assert (elsewhere.state, elsewhere.reason) == (lb.STATE_NEEDS_CONSENT, org.REASON_NOT_A_CALLER_SERVER)
    # Shared in one project only.
    assert _run(world.box.use("github", "acme", "research", "mcp:github", principal=BOT, run_as_bundle="triage")).reason == \
        org.REASON_NOT_SHARED


def test_a_switched_off_use_is_kept_when_the_entry_is_shared(world: _World) -> None:
    _saved(world)
    world.box.set_use("github", "acme", "default", "mcp:github", on=False)
    world.box.set_share("github", "acme", "default", BOT, by="u-admin")
    assert _run(world.box.use("github", "acme", "default", "mcp:github", principal=BOT, run_as_bundle="triage")).state == \
        lb.STATE_NEEDS_CONSENT


def test_a_share_holds_only_for_the_bundle_that_declared_its_principal(world: _World) -> None:
    from motet.core.bundles.run_as import DeclaredRunAs

    _saved(world)
    world.box.set_share("github", "acme", "default", BOT, by="u-admin")
    world.box.set_use("github", "acme", "default", "mcp:github", on=True, by="u-admin")
    assert _run(world.box.use("github", "acme", "default", "mcp:github", principal=BOT, run_as_bundle="triage")).value == TOKEN
    # Another bundle that declares the same name now (the first uninstalled, a namesake installed) gets nothing.
    world.declared.clear()
    world.declared["triage2"] = DeclaredRunAs(namespace="triage", entries=(BOT,))
    used = _run(world.box.use("github", "acme", "default", "mcp:github", principal=BOT, run_as_bundle="triage"))
    assert (used.state, used.reason, used.value) == (lb.STATE_NEEDS_CONSENT, org.REASON_NOT_DECLARED, None)


def test_a_bundles_uninstall_forgets_its_shares_and_ends_their_seats(world: _World) -> None:
    _saved(world)
    world.box.set_share("github", "acme", "default", BOT, by="u-admin")
    before = shares.principal_seats_ended_at("acme", "github", redis=world.redis)
    assert shares.forget_bundle("acme", "triage", redis=world.redis) == 1
    assert shares.shares_of("acme", "github", redis=world.redis) == []
    assert shares.principal_seats_ended_at("acme", "github", redis=world.redis) >= before > 0
    assert shares.forget_bundle("acme", "triage", redis=world.redis) == 0


def test_ol3_a_person_never_gets_the_organizations_entry(world: _World) -> None:
    _saved(world)
    world.box.set_share("github", "acme", "default", BOT, by="u-admin")
    person = lb.Lockbox(vault=world.vault, redis=world.redis)
    assert _run(person.use("github", "acme", "default", "u-ada", "mcp:github")).state == lb.STATE_NEEDS_CONNECTION
    # Nor through the organization's lockbox: a person is no service principal anything was shared with.
    assert _run(world.box.use("github", "acme", "default", "mcp:github", principal="u-ada")).value is None
    # A seat or a service account is not one either.
    assert _run(world.box.use("github", "acme", "default", "mcp:github",
                              principal="service-account:x")).state == lb.STATE_NOT_A_PERSON
    assert all(row["principal_id"] != "u-ada" for row in _audit_rows(world.redis))


def test_ol4_removing_the_share_stops_it(world: _World) -> None:
    _saved(world)
    world.box.set_share("github", "acme", "default", BOT, by="u-admin")
    world.box.set_use("github", "acme", "default", "mcp:github", on=True, by="u-admin")
    shares.end_principal_seats("acme", "github", redis=world.redis)
    shared_at = shares.principal_seats_ended_at("acme", "github", redis=world.redis)
    assert world.box.remove_share("github", "acme", "default", BOT)
    # The bot's seats started with the entry end at the next idle pass.
    assert shares.principal_seats_ended_at("acme", "github", redis=world.redis) >= shared_at
    used = _run(world.box.use("github", "acme", "default", "mcp:github", principal=BOT, run_as_bundle="triage"))
    assert (used.state, used.reason) == (lb.STATE_NEEDS_CONSENT, org.REASON_NOT_SHARED)
    assert not world.box.remove_share("github", "acme", "default", BOT)


def test_ol5_a_share_for_a_name_no_installed_bundle_declares_is_refused(world: _World) -> None:
    _saved(world)
    with pytest.raises(shares.ShareRefused):
        world.box.set_share("github", "acme", "default", "triage/other", by="u-admin")
    with pytest.raises(shares.ShareRefused):
        world.box.set_share("github", "acme", "default", "u-ada", by="u-admin")
    assert shares.shares_of("acme", "github", redis=world.redis) == []


def test_a_share_needs_an_entry_and_stops_when_its_bundle_is_gone(world: _World) -> None:
    with pytest.raises(lb.LockboxError):
        world.box.set_share("github", "acme", "default", BOT, by="u-admin")
    _saved(world)
    world.box.set_share("github", "acme", "default", BOT, by="u-admin")
    world.declared.clear()  # the bundle that declared triage/bot is uninstalled
    used = _run(world.box.use("github", "acme", "default", "mcp:github", principal=BOT, run_as_bundle="triage"))
    assert (used.state, used.reason) == (lb.STATE_NEEDS_CONSENT, org.REASON_NOT_DECLARED)


# ------------------------------------------------------------------ replace, remove, check (OL6, OL7)


def test_ol6_replacing_the_token_ends_the_seats_of_the_servers_acting_as_the_organization(world: _World) -> None:
    _saved(world)
    world.box.set_use("github", "acme", "default", "mcp:gh-org", on=True)
    world.box.set_share("github", "acme", "default", BOT, by="u-admin")  # mcp:github, a caller server
    world.ended.clear()
    marked = shares.principal_seats_ended_at("acme", "github", redis=world.redis)
    _saved(world, NEW_TOKEN)
    assert world.ended == ["gh-org"]  # the person-acting server's seats are each person's, so not ended here
    # The service principals' seats of the caller server end at the next idle pass, by their own moment.
    assert shares.principal_seats_ended_at("acme", "github", redis=world.redis) > marked
    used = _run(world.box.use("github", "acme", "default", "mcp:gh-org"))
    assert used.value == NEW_TOKEN
    # Switching a use off ends that server's seats too.
    world.ended.clear()
    world.box.set_use("github", "acme", "default", "mcp:gh-org", on=False)
    assert world.ended == ["gh-org"]


def test_a_projects_first_own_token_ends_the_seats_running_on_the_one_for_every_project(world: _World) -> None:
    _saved(world)
    world.box.set_use("github", "acme", "research", "mcp:gh-org", on=True)
    world.ended.clear()
    _saved(world, NEW_TOKEN, project="research")  # research had no token of its own
    assert world.ended == ["gh-org"]


def test_removing_deletes_the_row_before_it_ends_seats(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _saved(world)
    world.box.set_use("github", "acme", "default", "mcp:gh-org", on=True)
    seen: List[bool] = []
    vault_id = org.org_entry_vault_id("github", "acme")
    monkeypatch.setattr("motet.core.mcp.server_control.end_seats",
                        lambda tenant, server, **_k: seen.append(vault_id in world.vault.rows) or 0.0)
    assert _run(world.box.remove("github", "acme"))
    assert seen == [False]  # the row was gone when the seats-end moment was recorded


def test_removing_the_entry_ends_its_seats_and_forgets_what_it_served(world: _World) -> None:
    _saved(world)
    _saved(world, NEW_TOKEN, project="research")
    for project in ("default", "research"):
        world.box.set_use("github", "acme", project, "mcp:gh-org", on=True)
        world.box.set_share("github", "acme", project, BOT, by="u-admin")
    world.ended.clear()
    assert _run(world.box.remove("github", "acme"))
    assert world.ended == ["gh-org"]
    # research keeps its own entry, and what it allowed; default's records are gone.
    assert [s["project_id"] for s in shares.shares_of("acme", "github", redis=world.redis)] == ["research"]
    assert {u["project_id"] for u in uses.uses_of("acme", "github", org.ORGANIZATION_PRINCIPAL,
                                                  redis=world.redis)} == {"research"}
    assert _run(world.box.use("github", "acme", "research", "mcp:gh-org")).value == NEW_TOKEN
    assert _run(world.box.use("github", "acme", "default", "mcp:gh-org")).state == lb.STATE_NEEDS_CONNECTION
    assert not _run(world.box.remove("github", "acme"))


def test_ol7_a_refused_check_marks_the_entry_and_a_new_token_clears_it(world: _World) -> None:
    _saved(world)
    world.box.set_share("github", "acme", "default", BOT, by="u-admin")
    world.box.set_use("github", "acme", "default", "mcp:github", on=True, by="u-admin")
    world.github.status = 401
    assert _run(world.box.check("github", "acme", "default")).outcome == lb.CHECK_REFUSED
    used = _run(world.box.use("github", "acme", "default", "mcp:github", principal=BOT, run_as_bundle="triage"))
    assert (used.state, used.reason) == (lb.STATE_NEEDS_RECONNECT, org.REASON_CHECK_FAILED)
    assert _run(world.box.describe("github", "acme", "default")).state == lb.STATE_NEEDS_RECONNECT
    world.github.status = 200
    _saved(world, NEW_TOKEN)
    assert _run(world.box.use("github", "acme", "default", "mcp:github", principal=BOT, run_as_bundle="triage")).value == NEW_TOKEN


def test_a_use_after_the_check_is_due_checks_first(world: _World) -> None:
    _saved(world)
    world.box.set_use("github", "acme", "default", "mcp:gh-org", on=True)
    world.github.status = 401
    used = _run(world.box.use("github", "acme", "default", "mcp:gh-org", check_after_seconds=0))
    assert (used.state, used.value) == (lb.STATE_NEEDS_RECONNECT, None)


def test_an_expired_entry_needs_a_new_token(world: _World) -> None:
    _saved(world)
    world.box.set_use("github", "acme", "default", "mcp:gh-org", on=True)
    vault_id = org.org_entry_vault_id("github", "acme")
    world.vault.rows[vault_id]["expires_at"] = "2000-01-01T00:00:00"
    used = _run(world.box.use("github", "acme", "default", "mcp:gh-org"))
    assert (used.state, used.reason) == (lb.STATE_NEEDS_RECONNECT, org.REASON_EXPIRED)


# ------------------------------------------------------------------ an organization's own service


def test_a_use_given_before_the_organization_changed_its_service_asks_again(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security import lockbox_services as reader

    stamp = {"value": reader.ServiceStamp(generation="g1", revision=1)}
    monkeypatch.setattr(reader, "current_stamp", lambda entry, tenant, redis=None: stamp["value"])
    monkeypatch.setattr(org, "current_stamp", lambda entry, tenant, redis=None: stamp["value"])
    monkeypatch.setattr(uses, "_service_stamp", lambda tenant, entry, client: stamp["value"].fields())
    template = templates.get_template("github")
    monkeypatch.setattr(org, "_template", lambda entry, tenant: template)
    world.users["org_crm"] = [{"server_id": "crm", "title": "CRM", "as": "organization"}]
    _run(world.box.save_token("org_crm", "acme", "u-admin", TOKEN))
    world.box.set_use("org_crm", "acme", "default", "mcp:crm", on=True)
    assert _run(world.box.use("org_crm", "acme", "default", "mcp:crm")).value == TOKEN
    stamp["value"] = reader.ServiceStamp(generation="g1", revision=2)
    used = _run(world.box.use("org_crm", "acme", "default", "mcp:crm"))
    assert (used.state, used.reason) == (lb.STATE_NEEDS_CONSENT, reader.REASON_SERVICE_CHANGED)
    # The admin's switch is not an answer either: on is refused, off then on keeps the use given at 1.
    with pytest.raises(lb.ServiceChanged):
        world.box.set_use("org_crm", "acme", "default", "mcp:crm", on=True)
    world.box.set_use("org_crm", "acme", "default", "mcp:crm", on=False)
    assert world.box.use_changed("org_crm", "acme", "default", "mcp:crm")
    world.box.set_use("org_crm", "acme", "default", "mcp:crm", on=False, approve_changed=True)
    assert world.box.use_changed("org_crm", "acme", "default", "mcp:crm")  # switching off is no answer
    described = _run(world.box.describe("org_crm", "acme", "default"))
    assert [u["service_changed"] for u in described.uses] == [True]
    world.box.set_use("org_crm", "acme", "default", "mcp:crm", on=True, approve_changed=True)
    assert _run(world.box.use("org_crm", "acme", "default", "mcp:crm")).value == TOKEN
    stamp["value"] = reader.ServiceStamp(generation="g2", revision=1)  # removed and made again
    used = _run(world.box.use("org_crm", "acme", "default", "mcp:crm"))
    assert (used.state, used.reason) == (lb.STATE_NEEDS_RECONNECT, reader.REASON_SERVICE_CHANGED)


def test_the_idle_pass_holds_a_service_principals_use_to_the_definition_as_the_vault_does(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """``shared_use_allowed`` (the idle pass) and ``consent_refusal`` (the vault's resolve) answer the same for a
    server's use given at another definition of the organization's own service: it stands for nothing."""
    from motet.core.security import lockbox_services as reader

    stamp = {"value": reader.ServiceStamp(generation="g1", revision=1)}
    monkeypatch.setattr(reader, "current_stamp", lambda entry, tenant, redis=None: stamp["value"])
    monkeypatch.setattr(org, "current_stamp", lambda entry, tenant, redis=None: stamp["value"])
    monkeypatch.setattr(uses, "_service_stamp", lambda tenant, entry, client: stamp["value"].fields())
    template = templates.get_template("github")
    monkeypatch.setattr(org, "_template", lambda entry, tenant: template)
    world.users["org_crm"] = [{"server_id": "crm", "title": "CRM", "as": "caller"}]
    _run(world.box.save_token("org_crm", "acme", "u-admin", TOKEN))
    world.box.set_share("org_crm", "acme", "default", BOT, by="u-admin")
    world.box.set_use("org_crm", "acme", "default", "mcp:crm", on=True)
    assert world.box.shared_use_allowed("org_crm", "acme", "default", BOT, "mcp:crm")
    assert world.box.consent_refusal("org_crm", "acme", "default", BOT, run_as_bundle="triage", consumer="mcp:crm") == ""
    stamp["value"] = reader.ServiceStamp(generation="g1", revision=2)
    assert not world.box.shared_use_allowed("org_crm", "acme", "default", BOT, "mcp:crm")
    assert world.box.consent_refusal("org_crm", "acme", "default", BOT, run_as_bundle="triage", consumer="mcp:crm") != ""


def test_a_share_holds_only_for_the_generation_of_the_service_it_was_made_for(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A service removed and made again under its id is another service: a share made for the first gives the
    second nothing, as a token and a use record do not carry over."""
    from motet.core.security import lockbox_services as reader

    stamp = {"value": reader.ServiceStamp(generation="g1", revision=1)}
    monkeypatch.setattr(reader, "current_stamp", lambda entry, tenant, redis=None: stamp["value"])
    monkeypatch.setattr(org, "current_stamp", lambda entry, tenant, redis=None: stamp["value"])
    monkeypatch.setattr(uses, "_service_stamp", lambda tenant, entry, client: stamp["value"].fields())
    monkeypatch.setattr(org, "_template", lambda entry, tenant: templates.get_template("github"))
    world.users["org_crm"] = [{"server_id": "crm", "title": "CRM", "as": "caller"}]
    _run(world.box.save_token("org_crm", "acme", "u-admin", TOKEN))
    made = world.box.set_share("org_crm", "acme", "default", BOT, by="u-admin")
    assert made["generation"] == "g1"
    assert world.box._shared("acme", "org_crm", "default", BOT) == ""
    assert [s["service_changed"] for s in _run(world.box.describe("org_crm", "acme", "default")).shares] == [False]
    stamp["value"] = reader.ServiceStamp(generation="g2", revision=1)  # removed and made again
    assert world.box._shared("acme", "org_crm", "default", BOT) == org.REASON_NOT_SHARED
    # The admin sees it as a share to make again, not as shared.
    assert [s["service_changed"] for s in _run(world.box.describe("org_crm", "acme", "default")).shares] == [True]
    world.box.set_share("org_crm", "acme", "default", BOT, by="u-admin")
    assert world.box._shared("acme", "org_crm", "default", BOT) == ""
    assert [s["service_changed"] for s in _run(world.box.describe("org_crm", "acme", "default")).shares] == [False]


def test_a_share_that_names_no_generation_reads_as_one_to_make_again(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A share stored with no generation gives an organization's own service nothing (``_shared``); the admin's
    lockbox says so, while a platform service's share holds."""
    from motet.core.security import lockbox_services as reader
    from motet.core.security import lockbox_shares as shares

    stamp = reader.ServiceStamp(generation="g1", revision=1)
    monkeypatch.setattr(reader, "current_stamp", lambda entry, tenant, redis=None: stamp)
    monkeypatch.setattr(org, "current_stamp", lambda entry, tenant, redis=None: stamp)
    monkeypatch.setattr(org, "_template", lambda entry, tenant: templates.get_template("github"))
    world.users["org_crm"] = [{"server_id": "crm", "title": "CRM", "as": "caller"}]
    _run(world.box.save_token("org_crm", "acme", "u-admin", TOKEN))
    shares.set_share("acme", "org_crm", "default", BOT, by="u-admin", bundle="triage", redis=world.box._redis)
    shares.set_share("acme", "github", "default", BOT, by="u-admin", bundle="triage", redis=world.box._redis)
    assert world.box._shared("acme", "org_crm", "default", BOT) == org.REASON_NOT_SHARED
    assert [s["service_changed"] for s in _run(world.box.describe("org_crm", "acme", "default")).shares] == [True]
    assert [s["service_changed"] for s in world.box._shares_described("acme", "github")] == [False]


# ------------------------------------------------------------------ writes stay off seats


def test_no_seat_saves_or_removes_an_organization_entry(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(org.OrganizationLockbox, "_on_seat", lambda self: True)
    with pytest.raises(lb.LockboxError):
        _saved(world)
    with pytest.raises(lb.LockboxError):
        _run(world.box.remove("github", "acme"))
    with pytest.raises(lb.LockboxError):
        world.box.set_share("github", "acme", "default", BOT, by="u-admin")


# ------------------------------------------------------------------ shares and refusals as records


def test_refused_calls_are_kept_newest_first_and_capped(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shares, "MAX_REFUSALS", 3)
    for i in range(5):
        shares.record_refusal("acme", "github", "default", f"triage/bot{i}", "mcp:github", bundle="triage",
                              redis=redis)
    kept = shares.refusals("acme", redis=redis)
    assert len(kept) == 3 and kept[0]["principal"] == "triage/bot4"
    assert shares.clear_refusals("acme", "github", principal="triage/bot4", redis=redis) == 1


def test_installed_run_as_reads_each_installed_versions_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import run_as

    installs = [SimpleNamespace(name="triage", bundle_version="1.0.0"),
                SimpleNamespace(name="plain", bundle_version="2.0.0")]
    catalogs = {"triage": {"namespace": "triage", "run_as": ["triage/bot", "triage/jobs/*", "acme-user"]},
                "plain": {"namespace": "plain"}}
    monkeypatch.setattr(registry, "list_installs", lambda redis, tenant: installs)
    monkeypatch.setattr(registry, "get_package",
                        lambda redis, tenant, name, version: SimpleNamespace(catalog=catalogs[name]))
    found = run_as.installed_run_as("acme", redis=object())
    assert list(found) == ["triage"]
    assert found["triage"].entries == ("triage/bot", "triage/jobs/*")  # outside the namespace is dropped
    assert run_as.principal_declared("triage", found["triage"], "triage/jobs/nightly")
    assert not run_as.principal_declared("triage", found["triage"], "triage/other")
    assert not run_as.principal_declared("triage", found["triage"], "triage/jobs/*")
    assert not run_as.principal_declared("triage", found["triage"], "acme-user")


# ------------------------------------------------------------------ OL9: a server's own key, listed


def test_ol9_a_servers_own_key_is_listed_as_an_entry_used_by_that_server(monkeypatch: pytest.MonkeyPatch) -> None:
    vault = _Vault()
    vault.rows["mcp_server:linear:key"] = {"api_key": "lin_secret"}
    vault.rows["mcp_server:linear:client"] = {"client_id": "x"}
    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_services",
                        lambda tenant: {"linear": {"config": {"name": "Linear"}}, "notion": {"config": {}}})
    monkeypatch.setattr("motet.core.mcp.gallery.display_name", lambda server_id, config: server_id.title())

    class _Ids:
        def tenant_credential_ids(self, tenant: str, prefix: str = "") -> List[str]:
            return sorted(cid for cid in vault.rows if cid.startswith(prefix))

    [row] = org.server_keys("acme", vault_service=_Ids())
    assert row == {"entry": "mcp_server:linear:key", "server_id": "linear", "title": "Linear",
                   "kind": org.KIND_SERVER_KEY, "used_by": ["mcp:linear"]}
    assert "lin_secret" not in str(row)


def test_uninstalling_a_bundle_forgets_each_owners_shares(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import deploy

    forgotten: List[Any] = []
    monkeypatch.setattr(shares, "forget_bundle", lambda tenant, bundle, **_k: forgotten.append((tenant, bundle)) or 1)
    deploy._forget_lockbox_shares("triage", ["acme", "platform", "globex"])
    assert forgotten == [("acme", "triage"), ("globex", "triage")]
