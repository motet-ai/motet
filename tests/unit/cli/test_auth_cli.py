"""
Motet - Auth CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-15

Description:
    Unit tests for `motet auth`: login receiving the sign-in on its
    127.0.0.1 listener (one-time code redeemed with the verifier), the
    device sign-in (its challenge first, the verifier with each poll),
    store-token, status and logout per API URL, and the
    one-line expiry when a stored sign-in cannot be refreshed. Login stores
    the refresh handle the code redeems to; refresh sends it, never the
    access token; logout renews an expired sign-in first.

Dependencies:
    - pytest: Test framework
    - click.testing: CliRunner
    - urllib.request: plays the browser against the real loopback listener
    - motet_sdk.cli.auth: auth_group

Usage:
    pytest tests/unit/cli/test_auth_cli.py -q

Notes:
    - The credential store is a temp file (``store`` fixture); the API is
      faked at ``requests`` (login start, refresh) and ``auth.api_request``
      (cli-token, identity), so the listener and the store are real.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

import click
import pytest
import requests
from click.testing import CliRunner

from motet_sdk.cli import _api, _auth
from motet_sdk.cli import auth as auth_cli
from motet_sdk.cli import org as org_cli
from motet_sdk.cli.auth import auth_group

LOCAL = "http://localhost:8000"
REMOTE = "https://dev-ovh.example.test"


class _Resp:
    def __init__(self, payload: Dict[str, Any] | None = None, status_code: int = 200) -> None:
        self._payload = payload if payload is not None else {"status": "success"}
        self.status_code = status_code

    def json(self) -> Dict[str, Any]:
        return self._payload


def _jwt(exp_offset: float) -> str:
    body = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + exp_offset}).encode()).decode().rstrip("=")
    return f"e30.{body}.sig"


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / ".motet" / "credentials.json"
    monkeypatch.setattr(_auth, "get_credentials_path", lambda: path)
    for name in ("MOTET_JWT_TOKEN", "MOTET_SERVICE_ACCOUNT_TOKEN", "MOTET_API_URL", "MOTET_TENANT_ID"):
        monkeypatch.delenv(name, raising=False)
    return path


# --- logout / store-token / status ---

def test_logout_clears_only_that_stack(monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
    _auth.store_credentials(jwt_token="local-tok", api_url=LOCAL)
    _auth.store_credentials(jwt_token="remote-tok", api_url=REMOTE)
    calls: List[Dict[str, Any]] = []

    def fake_api_request(method: str, url: str, **kwargs: Any) -> _Resp:
        calls.append({"method": method, "url": url, **kwargs})
        return _Resp()

    monkeypatch.setattr(auth_cli, "api_request", fake_api_request)
    result = CliRunner().invoke(auth_group, ["logout", "--api-url", REMOTE + "/"])

    assert result.exit_code == 0, result.output
    assert f"Server session at {REMOTE} cleared." in result.output
    assert f"Stored sign-in for {REMOTE} removed." in result.output
    assert calls[0]["url"] == f"{REMOTE}/api/v1/auth/logout"
    assert calls[0]["headers"]["Authorization"] == "Bearer remote-tok"
    assert "retry_on_401_refresh" not in calls[0]  # an expired sign-in is renewed so the server can end it
    assert _auth.stored_stacks() == [LOCAL]


def test_logout_skips_api_without_token(monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
    def fail_api(*_args: Any, **_kwargs: Any) -> _Resp:
        raise AssertionError("api_request should not be called without a token")

    monkeypatch.setattr(auth_cli, "api_request", fail_api)
    result = CliRunner().invoke(auth_group, ["logout", "--api-url", LOCAL])

    assert result.exit_code == 0, result.output
    assert f"No token for {LOCAL}; skipping server logout." in result.output
    assert f"No stored sign-in for {LOCAL}." in result.output


def test_logout_still_clears_local_when_api_fails(monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
    _auth.store_credentials(jwt_token="tok", api_url=LOCAL)

    def boom(*_args: Any, **_kwargs: Any) -> _Resp:
        raise click.ClickException("API error 500: boom")

    monkeypatch.setattr(auth_cli, "api_request", boom)
    result = CliRunner().invoke(auth_group, ["logout", "--api-url", LOCAL])

    assert result.exit_code == 0, result.output
    assert "could not clear server session" in result.output
    assert f"Stored sign-in for {LOCAL} removed." in result.output
    assert _auth.stored_stacks() == []


def test_store_token_stores_for_the_api_url(store: Path) -> None:
    result = CliRunner().invoke(auth_group, ["store-token", "--api-url", "HTTPS://dev-ovh.example.test:443", "--stdin"],
                                input="tok-from-stdin\n")
    assert result.exit_code == 0, result.output
    assert f"Token stored for {REMOTE}." in result.output
    assert _auth.get_stored_token(REMOTE) == "tok-from-stdin"
    assert _auth.get_stored_token(LOCAL) is None


def test_status_shows_the_sign_in_for_the_url_in_use(monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
    _auth.store_credentials(jwt_token="local-tok", api_url=LOCAL)
    _auth.store_credentials(jwt_token="remote-tok", api_url=REMOTE)
    seen: List[str] = []

    def fake_api_request(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append(kwargs["headers"]["Authorization"])
        return _Resp({"id": "u-1", "tenant_id": "acme", "email": "matt@acme.test", "roles": []})

    monkeypatch.setattr(auth_cli, "api_request", fake_api_request)
    result = CliRunner().invoke(auth_group, ["status", "--api-url", REMOTE])

    assert result.exit_code == 0, result.output
    assert f"Signed in to {REMOTE} as:" in result.output
    assert seen == ["Bearer remote-tok"]
    assert f"Also signed in to: {LOCAL}" in result.output


def test_status_with_an_expired_sign_in_that_cannot_refresh_exits_with_one_line(
    monkeypatch: pytest.MonkeyPatch, store: Path
) -> None:
    _auth.store_credentials(jwt_token=_jwt(-60), refresh_handle=HANDLE, api_url=REMOTE)
    refreshes: List[str] = []

    def request(method: str, url: str, **_k: Any) -> requests.Response:
        r = requests.Response()
        r.status_code, r._content, r.url = 401, b'{"detail": "token expired"}', url
        r.headers["content-type"] = "application/json"
        r.raw = None
        r._content_consumed = True
        return r

    def post(url: str, **_k: Any) -> _Resp:
        refreshes.append(url)
        return _Resp({"detail": "Refresh token not found. Please log in again."}, status_code=401)

    monkeypatch.setattr(_api.requests, "request", request)
    monkeypatch.setattr(_api.requests, "post", post)
    result = CliRunner().invoke(auth_group, ["status", "--api-url", REMOTE])

    assert result.exit_code == 1
    assert f"Your sign-in to {REMOTE} has expired: run motet auth login --api-url {REMOTE}" in result.output
    assert refreshes == [f"{REMOTE}/api/v1/auth/refresh"]


def test_status_without_any_sign_in_names_the_url(store: Path) -> None:
    result = CliRunner().invoke(auth_group, ["status", "--api-url", REMOTE])
    assert result.exit_code == 1
    assert f"Not signed in to {REMOTE}" in result.output


# --- login ---

HANDLE = "mr_" + "b" * 32 + ".the-handle"


class _FakeApi:
    """The API's login start, cli-token and identity, checking the verifier against the challenge."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, code: str = "one-time-code-0123456789",
                 organizations: tuple[str, ...] = ("acme",)) -> None:
        self.code = code
        self.organizations = organizations
        self.login_params: Dict[str, Any] = {}
        self.redeemed: List[Dict[str, Any]] = []
        self.me_organization: List[str | None] = []
        self.token = _jwt(300)
        monkeypatch.setattr(auth_cli.requests, "get", self._login)
        monkeypatch.setattr(auth_cli, "api_request", self._api_request)
        monkeypatch.setattr(org_cli, "api_request", self._api_request)

    def _login(self, url: str, params: Dict[str, Any] | None = None, **_k: Any) -> requests.Response:
        self.login_params = dict(params or {})
        r = requests.Response()
        r.status_code = 307
        r.headers["Location"] = "https://idp.example.test/auth?state=s"
        return r

    def _api_request(self, method: str, url: str, **kwargs: Any) -> _Resp:
        if url.endswith("/api/v1/auth/cli-token"):
            body = kwargs["json"]
            self.redeemed.append(body)
            digest = hashlib.sha256(body["code_verifier"].encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
            if body["code"] != self.code or challenge != self.login_params.get("cli_code_challenge"):
                from motet_sdk.cli._output import CliError

                raise CliError("API error 400: Sign-in code is unknown, used or expired.", kind="api", status=400)
            return _Resp({"access_token": self.token, "token_type": "Bearer", "refresh_handle": HANDLE})
        if url.endswith("/api/v1/identity/organizations"):
            assert "X-Motet-Organization" not in kwargs["headers"]
            return _Resp({"organizations": [{"id": o, "name": o.title()} for o in self.organizations]})
        if url.endswith("/api/v1/identity/me"):
            assert kwargs["headers"]["Authorization"] == f"Bearer {self.token}"
            org = kwargs["headers"].get("X-Motet-Organization")
            self.me_organization.append(org)
            return _Resp({"id": "u-1", "tenant_id": org or "acme", "email": "matt@acme.test"})
        raise AssertionError(url)


def _browser(api: _FakeApi, *, code: str | None = None, extra_paths: tuple[str, ...] = ()) -> Dict[str, Any]:
    """Stand in for webbrowser.open: hit the CLI's listener the way the API's 303 sends the browser."""
    seen: Dict[str, Any] = {"pages": []}

    def open_url(location: str) -> bool:
        seen["location"] = location

        def visit() -> None:
            port = api.login_params["cli_port"]
            for path in (*extra_paths, f"/callback?code={code or api.code}"):
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
                        seen["pages"].append((resp.status, dict(resp.headers), resp.read().decode()))
                except urllib.error.HTTPError as exc:
                    seen["pages"].append((exc.code, dict(exc.headers), exc.read().decode()))

        seen["thread"] = threading.Thread(target=visit, daemon=True)
        seen["thread"].start()
        return True

    return {"open": open_url, "seen": seen}


def test_login_receives_the_sign_in_on_the_loopback_listener(monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
    api = _FakeApi(monkeypatch)
    browser = _browser(api, extra_paths=("/favicon.ico",))
    monkeypatch.setattr("webbrowser.open", browser["open"])
    _auth.store_credentials(jwt_token="local-tok", api_url=LOCAL)

    result = CliRunner().invoke(auth_group, ["login", "--api-url", REMOTE, "--timeout", "20"])

    assert result.exit_code == 0, result.output
    assert f"Signed in to {REMOTE} as matt@acme.test (tenant acme)" in result.output
    assert "redirect_uri" not in api.login_params
    assert 1024 <= api.login_params["cli_port"] <= 65535
    assert len(api.login_params["cli_code_challenge"]) == 43
    assert "prompt" not in api.login_params
    # Stored for that URL only; the local sign-in is untouched.
    assert _auth.get_stored_token(REMOTE) == api.token
    assert _auth._stack(REMOTE)["refresh_handle"] == HANDLE
    assert _auth.get_stored_token(LOCAL) == "local-tok"
    # The verifier never left the CLI except in the redeem body.
    assert api.redeemed[0]["code_verifier"] not in json.dumps(api.login_params)
    browser["seen"]["thread"].join(5)
    pages = browser["seen"]["pages"]
    assert pages[0][0] == 404
    status, headers, body = pages[1]
    assert status == 200 and "Signed in as matt@acme.test" in body
    assert headers["Cache-Control"] == "no-store"
    assert api.token not in body and api.code not in body.replace("replaceState", "")


def test_login_with_several_organizations_reads_who_in_one_and_says_how_to_choose(
    monkeypatch: pytest.MonkeyPatch, store: Path
) -> None:
    api = _FakeApi(monkeypatch, organizations=("acme", "demo-org"))
    browser = _browser(api)
    monkeypatch.setattr("webbrowser.open", browser["open"])

    result = CliRunner().invoke(auth_group, ["login", "--api-url", REMOTE, "--timeout", "20"])

    assert result.exit_code == 0, result.output
    assert api.me_organization == ["acme"]
    assert "You belong to 2 organizations: acme, demo-org." in result.output
    assert "motet org use <org>" in result.output

    # With a default stored, login reads who in it and says so.
    _auth.set_default_organization("demo-org", REMOTE)
    api.code = "second-code-0123456789"
    browser = _browser(api)
    monkeypatch.setattr("webbrowser.open", browser["open"])
    result = CliRunner().invoke(auth_group, ["login", "--api-url", REMOTE, "--timeout", "20"])
    assert result.exit_code == 0, result.output
    assert api.me_organization[-1] == "demo-org"
    assert "Commands act in 'demo-org'" in result.output


def test_login_with_a_code_that_does_not_redeem_fails(monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
    api = _FakeApi(monkeypatch)
    browser = _browser(api, code="forged-code-0123456789")
    monkeypatch.setattr("webbrowser.open", browser["open"])

    result = CliRunner().invoke(auth_group, ["login", "--api-url", REMOTE, "--timeout", "20"])

    assert result.exit_code == 1
    assert "Sign-in code is unknown, used or expired" in result.output
    assert _auth.stored_stacks() == []
    browser["seen"]["thread"].join(5)
    assert browser["seen"]["pages"][0][0] == 400


def test_login_times_out_with_a_hint(monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
    _FakeApi(monkeypatch)
    monkeypatch.setattr("webbrowser.open", lambda _url: True)

    result = CliRunner().invoke(auth_group, ["login", "--api-url", REMOTE, "--timeout", "1", "--force-login"])

    assert result.exit_code == 1
    assert "No sign-in arrived from the browser within 1 s." in result.output
    assert f"motet auth login --device --api-url {REMOTE}" in result.output


def test_login_device_prints_the_code_and_stores_the_sign_in_when_the_person_has(
    monkeypatch: pytest.MonkeyPatch, store: Path
) -> None:
    api = _FakeApi(monkeypatch)
    polls: List[Dict[str, Any]] = []
    answers = [({"error": "authorization_pending"}, 400), ({"error": "slow_down"}, 400),
               ({"access_token": api.token, "refresh_handle": HANDLE, "token_type": "Bearer"}, 200)]
    real = api._api_request
    started: List[Dict[str, Any]] = []

    def api_request(method: str, url: str, **kwargs: Any) -> _Resp:
        if url.endswith("/api/v1/auth/device"):
            started.append(kwargs["json"])
            return _Resp({"device_code": "dc-1", "user_code": "WDJB-MJHT", "expires_in": 600, "interval": 1,
                          "verification_uri": "https://idp.example.test/realms/motet/device"})
        return real(method, url, **kwargs)

    def post(url: str, json: Dict[str, Any] | None = None, **_k: Any) -> _Resp:
        polls.append({"url": url, **(json or {})})
        body, status_code = answers.pop(0)
        return _Resp(body, status_code=status_code)

    monkeypatch.setattr(auth_cli, "api_request", api_request)
    monkeypatch.setattr(auth_cli.requests, "post", post)
    monkeypatch.setattr(auth_cli.time, "sleep", lambda _s: None)
    result = CliRunner().invoke(auth_group, ["login", "--device", "--api-url", REMOTE])

    assert result.exit_code == 0, result.output
    assert "open https://idp.example.test/realms/motet/device and enter the code WDJB-MJHT" in result.output
    assert [p["device_code"] for p in polls] == ["dc-1"] * 3
    [verifier] = {p["code_verifier"] for p in polls}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    assert started == [{"code_challenge": challenge}]
    assert verifier not in result.output
    assert polls[0]["url"] == f"{REMOTE}/api/v1/auth/device/token"
    assert f"Signed in to {REMOTE} as matt@acme.test (tenant acme)" in result.output
    assert _auth.get_stored_token(REMOTE) == api.token and _auth._stack(REMOTE)["refresh_handle"] == HANDLE


@pytest.mark.parametrize("error", ["expired_token", "access_denied"])
def test_login_device_stops_when_the_sign_in_ends(monkeypatch: pytest.MonkeyPatch, store: Path, error: str) -> None:
    def api_request(method: str, url: str, **_k: Any) -> _Resp:
        return _Resp({"device_code": "dc-1", "user_code": "U", "expires_in": 600, "interval": 1,
                      "verification_uri": "https://idp.example.test/device"})

    monkeypatch.setattr(auth_cli, "api_request", api_request)
    monkeypatch.setattr(auth_cli.requests, "post", lambda url, **_k: _Resp({"error": error}, status_code=400))
    monkeypatch.setattr(auth_cli.time, "sleep", lambda _s: None)
    result = CliRunner().invoke(auth_group, ["login", "--device", "--api-url", REMOTE])
    assert result.exit_code == 1
    assert f"The device sign-in ended: {error}." in result.output
    assert _auth.get_stored_token(REMOTE) is None



def test_token_prints_the_stored_token_refreshing_an_expired_one(monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
    old, new = _jwt(-60), _jwt(300)
    _auth.store_credentials(jwt_token=old, refresh_handle=HANDLE, api_url=LOCAL)
    _auth.store_credentials(jwt_token="remote-tok", api_url=REMOTE)
    posted: List[Dict[str, Any]] = []

    def request(method: str, url: str, headers: Dict[str, str] | None = None, **_k: Any) -> requests.Response:
        r = requests.Response()
        ok = (headers or {}).get("Authorization") == f"Bearer {new}"
        r.status_code, r.url = (200 if ok else 401), url
        r._content = b'{"id": "u-1"}' if ok else b'{"detail": "token expired"}'
        r.headers["content-type"] = "application/json"
        r._content_consumed = True
        return r

    monkeypatch.setattr(_api.requests, "request", request)
    def post(url: str, json: Dict[str, Any] | None = None, **_k: Any) -> _Resp:
        posted.append(json or {})
        return _Resp({"access_token": new, "refresh_handle": HANDLE + "-next"})

    monkeypatch.setattr(_api.requests, "post", post)
    result = CliRunner().invoke(auth_group, ["token", "--api-url", LOCAL])

    assert result.exit_code == 0, result.output
    assert result.output.strip() == new
    assert _auth.get_stored_jwt(LOCAL) == new
    assert posted == [{"refresh_handle": HANDLE}]
    assert _auth._stack(LOCAL)["refresh_handle"] == HANDLE + "-next"
    assert _auth.get_stored_jwt(REMOTE) == "remote-tok"
