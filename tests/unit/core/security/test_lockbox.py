"""
Motet - The Lockbox: a person's entries, their uses, the check and the reconnect mark

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    The store: an entry for every project is used from a second project
    once allowed there; a project's own entry wins in its project; a
    sign-in stored with a project in its id is that project's only; an
    entry is one kind; another principal and a caller that is not a person
    use nothing; ``describe`` never carries the value; a lost use record
    answers ``needs_consent``; every value handed over is an audit row
    first, and a use that cannot be recorded does not happen. Saving and
    removing a token clear the reconnect mark and publish the events an
    OAuth change does.

    The check: 200 records the account and the expiry, 401 marks the entry
    as needing reconnect, anything else changes nothing; a use after the
    expiry answers ``needs_reconnect``; a token the provider answers 401 to
    is not saved; one check of an entry runs inside the floor a seat's
    check is given. A sign-in that is a project's own entry is consent for
    its own server there, unless a record switches it off, and keeps the
    account its provider names. The templates file, the expiry parser, the
    use records and the reconnect index's reasons.

Dependencies:
    - motet.core.security.lockbox, lockbox_uses, lockbox_templates, connection_health
    - motet.core.security.oauth_manager (built with __new__ over the in-memory vault)
    - motet.core.audit.events.record_entry_use
    - httpx.MockTransport: the provider's check endpoint, answered in this process
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/core/security/test_lockbox.py -q

Notes:
    - No test reaches GitHub: every check request is answered by a
      ``httpx.MockTransport`` handler that records what it was sent.
    - The in-memory vault gives a row only to the principal that stored
      it, as the vault gives a ``principal`` row only to its owner.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx
import pytest

from motet.core.security import connection_health as health
from motet.core.security import lockbox as lb
from motet.core.security import lockbox_services as reader
from motet.core.security import lockbox_templates as templates
from motet.core.security import lockbox_uses as uses
from motet.core.security.oauth_manager import OAuthManager
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.org_services import define_remote_sign_in, remote_record

pytestmark = pytest.mark.unit

TOKEN = "ghp_secretsecretsecret4f2a"
OTHER_TOKEN = "ghp_anothersecretvalue9c1d"
MCP_GITHUB = "mcp:github"
LATER = "2999-01-01T00:00:00"
PAST = "2000-01-01T00:00:00"


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: client)
    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "true")
    # acme's catalog is projected, as a provisioned tenant's is: its services are known (none narrowed).
    client.set("acme:tenant:catalog_rev", "1")
    return client


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    from motet.core.workers.events import global_bus

    published: List[Dict[str, Any]] = []
    monkeypatch.setattr(global_bus, "publish", lambda event: published.append(event))
    return published


@pytest.fixture(autouse=True)
def _shipped_templates() -> Any:
    templates.reload_templates(Path(__file__).resolve().parents[4] / "config" / "lockbox_templates.yaml")
    yield
    templates.reload_templates()


class _Vault:
    """Rows by id, each given only to the principal that stored it."""

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.owners: Dict[str, str] = {}
        self.reads: List[str] = []
        self.stored_with: Dict[str, Dict[str, Any]] = {}

    def store_credential(self, *, credential_key: str, credential_data: Dict[str, Any], context: Any,
                         **kw: Any) -> bool:
        self.rows[credential_key] = dict(credential_data)
        self.owners[credential_key] = context.principal_id
        self.stored_with[credential_key] = kw
        return True

    def get_credential(self, *, credential_key: str, context: Any, **_kw: Any) -> Optional[Dict[str, Any]]:
        self.reads.append(credential_key)
        if self.owners.get(credential_key) != context.principal_id:
            return None
        return dict(self.rows[credential_key])

    def delete_credential(self, *, credential_key: str, context: Any, **_kw: Any) -> bool:
        if self.owners.get(credential_key) != context.principal_id:
            return False
        self.owners.pop(credential_key)
        return self.rows.pop(credential_key, None) is not None


class _GitHub:
    """The provider's check endpoint: answers what a test sets and records each request."""

    def __init__(self) -> None:
        self.status = 200
        self.login = "ada-lovelace"
        self.expiry: Optional[str] = "2999-01-01 00:00:00 UTC"
        self.error: Optional[Exception] = None
        self.requests: List[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        headers = {"GitHub-Authentication-Token-Expiration": self.expiry} if self.expiry else {}
        body = {"login": self.login, "id": 1} if self.status == 200 else {"message": "Bad credentials"}
        return httpx.Response(self.status, json=body, headers=headers)


def _oauth(vault: _Vault) -> OAuthManager:
    manager = OAuthManager.__new__(OAuthManager)
    manager.vault_client = vault  # type: ignore[assignment]
    return manager


class _Box:
    def __init__(self, redis: MemoryRedis) -> None:
        self.vault = _Vault()
        self.github = _GitHub()
        self.oauth = _oauth(self.vault)
        self.lockbox = lb.Lockbox(vault=self.vault, oauth=self.oauth, redis=redis,
                                  transport=httpx.MockTransport(self.github))


@pytest.fixture
def box(redis: MemoryRedis, events: List[Dict[str, Any]]) -> _Box:
    return _Box(redis)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _use(box: _Box, project: str = "default", principal: str = "ada", consumer: str = MCP_GITHUB,
         entry: str = "github", tenant: str = "acme") -> lb.EntryUse:
    return _run(box.lockbox.use(entry, tenant, project, principal, consumer))


def _audit_rows(redis: MemoryRedis, tenant: str = "acme") -> List[Dict[str, Any]]:
    from motet.core.audit.events import audit_stream_key

    return [fields for _id, fields in redis.xrange(audit_stream_key(tenant))]


# ------------------------------------------------------------------ ids


def test_an_entry_for_every_project_names_no_project_and_no_project_can_take_its_place() -> None:
    everywhere = lb.entry_vault_id("github", "acme", "ada")
    own = lb.entry_vault_id("github", "acme", "ada", "research")
    assert everywhere == "lockbox:entry:github:acme:_all:ada"
    assert own == "lockbox:entry:github:acme:research:ada"
    assert lb.sign_in_vault_id("linear", "acme", "ada") == "oauth:tokens:linear:acme:_all:ada"
    assert lb.sign_in_vault_id("linear", "acme", "ada", "research") == "oauth:tokens:linear:acme:research:ada"
    assert lb.is_lockbox_entry_credential(everywhere) and not lb.is_lockbox_entry_credential("oauth:tokens:x")
    # The project id rule (a slug that starts with a letter or digit) keeps "_all" out of every catalog.
    from motet.core.tenancy.tenant_registry import TenantValidationError, validate_catalog_id

    with pytest.raises(TenantValidationError):
        validate_catalog_id(lb.ALL_PROJECTS, field_name="project_id")
    for not_a_project in (lb.ALL_PROJECTS, "", "Research", "a:b", "-x"):
        with pytest.raises(ValueError):
            lb.entry_vault_id("github", "acme", "ada", not_a_project)
    for tenant, principal in (("", "ada"), ("acme", ""), (None, "ada"), ("acme", None)):
        with pytest.raises(ValueError):
            lb.entry_vault_id("github", tenant, principal)
    with pytest.raises(ValueError):
        lb.entry_vault_id("git:hub", "acme", "ada")


# ------------------------------------------------------------------ the store


def test_an_entry_for_every_project_is_used_from_a_second_project_once_allowed_there(
        box: _Box, redis: MemoryRedis) -> None:
    assert _use(box).state == lb.STATE_NEEDS_CONNECTION
    saved = _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    assert saved.scope == lb.SCOPE_ORGANIZATION and saved.account == "ada-lovelace"
    assert box.vault.stored_with[lb.entry_vault_id("github", "acme", "ada")]["scope"].value == "principal"

    assert _use(box, "default").state == lb.STATE_NEEDS_CONSENT  # connected once, allowed project by project
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    first = _use(box, "default")
    assert first.ok and first.value == TOKEN and first.scope == lb.SCOPE_ORGANIZATION and first.kind == "token"

    assert _use(box, "research").state == lb.STATE_NEEDS_CONSENT  # the second project asks once, pastes nothing
    box.lockbox.set_use("github", "acme", "research", "ada", MCP_GITHUB)
    assert _use(box, "research").value == TOKEN
    assert _use(box, "research", consumer="mcp:other").state == lb.STATE_NEEDS_CONSENT


def test_a_projects_own_entry_wins_in_its_project(box: _Box) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.github.login = "ada-at-work"
    _run(box.lockbox.save_token("github", "acme", "ada", OTHER_TOKEN, project="research"))
    for project in ("default", "research"):
        box.lockbox.set_use("github", "acme", project, "ada", MCP_GITHUB)
    own, everywhere = _use(box, "research"), _use(box, "default")
    assert (own.value, own.scope, own.account) == (OTHER_TOKEN, lb.SCOPE_PROJECT, "ada-at-work")
    assert (everywhere.value, everywhere.scope, everywhere.account) == (TOKEN, lb.SCOPE_ORGANIZATION, "ada-lovelace")
    described = _run(box.lockbox.describe("github", "acme", "research", "ada"))
    assert (described.scope, described.project_id, described.last4) == (lb.SCOPE_PROJECT, "research", "9c1d")


def test_a_sign_in_stored_with_a_project_in_its_id_is_that_projects_only(box: _Box) -> None:
    tokens = {"access_token": "at-research", "refresh_token": "rt", "expires_at": LATER}
    _run(box.oauth.store_tokens("linear", tokens, principal_id="ada", tenant_id="acme", project_id="research"))
    assert "oauth:tokens:linear:acme:research:ada" in box.vault.rows  # nothing stored moved
    for project in ("default", "research"):
        box.lockbox.set_use("linear", "acme", project, "ada", "mcp:linear")
    used = _use(box, "research", entry="linear", consumer="mcp:linear")
    assert (used.value, used.kind, used.scope) == ("at-research", "sign_in", lb.SCOPE_PROJECT)
    assert _use(box, "default", entry="linear", consumer="mcp:linear").state == lb.STATE_NEEDS_CONNECTION

    everywhere = {"access_token": "at-everywhere", "expires_at": LATER}
    _run(box.oauth.store_tokens("linear", everywhere, principal_id="ada", tenant_id="acme",
                                project_id=lb.ALL_PROJECTS))
    assert _use(box, "default", entry="linear", consumer="mcp:linear").value == "at-everywhere"
    assert _use(box, "research", entry="linear", consumer="mcp:linear").value == "at-research"


def test_an_entry_is_one_kind(box: _Box, monkeypatch: pytest.MonkeyPatch) -> None:
    assert lb.entry_kinds("github") == ("token", "sign_in") and lb.entry_kinds("linear") == ("sign_in",)
    with pytest.raises(lb.LockboxError, match="does not take a token"):
        _run(box.lockbox.save_token("linear", "acme", "ada", TOKEN))  # no template: a sign-in only
    # A sign-in row under a service that takes only a token is not that service's entry.
    only = templates.get_template("github").model_copy(update={"id": "only", "kinds": ["token"], "sign_in": None})
    monkeypatch.setitem(templates.all_templates(), "only", only)
    _run(box.oauth.store_tokens("only", {"access_token": "at", "expires_at": LATER}, principal_id="ada",
                                tenant_id="acme", project_id="default"))
    box.lockbox.set_use("only", "acme", "default", "ada", "mcp:only")
    assert _use(box, entry="only", consumer="mcp:only").state == lb.STATE_NEEDS_CONNECTION


def test_a_pasted_token_replaces_a_sign_in_at_its_place_and_leaves_the_others(
        box: _Box, events: List[Dict[str, Any]]) -> None:
    signed = {"access_token": "ghu_signed", "refresh_token": "ghr_1", "expires_at": LATER, "account": "ada-lovelace"}
    _run(box.oauth.store_tokens("github", signed, principal_id="ada", tenant_id="acme", project_id=lb.ALL_PROJECTS))
    _run(box.oauth.store_tokens("github", signed, principal_id="ada", tenant_id="acme", project_id="research"))
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    assert _use(box).kind == "sign_in"
    saved = _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    assert saved.kind == "token"
    assert lb.sign_in_vault_id("github", "acme", "ada") not in box.vault.rows  # the sign-in is gone ...
    assert lb.sign_in_vault_id("github", "acme", "ada", "research") in box.vault.rows  # ... at its place only
    used = _use(box)  # the use record stayed
    assert (used.state, used.kind, used.value) == (lb.STATE_CONNECTED, "token", TOKEN)
    kinds = [event["kind"] for event in events if event["data"].get("service_id", event["data"].get("entry")) ==
             "github"]
    assert kinds[-2:] == ["mcp.auth_revoked", "mcp.auth_updated"]


def test_a_sign_in_replaces_a_pasted_token_at_its_place(box: _Box) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    _run(box.lockbox.save_token("github", "acme", "ada", OTHER_TOKEN, project="research"))
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    assert _run(box.lockbox.drop_token_row("github", "acme", "ada", None)) is True
    assert _run(box.lockbox.drop_token_row("github", "acme", "ada", None)) is False  # nothing left there
    assert lb.entry_vault_id("github", "acme", "ada", "research") in box.vault.rows
    signed = {"access_token": "ghu_signed", "refresh_token": "ghr_1", "expires_at": LATER}
    _run(box.oauth.store_tokens("github", signed, principal_id="ada", tenant_id="acme", project_id=lb.ALL_PROJECTS))
    used = _use(box)
    assert (used.kind, used.value) == ("sign_in", "ghu_signed")
    with pytest.raises(lb.LockboxError):
        _run(box.lockbox.drop_token_row("github", "acme", "seat:abc", None))  # never for what is not a person


def test_another_principal_uses_nothing(box: _Box) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    box.lockbox.set_use("github", "acme", "default", "bob", MCP_GITHUB)
    box.vault.reads.clear()
    assert _use(box, principal="bob").state == lb.STATE_NEEDS_CONNECTION
    assert all(key.endswith(":bob") for key in box.vault.reads)  # only bob's own ids were asked for
    box.vault.reads.clear()
    # The vault refuses a row to anyone but its owner, even asked for by its id.
    assert box.vault.get_credential(credential_key=lb.entry_vault_id("github", "acme", "ada"),
                                    context=box.lockbox._context("acme", "bob", None)) is None
    assert _use(box, tenant="globex").state == lb.STATE_NEEDS_CONNECTION
    assert _use(box).value == TOKEN


@pytest.mark.parametrize("tenant, principal, why", [
    ("acme", "seat:worker_1", "seat"),
    ("acme", "service:acme", "service_principal"),
    ("acme", "service-account:ci-pipeline", "service_principal"),
    ("acme", "system", "platform"),
    ("acme", "system:scheduler", "platform"),
    ("acme", "", "platform"),
    ("platform", "ada", "platform"),
    ("discovery-tenant", "ada", "platform"),
    ("", "ada", "platform"),
])
def test_a_caller_that_is_not_a_person_uses_nothing(box: _Box, redis: MemoryRedis, tenant: str, principal: str,
                                                    why: str) -> None:
    assert lb.person_refusal(tenant, principal) == why
    used = _use(box, tenant=tenant, principal=principal)
    assert (used.state, used.reason, used.value) == (lb.STATE_NOT_A_PERSON, why, None)
    assert box.vault.reads == [] and box.github.requests == []  # nothing was read for it
    with pytest.raises(lb.LockboxError):
        _run(box.lockbox.save_token("github", tenant, principal, TOKEN))
    with pytest.raises(lb.LockboxError):
        box.lockbox.set_use("github", tenant, "default", principal, MCP_GITHUB)
    assert _run(box.lockbox.check("github", tenant, "default", principal)).outcome == lb.CHECK_NONE
    assert box.vault.rows == {} and redis.hgetall("acme:lockbox:uses") == {}


def test_a_bundles_service_principal_has_no_entry_to_use(box: _Box) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    for run_as in ("app-builder", "app-builder/web"):
        assert _use(box, principal=run_as).state == lb.STATE_NEEDS_CONNECTION  # there is no fallback to anyone's


def test_describe_never_carries_the_value(box: _Box) -> None:
    assert _run(box.lockbox.describe("github", "acme", "default", "ada")).state == lb.STATE_NEEDS_CONNECTION
    saved = _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    described = _run(box.lockbox.describe("github", "acme", "default", "ada"))
    assert described.to_dict() == {
        "entry": "github", "title": "GitHub", "state": "connected", "kind": "token", "scope": "organization",
        "project_id": None, "account": "ada-lovelace", "last4": "4f2a", "expires_at": "2999-01-01T00:00:00",
        "checked_at": described.checked_at, "reconnect_reason": "",
        "uses": [{"consumer": MCP_GITHUB, "project_id": "default", "allowed": True, "on": True,
                  "since": described.uses[0]["since"]}]}
    assert described.checked_at
    for shown in (described, saved, _use(box), _run(box.lockbox.check("github", "acme", "default", "ada"))):
        assert TOKEN not in repr(shown) and TOKEN not in str(getattr(shown, "to_dict", dict)())
    assert not hasattr(described, "value")
    assert lb._last4("short") == ""  # a short token shows none of itself


def test_a_lost_use_record_answers_needs_consent(box: _Box, redis: MemoryRedis) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    assert _use(box).ok
    redis.delete("acme:lockbox:uses")  # the organization's Valkey was lost
    assert _use(box).state == lb.STATE_NEEDS_CONSENT
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB, on=False)
    assert _use(box).state == lb.STATE_NEEDS_CONSENT  # switched off stops that one tool
    redis.hset("acme:lockbox:uses", "\x1f".join(("github", "default", "ada", MCP_GITHUB)), "not json")
    assert _use(box).state == lb.STATE_NEEDS_CONSENT  # an unreadable record is not consent


