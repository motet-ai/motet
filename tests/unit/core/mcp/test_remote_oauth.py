"""
Motet - Remote MCP Server Sign-In Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-22

Description:
    A remote MCP server that asks for OAuth, signed in to end to end
    against a fake server and authorization server: discovery from the
    challenge or the well-known URLs, refusing an authorization server
    without S256 or naming another resource or issuer, the client chosen in
    order (metadata document, dynamic registration, the admin's), and
    ``OAuthManager``'s initiate (PKCE, ``resource``, the one callback, no
    provider parameters), exchange (the verifier checked, the issuer
    checked, no client secret on the token row), refresh and revocation.
    A catalog server's sign-in, refresh and revocation go through the same
    requests, its endpoints and the platform's client making the record,
    and its token row keeps no client either. A catalog server's tokeninfo
    check posts the token in a form and logs none of it; ``refresh_if_due``
    refreshes only a due token that has a refresh token.

Dependencies:
    - pytest (asyncio auto mode), aiohttp
    - tests.fixtures.remote_oauth_server: the fake server and authorization server
    - motet.core.mcp.remote_oauth, motet.core.security.oauth_manager: under test

Usage:
    pytest tests/unit/core/mcp/test_remote_oauth.py -q

Notes:
    - The fake listens on loopback, so ``MOTET_MCP_REMOTE_ALLOW_PRIVATE``
      is on; the address rule itself is tested in test_endpoint_urls.py.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest

from motet.core.mcp import remote_oauth
from motet.core.mcp import tenant_server_admin as admin
from motet.core.security.oauth_manager import OAuthManager, _make_oauth_tokens_key, new_binder
from motet.core.security.lockbox_templates import TemplateSignIn
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.org_services import define_remote_sign_in, use_services_redis
from tests.fixtures.remote_oauth_server import OAuthWorld

BASE = "http://motet.test"


@pytest.fixture(autouse=True)
def _private(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_MCP_REMOTE_ALLOW_PRIVATE", "true")


@pytest.fixture
async def world():
    found = await OAuthWorld.start()
    yield found
    await found.close()


def test_a_bearer_challenge_is_read_quoted_or_not() -> None:
    from motet.core.mcp.http_reads import parse_bearer_challenge

    assert parse_bearer_challenge(
        'Bearer realm="https://auth.example/token",service="ghcr.io",scope="repository:a/b:pull"') == {
        "realm": "https://auth.example/token", "service": "ghcr.io", "scope": "repository:a/b:pull"}
    assert parse_bearer_challenge(
        'Bearer resource_metadata="https://a.example/x", scope="a b", error=invalid_token') == {
        "resource_metadata": "https://a.example/x", "scope": "a b", "error": "invalid_token"}
    assert parse_bearer_challenge('Bearer realm="say \\"hi\\""') == {"realm": 'say "hi"'}
    assert parse_bearer_challenge('Basic realm="x"') == {}


def test_the_well_known_urls_insert_the_path() -> None:
    assert remote_oauth.resource_metadata_urls("https://mcp.example.com/v1/mcp") == [
        "https://mcp.example.com/.well-known/oauth-protected-resource/v1/mcp",
        "https://mcp.example.com/.well-known/oauth-protected-resource"]
    assert remote_oauth.authorization_server_metadata_urls("https://auth.example.com/tenant1") == [
        "https://auth.example.com/.well-known/oauth-authorization-server/tenant1",
        "https://auth.example.com/.well-known/openid-configuration/tenant1",
        "https://auth.example.com/tenant1/.well-known/openid-configuration"]


async def test_discovery_reads_the_challenge_or_the_well_known_urls(world: OAuthWorld) -> None:
    challenge = f'Bearer resource_metadata="{world.base}/.well-known/oauth-protected-resource/mcp"'
    for given in (challenge, "Bearer"):
        found = await remote_oauth.discover(world.mcp_url, given)
        assert (found.issuer, found.token_endpoint, found.scopes) == (
            world.issuer, f"{world.issuer}/token", ["issues:read"])
        assert found.resource == world.mcp_url and found.registration_endpoint


async def test_a_server_url_with_settings_is_discovered_through_a_challenge_that_keeps_them(world: OAuthWorld) -> None:
    """Supabase's ?read_only=true: its challenge names the metadata with the same query."""
    meta = f"{world.base}/.well-known/oauth-protected-resource/mcp"
    found = await remote_oauth.discover(f"{world.mcp_url}?read_only=true",
                                        f'Bearer resource_metadata="{meta}?read_only=true"')
    assert found.resource == world.mcp_url and found.resource_metadata_url.endswith("?read_only=true")
    with pytest.raises(remote_oauth.SignInError, match="credential"):
        await remote_oauth.discover(f"{world.mcp_url}?read_only=true", f'Bearer resource_metadata="{meta}?token=t"')


async def test_an_authorization_server_without_s256_is_refused() -> None:
    world = await OAuthWorld.start(s256=False)
    try:
        with pytest.raises(remote_oauth.SignInError, match="PKCE"):
            await remote_oauth.discover(world.mcp_url)
    finally:
        await world.close()


async def test_metadata_naming_another_resource_is_refused(world: OAuthWorld) -> None:
    with pytest.raises(remote_oauth.SignInError, match="another resource"):
        await remote_oauth.discover(f"{world.base.replace('127.0.0.1', 'localhost')}/mcp",
                                    f'Bearer resource_metadata="{world.base}/.well-known/oauth-protected-resource/mcp"')


