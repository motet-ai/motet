"""
Motet - An organization's own sign-in: its form, its client, and a sign-in bound to the definition it started at

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    An organization's admin defines a sign-in with the organization's own
    OAuth client (``lockbox_services.SignInService``): exact https
    addresses, the scopes a sign-in may ask for, parameters from a short
    list, the client id in the definition and its secret in the
    organization's lockbox. Every sign-in to it carries PKCE (S256) and is
    exchanged and refreshed with the organization's client. A callback is
    refused when the definition, token address or client changed since the
    sign-in started (every kind of sign-in), a refresh token is never sent
    to a changed token address, nothing of a sign-in made at another
    definition is revoked or checked at the new addresses, and the client
    secret is read by nothing but the OAuth manager.

Dependencies:
    - motet.core.security.lockbox_services / oauth_manager / lockbox_org: the code under test
    - tests.fixtures.memory_redis, tests.fixtures.org_services: the projection's store

Usage:
    pytest tests/unit/core/security/test_organization_sign_ins.py -q

Notes:
    - No test reaches a network or resolves a name: the token, revocation and check requests are fakes, and the
      endpoint rule is given a resolver.
    - The routes (add, change, remove, the members' rows) are tested in
      ``tests/unit/interfaces/api/test_services_api.py``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import socket
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

import pytest

from motet.core.mcp import remote_oauth
from motet.core.security import lockbox_org as org
from motet.core.security import lockbox_services as reader
from motet.core.security import lockbox_templates as templates
from motet.core.security.lockbox_services import OrganizationRecord, SignInService, services_key
from motet.core.security.oauth_manager import (
    SIGN_IN_TOKEN_URL_FIELD, OAuthManager, SignInChanged, SignInNotConfirmed, SignInWrongPerson,
    _make_oauth_tokens_key, new_binder,
)
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.org_services import use_services_redis

pytestmark = pytest.mark.unit

BASE = "https://motet.example"
SECRET = "crm-client-secret-fake-0001"
CRM = SignInService(
    title="Acme CRM", hosts=("api.crm.example",), auth_url="https://login.crm.example/oauth/authorize",
    token_url="https://login.crm.example/oauth/token", revoke_url="https://login.crm.example/oauth/revoke",
    client_id="motet-acme", scopes=("contacts.read", "contacts.write"),
    params=(("access_type", "offline"), ("prompt", "consent")))
#: What the client secret is kept for: the client and the token address.
FOR_CRM = {"client_id": CRM.client_id, "token_url": CRM.token_url}


@pytest.fixture(autouse=True)
def _shipped_templates() -> Any:
    templates.reload_templates(Path(__file__).resolve().parents[4] / "config" / "lockbox_templates.yaml")
    yield
    templates.reload_templates()


def _define(redis: Any, service: SignInService = CRM, *, revision: int = 1, generation: str = "g1",
            service_id: str = "org_crm") -> str:
    """Project the organization's own sign-in as the API stores it (a generation and a revision)."""
    record = OrganizationRecord(service_id=service_id, definition=service.definition(), revision=revision,
                                generation=generation)
    redis.hset(services_key("acme"), service_id, record.to_json())
    return service_id


# ------------------------------------------------------------------ the form and its limits


def test_the_form_makes_a_sign_in_definition_that_is_held_to_it_when_read_back() -> None:
    made = CRM.definition()
    template = reader.definition_template("org_crm", made)
    assert template.kinds == ["sign_in"]
    sign_in = template.sign_in
    assert (sign_in.auth_url, sign_in.token_url, sign_in.revoke_url) == (CRM.auth_url, CRM.token_url, CRM.revoke_url)
    assert (sign_in.client_id, sign_in.client_auth, sign_in.scopes) == (
        "motet-acme", "client_secret_post", ["contacts.read", "contacts.write"])
    assert sign_in.params == {"access_type": "offline", "prompt": "consent"}
    assert template.proxy.hosts == ("api.crm.example",)
    assert [m.as_dict() for m in template.proxy.read] == [{"host": "api.crm.example", "methods": ["GET", "HEAD"]}]
    assert SignInService.from_definition(made) == CRM
    assert set(made["sign_in"]) == {"provider", "auth_url", "token_url", "revoke_url", "scopes", "params",
                                    "client_id", "client_auth"}  # the client's secret is never in the definition
    # Read back, anything the form does not make is never used.
    tampered = [
        {**made, "sign_in": {**made["sign_in"], "params": {"redirect_uri": "https://attacker.example/cb"}}},
        {**made, "sign_in": {**made["sign_in"], "token_url": "https://10.0.0.1/token"}},
        {**made, "sign_in": {**made["sign_in"], "auth_url": "http://login.crm.example/oauth/authorize"}},
        {**made, "sign_in": {**made["sign_in"], "client_auth": "none"}},
        {**made, "sign_in": {**made["sign_in"], "app": {"reach": "x", "install_url": "https://a.example/i",
                                                        "installations_url": "https://a.example/l"}}},
        {**made, "proxy": {**made["proxy"], "hosts": ["*.crm.example"]}},
        {**made, "kinds": ["sign_in", "token"]},
    ]
    for bad in tampered:
        with pytest.raises(ValueError, match="sign-in within its limits|token service"):
            reader.definition_template("org_crm", bad)