def test_every_value_handed_over_is_an_audit_row_first(box: _Box, redis: MemoryRedis,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    assert _use(box, "research").state == lb.STATE_NEEDS_CONSENT
    _run(box.lockbox.describe("github", "acme", "research", "ada"))
    _run(box.lockbox.check("github", "acme", "research", "ada"))
    assert _audit_rows(redis) == []  # a state, a description and a check are not uses

    box.lockbox.set_use("github", "acme", "research", "ada", MCP_GITHUB)
    used = _run(box.lockbox.use("github", "acme", "research", "ada", MCP_GITHUB, parent_command_id="cmd-1",
                                task_id="task-1", conversation_id="conv-1"))
    assert used.ok
    [row] = _audit_rows(redis)
    assert row["command_type"] == "credential_read:lockbox:github" and row["side"] == MCP_GITHUB
    assert (row["principal_id"], row["tenant_id"], row["project_id"]) == ("ada", "acme", "research")
    assert (row["parent_command_id"], row["task_id"], row["conversation_id"]) == ("cmd-1", "task-1", "conv-1")
    assert row["detail"] == "entry=github kind=token consumer=mcp:github scope=organization"
    assert row["event"] == "completed" and TOKEN not in repr(row)

    def _down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey is down")

    monkeypatch.setattr("motet.core.audit.events._emit_sync", _down)
    with pytest.raises(lb.LockboxError, match="could not be recorded"):
        _use(box, "research")


def test_saving_and_removing_a_token_clear_the_mark_and_publish_what_an_oauth_change_does(
        box: _Box, redis: MemoryRedis, events: List[Dict[str, Any]]) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    assert [(e["kind"], e["source"], e["data"]["service_id"], e["data"]["principal_id"], e["data"]["project_id"],
             e["data"]["status"]) for e in events] == [
        ("mcp.auth_updated", "lockbox", "github", "ada", None, "authorized")]
    health.mark_needs_reconnect("acme", "github", lb.ALL_PROJECTS, "ada", reason=health.REASON_CHECK_FAILED)
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    assert _use(box).state == lb.STATE_NEEDS_RECONNECT

    _run(box.lockbox.save_token("github", "acme", "ada", OTHER_TOKEN))  # a new token clears the mark
    assert health.needs_reconnect("acme") == []
    assert _use(box).value == OTHER_TOKEN  # and what was allowed stays allowed

    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB, on=False)
    assert [(e["kind"], e["data"]["consumer"], e["data"]["project_id"]) for e in events[-3:]] == [
        ("mcp.auth_updated", MCP_GITHUB, "default"), ("mcp.auth_updated", "", None),
        ("mcp.auth_revoked", MCP_GITHUB, "default")]

    health.mark_needs_reconnect("acme", "github", lb.ALL_PROJECTS, "ada", reason=health.REASON_EXPIRED)
    assert _run(box.lockbox.remove("github", "acme", "ada")) is True
    assert events[-1]["kind"] == "mcp.auth_revoked" and events[-1]["data"]["status"] == "revoked"
    assert box.vault.rows == {} and health.needs_reconnect("acme") == []
    assert _run(box.lockbox.remove("github", "acme", "ada")) is False
    assert TOKEN not in repr(events) and OTHER_TOKEN not in repr(events)


def test_removing_an_entry_forgets_the_uses_it_served(box: _Box) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    _run(box.lockbox.save_token("github", "acme", "ada", OTHER_TOKEN, project="research"))
    for project in ("default", "research", "ops"):
        box.lockbox.set_use("github", "acme", project, "ada", MCP_GITHUB)
    assert _run(box.lockbox.remove("github", "acme", "ada")) is True  # the one for every project
    left = {use["project_id"] for use in uses.uses_of("acme", "github", "ada")}
    assert left == {"research"}  # research has its own entry and keeps its consent
    assert _use(box, "research").value == OTHER_TOKEN and _use(box, "ops").state == lb.STATE_NEEDS_CONNECTION

    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    assert _run(box.lockbox.remove("github", "acme", "ada", project="research")) is True
    # Another account now answers in research: the person is asked again.
    assert _use(box, "research").state == lb.STATE_NEEDS_CONSENT


def test_removing_an_entry_drops_the_persons_views_of_the_servers_it_served(
        box: _Box, redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.mcp import tool_lists

    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)

    def _has(principal: str, project: str) -> bool:
        return tool_lists.load_tool_view_sync("github", "v", tenant_id="acme", principal_id=principal,
                                              project_id=project) is not None

    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    _run(box.lockbox.save_token("github", "acme", "ada", OTHER_TOKEN, project="research"))
    for project in ("default", "research", "ops"):
        box.lockbox.set_use("github", "acme", project, "ada", MCP_GITHUB)
        tool_lists.store_tool_view("github", "v", [], tenant_id="acme", principal_id="ada", project_id=project)
    tool_lists.store_tool_view("github", "v", [], tenant_id="acme", principal_id="grace", project_id="ops")

    assert _run(box.lockbox.remove("github", "acme", "ada")) is True  # the one for every project
    # research has its own entry and keeps its view; another person's is untouched.
    assert not _has("ada", "default") and not _has("ada", "ops") and _has("ada", "research") and _has("grace", "ops")
    assert _run(box.lockbox.remove("github", "acme", "ada", project="research")) is True
    assert not _has("ada", "research") and _has("grace", "ops")


def test_removing_a_sign_in_revokes_it_as_the_oauth_manager_does(box: _Box, monkeypatch: pytest.MonkeyPatch) -> None:
    revoked: List[Any] = []

    async def _revoke(server_id: str, principal_id: str, tenant_id: str, project_id: str,
                      revoke_at_provider: bool = False) -> Dict[str, Any]:
        revoked.append((server_id, principal_id, tenant_id, project_id, revoke_at_provider))
        await box.oauth.delete_tokens(server_id, principal_id, tenant_id, project_id)
        return {"success": True, "provider_revoked": True, "message": "ok"}

    monkeypatch.setattr(box.oauth, "revoke_credentials", _revoke, raising=False)
    _run(box.oauth.store_tokens("linear", {"access_token": "at", "expires_at": LATER}, principal_id="ada",
                                tenant_id="acme", project_id="research"))
    assert _run(box.lockbox.remove("linear", "acme", "ada")) is False  # none for every project
    assert _run(box.lockbox.remove("linear", "acme", "ada", project="research")) is True
    assert revoked == [("linear", "ada", "acme", "research", True)]


def test_a_seat_saves_and_removes_nothing_and_asks_the_api_to_check(redis: MemoryRedis,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.seat_vault_client import HttpVaultClient

    seat = HttpVaultClient(resolve_url="http://10.0.0.1:8000/api/v1/vault/resolve", auth_token="sl_lease")
    asked: List[Any] = []

    def _check_entry(entry: str, context: Any) -> Dict[str, Any]:
        asked.append((entry, context.tenant_id, context.principal_id, context.project_id))
        return {"outcome": "refused", "expires_at": None, "checked_at": "2026-11-12T00:00:00", "error_message": None}

    monkeypatch.setattr(seat, "check_entry", _check_entry)
    lockbox = lb.Lockbox(vault=seat, oauth=object(), redis=redis)
    with pytest.raises(lb.LockboxError, match="never from a seat"):
        _run(lockbox.save_token("github", "acme", "ada", TOKEN))
    with pytest.raises(lb.LockboxError, match="never from a seat"):
        _run(lockbox.remove("github", "acme", "ada"))
    result = _run(lockbox.check("github", "acme", "research", "ada"))
    assert result.outcome == lb.CHECK_REFUSED and asked == [("github", "acme", "ada", "research")]


def test_a_worker_seat_asks_the_api_to_describe_and_to_remove_the_entry_in_use(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """The agent's lockbox tools run on a worker seat, which holds no token row: the API answers what the
    person's Lockbox view shows, and removes the entry their project uses, under the command's grant."""
    from motet.core.security.seat_vault_client import HttpVaultClient

    seat = HttpVaultClient(resolve_url="http://10.0.0.1:8000/api/v1/vault/resolve", auth_token="sl_lease")
    asked: List[Any] = []
    described = {"entry": "github", "title": "GitHub", "state": "connected", "kind": "token",
                 "scope": "organization", "project_id": None, "account": "ada-lovelace", "last4": "4f2a",
                 "expires_at": None, "checked_at": "2026-11-13T17:40:00", "reconnect_reason": "",
                 "uses": [{"consumer": "mcp:github", "project_id": "research", "allowed": True, "on": True}],
                 "a_field_a_newer_api_adds": "ignored"}

    def _describe_entry(entry: str, context: Any) -> Dict[str, Any]:
        asked.append(("describe", entry, context.tenant_id, context.principal_id, context.project_id))
        return described

    def _remove_entry(entry: str, context: Any) -> Optional[str]:
        asked.append(("remove", entry, context.tenant_id, context.principal_id, context.project_id))
        return "organization"

    def _no_row_read(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a worker seat reads no entry row")

    monkeypatch.setattr(seat, "describe_entry", _describe_entry)
    monkeypatch.setattr(seat, "remove_entry", _remove_entry)
    monkeypatch.setattr(seat, "get_credential", _no_row_read)
    lockbox = lb.Lockbox(vault=seat, oauth=object(), redis=redis)

    got = _run(lockbox.describe("github", "acme", "research", "ada"))
    assert (got.state, got.kind, got.account, got.last4, got.scope) == (
        "connected", "token", "ada-lovelace", "4f2a", "organization")
    assert got.uses == described["uses"] and not hasattr(got, "value")
    assert _run(lockbox.remove_in_use("github", "acme", "research", "ada")) == "organization"
    assert asked == [("describe", "github", "acme", "ada", "research"), ("remove", "github", "acme", "ada", "research")]
    with pytest.raises(lb.LockboxError, match="Only a person"):
        _run(lockbox.remove_in_use("github", "acme", "service:nightly", "service:nightly"))
    with pytest.raises(lb.LockboxError, match="never from a seat"):  # a token still never passes through a seat
        _run(lockbox.save_token("github", "acme", "ada", TOKEN))


def test_remove_in_use_removes_the_projects_own_entry_before_the_one_for_every_project(box: _Box) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN, project="research"))
    assert _run(box.lockbox.remove_in_use("github", "acme", "research", "ada")) == lb.SCOPE_PROJECT
    assert _run(box.lockbox.describe("github", "acme", "research", "ada")).scope == lb.SCOPE_ORGANIZATION
    assert _run(box.lockbox.remove_in_use("github", "acme", "research", "ada")) == lb.SCOPE_ORGANIZATION
    assert _run(box.lockbox.remove_in_use("github", "acme", "research", "ada")) is None  # there was none


# ------------------------------------------------------------------ the check


def test_the_check_is_one_request_built_only_from_the_template(box: _Box) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    [request] = box.github.requests
    assert (request.method, str(request.url)) == ("GET", "https://api.github.com/user")
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["accept"] == "application/vnd.github+json"
    template = templates.get_template("github")
    assert template.check.timeout == 5.0 and template.expiry.header == "GitHub-Authentication-Token-Expiration"


def test_a_check_answered_200_records_the_account_and_the_expiry(box: _Box) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.github.login, box.github.expiry = "ada-renamed", "2999-06-01 12:00:00 -0400"
    result = _run(box.lockbox.check("github", "acme", "default", "ada"))
    assert (result.outcome, result.account, result.expires_at) == (lb.CHECK_OK, "ada-renamed", "2999-06-01T16:00:00")
    row = box.vault.rows[lb.entry_vault_id("github", "acme", "ada")]
    assert (row["account"], row["expires_at"], row["value"], row["last4"]) == (
        "ada-renamed", "2999-06-01T16:00:00", TOKEN, "4f2a")
    assert row["checked_at"] == result.checked_at and health.needs_reconnect("acme") == []

    box.github.expiry = None  # a token with no expiry reports none
    assert _run(box.lockbox.check("github", "acme", "default", "ada")).expires_at is None
    assert box.vault.rows[lb.entry_vault_id("github", "acme", "ada")]["expires_at"] is None


def test_a_check_answered_401_marks_the_entry_as_needing_reconnect(box: _Box) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN, project="research"))
    box.lockbox.set_use("github", "acme", "research", "ada", MCP_GITHUB)
    box.github.status = 401
    result = _run(box.lockbox.check("github", "acme", "research", "ada"))
    assert (result.outcome, result.status) == (lb.CHECK_REFUSED, 401)
    assert [(e["server_id"], e["project_id"], e["principal_id"], e["reason"]) for e in health.needs_reconnect("acme")] == [
        ("github", "research", "ada", "check_failed")]
    used = _use(box, "research")
    assert (used.state, used.reason, used.value) == (lb.STATE_NEEDS_RECONNECT, "check_failed", None)
    described = _run(box.lockbox.describe("github", "acme", "research", "ada"))
    assert (described.state, described.reconnect_reason) == (lb.STATE_NEEDS_RECONNECT, "check_failed")
    health.clear("acme", "github", "research", "ada")  # the index lost: the row still says so
    assert _use(box, "research").state == lb.STATE_NEEDS_RECONNECT

    box.github.status = 200
    _run(box.lockbox.save_token("github", "acme", "ada", OTHER_TOKEN, project="research"))
    assert _use(box, "research").value == OTHER_TOKEN and health.needs_reconnect("acme") == []


