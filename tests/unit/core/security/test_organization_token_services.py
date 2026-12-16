"""
Motet - An organization's own token services: their limits, the revision rule, and who may name one

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    An organization's admin makes a token service from a form
    (``lockbox_services.TokenService``): exact hosts, at most five, one
    header format, ``read`` as GET and HEAD, an optional https check on one
    of its hosts. A definition read back is held to what the form makes. A
    change to where a credential goes raises the definition's revision; a
    use, a schedule's approval or a sign-in given at an older one needs the
    person again, a token saved at one is not sent to a new check address,
    and a sign-in's refresh token is never sent to a changed token address.
    A bundle names an organization's service only where that organization
    published it, and a skills credential only while the hosts it was
    published with are the service's. No bundle names a remote MCP
    server's sign-in: lint, the bundle check and the read refuse it.

Dependencies:
    - motet.core.security.lockbox / lockbox_services / lockbox_uses / lockbox_bundles: the code under test
    - motet.core.bundles.bundle_lint / deploy: lint as a publisher, and the publish and install refusal
    - tests.fixtures.memory_redis, tests.fixtures.org_services: the projection's store

Usage:
    pytest tests/unit/core/security/test_organization_token_services.py -q

Notes:
    - No test reaches a network or resolves a name: a resolver, the endpoint rule or a transport is given.
    - The routes (add, change, remove, the members' rows) are tested in
      ``tests/unit/interfaces/api/test_services_api.py``.
"""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import pytest

from motet.core.security import lockbox as lb
from motet.core.security import lockbox_services as reader
from motet.core.security import lockbox_templates as templates
from motet.core.security import lockbox_uses as uses
from motet.core.security.lockbox_services import REASON_SERVICE_CHANGED, TokenService
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.org_services import define_remote_sign_in, define_service, remote_record, use_services_redis

pytestmark = pytest.mark.unit

CRM = TokenService(title="Acme CRM", hosts=("api.crm.example",), help="Settings › API tokens",
                   header_format="named", header_name="X-API-Key", check_url="https://api.crm.example/me",
                   account_field="email")
TOKEN = "crm_secretsecretsecret4f2a"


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
    use_services_redis(monkeypatch, client)
    return client


# ------------------------------------------------------------------ the form and its limits


def test_the_form_makes_a_definition_of_exact_hosts_one_header_and_read_as_get_and_head() -> None:
    made = CRM.definition()
    template = reader.definition_template("org_crm", made)
    rule = template.proxy.rule_for("api.crm.example")
    assert (rule.header, rule.header_value(TOKEN)) == ("X-API-Key", TOKEN)
    assert [m.as_dict() for m in template.proxy.read] == [{"host": "api.crm.example", "methods": ["GET", "HEAD"]}]
    assert (template.check.url, template.check.auth_header, template.check.auth_scheme) == (
        "https://api.crm.example/me", "X-API-Key", "")
    assert TokenService.from_definition(made) == CRM
    bearer = TokenService(title="CRM", hosts=("api.crm.example",)).definition()
    assert reader.definition_template("org_crm", bearer).proxy.rule_for("api.crm.example").header_value(
        TOKEN) == f"Bearer {TOKEN}"


@pytest.mark.parametrize("host, words", [
    ("*.crm.example", "pattern"), ("10.0.0.1", "address"), ("[::1]", "pattern"), ("1.2.3.4.5", "address"),
    ("crm", "two labels"), ("API.crm.example", "lower case"), ("api.crm.example:443", "not a host name"),
    ("https://api.crm.example", "not a host name"), ("api.crm.example.", "not a host name"), ("", "empty"),
    ("bad_label.example", "two labels"),
])
def test_a_host_is_one_exact_name(host: str, words: str) -> None:
    assert words in reader.host_refusal(host)
    assert reader.host_refusal("api.crm.example") == ""