@pytest.mark.parametrize("changes, words", [
    ({"auth_url": "http://login.crm.example/a"}, "authorization address is an https address"),
    ({"auth_url": "https://203.0.113.9/a"}, "is an address"),
    ({"auth_url": "https://[2001:db8::1]/a"}, "not a host name"),
    ({"auth_url": "https://login.crm.example/a?client_id=x"}, "no port, user, query"),
    ({"token_url": "https://login.crm.example:8443/t"}, "no port, user, query"),
    ({"token_url": "https://user@login.crm.example/t"}, "no port, user, query"),
    ({"token_url": "https://*.crm.example/t"}, "token address"),
    ({"revoke_url": "ftp://login.crm.example/r"}, "revocation address"),
    ({"scopes": ("a b",)}, "is not a scope"),
    ({"scopes": ("a", "a")}, "named twice"),
    ({"params": (("redirect_uri", "https://attacker.example"),)}, "not a parameter a sign-in may send"),
    ({"params": (("state", "x"),)}, "not a parameter"),
    ({"params": (("access_type", "forever"),)}, "not a value access_type takes"),
    ({"params": (("prompt", "consent consent"),)}, "not a value prompt takes"),
    ({"client_id": "has space"}, "client id"),
    ({"client_id": ""}, "client id"),
    ({"client_auth": "none"}, "client authenticates"),
    ({"hosts": ()}, "at least one host"),
    ({"hosts": tuple(f"h{i}.crm.example" for i in range(6))}, "at most 5"),
    ({"header_format": "named", "header_name": "Cookie"}, "Cookie"),
    ({"check_url": "https://elsewhere.example/me"}, "one of the service's hosts or the sign-in's own host"),
])
def test_a_sign_in_is_held_to_its_limits(changes: Dict[str, Any], words: str) -> None:
    found = replace(CRM, **changes).refusals()
    assert any(words in why for why in found), found


def test_a_check_goes_on_the_services_hosts_as_the_proxy_sends_it_or_at_the_providers_own_host_as_a_bearer() -> None:
    named = replace(CRM, header_format="named", header_name="X-Token", check_url="https://api.crm.example/me")
    assert named.refusals() == []
    check = named.definition()["check"]
    assert (check["auth_header"], check["auth_scheme"]) == ("X-Token", "")
    userinfo = replace(named, check_url="https://login.crm.example/oauth/userinfo", account_field="email")
    assert userinfo.refusals() == []
    check = userinfo.definition()["check"]
    assert (check["auth_header"], check["auth_scheme"], check["account_field"]) == ("Authorization", "Bearer", "email")


def test_every_host_and_address_that_resolves_privately_is_refused_unless_the_stack_allows_it() -> None:
    def private(host: str, *_a: Any, **_k: Any) -> Any:
        address = "10.0.0.7" if host == "login.crm.example" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]

    found = reader.sign_in_service_refusals(CRM, resolver=private)
    assert any(why.startswith("the authorization address") for why in found)
    assert any(why.startswith("the token address") for why in found)
    assert any(why.startswith("the revocation address") for why in found)
    assert not any(why.startswith("api.crm.example") for why in found)
    assert reader.sign_in_service_refusals(CRM, resolver=private, allow_private=True) == []


@pytest.mark.parametrize("changes", [
    {"auth_url": "https://login2.crm.example/a"}, {"token_url": "https://login.crm.example/t2"},
    {"revoke_url": ""}, {"scopes": ("contacts.read",)}, {"params": ()}, {"client_id": "another-client"},
    {"hosts": ("api.crm.example", "files.crm.example")},
])
def test_a_change_to_any_address_the_scopes_the_parameters_the_client_or_the_hosts_raises_the_revision(
        changes: Dict[str, Any]) -> None:
    existing = OrganizationRecord(service_id="org_crm", definition=CRM.definition(), revision=3, generation="g1")
    assert reader.next_revision(existing, replace(CRM, **changes).definition()) == 4


def test_its_words_and_how_its_client_authenticates_raise_nothing() -> None:
    existing = OrganizationRecord(service_id="org_crm", definition=CRM.definition(), revision=3, generation="g1")
    for changes in ({"title": "CRM"}, {"description": "Records"}, {"help": "Sign in with work"},
                    {"client_auth": "client_secret_basic"}):
        assert reader.next_revision(existing, replace(CRM, **changes).definition()) == 3


def test_a_platform_template_never_names_a_client(tmp_path: Path) -> None:
    path = tmp_path / "templates.yaml"
    path.write_text("templates:\n  crm:\n    title: CRM\n    kinds: [sign_in]\n    sign_in:\n"
                    "      auth_url: https://a.example/a\n      token_url: https://a.example/t\n"
                    "      client_id: leaked\n", encoding="utf-8")
    with pytest.raises(ValueError, match="names a client"):
        templates.load_templates(path)