@pytest.mark.parametrize("answer", [403, 404, 429, 500, "timeout", "no_account"])
def test_any_other_answer_changes_nothing(box: _Box, answer: Any) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    before = dict(box.vault.rows[lb.entry_vault_id("github", "acme", "ada")])
    if answer == "timeout":
        box.github.error = httpx.ConnectTimeout("timed out")
    elif answer == "no_account":
        box.github.login = ""
    else:
        box.github.status = answer
    result = _run(box.lockbox.check("github", "acme", "default", "ada"))
    assert result.outcome == lb.CHECK_INCONCLUSIVE and TOKEN not in repr(result)
    assert box.vault.rows[lb.entry_vault_id("github", "acme", "ada")] == before
    assert health.needs_reconnect("acme") == [] and _use(box).value == TOKEN


def test_a_token_the_provider_refuses_or_cannot_check_is_not_saved(box: _Box, events: List[Dict[str, Any]]) -> None:
    box.github.status = 401
    with pytest.raises(lb.TokenRefused):
        _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.github.status = 503
    with pytest.raises(lb.CheckUnavailable):
        _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    with pytest.raises(lb.LockboxError, match="A token is required"):
        _run(box.lockbox.save_token("github", "acme", "ada", "  "))
    assert box.vault.rows == {} and events == []


def test_a_use_after_the_expiry_answers_needs_reconnect_and_marks_it(box: _Box) -> None:
    box.github.expiry = "2000-01-01 00:00:00 UTC"
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    used = _use(box)
    assert (used.state, used.reason, used.value) == (lb.STATE_NEEDS_RECONNECT, "expired", None)
    assert [(e["server_id"], e["project_id"], e["reason"]) for e in health.needs_reconnect("acme")] == [
        ("github", lb.ALL_PROJECTS, "expired")]
    box.github.expiry = "2999-01-01 00:00:00 UTC"
    _run(box.lockbox.save_token("github", "acme", "ada", OTHER_TOKEN))
    assert _use(box).value == OTHER_TOKEN and health.needs_reconnect("acme") == []


def test_a_sign_in_is_refreshed_when_due_and_a_refused_refresh_needs_reconnect(
        box: _Box, monkeypatch: pytest.MonkeyPatch) -> None:
    refreshes: List[Any] = []

    async def _refresh(server_id: str, principal_id: str, tenant_id: str, project_id: str,
                       emit_auth_updated: bool = True, only_if_due: bool = False) -> Dict[str, Any]:
        refreshes.append((server_id, principal_id, tenant_id, project_id, emit_auth_updated))
        fresh = {"access_token": "at-fresh", "refresh_token": "rt", "expires_at": LATER}
        await box.oauth.store_tokens(server_id, fresh, principal_id=principal_id, tenant_id=tenant_id,
                                     project_id=project_id)
        return fresh

    monkeypatch.setattr(box.oauth, "refresh_tokens", _refresh, raising=False)
    due = {"access_token": "at-old", "refresh_token": "rt", "expires_at": PAST}
    _run(box.oauth.store_tokens("linear", due, principal_id="ada", tenant_id="acme", project_id=lb.ALL_PROJECTS))
    assert _use(box, entry="linear", consumer="mcp:linear").state == lb.STATE_NEEDS_CONSENT
    assert refreshes == []  # nothing is refreshed for a tool the person has not allowed
    box.lockbox.set_use("linear", "acme", "default", "ada", "mcp:linear")
    assert _use(box, entry="linear", consumer="mcp:linear").value == "at-fresh"
    assert refreshes == [("linear", "ada", "acme", lb.ALL_PROJECTS, False)]

    async def _refused(server_id: str, principal_id: str, tenant_id: str, project_id: str,
                       emit_auth_updated: bool = True, only_if_due: bool = False) -> Dict[str, Any]:
        raise ValueError("Token refresh failed: invalid_grant")

    monkeypatch.setattr(box.oauth, "refresh_tokens", _refused, raising=False)
    _run(box.oauth.store_tokens("linear", due, principal_id="ada", tenant_id="acme", project_id=lb.ALL_PROJECTS))
    used = _use(box, entry="linear", consumer="mcp:linear")
    assert (used.state, used.reason) == (lb.STATE_NEEDS_RECONNECT, "refresh_refused")

    dead = {"access_token": "at-dead", "expires_at": PAST}  # expired, and nothing to refresh it with
    _run(box.oauth.store_tokens("linear", dead, principal_id="ada", tenant_id="acme", project_id=lb.ALL_PROJECTS))
    assert _use(box, entry="linear", consumer="mcp:linear").reason == "expired"


def test_a_sign_in_is_consent_for_its_own_server_in_its_own_project(box: _Box, redis: MemoryRedis) -> None:
    """A remote server's sign-in is the organization's org_linear; the server it names is its own (mcp:linear)."""
    entry = define_remote_sign_in(redis, "acme", "linear", remote_record())
    tokens = {"access_token": "at-research", "refresh_token": "rt", "expires_at": LATER,
              "_token_url": "https://auth.example/token"}
    _run(box.oauth.store_tokens(entry, tokens, principal_id="ada", tenant_id="acme", project_id="research"))
    # Stored with no use record, as every sign-in made before use records was: nobody is asked to allow it.
    own = _use(box, "research", entry=entry, consumer="mcp:linear")
    assert (own.ok, own.value, own.scope) == (True, "at-research", lb.SCOPE_PROJECT)
    assert _use(box, "research", entry=entry, consumer="mcp:other").state == lb.STATE_NEEDS_CONSENT
    # The entry's own id is no server: only the one the definition names.
    assert _use(box, "research", entry=entry, consumer="mcp:org_linear").state == lb.STATE_NEEDS_CONSENT
    described = _run(box.lockbox.describe(entry, "acme", "research", "ada"))
    assert described.uses == [{"consumer": "mcp:linear", "project_id": "research", "allowed": True, "on": True,
                               "since": 0.0, "implied": True}]

    box.lockbox.set_use(entry, "acme", "research", "ada", "mcp:linear", on=False)  # a switch-off is obeyed
    assert _use(box, "research", entry=entry, consumer="mcp:linear").state == lb.STATE_NEEDS_CONSENT
    shown = _run(box.lockbox.describe(entry, "acme", "research", "ada")).uses
    assert [(u["on"], u.get("implied", False)) for u in shown] == [(False, False)]
    redis.hset("acme:lockbox:uses", "\x1f".join((entry, "research", "ada", "mcp:linear")), "not json")
    assert _use(box, "research", entry=entry, consumer="mcp:linear").state == lb.STATE_NEEDS_CONSENT

    # A sign-in with no definition implies nothing: the server of its id is not its own.
    redis.delete("acme:lockbox:uses")
    _run(box.oauth.store_tokens("linear", tokens, principal_id="ada", tenant_id="acme", project_id="research"))
    assert _use(box, "research", entry="linear", consumer="mcp:linear").state == lb.STATE_NEEDS_CONSENT

    # An entry that serves every project, and a token, are never implied.
    redis.delete("acme:lockbox:uses")
    _run(box.oauth.delete_tokens(entry, "ada", "acme", "research"))
    _run(box.oauth.store_tokens(entry, tokens, principal_id="ada", tenant_id="acme", project_id=lb.ALL_PROJECTS))
    assert _use(box, "research", entry=entry, consumer="mcp:linear").state == lb.STATE_NEEDS_CONSENT
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN, project="research"))
    assert _use(box, "research").state == lb.STATE_NEEDS_CONSENT


def test_one_check_of_an_entry_runs_inside_the_floor(box: _Box, redis: MemoryRedis) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    asked = len(box.github.requests)
    first = _run(box.lockbox.check("github", "acme", "default", "ada", min_interval_seconds=300))
    assert first.outcome == lb.CHECK_OK and len(box.github.requests) == asked + 1
    box.github.status = 401
    again = _run(box.lockbox.check("github", "acme", "default", "ada", min_interval_seconds=300))
    assert (again.outcome, again.detail) == (lb.CHECK_NONE, "checked a moment ago")
    assert again.checked_at == first.checked_at and len(box.github.requests) == asked + 1  # no provider was asked
    assert health.needs_reconnect("acme") == []
    # Whatever the outcome: a check that decided nothing holds the floor too.
    box.github.status = 503
    redis.delete("acme:lockbox:checked:github:_all:ada")
    assert _run(box.lockbox.check("github", "acme", "default", "ada", min_interval_seconds=300)).outcome == (
        lb.CHECK_INCONCLUSIVE)
    assert _run(box.lockbox.check("github", "acme", "default", "ada", min_interval_seconds=300)).outcome == lb.CHECK_NONE
    assert 0 < redis.ttl("acme:lockbox:checked:github:_all:ada") <= 300
    # A check with no floor (the person's own, a use in a platform process) always runs.
    box.github.status = 200
    assert _run(box.lockbox.check("github", "acme", "default", "ada")).outcome == lb.CHECK_OK
    # Another entry, another person and a project's own entry each have their own floor.
    _run(box.lockbox.save_token("github", "acme", "bob", TOKEN))
    assert _run(box.lockbox.check("github", "acme", "default", "bob", min_interval_seconds=300)).outcome == lb.CHECK_OK


def test_a_sign_in_keeps_the_account_its_provider_names(box: _Box, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _info(server_id: str, tokens: Dict[str, Any], tenant_id: Any = None) -> Any:
        return True, {"email": "ada@example.com", "scope": "email"}

    monkeypatch.setattr(box.oauth, "_test_token_validity", _info, raising=False)
    assert _run(box.oauth._account_name("google_workspace", {"access_token": "at"})) == "ada@example.com"

    async def _none(server_id: str, tokens: Dict[str, Any], tenant_id: Any = None) -> Any:
        return True, None  # a server with no token check names no account

    monkeypatch.setattr(box.oauth, "_test_token_validity", _none, raising=False)
    assert _run(box.oauth._account_name("linear", {"access_token": "at"})) == ""

    async def _down(server_id: str, tokens: Dict[str, Any], tenant_id: Any = None) -> Any:
        from motet.core.security.oauth_manager import TokenValidationUnavailable

        raise TokenValidationUnavailable(server_id, "HTTP 503")

    monkeypatch.setattr(box.oauth, "_test_token_validity", _down, raising=False)
    assert _run(box.oauth._account_name("google_workspace", {"access_token": "at"})) == ""  # never fails a sign-in

    tokens = {"access_token": "at", "refresh_token": "rt", "expires_at": LATER, "account": "ada@example.com"}
    _run(box.oauth.store_tokens("google_workspace", tokens, principal_id="ada", tenant_id="acme", project_id="research"))
    described = _run(box.lockbox.describe("google_workspace", "acme", "research", "ada"))
    assert (described.account, described.kind, described.last4) == ("ada@example.com", "sign_in", "")

    async def _token_request(record: Any, data: Dict[str, Any]) -> Any:
        return 200, {"access_token": "at-new", "expires_in": 3600}, ""

    monkeypatch.setattr("motet.core.mcp.remote_oauth.token_request", _token_request)
    monkeypatch.setattr(box.oauth, "oauth_config_for", lambda server_id, tenant_id: object(), raising=False)
    monkeypatch.setattr(box.oauth, "_token_record", lambda config: {}, raising=False)
    fresh = _run(box.oauth.refresh_tokens("google_workspace", "ada", "acme", "research", emit_auth_updated=False))
    assert (fresh["access_token"], fresh["account"], fresh["refresh_token"]) == ("at-new", "ada@example.com", "rt")


def test_state_is_what_use_would_answer_with_nothing_secret(box: _Box, redis: MemoryRedis) -> None:
    def state(project: str = "default", principal: str = "ada", consumer: str = MCP_GITHUB) -> lb.EntryState:
        return _run(box.lockbox.state("github", "acme", project, principal, consumer))

    assert state().to_dict() == {"state": "needs_connection", "kind": "", "scope": "", "segment": "", "reason": "",
                                 "revision": "", "access": "", "missing_scopes": ()}
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    assert (state().state, state().kind, state().segment) == ("needs_consent", "token", lb.ALL_PROJECTS)
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    connected = state().to_dict()
    revision = connected.pop("revision")
    assert connected == {"state": "connected", "kind": "token", "scope": "organization",
                         "segment": lb.ALL_PROJECTS, "reason": "", "access": "", "missing_scopes": ()}
    # The entry's revision: a random id written with the token, the same until the token is saved again,
    # and nothing of the token.
    assert len(revision) == 32 and revision == state().revision and revision not in TOKEN and TOKEN not in revision
    assert state("research").state == "needs_consent" and state(principal="bob").state == "needs_connection"
    assert state(principal="service:acme").to_dict()["state"] == "not_a_person"
    health.mark_needs_reconnect("acme", "github", lb.ALL_PROJECTS, "ada", reason=health.REASON_EXPIRED)
    assert (state().state, state().reason) == ("needs_reconnect", "expired")
    for answer in (state(), state("research"), state(principal="bob")):
        assert TOKEN not in repr(answer) and not hasattr(answer, "value") and not hasattr(answer, "account")
    assert _audit_rows(redis) == [] and box.github.requests[1:] == []  # asking is not a use and checks nothing


def test_an_entrys_revision_changes_only_when_its_secret_is_written(box: _Box, redis: MemoryRedis) -> None:
    """Whatever was started with an entry's value compares revisions to learn the value is no longer the entry's.
    A save mints one; a check, a mark and a use switched leave it. It lives in the entry's row alone."""
    def revision(project: str = "default") -> str:
        return _run(box.lockbox.state("github", "acme", project, "ada", MCP_GITHUB)).revision

    assert revision() == ""
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    first = revision()
    assert first

    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    used = _run(box.lockbox.use("github", "acme", "default", "ada", MCP_GITHUB))
    assert (used.revision, used.segment) == (first, lb.ALL_PROJECTS)  # what an instance built now records
    _run(box.lockbox.check("github", "acme", "default", "ada"))  # rewrites the row: checked_at, the account
    health.mark_needs_reconnect("acme", "github", lb.ALL_PROJECTS, "ada", reason=health.REASON_CHECK_FAILED, redis=redis)
    assert revision() == first

    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))  # the same token saved again is a new write
    second = revision()
    assert second and second != first

    # A project's own entry has its own revision, under its own name.
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN, project="research"))
    own = revision("research")
    assert own not in ("", second) and revision() == second

    assert _run(box.lockbox.remove("github", "acme", "ada", project="research")) is True
    assert not redis.exists("acme:lockbox:revisions")  # no copy of a revision is kept outside the row
    assert revision("research") == second  # the project uses the entry for every project again
    described = _run(box.lockbox.describe("github", "acme", "default", "ada")).to_dict()
    assert "revision" not in described  # what a list shows does not carry it


