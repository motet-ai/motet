"""
Motet - Token refresh and OAuth popup authentication tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-15

Description:
    Pins three rules on the paths that take a credential outside the
    normal header check:

    - ``POST /api/v1/auth/refresh`` takes a refresh handle, never an
      access token: the browser's ``motet_refresh`` cookie (HttpOnly,
      Secure, SameSite=Strict, path ``/api/v1/auth/refresh``) or the CLI's
      ``refresh_handle``. Each renewal rotates the handle; the replaced one
      works for a few seconds, and after that it ends the sign-in (every
      session of that identity-provider ``sid``, and the provider's own).
      An identity provider that refuses the refresh ends the session (401);
      a stored session that does not open answers 500 ``record_unreadable``.
      Refresh needs no organization.
    - Logout needs a live access token and ends every refresh session of
      its ``sid`` (another browser's stays), clearing the cookie.
    - The OAuth callback verifies the token and reads the person; without
      any organization the login fails and nothing is stored. Login asks
      for every membership (``organization:*``). A browser app's sign-in
      gets the refresh cookie; a sign-in for another page gets none.
    - A callback with an unknown or expired state never exchanges its code;
      it restarts sign-in at ``/api/v1/auth/login`` with the stored
      same-origin redirect, and a second bad state right after shows the
      error page instead of looping.
    - Every browser login stores an app storage prefix (none given and no
      redirect means ``motet``, the sign-in Chat Explorer and Manage share), and the callback page writes tokens
      only under it; a sign-in for another page (the CLI manual page)
      stores none.
    - The failed-authentication limiter counts forged, subjectless and
      unreadable tokens (429 past the limit) but not an expired token whose
      signature verifies: that is 401 ``token expired``, every time, so a
      client retrying it is never locked out.
    - A seat lease (``sl_``) is not a failed authentication: the
      request-tracing middleware's ``extract_principal`` records none for
      it, its own route still answers, and a JWT route refuses it with an
      uncounted 401.
    - The MCP OAuth popup (``GET /api/v1/oauth/{provider}/initiate``) reads
      no credential from its URL. With a one-time ticket it answers a page
      that asks the page that opened it for the ticket's verifier;
      ``POST /popup-start`` starts the sign-in only with that verifier, as
      the person the ticket was minted for and under their rules.
    - A device sign-in (``/device``, ``/device/token``) sends the provider
      the CLI's PKCE challenge, then its verifier with each poll (a call
      without one is refused before the provider is asked). It hands out the
      provider's code at the browser's address, passes the provider's
      not-yet answers on, and once finished starts the CLI's sign-in
      session; a sign-in without an organization is refused.
    - A motet login (``cli_port`` + ``cli_code_challenge``) gets a 303
      to ``http://127.0.0.1:<port>/callback`` with a one-time code, never
      the token; ``POST /cli-token`` redeems it once, only with the
      verifier, and half or malformed CLI parameters are refused.

Dependencies:
    - cryptography: an RSA key pair for signing test JWTs
    - PyJWT: token encoding
    - fastapi TestClient: the popup, callback and refresh routes
    - tests.fixtures.memory_redis: in-memory Redis behind the auth routes

Usage:
    pytest tests/unit/interfaces/api/test_refresh_and_popup_auth.py -q

Notes:
    - JWT verification uses a static public key (``MOTET_JWT_PUBLIC_KEY_PEM``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

import httpx

from motet.core.distributed.tenant_keys import product_key
from motet.core.security.platform_seal import SealError, is_sealed, open_sealed, seal
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

MASTER_KEY = "unit-test-master-key-0123456789abcdef"


def _keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    return key, pem


@pytest.fixture
def signing(monkeypatch, memory_records):
    """A trusted key the API verifies with, and an attacker's key it does not."""
    for tenant in ("acme", "platform"):
        memory_records["tenant"].seed(tenant)
    trusted, pem = _keypair()
    attacker, _ = _keypair()
    monkeypatch.setenv("MOTET_JWT_PUBLIC_KEY_PEM", pem)
    monkeypatch.setenv("MOTET_JWT_JWKS_URL", "")
    monkeypatch.setenv("MOTET_JWT_ISSUER", "")
    monkeypatch.setenv("MOTET_JWT_AUDIENCE", "")
    monkeypatch.setenv("MOTET_JWT_ALG_ALLOWLIST", "RS256")
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "false")
    monkeypatch.setenv("MOTET_API_KEY", "the-configured-key")
    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", MASTER_KEY)
    return trusted, attacker


def _token(key, *, sub: str = "user-123", exp_offset: int = 3600, tid: str | None = "acme",
           sid: str | None = "sid-1", organizations: tuple = ()) -> str:
    now = int(time.time())
    claims = {"sub": sub, "iat": now - 60, "exp": now + exp_offset}
    if tid and not organizations:
        claims["tid"] = tid
    if organizations:
        claims["organization"] = {org: {"id": f"{org}-id", "displayName": [org.title()]} for org in organizations}
    if sid:
        claims["sid"] = sid
    return jwt.encode(claims, key, algorithm="RS256")


class _TokenEndpoint:
    """Stands in for httpx.AsyncClient; every POST answers *payload*."""

    payload: dict = {}
    calls: list = []
    status: int = 200

    def __init__(self, *_a, **_k) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def post(self, url, data=None, headers=None, timeout=None):
        type(self).calls.append({"url": url, **(data or {})})
        if url.endswith("/logout"):
            return httpx.Response(204, request=httpx.Request("POST", url))
        return httpx.Response(type(self).status, json=type(self).payload, request=httpx.Request("POST", url))