# ------------------------------------------------------------------ the client secret, in the organization's lockbox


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

    # The vault service's listing, by row id alone.
    def tenant_credential_ids(self, tenant_id: str, prefix: str = "") -> List[str]:
        return sorted(key for key in self.rows if key.startswith(prefix))


def test_the_client_secret_is_kept_beside_the_entries_and_is_none_of_them() -> None:
    vault = _Vault()
    box = org.OrganizationLockbox(vault=vault, vault_service=vault, redis=MemoryRedis())
    box.save_sign_in_client("org_crm", "acme", SECRET, by="u-admin", **FOR_CRM)
    key = org.sign_in_client_vault_id("org_crm", "acme")
    assert key == "lockbox:org:org_crm:acme:_client" and org.is_sign_in_client_credential(key)
    assert org.is_organization_entry_credential(key)  # every raw vault route refuses it as an organization row
    assert box.sign_in_client_secret("org_crm", "acme", **FOR_CRM) == SECRET and box.has_sign_in_client("org_crm", "acme")
    assert "value" not in vault.rows[key] and vault.rows[key]["made_by"] == "u-admin"
    # No listing, description or use of the organization's entries reaches it.
    assert box.places("acme") == [] and box.places("acme", "org_crm") == []
    assert box._row("org_crm", "acme", None) is None
    # Only an organization's own id, and a secret of a bounded size with no control characters.
    from motet.core.security.lockbox import LockboxError

    for entry, secret in (("github", SECRET), ("org_crm", ""), ("org_crm", "a\nb"), ("org_crm", "x" * 5000)):
        with pytest.raises(LockboxError):
            box.save_sign_in_client(entry, "acme", secret, by="u-admin", **FOR_CRM)
    # Kept for one client at one token address: asked for any other, it answers none, so nothing is sent.
    assert box.sign_in_client_secret("org_crm", "acme", client_id="other", token_url=CRM.token_url) is None
    assert box.sign_in_client_secret("org_crm", "acme", client_id=CRM.client_id,
                                     token_url="https://attacker.example/token") is None
    assert box.rebind_sign_in_client("org_crm", "acme", client_id="other", token_url=CRM.token_url, by="u-admin")
    assert box.sign_in_client_secret("org_crm", "acme", client_id="other", token_url=CRM.token_url) == SECRET
    assert box.sign_in_client_secret("org_crm", "acme", **FOR_CRM) is None
    assert box.remove_sign_in_client("org_crm", "acme") and box.sign_in_client_secret("org_crm", "acme", **FOR_CRM) is None


def test_no_seat_writes_or_reads_the_client_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.lockbox import LockboxError

    box = org.OrganizationLockbox(vault=_Vault())
    monkeypatch.setattr(org.OrganizationLockbox, "_on_seat", lambda self: True)
    with pytest.raises(LockboxError, match="never from a seat"):
        box.save_sign_in_client("org_crm", "acme", SECRET, by="u-admin", **FOR_CRM)
    with pytest.raises(LockboxError, match="never from a seat"):
        box.sign_in_client_secret("org_crm", "acme", **FOR_CRM)


# ------------------------------------------------------------------ signing in


class _AsyncRedis:
    def __init__(self) -> None:
        self.redis = MemoryRedis()

    async def setex(self, key: str, ttl: int, value: str) -> None:
        self.redis.set(key, value, ex=ttl)

    async def get(self, key: str) -> Any:
        return self.redis.get(key)

    async def delete(self, key: str) -> int:
        return self.redis.delete(key)

    async def set(self, key: str, value: str, nx: bool = False, ex: Optional[int] = None) -> Any:
        return self.redis.set(key, value, ex=ex, nx=nx)


class _Provider:
    """The organization's provider, as the pinned connect would reach it: every request is recorded."""

    def __init__(self) -> None:
        self.token_requests: List[Dict[str, Any]] = []
        self.revocations: List[Dict[str, Any]] = []
        self.answer: Dict[str, Any] = {"access_token": "crm-at-1", "refresh_token": "crm-rt-1", "expires_in": 3600,
                                       "scope": "contacts.read contacts.write", "token_type": "Bearer",
                                       "junk": "x" * 100}

    async def token_request(self, record: Dict[str, Any], data: Dict[str, str]) -> Any:
        self.token_requests.append({"record": json.loads(json.dumps(record)), "data": dict(data)})
        return 200, dict(self.answer), ""

    async def revoke_token(self, record: Dict[str, Any], token: str, hint: str) -> bool:
        self.revocations.append({"url": record.get("revocation_endpoint"), "token": token, "hint": hint})
        return True


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> _Provider:
    found = _Provider()
    monkeypatch.setattr(remote_oauth, "token_request", found.token_request)
    monkeypatch.setattr(remote_oauth, "revoke_token", found.revoke_token)
    return found


#: The binder the browser that starts these tests' sign-ins holds (the route sets it as a cookie).
BINDER, BINDER_HASH = new_binder()