def test_the_idle_pass_reads_a_tokens_revision_from_its_row_and_nothing_else(
    box: _Box, redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the platform's idle pass compares with a seat's record: the revision in the token's own row,
    read with the state, with no audit row. A sign-in is not compared, and neither is a missing entry."""
    from types import SimpleNamespace

    from motet.core.distributed import tenant_idle as ti

    monkeypatch.setattr("motet.core.security.vault_client.get_vault_client", lambda: box.vault)
    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: box.oauth)

    def installed(entry: str) -> Dict[str, Any]:
        return {"config": {"auth": {"type": "api_key", "env_var": "TOKEN", "entry": entry, "from": "person"}}}

    def seat(service: str, project: str = "default") -> Any:
        return SimpleNamespace(seat_id="mcp_1", tenant_id="acme", service_id=service,
                               instance_key=f"{service}:acme:{project}:ada")

    def now(service: str = "github", project: str = "default") -> str:
        return ti._token_revision_now(seat(service, project), installed(service), redis)

    assert now() == ""  # no entry
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    first = now()
    assert len(first) == 32 and first == _run(box.lockbox.state("github", "acme", "default", "ada", MCP_GITHUB)).revision
    _run(box.lockbox.save_token("github", "acme", "ada", OTHER_TOKEN))
    second = now()
    assert second and second != first  # a replaced token is another revision
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN, project="research"))
    assert now(project="research") not in ("", second) and now() == second  # a project's own entry is its project's
    assert _audit_rows(redis) == []  # nothing was handed over

    tokens = {"access_token": "at", "refresh_token": "rt", "expires_at": LATER}
    _run(box.oauth.store_tokens("google_workspace", tokens, principal_id="ada", tenant_id="acme", project_id="research"))
    assert _run(box.lockbox.state("google_workspace", "acme", "research", "ada", "mcp:google_workspace")).revision
    assert now("google_workspace", "research") == ""  # a sign-in is not compared
    assert ti._token_revision_now(seat("github"), {"config": {}}, redis) == ""  # a server that acts as no person


def test_a_row_that_does_not_decrypt_answers_needs_reconnect(box: _Box, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.record_errors import RecordUnreadable

    def _unreadable(**_kw: Any) -> Any:
        raise RecordUnreadable("vault", "lockbox:entry:github:acme:default:ada", "acme", "InvalidTag")

    monkeypatch.setattr(box.vault, "get_credential", _unreadable)
    used = _use(box)
    assert (used.state, used.reason, used.value) == (lb.STATE_NEEDS_RECONNECT, "unreadable", None)
    found = _run(box.lockbox.state("github", "acme", "default", "ada", MCP_GITHUB))
    assert (found.state, found.reason) == (lb.STATE_NEEDS_RECONNECT, "unreadable")


def test_a_use_checks_a_token_whose_last_check_is_old(box: _Box) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    row_id = lb.entry_vault_id("github", "acme", "ada")

    def use(after: Optional[float]) -> lb.EntryUse:
        return _run(box.lockbox.use("github", "acme", "default", "ada", MCP_GITHUB, check_after_seconds=after))

    asked = len(box.github.requests)
    assert use(lb.CHECK_AFTER_SECONDS).ok and use(None).ok and len(box.github.requests) == asked  # checked today
    box.vault.rows[row_id]["checked_at"] = "2020-01-01T00:00:00"
    assert use(None).ok and len(box.github.requests) == asked  # only a caller that asks for the check gets one
    box.github.login = "ada-renamed"
    assert use(lb.CHECK_AFTER_SECONDS).ok and len(box.github.requests) == asked + 1
    assert box.vault.rows[row_id]["account"] == "ada-renamed" and use(lb.CHECK_AFTER_SECONDS).ok
    assert len(box.github.requests) == asked + 1  # the check it just ran is fresh

    box.vault.rows[row_id]["checked_at"] = None
    box.github.status = 401
    dead = use(lb.CHECK_AFTER_SECONDS)
    assert (dead.state, dead.reason, dead.value) == (lb.STATE_NEEDS_RECONNECT, "check_failed", None)
    assert lb.CHECK_AFTER_SECONDS == 86400


def test_a_seats_lockbox_asks_the_api_for_the_state_and_the_refresh(redis: MemoryRedis,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.seat_vault_client import HttpVaultClient

    seat = HttpVaultClient(resolve_url="http://10.0.0.1:8000/api/v1/vault/resolve", auth_token="sl_lease")
    asked: List[Any] = []
    monkeypatch.setattr(seat, "entry_state", lambda entry, consumer, ctx: asked.append(
        ("state", entry, consumer, ctx.principal_id, ctx.project_id)) or {"state": "needs_consent", "kind": "token",
                                                                            "scope": "organization", "segment": "_all"})
    lockbox = lb.Lockbox(vault=seat, oauth=object(), redis=redis)
    found = _run(lockbox.state("github", "acme", "research", "ada", MCP_GITHUB))
    assert (found.state, found.kind, found.segment) == ("needs_consent", "token", "_all")
    assert asked == [("state", "github", MCP_GITHUB, "ada", "research")]

    # A due sign-in on a seat: the API refreshes, then the row is read again.
    rows = {"default": {"access_token": "at-old", "refresh_token": "rt", "expires_at": PAST,
                        "_token_url": "https://auth.example/token"}}

    class _SeatOAuth:
        def read_tokens(self, server_id: str, principal_id: str, tenant_id: str, project_id: str) -> Any:
            return rows.get(project_id)

    def _refresh(service_id: str, ctx: Any) -> bool:
        asked.append(("refresh", service_id, ctx.principal_id, ctx.project_id))
        rows["default"] = {"access_token": "at-fresh", "refresh_token": "rt", "expires_at": LATER,
                           "_token_url": "https://auth.example/token"}
        return True

    monkeypatch.setattr(seat, "get_credential", lambda **_kw: None)
    monkeypatch.setattr(seat, "refresh_oauth", _refresh)
    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "true")
    lockbox = lb.Lockbox(vault=seat, oauth=_SeatOAuth(), redis=redis)
    entry = define_remote_sign_in(redis, "acme", "linear", remote_record())  # the seat reads it from the projection
    used = _run(lockbox.use(entry, "acme", "default", "ada", "mcp:linear"))
    assert used.value == "at-fresh" and asked[-1] == ("refresh", entry, "ada", "default")


def test_a_new_sign_in_is_for_every_project_unless_the_project_has_its_own(box: _Box) -> None:
    oauth = box.oauth
    assert oauth._store_project("linear", "ada", "acme", "research", None) == lb.ALL_PROJECTS
    assert oauth._store_project("linear", "ada", "acme", "research", False) == "research"
    assert oauth._store_project("linear", "ada", "acme", "research", True) == lb.ALL_PROJECTS
    assert oauth.sign_in_project("linear", "ada", "acme", "research") == "research"  # none yet

    tokens = {"access_token": "at", "refresh_token": "rt", "expires_at": LATER}
    _run(oauth.store_tokens("linear", tokens, principal_id="ada", tenant_id="acme", project_id=lb.ALL_PROJECTS))
    assert oauth.sign_in_project("linear", "ada", "acme", "research") == lb.ALL_PROJECTS
    assert oauth.sign_in_project("linear", "ada", "acme", None) == lb.ALL_PROJECTS
    assert oauth.sign_in_project("linear", "bob", "acme", "research") == "research"

    _run(oauth.store_tokens("linear", tokens, principal_id="ada", tenant_id="acme", project_id="research"))
    assert oauth.sign_in_project("linear", "ada", "acme", "research") == "research"  # its own wins
    assert oauth.sign_in_project("linear", "ada", "acme", "default") == lb.ALL_PROJECTS
    # Reconnecting from a project that has its own sign-in replaces that one.
    assert oauth._store_project("linear", "ada", "acme", "research", None) == "research"
    assert oauth._store_project("linear", "ada", "acme", "default", None) == lb.ALL_PROJECTS


# ------------------------------------------------------------------ templates, uses, the index


def test_the_shipped_templates_file_names_github_as_a_token_or_an_apps_sign_in(tmp_path: Path) -> None:
    github = templates.get_template("github")
    assert (github.title, github.kinds, github.check.account_field) == ("GitHub", ["token", "sign_in"], "login")
    assert github.accepts("token") and github.accepts("sign_in") and "personal access token" in github.help
    # A GitHub App's sign-in asks for no scopes and says where it reaches: where the app is installed.
    app = github.sign_in.app
    assert (github.sign_in.scopes, github.sign_in.tokeninfo_url, github.sign_in.revoke_url) == ([], "", "")
    assert app.installations_url == "https://api.github.com/user/installations"
    assert app.install_link("motet-dev") == "https://github.com/apps/motet-dev/installations/new"
    assert app.install_link("") == "" and app.install_link("../evil") == ""  # no slug, no link
    assert "installed" in app.reach
    assert templates.get_template("nope") is None and templates.load_templates(tmp_path / "missing.yaml") == {}

    def _file(check_url: str, kinds: str = "[token]") -> Path:
        path = tmp_path / "t.yaml"
        path.write_text(f"templates:\n  x:\n    title: X\n    kinds: {kinds}\n    check:\n      url: {check_url}\n")
        return path

    assert templates.load_templates(_file("https://api.example.com/me"))["x"].check.method == "GET"
    for refused in (_file("http://api.example.com/me"), _file("file:///etc/passwd"),
                    _file("https://api.example.com/me", kinds="[password]")):
        with pytest.raises(ValueError):
            templates.load_templates(refused)
    slow = templates.TemplateCheck(url="https://api.example.com/me", timeout_seconds=600)
    assert slow.timeout == templates.MAX_CHECK_TIMEOUT_SECONDS


def test_a_service_with_a_template_is_the_templates_alone_and_an_organizations_server_is_its_own(
        redis: MemoryRedis) -> None:
    """The card and the list ask the one reader: a template, or the organization's definition, which a remote
    server's sign-in is (``source`` organization). A server's own id is no service."""
    entry = define_remote_sign_in(redis, "acme", "supabase", remote_record(scopes=["x"]))
    services = lb.entry_services("acme")
    google = templates.get_template("google_workspace")
    assert services["google_workspace"] == {"title": "Google Workspace", "kinds": ["sign_in"], "help": google.help,
                                            "description": google.description, "source": "platform",
                                            "revision": 0, "generation": "", "hosts": ["*.googleapis.com"],
                                            "signs_in_at": "", "tokens_at": ""}
    assert services["github"]["kinds"] == ["token", "sign_in"] and services["github"]["source"] == "platform"
    assert "supabase" not in services
    assert services[entry] == {"title": "Supabase", "kinds": ["sign_in"], "help": "",
                               "description": "https://mcp.example/mcp", "source": "organization",
                               "revision": 1, "generation": "", "hosts": [], "signs_in_at": "",
                               "tokens_at": ""}
    assert lb.sign_in_provider("google_workspace", "acme")["provider"] == "google"
    # A remote server's sign-in names no address: a person signs in through the API, which holds its client.
    assert lb.sign_in_provider(entry, "acme") == {"provider": "Supabase", "scopes": ["x"], "auth_url": ""}
    assert lb.sign_in_provider("supabase", "acme") is None
    assert lb.sign_in_provider(entry, "globex") is None and entry not in lb.entry_services("globex")
    # GitHub's sign-in is its template's, whatever an organization installed under its name.
    assert lb.sign_in_provider("github", "acme") == {"provider": "github", "scopes": [],
                                                     "auth_url": "https://github.com/login/oauth/authorize"}


def test_a_template_carries_how_a_person_signs_in_exactly_when_it_takes_a_sign_in(tmp_path: Path) -> None:
    google = templates.get_template("google_workspace")
    assert (google.title, google.kinds, google.description != "") == ("Google Workspace", ["sign_in"], True)
    found = reader.sign_in("google_workspace", None)
    assert (found.provider, found.auth_url) == ("google", "https://accounts.google.com/o/oauth2/v2/auth")
    assert found.tokeninfo_url == "https://www.googleapis.com/oauth2/v3/tokeninfo" and len(found.scopes) == 7
    assert found.params == {"access_type": "offline", "prompt": "consent"}
    assert google.sign_in.app is None and reader.sign_in("nope", None) is None
    assert google.proxy is not None

    def _file(body: str) -> Path:
        path = tmp_path / "t.yaml"
        path.write_text("templates:\n  x:\n    title: X\n" + body)
        return path

    block = ("    sign_in:\n      auth_url: https://id.example/auth\n      token_url: https://id.example/token\n")
    loaded = templates.load_templates(_file("    kinds: [sign_in]\n" + block))["x"].sign_in
    assert (loaded.provider, loaded.revoke_url, loaded.tokeninfo_url, loaded.scopes, loaded.params) == (
        "", "", "", [], {})
    for body, why in (
        ("    kinds: [sign_in]\n", "takes a sign-in exactly when it has a sign_in block"),
        ("    kinds: [token]\n" + block, "takes a sign-in exactly when it has a sign_in block"),
        ("    kinds: [sign_in]\n" + block.replace("https://id.example/auth", "http://id.example/auth"),
         "must be an https address"),
        ("    kinds: [sign_in]\n" + block + "      revoke_url: ftp://id.example/revoke\n",
         "must be an https address"),
        ("    kinds: [sign_in]\n" + block + "      scopes: ['', drive]\n", "none of them empty"),
        ("    kinds: [sign_in]\n    sign_in:\n      auth_url: https://id.example/auth\n", "token_url"),
        ("    kinds: [sign_in]\n" + block + _APP, "names an app, whose installations are asked as its check asks"),
        ("    kinds: [sign_in]\n" + _CHECK + block + _APP.replace("{slug}", "{owner}"), "holds no placeholder"),
        ("    kinds: [sign_in]\n" + _CHECK + block + _APP.replace("https://id.example/apps", "http://id.example/apps"),
         "must be an https address"),
    ):
        with pytest.raises(ValueError, match=why):
            templates.load_templates(_file(body))
    app = templates.load_templates(_file("    kinds: [sign_in]\n" + _CHECK + block + _APP))["x"].sign_in.app
    assert (app.list_field, app.account_field, app.selection_field) == ("installations", "account.login", "")


_CHECK = "    check:\n      url: https://api.example.com/me\n      account_field: login\n"
_APP = ("      app:\n        reach: Only where the app is installed.\n"
        "        install_url: https://id.example/apps/{slug}/installations/new\n"
        "        installations_url: https://api.example.com/user/installations\n")


#: GitHub's proxy part as it was reviewed: a change to the template's block is a change to this.
GITHUB_PART = {
    "entry": "github",
    "hosts": ["api.github.com", "uploads.github.com", "github.com", "codeload.github.com",
              "objects.githubusercontent.com"],
    "rules": [
        {"host": "api.github.com", "header": "Authorization", "format": {"scheme": "token"}, "on": "always"},
        {"host": "uploads.github.com", "header": "Authorization", "format": {"scheme": "token"}, "on": "always"},
        {"host": "github.com", "header": "Authorization", "format": {"basic_user": "x-access-token"}, "on": "always"},
    ],
    "env": {"GH_TOKEN": "motet-placeholder-github"},
    "levels": {"read": [
        {"host": "api.github.com", "methods": ["GET", "HEAD"], "not_path": "/graphql"},
        {"host": "api.github.com", "methods": ["POST"], "path": "/graphql", "graphql": "query"},
        {"host": "github.com", "methods": ["GET"], "path": "/*/*/info/refs", "query": {"service": "git-upload-pack"}},
        {"host": "github.com", "methods": ["POST"], "path": "/*/*/git-upload-pack"},
    ]},
    "reaches": "`gh` and `git` to github.com",
}


def test_a_template_carries_its_services_proxy_part_and_the_platform_reads_it_there(tmp_path: Path) -> None:
    # The shipped file: GitHub's part, whole. A service with no proxy block has none.
    assert reader.proxy_part("github", None).as_dict() == GITHUB_PART
    assert set(reader.proxy_parts(None)) == {"github", "google_workspace"}
    assert reader.proxy_part("nope", None) is None and reader.proxy_part("", None) is None

    def _file(proxy: str) -> Path:
        path = tmp_path / "t.yaml"
        path.write_text(f"templates:\n  linear:\n    title: Linear\n    proxy: {proxy}\n  plain:\n    title: Plain\n")
        return path

    # A proxy part without its entry, which is the template's id: a Bearer rule and a read level.
    bearer = ("{hosts: [API.linear.app], reaches: requests to Linear, rules: [{host: api.linear.app, "
              "header: Authorization, format: {scheme: Bearer}}], levels: {read: [{host: api.linear.app, "
              "methods: [GET, HEAD]}]}}")
    loaded = templates.load_templates(_file(bearer))
    linear = loaded["linear"].proxy
    assert loaded["plain"].proxy is None
    assert linear.hosts == ("api.linear.app",) and linear.reaches == "requests to Linear"
    assert linear.rule_for("api.linear.app").header_value("lin_x") == "Bearer lin_x"
    from motet_sdk.entry_rules import level_refusal

    assert level_refusal(linear, "read", "api.linear.app", "GET", "/issues", "", None) is None
    assert level_refusal(linear, "read", "api.linear.app", "POST", "/graphql", "", None)
    assert level_refusal(linear, "write", "api.linear.app", "POST", "/graphql", "", None) is None
    # The full form is a proxy part without its entry, which is the template's id.
    full = ("{hosts: [api.linear.app, files.linear.app], rules: [{host: api.linear.app, header: X-Key}], "
            "env: {LINEAR_API_KEY: motet-placeholder-linear}}")
    part = templates.load_templates(_file(full))["linear"].proxy
    assert (part.entry, part.hosts, dict(part.env)) == (
        "linear", ("api.linear.app", "files.linear.app"), {"LINEAR_API_KEY": "motet-placeholder-linear"})
    assert part.rule_for("api.linear.app").header_value("lin_x") == "lin_x" and part.read == ()
    # A block that is wrong is refused when the file is loaded, never half used.
    for refused, why in (
        ("{host: api.linear.app}", "which a proxy part does not have"),
        ("{entry: github, hosts: [api.linear.app], rules: [{host: api.linear.app, header: A}]}", "the template's id"),
        ("{hosts: [api.linear.app], rules: [{host: other.example, header: A}]}", "which its hosts do not list"),
        ("{hosts: [api.linear.app], rules: []}", "between 1 and"),
        ("{hosts: [api.linear.app], rules: [{host: api.linear.app, header: A}], env: {TOKEN: real-secret}}",
         "not a placeholder"),
        ("{hosts: [api.linear.app], rules: [{host: api.linear.app, header: A}], levels: {admin: []}}",
         "a level other than read"),
        ("api.linear.app", "is a mapping"),
    ):
        with pytest.raises(ValueError, match=why):
            templates.load_templates(_file(refused))


@pytest.mark.parametrize("reported, kept", [
    ("2026-12-01 00:00:00 UTC", "2026-12-01T00:00:00"),
    ("2026-12-01 00:00:00 -0400", "2026-12-01T04:00:00"),
    ("2026-12-01T00:00:00Z", "2026-12-01T00:00:00"),
    ("2026-12-01T02:00:00+02:00", "2026-12-01T00:00:00"),
    ("Tue, 01 Dec 2026 00:00:00 GMT", "2026-12-01T00:00:00"),
    ("next tuesday", None), ("", None), (None, None),
])
def test_a_providers_expiry_is_kept_as_utc(reported: Optional[str], kept: Optional[str]) -> None:
    assert templates.parse_expiry(reported) == kept


def test_use_records_are_per_entry_project_person_and_consumer(redis: MemoryRedis) -> None:
    first = uses.set_use("acme", "github", "default", "ada", MCP_GITHUB)
    assert first["allowed"] is True and first["on"] is True
    assert uses.set_use("acme", "github", "default", "ada", MCP_GITHUB, on=False)["since"] == first["since"]
    assert not uses.allowed("acme", "github", "default", "ada", MCP_GITHUB)
    uses.set_use("acme", "github", "default", "ada", MCP_GITHUB)
    assert uses.allowed("acme", "github", "default", "ada", MCP_GITHUB)
    assert uses.allowed("acme", "github", None, "ada", MCP_GITHUB)  # no project is "default"
    for other in (("acme", "github", "research", "ada", MCP_GITHUB), ("acme", "github", "default", "bob", MCP_GITHUB),
                  ("acme", "linear", "default", "ada", MCP_GITHUB), ("acme", "github", "default", "ada", "mcp:other"),
                  ("globex", "github", "default", "ada", MCP_GITHUB)):
        assert not uses.allowed(*other)
    assert list(redis.hgetall("acme:lockbox:uses")) == ["\x1f".join(("github", "default", "ada", MCP_GITHUB))]
    uses.set_use("acme", "github", "research", "ada", "mcp:other")
    assert [(u["project_id"], u["consumer"]) for u in uses.uses_of("acme", "github", "ada")] == [
        ("default", MCP_GITHUB), ("research", "mcp:other")]
    assert uses.forget("acme", "github", "ada", projects=["research"]) == 1
    assert uses.forget("acme", "github", "ada", consumer="mcp:nothing") == 0
    assert uses.forget("acme", "github", "ada") == 1 and uses.uses_of("acme", "github", "ada") == []
    assert uses.mcp_consumer("github") == MCP_GITHUB
    for incomplete in (("", "github", "p", "ada", "c"), ("acme", "", "p", "ada", "c"), ("acme", "github", "p", "", "c"),
                       ("acme", "github", "p", "ada", ""), ("acme", "git\x1fhub", "p", "ada", "c")):
        with pytest.raises(ValueError):
            uses.set_use(*incomplete)


def test_a_use_record_that_cannot_be_read_or_written_raises() -> None:
    class _Down:
        def __getattr__(self, name: str) -> Callable[..., Any]:
            def _fail(*_a: Any, **_k: Any) -> Any:
                raise ConnectionError("valkey is down")
            return _fail

    with pytest.raises(ConnectionError):
        uses.allowed("acme", "github", "default", "ada", MCP_GITHUB, redis=_Down())
    with pytest.raises(ConnectionError):
        uses.set_use("acme", "github", "default", "ada", MCP_GITHUB, redis=_Down())


def test_the_reconnect_index_keeps_its_key_and_answers_one_entry(redis: MemoryRedis) -> None:
    assert health.LOGICAL_KEY == "connections:needs_reconnect"
    assert (health.REASON_CHECK_FAILED, health.REASON_EXPIRED) == ("check_failed", "expired")
    assert health.marked("acme", "github", lb.ALL_PROJECTS, "ada") is None
    health.mark_needs_reconnect("acme", "github", lb.ALL_PROJECTS, "ada", reason=health.REASON_CHECK_FAILED)
    health.mark_needs_reconnect("acme", "github", "research", "ada", reason=health.REASON_EXPIRED)
    assert health.marked("acme", "github", lb.ALL_PROJECTS, "ada")["reason"] == "check_failed"
    assert health.marked("acme", "github", "research", "ada")["reason"] == "expired"
    assert health.marked("acme", "github", "default", "ada") is None and health.marked("", "github", "x", "ada") is None
    assert list(redis.hgetall("acme:connections:needs_reconnect")) == [
        "\x1f".join(("github", lb.ALL_PROJECTS, "ada")), "\x1f".join(("github", "research", "ada"))]


# ------------------------------------------------------------------ the agent's own code in a workspace


def _project_setting(redis: MemoryRedis, value: str, project: str = "default") -> None:
    from motet.core.tenancy.agent_accounts import agent_accounts_key

    redis.hset(agent_accounts_key("acme"), project, value)


def test_the_agents_own_code_uses_an_entry_only_where_the_project_lets_members_give_it(
        box: _Box, redis: MemoryRedis, events: List[Dict[str, Any]]) -> None:
    chat = "conversation:c1"
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    events.clear()
    assert box.lockbox.set_use("github", "acme", "default", "ada", chat)["access"] == "read"
    assert events == []  # nothing holds a value for a chat: no server is told

    # Allowed by the person, and the project has not turned the setting on (nothing is projected for it).
    refused = _use(box, consumer=chat)
    assert (refused.state, refused.reason, refused.value) == ("needs_consent", lb.REASON_PROJECT_SETTING_OFF, None)
    _project_setting(redis, "off")
    assert _use(box, consumer=chat).reason == lb.REASON_PROJECT_SETTING_OFF
    # The setting comes first: someone with no entry is not told to connect one they could not use.
    assert _use(box, principal="bob", consumer=chat).state == "needs_consent"
    assert _audit_rows(redis) == []

    _project_setting(redis, "on")
    used = _use(box, consumer=chat)
    assert used.ok and used.value == TOKEN and used.access == "read"
    assert _run(box.lockbox.state("github", "acme", "default", "ada", chat)).to_dict()["access"] == "read"
    assert [row["side"] for row in _audit_rows(redis)] == [chat]
    assert _use(box, principal="bob", consumer=chat).state == "needs_connection"
    assert _use(box, project="research", consumer=chat).reason == lb.REASON_PROJECT_SETTING_OFF  # another project's

    # The level is the person's to raise, and a switch keeps it.
    assert box.lockbox.set_use("github", "acme", "default", "ada", chat, access="write")["access"] == "write"
    box.lockbox.set_use("github", "acme", "default", "ada", chat, on=False)
    off = _use(box, consumer=chat)
    assert (off.state, off.reason, off.access) == ("needs_consent", "", "")
    box.lockbox.set_use("github", "acme", "default", "ada", chat)
    assert _use(box, consumer=chat).access == "write"
    with pytest.raises(lb.LockboxError):
        box.lockbox.set_use("github", "acme", "default", "ada", chat, access="admin")
    with pytest.raises(lb.LockboxError):
        box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB, access="read")

    # Turning the setting off stops the use and keeps what the person chose.
    _project_setting(redis, "off")
    assert _use(box, consumer=chat).state == "needs_consent"
    _project_setting(redis, "on")
    assert _use(box, consumer=chat).access == "write"
    # An MCP server's use never depended on the setting.
    _project_setting(redis, "off")
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    assert _use(box).ok and _use(box).access == ""


def test_a_chat_without_its_own_use_takes_the_persons_default_and_an_own_workspace_only_its_own(
        box: _Box, redis: MemoryRedis) -> None:
    _project_setting(redis, "on")
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    assert _use(box, consumer="conversation:c1").state == "needs_consent"

    # The use for all chats is read only: the Lockbox refuses write for it, and one chat is raised on its own.
    with pytest.raises(lb.LockboxError, match="read only"):
        box.lockbox.set_use("github", "acme", "default", "ada", "conversations", access="write")
    box.lockbox.set_use("github", "acme", "default", "ada", "conversations")
    assert _use(box, consumer="conversation:c1").access == "read"  # every chat of theirs, existing and new
    assert _use(box, consumer="conversations").access == "read"
    assert _use(box, consumer="workspace:ws_1").state == "needs_consent"  # the default is for chats' own workspaces

    box.lockbox.set_use("github", "acme", "default", "ada", "conversation:c1", on=False)
    assert _use(box, consumer="conversation:c1").state == "needs_consent"  # one chat switched off stays off
    assert _use(box, consumer="conversation:c2").ok
    box.lockbox.set_use("github", "acme", "default", "ada", "conversation:c2", access="write")
    assert _use(box, consumer="conversation:c2").access == "write"  # a chat's own use carries its own level

    box.lockbox.set_use("github", "acme", "default", "ada", "workspace:ws_1")
    assert _use(box, consumer="workspace:ws_1").access == "read"
    box.lockbox.set_use("github", "acme", "default", "ada", "conversations", on=False)
    assert _use(box, consumer="conversation:c3").state == "needs_consent"
    assert _use(box, consumer="workspace:ws_1").ok


# ------------------------------------------------------------------ a skills bundle as a consumer

SKILLS = "bundle:gh-skills"


@pytest.fixture
def skills(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """acme runs gh-skills, a skills bundle whose credential names github; ``access`` is what its installed
    version declares, ``reads`` every judgement of a bundle the Lockbox asked for."""
    from types import SimpleNamespace

    from motet.core.security.lockbox_services import proxy_parts
    from motet_sdk.exec_config import declared_credentials

    held: Dict[str, Any] = {"access": "write", "named": True, "installed": True, "reads": [], "entry": "github",
                            "scopes": [], "tools_entries": ["github"], "tools_scopes": {}}

    def _installed(_client: Any, tenant_id: str, bundle_id: str, **_kw: Any) -> Any:
        held["reads"].append((tenant_id, bundle_id))
        if (tenant_id, bundle_id) == ("acme", "crm-tools"):
            # A tools bundle; ``tools_scopes`` is its manifest's permissions.entries mappings, as its catalog holds them.
            return (SimpleNamespace(name=bundle_id, bundle_version="v7", publisher="acme"),
                    {"type": "tools", "exec": {"network": {"mode": "hosts", "hosts": ["api.github.com"]}},
                     "permissions": {"entries": list(held["tools_entries"]),
                                     "entry_scopes": dict(held["tools_scopes"])}})
        if (tenant_id, bundle_id) != ("acme", "gh-skills") or not held["installed"]:
            return None, None
        credentials = [c.as_dict() for c in declared_credentials({"credentials": [
            {"name": "github", "entry": held["entry"], "from": "person", "access": held["access"],
             "scopes_needed": held["scopes"]}]},
            parts=proxy_parts(None))]
        catalog = {"type": "skills", "exec": {"network": {"mode": "hosts", "hosts": []},
                                              "credentials": credentials if held["named"] else []}}
        return SimpleNamespace(name=bundle_id, bundle_version="v3", publisher="vendor"), catalog

    monkeypatch.setattr("motet.core.bundles.seat_settings.installed_catalog", _installed)
    return held


DRIVE = "https://www.googleapis.com/auth/drive"
GMAIL = "https://www.googleapis.com/auth/gmail.readonly"


def _signed_in(box: _Box, **row: Any) -> None:
    """The person's Google sign-in for every project, with what its row records."""
    tokens = {"access_token": "at-google", "refresh_token": "rt", "expires_at": LATER, **row}
    _run(box.oauth.store_tokens("google_workspace", tokens, principal_id="ada", tenant_id="acme",
                                project_id=lb.ALL_PROJECTS))


def _google(box: _Box) -> lb.EntryState:
    return _run(box.lockbox.state("google_workspace", "acme", "research", "ada", SKILLS))


def _use_google(box: _Box) -> lb.EntryUse:
    return _run(box.lockbox.use("google_workspace", "acme", "research", "ada", SKILLS))


@pytest.fixture
def needs_drive(box: _Box, skills: Dict[str, Any]) -> Dict[str, Any]:
    """gh-skills names the person's Google sign-in and needs Drive; the person allowed it in ``research``."""
    box.lockbox._registry = object()
    skills.update(entry="google_workspace", scopes=[DRIVE])
    box.lockbox.set_use("google_workspace", "acme", "research", "ada", SKILLS)
    return skills


def test_a_sign_in_that_holds_every_needed_scope_is_used(box: _Box, needs_drive: Dict[str, Any]) -> None:
    _signed_in(box, scope=f"{GMAIL} {DRIVE}")
    assert (_google(box).state, _google(box).missing_scopes) == (lb.STATE_CONNECTED, ())
    assert _use_google(box).value == "at-google"


def test_a_sign_in_that_lacks_a_needed_scope_gives_the_skill_nothing(
        box: _Box, redis: MemoryRedis, needs_drive: Dict[str, Any]) -> None:
    needs_drive["scopes"] = [DRIVE, GMAIL]
    _signed_in(box, scope=GMAIL)
    found = _google(box)
    assert (found.state, found.reason, found.missing_scopes) == (lb.STATE_NEEDS_SCOPES, lb.REASON_SCOPES_MISSING, (DRIVE,))
    assert found.access == "" and "at-google" not in str(found.to_dict())
    used = _use_google(box)
    assert (used.state, used.value, used.ok, used.missing_scopes) == (lb.STATE_NEEDS_SCOPES, None, False, (DRIVE,))
    assert _audit_rows(redis) == []  # nothing was handed over


def test_a_broader_scope_does_not_stand_in_for_the_one_named(box: _Box, needs_drive: Dict[str, Any]) -> None:
    needs_drive["scopes"] = ["https://www.googleapis.com/auth/drive.readonly"]
    _signed_in(box, scope=DRIVE)
    assert _google(box).missing_scopes == ("https://www.googleapis.com/auth/drive.readonly",)


@pytest.mark.parametrize("row", [{}, {"scope": ""}, {"scope": "   "}, {"scope": ["drive"]}])
def test_a_sign_in_that_records_no_scopes_is_not_ready_and_says_why(
        box: _Box, needs_drive: Dict[str, Any], row: Dict[str, Any]) -> None:
    _signed_in(box, **row)
    found = _google(box)
    assert (found.state, found.reason, found.missing_scopes) == (
        lb.STATE_NEEDS_SCOPES, lb.REASON_SCOPES_NOT_RECORDED, (DRIVE,))
    assert not _use_google(box).ok


def test_a_token_has_no_scopes_so_a_bundle_that_names_some_is_not_ready(box: _Box, skills: Dict[str, Any]) -> None:
    box.lockbox._registry = object()
    skills["scopes"] = ["repo"]
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS)
    found = _state(box)
    assert (found.state, found.reason, found.missing_scopes) == (
        lb.STATE_NEEDS_SCOPES, lb.REASON_SCOPES_NOT_RECORDED, ("repo",))
    assert _use(box, "research", consumer=SKILLS).value is None