@pytest.fixture
def auth_app(signing, monkeypatch):
    """The auth router over an in-memory Redis and a fake Keycloak token endpoint."""
    from motet.interfaces.api.v1 import auth as auth_api

    redis = MemoryRedis()
    monkeypatch.setattr(auth_api, "get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr(auth_api.httpx, "AsyncClient", _TokenEndpoint)
    _TokenEndpoint.calls = []
    _TokenEndpoint.status = 200
    from motet.interfaces.api.shared.errors import register_error_handlers

    app = FastAPI()
    app.include_router(auth_api.router)
    register_error_handlers(app)
    return TestClient(app), redis, signing[0]


def _request(bearer: str) -> Request:
    return Request({
        "type": "http", "method": "POST", "path": "/api/v1/auth/refresh", "raw_path": b"/", "query_string": b"",
        "headers": [(b"authorization", f"Bearer {bearer}".encode())], "client": ("127.0.0.1", 0),
        "server": ("test", 80), "scheme": "http",
    })


# --- platform seal ---

def test_seal_round_trips_and_binds_purpose_and_principal(monkeypatch) -> None:
    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", MASTER_KEY)
    sealed = seal("refresh-abc", purpose="auth.refresh_token", binding="user-1")
    assert is_sealed(sealed) and "refresh-abc" not in sealed
    assert open_sealed(sealed, purpose="auth.refresh_token", binding="user-1") == "refresh-abc"
    for purpose, binding in (("auth.refresh_token", "user-2"), ("other", "user-1")):
        with pytest.raises(SealError):
            open_sealed(sealed, purpose=purpose, binding=binding)
    tampered = sealed[:-4] + ("AAAA" if not sealed.endswith("AAAA") else "BBBB")
    with pytest.raises(SealError):
        open_sealed(tampered, purpose="auth.refresh_token", binding="user-1")
    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", "a-different-master-key")
    with pytest.raises(SealError):
        open_sealed(sealed, purpose="auth.refresh_token", binding="user-1")
    monkeypatch.delenv("MOTET_VAULT_MASTER_KEY")
    with pytest.raises(SealError):
        seal("x", purpose="auth.refresh_token", binding="user-1")


def _kc(refresh_token: str = "rt-next", access: str = "new-at") -> dict:
    """A Keycloak token answer."""
    return {"access_token": access, "id_token": "new-id", "refresh_token": refresh_token,
            "expires_in": 300, "refresh_expires_in": 1800}


def _sign_in(redis: MemoryRedis, *, sid: str | None = "sid-1", rt: str = "rt-1") -> str:
    from motet.core.security import sign_in_sessions

    return sign_in_sessions.start(redis, "user-123", sid, rt, ttl_seconds=1800)


def _cookie(handle: str) -> dict:
    return {"Cookie": f"motet_refresh={handle}"}


def _set_cookie(resp) -> str:
    return "; ".join(v for k, v in resp.headers.multi_items() if k.lower() == "set-cookie")


def _cookie_handle(resp) -> str:
    for part in _set_cookie(resp).split(";"):
        part = part.strip()
        if part.startswith("motet_refresh="):
            return part[len("motet_refresh="):].strip('"')
    return ""


def test_a_browser_refreshes_with_its_cookie_and_gets_the_next_one(auth_app) -> None:
    client, redis, _trusted = auth_app
    handle = _sign_in(redis)
    _TokenEndpoint.payload = _kc()
    resp = client.post("/api/v1/auth/refresh", headers=_cookie(handle))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["access_token"] == "new-at" and body["id_token"] == "new-id" and body["expires_in"] == 300
    assert "refresh_handle" not in body  # the browser's handle stays in the HttpOnly cookie
    assert _TokenEndpoint.calls[-1]["refresh_token"] == "rt-1"
    cookie = _set_cookie(resp)
    for attribute in ("HttpOnly", "Secure", "SameSite=strict", "Path=/api/v1/auth/refresh", "Max-Age=1800"):
        assert attribute.lower() in cookie.lower(), cookie
    following = _cookie_handle(resp)
    assert following and following != handle
    # The next renewal uses the rotated refresh token and the new handle.
    _TokenEndpoint.payload = _kc("rt-3")
    assert client.post("/api/v1/auth/refresh", headers=_cookie(following)).status_code == 200
    assert _TokenEndpoint.calls[-1]["refresh_token"] == "rt-next"


def test_the_cli_refreshes_with_its_handle_in_the_body(auth_app) -> None:
    client, redis, _trusted = auth_app
    handle = _sign_in(redis)
    _TokenEndpoint.payload = _kc()
    resp = client.post("/api/v1/auth/refresh", json={"refresh_handle": handle})
    assert resp.status_code == 200, resp.text
    following = resp.json()["refresh_handle"]
    assert following.startswith("mr_") and following != handle
    assert "motet_refresh" not in _set_cookie(resp)


def test_an_access_token_is_not_a_refresh_credential(auth_app) -> None:
    client, redis, trusted = auth_app
    _sign_in(redis)
    for bearer in (_token(trusted), _token(trusted, exp_offset=-600)):
        resp = client.post("/api/v1/auth/refresh", headers={"Authorization": f"Bearer {bearer}"})
        assert resp.status_code == 401
    assert _TokenEndpoint.calls == []


@pytest.mark.parametrize("handle", ["", "garbage", "mr_" + "0" * 32 + "." + "x" * 43, "mr_short.x"])
def test_an_unknown_or_malformed_handle_is_refused(auth_app, handle) -> None:
    client, _redis, _ = auth_app
    resp = client.post("/api/v1/auth/refresh", headers=_cookie(handle) if handle else {})
    assert resp.status_code == 401
    assert _TokenEndpoint.calls == []


def test_a_reused_handle_ends_the_sign_in_here_and_at_the_identity_provider(auth_app, monkeypatch) -> None:
    from motet.core.security import sign_in_sessions

    client, redis, _trusted = auth_app
    stolen = _sign_in(redis)
    _TokenEndpoint.payload = _kc()
    legit = _cookie_handle(client.post("/api/v1/auth/refresh", headers=_cookie(stolen)))
    # Past the grace for the handle it replaced, the copy is presented.
    monkeypatch.setattr(sign_in_sessions, "REUSE_GRACE_SECONDS", -1)
    resp = client.post("/api/v1/auth/refresh", headers=_cookie(stolen))
    assert resp.status_code == 401 and "used twice" in resp.json()["detail"]
    assert "max-age=0" in _set_cookie(resp).lower()
    logout = _TokenEndpoint.calls[-1]
    assert logout["url"].endswith("/protocol/openid-connect/logout") and logout["refresh_token"] == "rt-next"
    # The live handle is ended with it.
    assert client.post("/api/v1/auth/refresh", headers=_cookie(legit)).status_code == 401
    assert not [k for k in redis.scan_iter("*") if ":auth:sign_in" in k]


def test_the_replaced_handle_still_renews_within_the_grace(auth_app, monkeypatch) -> None:
    from motet.core.security import sign_in_sessions

    client, redis, _trusted = auth_app
    first = _sign_in(redis)
    _TokenEndpoint.payload = _kc()
    second = _cookie_handle(client.post("/api/v1/auth/refresh", headers=_cookie(first)))
    # The answer carrying ``second`` was lost: the browser sends ``first`` again at once.
    _TokenEndpoint.payload = _kc("rt-3")
    again = client.post("/api/v1/auth/refresh", headers=_cookie(first))
    assert again.status_code == 200
    third = _cookie_handle(again)
    assert third not in (first, second)
    # Past the grace, ``second`` (replaced by ``third``) is reuse and ends the sign-in.
    monkeypatch.setattr(sign_in_sessions, "REUSE_GRACE_SECONDS", -1)
    assert client.post("/api/v1/auth/refresh", headers=_cookie(second)).status_code == 401
    assert client.post("/api/v1/auth/refresh", headers=_cookie(third)).status_code == 401


def test_a_refused_refresh_at_the_identity_provider_ends_the_session(auth_app) -> None:
    client, redis, _trusted = auth_app
    handle = _sign_in(redis)
    _TokenEndpoint.status = 400
    _TokenEndpoint.payload = {"error": "invalid_grant", "error_description": "Session not active"}
    resp = client.post("/api/v1/auth/refresh", headers=_cookie(handle))
    assert resp.status_code == 401
    assert "max-age=0" in _set_cookie(resp).lower()
    assert not [k for k in redis.scan_iter("*") if ":auth:sign_in:" in k]


def test_an_identity_provider_failure_is_not_an_ended_sign_in(auth_app) -> None:
    client, redis, _trusted = auth_app
    handle = _sign_in(redis)
    _TokenEndpoint.status = 503
    resp = client.post("/api/v1/auth/refresh", headers=_cookie(handle))
    assert resp.status_code == 502
    _TokenEndpoint.status = 200
    _TokenEndpoint.payload = _kc()
    assert client.post("/api/v1/auth/refresh", headers=_cookie(handle)).status_code == 200


def test_a_stored_session_that_does_not_open_is_record_unreadable(auth_app) -> None:
    from motet.core.security import sign_in_sessions

    client, redis, _trusted = auth_app
    handle = _sign_in(redis)
    session, _secret = sign_in_sessions.parse_handle(handle)
    key = product_key(f"auth:sign_in:{session}")
    record = json.loads(redis.get(key))
    record["refresh_token"] = seal("rt-x", purpose="auth.refresh_token", binding="another-session")
    redis.setex(key, 600, json.dumps(record))
    resp = client.post("/api/v1/auth/refresh", headers=_cookie(handle))
    assert resp.status_code == 500 and resp.json()["code"] == "record_unreadable"
    assert redis.get(key) is not None and _TokenEndpoint.calls == []


def test_logout_ends_its_sids_sessions_only_and_needs_a_live_token(auth_app) -> None:
    client, redis, trusted = auth_app
    browser = _sign_in(redis)
    cli = _sign_in(redis)  # a CLI signed in through the same browser session
    other = _sign_in(redis, sid="sid-2")
    expired = {"Authorization": f"Bearer {_token(trusted, exp_offset=-600)}"}
    assert client.get("/api/v1/auth/logout", headers=expired).status_code == 401
    resp = client.get("/api/v1/auth/logout",
                      headers={"Authorization": f"Bearer {_token(trusted, organizations=('acme', 'demo-org'))}"})
    assert resp.status_code == 200
    assert "max-age=0" in _set_cookie(resp).lower()
    _TokenEndpoint.payload = _kc()
    assert client.post("/api/v1/auth/refresh", headers=_cookie(browser)).status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_handle": cli}).status_code == 401
    assert client.post("/api/v1/auth/refresh", headers=_cookie(other)).status_code == 200


def test_logout_with_an_api_key_authenticates_and_clears_nothing(auth_app) -> None:
    client, redis, _trusted = auth_app
    handle = _sign_in(redis)
    ok = client.get("/api/v1/auth/logout", headers={"X-API-Key": "the-configured-key"})
    assert ok.status_code == 200 and ok.json()["status"] == "success"
    _TokenEndpoint.payload = _kc()
    assert client.post("/api/v1/auth/refresh", headers=_cookie(handle)).status_code == 200
    assert client.get("/api/v1/auth/logout", headers={"X-API-Key": "wrong"}).status_code == 401


def test_login_asks_for_every_membership(auth_app, monkeypatch) -> None:
    from urllib.parse import parse_qs, urlsplit

    client, _redis, _trusted = auth_app
    monkeypatch.setenv("MOTET_JWT_JWKS_URL", "http://keycloak:8080/realms/motet/protocol/openid-connect/certs")
    resp = client.get("/api/v1/auth/login?redirect_uri=/chat", follow_redirects=False)
    assert resp.status_code in (302, 307), resp.text
    assert parse_qs(urlsplit(resp.headers["location"]).query)["scope"] == ["openid profile email organization:*"]


# --- /auth/callback ---

def _start_state(redis: MemoryRedis, state: str = "st-1") -> str:
    redis.setex(product_key(f"auth:oauth_state:{state}"), 600, "verifier")
    return state


@pytest.mark.parametrize("organizations", [(), ("acme", "demo-org")])
def test_a_browser_app_callback_starts_a_sign_in_and_sets_the_cookie(auth_app, organizations) -> None:
    client, redis, trusted = auth_app
    redis.setex(product_key("auth:oauth_storage_prefix:st-1"), 86400, "motet")
    _TokenEndpoint.payload = {**_kc("rt-login", _token(trusted, organizations=organizations))}
    resp = client.get(f"/api/v1/auth/callback?code=c&state={_start_state(redis)}")
    assert resp.status_code == 200
    handle = _cookie_handle(resp)
    assert handle.startswith("mr_") and handle not in resp.text
    assert "rt-login" not in json.dumps({k: redis.get(k) for k in redis.scan_iter("*")})  # sealed at rest
    _TokenEndpoint.payload = _kc()
    assert client.post("/api/v1/auth/refresh", headers=_cookie(handle)).status_code == 200
    assert _TokenEndpoint.calls[-1]["refresh_token"] == "rt-login"


def test_callback_fails_login_without_a_tenant_claim_or_a_verified_token(auth_app, signing) -> None:
    client, redis, trusted = auth_app
    _, attacker = signing
    for access_token in (_token(trusted, tid=None), _token(attacker)):
        _TokenEndpoint.payload = {"access_token": access_token, "refresh_token": "rt-login"}
        resp = client.get(f"/api/v1/auth/callback?code=c&state={_start_state(redis)}")
        assert resp.status_code == 401
        assert access_token not in resp.text
    assert not [k for k in redis.scan_iter("*") if ":auth:sign_in" in k]


def _login_cookie(resp) -> str:
    return resp.headers.get("set-cookie", "")


def test_callback_with_an_expired_state_restarts_sign_in_where_it_began(auth_app) -> None:
    client, redis, _ = auth_app
    # The state expired; the redirect stored beside it outlives it.
    redis.setex(product_key("auth:oauth_redirect:old"), 86400, "/manage/workers?tab=1")
    redis.setex(product_key("auth:oauth_storage_prefix:old"), 86400, "motet")
    resp = client.get("/api/v1/auth/callback?code=c&state=old", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/api/v1/auth/login?redirect_uri=%2Fmanage%2Fworkers%3Ftab%3D1"
    assert "motet_login_restart=1" in _login_cookie(resp)
    assert _TokenEndpoint.calls == []  # the code is never exchanged
    assert redis.get(product_key("auth:oauth_redirect:old")) is None
    assert redis.get(product_key("auth:oauth_storage_prefix:old")) is None


def test_callback_with_an_unknown_state_restarts_sign_in_with_the_default_redirect(auth_app) -> None:
    client, _, _ = auth_app
    resp = client.get("/api/v1/auth/callback?code=attacker-code&state=never-issued", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/api/v1/auth/login"
    assert _TokenEndpoint.calls == []


def test_callback_restart_keeps_only_a_same_origin_redirect_and_a_custom_prefix(auth_app) -> None:
    client, redis, _ = auth_app
    redis.setex(product_key("auth:oauth_redirect:a"), 86400, "//evil.example/x")
    resp = client.get("/api/v1/auth/callback?code=c&state=a", follow_redirects=False)
    assert resp.headers["location"] == "/api/v1/auth/login"

    client.cookies.clear()
    redis.setex(product_key("auth:oauth_redirect:b"), 86400, "/docs")
    redis.setex(product_key("auth:oauth_storage_prefix:b"), 86400, "my_tool")
    resp = client.get("/api/v1/auth/callback?code=c&state=b", follow_redirects=False)
    assert resp.headers["location"] == "/api/v1/auth/login?redirect_uri=%2Fdocs&storage_prefix=my_tool"


def test_a_second_bad_state_right_after_a_restart_shows_the_error_page(auth_app) -> None:
    client, _, _ = auth_app
    first = client.get("/api/v1/auth/callback?code=c&state=x", follow_redirects=False)
    assert first.status_code == 303
    second = client.get("/api/v1/auth/callback?code=c&state=y", follow_redirects=False)
    assert second.status_code == 400
    assert "sign in again" in second.text
    assert "Max-Age=0" in _login_cookie(second)
    assert _TokenEndpoint.calls == []


def test_a_good_callback_clears_the_restart_cookie(auth_app) -> None:
    client, redis, trusted = auth_app
    client.get("/api/v1/auth/callback?code=c&state=gone", follow_redirects=False)
    _TokenEndpoint.payload = {"access_token": _token(trusted), "refresh_token": "rt-login"}
    resp = client.get(f"/api/v1/auth/callback?code=c&state={_start_state(redis)}")
    assert resp.status_code == 200
    assert "Max-Age=0" in _login_cookie(resp)


def test_login_keeps_the_redirect_longer_than_the_state(auth_app, monkeypatch) -> None:
    from motet.interfaces.api.v1 import auth as auth_api

    client, redis, _ = auth_app
    monkeypatch.setenv("MOTET_JWT_JWKS_URL", "http://idp.test/certs")
    monkeypatch.setattr(
        auth_api, "_resolve_keycloak_endpoints", lambda _cfg: {"browser_realm_base": "http://idp.test/realms/motet"}
    )
    resp = client.get("/api/v1/auth/login?redirect_uri=/manage", follow_redirects=False)
    assert resp.status_code == 307
    state = next(k for k in redis.scan_iter("*") if ":auth:oauth_state:" in k or k.startswith("auth:oauth_state:"))
    suffix = state.split("auth:oauth_state:", 1)[1]
    assert redis.ttl(state) <= auth_api.OAUTH_STATE_TTL_SECONDS
    assert redis.ttl(product_key(f"auth:oauth_redirect:{suffix}")) > auth_api.OAUTH_STATE_TTL_SECONDS


# --- motet loopback sign-in ---

def _cli_pair() -> tuple[str, str]:
    import base64
    import hashlib

    verifier = "v" * 20 + "erifier-0123456789-abcdefghijklmnop"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def _login_ready(monkeypatch) -> None:
    from motet.interfaces.api.v1 import auth as auth_api

    monkeypatch.setenv("MOTET_JWT_JWKS_URL", "http://idp.test/certs")
    realm = "http://idp.test/realms/motet"
    monkeypatch.setattr(
        auth_api, "_resolve_keycloak_endpoints", lambda _cfg: {"browser_realm_base": realm, "internal_realm_base": realm}
    )


def _cli_callback(client, redis, trusted, *, port: int = 51234) -> tuple[str, str]:
    """Run a CLI login through the callback; return (verifier, code) and the token the IdP issued."""
    verifier, challenge = _cli_pair()
    state = _start_state(redis, "st-cli")
    redis.setex(product_key("auth:oauth_cli:st-cli"), 600, json.dumps({"port": port, "challenge": challenge}))
    token = _token(trusted)
    _TokenEndpoint.payload = {"access_token": token, "refresh_token": "rt-cli", "refresh_expires_in": 1800}
    resp = client.get(f"/api/v1/auth/callback?code=c&state={state}", follow_redirects=False)
    assert "motet_refresh" not in _set_cookie(resp)
    assert resp.status_code == 303, resp.text
    location = resp.headers["location"]
    assert location.startswith(f"http://127.0.0.1:{port}/callback?code=")
    assert token not in location and token not in resp.text
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["referrer-policy"] == "no-referrer"
    return verifier, location.split("code=", 1)[1], token


def test_login_stores_the_cli_port_and_challenge_with_the_state(auth_app, monkeypatch) -> None:
    client, redis, _ = auth_app
    _login_ready(monkeypatch)
    _, challenge = _cli_pair()
    resp = client.get(
        "/api/v1/auth/login",
        params={"cli_port": 51234, "cli_code_challenge": challenge},
        follow_redirects=False,
    )
    assert resp.status_code == 307
    key = next(k for k in redis.scan_iter("*") if "auth:oauth_cli:" in k)
    assert json.loads(redis.get(key)) == {"port": 51234, "challenge": challenge}


@pytest.mark.parametrize(
    "params, status",
    [
        ({"cli_port": 51234}, 400),
        ({"cli_code_challenge": "x" * 43}, 400),
        ({"cli_port": 51234, "cli_code_challenge": "short"}, 400),
        ({"cli_port": 51234, "cli_code_challenge": "!" * 43}, 400),
        ({"cli_port": 80, "cli_code_challenge": "x" * 43}, 422),
        ({"cli_port": 70000, "cli_code_challenge": "x" * 43}, 422),
    ],
)
def test_login_refuses_half_or_malformed_cli_parameters(auth_app, monkeypatch, params, status) -> None:
    client, redis, _ = auth_app
    _login_ready(monkeypatch)
    resp = client.get("/api/v1/auth/login", params=params, follow_redirects=False)
    assert resp.status_code == status
    assert not list(redis.scan_iter("*"))


def test_cli_callback_hands_a_one_time_code_to_the_loopback_and_never_the_token(auth_app) -> None:
    from motet.interfaces.api.v1 import auth as auth_api

    client, redis, trusted = auth_app
    verifier, code, token = _cli_callback(client, redis, trusted)

    stored = json.loads(redis.get(auth_api._cli_code_key(code)))
    assert token not in json.dumps(stored)  # sealed at rest
    assert redis.ttl(auth_api._cli_code_key(code)) <= auth_api.CLI_CODE_TTL_SECONDS
    assert redis.get(product_key("auth:oauth_cli:st-cli")) is None

    resp = client.post("/api/v1/auth/cli-token", json={"code": code, "code_verifier": verifier})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["access_token"] == token and body["token_type"] == "Bearer"
    # The CLI's own sign-in session: its handle renews with the refresh token the callback got.
    _TokenEndpoint.payload = _kc()
    renewed = client.post("/api/v1/auth/refresh", json={"refresh_handle": body["refresh_handle"]})
    assert renewed.status_code == 200 and _TokenEndpoint.calls[-1]["refresh_token"] == "rt-cli"

    again = client.post("/api/v1/auth/cli-token", json={"code": code, "code_verifier": verifier})
    assert again.status_code == 400  # single use


def test_cli_token_with_the_wrong_verifier_is_refused_and_spends_the_code(auth_app) -> None:
    client, redis, trusted = auth_app
    verifier, code, _ = _cli_callback(client, redis, trusted)

    wrong = client.post("/api/v1/auth/cli-token", json={"code": code, "code_verifier": "w" * 64})
    assert wrong.status_code == 400
    assert "access_token" not in wrong.text
    right_after = client.post("/api/v1/auth/cli-token", json={"code": code, "code_verifier": verifier})
    assert right_after.status_code == 400


def test_cli_token_refuses_an_unknown_code(auth_app) -> None:
    client, _, _ = auth_app
    resp = client.post("/api/v1/auth/cli-token", json={"code": "never-issued-code-123", "code_verifier": "v" * 64})
    assert resp.status_code == 400
    assert "Run motet auth login again" in resp.json()["detail"]


def test_a_sign_in_for_another_page_stores_no_tokens_and_gets_no_refresh_cookie(auth_app) -> None:
    client, redis, trusted = auth_app
    _TokenEndpoint.payload = _kc("rt", _token(trusted))
    redis.setex(product_key("auth:oauth_redirect:st-1"), 86400, "/docs")
    resp = client.get(f"/api/v1/auth/callback?code=c&state={_start_state(redis)}", follow_redirects=False)
    assert resp.status_code == 200
    # No app prefix: the page stores no tokens in the browser, and no sign-in session starts.
    assert "var storagePrefix = '';" in resp.text
    assert "'motet_'" not in resp.text
    assert "motet_refresh" not in _set_cookie(resp)
    assert not [k for k in redis.scan_iter("*") if ":auth:sign_in:" in k]


# --- device sign-in ---

DEVICE_VERIFIER = "v" * 43
DEVICE_CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(DEVICE_VERIFIER.encode()).digest()).decode().rstrip("=")
DEVICE_POLL = {"device_code": "dc-12345", "code_verifier": DEVICE_VERIFIER}


def _device_answers(monkeypatch, answers):
    """Keycloak's device endpoints: each POST takes the next (status, body) of ``answers``."""
    from motet.interfaces.api.v1 import auth as auth_api

    calls = []

    class _Device(_TokenEndpoint):
        async def post(self, url, data=None, headers=None, timeout=None):
            calls.append({"url": url, **(data or {})})
            status_code, body = answers.pop(0)
            return httpx.Response(status_code, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(auth_api.httpx, "AsyncClient", _Device)
    realm = {"browser_realm_base": "https://motet.example.test/realms/motet",
             "internal_realm_base": "http://keycloak:8080/realms/motet"}
    monkeypatch.setattr(auth_api, "_resolve_keycloak_endpoints", lambda _cfg: realm)
    return calls


def test_a_device_sign_in_starts_with_a_code_at_the_browsers_address(auth_app, monkeypatch) -> None:
    client, _redis, _ = auth_app
    calls = _device_answers(monkeypatch, [(200, {
        "device_code": "dc-1", "user_code": "WDJB-MJHT", "expires_in": 600, "interval": 5,
        "verification_uri": "http://keycloak:8080/realms/motet/device",
        "verification_uri_complete": "http://keycloak:8080/realms/motet/device?user_code=WDJB-MJHT",
    })])
    resp = client.post("/api/v1/auth/device", json={"code_challenge": DEVICE_CHALLENGE})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["user_code"] == "WDJB-MJHT" and body["device_code"] == "dc-1"
    assert body["verification_uri"] == "https://motet.example.test/realms/motet/device"
    assert body["verification_uri_complete"].startswith("https://motet.example.test/realms/motet/device?")
    assert calls[0]["url"].endswith("/protocol/openid-connect/auth/device")
    assert calls[0]["scope"] == "openid profile email organization:*"
    assert (calls[0]["code_challenge"], calls[0]["code_challenge_method"]) == (DEVICE_CHALLENGE, "S256")


@pytest.mark.parametrize("path, body", [
    ("device", {}), ("device", {"code_challenge": "short"}), ("device", {"code_challenge": "=" * 43}),
    ("device/token", {"device_code": "dc-12345"}),
    ("device/token", {"device_code": "dc-12345", "code_verifier": "short"}),
])
def test_a_device_sign_in_without_its_pkce_half_never_reaches_the_provider(auth_app, monkeypatch, path, body) -> None:
    client, _redis, _ = auth_app
    calls = _device_answers(monkeypatch, [])
    assert client.post(f"/api/v1/auth/{path}", json=body).status_code == 422
    assert calls == []


def test_the_realms_client_requires_the_pkce_a_device_sign_in_sends() -> None:
    realm = json.loads((Path(__file__).resolve().parents[4] / "docker" / "keycloak" / "realm-motet.json").read_text())
    attributes = next(c for c in realm["clients"] if c["clientId"] == "motet-ai-stack")["attributes"]
    assert attributes["pkce.code.challenge.method"] == "S256"


@pytest.mark.parametrize("error", ["authorization_pending", "slow_down", "expired_token", "access_denied", "invalid_grant"])
def test_a_device_sign_in_not_finished_passes_the_providers_answer_on(auth_app, monkeypatch, error) -> None:
    client, redis, _ = auth_app
    _device_answers(monkeypatch, [(400, {"error": error})])
    resp = client.post("/api/v1/auth/device/token", json=DEVICE_POLL)
    assert (resp.status_code, resp.json()) == (400, {"error": error})
    assert not [k for k in redis.scan_iter("*") if ":auth:sign_in:" in k]


def test_a_finished_device_sign_in_starts_the_clis_session(auth_app, monkeypatch) -> None:
    client, _redis, trusted = auth_app
    calls = _device_answers(monkeypatch, [(200, _kc("rt-device", _token(trusted)))])
    resp = client.post("/api/v1/auth/device/token", json=DEVICE_POLL)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["access_token"] and body["refresh_handle"].startswith("mr_")
    assert calls[0]["grant_type"] == "urn:ietf:params:oauth:grant-type:device_code"
    assert calls[0]["device_code"] == "dc-12345" and calls[0]["code_verifier"] == DEVICE_VERIFIER
    _device_answers(monkeypatch, [(200, _kc("rt-next"))])
    renewed = client.post("/api/v1/auth/refresh", json={"refresh_handle": body["refresh_handle"]})
    assert renewed.status_code == 200


def test_a_device_sign_in_without_an_organization_is_refused(auth_app, monkeypatch) -> None:
    client, redis, trusted = auth_app
    _device_answers(monkeypatch, [(200, _kc("rt", _token(trusted, tid=None)))])
    resp = client.post("/api/v1/auth/device/token", json=DEVICE_POLL)
    assert resp.status_code == 401
    assert not [k for k in redis.scan_iter("*") if ":auth:sign_in:" in k]


@pytest.mark.parametrize(
    "params, prefix",
    [
        ({}, "motet"),
        ({"redirect_uri": "/manage/workers"}, "motet"),
        ({"redirect_uri": "/docs", "storage_prefix": "my_tool"}, "my_tool"),
    ],
)
def test_every_browser_login_stores_an_app_prefix(auth_app, monkeypatch, params, prefix) -> None:
    client, redis, trusted = auth_app
    _login_ready(monkeypatch)
    resp = client.get("/api/v1/auth/login", params=params, follow_redirects=False)
    assert resp.status_code == 307
    state = parse_qs(urlsplit(resp.headers["location"]).query)["state"][0]
    assert redis.get(product_key(f"auth:oauth_storage_prefix:{state}")) == prefix

    monkeypatch.delenv("MOTET_JWT_JWKS_URL")  # the callback verifies with the test key
    _TokenEndpoint.payload = {"access_token": _token(trusted), "refresh_token": "rt"}
    page = client.get(f"/api/v1/auth/callback?code=c&state={state}", follow_redirects=False)
    assert page.status_code == 200
    assert f"var storagePrefix = '{prefix}';" in page.text


# --- failed-authentication limiter ---

@pytest.fixture
def principal_app(signing, monkeypatch):
    """A route behind ``get_authenticated_principal`` with a limit of two failures a minute."""
    from motet.interfaces.api.shared.auth import get_authenticated_principal

    monkeypatch.setenv("MOTET_AUTH_FAILURE_LIMIT_PER_MINUTE", "2")
    monkeypatch.setenv("MOTET_RATE_LIMIT_BACKEND", "memory")
    app = FastAPI()

    @app.get("/whoami")
    async def whoami(principal=Depends(get_authenticated_principal)):
        return {"id": principal.id}

    return TestClient(app), signing


def test_an_expired_token_is_token_expired_and_never_trips_the_limiter(principal_app) -> None:
    client, (trusted, _) = principal_app
    expired = {"Authorization": f"Bearer {_token(trusted, exp_offset=-600)}"}
    for _ in range(6):
        resp = client.get("/whoami", headers=expired)
        assert resp.status_code == 401
        assert resp.json()["detail"] == "token expired"
        assert 'error="invalid_token"' in resp.headers["www-authenticate"]
    # The same client is not locked out: a valid token still works.
    ok = client.get("/whoami", headers={"Authorization": f"Bearer {_token(trusted)}"})
    assert ok.status_code == 200 and ok.json() == {"id": "user-123"}


def test_forged_or_subjectless_expired_tokens_still_count_as_failed_authentication(principal_app) -> None:
    client, (trusted, attacker) = principal_app
    for bad in (_token(attacker, exp_offset=-600), _token(trusted, sub="", exp_offset=-600), "garbage.jwt.value"):
        headers = {"Authorization": f"Bearer {bad}"}
        statuses = [client.get("/whoami", headers=headers).status_code for _ in range(3)]
        assert statuses == [401, 401, 429], bad
        assert client.get("/whoami", headers=headers).json()["detail"] == "too many failed authentication attempts"


@pytest.fixture
def failure_spy(monkeypatch):
    """Every failed authentication ``extract_principal`` records, by reason."""
    from motet.core.security import auth as auth_module

    reasons: list = []
    real = auth_module._build_auth_failure_exception

    def spy(cfg, request, **kwargs):
        reasons.append(kwargs["reason"])
        return real(cfg, request, **kwargs)

    monkeypatch.setattr(auth_module, "_build_auth_failure_exception", spy)
    return reasons


@pytest.fixture
def lease_route_app(principal_app):
    """A middleware that extracts the principal on every request, like the API's, before a lease route."""
    from motet.core.config import Config
    from motet.core.security.auth import extract_principal

    _, signing = principal_app
    app = FastAPI()

    @app.middleware("http")
    async def trace(request: Request, call_next):
        request.state.principal = extract_principal(Config(), request)
        return await call_next(request)

    @app.post("/resolve")
    async def resolve(request: Request):
        # Stands in for /api/v1/vault/resolve, which authenticates the lease itself.
        token = request.headers["authorization"].removeprefix("Bearer ")
        return {"middleware_principal": request.state.principal, "token_kind": token[:3]}

    return TestClient(app), signing


@pytest.mark.parametrize("token", ["sl_" + "a" * 43])
def test_seat_leases_are_not_failed_authentications(lease_route_app, failure_spy, token) -> None:
    client, _ = lease_route_app
    for _ in range(5):  # past the limit of two
        resp = client.post("/resolve", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200
        assert resp.json() == {"middleware_principal": None, "token_kind": token[:3]}
    assert failure_spy == []


def test_the_middleware_still_counts_a_forged_jwt(lease_route_app, failure_spy) -> None:
    client, (_, attacker) = lease_route_app
    client.post("/resolve", headers={"Authorization": f"Bearer {_token(attacker)}"})
    assert failure_spy == ["jwt_verification_failed"]


@pytest.mark.parametrize("token", ["sl_" + "a" * 43])
def test_a_jwt_route_refuses_a_lease_without_counting_it(principal_app, failure_spy, token) -> None:
    client, _ = principal_app
    for _ in range(4):
        resp = client.get("/whoami", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 401
        assert resp.json()["detail"] == "seat lease not accepted here"
    assert failure_spy == []


# --- logout identity ---

def test_logout_identity_needs_a_live_token_signed_by_the_trusted_key(signing) -> None:
    from motet.interfaces.api.v1.auth import _session_identity

    trusted, attacker = signing
    assert _session_identity(_request(_token(trusted))) == ("user-123", "sid-1")
    assert _session_identity(_request(_token(trusted, sid=None))) == ("user-123", None)
    forged = _token(attacker, sub="victim")
    unsigned = jwt.encode({"sub": "victim", "tid": "acme", "exp": int(time.time()) + 600}, None, algorithm="none")
    for bearer in (_token(trusted, exp_offset=-600), forged, unsigned, _token(trusted, tid=None), "not-a-jwt"):
        with pytest.raises(HTTPException) as exc:
            _session_identity(_request(bearer))
        assert exc.value.status_code == 401


# --- OAuth popup credentials ---

def test_principal_from_credentials_verifies_like_a_header(signing) -> None:
    from motet.interfaces.api.shared.auth import principal_from_credentials

    trusted, attacker = signing
    assert principal_from_credentials(bearer=_token(trusted)).id == "user-123"
    assert principal_from_credentials(bearer=_token(attacker, sub="victim")) is None
    assert principal_from_credentials(api_key="anything") is None
    assert principal_from_credentials(api_key="the-configured-key").id == "api_key"
    assert principal_from_credentials() is None


def test_oauth_popup_refuses_forged_token_and_unknown_api_key(signing) -> None:
    from motet.interfaces.api.v1.oauth import router

    _, attacker = signing
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    forged = client.get(f"/api/v1/oauth/github/initiate?token={_token(attacker, sub='victim')}", follow_redirects=False)
    assert forged.status_code == 401
    bogus = client.get("/api/v1/oauth/github/initiate?api_key=anything", follow_redirects=False)
    assert bogus.status_code == 401


# --- OAuth popup ticket ---


PAGE = "https://app.motet.test"


def _verifier_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


class _SignIns:
    """Stands in for the OAuth manager: every sign-in it was asked to start."""

    def __init__(self) -> None:
        self.started: list = []

    def redirect_uri_for(self, provider, tenant_id, base_url):
        return f"{base_url}/api/v1/oauth/callback"

    async def initiate_oauth(self, **kw):
        self.started.append(kw)
        return f"https://service.example/authorize?state=st-{len(self.started)}", f"st-{len(self.started)}"


def _popup_client(monkeypatch, memory_records, principal=None):
    """The OAuth router with the ticket store on a MemoryRedis, a signed-in principal and a fake OAuth manager."""
    from fastapi import FastAPI

    from motet.core.types import Principal
    from motet.interfaces.api.shared.auth import get_current_principal
    from motet.interfaces.api.v1 import oauth as oauth_api

    memory_records["tenant"].seed("acme", "support")
    redis = MemoryRedis()
    sign_ins = _SignIns()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: sign_ins)
    from motet.interfaces.api.shared.errors import register_error_handlers

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(oauth_api.router)
    app.dependency_overrides[get_current_principal] = lambda: principal or Principal(
        id="user-123", roles=["user"], tenant_id="acme", project_id="default")
    return TestClient(app), oauth_api, sign_ins


def _mint(client, provider: str = "github", origin: str | None = PAGE) -> tuple[str, str]:
    verifier, verifier_hash = _verifier_pair()
    minted = client.post(f"/api/v1/oauth/{provider}/popup-ticket", json={"verifier_hash": verifier_hash},
                         headers={"Origin": origin} if origin else {})
    assert minted.status_code == 200, minted.text
    assert minted.json()["expires_in"] == 60 and "set-cookie" not in minted.headers
    return minted.json()["ticket"], verifier


def test_a_popup_ticket_is_minted_for_a_page_and_its_verifier(monkeypatch, memory_records) -> None:
    client, _oauth_api, _sign_ins = _popup_client(monkeypatch, memory_records)
    _verifier, verifier_hash = _verifier_pair()
    url = "/api/v1/oauth/github/popup-ticket"
    # No web page asked (no Origin), or what it sent is not a SHA-256: nothing is minted.
    assert client.post(url, json={"verifier_hash": verifier_hash}).status_code == 400
    assert client.post(url, json={"verifier_hash": verifier_hash}, headers={"Origin": "null"}).status_code == 400
    assert client.post(url, json={"verifier_hash": "short"}, headers={"Origin": PAGE}).status_code == 422
    assert client.post(url, json={}, headers={"Origin": PAGE}).status_code == 422
    ticket, _verifier = _mint(client)
    assert len(ticket) >= 32


def test_the_popup_page_asks_its_opener_and_starts_only_with_the_verifier(monkeypatch, memory_records) -> None:
    client, _oauth_api, sign_ins = _popup_client(monkeypatch, memory_records)
    ticket, verifier = _mint(client)
    page = client.get(f"/api/v1/oauth/github/initiate?ticket={ticket}&conversation_id=c-1&every_project=true")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    # The page knows which origin to ask and which call to make; it holds no verifier and starts nothing itself.
    assert f'"{PAGE}"' in page.text and f'"{ticket}"' in page.text and verifier not in page.text
    assert "/api/v1/oauth/github/popup-start?conversation_id=c-1&every_project=true" in page.text.replace("\\u0026", "&")
    assert sign_ins.started == []
    assert client.get(f"/api/v1/oauth/github/initiate?ticket={ticket}").status_code == 200  # showing it uses nothing

    started = client.post("/api/v1/oauth/github/popup-start?conversation_id=c-1&every_project=true",
                          json={"ticket": ticket, "verifier": verifier})
    assert started.status_code == 200, started.text
    assert started.json() == {"authorization_url": "https://service.example/authorize?state=st-1"}
    asked = sign_ins.started[0]
    assert (asked["principal_id"], asked["tenant_id"], asked["project_id"]) == ("user-123", "acme", "default")
    assert asked["conversation_id"] == "c-1" and asked["every_project"] is True and asked["binder_hash"]
    assert "HttpOnly" in started.headers["set-cookie"]  # the callback is tied to this browser
    # Used: neither the page nor a second start works.
    again = client.post("/api/v1/oauth/github/popup-start", json={"ticket": ticket, "verifier": verifier})
    assert again.status_code == 401
    assert client.get(f"/api/v1/oauth/github/initiate?ticket={ticket}").status_code == 401


def test_a_ticket_link_opened_elsewhere_starts_nothing(monkeypatch, memory_records) -> None:
    client, _oauth_api, sign_ins = _popup_client(monkeypatch, memory_records)
    ticket, verifier = _mint(client)
    other_verifier, _hash = _verifier_pair()
    # Whoever holds only the link has no verifier; a wrong one spends the ticket.
    wrong = client.post("/api/v1/oauth/github/popup-start", json={"ticket": ticket, "verifier": other_verifier})
    assert wrong.status_code == 401
    assert client.post("/api/v1/oauth/github/popup-start",
                       json={"ticket": ticket, "verifier": verifier}).status_code == 401
    # A ticket minted for one provider does not start another's sign-in.
    ticket, verifier = _mint(client)
    assert client.get(f"/api/v1/oauth/google_workspace/initiate?ticket={ticket}").status_code == 401
    assert client.post("/api/v1/oauth/google_workspace/popup-start",
                       json={"ticket": ticket, "verifier": verifier}).status_code == 401
    assert client.post("/api/v1/oauth/github/popup-start",
                       json={"ticket": "made-up", "verifier": verifier}).status_code == 401
    assert sign_ins.started == []


def test_the_popup_page_quotes_what_it_embeds(monkeypatch, memory_records) -> None:
    client, _oauth_api, _sign_ins = _popup_client(monkeypatch, memory_records)
    ticket, _verifier = _mint(client)
    page = client.get(f"/api/v1/oauth/github/initiate?ticket={ticket}&task_id=%3C/script%3E%3Cscript%3Ealert(1)")
    assert page.status_code == 200 and "<script>alert(1)" not in page.text and "</script><script>" not in page.text


def test_a_providers_person_keeps_their_rules_through_the_popup(monkeypatch, memory_records) -> None:
    from motet.core.types import Principal
    from tests.fixtures.identity_providers import ORIGIN, a_provider, install

    install(a_provider())
    person = Principal(id="idp:portal:user-17", roles=["limited"], tenant_id="acme", project_id="support",
                       claims={"provider": "portal"})
    client, _oauth_api, sign_ins = _popup_client(monkeypatch, memory_records, principal=person)
    ticket, verifier = _mint(client, origin=ORIGIN)
    assert f'"{ORIGIN}"' in client.get(f"/api/v1/oauth/github/initiate?ticket={ticket}").text
    # Asking for an account that serves every project is refused, and the ticket is spent.
    refused = client.post("/api/v1/oauth/github/popup-start?every_project=true",
                          json={"ticket": ticket, "verifier": verifier})
    assert refused.status_code == 400 and sign_ins.started == []
    ticket, verifier = _mint(client, origin=ORIGIN)
    started = client.post("/api/v1/oauth/github/popup-start", json={"ticket": ticket, "verifier": verifier})
    assert started.status_code == 200, started.text
    asked = sign_ins.started[0]
    assert (asked["principal_id"], asked["project_id"], asked["every_project"]) == (
        "idp:portal:user-17", "support", False)


def test_the_popup_refuses_a_bad_ticket_and_ignores_a_token_in_the_query(signing) -> None:
    """No credential travels in the popup URL: a token query parameter is not read."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient as _TC

    from motet.interfaces.api.v1 import oauth as oauth_api

    app = FastAPI()
    app.include_router(oauth_api.router)
    client = _TC(app)
    assert client.get("/api/v1/oauth/github/initiate?ticket=made-up", follow_redirects=False).status_code == 401
    assert client.get(f"/api/v1/oauth/github/initiate?token={_token(signing[0])}", follow_redirects=False).status_code == 401