async def test_a_private_metadata_url_is_refused_on_a_hosted_stack(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_MCP_REMOTE_ALLOW_PRIVATE")
    with pytest.raises(remote_oauth.SignInError, match="refused"):
        await remote_oauth.discover("https://mcp.example.com/mcp",
                                    'Bearer resource_metadata="https://127.0.0.1/.well-known/oauth-protected-resource"')


async def test_the_client_is_the_metadata_document_then_registered_then_the_admins() -> None:
    world = await OAuthWorld.start(metadata_document=True)
    try:
        found = await remote_oauth.discover(world.mcp_url)
        assert remote_oauth.client_method(found, "https://motet.example.com") == remote_oauth.CLIENT_METADATA_DOCUMENT
        client = await remote_oauth.choose_client(found, "https://motet.example.com")
        assert client["client_id"] == "https://motet.example.com/api/v1/oauth/client-metadata.json"
        # A local stack's document cannot be fetched by the authorization server: it registers instead.
        assert remote_oauth.client_method(found, "https://motet.localhost") == remote_oauth.CLIENT_DYNAMIC
        client = await remote_oauth.choose_client(found, BASE)
        assert client["client_id"] == "dyn-1"
        assert world.registrations[0]["redirect_uris"] == [f"{BASE}/api/v1/oauth/callback"]
        assert world.registrations[0]["token_endpoint_auth_method"] == "none"
    finally:
        await world.close()
    world = await OAuthWorld.start(registration=False)
    try:
        found = await remote_oauth.discover(world.mcp_url)
        with pytest.raises(remote_oauth.ManualClientNeeded):
            await remote_oauth.choose_client(found, BASE)
        manual = remote_oauth.manual_client("m1", "s3")
        assert await remote_oauth.choose_client(found, BASE, manual=manual) == manual
        assert manual["token_endpoint_auth_method"] == "client_secret_basic"
    finally:
        await world.close()


def test_the_client_authenticates_as_its_record_says() -> None:
    def auth(method: str, secret: str) -> Any:
        record = {"client": {"client_id": "c 1", "client_secret": secret, "token_endpoint_auth_method": method}}
        return remote_oauth._client_auth(record, {"grant_type": "x"})

    form, headers = auth("client_secret_basic", "s:1")
    assert base64.b64decode(headers["Authorization"][6:]).decode() == "c%201:s%3A1"
    assert "client_secret" not in form
    form, headers = auth("client_secret_post", "s1")
    assert form["client_secret"] == "s1" and "Authorization" not in headers
    form, headers = auth("none", "")
    assert form["client_id"] == "c 1" and "Authorization" not in headers


class _Vault:
    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}

    def store_credential(self, *, credential_key: str, credential_data: Dict[str, Any], **_kw: Any) -> None:
        self.rows[credential_key] = dict(credential_data)

    def get_credential(self, *, credential_key: str, **_kw: Any) -> Optional[Dict[str, Any]]:
        return self.rows.get(credential_key)

    def delete_credential(self, *, credential_key: str, **_kw: Any) -> bool:
        return self.rows.pop(credential_key, None) is not None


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
        return await complete(*args, **kwargs)

    manager.initiate_oauth = _initiate  # type: ignore[method-assign]
    manager.complete_oauth = _complete  # type: ignore[method-assign]


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> OAuthManager:
    published: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client",
                        lambda *_a, **_k: MemoryRedis())
    monkeypatch.setattr("motet.core.workers.events.global_bus.publish", published.append)
    found = OAuthManager.__new__(OAuthManager)
    found.vault_client = _Vault()  # type: ignore[assignment]
    found.redis_client = _AsyncRedis()  # type: ignore[assignment]
    found.lock_redis = found.redis_client.redis  # type: ignore[attr-defined]
    found.pending_states_ttl = 600
    found.pending_states_key_prefix = "motet:auth:oauth_pending_state:"
    _in_one_browser(found)
    found.services = use_services_redis(monkeypatch)  # type: ignore[attr-defined]
    return found


async def _set_up(manager: OAuthManager, world: OAuthWorld) -> Dict[str, Any]:
    """The server ``linear`` set up: its sign-in record in the vault and its sign-in as acme's ``org_linear``."""
    found = await remote_oauth.discover(world.mcp_url)
    record = remote_oauth.sign_in_record(found, await remote_oauth.choose_client(found, BASE), base_url=BASE)
    manager.vault_client.rows["mcp_server:linear:client"] = record  # type: ignore[attr-defined]
    define_remote_sign_in(manager.services, "acme", "linear", record)  # type: ignore[attr-defined]
    return record


async def _sign_in(manager: OAuthManager, principal: str = "ada") -> Dict[str, Any]:
    redirect_uri = manager.redirect_uri_for("org_linear", "acme", BASE)
    auth_url, state = await manager.initiate_oauth("org_linear", redirect_uri, principal_id=principal,
                                                   tenant_id="acme", project_id="default", every_project=False)
    async with aiohttp.ClientSession() as browser:
        async with browser.get(auth_url, allow_redirects=False) as answer:
            back = parse_qs(urlsplit(answer.headers["Location"]).query)
    tokens, _state = await manager.complete_oauth(None, back["code"][0], back["state"][0],
                                                  issuer=back["iss"][0])
    return {"auth_url": auth_url, "state": state, "tokens": tokens}


async def test_a_remote_server_signs_in_with_pkce_and_its_resource(manager: OAuthManager, world: OAuthWorld) -> None:
    await _set_up(manager, world)
    signed = await _sign_in(manager)
    asked = world.authorize_requests[0]
    assert asked["redirect_uri"] == f"{BASE}/api/v1/oauth/callback"
    assert (asked["code_challenge_method"], asked["resource"], asked["client_id"], asked["scope"]) == (
        "S256", world.mcp_url, "dyn-1", "issues:read")
    assert "access_type" not in asked and "prompt" not in asked
    exchange = world.token_requests[0]
    assert exchange["grant_type"] == "authorization_code" and exchange["code_verifier"]
    row = manager.vault_client.rows[_make_oauth_tokens_key("org_linear", "acme", "default", "ada")]  # type: ignore
    assert row["access_token"] == signed["tokens"]["access_token"]
    assert "client_secret" not in row and "client_id" not in row
    # The admin's own token lists the server for review.
    tools = await admin.list_server_tools("linear", world.mcp_url, auth="oauth", key=row["access_token"])
    assert [t["name"] for t in tools] == ["list_issues"]


async def test_a_sign_in_from_another_issuer_or_a_used_state_is_refused(manager: OAuthManager,
                                                                        world: OAuthWorld) -> None:
    await _set_up(manager, world)
    auth_url, state = await manager.initiate_oauth("org_linear", f"{BASE}/api/v1/oauth/callback", principal_id="ada",
                                                   tenant_id="acme", project_id="default")
    with pytest.raises(ValueError, match="another issuer"):
        await manager.complete_oauth(None, "code", state, issuer="https://evil.example")
    with pytest.raises(ValueError, match="expired"):
        await manager.complete_oauth(None, "code", state, issuer=world.issuer)