def test_the_person_allows_a_bundle_before_being_asked_to_widen_a_sign_in_for_it(
        box: _Box, needs_drive: Dict[str, Any]) -> None:
    _signed_in(box, scope=GMAIL)
    box.lockbox.set_use("google_workspace", "acme", "research", "ada", SKILLS, on=False)
    assert (_google(box).state, _google(box).missing_scopes) == (lb.STATE_NEEDS_CONSENT, ())
    box.lockbox.set_use("google_workspace", "acme", "research", "ada", SKILLS)
    assert _google(box).state == lb.STATE_NEEDS_SCOPES


def test_a_refresh_that_narrows_a_sign_in_is_checked_before_its_value_is_used(
        box: _Box, redis: MemoryRedis, needs_drive: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    _signed_in(box, scope=DRIVE, expires_at=PAST)

    async def _narrowed(server_id: str, principal_id: str, tenant_id: str, project_id: str, **_kw: Any) -> Any:
        fresh = {"access_token": "at-fresh", "refresh_token": "rt", "expires_at": LATER, "scope": GMAIL}
        await box.oauth.store_tokens(server_id, fresh, principal_id=principal_id, tenant_id=tenant_id,
                                     project_id=project_id)
        return fresh, True

    monkeypatch.setattr(box.oauth, "refresh_if_due", _narrowed)
    used = _use_google(box)
    assert (used.state, used.value, used.reason) == (lb.STATE_NEEDS_SCOPES, None, lb.REASON_SCOPES_MISSING)
    assert used.missing_scopes == (DRIVE,) and _audit_rows(redis) == []


def test_other_consumers_of_a_sign_in_are_not_held_to_a_bundles_scopes(box: _Box, needs_drive: Dict[str, Any]) -> None:
    _signed_in(box, scope=GMAIL)
    box.lockbox.set_use("google_workspace", "acme", "research", "ada", "mcp:google_workspace")
    found = _run(box.lockbox.state("google_workspace", "acme", "research", "ada", "mcp:google_workspace"))
    assert (found.state, found.missing_scopes) == (lb.STATE_CONNECTED, ())


TOOLS = "bundle:crm-tools"


@pytest.fixture
def tools_need_drive(box: _Box, skills: Dict[str, Any]) -> Dict[str, Any]:
    """crm-tools names the person's Google sign-in with Drive in its manifest (``{entry, scopes_needed}``); the
    person allowed it in ``research``."""
    box.lockbox._registry = object()
    skills.update(tools_entries=["google_workspace"], tools_scopes={"google_workspace": [DRIVE]})
    box.lockbox.set_use("google_workspace", "acme", "research", "ada", TOOLS)
    return skills


def _tools_google(box: _Box) -> Tuple[lb.EntryState, lb.EntryUse]:
    return (_run(box.lockbox.state("google_workspace", "acme", "research", "ada", TOOLS)),
            _run(box.lockbox.use("google_workspace", "acme", "research", "ada", TOOLS)))


def test_a_tools_bundle_whose_manifest_names_scopes_gets_nothing_until_the_sign_in_holds_them(
        box: _Box, redis: MemoryRedis, tools_need_drive: Dict[str, Any]) -> None:
    _signed_in(box, scope=GMAIL)
    state, used = _tools_google(box)
    assert (state.state, state.reason, state.missing_scopes) == (
        lb.STATE_NEEDS_SCOPES, lb.REASON_SCOPES_MISSING, (DRIVE,))
    assert (used.state, used.value, used.missing_scopes) == (lb.STATE_NEEDS_SCOPES, None, (DRIVE,))
    assert _audit_rows(redis) == []  # nothing was handed over
    # A new sign-in that holds the scope is used, with its audit row.
    _signed_in(box, scope=f"{GMAIL} {DRIVE}")
    state, used = _tools_google(box)
    assert (state.state, used.value) == (lb.STATE_CONNECTED, "at-google") and len(_audit_rows(redis)) == 1


def test_a_tools_bundle_is_asked_to_widen_a_sign_in_only_once_the_person_allowed_it(
        box: _Box, tools_need_drive: Dict[str, Any]) -> None:
    _signed_in(box, scope=GMAIL)
    box.lockbox.set_use("google_workspace", "acme", "research", "ada", TOOLS, on=False)
    assert _tools_google(box)[0].state == lb.STATE_NEEDS_CONSENT
    # A sign-in that records no scopes, and the manifest's plain id, follow the same rule a skills bundle's do.
    box.lockbox.set_use("google_workspace", "acme", "research", "ada", TOOLS)
    _signed_in(box)
    assert _tools_google(box)[0].reason == lb.REASON_SCOPES_NOT_RECORDED
    tools_need_drive["tools_scopes"] = {}
    assert _tools_google(box)[1].value == "at-google"


def test_a_refresh_that_narrows_a_sign_in_is_checked_for_a_tools_bundle_too(
        box: _Box, redis: MemoryRedis, tools_need_drive: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    _signed_in(box, scope=DRIVE, expires_at=PAST)

    async def _narrowed(server_id: str, principal_id: str, tenant_id: str, project_id: str, **_kw: Any) -> Any:
        fresh = {"access_token": "at-fresh", "refresh_token": "rt", "expires_at": LATER, "scope": GMAIL}
        await box.oauth.store_tokens(server_id, fresh, principal_id=principal_id, tenant_id=tenant_id,
                                     project_id=project_id)
        return fresh, True

    monkeypatch.setattr(box.oauth, "refresh_if_due", _narrowed)
    used = _tools_google(box)[1]
    assert (used.state, used.value, used.missing_scopes) == (lb.STATE_NEEDS_SCOPES, None, (DRIVE,))
    assert _audit_rows(redis) == []


def _state(box: _Box, consumer: str = SKILLS, project: str = "research") -> lb.EntryState:
    return _run(box.lockbox.state("github", "acme", project, "ada", consumer))


def _stored(redis: MemoryRedis, consumer: str = SKILLS, project: str = "research") -> Dict[str, Any]:
    return {k: v for k, v in (uses.record("acme", "github", project, "ada", consumer, redis=redis) or {}).items()
            if k != "since"}


def test_a_skills_bundle_uses_an_entry_at_the_lower_of_its_declared_level_and_what_the_person_allowed(
        box: _Box, redis: MemoryRedis, skills: Dict[str, Any]) -> None:
    box.lockbox._registry = object()
    # No entry: connect first. An entry and no Allow: the person is asked.
    assert _state(box).state == lb.STATE_NEEDS_CONNECTION
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    assert (_state(box).state, _state(box).reason, _state(box).access) == (lb.STATE_NEEDS_CONSENT, "", "")
    # Allow starts at the level the installed version declares, and the person answered for that level.
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS)
    assert _stored(redis) == {"allowed": True, "on": True, "access": "write", "asked": "write"}
    assert (_state(box).state, _state(box).access) == (lb.STATE_CONNECTED, "write")
    used = _use(box, "research", consumer=SKILLS)
    assert used.ok and used.access == "write" and used.value == TOKEN
    assert _use(box, "default", consumer=SKILLS).state == lb.STATE_NEEDS_CONSENT   # allowed in one project only
    # The person holds it to read: the level in force is read, and they are not asked again.
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS, access="read")
    assert _stored(redis) == {"allowed": True, "on": True, "access": "read", "asked": "write"}
    assert (_state(box).state, _state(box).access) == (lb.STATE_CONNECTED, "read")
    # A switch is not an answer: it keeps both levels, and off stops the bundle.
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS, on=False)
    assert _state(box).state == lb.STATE_NEEDS_CONSENT and _state(box).reason == ""
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS)
    assert _stored(redis) == {"allowed": True, "on": True, "access": "read", "asked": "write"}
    # A version that declares read: the lower level, and nobody is asked.
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS, access="write")
    skills["access"] = "read"
    assert (_state(box).state, _state(box).access) == (lb.STATE_CONNECTED, "read")


