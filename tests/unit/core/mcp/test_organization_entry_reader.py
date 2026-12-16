"""
Motet - The reader of an organization's entry: servers that act as the organization, and service principals

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    ADR-0210's O2 slice. A server's ``auth.from: organization`` is a shared
    instance that reads the organization's entry through the organization's
    lockbox (its install is the consent; an admin's record switches it off)
    and nothing in its place; ``from: [person, organization]`` is resolved by
    the installed visibility. A call that runs as a service principal to a
    server that acts as each caller uses the organization's entry shared
    with it (OL2) and is refused without the share (OL1, OL4); a person with
    no entry still gets the connect state (OL3). The idle pass keeps a
    service principal's seat only while its share and the server's use
    hold (OL4). A server's own key is read with an audit row (OL9).

Dependencies:
    - motet.core.mcp.server_config / credentials; motet.core.bundles.mcp_installs
    - motet.core.security.lockbox / lockbox_org / lockbox_shares / vault_mcp_integration
    - motet.core.distributed.tenant_idle (the seat's facts)
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/core/mcp/test_organization_entry_reader.py -q
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import pytest

from motet.core.mcp import credentials
from motet.core.mcp.credentials import MCPCredentialUnavailable, credential_context, instance_environment
from motet.core.mcp.server_config import MCPInstanceConfig, resolved_entry_from
from motet.core.security import lockbox as lb
from motet.core.security import lockbox_org as org
from motet.core.security import lockbox_templates as templates
from motet.core.security.vault_mcp_integration import MCPCredentials, organization_entry, person_entry
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

TOKEN = "ghp_orgsecretsecretvalue4f2a"
BOT = "triage/bot"


@pytest.fixture(autouse=True)
def _shipped_templates() -> Any:
    templates.reload_templates(Path(__file__).resolve().parents[4] / "config" / "lockbox_templates.yaml")
    yield
    templates.reload_templates()


def _config(**overrides: Any) -> MCPInstanceConfig:
    base: Dict[str, Any] = {"service_id": "gh-org", "command": "github-mcp", "visibility": "project",
                            "lifecycle_duration": "idle_timeout",
                            "auth": {"type": "api_key", "env_var": "GITHUB_TOKEN", "entry": "github",
                                     "from": "organization"}}
    return MCPInstanceConfig(**{**base, **overrides})


# ------------------------------------------------------------------ a server's auth


def test_a_server_may_act_as_the_organization_with_a_token_in_one_instance_per_project() -> None:
    config = _config()
    assert organization_entry(config.auth) == "github" and person_entry("gh-org", config.auth) is None
    # An instance shared across projects would carry one project's token, and bypass another's switch.
    for visibility in ("user", "tenant", "global"):
        with pytest.raises(ValueError, match="one instance per project"):
            _config(visibility=visibility)
    with pytest.raises(ValueError, match="api_key"):
        _config(auth={"type": "oauth2", "env_var": "T", "entry": "github", "from": "organization"},
                visibility="user")
    with pytest.raises(ValueError, match="needs auth.entry"):
        _config(auth={"type": "api_key", "env_var": "T", "from": "organization"})
    with pytest.raises(ValueError, match="takes a token"):
        _config(auth={"type": "api_key", "env_var": "T", "entry": "google_workspace", "from": "organization"})


def test_a_server_that_can_do_both_acts_as_its_installed_visibility_says() -> None:
    both = _config(auth={"type": "api_key", "env_var": "GITHUB_TOKEN", "entry": "github",
                         "from": ["person", "organization"]})
    # Unresolved, it acts as nobody: neither reader names an entry for it.
    assert organization_entry(both.auth) is None and person_entry("gh-org", both.auth) is None
    assert resolved_entry_from(["organization", "person"], "user") == "person"
    assert resolved_entry_from(["person", "organization"], "project") == "organization"
    assert resolved_entry_from("person", "project") == "person"
    with pytest.raises(ValueError):
        _config(auth={"type": "api_key", "env_var": "T", "entry": "github", "from": ["person", "platform"]})

    from motet.core.bundles.mcp_installs import _resolve_entry_from

    server = {"visibility": "project", "auth": {"type": "api_key", "entry": "github", "from": ["person", "organization"]}}
    _resolve_entry_from(server)
    assert server["auth"]["from"] == "organization"
    across = {"visibility": "tenant", "auth": {"type": "api_key", "entry": "github", "from": ["person", "organization"]}}
    _resolve_entry_from(across)
    assert isinstance(across["auth"]["from"], list) and organization_entry(across["auth"]) is None  # acts as nobody
    assert resolved_entry_from(["person", "organization"], "tenant") == ["person", "organization"]
    with pytest.raises(ValueError, match="per user or per project"):
        _config(visibility="tenant",
                auth={"type": "api_key", "env_var": "T", "entry": "github", "from": ["person", "organization"]})
    per_user = {"visibility": "user", "auth": {"type": "api_key", "entry": "github", "from": ["person", "organization"]}}
    _resolve_entry_from(per_user)
    assert per_user["auth"]["from"] == "person"


# ------------------------------------------------------------------ the worker's read


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    seen: Dict[str, Any] = {"org": [], "vault": [], "use": SimpleNamespace(ok=True, value=TOKEN, state="connected",
                                                                         reason="", kind="token", expires_at=None)}

    async def _org(service_id: str, entry: str, ctx: Any) -> Any:
        seen["org"].append((service_id, entry, ctx.principal_id, ctx.project_id))
        return seen["use"]

    def _vault(service_id: str, ctx: Any, person_entry_read: bool = False) -> MCPCredentials:
        seen["vault"].append((service_id, person_entry_read))
        return MCPCredentials(env={}, missing={})

    monkeypatch.setattr(credentials, "use_organization_entry", _org)
    monkeypatch.setattr("motet.core.security.vault_mcp_integration.get_mcp_credentials_from_vault", _vault)
    return seen


def test_a_server_acting_as_the_organization_starts_with_its_entry_read_as_no_person(reads: Dict[str, Any]) -> None:
    config = _config(env={"GITHUB_TOKEN": "a-configured-value"})
    ctx = credential_context(config.visibility, tenant_id="acme", principal_id="u-ada", project_id="default")
    env, _ = asyncio.run(instance_environment("gh-org", config, ctx))
    assert env["GITHUB_TOKEN"] == TOKEN
    assert reads["org"] == [("gh-org", "github", "", "default")]  # the organization and the project, no person
    assert reads["vault"] == [("gh-org", True)]


@pytest.mark.parametrize("state,words", [
    (lb.STATE_NEEDS_CONNECTION, "has no token for it yet"),
    (lb.STATE_NEEDS_CONSENT, "no admin has switched on"),
    (lb.STATE_NEEDS_RECONNECT, "needs replacing"),
])
def test_nothing_stands_in_for_an_organization_entry_that_cannot_be_used(reads: Dict[str, Any], state: str,
                                                                          words: str) -> None:
    reads["use"] = SimpleNamespace(ok=False, value=None, state=state, reason="", kind="", expires_at=None)
    config = _config(env={"GITHUB_TOKEN": "a-configured-value"})
    ctx = credential_context(config.visibility, tenant_id="acme", principal_id="", project_id="default")
    with pytest.raises(MCPCredentialUnavailable, match=words) as raised:
        asyncio.run(instance_environment("gh-org", config, ctx))
    assert raised.value.state == state and reads["vault"] == []


def test_the_credential_mapping_reads_no_key_of_its_own() -> None:
    from motet.core.security.vault_mcp_integration import credential_mapping_for

    mapping = credential_mapping_for("gh-org", {"type": "api_key", "entry": "github", "from": "organization"})
    assert mapping is not None and mapping.credential_keys == []


# ------------------------------------------------------------------ a service principal through Lockbox.use


class _Vault:
    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.owners: Dict[str, str] = {}
        self.readers: List[str] = []

    def store_credential(self, *, credential_key: str, credential_data: Dict[str, Any], context: Any, **_k: Any) -> bool:
        self.rows[credential_key] = dict(credential_data)
        self.owners[credential_key] = context.principal_id
        return True

    def get_credential(self, *, credential_key: str, context: Any, **_k: Any) -> Optional[Dict[str, Any]]:
        self.readers.append(f"{credential_key}@{context.principal_id}")
        row = self.rows.get(credential_key)
        if row is None:
            return None
        if credential_key.startswith("lockbox:entry:") and self.owners[credential_key] != context.principal_id:
            return None
        return dict(row)

    def delete_credential(self, *, credential_key: str, context: Any, **_k: Any) -> bool:
        return self.rows.pop(credential_key, None) is not None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from motet.core.bundles.run_as import DeclaredRunAs

    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "true")
    redis.set("acme:tenant:catalog_rev", "1")
    declared = {"triage": DeclaredRunAs(namespace="triage", entries=(BOT,))}
    monkeypatch.setattr("motet.core.bundles.run_as.installed_run_as", lambda tenant_id, redis=None: declared)
    monkeypatch.setattr(org, "entry_users", lambda tenant_id: {
        "github": [{"server_id": "github", "title": "GitHub", "as": "caller"}]})
    monkeypatch.setattr(org, "organization_entry_servers", lambda tenant_id: {})
    monkeypatch.setattr("motet.core.workers.events.global_bus.publish", lambda event: None)
    # The running command's grant marks the work as triage's (a schedule or handler of that bundle).
    monkeypatch.setattr(org, "grant_run_as", lambda: "triage")
    vault = _Vault()

    def _check(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"login": "acme-bot"})

    transport = httpx.MockTransport(_check)
    box = org.OrganizationLockbox(vault=vault, redis=redis, transport=transport, vault_service=vault)
    asyncio.run(box.save_token("github", "acme", "u-admin", TOKEN))
    return SimpleNamespace(redis=redis, vault=vault, box=box, declared=declared,
                           lockbox=lb.Lockbox(vault=vault, redis=redis, transport=transport))


def _audit_rows(redis: MemoryRedis) -> List[Dict[str, Any]]:
    from motet.core.audit.events import audit_stream_key

    return [fields for _id, fields in redis.xrange(audit_stream_key("acme"))]


def test_ol1_ol2_a_service_principal_uses_the_entry_an_admin_shared_with_it(world: SimpleNamespace) -> None:
    before = asyncio.run(world.lockbox.use("github", "acme", "default", BOT, "mcp:github"))
    assert (before.state, before.reason, before.value) == (lb.STATE_NEEDS_CONSENT, org.REASON_NOT_SHARED, None)
    assert asyncio.run(world.lockbox.state("github", "acme", "default", BOT, "mcp:github")).reason == \
        org.REASON_NOT_SHARED
    world.box.set_share("github", "acme", "default", BOT, by="u-admin")
    # A share switches on no server: the admin does, for each one.
    assert asyncio.run(world.lockbox.state("github", "acme", "default", BOT, "mcp:github")).state == \
        lb.STATE_NEEDS_CONSENT
    world.box.set_use("github", "acme", "default", "mcp:github", on=True, by="u-admin")
    state = asyncio.run(world.lockbox.state("github", "acme", "default", BOT, "mcp:github"))
    assert state.state == lb.STATE_CONNECTED and state.revision
    used = asyncio.run(world.lockbox.use("github", "acme", "default", BOT, "mcp:github"))
    assert (used.state, used.value, used.account) == (lb.STATE_CONNECTED, TOKEN, "acme-bot")
    [row] = _audit_rows(world.redis)
    assert (row["principal_id"], row["side"]) == (BOT, "mcp:github") and "owner=organization" in row["detail"]
    # The organization's row was read as the service principal, so a seat's read carries its grant.
    assert f"{org.org_entry_vault_id('github', 'acme', 'default')}@{BOT}" in world.vault.readers


def test_work_is_a_service_principals_only_when_its_grant_marks_it(world: SimpleNamespace,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    world.box.set_share("github", "acme", "default", BOT, by="u-admin")
    world.box.set_use("github", "acme", "default", "mcp:github", on=True, by="u-admin")
    # The same name with no mark in its grant (or another bundle's) is answered as a person with no entry.
    for marked in ("", "other-bundle"):
        monkeypatch.setattr(org, "grant_run_as", lambda marked=marked: marked)
        used = asyncio.run(world.lockbox.use("github", "acme", "default", BOT, "mcp:github"))
        assert (used.state, used.value) == (lb.STATE_NEEDS_CONNECTION, None), marked
    # The API passes the verified mark explicitly; "" is none, whatever the process's grant says.
    monkeypatch.setattr(org, "grant_run_as", lambda: "triage")
    assert asyncio.run(world.lockbox.state("github", "acme", "default", BOT, "mcp:github",
                                           run_as_bundle="")).state == lb.STATE_NEEDS_CONNECTION
    assert asyncio.run(world.lockbox.state("github", "acme", "default", BOT, "mcp:github",
                                           run_as_bundle="triage")).state == lb.STATE_CONNECTED
    # The organization's lockbox refuses an unmarked service principal outright.
    assert asyncio.run(world.box.use("github", "acme", "default", "mcp:github", principal=BOT)).reason == \
        org.REASON_NOT_SERVICE_WORK


def test_ol3_a_person_with_no_entry_is_asked_to_connect(world: SimpleNamespace) -> None:
    world.box.set_share("github", "acme", "default", BOT, by="u-admin")
    world.box.set_use("github", "acme", "default", "mcp:github", on=True, by="u-admin")
    world.vault.readers.clear()
    used = asyncio.run(world.lockbox.use("github", "acme", "default", "u-ada", "mcp:github"))
    assert (used.state, used.value) == (lb.STATE_NEEDS_CONNECTION, None)
    assert not any("lockbox:org:" in r for r in world.vault.readers)
    # A person with an entry of their own uses it, as before.
    world.vault.rows[lb.entry_vault_id("github", "acme", "u-ada")] = {"value": "ghp_ada_own_token_value", "revision": "r"}
    world.vault.owners[lb.entry_vault_id("github", "acme", "u-ada")] = "u-ada"
    world.lockbox.set_use("github", "acme", "default", "u-ada", "mcp:github")
    assert asyncio.run(world.lockbox.use("github", "acme", "default", "u-ada", "mcp:github")).value == \
        "ghp_ada_own_token_value"


def test_ol4_the_idle_pass_keeps_a_service_principals_seat_only_while_shared(world: SimpleNamespace) -> None:
    from motet.core.distributed.tenant_idle import _shared_use_allowed

    assert _shared_use_allowed("acme", "github", "default", BOT, "mcp:github", world.redis) is False
    world.box.set_share("github", "acme", "default", BOT, by="u-admin")
    assert _shared_use_allowed("acme", "github", "default", BOT, "mcp:github", world.redis) is False  # no use yet
    world.box.set_use("github", "acme", "default", "mcp:github", on=True, by="u-admin")
    assert _shared_use_allowed("acme", "github", "default", BOT, "mcp:github", world.redis) is True
    world.box.set_use("github", "acme", "default", "mcp:github", on=False)
    assert _shared_use_allowed("acme", "github", "default", BOT, "mcp:github", world.redis) is False
    world.box.set_use("github", "acme", "default", "mcp:github", on=True)
    world.box.remove_share("github", "acme", "default", BOT)
    assert _shared_use_allowed("acme", "github", "default", BOT, "mcp:github", world.redis) is False
    # A person is never a shared principal.
    assert _shared_use_allowed("acme", "github", "default", "u-ada", "mcp:github", world.redis) is False


def test_a_server_acting_as_the_organization_needs_the_admins_record_in_the_project(
        world: SimpleNamespace) -> None:
    from motet.core.security import lockbox_uses as uses

    used = asyncio.run(world.box.use("github", "acme", "default", "mcp:gh-org"))
    assert (used.state, used.value) == (lb.STATE_NEEDS_CONSENT, None)  # installed is not consent by itself
    uses.set_use("acme", "github", "default", org.ORGANIZATION_PRINCIPAL, "mcp:gh-org", on=True, by="u-admin",
                 redis=world.redis)
    assert asyncio.run(world.box.use("github", "acme", "default", "mcp:gh-org")).value == TOKEN
    assert asyncio.run(world.box.use("github", "acme", "research", "mcp:gh-org")).state == lb.STATE_NEEDS_CONSENT


def test_the_vaults_checks_are_the_lockboxs_for_the_project(world: SimpleNamespace,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security import lockbox_uses as uses

    users = {"github": [{"server_id": "github", "title": "GitHub", "as": "caller"},
                        {"server_id": "gh-org", "title": "GitHub (org)", "as": "organization"}]}
    monkeypatch.setattr(org, "entry_users", lambda tenant_id: users)
    box = world.box
    assert box.consent_refusal("github", "acme", "default", org.ORGANIZATION_PRINCIPAL) == org.REASON_USE_OFF
    uses.set_use("acme", "github", "default", org.ORGANIZATION_PRINCIPAL, "mcp:gh-org", on=True, redis=world.redis)
    assert box.consent_refusal("github", "acme", "default", org.ORGANIZATION_PRINCIPAL) == ""
    assert box.consent_refusal("github", "acme", "research", org.ORGANIZATION_PRINCIPAL) == org.REASON_USE_OFF
    uses.set_use("acme", "github", "default", org.ORGANIZATION_PRINCIPAL, "mcp:gh-org", on=False, redis=world.redis)
    assert box.consent_refusal("github", "acme", "default", org.ORGANIZATION_PRINCIPAL) == org.REASON_USE_OFF
    # A service principal: the share in this project, for the bundle its grant names, and the caller server the
    # read is for, switched on.
    via = {"run_as_bundle": "triage", "consumer": "mcp:github"}
    assert box.consent_refusal("github", "acme", "default", BOT, **via) == org.REASON_NOT_SHARED
    box.set_share("github", "acme", "default", BOT, by="u-admin")
    assert box.consent_refusal("github", "acme", "default", BOT, **via) == org.REASON_USE_OFF
    box.set_use("github", "acme", "default", "mcp:github", on=True)
    assert box.consent_refusal("github", "acme", "default", BOT, **via) == ""
    assert box.consent_refusal("github", "acme", "default", BOT, run_as_bundle="other", consumer="mcp:github") == \
        org.REASON_NOT_SERVICE_WORK
    assert box.consent_refusal("github", "acme", "research", BOT, **via) == org.REASON_NOT_SHARED
    world.declared.clear()
    assert box.consent_refusal("github", "acme", "default", BOT, **via) == org.REASON_NOT_DECLARED


def test_a_service_principals_read_is_judged_by_the_server_it_is_for(world: SimpleNamespace,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """One caller server switched on is no consent for another: the vault serves the row for the server the read
    names, and a read that names none, or one that does not act as each caller, is refused."""
    users = {"github": [{"server_id": "github", "title": "GitHub", "as": "caller"},
                        {"server_id": "gh-triage", "title": "GitHub triage", "as": "caller"},
                        {"server_id": "gh-org", "title": "GitHub (org)", "as": "organization"}]}
    monkeypatch.setattr(org, "entry_users", lambda tenant_id: users)
    box = world.box
    box.set_share("github", "acme", "default", BOT, by="u-admin")
    box.set_use("github", "acme", "default", "mcp:github", on=True)
    assert box.consent_refusal("github", "acme", "default", BOT, run_as_bundle="triage", consumer="mcp:github") == ""
    assert box.consent_refusal("github", "acme", "default", BOT, run_as_bundle="triage",
                               consumer="mcp:gh-triage") == org.REASON_USE_OFF
    for consumer in ("mcp:gh-org", "mcp:elsewhere"):
        assert box.consent_refusal("github", "acme", "default", BOT, run_as_bundle="triage",
                                   consumer=consumer) == org.REASON_NOT_A_CALLER_SERVER, consumer
    # A seat whose guest predates naming the server sends none: served while exactly one caller server is on, so
    # the read can be for no other; refused once two are.
    for consumer in (None, ""):
        assert box.consent_refusal("github", "acme", "default", BOT, run_as_bundle="triage", consumer=consumer) == ""
    box.set_use("github", "acme", "default", "mcp:gh-triage", on=True)
    for consumer in (None, ""):
        assert box.consent_refusal("github", "acme", "default", BOT, run_as_bundle="triage",
                                   consumer=consumer) == org.REASON_NOT_A_CALLER_SERVER, consumer
    box.set_use("github", "acme", "default", "mcp:github", on=False)
    box.set_use("github", "acme", "default", "mcp:gh-triage", on=False)
    assert box.consent_refusal("github", "acme", "default", BOT, run_as_bundle="triage",
                               consumer=None) == org.REASON_NOT_A_CALLER_SERVER


def test_a_service_principals_seat_ends_at_its_entrys_own_moment(world: SimpleNamespace,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace as NS

    from motet.core.distributed import tenant_idle
    from motet.core.security import lockbox_shares

    monkeypatch.setattr("motet.core.mcp.server_control.seats_ended_at", lambda *a, **k: 0.0)
    record = NS(tenant_id="acme", service_id="github", instance_key="k", seat_id="s1")
    monkeypatch.setattr("motet.core.mcp.protocol.infer_scope_from_instance_key", lambda service, key: ("user", "x"))
    monkeypatch.setattr("motet.core.mcp.protocol.parse_instance_key",
                        lambda service, visibility, key: {"principal_id": BOT, "project_id": "default"})
    monkeypatch.setattr("motet.core.mcp.protocol.generate_stream_name", lambda *a, **k: "stream")
    entry = {"config": {"auth": {"from": "person", "entry": "github"}}}
    world.redis.xrevrange = lambda *_a, **_k: []  # type: ignore[attr-defined]
    # The fixture's save already recorded one moment; a later change records a later one.
    saved = tenant_idle._link_seat_facts(record, entry, world.redis)["ended_at"]
    assert saved == lockbox_shares.principal_seats_ended_at("acme", "github", redis=world.redis) > 0
    moment = lockbox_shares.end_principal_seats("acme", "github", redis=world.redis)
    assert moment >= saved
    assert tenant_idle._link_seat_facts(record, entry, world.redis)["ended_at"] == moment


# ------------------------------------------------------------------ OL9: a server's own key, read with an audit row


class _KeyVault:
    last_failure = ""

    def get_credential(self, *, credential_key: str, context: Any, **_k: Any) -> Optional[Dict[str, Any]]:
        return {"api_key": "lin-123"} if credential_key == "mcp_server:linear:key" else None


def test_ol9_a_servers_own_key_is_read_as_before_with_an_audit_row(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.base import CommandContext
    from motet.core.security.vault_mcp_integration import MCPCredentialMapping, VaultMCPIntegration
    from motet.core.security.vault_service import CredentialType

    recorded: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_entry_use", lambda **kw: recorded.append(kw))
    integration = VaultMCPIntegration(vault_client=_KeyVault())  # type: ignore[arg-type]
    monkeypatch.setattr(integration, "credential_mapping", lambda server, tenant=None: MCPCredentialMapping(
        mcp_server_id="linear", credential_keys=["mcp_server:linear:key"], credential_types=[CredentialType.API_KEY],
        required_scopes=[]))
    monkeypatch.setattr(integration, "_map_credential_to_env_vars",
                        lambda key, data, server, tenant_id=None: {"MOTET_REMOTE_MCP_CREDENTIAL": data["api_key"]})
    ctx = CommandContext(task_id="t1", principal_id="", tenant_id="acme", project_id="default")
    found = integration.mcp_credentials("linear", ctx)
    assert found.env == {"MOTET_REMOTE_MCP_CREDENTIAL": "lin-123"}
    [row] = recorded
    assert (row["entry"], row["principal_id"], row["consumer"], row["owner"], row["kind"]) == (
        "mcp_server:linear:key", org.ORGANIZATION_PRINCIPAL, "mcp:linear", "organization", "server_key")

    def _down(**_kw: Any) -> None:
        raise ConnectionError("audit down")

    monkeypatch.setattr("motet.core.audit.events.record_entry_use", _down)
    unrecorded = integration.mcp_credentials("linear", ctx)
    assert unrecorded.env == {} and "could not be recorded" in unrecorded.missing["mcp_server:linear:key"]


def test_the_install_screen_is_told_when_a_server_acts_as_the_organization() -> None:
    from motet.core.mcp.gallery import entry_choice, organization_entry_id, person_entry_id

    acting = {"auth": {"type": "api_key", "entry": "deepl", "from": "organization"}}
    both = {"auth": {"type": "api_key", "entry": "github", "from": ["person", "organization"]}}
    person = {"auth": {"type": "api_key", "entry": "github", "from": "person"}}
    assert (organization_entry_id(acting), entry_choice(acting), person_entry_id(acting)) == ("deepl", False, "")
    assert (organization_entry_id(both), entry_choice(both)) == ("github", True)
    assert (organization_entry_id(person), entry_choice(person), person_entry_id(person)) == ("", False, "github")