async def test_a_remote_servers_callback_is_refused_when_its_sign_in_changed_meanwhile(manager: OAuthManager,
                                                                                       world: OAuthWorld) -> None:
    """The record replaced (another client) or the sign-in's addresses moved between start and callback: the code is
    exchanged nowhere, and the person signs in again."""
    from motet.core.security.oauth_manager import SignInChanged

    record = await _set_up(manager, world)
    _url, state = await manager.initiate_oauth("org_linear", f"{BASE}/api/v1/oauth/callback", principal_id="ada",
                                               tenant_id="acme", project_id="default")
    manager.vault_client.rows["mcp_server:linear:client"] = {  # type: ignore[attr-defined]
        **record, "client": {**record["client"], "client_id": "another-client"}}
    with pytest.raises(SignInChanged, match="Your organization changed this service"):
        await manager.complete_oauth(None, "code", state, issuer=world.issuer)
    manager.vault_client.rows["mcp_server:linear:client"] = record  # type: ignore[attr-defined]
    _url, state = await manager.initiate_oauth("org_linear", f"{BASE}/api/v1/oauth/callback", principal_id="ada",
                                               tenant_id="acme", project_id="default")
    define_remote_sign_in(manager.services, "acme", "linear", {**record, "scopes": ["admin"]},  # type: ignore
                          revision=2)
    with pytest.raises(SignInChanged):
        await manager.complete_oauth(None, "code", state, issuer=world.issuer)
    assert not [r for r in world.token_requests if r.get("grant_type") == "authorization_code"]


async def test_a_remote_token_refreshes_and_revokes_at_its_authorization_server(manager: OAuthManager,
                                                                                world: OAuthWorld) -> None:
    await _set_up(manager, world)
    first = (await _sign_in(manager))["tokens"]
    fresh = await manager.refresh_tokens("org_linear", principal_id="ada", tenant_id="acme", project_id="default")
    assert fresh["access_token"] != first["access_token"] and fresh["access_token"] in world.access
    assert world.token_requests[-1]["grant_type"] == "refresh_token"
    assert world.token_requests[-1]["resource"] == world.mcp_url
    result = await manager.revoke_credentials("org_linear", "ada", "acme", "default", revoke_at_provider=True)
    assert result["success"] and result["provider_revoked"]
    assert world.revoked == [{"token": fresh["refresh_token"], "token_type_hint": "refresh_token",
                              "client_id": "dyn-1"}]


async def test_a_catalog_server_keeps_its_own_callback(manager: OAuthManager) -> None:
    assert manager.redirect_uri_for("google_workspace", "acme", BASE) == \
        f"{BASE}/api/v1/oauth/google_workspace/callback"


async def test_a_catalog_server_signs_in_refreshes_and_revokes_through_the_same_requests(
        manager: OAuthManager, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its endpoints and the platform's client make the record; its token row keeps no client."""
    sent: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.security.lockbox_services.sign_in",
                        lambda server_id, tenant_id=None: TemplateSignIn.model_construct(**{
        "auth_url": "https://accounts.example/auth", "token_url": "https://oauth.example/token",
        "revoke_url": "https://oauth.example/revoke", "scopes": ["calendar"],
        "params": {"access_type": "offline", "prompt": "consent"}}))
    manager.vault_client.rows["oauth:client_credentials:google_workspace"] = {  # type: ignore[attr-defined]
        "client_id": "platform-client", "client_secret": "platform-secret"}

    async def _token_request(record: Dict[str, Any], data: Dict[str, str]) -> Any:
        sent.append({"record": record, "data": data})
        return 200, {"access_token": f"at-{len(sent)}", "refresh_token": "rt", "expires_in": 3600}, ""

    async def _revoke(record: Dict[str, Any], token: str, hint: str) -> bool:
        sent.append({"record": record, "revoke": (token, hint)})
        return True

    monkeypatch.setattr(remote_oauth, "token_request", _token_request)
    monkeypatch.setattr(remote_oauth, "revoke_token", _revoke)
    redirect = manager.redirect_uri_for("google_workspace", "acme", BASE)
    auth_url, state = await manager.initiate_oauth("google_workspace", redirect, principal_id="ada",
                                                   tenant_id="acme", project_id="default", every_project=False)
    asked = parse_qs(urlsplit(auth_url).query)
    assert asked["access_type"] == ["offline"] and "code_challenge" not in asked and "resource" not in asked
    await manager.complete_oauth("google_workspace", "code-1", state)
    await manager.refresh_tokens("google_workspace", principal_id="ada", tenant_id="acme", project_id="default")
    result = await manager.revoke_credentials("google_workspace", "ada", "acme", "default", revoke_at_provider=True)
    assert result["provider_revoked"]
    client = {"client_id": "platform-client", "client_secret": "platform-secret",
              "token_endpoint_auth_method": "client_secret_post"}
    assert [s["record"] for s in sent] == [{"token_endpoint": "https://oauth.example/token",
                                            "revocation_endpoint": "https://oauth.example/revoke",
                                            "client": client}] * 3
    assert sent[0]["data"] == {"grant_type": "authorization_code", "code": "code-1", "redirect_uri": redirect}
    assert sent[1]["data"] == {"grant_type": "refresh_token", "refresh_token": "rt"}
    assert sent[2]["revoke"] == ("rt", "refresh_token")


@pytest.fixture
def listed_sign_in(manager: OAuthManager, monkeypatch: pytest.MonkeyPatch) -> str:
    """A template's sign-in whose list is calendar, drive and gmail; the redirect it returns to."""
    monkeypatch.setattr("motet.core.security.lockbox_services.sign_in",
                        lambda server_id, tenant_id=None: TemplateSignIn.model_construct(**{
        "auth_url": "https://accounts.example/auth", "token_url": "https://oauth.example/token", "revoke_url": "",
        "scopes": ["calendar", "drive", "gmail"], "params": {}}))
    manager.vault_client.rows["oauth:client_credentials:google_workspace"] = {  # type: ignore[attr-defined]
        "client_id": "platform-client", "client_secret": "platform-secret"}
    return manager.redirect_uri_for("google_workspace", "acme", BASE)