def test_a_use_switched_on_under_a_version_that_asks_for_less_follows_it_and_the_next_rise_asks_again(
        box: _Box, redis: MemoryRedis, skills: Dict[str, Any]) -> None:
    box.lockbox._registry = object()
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS, access="read")  # held to read against write
    assert _stored(redis) == {"allowed": True, "on": True, "access": "read", "asked": "write"}
    # The version moves to read: nobody is asked, and the record waits for the person's next switch.
    skills["access"] = "read"
    assert (_state(box).state, _state(box).access) == (lb.STATE_CONNECTED, "read")
    assert _stored(redis)["asked"] == "write"
    # Switching off reads nothing of the bundle and keeps the levels; switching on follows the version.
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS, on=False)
    assert _stored(redis)["asked"] == "write"
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS)
    assert _stored(redis) == {"allowed": True, "on": True, "access": "read", "asked": "read"}
    assert (_state(box).state, _state(box).access) == (lb.STATE_CONNECTED, "read")
    # The next version asks for write: the person is asked, and a switch is still no answer.
    skills["access"] = "write"
    state = _state(box)
    assert (state.state, state.reason, state.access) == (lb.STATE_NEEDS_CONSENT, lb.REASON_BUNDLE_ASKS_MORE, "")
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS)
    assert _stored(redis) == {"allowed": True, "on": True, "access": "read", "asked": "read"}
    assert _state(box).state == lb.STATE_NEEDS_CONSENT
    # Only the person's answer raises it.
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS, access="write")
    assert _stored(redis) == {"allowed": True, "on": True, "access": "write", "asked": "write"}
    assert (_state(box).state, _state(box).access) == (lb.STATE_CONNECTED, "write")