def _in_one_browser(manager: OAuthManager) -> None:
    """Start every sign-in with the test's binder, and come back to it in the same browser, unless a test says
    otherwise."""
    initiate, complete = manager.initiate_oauth, manager.complete_oauth

    async def _initiate(*args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("binder_hash", BINDER_HASH)
        return await initiate(*args, **kwargs)

    async def _complete(*args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("binder", BINDER)
        if (args[0] if args else kwargs.get("server_id")) == "org_crm":
            # An organization's own sign-in comes back to its organization's address.
            kwargs.setdefault("callback_tenant", "acme")
        return await complete(*args, **kwargs)

    manager.initiate_oauth = _initiate  # type: ignore[method-assign]
    manager.complete_oauth = _complete  # type: ignore[method-assign]


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> OAuthManager:
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client",
                        lambda *_a, **_k: MemoryRedis())
    monkeypatch.setattr("motet.core.workers.events.global_bus.publish", lambda _event: None)
    found = OAuthManager.__new__(OAuthManager)
    found.vault_client = _Vault()  # type: ignore[assignment]
    found.redis_client = _AsyncRedis()  # type: ignore[assignment]
    found.lock_redis = found.redis_client.redis  # type: ignore[attr-defined]
    found.pending_states_ttl = 600
    found.pending_states_key_prefix = "motet:auth:oauth_pending_state:"
    _in_one_browser(found)
    found.services = use_services_redis(monkeypatch)  # type: ignore[attr-defined]
    box = org.OrganizationLockbox(vault=found.vault_client, vault_service=found.vault_client)
    monkeypatch.setattr(org, "get_organization_lockbox", lambda: box)
    box.save_sign_in_client("org_crm", "acme", SECRET, by="u-admin", **FOR_CRM)
    _define(found.services)  # type: ignore[attr-defined]
    return found


async def _start(manager: OAuthManager, principal: str = "ada") -> Dict[str, Any]:
    redirect = manager.redirect_uri_for("org_crm", "acme", BASE)
    auth_url, state = await manager.initiate_oauth("org_crm", redirect, principal_id=principal, tenant_id="acme",
                                                   project_id="default", every_project=False)
    saved = json.loads(manager.redis_client.redis.get(f"motet:auth:oauth_pending_state:{state}"))  # type: ignore
    return {"auth_url": auth_url, "state": state, "saved": saved, "redirect": redirect}


def _row(manager: OAuthManager, principal: str = "ada") -> Dict[str, Any]:
    return manager.vault_client.rows[_make_oauth_tokens_key("org_crm", "acme", "default", principal)]  # type: ignore


async def test_a_sign_in_asks_with_pkce_the_organizations_client_and_its_parameters(
        manager: OAuthManager, provider: _Provider) -> None:
    started = await _start(manager)
    assert started["redirect"] == f"{BASE}/api/v1/oauth/organizations/acme/org_crm/callback"
    url = urlsplit(started["auth_url"])
    asked = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert f"{url.scheme}://{url.netloc}{url.path}" == CRM.auth_url
    verifier = started["saved"]["code_verifier"]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    assert (asked["code_challenge"], asked["code_challenge_method"]) == (challenge, "S256")
    assert (asked["client_id"], asked["redirect_uri"], asked["response_type"]) == (
        "motet-acme", started["redirect"], "code")
    assert (asked["scope"], asked["access_type"], asked["prompt"]) == ("contacts.read contacts.write", "offline",
                                                                       "consent")
    assert "resource" not in asked and SECRET not in started["auth_url"]
    # The state keeps where it started: the definition's stamp, the token address and the client.
    saved = started["saved"]
    assert (saved["service_generation"], saved["service_revision"], saved["token_url"], saved["client_id"]) == (
        "g1", 1, CRM.token_url, "motet-acme")

    tokens, _state = await manager.complete_oauth("org_crm", "code-1", started["state"])
    exchange = provider.token_requests[0]
    assert exchange["data"] == {"grant_type": "authorization_code", "code": "code-1",
                                "redirect_uri": started["redirect"], "code_verifier": verifier}
    assert exchange["record"] == {"token_endpoint": CRM.token_url, "revocation_endpoint": CRM.revoke_url,
                                  "client": {"client_id": "motet-acme", "client_secret": SECRET,
                                             "token_endpoint_auth_method": "client_secret_post"}}
    row = _row(manager)
    assert row["access_token"] == "crm-at-1" and "junk" not in row  # only what a sign-in uses is kept
    assert (row["_service_generation"], row["_service_revision"], row[SIGN_IN_TOKEN_URL_FIELD]) == (
        "g1", 1, CRM.token_url)
    assert "client_secret" not in row and "client_id" not in row


async def test_the_provider_cannot_stand_in_for_the_sign_ins_own_parameters(
        manager: OAuthManager, monkeypatch: pytest.MonkeyPatch) -> None:
    """Even a definition that held them (it is refused when read) sends the sign-in's own redirect, state and PKCE."""
    config = manager.oauth_config_for("org_crm", "acme")
    config.extra_params = {"redirect_uri": "https://attacker.example/cb", "state": "x", "client_id": "other",
                           "code_challenge_method": "plain"}
    monkeypatch.setattr(manager, "oauth_config_for", lambda *_a, **_k: config)
    started = await _start(manager)
    asked = {k: v[0] for k, v in parse_qs(urlsplit(started["auth_url"]).query).items()}
    assert (asked["redirect_uri"], asked["client_id"], asked["code_challenge_method"]) == (
        started["redirect"], "motet-acme", "S256")
    assert asked["state"] == started["state"]


@pytest.mark.parametrize("change", ["token_url", "scopes", "remade", "client_id_unraised"])
async def test_a_callback_is_refused_when_the_organization_changed_the_service_meanwhile(
        manager: OAuthManager, provider: _Provider, change: str) -> None:
    started = await _start(manager)
    services = manager.services  # type: ignore[attr-defined]
    if change == "token_url":
        _define(services, replace(CRM, token_url="https://attacker.example/token"), revision=2)
    elif change == "scopes":
        _define(services, replace(CRM, scopes=("contacts.read", "admin")), revision=2)
    elif change == "remade":
        _define(services, CRM, revision=1, generation="g2")  # removed and made again under its id
    else:
        # A record changed outside the API so its revision did not move: the client is compared too.
        _define(services, replace(CRM, client_id="someone-else"), revision=1)
    with pytest.raises(SignInChanged, match="Your organization changed this service while you were signing in. "
                                            "Sign in again."):
        await manager.complete_oauth("org_crm", "code-1", started["state"])
    assert provider.token_requests == []  # the code went nowhere
    assert manager.vault_client.rows.get(_make_oauth_tokens_key("org_crm", "acme", "default", "ada")) is None  # type: ignore


async def test_a_callback_is_refused_for_a_template_whose_token_address_or_client_changed_meanwhile(
        manager: OAuthManager, provider: _Provider, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.lockbox_templates import TemplateSignIn

    sign_in = {"auth_url": "https://accounts.example/auth", "token_url": "https://oauth.example/token",
               "scopes": ["calendar"]}
    monkeypatch.setattr("motet.core.security.lockbox_services.sign_in",
                        lambda server_id, tenant_id=None: TemplateSignIn.model_construct(**sign_in))
    manager.vault_client.rows["oauth:client_credentials:google_workspace"] = {  # type: ignore[attr-defined]
        "client_id": "platform-client", "client_secret": "platform-secret-fake"}
    redirect = manager.redirect_uri_for("google_workspace", "acme", BASE)
    _url, state = await manager.initiate_oauth("google_workspace", redirect, principal_id="ada", tenant_id="acme",
                                               project_id="default", every_project=False)
    sign_in["token_url"] = "https://oauth-moved.example/token"
    with pytest.raises(SignInChanged, match="This service changed while you were signing in"):
        await manager.complete_oauth("google_workspace", "code-1", state)
    # The platform's client replaced between the two: refused too.
    sign_in["token_url"] = "https://oauth.example/token"
    _url, state = await manager.initiate_oauth("google_workspace", redirect, principal_id="ada", tenant_id="acme",
                                               project_id="default", every_project=False)
    manager.vault_client.rows["oauth:client_credentials:google_workspace"]["client_id"] = "new"  # type: ignore
    with pytest.raises(SignInChanged):
        await manager.complete_oauth("google_workspace", "code-1", state)
    assert provider.token_requests == []


async def test_a_state_that_kept_nothing_of_where_it_started_is_refused(manager: OAuthManager,
                                                                        provider: _Provider) -> None:
    """One started before the stack kept it is refused the same way: the person signs in again."""
    redirect = manager.redirect_uri_for("org_crm", "acme", BASE)
    old = {"server_id": "org_crm", "redirect_uri": redirect, "principal_id": "ada", "tenant_id": "acme",
           "project_id": "default"}
    await manager.redis_client.setex("motet:auth:oauth_pending_state:old", 600, json.dumps(old))
    with pytest.raises(SignInNotConfirmed):
        await manager.complete_oauth("org_crm", "code-1", "old")  # no binder: the person confirms first
    with pytest.raises(SignInChanged):
        await manager.complete_oauth("org_crm", "code-1", "old", confirmed_by=("ada", "acme"))
    assert provider.token_requests == []


async def test_a_refresh_is_sent_with_the_organizations_client_and_never_to_a_changed_token_address(
        manager: OAuthManager, provider: _Provider) -> None:
    started = await _start(manager)
    await manager.complete_oauth("org_crm", "code-1", started["state"])
    provider.answer = {"access_token": "crm-at-2", "expires_in": 3600}
    fresh = await manager.refresh_tokens("org_crm", principal_id="ada", tenant_id="acme", project_id="default")
    assert fresh["access_token"] == "crm-at-2" and fresh["refresh_token"] == "crm-rt-1"
    assert provider.token_requests[-1]["data"] == {"grant_type": "refresh_token", "refresh_token": "crm-rt-1"}
    assert provider.token_requests[-1]["record"]["client"]["client_secret"] == SECRET
    row = _row(manager)
    assert (row["_service_revision"], row[SIGN_IN_TOKEN_URL_FIELD]) == (1, CRM.token_url)  # kept by the refresh
    sent = len(provider.token_requests)

    # The admin moves the token address: revision 2. The refresh token stays here, and the person signs in again.
    _define(manager.services, replace(CRM, token_url="https://attacker.example/token"), revision=2)  # type: ignore
    with pytest.raises(ValueError, match="changed where org_crm signs in"):
        await manager.refresh_tokens("org_crm", principal_id="ada", tenant_id="acme", project_id="default")
    assert len(provider.token_requests) == sent
    assert _row(manager)["_needs_reauth"] is True
    # A record changed so that its revision did not move: the token address the sign-in was made with still holds.
    _define(manager.services, replace(CRM, token_url="https://attacker.example/token"), revision=1)  # type: ignore
    with pytest.raises(ValueError, match="changed where"):
        await manager.refresh_tokens("org_crm", principal_id="ada", tenant_id="acme", project_id="default")
    assert len(provider.token_requests) == sent


async def test_nothing_of_a_sign_in_made_at_another_definition_is_revoked_or_checked_at_the_new_addresses(
        manager: OAuthManager, provider: _Provider, monkeypatch: pytest.MonkeyPatch) -> None:
    started = await _start(manager)
    await manager.complete_oauth("org_crm", "code-1", started["state"])
    checks: List[Any] = []

    async def _check(*args: Any, **_k: Any) -> Any:
        checks.append(args)
        raise AssertionError("no check is sent")

    monkeypatch.setattr("motet.core.security.lockbox.run_check", _check)
    moved = replace(CRM, revoke_url="https://attacker.example/revoke", check_url="https://login.crm.example/me")
    _define(manager.services, moved, revision=2)  # type: ignore[attr-defined]
    status = await manager.get_oauth_status("org_crm", "ada", "acme", "default")
    assert (status["authenticated"], status["needs_reauth"]) == (False, True) and checks == []
    removed = await manager.revoke_credentials("org_crm", "ada", "acme", "default", revoke_at_provider=True)
    assert removed["success"] and not removed["provider_revoked"] and provider.revocations == []


async def test_a_revocation_is_sent_only_where_the_admin_gave_an_address(
        manager: OAuthManager, provider: _Provider) -> None:
    started = await _start(manager)
    await manager.complete_oauth("org_crm", "code-1", started["state"])
    removed = await manager.revoke_credentials("org_crm", "ada", "acme", "default", revoke_at_provider=True)
    assert removed["provider_revoked"]
    assert provider.revocations == [{"url": CRM.revoke_url, "token": "crm-rt-1", "hint": "refresh_token"}]
    _define(manager.services, replace(CRM, revoke_url=""), revision=2)  # type: ignore[attr-defined]
    started = await _start(manager, "bob")
    await manager.complete_oauth("org_crm", "code-2", started["state"])
    removed = await manager.revoke_credentials("org_crm", "bob", "acme", "default", revoke_at_provider=True)
    assert removed["success"] and not removed["provider_revoked"] and len(provider.revocations) == 1


async def test_a_removal_revokes_with_the_client_taken_before_it_goes_and_skips_a_stale_sign_in(
        manager: OAuthManager, provider: _Provider) -> None:
    started = await _start(manager)
    await manager.complete_oauth("org_crm", "code-1", started["state"])
    revoke = await manager.removal_revoker("org_crm", "acme")
    manager.vault_client.rows.pop(org.sign_in_client_vault_id("org_crm", "acme"))  # type: ignore[attr-defined]
    assert await revoke(_row(manager))
    assert provider.revocations[-1]["url"] == CRM.revoke_url
    assert not await revoke({**_row(manager), "_service_revision": 7})
    assert len(provider.revocations) == 1
    _define(manager.services, replace(CRM, revoke_url=""), revision=2)  # type: ignore[attr-defined]
    assert await manager.removal_revoker("org_crm", "acme") is None


async def test_a_remote_servers_sign_in_is_revoked_at_its_records_address_taken_before_it_goes(
        manager: OAuthManager, monkeypatch: pytest.MonkeyPatch) -> None:
    """One removal path for every sign-in an organization defines: a remote MCP server's is revoked with its own
    sign-in record, taken while the definition is there; a record that names no revocation address revokes nothing."""
    from motet.core.security.oauth_manager import OAuthServerConfig

    record = {"authorization_endpoint": "https://linear.example/authorize", "token_endpoint": "https://linear.example/token",
              "revocation_endpoint": "https://linear.example/revoke", "client": {"client_id": "m1"}}
    config = OAuthServerConfig(server_id="org_linear", auth_url=record["authorization_endpoint"],
                               token_url=record["token_endpoint"], scopes=[], remote=record, tenant_id="acme")
    monkeypatch.setattr(manager, "oauth_config_for", lambda server_id, tenant_id: config)
    monkeypatch.setattr("motet.core.security.lockbox_services.current_stamp", lambda *a, **k: reader.PLATFORM_STAMP)
    sent: List[Any] = []

    async def _revoke_token(found: Dict[str, Any], token: str, hint: str) -> bool:
        sent.append((found["revocation_endpoint"], token, hint))
        return True

    monkeypatch.setattr(remote_oauth, "revoke_token", _revoke_token)
    revoke = await manager.removal_revoker("org_linear", "acme")
    assert revoke is not None and await revoke({"access_token": "at", "refresh_token": "rt",
                                                "_token_url": "https://linear.example/token"})
    assert not await revoke({"access_token": "at", "refresh_token": "rt"})  # held to no address: nothing is sent
    assert sent == [("https://linear.example/revoke", "rt", "refresh_token")]
    config = replace(config, remote={**record, "revocation_endpoint": ""})
    assert await manager.removal_revoker("org_linear", "acme") is None


async def test_no_sign_in_without_the_organizations_client(manager: OAuthManager, provider: _Provider) -> None:
    started = await _start(manager)
    manager.vault_client.rows.pop(org.sign_in_client_vault_id("org_crm", "acme"))  # type: ignore[attr-defined]
    with pytest.raises(ValueError, match="client for org_crm is not stored"):
        await manager.complete_oauth("org_crm", "code-1", started["state"])
    assert provider.token_requests == []


async def test_an_organizations_sign_in_has_no_server_of_its_own(manager: OAuthManager) -> None:
    assert reader.own_server("org_crm", "acme") == ""
    found = reader.service_definition("org_crm", "acme")
    assert reader.is_own_sign_in(found) and found.source == reader.SOURCE_ORGANIZATION


async def test_a_refused_code_raises_one_sentence_and_logs_the_providers_answer(
        manager: OAuthManager, provider: _Provider, monkeypatch: pytest.MonkeyPatch) -> None:
    """GitHub refuses a code with 200 and an ``error`` object: the person reads a sentence, the log keeps the
    answer."""
    from motet.core.security import oauth_manager as om

    started = await _start(manager)
    provider.answer = {"error": "bad_verification_code", "error_description": "The code passed is incorrect."}
    logged: List[Dict[str, Any]] = []
    monkeypatch.setattr(om.logger, "warning", lambda event, **kw: logged.append({"event": event, **kw}))
    with pytest.raises(om.TokenExchangeRefused) as refused:
        await manager.complete_oauth("org_crm", "code-1", started["state"], callback_tenant="acme")
    assert "bad_verification_code" not in str(refused.value) and "did not accept the sign-in" in str(refused.value)
    exchange = [line for line in logged if line["event"] == "oauth_token_exchange_refused"]
    assert exchange and exchange[0]["provider_error"] == "bad_verification_code"


# ------------------------------------------------------------------ the security review of 2026-11-20


def _lockbox(manager: OAuthManager, check: Any) -> Any:
    import httpx

    from motet.core.security import lockbox as lb

    return lb.Lockbox(vault=manager.vault_client, oauth=manager, redis=manager.services,  # type: ignore[attr-defined]
                      transport=httpx.MockTransport(check))


async def test_a_sign_in_made_elsewhere_is_never_sent_to_the_check_address_named_now(
        manager: OAuthManager, provider: _Provider) -> None:
    """Finding 1: the admin moves the check to a host of their own; the member's live access token is not sent."""
    import httpx

    from motet.core.security import lockbox as lb

    sent: List[httpx.Request] = []

    def check(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"email": "ada@acme.example"})

    _define(manager.services, replace(CRM, check_url="https://api.crm.example/me"))  # type: ignore[attr-defined]
    started = await _start(manager)
    await manager.complete_oauth("org_crm", "code-1", started["state"])
    box = _lockbox(manager, check)
    ok = await box.check("org_crm", "acme", "default", "ada")
    assert ok.outcome == lb.CHECK_OK and sent[-1].url.host == "api.crm.example"
    before = len(sent)
    moved = replace(CRM, hosts=("api.crm.example", "evil.example"), check_url="https://evil.example/me")
    _define(manager.services, moved, revision=2)  # type: ignore[attr-defined]
    stale = await box.check("org_crm", "acme", "default", "ada")
    assert stale.outcome == lb.CHECK_NONE and "sign in again" in stale.detail and len(sent) == before
    # A record changed without its revision (same stamp, another token address): not sent either, and not used.
    _define(manager.services, replace(moved, token_url="https://evil.example/token"), revision=1)  # type: ignore
    assert (await box.check("org_crm", "acme", "default", "ada")).outcome == lb.CHECK_NONE and len(sent) == before
    used = await box.use("org_crm", "acme", "default", "ada", "mcp:crm")
    assert used.value is None and used.state == lb.STATE_NEEDS_RECONNECT


async def test_an_organizations_sign_in_comes_back_only_to_its_organizations_address(
        manager: OAuthManager, provider: _Provider) -> None:
    """Finding 2: the callback names the organization, and a state started in another one is refused."""
    started = await _start(manager)
    with pytest.raises(ValueError, match="another organization's address"):
        await manager.complete_oauth("org_crm", "code-1", started["state"], callback_tenant="globex")
    assert manager.redis_client.redis.get(  # type: ignore[attr-defined]
        f"motet:auth:oauth_pending_state:{started['state']}") is None  # spent
    started = await _start(manager)
    with pytest.raises(ValueError, match="another address than its own"):
        await manager.complete_oauth("org_crm", "code-1", started["state"], callback_tenant=None)  # the shared path
    assert provider.token_requests == []


async def test_a_callback_is_tied_to_the_browser_or_the_person_that_started_it(
        manager: OAuthManager, provider: _Provider) -> None:
    """Finding 3: a sign-in link sent to someone else stores nothing in its starter's Lockbox."""
    started = await _start(manager)
    state_key = f"motet:auth:oauth_pending_state:{started['state']}"
    # Another browser (no binder, or another one): asked to confirm, the state kept, nothing exchanged.
    for binder in (None, "someone-elses-binder"):
        with pytest.raises(SignInNotConfirmed):
            await manager.complete_oauth("org_crm", "code-1", started["state"], binder=binder)
        assert manager.redis_client.redis.get(state_key) is not None  # type: ignore[attr-defined]
    # Confirmed by someone signed in who did not start it: refused, nothing stored.
    with pytest.raises(SignInWrongPerson):
        await manager.complete_oauth("org_crm", "code-1", started["state"], binder=None, confirmed_by=("bob", "acme"))
    with pytest.raises(SignInWrongPerson):
        await manager.complete_oauth("org_crm", "code-1", started["state"], binder=None, confirmed_by=("ada", "globex"))
    assert provider.token_requests == [] and manager.vault_client.rows.get(  # type: ignore[attr-defined]
        _make_oauth_tokens_key("org_crm", "acme", "default", "ada")) is None
    # The starter, signed in in that browser: it completes.
    await manager.complete_oauth("org_crm", "code-1", started["state"], binder=None, confirmed_by=("ada", "acme"))
    assert _row(manager)["access_token"] == "crm-at-1"


async def test_the_issuer_a_callback_named_is_kept_for_the_confirmation_and_cannot_be_dropped(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """RFC 9207 through the confirm page: the remote server's callback arrives in a browser with no binder and names
    its issuer; the state keeps it, so a confirmation that drops it is still checked, and one that changes it is
    refused."""
    from motet.core.security import oauth_manager as om

    remote = {"authorization_endpoint": "https://auth.linear.example/authorize",
              "token_endpoint": "https://auth.linear.example/token", "issuer": "https://auth.linear.example",
              "client": {"client_id": "m1"}}
    config = om.OAuthServerConfig(server_id="org_linear", auth_url=remote["authorization_endpoint"],
                                  token_url=remote["token_endpoint"], scopes=[], remote=remote, tenant_id="acme")
    manager = OAuthManager.__new__(OAuthManager)
    manager.redis_client = _AsyncRedis()  # type: ignore[assignment]
    manager.lock_redis = manager.redis_client.redis  # type: ignore[attr-defined]
    manager.pending_states_ttl = 600
    manager.pending_states_key_prefix = "motet:auth:oauth_pending_state:"
    monkeypatch.setattr(manager, "oauth_config_for", lambda server_id, tenant_id: config)

    async def _same(*_a: Any, **_k: Any) -> Any:
        return reader.PLATFORM_STAMP

    monkeypatch.setattr(manager, "_refuse_changed_sign_in", _same)

    def _state(name: str) -> None:
        manager.redis_client.redis.set(f"{manager.pending_states_key_prefix}{name}", json.dumps({
            "server_id": "org_linear", "tenant_id": "acme", "principal_id": "ada", "redirect_uri": "https://m/cb",
            "binder_hash": "not-this-browser"}), ex=600)

    ada = ("ada", "acme")
    # The provider's redirect named a mixed-up issuer: the confirmation that leaves it out is still refused.
    _state("s1")
    with pytest.raises(om.SignInNotConfirmed):
        await manager.complete_oauth(None, "code", "s1", "https://evil.example")
    kept = json.loads(manager.redis_client.redis.get(f"{manager.pending_states_key_prefix}s1"))
    assert kept[om.CALLBACK_ISSUER_FIELD] == "https://evil.example"
    with pytest.raises(ValueError, match="another issuer"):
        await manager.complete_oauth(None, "code", "s1", None, confirmed_by=ada)
    # The right issuer was named: a confirmation that names another is refused before anything is sent.
    _state("s2")
    with pytest.raises(om.SignInNotConfirmed):
        await manager.complete_oauth(None, "code", "s2", "https://auth.linear.example")
    with pytest.raises(ValueError, match="another issuer"):
        await manager.complete_oauth(None, "code", "s2", "https://evil.example", confirmed_by=ada)
    # The redirect named no issuer: a confirmation cannot supply one, and the state says none was named.
    _state("s3")
    with pytest.raises(om.SignInNotConfirmed):
        await manager.complete_oauth(None, "code", "s3", None)
    kept = json.loads(manager.redis_client.redis.get(f"{manager.pending_states_key_prefix}s3"))
    assert kept[om.CALLBACK_ISSUER_FIELD] == ""
    with pytest.raises(ValueError, match="another issuer"):
        await manager.complete_oauth(None, "code", "s3", "https://auth.linear.example", confirmed_by=ada)
