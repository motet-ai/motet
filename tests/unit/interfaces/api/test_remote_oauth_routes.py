"""
Motet - Remote MCP Server OAuth Route Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    The routes a remote MCP server's sign-in adds: ``POST
    /api/v1/vault/oauth-refresh`` refreshes a user's token only for the
    tenant's worker seats, under the call's user grant, and only when
    the token is due, never answering with the token; ``GET
    /api/v1/oauth/callback`` shows the error page when the authorization
    server refused and completes with the state's server otherwise, and
    records that the person allowed that server in that project (a lockbox
    use record); the connection routes (list, status, revoke) are not part
    of ``/api/v1/oauth``;
    ``GET /api/v1/oauth/client-metadata.json`` is a public client whose id
    is its own public URL.

Dependencies:
    - fastapi.testclient on bare apps with the vault and OAuth routers
    - motet.interfaces.api.v1.vault, motet.interfaces.api.v1.oauth: the routes under test

Usage:
    pytest tests/unit/interfaces/api/test_remote_oauth_routes.py -q

Notes:
    - The OAuth manager is a stand-in; its sign-in is tested in
      tests/unit/core/mcp/test_remote_oauth.py.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.security.oauth_manager import OAuthManager
from motet.core.types import Principal
from motet.interfaces.api.v1 import oauth as oauth_api
from motet.interfaces.api.v1 import vault as vault_api

pytestmark = pytest.mark.unit

DUE = "2000-01-01T00:00:00"
LATER = "2999-01-01T00:00:00"


class _OAuth:
    def __init__(self, expires_at: str, fail: bool = False) -> None:
        self.expires_at, self.fail = expires_at, fail
        self.refreshed: List[Dict[str, Any]] = []
        self.completed: List[Dict[str, Any]] = []

    async def get_tokens(self, server_id, principal_id, tenant_id, project_id) -> Optional[Dict[str, Any]]:
        return {"access_token": "at-secret", "refresh_token": "rt", "expires_at": self.expires_at}

    async def refresh_tokens(self, server_id, principal_id, tenant_id, project_id, emit_auth_updated=True,
                             only_if_due=False):
        if self.fail:
            raise ValueError("Token refresh failed: invalid_grant")
        self.refreshed.append({"server_id": server_id, "principal_id": principal_id, "tenant_id": tenant_id,
                               "emit": emit_auth_updated})
        return {"access_token": "at-new-secret", "expires_at": LATER}

    refresh_if_due = OAuthManager.refresh_if_due

    async def complete_oauth(self, server_id, code, state, issuer=None, *, binder=None, confirmed_by=None,
                             callback_tenant=None):
        self.completed.append({"server_id": server_id, "code": code, "issuer": issuer})
        return {"access_token": "x"}, {"server_id": "linear", "principal_id": "ada", "tenant_id": "acme",
                                       "project_id": "default"}


def _lease(role: str) -> Principal:
    return Principal(id=f"seat-{role}", roles=[], tenant_id="acme",
                     claims={"seat_role": role, "seat_id": f"{role}_1", "lease_hash": "h"})


def _vault_client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(vault_api.router)
    app.dependency_overrides[vault_api._get_seat_lease_principal] = lambda: principal
    return TestClient(app)


@pytest.fixture
def grants(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def check(header, **kw):
        seen.append({"header": header, **kw})
        return None if header == "grant-for-ada" else "the grant does not name this principal"

    monkeypatch.setattr("motet.core.security.user_grant_check.check_resolve_grant", check)
    return seen


def _refresh(principal: Principal, grant: str = "grant-for-ada") -> Any:
    from motet.core.security.user_grant_token import USER_GRANT_HEADER

    return _vault_client(principal).post("/api/v1/vault/oauth-refresh", headers={USER_GRANT_HEADER: grant},
                                         json={"server_id": "linear", "principal_id": "ada", "project_id": "default"})


def test_only_a_worker_seat_has_a_token_refreshed(monkeypatch: pytest.MonkeyPatch,
                                                            grants: List[Dict[str, Any]]) -> None:
    oauth = _OAuth(DUE)
    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: oauth)
    for role in ("manager", "bundle"):
        refused = _refresh(_lease(role))
        assert refused.status_code == 403 and refused.json()["detail"] == "Only a worker seat has OAuth tokens refreshed"
    assert _refresh(_lease("worker"), grant="someone-else").status_code == 403
    assert grants[-1]["credential_key"] == "oauth:tokens:linear:acme:default:ada"
    assert oauth.refreshed == []
    got = _refresh(_lease("worker"))
    assert got.status_code == 200 and got.json() == {"ok": True, "refreshed": True, "expires_at": LATER,
                                                    "error_message": None}
    assert oauth.refreshed == [{"server_id": "linear", "principal_id": "ada", "tenant_id": "acme", "emit": False}]
    assert "secret" not in got.text


def test_a_current_token_is_not_refreshed_and_a_refused_one_says_why(monkeypatch: pytest.MonkeyPatch,
                                                                     grants: List[Dict[str, Any]]) -> None:
    oauth = _OAuth(LATER)
    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: oauth)
    got = _refresh(_lease("worker"))
    assert got.json()["refreshed"] is True and oauth.refreshed == []
    oauth = _OAuth(DUE, fail=True)
    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: oauth)
    got = _refresh(_lease("worker"))
    assert got.status_code == 200 and got.json()["ok"] is False and "invalid_grant" in got.json()["error_message"]


def _oauth_client() -> TestClient:
    app = FastAPI()
    app.include_router(oauth_api.router)
    return TestClient(app)


def test_the_remote_callback_completes_with_the_states_server_or_shows_the_refusal(
        monkeypatch: pytest.MonkeyPatch) -> None:
    oauth = _OAuth(LATER)
    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: oauth)
    got = _oauth_client().get("/api/v1/oauth/callback", params={"state": "s1", "error": "access_denied",
                                                                "error_description": "The user said no"})
    assert got.status_code == 400 and "The user said no" in got.text and oauth.completed == []
    got = _oauth_client().get("/api/v1/oauth/callback", params={"state": "s1", "code": "c1",
                                                                "iss": "https://auth.linear.app"})
    assert got.status_code == 200, got.text
    assert oauth.completed == [{"server_id": None, "code": "c1", "issuer": "https://auth.linear.app"}]


@pytest.mark.parametrize("raised, shown", [
    # The provider refused the code: one sentence, none of what it answered.
    ("refused", "GitHub did not accept the sign-in, so nothing was saved. Close this window and sign in again."),
    # Anything the flow did not word: the plain sentence, never the exception's text.
    ("internal", "The sign-in could not be completed, so nothing was saved. Close this window and try again."),
    # A plain ValueError names a vault key or a state field: the log's, not the page's.
    ("plain", "The sign-in could not be completed, so nothing was saved. Close this window and try again."),
    # A refusal worded for the person is shown as written.
    ("worded", "This sign-in came back to another address than its own, so nothing was saved."),
])
def test_the_failure_page_says_one_plain_sentence_and_never_the_providers_answer(
        monkeypatch: pytest.MonkeyPatch, raised: str, shown: str) -> None:
    from motet.core.security.oauth_manager import SignInWords, TokenExchangeRefused

    answer = '{"error":"bad_verification_code","error_description":"The code passed is incorrect or expired."}'

    async def fail(*_a: Any, **_k: Any) -> Any:
        if raised == "refused":
            raise TokenExchangeRefused("github", "GitHub")
        if raised == "plain":
            raise ValueError("No client credentials in vault for: github. Expected key: oauth:client_credentials:"
                             f"github 10.0.0.5 {answer}")
        if raised == "worded":
            raise SignInWords("This sign-in came back to another address than its own, so nothing was saved.")
        raise ConnectionError(f"valkey at 10.0.0.5:6379 said {answer}")

    oauth = _OAuth(LATER)
    oauth.complete_oauth = fail  # type: ignore[assignment]
    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: oauth)
    got = _oauth_client().get("/api/v1/oauth/callback", params={"state": "s1", "code": "c1"})
    assert got.status_code == 400
    assert shown in got.text
    assert "bad_verification_code" not in got.text and "10.0.0.5" not in got.text
    assert "oauth:client_credentials" not in got.text


def test_the_client_metadata_document_names_its_own_public_url() -> None:
    got = _oauth_client().get("/api/v1/oauth/client-metadata.json",
                              headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "motet.example.com"})
    assert got.status_code == 200
    assert got.json() == {
        "client_id": "https://motet.example.com/api/v1/oauth/client-metadata.json", "client_name": "Motet",
        "redirect_uris": ["https://motet.example.com/api/v1/oauth/callback"],
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "token_endpoint_auth_method": "none"}


def test_the_callback_records_that_the_person_allowed_the_server_they_signed_in_to(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security import lockbox_uses
    from tests.fixtures.memory_redis import MemoryRedis

    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: redis)
    oauth = _OAuth(LATER)
    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: oauth)
    got = _oauth_client().get("/api/v1/oauth/callback", params={"state": "s1", "code": "c1"})
    assert got.status_code == 200, got.text
    # The state named linear, ada, acme and the project default: that server, in that project, for that person.
    assert lockbox_uses.allowed("acme", "linear", "default", "ada", "mcp:linear")
    assert not lockbox_uses.allowed("acme", "linear", "research", "ada", "mcp:linear")
    assert [u["consumer"] for u in lockbox_uses.uses_of("acme", "linear", "ada")] == ["mcp:linear"]

    def _down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey is down")

    monkeypatch.setattr("motet.core.security.lockbox_uses.set_use", _down)
    got = _oauth_client().get("/api/v1/oauth/callback", params={"state": "s2", "code": "c2"})
    assert got.status_code == 200, got.text  # the sign-in stands; its own server is allowed by the sign-in itself


def test_a_sign_in_is_for_every_project_or_this_one_and_a_refresh_renews_the_one_in_use(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.interfaces.api.shared.auth import get_current_principal

    started: List[Dict[str, Any]] = []
    refreshed: List[Any] = []

    class _SignIn:
        def redirect_uri_for(self, server_id: str, tenant_id: str, base_url: str) -> str:
            return f"{base_url}/api/v1/oauth/callback"

        async def initiate_oauth(self, **kwargs: Any) -> Any:
            started.append(kwargs)
            return "https://auth.example/authorize?state=s1", "s1"

        def sign_in_project(self, server_id: str, principal_id: str, tenant_id: str, project_id: str) -> str:
            return "_all"  # this project has none of its own: the one for every project

        async def refresh_tokens(self, **kwargs: Any) -> Dict[str, Any]:
            refreshed.append(kwargs["project_id"])
            return {"access_token": "at-new-secret", "expires_at": LATER}

    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: _SignIn())
    app = FastAPI()
    app.include_router(oauth_api.router)
    app.dependency_overrides[get_current_principal] = lambda: Principal(id="ada", roles=["user"], tenant_id="acme",
                                                                         project_id="research")
    client = TestClient(app)
    assert client.post("/api/v1/oauth/linear/initiate").status_code == 200
    assert client.post("/api/v1/oauth/linear/initiate", params={"every_project": "false"}).status_code == 200
    assert client.post("/api/v1/oauth/linear/initiate", params={"every_project": "true"}).status_code == 200
    assert [(s["project_id"], s["every_project"]) for s in started] == [
        ("research", None), ("research", False), ("research", True)]
    got = client.post("/api/v1/oauth/linear/refresh")
    assert got.status_code == 200 and refreshed == ["_all"] and "secret" not in got.text


def test_the_connection_routes_are_the_lockboxs_now() -> None:
    client = _oauth_client()
    paths = {(sorted(route.methods)[0], route.path) for route in oauth_api.router.routes}
    assert not any(path.endswith(("/connections", "/status", "/revoke")) for _method, path in paths)
    assert ("POST", "/api/v1/oauth/{provider}/refresh") in paths and ("POST", "/api/v1/oauth/{provider}/initiate") in paths
    assert client.delete("/api/v1/oauth/linear/revoke").status_code == 404
    assert client.get("/api/v1/oauth/linear/status").status_code == 404
    for gone in ("OAuthConnection", "OAuthConnectionsResponse", "OAuthStatusResponse", "OAuthRevokeResponse"):
        assert not hasattr(oauth_api, gone)