def test_a_person_who_allowed_write_is_asked_again_after_a_read_version_they_switched_on_under(
        box: _Box, redis: MemoryRedis, skills: Dict[str, Any]) -> None:
    box.lockbox._registry = object()
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS)
    assert _stored(redis) == {"allowed": True, "on": True, "access": "write", "asked": "write"}
    skills["access"] = "read"
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS)
    # What the person allowed is kept; what the bundle asks for is the version's. Read is in force.
    assert _stored(redis) == {"allowed": True, "on": True, "access": "write", "asked": "read"}
    assert (_state(box).state, _state(box).access) == (lb.STATE_CONNECTED, "read")
    skills["access"] = "write"
    assert (_state(box).state, _state(box).reason) == (lb.STATE_NEEDS_CONSENT, lb.REASON_BUNDLE_ASKS_MORE)
    assert not _use(box, "research", consumer=SKILLS).ok


def test_a_skills_version_that_moves_from_read_to_write_asks_the_person_again(
        box: _Box, redis: MemoryRedis, skills: Dict[str, Any]) -> None:
    box.lockbox._registry = object()
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    skills["access"] = "read"
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS)
    assert _stored(redis) == {"allowed": True, "on": True, "access": "read", "asked": "read"}
    assert (_state(box).state, _state(box).access) == (lb.STATE_CONNECTED, "read")
    # A level above what the installed version declares is refused: only the bundle's own ask can be allowed.
    with pytest.raises(lb.LockboxError, match="gh-skills declares read only access to github"):
        box.lockbox.set_use("github", "acme", "research", "ada", SKILLS, access="write")
    # The new version declares write: nothing is in force until the person answers, and no value is handed over.
    skills["access"] = "write"
    state = _state(box)
    assert (state.state, state.reason, state.access) == (lb.STATE_NEEDS_CONSENT, lb.REASON_BUNDLE_ASKS_MORE, "")
    asked = _use(box, "research", consumer=SKILLS)
    assert not asked.ok and asked.value is None and asked.state == lb.STATE_NEEDS_CONSENT
    assert _audit_rows(redis) == []
    # A switch does not answer it.
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS)
    assert _state(box).state == lb.STATE_NEEDS_CONSENT
    # The person answers, and may still hold it to read: either way they are not asked again.
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS, access="read")
    assert _stored(redis)["asked"] == "write" and (_state(box).state, _state(box).access) == (lb.STATE_CONNECTED, "read")
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS, access="write")
    assert (_state(box).state, _state(box).access) == (lb.STATE_CONNECTED, "write")


def test_a_skills_bundle_that_no_longer_names_the_entry_uses_nothing_whatever_was_allowed(
        box: _Box, redis: MemoryRedis, skills: Dict[str, Any]) -> None:
    box.lockbox._registry = object()
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS)
    assert _state(box).state == lb.STATE_CONNECTED
    skills["named"] = False   # the installed version dropped the credential
    state = _state(box)
    assert (state.state, state.reason, state.access) == (lb.STATE_NEEDS_CONSENT, lb.REASON_BUNDLE_NOT_ASKING, "")
    assert not _use(box, "research", consumer=SKILLS).ok
    # Switching it off is still the person's to do, and reads nothing of the bundle.
    skills["reads"].clear()
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS, on=False)
    assert skills["reads"] == [] and _stored(redis)["on"] is False


def test_a_tools_bundles_use_has_no_level_and_is_judged_as_before(
        box: _Box, redis: MemoryRedis, skills: Dict[str, Any]) -> None:
    box.lockbox._registry = object()
    tools = "bundle:crm-tools"
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    assert _state(box, tools).state == lb.STATE_NEEDS_CONSENT
    box.lockbox.set_use("github", "acme", "research", "ada", tools)
    assert _stored(redis, tools) == {"allowed": True, "on": True}          # no level, as before
    state = _state(box, tools)
    assert (state.state, state.access) == (lb.STATE_CONNECTED, "")
    assert _use(box, "research", consumer=tools).access == ""
    with pytest.raises(lb.LockboxError, match="Only a use by the agent's own code, by a schedule or by a skills bundle"):
        box.lockbox.set_use("github", "acme", "research", "ada", tools, access="read")
    with pytest.raises(lb.LockboxError):
        box.lockbox.set_use("github", "acme", "research", "ada", MCP_GITHUB, access="read")
    # A bundle the organization does not run has nothing that says what it may do with the entry: a use allowed
    # for it does not stand, and nothing is handed over.
    box.lockbox.set_use("github", "acme", "research", "ada", "bundle:gone")
    gone = _state(box, "bundle:gone")
    assert (gone.state, gone.reason) == (lb.STATE_NEEDS_CONSENT, lb.REASON_BUNDLE_NOT_ASKING)
    assert not _use(box, "research", consumer="bundle:gone").ok


def test_a_tools_bundle_the_organizations_rule_refuses_is_given_nothing_whatever_the_person_allowed(
        box: _Box, redis: MemoryRedis, skills: Dict[str, Any]) -> None:
    """The read asks the bundle check again, so a use allowed before the check refused the bundle (its manifest
    dropped the entry, or the entry became an MCP server's sign-in) hands over no value."""
    box.lockbox._registry = object()
    tools = "bundle:crm-tools"
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.lockbox.set_use("github", "acme", "research", "ada", tools)
    assert _use(box, "research", consumer=tools).ok
    skills["tools_entries"] = []
    refused = _use(box, "research", consumer=tools)
    assert (refused.state, refused.reason, refused.value) == (lb.STATE_NEEDS_CONSENT, lb.REASON_BUNDLE_NOT_ASKING, None)
    assert (_state(box, tools).state, _state(box, tools).reason) == (lb.STATE_NEEDS_CONSENT,
                                                                    lb.REASON_BUNDLE_NOT_ASKING)


def test_a_skills_bundle_that_is_no_longer_installed_uses_nothing_and_never_falls_back_to_a_tools_bundles_rule(
        box: _Box, redis: MemoryRedis, skills: Dict[str, Any]) -> None:
    """The person held the bundle to read against a declared write. If its install goes between the worker's read
    of its credentials and the Lockbox's read, the use must not be answered connected with no level."""
    box.lockbox._registry = object()
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS, access="read")
    assert (_state(box).state, _state(box).access) == (lb.STATE_CONNECTED, "read")
    skills["installed"] = False
    state = _state(box)
    assert (state.state, state.reason, state.access) == (lb.STATE_NEEDS_CONSENT, lb.REASON_BUNDLE_NOT_ASKING, "")
    used = _use(box, "research", consumer=SKILLS)
    assert not used.ok and not used.value
    # Installed again, the person's answer stands as they gave it.
    skills["installed"] = True
    assert (_state(box).state, _state(box).access) == (lb.STATE_CONNECTED, "read")


# ------------------------------------------------------------------ Google Workspace from a workspace

GOOGLE_PART = {
    "entry": "google_workspace",
    "hosts": ["*.googleapis.com"],
    "rules": [{"host": "*.googleapis.com", "header": "Authorization", "format": {"scheme": "Bearer"},
               "on": "placeholder"}],
    "env": {"GOOGLE_WORKSPACE_CLI_TOKEN": "motet-placeholder-google"},
    "levels": {"read": [{"host": "*.googleapis.com", "methods": ["GET", "HEAD"],
                         "not_headers": ["x-http-method-override"]}]},
    "reaches": "requests to Google's APIs (*.googleapis.com)",
}
GOOGLE_SKILLS = "bundle:gws-skills"


def test_the_google_part_is_data() -> None:
    assert reader.proxy_part("google_workspace", None).as_dict() == GOOGLE_PART


def test_a_rules_on_key_means_the_same_quoted_or_not(tmp_path: Path) -> None:
    def _load(on_key: str) -> Any:
        path = tmp_path / "t.yaml"
        path.write_text("templates:\n  x:\n    title: X\n    proxy:\n      hosts: [api.example.com]\n"
                        f"      rules: [{{host: api.example.com, header: A, {on_key}: placeholder}}]\n")
        return templates.load_templates(path)["x"]

    assert _load("on").proxy.rules[0].on == "placeholder"  # YAML reads the bare word as true
    assert _load('"on"').proxy.rules[0].on == "placeholder"


@pytest.fixture
def google_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    """acme runs gws-skills, a skills bundle whose installed version names the google_workspace entry."""
    from types import SimpleNamespace

    from motet_sdk.exec_config import declared_credentials

    def _installed(_client: Any, tenant_id: str, bundle_id: str, **_kw: Any) -> Any:
        credentials = [c.as_dict() for c in declared_credentials({"credentials": [
            {"name": "google", "entry": "google_workspace", "from": "person", "access": "read"}]},
            parts=reader.proxy_parts(None))]
        catalog = {"type": "skills", "exec": {"network": {"mode": "hosts", "hosts": []}, "credentials": credentials}}
        return SimpleNamespace(name=bundle_id, bundle_version="v1", publisher="vendor"), catalog

    monkeypatch.setattr("motet.core.bundles.seat_settings.installed_catalog", _installed)


def _google_use(box: _Box) -> lb.EntryUse:
    return _use(box, "research", consumer=GOOGLE_SKILLS, entry="google_workspace")


def _google_tokens(box: _Box, tokens: Dict[str, Any]) -> None:
    _run(box.oauth.store_tokens("google_workspace", tokens, principal_id="ada", tenant_id="acme",
                                project_id=lb.ALL_PROJECTS))


def test_a_google_sign_in_is_refreshed_before_it_is_sent_and_a_refused_refresh_sends_nothing(
        box: _Box, google_skills: None, monkeypatch: pytest.MonkeyPatch) -> None:
    box.lockbox._registry = object()
    refreshes: List[str] = []
    fresh_until = "2999-06-01T12:00:00.000123"

    async def _refresh(server_id: str, principal_id: str, tenant_id: str, project_id: str,
                       emit_auth_updated: bool = True, only_if_due: bool = False) -> Dict[str, Any]:
        refreshes.append(server_id)
        fresh = {"access_token": "ya29.fresh", "refresh_token": "rt", "expires_at": fresh_until}
        await box.oauth.store_tokens(server_id, fresh, principal_id=principal_id, tenant_id=tenant_id,
                                     project_id=project_id)
        return fresh

    monkeypatch.setattr(box.oauth, "refresh_tokens", _refresh, raising=False)
    _google_tokens(box, {"access_token": "ya29.old", "refresh_token": "rt", "expires_at": PAST})
    assert _google_use(box).state == lb.STATE_NEEDS_CONSENT and refreshes == []  # nothing before the person allows it
    box.lockbox.set_use("google_workspace", "acme", "research", "ada", GOOGLE_SKILLS)
    used = _google_use(box)
    assert (used.state, used.value, used.kind, used.access) == (lb.STATE_CONNECTED, "ya29.fresh", "sign_in", "read")
    assert used.expires_at == fresh_until and refreshes == ["google_workspace"]  # the proxy is told the new expiry
    assert _google_use(box).value == "ya29.fresh" and refreshes == ["google_workspace"]  # not due: not refreshed

    async def _refused(*_a: Any, **_k: Any) -> Dict[str, Any]:
        raise ValueError("Token refresh failed: invalid_grant")

    monkeypatch.setattr(box.oauth, "refresh_tokens", _refused, raising=False)
    _google_tokens(box, {"access_token": "ya29.old", "refresh_token": "rt", "expires_at": PAST})
    refused = _google_use(box)
    assert (refused.state, refused.reason) == (lb.STATE_NEEDS_RECONNECT, "refresh_refused") and not refused.value


def test_a_skills_bundle_that_names_the_google_sign_in_is_listed_as_asking_for_it(
        redis: MemoryRedis, google_skills: None) -> None:
    from motet.core.security.lockbox_bundles import asking_bundle

    bundle = asking_bundle(redis, "acme", "gws-skills", "google_workspace")
    assert (bundle.ok, bundle.skills, bundle.access, bundle.publisher) == (True, True, "read", "vendor")
    assert list(bundle.hosts) == ["*.googleapis.com"]
    assert not asking_bundle(redis, "acme", "gws-skills", "github").ok  # it names only the one entry