async def _asks(manager: OAuthManager, redirect: str, **kwargs: Any) -> Tuple[List[str], str]:
    url, state = await manager.initiate_oauth("google_workspace", redirect, principal_id="ada", tenant_id="acme",
                                              project_id="default", every_project=False, **kwargs)
    return parse_qs(urlsplit(url).query)["scope"][0].split(), state


async def _holds(manager: OAuthManager, **row: Any) -> None:
    await manager.store_tokens("google_workspace", {"access_token": "at", "refresh_token": "rt", **row},
                               principal_id="ada", tenant_id="acme", project_id="default")


@pytest.mark.asyncio
async def test_a_reconnect_adds_scopes_to_what_the_sign_in_holds_and_asks_for_nothing_else(
        manager: OAuthManager, listed_sign_in: str) -> None:
    # Whatever the person declined at the provider stays declined: gmail is not asked for again.
    await _holds(manager, scope="calendar")
    assert (await _asks(manager, listed_sign_in, add_scopes=["drive"]))[0] == ["calendar", "drive"]
    # A plain sign-in asks for the service's whole list.
    assert (await _asks(manager, listed_sign_in))[0] == ["calendar", "drive", "gmail"]
    # What the row holds off the service's list is not asked for.
    await _holds(manager, scope="calendar retired")
    assert (await _asks(manager, listed_sign_in, add_scopes=["gmail"]))[0] == ["calendar", "gmail"]


@pytest.mark.asyncio
async def test_a_reconnect_never_asks_for_a_scope_off_the_services_list(
        manager: OAuthManager, listed_sign_in: str) -> None:
    await _holds(manager, scope="calendar")
    with pytest.raises(ValueError, match="does not offer chat"):
        await _asks(manager, listed_sign_in, add_scopes=["drive", "chat"])


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [{}, {"scope": ""}])
async def test_a_reconnect_of_a_sign_in_that_records_no_scopes_asks_for_the_whole_list(
        manager: OAuthManager, listed_sign_in: str, row: Dict[str, Any]) -> None:
    await _holds(manager, **row)
    assert (await _asks(manager, listed_sign_in, add_scopes=["drive"]))[0] == ["calendar", "drive", "gmail"]