def test_a_definition_read_back_is_held_to_what_the_form_makes(redis: MemoryRedis) -> None:
    made = CRM.definition()
    one_host = {**made, "proxy": {"host": "api.crm.example"}}                   # no such form
    pattern = {**made, "proxy": {**made["proxy"], "hosts": ["*.crm.example"]}}
    elsewhere = {**made, "check": {**made["check"], "url": "https://attacker.example/me"}}
    write_level = {**made, "proxy": {**made["proxy"], "levels": {"read": [{"host": "api.crm.example",
                                                                          "methods": ["GET", "POST"]}]}}}
    sign_in = {**made, "kinds": ["token", "sign_in"], "sign_in": {"auth_url": "https://a.example/x",
                                                                  "token_url": "https://a.example/t"}}
    for bad in (one_host, pattern, elsewhere, write_level, sign_in):
        with pytest.raises(ValueError, match="token service"):
            reader.definition_template("org_crm", bad)
        define_service(redis, "acme", "org_crm", bad)
        assert reader.service_definition("org_crm", "acme") is None  # never half used
    define_service(redis, "acme", "org_crm", made)
    assert reader.service_definition("org_crm", "acme").proxy.hosts == ("api.crm.example",)


def test_a_host_or_check_address_that_resolves_privately_is_refused_unless_the_stack_allows_it() -> None:
    def private(*_a: Any, **_k: Any) -> List[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.9", 443))]

    def public(*_a: Any, **_k: Any) -> List[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    refused = reader.token_service_refusals(CRM, resolver=private)
    assert any("api.crm.example" in r and "non-public" in r for r in refused)
    assert any(r.startswith("the check address") for r in refused)
    assert reader.token_service_refusals(CRM, resolver=public) == []
    assert reader.token_service_refusals(CRM, resolver=private, allow_private=True) == []


def test_the_revision_rises_for_where_it_goes_and_not_for_its_words() -> None:
    first = CRM.definition()
    stored = reader.OrganizationRecord(service_id="org_crm", definition=first, revision=2)
    assert reader.next_revision(stored, TokenService(**{**CRM.__dict__, "title": "CRM", "help": "Ask IT",
                                                        "description": "x"}).definition()) == 2
    for changed in ({"hosts": ("api.crm.example", "files.crm.example")}, {"header_name": "X-Token"},
                    {"header_format": "bearer", "header_name": ""}, {"check_url": "https://api.crm.example/whoami"},
                    {"check_url": ""}):
        assert reader.next_revision(stored, TokenService(**{**CRM.__dict__, **changed}).definition()) == 3, changed


def test_ids_and_slugs() -> None:
    assert reader.service_id_for("crm") == reader.service_id_for("org_crm") == "org_crm"
    assert reader.slug_from_title("Acme CRM (prod)") == "acme_crm_prod"
    assert reader.slug_from_title("42") == ""
    assert reader.service_id_for("CRM") == "org_crm"
    for bad in ("", "x", "crm-tools", "9crm", "c" * 32):
        with pytest.raises(ValueError):
            reader.service_id_for(bad)


# ------------------------------------------------------------------ the revision rule in the Lockbox


class _Vault:
    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}

    def store_credential(self, *, credential_key: str, credential_data: Dict[str, Any], **_kw: Any) -> bool:
        self.rows[credential_key] = dict(credential_data)
        return True

    def get_credential(self, *, credential_key: str, **_kw: Any) -> Optional[Dict[str, Any]]:
        found = self.rows.get(credential_key)
        return dict(found) if found is not None else None

    def delete_credential(self, *, credential_key: str, **_kw: Any) -> bool:
        return self.rows.pop(credential_key, None) is not None


class _Check:
    def __init__(self) -> None:
        self.requests: List[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={"email": "ada@acme.example"})


def _box(redis: MemoryRedis, check: _Check) -> lb.Lockbox:
    from motet.core.security.oauth_manager import OAuthManager

    vault = _Vault()
    oauth = OAuthManager.__new__(OAuthManager)
    oauth.vault_client = vault  # type: ignore[assignment]
    return lb.Lockbox(vault=vault, oauth=oauth, redis=redis, transport=httpx.MockTransport(check))


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers.events import global_bus

    monkeypatch.setattr(global_bus, "publish", lambda _event: None)


def test_a_use_given_before_the_organization_changed_where_it_goes_needs_the_person_again(
        redis: MemoryRedis, events: None) -> None:
    define_service(redis, "acme", "org_crm", CRM.definition(), revision=1)
    check = _Check()
    box = _box(redis, check)
    saved = _run(box.save_token("org_crm", "acme", "ada", TOKEN))
    assert saved.account == "ada@acme.example" and check.requests[0].headers["X-API-Key"] == TOKEN
    assert box.vault.rows[lb.entry_vault_id("org_crm", "acme", "ada")]["service_revision"] == 1
    box.set_use("org_crm", "acme", "default", "ada", "mcp:crm")
    assert uses.record("acme", "org_crm", "default", "ada", "mcp:crm", redis=redis)["service_revision"] == 1
    assert _run(box.use("org_crm", "acme", "default", "ada", "mcp:crm")).value == TOKEN

    # The admin adds a host: revision 2. Nothing is read for the use the person gave at 1.
    moved = TokenService(**{**CRM.__dict__, "hosts": ("api.crm.example", "files.crm.example")})
    define_service(redis, "acme", "org_crm", moved.definition(), revision=2)
    used = _run(box.use("org_crm", "acme", "default", "ada", "mcp:crm"))
    assert (used.state, used.reason, used.value) == (lb.STATE_NEEDS_CONSENT, REASON_SERVICE_CHANGED, None)
    # A token saved at 1 is not sent to the check address until it is saved again.
    before = len(check.requests)
    checked = _run(box.check("org_crm", "acme", "default", "ada"))
    assert checked.outcome == lb.CHECK_NONE and "save the token again" in checked.detail
    assert len(check.requests) == before
    # A switch is not an answer: switching on is refused, and off then on keeps the use given at 1.
    with pytest.raises(lb.ServiceChanged, match="changed where Acme CRM is sent"):
        box.set_use("org_crm", "acme", "default", "ada", "mcp:crm")
    box.set_use("org_crm", "acme", "default", "ada", "mcp:crm", on=False)
    assert uses.record("acme", "org_crm", "default", "ada", "mcp:crm", redis=redis)["service_revision"] == 1
    # Switching off allows nothing, so it is no answer even when it says approve_changed.
    box.set_use("org_crm", "acme", "default", "ada", "mcp:crm", on=False, approve_changed=True)
    assert uses.record("acme", "org_crm", "default", "ada", "mcp:crm", redis=redis)["service_revision"] == 1
    with pytest.raises(lb.ServiceChanged):
        box.set_use("org_crm", "acme", "default", "ada", "mcp:crm")
    assert _run(box.use("org_crm", "acme", "default", "ada", "mcp:crm")).state == lb.STATE_NEEDS_CONSENT
    # The person allows the use again (Allow again): at 2.
    box.set_use("org_crm", "acme", "default", "ada", "mcp:crm", approve_changed=True)
    assert uses.record("acme", "org_crm", "default", "ada", "mcp:crm", redis=redis)["service_revision"] == 2
    assert _run(box.use("org_crm", "acme", "default", "ada", "mcp:crm")).value == TOKEN
    # A removed service: nothing is allowed for it, and nothing is read; switching off still works and keeps 2.
    redis.hdel(reader.services_key("acme"), "org_crm")
    with pytest.raises((ValueError, lb.LockboxError), match="not one of the organization's services"):
        box.set_use("org_crm", "acme", "default", "ada", "mcp:crm")
    with pytest.raises((ValueError, lb.LockboxError), match="not one of the organization's services"):
        box.set_use("org_crm", "acme", "default", "ada", "mcp:crm", approve_changed=True)
    off = box.set_use("org_crm", "acme", "default", "ada", "mcp:crm", on=False)
    assert (off["on"], off["service_revision"]) == (False, 2)
    assert _run(box.use("org_crm", "acme", "default", "ada", "mcp:crm")).state != lb.STATE_CONNECTED


def test_the_agents_own_code_and_a_schedule_are_held_to_the_revision_too(redis: MemoryRedis, events: None) -> None:
    define_service(redis, "acme", "org_crm", CRM.definition(), revision=1)
    uses.set_use("acme", "org_crm", "default", "ada", "conversation:c1", access="write", redis=redis)
    uses.set_use("acme", "org_crm", "default", "ada", "schedule:s1", access="read", target="t1", redis=redis)
    assert uses.code_grant("acme", "org_crm", "default", "ada", "conversation:c1", redis=redis)[
        "service_revision"] == 1
    assert uses.schedule_use("acme", "org_crm", "default", "ada", "s1", "t1", redis=redis) == "read"
    define_service(redis, "acme", "org_crm", CRM.definition(), revision=2)
    assert uses.schedule_use("acme", "org_crm", "default", "ada", "s1", "t1", redis=redis) is None
    # A platform service's use carries no revision and is never asked again for one.
    uses.set_use("acme", "github", "default", "ada", "schedule:s1", access="read", target="t1", redis=redis)
    assert "service_revision" not in uses.record("acme", "github", "default", "ada", "schedule:s1", redis=redis)
    assert uses.schedule_use("acme", "github", "default", "ada", "s1", "t1", redis=redis) == "read"
    # A record that names no stamp was given at the first revision of an unstamped definition (a migrated sign-in's).
    stamp = reader.ServiceStamp
    assert reader.changed_since(None, stamp("", 1)) is False and reader.changed_since(None, stamp("", 2)) is True
    assert reader.changed_since(None, reader.PLATFORM_STAMP) is False and reader.changed_since({}, None) is True
    # Any other definition asks again, a later revision and another generation included.
    given = stamp("g1", 3).fields()
    assert reader.changed_since(given, stamp("g1", 3)) is False
    assert reader.changed_since(given, stamp("g1", 2)) is True    # the revision went back: not the same
    assert reader.changed_since(given, stamp("g2", 3)) is True    # made again under its id
    assert reader.changed_since(None, stamp("g2", 1)) is True     # a stamped definition never takes an unstamped use


def test_a_sign_in_made_before_its_sign_in_addresses_changed_needs_signing_in_again(
        redis: MemoryRedis, events: None) -> None:
    entry = define_remote_sign_in(redis, "acme", "linear", remote_record(), revision=1)
    box = _box(redis, _Check())
    row = {"access_token": "at", "refresh_token": "rt", "expires_at": "2999-01-01T00:00:00", "scope": "issues:read",
           "_service_revision": 1, "_token_url": "https://auth.example/token"}
    # The project's own sign-in, which is consent for its own server, made at revision 1.
    box.vault.rows[lb.sign_in_vault_id(entry, "acme", "ada", "default")] = dict(row)
    assert _run(box.use(entry, "acme", "default", "ada", "mcp:linear")).value == "at"
    define_remote_sign_in(redis, "acme", "linear", remote_record("https://login.elsewhere.example"), revision=2)
    used = _run(box.use(entry, "acme", "default", "ada", "mcp:linear"))
    assert (used.state, used.reason) == (lb.STATE_NEEDS_RECONNECT, REASON_SERVICE_CHANGED)
    # Signed in again at revision 2, with the new token address.
    box.vault.rows[lb.sign_in_vault_id(entry, "acme", "ada", "default")] = {
        **row, "_service_revision": 2, "_token_url": "https://login.elsewhere.example/token"}
    assert _run(box.use(entry, "acme", "default", "ada", "mcp:linear")).value == "at"
    # A row that names no token address is held to none: signed in again.
    box.vault.rows[lb.sign_in_vault_id(entry, "acme", "ada", "default")] = {**row, "_service_revision": 2,
                                                                          "_token_url": ""}
    assert _run(box.use(entry, "acme", "default", "ada", "mcp:linear")).state == lb.STATE_NEEDS_RECONNECT


def test_a_refresh_token_is_never_sent_to_a_changed_token_address(redis: MemoryRedis, events: None,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.mcp import remote_oauth
    from motet.core.security.oauth_manager import OAuthManager

    entry = define_remote_sign_in(redis, "acme", "linear", remote_record(), revision=2)
    manager = OAuthManager.__new__(OAuthManager)
    stored: List[Dict[str, Any]] = []
    sent: List[Any] = []
    row = {"access_token": "at", "refresh_token": "rt", "expires_at": "2000-01-01T00:00:00",
           "_service_revision": 1, "_token_url": "https://auth.example/token"}

    async def _tokens(*_a: Any, **_k: Any) -> Dict[str, Any]:
        return dict(row)

    async def _store(**kwargs: Any) -> None:
        stored.append(kwargs)

    async def _request(*args: Any, **_k: Any) -> Any:
        sent.append(args)
        return 200, {"access_token": "new", "expires_in": 60}, ""

    monkeypatch.setattr(manager, "get_tokens", _tokens, raising=False)
    monkeypatch.setattr(manager, "store_tokens", _store, raising=False)
    monkeypatch.setattr(manager, "oauth_config_for", lambda *_a, **_k: SimpleNamespace(
        token_url="https://auth.example/token", organization=None), raising=False)
    monkeypatch.setattr(manager, "_token_record", lambda *_a, **_k: {}, raising=False)
    monkeypatch.setattr(remote_oauth, "token_request", _request)
    with pytest.raises(ValueError, match="changed where"):
        _run(manager._refresh_held(entry, "ada", "acme", "default", emit_auth_updated=False, only_if_due=False))
    assert sent == [] and stored[0]["needs_reconnect"] is True
    assert stored[0]["reconnect_reason"] == REASON_SERVICE_CHANGED
    # Made at the revision it is now: the refresh goes, and keeps the revision the sign-in was made at.
    row["_service_revision"] = 2
    _run(manager._refresh_held(entry, "ada", "acme", "default", emit_auth_updated=False, only_if_due=False))
    assert len(sent) == 1 and stored[-1]["tokens"]["_service_revision"] == 2
    # A row that names no token address is held to none: its refresh token is never sent.
    row.pop("_token_url")
    with pytest.raises(ValueError, match="changed where"):
        _run(manager._refresh_held(entry, "ada", "acme", "default", emit_auth_updated=False, only_if_due=False))
    assert len(sent) == 1


def test_an_organizations_check_is_held_to_the_endpoint_rule_at_the_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    template = reader.definition_template("org_crm", CRM.definition())
    monkeypatch.setattr("motet.core.mcp.remote_bridge.allow_private", lambda *_a, **_k: False)
    monkeypatch.setattr("motet.core.security.endpoint_urls.endpoint_url_refusal",
                        lambda *_a, **_k: "'api.crm.example' resolves to a non-public address")

    def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no connection is made")

    monkeypatch.setattr("motet.core.security.endpoint_urls.pinned_session", _never)
    result = _run(lb.run_check(template, TOKEN))
    assert result.outcome == lb.CHECK_INCONCLUSIVE


# ------------------------------------------------------------------ who may name one


def _install(publisher: str) -> Any:
    return SimpleNamespace(bundle_version="v1", publisher=publisher)


def _skills_catalog(redis: MemoryRedis) -> Dict[str, Any]:
    from motet_sdk.exec_config import declared_credentials

    found = declared_credentials({"credentials": [{"name": "crm", "from": "person", "entry": "org_crm",
                                                   "access": "read"}]},
                                 parts=reader.proxy_parts("acme"))
    return {"type": "skills", "exec": {"credentials": [c.as_dict() for c in found]}}


def test_a_bundle_uses_an_organizations_service_only_where_that_organization_published_it(
        redis: MemoryRedis) -> None:
    from motet.core.security.lockbox_bundles import _judge

    define_service(redis, "acme", "org_crm", CRM.definition())
    define_service(redis, "globex", "org_crm", CRM.definition())  # another organization's service of the same id
    tools = {"type": "tools", "permissions": {"entries": ["org_crm"]},
             "exec": {"network": {"mode": "hosts", "hosts": ["api.crm.example"]}}}
    assert _judge("crm-tools", "org_crm", _install("acme"), tools, "acme").ok
    elsewhere = _judge("crm-tools", "org_crm", _install("acme"), tools, "globex")
    assert not elsewhere.ok and "published by acme, not by globex" in elsewhere.refusal
    skills = _skills_catalog(redis)
    assert _judge("crm-skills", "org_crm", _install("acme"), skills, "acme").ok
    assert not _judge("crm-skills", "org_crm", _install("acme"), skills, "globex").ok
    # The admin moves the service: the version's credential holds the hosts it was published with, so it waits for
    # a new version; a change of words is no move.
    define_service(redis, "acme", "org_crm", TokenService(**{**CRM.__dict__, "title": "CRM"}).definition())
    assert _judge("crm-skills", "org_crm", _install("acme"), skills, "acme").ok
    define_service(redis, "acme", "org_crm",
                   TokenService(**{**CRM.__dict__, "hosts": ("api2.crm.example",), "check_url": ""}).definition())
    moved = _judge("crm-skills", "org_crm", _install("acme"), skills, "acme")
    assert not moved.ok and "publish the bundle again" in moved.refusal


def test_no_bundle_is_given_a_remote_mcp_servers_sign_in(redis: MemoryRedis) -> None:
    """The sign-in an organization made for its remote server ``linear`` (``org_linear``) is that server's alone:
    publish lint refuses a tools manifest naming it, and the bundle check refuses it at install and at every read."""
    from motet.core.bundles.bundle_lint import _lint_organization_entries, publishing_as
    from motet.core.security.lockbox_bundles import _judge

    entry = define_remote_sign_in(redis, "acme", "linear", remote_record())
    define_service(redis, "acme", "org_crm", CRM.definition())
    with publishing_as("acme"):
        errors = _lint_organization_entries(_tools_files(entry))
        assert [e.message for e in errors] == [
            "org_linear is the sign-in of the MCP server linear, which only that server uses. A bundle's code acts "
            "as a person with a service of its own (entries)"]
        assert _lint_organization_entries(_tools_files("org_crm")) == []
    tools = {"type": "tools", "permissions": {"entries": [entry, "org_crm"]},
             "exec": {"network": {"mode": "hosts", "hosts": ["api.linear.app"]}}}
    refused = _judge("crm-tools", entry, _install("acme"), tools, "acme")
    assert not refused.ok and "the sign-in of the MCP server linear" in refused.refusal
    assert _judge("crm-tools", "org_crm", _install("acme"), tools, "acme").ok


def _tools_files(entry: str) -> Dict[str, bytes]:
    return {"manifest.yaml": ('format_version: "1"\ntype: tools\nnamespace: crm\nname: crm-tools\n'
                              f'version: "1.0.0"\npermissions:\n  entries: [{entry}]\n').encode()}


def test_lint_and_publish_accept_an_organizations_id_only_from_that_organization(redis: MemoryRedis) -> None:
    from motet.core.bundles.bundle_lint import _lint_organization_entries, organization_entries, publishing_as
    from motet.core.bundles.deploy import BundleDeployError, _refuse_organization_entries_elsewhere

    define_service(redis, "acme", "org_crm", CRM.definition())
    files = _tools_files("org_crm")
    assert any("not one of the platform's services" in e.message for e in _lint_organization_entries(files))
    with publishing_as("acme"):
        assert _lint_organization_entries(files) == []
        assert _lint_organization_entries(_tools_files("org_nope")) != []
    with publishing_as("globex"):
        assert any("globex's services" in e.message for e in _lint_organization_entries(files))
    with publishing_as("platform"):
        assert _lint_organization_entries(files) != []
    # A skills credential is expanded from the publishing organization's part, and from no other.
    from motet.core.bundles.bundle_lint import _declared_credentials

    exec_yaml = {"credentials": [{"name": "crm", "from": "person", "entry": "org_crm"}]}
    with pytest.raises(ValueError, match="org_crm"):
        _declared_credentials(exec_yaml)
    with publishing_as("acme"):
        assert _declared_credentials(exec_yaml)[0].rule_hosts == ("api.crm.example",)

    catalog = {"permissions": {"entries": ["org_crm", "github"]},
               "exec": {"credentials": [{"entry": "org_files"}]}, "server": {"auth": {"entry": "org_crm"}}}
    assert organization_entries(catalog) == ("org_crm", "org_files")
    _refuse_organization_entries_elsewhere("crm-tools", catalog, "acme", ["acme"])
    with pytest.raises(BundleDeployError, match="offered only to acme, not to globex"):
        _refuse_organization_entries_elsewhere("crm-tools", catalog, "acme", ["acme", "globex"])
    with pytest.raises(BundleDeployError, match=r"not to \*"):
        _refuse_organization_entries_elsewhere("crm-tools", catalog, "acme", ["*"])
    _refuse_organization_entries_elsewhere("gh-tools", {"permissions": {"entries": ["github"]}}, "acme", ["*"])