def test_a_chats_code_uses_a_google_sign_in_refreshed_before_it_is_sent_and_a_host_refusing_it_marks_nothing(
        box: _Box, redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tenancy.agent_accounts import agent_accounts_key

    chat = "conversation:conv-1"
    redis.hset(agent_accounts_key("acme"), "research", "on")

    async def _refresh(server_id: str, principal_id: str, tenant_id: str, project_id: str,
                       emit_auth_updated: bool = True, only_if_due: bool = False) -> Dict[str, Any]:
        fresh = {"access_token": "ya29.fresh", "refresh_token": "rt", "expires_at": LATER}
        await box.oauth.store_tokens(server_id, fresh, principal_id=principal_id, tenant_id=tenant_id,
                                     project_id=project_id)
        return fresh

    monkeypatch.setattr(box.oauth, "refresh_tokens", _refresh, raising=False)
    _google_tokens(box, {"access_token": "ya29.old", "refresh_token": "rt", "expires_at": PAST})
    assert _use(box, "research", consumer=chat, entry="google_workspace").state == lb.STATE_NEEDS_CONSENT
    box.lockbox.set_use("google_workspace", "acme", "research", "ada", chat, access="read")
    used = _use(box, "research", consumer=chat, entry="google_workspace")
    assert (used.state, used.value, used.access, used.expires_at) == (lb.STATE_CONNECTED, "ya29.fresh", "read", LATER)
    # A sign-in has no check request: a host's 401 leaves it to its next read.
    assert _run(box.lockbox.check("google_workspace", "acme", "research", "ada")).outcome == lb.CHECK_NONE
    assert _use(box, "research", consumer=chat, entry="google_workspace").state == lb.STATE_CONNECTED


# ------------------------------------------------------------------ GitHub's sign-in (a GitHub App)


class _GitHubApp:
    """GitHub for a sign-in: the check (GET /user) and the installations the token can use."""

    def __init__(self) -> None:
        self.user_status = 200
        self.installations_status = 200
        self.installations: Any = {"total_count": 2, "installations": [
            {"account": {"login": "ada-lovelace", "type": "User"}, "repository_selection": "all"},
            {"account": {"login": "acme-corp", "type": "Organization"}, "repository_selection": "selected"},
            {"account": {}, "repository_selection": "all"},  # names no account: left out
        ]}
        self.requests: List[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/user/installations":
            return httpx.Response(self.installations_status, json=self.installations)
        body = {"login": "ada-lovelace"} if self.user_status == 200 else {"message": "Bad credentials"}
        return httpx.Response(self.user_status, json=body)


def _signed_in_to_github(box: _Box, access_token: str = "ghu_fresh", expires_at: str = LATER) -> _GitHubApp:
    app = _GitHubApp()
    box.lockbox._transport = httpx.MockTransport(app)
    signed = {"access_token": access_token, "refresh_token": "ghr_1", "expires_at": expires_at,
              "account": "ada-lovelace", "scope": ""}
    _run(box.oauth.store_tokens("github", signed, principal_id="ada", tenant_id="acme", project_id=lb.ALL_PROJECTS))
    return app


def test_a_github_sign_in_serves_every_consumer_as_a_token_does(box: _Box, redis: MemoryRedis) -> None:
    """The MCP server, a tools bundle, the workspace proxy and a schedule all read through ``use``: a sign-in's value
    is its access token, with its kind and expiry, so the proxy writes the same headers for it."""
    _signed_in_to_github(box)
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    used = _use(box)
    assert (used.state, used.kind, used.value, used.account) == (lb.STATE_CONNECTED, "sign_in", "ghu_fresh",
                                                                 "ada-lovelace")
    assert used.expires_at == LATER and used.revision  # a holder of the value learns when it changes
    part = reader.proxy_part("github", None)
    assert part.rule_for("api.github.com").header_value(used.value) == "token ghu_fresh"
    assert part.rule_for("github.com").header_value(used.value).startswith("Basic ")


def test_checking_a_github_sign_in_asks_github_whose_token_it_is_and_marks_a_refused_one(box: _Box) -> None:
    app = _signed_in_to_github(box)
    ok = _run(box.lockbox.check("github", "acme", "default", "ada"))
    assert (ok.outcome, ok.account, ok.expires_at) == (lb.CHECK_OK, "ada-lovelace", LATER)
    (request,) = app.requests
    assert (str(request.url), request.headers["Authorization"]) == ("https://api.github.com/user", "Bearer ghu_fresh")
    app.user_status = 401
    refused = _run(box.lockbox.check("github", "acme", "default", "ada"))
    assert refused.outcome == lb.CHECK_REFUSED
    described = _run(box.lockbox.describe("github", "acme", "default", "ada"))
    assert (described.state, described.kind) == (lb.STATE_NEEDS_RECONNECT, "sign_in")


def test_where_a_github_sign_in_reaches_is_asked_with_its_own_token(box: _Box) -> None:
    app = _signed_in_to_github(box)
    found = _run(box.lockbox.installations("github", "acme", "default", "ada"))
    assert [item.to_dict() for item in found] == [{"account": "ada-lovelace", "repositories": "all"},
                                                  {"account": "acme-corp", "repositories": "selected"}]
    (request,) = app.requests
    assert request.url.host == "api.github.com" and request.url.path == "/user/installations"
    assert request.headers["Authorization"] == "Bearer ghu_fresh" and request.url.params["per_page"] == "100"
    app.installations = {"total_count": 0, "installations": []}
    assert _run(box.lockbox.installations("github", "acme", "default", "ada")) == []  # reaches none: said so
    for status, body in ((500, {}), (200, {"total_count": 1}), (200, ["not", "an", "object"])):
        app.installations_status, app.installations = status, body
        assert _run(box.lockbox.installations("github", "acme", "default", "ada")) is None  # no verdict
    # Not an app's sign-in, a token, nobody, or a seat: nothing to ask.
    assert _run(box.lockbox.installations("google_workspace", "acme", "default", "ada")) is None
    assert _run(box.lockbox.installations("github", "acme", "default", "seat:w1")) is None


def test_a_github_token_has_no_installations_to_list(box: _Box) -> None:
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    assert _run(box.lockbox.installations("github", "acme", "default", "ada")) is None
    assert _run(box.lockbox.reach("github", "acme", "default", "ada")) is None


def test_an_app_sign_ins_reach_names_its_accounts_and_the_install_link(box: _Box,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    app = _signed_in_to_github(box)
    client: Dict[str, Any] = {"client_id": "Iv1.a", "slug": "motet-acme"}
    monkeypatch.setattr(box.oauth, "platform_client", lambda entry: dict(client))
    reach = _run(box.lockbox.reach("github", "acme", "default", "ada"))
    assert reach == lb.SignInReach(title="GitHub", install_url="https://github.com/apps/motet-acme/installations/new",
                                   installations=(lb.Installation("ada-lovelace", "all"),
                                                  lb.Installation("acme-corp", "selected")))
    client.pop("slug")
    assert _run(box.lockbox.reach("github", "acme", "default", "ada")).install_url == ""
    app.installations = {"total_count": 0, "installations": []}
    assert _run(box.lockbox.reach("github", "acme", "default", "ada")).installations == ()
    app.installations_status = 500
    assert _run(box.lockbox.reach("github", "acme", "default", "ada")) is None  # no verdict, never "nowhere"
    assert _run(box.lockbox.reach("google_workspace", "acme", "default", "ada")) is None  # no app's sign-in
    assert _run(box.lockbox.reach("github", "acme", "default", "seat:w1")) is None


def test_a_seats_lockbox_asks_the_api_where_an_app_sign_in_reaches(redis: MemoryRedis,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.seat_vault_client import HttpVaultClient

    seat = HttpVaultClient(resolve_url="http://10.0.0.1:8000/api/v1/vault/resolve", auth_token="sl_lease")
    asked: List[Any] = []
    answer: Dict[str, Any] = {"known": True, "title": "GitHub", "install_url": "https://github.com/x",
                              "installations": [{"account": "acme-corp", "repositories": "selected"}]}
    monkeypatch.setattr(seat, "entry_reach", lambda entry, ctx: asked.append(
        (entry, ctx.principal_id, ctx.project_id)) or answer)
    lockbox = lb.Lockbox(vault=seat, oauth=object(), redis=redis)
    assert _run(lockbox.reach("github", "acme", "research", "ada")) == lb.SignInReach(
        title="GitHub", installations=(lb.Installation("acme-corp", "selected"),), install_url="https://github.com/x")
    assert asked == [("github", "ada", "research")]
    assert _run(lockbox.reach("google_workspace", "acme", "research", "ada")) is None and len(asked) == 1  # not asked
    answer = {"known": False}
    assert _run(lockbox.reach("github", "acme", "research", "ada")) is None


# ------------------------------------------------------------------ the organization's narrowing (ADR-0215 step 2)


def _narrow(redis: MemoryRedis, entry: str = "github", **switches: bool) -> None:
    """acme's record of ``entry`` with ``switches`` on, as the tenant projection writes it."""
    from motet.core.security.lockbox_services import Narrowing, OrganizationRecord, services_key

    redis.hset(services_key("acme"), entry,
               OrganizationRecord(service_id=entry, narrowing=Narrowing(**switches)).to_json())


def test_the_organization_keeps_the_agents_own_code_from_a_service_before_anything_the_person_allowed(
        box: _Box, redis: MemoryRedis) -> None:
    chat = "conversation:c1"
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    _project_setting(redis, "on")
    box.lockbox.set_use("github", "acme", "default", "ada", chat, access="write")
    assert _use(box, consumer=chat).access == "write"

    _narrow(redis, not_for_agent_code=True)
    used = _use(box, consumer=chat)
    assert (used.state, used.reason, used.value) == (lb.STATE_NEEDS_CONSENT, "organization_not_for_code", None)
    state = _run(box.lockbox.state("github", "acme", "default", "ada", chat))
    assert (state.state, state.reason) == (lb.STATE_NEEDS_CONSENT, "organization_not_for_code")
    # The organization's answer comes before the project's setting, and before whether the person has an entry.
    _project_setting(redis, "off")
    assert _use(box, principal="bob", consumer=chat).reason == "organization_not_for_code"
    _project_setting(redis, "on")
    # A schedule's runs are the agent's own code too.
    assert _run(box.lockbox.state("github", "acme", "default", "ada", "schedule:s1")).reason == \
        "organization_not_for_code"
    # An MCP server the organization installed is not narrowed here.
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    assert _use(box).ok
    assert [row["side"] for row in _audit_rows(redis)] == [chat, MCP_GITHUB]  # the refused reads recorded nothing

    # Not offered refuses the same uses; switched back on, the person's choice stands again.
    _narrow(redis, not_offered=True)
    assert _use(box, consumer=chat).reason == "organization_not_offered" and _use(box).ok
    _narrow(redis)
    assert _use(box, consumer=chat).access == "write"


def test_held_to_read_lowers_what_the_person_gave_and_never_raises_it(box: _Box, redis: MemoryRedis,
                                                                      skills: Dict[str, Any]) -> None:
    chat = "conversation:c1"
    box.lockbox._registry = object()
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    _project_setting(redis, "on", project="research")
    box.lockbox.set_use("github", "acme", "research", "ada", chat, access="write")
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS)
    assert _use(box, "research", consumer=chat).access == "write" and _state(box).access == "write"

    _narrow(redis, read_only=True)
    assert _use(box, "research", consumer=chat).access == "read"
    assert (_state(box).state, _state(box).access) == (lb.STATE_CONNECTED, "read")
    assert _use(box, "research", consumer=SKILLS).access == "read"
    # The person's own records keep their level: the organization's switch decides what is in force.
    assert _stored(redis)["access"] == "write"
    _narrow(redis)
    assert _use(box, "research", consumer=SKILLS).access == "write"


def test_the_organization_keeps_skills_from_a_service_and_leaves_a_tools_bundle_alone(
        box: _Box, redis: MemoryRedis, skills: Dict[str, Any]) -> None:
    box.lockbox._registry = object()
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    box.lockbox.set_use("github", "acme", "research", "ada", SKILLS)
    box.lockbox.set_use("github", "acme", "research", "ada", "bundle:crm-tools")
    _narrow(redis, not_for_skills_bundles=True, not_for_agent_code=False)
    refused = _use(box, "research", consumer=SKILLS)
    assert (refused.state, refused.reason, refused.value) == (lb.STATE_NEEDS_CONSENT, "organization_not_for_skills",
                                                               None)
    assert _use(box, "research", consumer="bundle:crm-tools").ok  # a tools bundle is never narrowed here
    _narrow(redis, not_offered=True)
    assert _state(box).reason == "organization_not_offered"
    assert _use(box, "research", consumer="bundle:crm-tools").ok


def test_a_narrowing_that_cannot_be_read_refuses_the_use_rather_than_widen_it(box: _Box, redis: MemoryRedis) -> None:
    from motet.core.security.lockbox_services import services_key

    chat = "conversation:c1"
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    _project_setting(redis, "on")
    box.lockbox.set_use("github", "acme", "default", "ada", chat)
    redis.hset(services_key("acme"), "github", "{not json")
    with pytest.raises(ValueError):
        _use(box, consumer=chat)
    assert _audit_rows(redis) == []
    box.lockbox.set_use("github", "acme", "default", "ada", MCP_GITHUB)
    assert _use(box).ok  # a server's use never reads the narrowing


def test_before_the_organizations_services_are_projected_a_use_they_govern_waits(
        box: _Box, redis: MemoryRedis, skills: Dict[str, Any]) -> None:
    """After a flush and before the next catalog reconcile the switches are unknown: the agent's own code, a schedule
    and a skills bundle are refused with a reason to retry, no value is read, and servers and tools bundles go on."""
    from structlog.testing import capture_logs

    chat = "conversation:c1"
    box.lockbox._registry = object()
    _run(box.lockbox.save_token("github", "acme", "ada", TOKEN))
    _project_setting(redis, "on", project="research")
    for consumer in (chat, SKILLS, MCP_GITHUB, "bundle:crm-tools"):
        box.lockbox.set_use("github", "acme", "research", "ada", consumer)
    assert _use(box, "research", consumer=chat).ok

    redis.delete("acme:tenant:catalog_rev")  # Valkey lost the projection
    with capture_logs() as logs:
        for consumer in (chat, SKILLS):
            used = _use(box, "research", consumer=consumer)
            assert (used.state, used.reason, used.value) == (
                lb.STATE_NEEDS_CONSENT, "organization_services_unknown", None)
        state = _run(box.lockbox.state("github", "acme", "research", "ada", "schedule:s1"))
        assert state.reason == "organization_services_unknown"
    assert any(e["event"] == "lockbox_use_narrowing_unknown" and e["log_level"] == "warning" for e in logs)
    assert [row["side"] for row in _audit_rows(redis)] == [chat]  # only the read before the flush
    assert _use(box, "research", consumer=MCP_GITHUB).ok
    assert _use(box, "research", consumer="bundle:crm-tools").ok
    # The reconcile projects the catalog again: the use goes on as the person allowed it.
    redis.set("acme:tenant:catalog_rev", "2")
    assert _use(box, "research", consumer=chat).ok