@pytest.mark.asyncio
async def test_an_answer_that_names_no_scopes_records_what_the_sign_in_asked_for(
        manager: OAuthManager, listed_sign_in: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _token_request(_record: Dict[str, Any], _data: Dict[str, str]) -> Any:
        return 200, {"access_token": "at-new", "refresh_token": "rt", "expires_in": 3600}, ""

    monkeypatch.setattr(remote_oauth, "token_request", _token_request)
    await _holds(manager, scope="calendar")
    _asked, state = await _asks(manager, listed_sign_in, add_scopes=["drive"])
    await manager.complete_oauth("google_workspace", "code-1", state)
    stored = manager.read_tokens("google_workspace", "ada", "acme", "default")
    assert stored is not None and stored["scope"] == "calendar drive"  # never the whole list it did not ask for


@pytest.fixture
def token_only(monkeypatch: pytest.MonkeyPatch) -> str:
    """A template that takes only a token (``token_only``), beside the shipped ones."""
    from motet.core.security import lockbox_templates as templates

    monkeypatch.setitem(templates.all_templates(), "token_only",
                        templates.LockboxTemplate(id="token_only", title="Token only", kinds=["token"]))
    return "token_only"


def test_a_sign_in_is_where_its_services_lockbox_template_says_whether_or_not_a_server_is_installed(
        manager: OAuthManager, token_only: str) -> None:
    """The shipped templates file: Google Workspace's sign-in, read with no server definition anywhere."""
    config = manager.oauth_config_for("google_workspace", "acme")
    assert config is not None and config.remote is None
    assert config.auth_url == "https://accounts.google.com/o/oauth2/v2/auth"
    assert config.token_url == "https://oauth2.googleapis.com/token"
    assert config.revoke_url == "https://oauth2.googleapis.com/revoke"
    assert len(config.scopes) == 7 and "https://www.googleapis.com/auth/drive" in config.scopes
    # The provider's own authorization parameters are the template's, not every sign-in's.
    assert config.extra_params == {"access_type": "offline", "prompt": "consent"}
    assert manager.redirect_uri_for("google_workspace", "acme", BASE) == f"{BASE}/api/v1/oauth/google_workspace/callback"
    # GitHub takes a token or a GitHub App's sign-in, which asks for no scopes and sends no extra parameters.
    github = manager.oauth_config_for("github", "acme")
    assert github is not None and github.remote is None
    assert (github.auth_url, github.token_url) == ("https://github.com/login/oauth/authorize",
                                                   "https://github.com/login/oauth/access_token")
    assert (github.scopes, github.extra_params, github.revoke_url) == ([], {}, "")
    # A service that takes only a token, and one with no template, have no sign-in to go to.
    assert manager.oauth_config_for(token_only, "acme") is None
    assert manager.oauth_config_for("nope", "acme") is None


def test_where_a_sign_in_is_defined_is_one_rule_and_a_templates_id_is_never_an_organizations(
        manager: OAuthManager, token_only: str) -> None:
    """The service's definition, the platform's or the organization's: the card, the sign-in and the refresh agree.
    A remote server's sign-in is the organization's definition and signs in with that server's own record."""
    from motet.core.security.lockbox_services import SOURCE_ORGANIZATION, SOURCE_PLATFORM, service_definition

    for platform in ("google_workspace", "github"):
        found = service_definition(platform, "acme")
        assert found is not None and found.source == SOURCE_PLATFORM and found.sign_in is not None
    # A template that takes only a token has no sign-in, and a server's own id is no service.
    only_token = service_definition(token_only, "acme")
    assert only_token is not None and only_token.sign_in is None
    assert service_definition("supabase", "acme") is None and manager.oauth_config_for("supabase", "acme") is None
    # A record under a template's id (none can be made: the id is refused when a server is added) changes nothing:
    # the sign-in, its callback and its token requests are the template's, and the record is not read.
    record = {"authorization_endpoint": "https://other.example/auth", "token_endpoint": "https://other.example/token",
              "scopes": ["x"], "client": {"client_id": "dyn"}}
    manager.vault_client.rows["mcp_server:google_workspace:client"] = record  # type: ignore[attr-defined]
    config = manager.oauth_config_for("google_workspace", "acme")
    assert config is not None and config.remote is None
    assert config.token_url == "https://oauth2.googleapis.com/token"
    assert manager.redirect_uri_for("google_workspace", "acme", BASE) == f"{BASE}/api/v1/oauth/google_workspace/callback"
    # An organization's remote server: its sign-in is org_supabase, which signs in by the server's record, with the
    # one callback every remote server has.
    entry = define_remote_sign_in(manager.services, "acme", "supabase", record)  # type: ignore[attr-defined]
    remote = service_definition(entry, "acme")
    assert entry == "org_supabase" and remote is not None and remote.source == SOURCE_ORGANIZATION
    assert remote.sign_in is not None
    assert manager.oauth_config_for(entry, "acme") is None  # no record yet: never the platform's client
    manager.vault_client.rows["mcp_server:supabase:client"] = record  # type: ignore[attr-defined]
    own = manager.oauth_config_for(entry, "acme")
    assert own is not None and own.remote == record and own.token_url == "https://other.example/token"
    assert manager.redirect_uri_for(entry, "acme", BASE) == f"{BASE}/api/v1/oauth/callback"
    # The addresses and scopes are the definition's alone: a record that names others gives only its client.
    manager.vault_client.rows["mcp_server:supabase:client"] = {  # type: ignore[attr-defined]
        **record, "token_endpoint": "https://drifted.example/token", "authorization_endpoint": "https://drifted.example/a",
        "revocation_endpoint": "https://drifted.example/revoke", "scopes": ["y"]}
    drifted = manager.oauth_config_for(entry, "acme")
    assert drifted is not None and (drifted.auth_url, drifted.token_url, drifted.scopes) == (
        "https://other.example/auth", "https://other.example/token", ["x"])
    assert drifted.remote is not None and drifted.remote["token_endpoint"] == "https://other.example/token"
    assert "revocation_endpoint" not in drifted.remote and drifted.remote["client"] == {"client_id": "dyn"}
    # Another organization has no such service.
    assert manager.oauth_config_for(entry, "globex") is None


async def test_a_refreshed_catalog_row_keeps_no_client(manager: OAuthManager, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.security.lockbox_services.sign_in",
                        lambda server_id, tenant_id=None: TemplateSignIn.model_construct(**{
        "auth_url": "https://accounts.example/auth", "token_url": "https://oauth.example/token", "scopes": []}))
    manager.vault_client.rows["oauth:client_credentials:zoom"] = {  # type: ignore[attr-defined]
        "client_id": "platform-client", "client_secret": "platform-secret"}
    key = _make_oauth_tokens_key("zoom", "acme", "default", "ada")
    manager.vault_client.rows[key] = {"access_token": "old", "refresh_token": "rt", "client_id": "platform-client",  # type: ignore
                                      "client_secret": "platform-secret", "token_uri": "https://oauth.example/token"}

    async def _token_request(record: Dict[str, Any], data: Dict[str, str]) -> Any:
        return 200, {"access_token": "new", "expires_in": 3600}, ""

    monkeypatch.setattr(remote_oauth, "token_request", _token_request)
    await manager.refresh_tokens("zoom", principal_id="ada", tenant_id="acme", project_id="default")
    row = manager.vault_client.rows[key]  # type: ignore[attr-defined]
    assert row["access_token"] == "new" and row["refresh_token"] == "rt"
    assert not {"client_id", "client_secret", "token_uri"} & set(row)
    assert manager.redirect_uri_for("zoom", "acme", BASE) == f"{BASE}/api/v1/oauth/zoom/callback"


async def test_a_catalog_token_is_checked_in_a_form_post_and_never_logged(
        manager: OAuthManager, monkeypatch: pytest.MonkeyPatch) -> None:
    from structlog.testing import capture_logs

    monkeypatch.setattr("motet.core.security.lockbox_services.sign_in",
                        lambda server_id, tenant_id=None: TemplateSignIn.model_construct(**{
        "auth_url": "https://accounts.example/auth", "token_url": "https://oauth.example/token",
        "tokeninfo_url": "https://oauth.example/tokeninfo", "scopes": ["calendar"]}))
    sent: List[Any] = []

    async def _post(url: str, form: Dict[str, str], headers: Dict[str, str], *, session: Any = None) -> Any:
        sent.append((url, dict(form)))
        if form["access_token"] == "good-secret":
            return 200, b'{"scope": "calendar", "expires_in": 100}'
        return 400, b'{"error": "invalid_token"}'

    monkeypatch.setattr(remote_oauth, "post_form", _post)
    with capture_logs() as logs:
        good = await manager._test_token_validity("google_workspace", {"access_token": "good-secret"})
        bad = await manager._test_token_validity("google_workspace", {"access_token": "bad-secret"})
    assert good == (True, {"scope": "calendar", "expires_in": 100}) and bad == (False, None)
    assert sent == [("https://oauth.example/tokeninfo", {"access_token": "good-secret"}),
                    ("https://oauth.example/tokeninfo", {"access_token": "bad-secret"})]
    assert "secret" not in repr(logs)


async def test_refresh_if_due_refreshes_only_a_due_token_that_can_be(
        manager: OAuthManager, monkeypatch: pytest.MonkeyPatch) -> None:
    refreshed: List[str] = []

    async def _refresh(server_id: str, principal_id: Any, tenant_id: Any, project_id: Any, *,
                       emit_auth_updated: bool = True, only_if_due: bool = False) -> Dict[str, Any]:
        refreshed.append(f"{server_id}:{emit_auth_updated}")
        return {"access_token": "new"}

    monkeypatch.setattr(manager, "refresh_tokens", _refresh)
    key = _make_oauth_tokens_key("linear", "acme", "default", "ada")
    rows = manager.vault_client.rows  # type: ignore[attr-defined]
    assert await manager.refresh_if_due("linear", "ada", "acme", "default") == (None, False)
    rows[key] = {"access_token": "current", "refresh_token": "rt", "expires_at": "2999-01-01T00:00:00"}
    assert await manager.refresh_if_due("linear", "ada", "acme", "default") == (rows[key], False)
    rows[key] = {"access_token": "due", "expires_at": "2000-01-01T00:00:00"}
    assert await manager.refresh_if_due("linear", "ada", "acme", "default") == (rows[key], False)
    rows[key] = {"access_token": "due", "refresh_token": "rt", "expires_at": "2000-01-01T00:00:00"}
    assert await manager.refresh_if_due("linear", "ada", "acme", "default", emit_auth_updated=False) == \
        ({"access_token": "new"}, True)
    assert refreshed == ["linear:False"]


def test_connected_people_counts_each_person_once_and_names_no_one() -> None:
    from types import SimpleNamespace

    ids = [("acme", "oauth:tokens:org_linear:acme:default:ada"), ("acme", "oauth:tokens:org_linear:acme:alpha:ada"),
           ("acme", "oauth:tokens:org_linear:acme:default:bob"), ("acme", "oauth:tokens:notion:acme:default:cy"),
           ("acme", "oauth:tokens:linear:acme:default:dee"), ("acme", "mcp_server:linear:client")]
    vault = SimpleNamespace(record=SimpleNamespace(list_ids=lambda homes: ids))
    assert admin.connected_people(vault, "acme", "linear") == 2


# --- the status check of a sign-in whose access token is due ---

_SIGN_IN = {"auth_url": "https://accounts.example/auth", "token_url": "https://oauth.example/token",
            "tokeninfo_url": "https://oauth.example/tokeninfo", "scopes": ["calendar"]}


def _status_world(manager: OAuthManager, monkeypatch: pytest.MonkeyPatch, row: Dict[str, Any],
                  refresh: Any) -> Dict[str, List[Any]]:
    """A stored sign-in for ada, a provider that accepts only the token ``fresh``, and ``refresh`` as its answer
    to a refresh (a ``(status, tokens, text)`` or an exception to raise)."""
    from datetime import datetime, timedelta

    monkeypatch.setattr("motet.core.security.lockbox_services.sign_in",
                        lambda server_id, tenant_id=None: TemplateSignIn.model_construct(**_SIGN_IN))
    manager.vault_client.rows["oauth:client_credentials:zoom"] = {  # type: ignore[attr-defined]
        "client_id": "platform-client", "client_secret": "platform-secret"}
    due = (datetime.utcnow() - timedelta(hours=23)).isoformat()
    later = (datetime.utcnow() + timedelta(minutes=40)).isoformat()
    stored = {"access_token": "stale", "expires_at": due, **row}
    if stored["expires_at"] == "later":
        stored["expires_at"] = later
    manager.vault_client.rows[_make_oauth_tokens_key("zoom", "acme", "default", "ada")] = stored  # type: ignore[attr-defined]
    seen: Dict[str, List[Any]] = {"refresh": [], "checked": []}

    async def _token_request(record: Dict[str, Any], data: Dict[str, str]) -> Any:
        seen["refresh"].append(dict(data))
        if isinstance(refresh, BaseException):
            raise refresh
        return refresh

    async def _post(url: str, form: Dict[str, str], headers: Dict[str, str], *, session: Any = None) -> Any:
        seen["checked"].append(form["access_token"])
        if form["access_token"] == "fresh":
            return 200, b'{"scope": "calendar", "expires_in": 3599}'
        return 400, b'{"error": "invalid_token"}'

    monkeypatch.setattr(remote_oauth, "token_request", _token_request)
    monkeypatch.setattr(remote_oauth, "post_form", _post)
    return seen


def _row(manager: OAuthManager) -> Dict[str, Any]:
    return manager.vault_client.rows[_make_oauth_tokens_key("zoom", "acme", "default", "ada")]  # type: ignore[attr-defined]


async def test_a_due_token_is_refreshed_before_the_provider_is_asked_so_an_expired_one_is_not_a_dead_sign_in(
        manager: OAuthManager, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _status_world(manager, monkeypatch, {"refresh_token": "rt"},
                         (200, {"access_token": "fresh", "expires_in": 3600}, ""))
    status = await manager.get_oauth_status("zoom", "ada", "acme", "default")
    assert (status["authenticated"], status["needs_reauth"], status["validated"]) == (True, False, True)
    assert seen["refresh"] == [{"grant_type": "refresh_token", "refresh_token": "rt"}]
    assert seen["checked"] == ["fresh"]  # the stale token was never shown to the provider's check
    row = _row(manager)
    assert row["access_token"] == "fresh" and row["refresh_token"] == "rt" and not row.get("_needs_reauth")


async def test_a_refresh_the_provider_refuses_marks_the_sign_in(manager: OAuthManager,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    _status_world(manager, monkeypatch, {"refresh_token": "rt"}, (400, {}, '{"error": "invalid_grant"}'))
    status = await manager.get_oauth_status("zoom", "ada", "acme", "default")
    assert (status["authenticated"], status["needs_reauth"]) == (False, True)
    assert _row(manager)["_needs_reauth"] is True and _row(manager)["access_token"] == "stale"


@pytest.mark.parametrize("refresh", [(503, {}, "busy"), ConnectionError("no route")], ids=["5xx", "unreachable"])
async def test_a_refresh_that_gives_no_verdict_marks_nothing(manager: OAuthManager, monkeypatch: pytest.MonkeyPatch,
                                                             refresh: Any) -> None:
    from motet.core.security.oauth_manager import TokenValidationUnavailable

    seen = _status_world(manager, monkeypatch, {"refresh_token": "rt"}, refresh)
    with pytest.raises(TokenValidationUnavailable):
        await manager.get_oauth_status("zoom", "ada", "acme", "default")
    # The stale token is not handed to the check, which would reject it and mark a sign-in that may be fine.
    assert seen["checked"] == [] and not _row(manager).get("_needs_reauth")


async def test_an_expired_token_that_cannot_be_refreshed_and_a_current_one_the_provider_rejects_are_marked(
        manager: OAuthManager, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _status_world(manager, monkeypatch, {}, (200, {"access_token": "fresh"}, ""))  # no refresh token
    status = await manager.get_oauth_status("zoom", "ada", "acme", "default")
    assert status["needs_reauth"] is True and seen["refresh"] == [] and seen["checked"] == ["stale"]
    assert _row(manager)["_needs_reauth"] is True
    # A token that is not due is asked about as it is: the provider's rejection is about the sign-in.
    seen = _status_world(manager, monkeypatch, {"refresh_token": "rt", "expires_at": "later"},
                         (200, {"access_token": "fresh"}, ""))
    status = await manager.get_oauth_status("zoom", "ada", "acme", "default")
    assert status["needs_reauth"] is True and seen["refresh"] == [] and seen["checked"] == ["stale"]
    assert _row(manager)["_needs_reauth"] is True
    # A sign-in already marked is not refreshed by a look at it: the person refreshes or reconnects it.
    seen = _status_world(manager, monkeypatch, {"refresh_token": "rt", "_needs_reauth": True},
                         (200, {"access_token": "fresh"}, ""))
    await manager.get_oauth_status("zoom", "ada", "acme", "default")
    assert seen["refresh"] == []


# ------------------------------------------------------------------ GitHub's sign-in (a GitHub App)


GITHUB_ROW = "oauth:tokens:github:acme:_all:ada"


@pytest.fixture
def github_app(manager: OAuthManager, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """The shipped github template with the platform's GitHub App stored, and GitHub's answers as a test sets them."""
    from motet.core.security import lockbox
    from motet.core.security import lockbox_templates as templates

    templates.reload_templates(Path(__file__).resolve().parents[4] / "config" / "lockbox_templates.yaml")
    manager.vault_client.rows["oauth:client_credentials:github"] = {  # type: ignore[attr-defined]
        "client_id": "Iv23liTestClientId", "client_secret": "test-app-secret", "slug": "motet-test"}
    github: Dict[str, Any] = {"exchanges": [], "answers": [], "check": lockbox.CheckResult(
        outcome=lockbox.CHECK_OK, status=200, account="ada-lovelace"), "checked": [], "dropped": []}

    async def _token_request(record: Dict[str, Any], data: Dict[str, str]) -> Any:
        github["exchanges"].append({"record": record, "data": dict(data)})
        return github["answers"].pop(0)

    async def _run_check(template: Any, value: str, **_kw: Any) -> Any:
        github["checked"].append((template.id, value))
        return github["check"]

    class _Box:
        async def drop_token_row(self, entry: str, tenant: str, principal: str, project: Optional[str]) -> bool:
            github["dropped"].append((entry, tenant, principal, project))
            return True

    monkeypatch.setattr(remote_oauth, "token_request", _token_request)
    monkeypatch.setattr(lockbox, "run_check", _run_check)
    monkeypatch.setattr(lockbox, "get_lockbox", lambda: _Box())
    yield github
    templates.reload_templates()


def _github_answer(n: int) -> Tuple[int, Dict[str, Any], str]:
    return 200, {"access_token": f"ghu_{n}", "expires_in": 28800, "refresh_token": f"ghr_{n}",
                 "refresh_token_expires_in": 15897600, "scope": "", "token_type": "bearer"}, ""


async def test_a_github_sign_in_names_its_account_by_the_templates_check_and_replaces_a_pasted_token(
        manager: OAuthManager, github_app: Dict[str, Any]) -> None:
    redirect = manager.redirect_uri_for("github", "acme", BASE)
    assert redirect == f"{BASE}/api/v1/oauth/github/callback"
    url, state = await manager.initiate_oauth("github", redirect, principal_id="ada", tenant_id="acme",
                                              project_id="default")
    asked = parse_qs(urlsplit(url).query)
    assert url.startswith("https://github.com/login/oauth/authorize?")
    assert asked["client_id"] == ["Iv23liTestClientId"] and "scope" not in asked  # a GitHub App asks for none
    github_app["answers"].append(_github_answer(1))
    tokens, _state = await manager.complete_oauth("github", "code-1", state)
    assert github_app["exchanges"][0]["record"]["token_endpoint"] == "https://github.com/login/oauth/access_token"
    assert github_app["exchanges"][0]["record"]["client"]["client_secret"] == "test-app-secret"
    row = manager.vault_client.rows[GITHUB_ROW]  # type: ignore[attr-defined]
    assert (row["account"], row["scope"], row["refresh_token"]) == ("ada-lovelace", "", "ghr_1")
    assert github_app["checked"] == [("github", "ghu_1")]  # GET /user with the new token, as a pasted one is checked
    assert "client_secret" not in row and "client_id" not in row
    # An entry is one kind: the sign-in takes the place of a token pasted for every project.
    assert github_app["dropped"] == [("github", "acme", "ada", None)]


async def test_a_github_sign_in_is_checked_by_its_templates_request(manager: OAuthManager,
                                                                     github_app: Dict[str, Any]) -> None:
    from motet.core.security import lockbox
    from motet.core.security.oauth_manager import TokenValidationUnavailable

    tokens = {"access_token": "ghu_1", "refresh_token": "ghr_1"}
    assert await manager._test_token_validity("github", tokens) == (True, {"account": "ada-lovelace"})
    github_app["check"] = lockbox.CheckResult(outcome=lockbox.CHECK_REFUSED, status=401)
    assert await manager._test_token_validity("github", tokens) == (False, None)
    github_app["check"] = lockbox.CheckResult(outcome=lockbox.CHECK_INCONCLUSIVE, status=502, detail="HTTP 502")
    with pytest.raises(TokenValidationUnavailable):
        await manager._test_token_validity("github", tokens)
    assert await manager._account_name("github", tokens) == ""  # no verdict: no account, and no failure


async def test_a_github_refresh_stores_the_new_single_use_refresh_token(manager: OAuthManager,
                                                                        github_app: Dict[str, Any]) -> None:
    rows = manager.vault_client.rows  # type: ignore[attr-defined]
    await manager.store_tokens("github", {"access_token": "ghu_0", "refresh_token": "ghr_0", "account": "ada-lovelace",
                                          "expires_at": "2000-01-01T00:00:00"},
                               principal_id="ada", tenant_id="acme", project_id="_all")
    github_app["answers"].append(_github_answer(1))
    fresh, refreshed = await manager.refresh_if_due("github", "ada", "acme", "_all")
    assert refreshed and fresh["access_token"] == "ghu_1"
    assert github_app["exchanges"][0]["data"] == {"grant_type": "refresh_token", "refresh_token": "ghr_0"}
    assert (rows[GITHUB_ROW]["refresh_token"], rows[GITHUB_ROW]["account"]) == ("ghr_1", "ada-lovelace")
    # Not due any more: a caller that waited for the lock answers the stored tokens and spends nothing.
    again = await manager.refresh_tokens("github", "ada", "acme", "_all", only_if_due=True)
    assert again["access_token"] == "ghu_1" and len(github_app["exchanges"]) == 1
    lock = manager._refresh_lock_key("github", "ada", "acme", "_all")
    assert lock == "motet:auth:oauth_refresh_lock:acme:github:_all:ada"
    assert manager.lock_redis.get(lock) is None  # type: ignore[attr-defined]  # let go after the refresh


async def test_the_refresh_lock_is_taken_on_any_event_loop(manager: OAuthManager) -> None:
    """The lock never touches the async client, which belongs to the loop that first used it: a refresh on another
    loop (the keep-awake renewal's) still holds the lock."""

    class _OtherLoop:
        def __getattr__(self, name: str) -> Any:
            async def refused(*_a: Any, **_k: Any) -> Any:
                raise RuntimeError("got Future attached to a different loop")
            return refused

    manager.redis_client = _OtherLoop()  # type: ignore[assignment]
    key = manager._refresh_lock_key("github", "ada", "acme", "_all")
    held = await manager._take_refresh_lock(key)
    assert held and manager.lock_redis.get(key) == held  # type: ignore[attr-defined]
    await manager._release_refresh_lock(key, held)
    assert manager.lock_redis.get(key) is None  # type: ignore[attr-defined]


async def test_a_refusal_in_a_200_answer_needs_reconnect_unless_another_caller_refreshed_first(
        manager: OAuthManager, github_app: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    rows = manager.vault_client.rows  # type: ignore[attr-defined]
    due = {"access_token": "ghu_0", "refresh_token": "ghr_0", "expires_at": "2000-01-01T00:00:00"}
    await manager.store_tokens("github", due, principal_id="ada", tenant_id="acme", project_id="_all")
    refused = (200, {"error": "bad_refresh_token", "error_description": "The refresh token passed is incorrect"},
               '{"error": "bad_refresh_token"}')
    # Another process spent ghr_0 while this one's request was on its way: its new row stands, unmarked.
    later = {"access_token": "ghu_9", "refresh_token": "ghr_9", "expires_at": "2999-01-01T00:00:00"}

    async def _spent(record: Dict[str, Any], data: Dict[str, str]) -> Any:
        await manager.store_tokens("github", later, principal_id="ada", tenant_id="acme", project_id="_all")
        return refused

    monkeypatch.setattr(remote_oauth, "token_request", _spent)
    stood = await manager.refresh_tokens("github", "ada", "acme", "_all")
    assert stood["access_token"] == "ghu_9" and not rows[GITHUB_ROW].get("_needs_reauth")
    # A refusal of the refresh token the row holds: the person signs in again.
    github_app["answers"].append(refused)
    monkeypatch.setattr(remote_oauth, "token_request", lambda record, data: _answer(github_app))
    with pytest.raises(ValueError, match="bad_refresh_token"):
        await manager.refresh_tokens("github", "ada", "acme", "_all")
    assert rows[GITHUB_ROW]["_needs_reauth"] is True and rows[GITHUB_ROW]["access_token"] == "ghu_9"


async def _answer(github_app: Dict[str, Any]) -> Any:
    return github_app["answers"].pop(0)


async def test_refreshes_of_one_sign_in_take_turns(manager: OAuthManager, github_app: Dict[str, Any],
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Two refreshes that find a token due at once spend its refresh token once: the second waits, then reads."""
    import asyncio

    monkeypatch.setattr("motet.core.security.oauth_manager.REFRESH_LOCK_WAIT_SECONDS", 5.0)
    due = {"access_token": "ghu_0", "refresh_token": "ghr_0", "expires_at": "2000-01-01T00:00:00"}
    await manager.store_tokens("github", due, principal_id="ada", tenant_id="acme", project_id="_all")
    started = asyncio.Event()
    finish = asyncio.Event()

    async def _slow(record: Dict[str, Any], data: Dict[str, str]) -> Any:
        github_app["exchanges"].append(data)
        started.set()
        await finish.wait()
        return _github_answer(len(github_app["exchanges"]))

    monkeypatch.setattr(remote_oauth, "token_request", _slow)
    first = asyncio.create_task(manager.refresh_if_due("github", "ada", "acme", "_all"))
    await started.wait()
    second = asyncio.create_task(manager.refresh_if_due("github", "ada", "acme", "_all"))
    await asyncio.sleep(0.3)
    finish.set()
    (one, _), (two, _) = await asyncio.gather(first, second)
    assert len(github_app["exchanges"]) == 1 and one["access_token"] == two["access_token"] == "ghu_1"


async def test_a_refresh_goes_ahead_when_the_lock_cannot_be_had(manager: OAuthManager, github_app: Dict[str, Any],
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    async def _down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey unreachable")

    monkeypatch.setattr(manager.redis_client, "set", _down)
    await manager.store_tokens("github", {"access_token": "ghu_0", "refresh_token": "ghr_0"},
                               principal_id="ada", tenant_id="acme", project_id="_all")
    github_app["answers"].append(_github_answer(1))
    assert (await manager.refresh_tokens("github", "ada", "acme", "_all"))["access_token"] == "ghu_1"
