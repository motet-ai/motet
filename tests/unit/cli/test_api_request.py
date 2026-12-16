"""
Motet - CLI API request helper tests.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
Unit tests for the shared CLI request wrapper used by API-backed motet
commands.

Dependencies:
- pytest: Test framework
- requests: Response model used by the helper

Usage:
pytest tests/unit/cli/test_api_request.py

Notes:
- Multipart uploads must not carry a caller-supplied Content-Type header because
  requests generates the multipart boundary.
- A 401 for an expired stored sign-in refreshes once at
  ``/api/v1/auth/refresh`` with the stored refresh handle (never the access
  token), stores the answer's ``access_token`` and ``refresh_handle`` for
  that API URL and retries once. A refused refresh (which forgets the
  handle), a body without a token or handle, a sign-in without a handle, or
  a 401 on the retry is one "Your sign-in to <url> has expired" error; a
  5xx or an unreachable refresh is not an expiry and keeps the handle. Env
  and service-account tokens are never refreshed; two stacks refresh
  independently.
"""

from __future__ import annotations

import base64
import io
import json
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
import requests

from motet_sdk.cli import _api, _auth
from motet_sdk.cli._api import api_request
from motet_sdk.cli._output import CliError


LOCAL = "http://localhost:8000"
REMOTE = "https://dev-ovh.example.test"


def _jwt(exp_offset: float) -> str:
    """An unsigned JWT-shaped token with an ``exp`` (the CLI only reads it)."""
    body = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + exp_offset, "n": uuid.uuid4().hex}).encode())
    return "e30." + body.decode().rstrip("=") + ".sig"


def _reply(status_code: int, payload: Any = None, *, headers: dict[str, str] | None = None,
           url: str = "") -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(payload if payload is not None else {}).encode()
    response.headers["content-type"] = "application/json"
    response.headers.update(headers or {})
    response.url = url
    response.raw = io.BytesIO()
    return response


H1, H2 = "mr_" + "a" * 32 + ".first-handle", "mr_" + "a" * 32 + ".second-handle"
EXPIRED_401 = {"WWW-Authenticate": 'Bearer error="invalid_token", error_description="token expired"'}


class _Api:
    """Fake API: ``requests.request`` answers per Authorization; ``requests.post`` is /auth/refresh."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, valid: set[str], refresh: Any) -> None:
        self.valid = valid
        self.refresh = refresh
        self.sent: list[dict[str, Any]] = []
        self.refreshes: list[dict[str, Any]] = []
        monkeypatch.setattr(_api.requests, "request", self._request)
        monkeypatch.setattr(_api.requests, "post", self._post)

    def _request(self, method: str, url: str, headers: dict[str, str] | None = None, **kwargs: Any) -> requests.Response:
        files = kwargs.get("files") or {}
        body = {name: f.read() for name, f in files.items()} if files else None
        self.sent.append({"url": url, "auth": (headers or {}).get("Authorization"), "files": body})
        token = ((headers or {}).get("Authorization") or "")[len("Bearer "):]
        if token in self.valid:
            return _reply(200, {"ok": True}, url=url)
        return _reply(401, {"detail": "token expired"}, headers=EXPIRED_401, url=url)

    def _post(self, url: str, headers: dict[str, str] | None = None, json: Any = None, **_k: Any) -> requests.Response:
        self.refreshes.append({"url": url, "auth": (headers or {}).get("Authorization"),
                               "handle": (json or {}).get("refresh_handle")})
        result = self.refresh(url, headers) if callable(self.refresh) else self.refresh
        if isinstance(result, BaseException):
            raise result
        return result


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / ".motet" / "credentials.json"
    monkeypatch.setattr(_auth, "get_credentials_path", lambda: path)
    for name in ("MOTET_JWT_TOKEN", "MOTET_SERVICE_ACCOUNT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return path


def test_an_expired_sign_in_is_refreshed_once_stored_and_retried(monkeypatch, store) -> None:
    old, new = _jwt(-60), _jwt(300)
    _auth.store_credentials(jwt_token=old, refresh_handle=H1, api_url=LOCAL)
    api = _Api(monkeypatch, valid={new}, refresh=_reply(200, {"access_token": new, "id_token": "id", "refresh_handle": H2}))

    response = api_request("GET", f"{LOCAL}/api/v1/agents", headers=_auth.get_api_headers(LOCAL))

    assert response.status_code == 200
    assert [s["auth"] for s in api.sent] == [f"Bearer {old}", f"Bearer {new}"]
    assert api.refreshes == [{"url": f"{LOCAL}/api/v1/auth/refresh", "auth": None, "handle": H1}]
    assert _auth.get_stored_jwt(LOCAL) == new
    assert _auth._stack(LOCAL)["refresh_handle"] == H2


def test_a_refused_refresh_says_sign_in_again_once_and_never_loops(monkeypatch, store) -> None:
    old = _jwt(-60)
    _auth.store_credentials(jwt_token=old, refresh_handle=H1, api_url=LOCAL)
    api = _Api(monkeypatch, valid=set(), refresh=_reply(401, {"detail": "Refresh token not found. Please log in again."}))

    with pytest.raises(CliError) as exc:
        api_request("POST", f"{LOCAL}/api/v1/commands", headers=_auth.get_api_headers(LOCAL), json={"x": 1})

    assert exc.value.message == (
        f"Your sign-in to {LOCAL} has expired: run motet auth login --api-url {LOCAL}")
    assert exc.value.kind == "auth"
    assert len(api.refreshes) == 1
    assert len(api.sent) == 1  # no retry without a new token
    assert _auth.get_stored_jwt(LOCAL) == old
    assert "refresh_handle" not in _auth._stack(LOCAL)  # the refused handle is forgotten


def test_a_refreshed_token_that_is_refused_too_is_an_expiry_not_a_loop(monkeypatch, store) -> None:
    _auth.store_credentials(jwt_token=_jwt(-60), refresh_handle=H1, api_url=LOCAL)
    api = _Api(monkeypatch, valid=set(), refresh=_reply(200, {"access_token": _jwt(300), "refresh_handle": H2}))

    with pytest.raises(CliError, match="has expired: run motet auth login"):
        api_request("GET", f"{LOCAL}/api/v1/agents", headers=_auth.get_api_headers(LOCAL))

    assert len(api.refreshes) == 1
    assert len(api.sent) == 2


@pytest.mark.parametrize("payload", [{"token": "alias-only", "refresh_handle": H2}, {"access_token": "", "refresh_handle": H2},
                                     {"access_token": "t.t.t"}])
def test_a_refresh_without_an_access_token_is_an_expiry(monkeypatch, store, payload) -> None:
    _auth.store_credentials(jwt_token=_jwt(-60), refresh_handle=H1, api_url=LOCAL)
    _Api(monkeypatch, valid=set(), refresh=_reply(200, payload))
    with pytest.raises(CliError, match="has expired"):
        api_request("GET", f"{LOCAL}/api/v1/agents", headers=_auth.get_api_headers(LOCAL))


def test_a_5xx_or_unreachable_refresh_is_not_an_expiry(monkeypatch, store) -> None:
    _auth.store_credentials(jwt_token=_jwt(-60), refresh_handle=H1, api_url=LOCAL)
    _Api(monkeypatch, valid=set(), refresh=_reply(503, {"detail": "keycloak down"}))
    with pytest.raises(CliError) as exc:
        api_request("GET", f"{LOCAL}/api/v1/agents", headers=_auth.get_api_headers(LOCAL))
    assert exc.value.kind == "api" and exc.value.status == 503
    assert _auth._stack(LOCAL)["refresh_handle"] == H1  # kept for the next try

    _Api(monkeypatch, valid=set(), refresh=requests.exceptions.ConnectionError("[Errno 61] Connection refused"))
    with pytest.raises(CliError) as exc:
        api_request("GET", f"{LOCAL}/api/v1/agents", headers=_auth.get_api_headers(LOCAL))
    assert exc.value.kind == "connection"


def test_env_and_service_account_tokens_are_never_refreshed(monkeypatch, store) -> None:
    monkeypatch.setenv("MOTET_JWT_TOKEN", _jwt(-60))
    api = _Api(monkeypatch, valid=set(), refresh=_reply(200, {"access_token": _jwt(300)}))
    with pytest.raises(CliError) as exc:
        api_request("GET", f"{LOCAL}/api/v1/agents", headers=_auth.get_api_headers(LOCAL))
    assert exc.value.kind == "api" and exc.value.status == 401
    assert f"motet auth login --api-url {LOCAL}" in (exc.value.hint or "")
    assert api.refreshes == []

    monkeypatch.delenv("MOTET_JWT_TOKEN")
    _auth.store_credentials(sa_token="sa_abc", api_url=LOCAL)
    with pytest.raises(CliError):
        api_request("GET", f"{LOCAL}/api/v1/agents", headers=_auth.get_api_headers(LOCAL))
    assert api.refreshes == []


def test_a_401_for_a_live_token_is_not_refreshed(monkeypatch, store) -> None:
    live = _jwt(3600)
    _auth.store_credentials(jwt_token=live, refresh_handle=H1, api_url=LOCAL)
    api = _Api(monkeypatch, valid=set(), refresh=_reply(200, {"access_token": _jwt(300)}))
    monkeypatch.setattr(_api.requests, "request",
                        lambda m, u, headers=None, **k: _reply(401, {"detail": "principal disabled"}, url=u))
    with pytest.raises(CliError) as exc:
        api_request("GET", f"{LOCAL}/api/v1/agents", headers=_auth.get_api_headers(LOCAL))
    assert exc.value.kind == "api"
    assert api.refreshes == []


def test_a_token_another_process_refreshed_is_used_without_a_second_refresh(monkeypatch, store) -> None:
    old, theirs = _jwt(-60), _jwt(300)
    _auth.store_credentials(jwt_token=old, refresh_handle=H1, api_url=LOCAL)
    headers = _auth.get_api_headers(LOCAL)
    api = _Api(monkeypatch, valid={theirs}, refresh=_reply(500, {}))
    real_request = api._request

    def request_then_other_process_refreshes(method, url, headers=None, **kwargs):
        response = real_request(method, url, headers=headers, **kwargs)
        if len(api.sent) == 1:
            with _auth.sign_in_for_update(LOCAL) as entry:  # another process refreshed
                entry.update(jwt_token=theirs, refresh_handle=H2, replaced_jwt_sha256=_auth.sha256_text(old))
        return response

    monkeypatch.setattr(_api.requests, "request", request_then_other_process_refreshes)
    assert api_request("GET", f"{LOCAL}/api/v1/agents", headers=headers).status_code == 200
    assert api.refreshes == []
    assert api.sent[-1]["auth"] == f"Bearer {theirs}"


def test_two_stacks_refresh_independently(monkeypatch, store) -> None:
    local_old, remote_old, remote_new = _jwt(-60), _jwt(-60), _jwt(300)
    _auth.store_credentials(jwt_token=local_old, refresh_handle=H1, api_url=LOCAL)
    _auth.store_credentials(jwt_token=remote_old, refresh_handle=H1, api_url=REMOTE)
    api = _Api(monkeypatch, valid={remote_new}, refresh=_reply(200, {"access_token": remote_new, "refresh_handle": H2}))

    api_request("GET", f"{REMOTE}/api/v1/agents", headers=_auth.get_api_headers(REMOTE))

    assert api.refreshes == [{"url": f"{REMOTE}/api/v1/auth/refresh", "auth": None, "handle": H1}]
    assert _auth.get_stored_jwt(REMOTE) == remote_new
    assert _auth.get_stored_jwt(LOCAL) == local_old


def test_a_retried_upload_sends_the_whole_file(monkeypatch, store) -> None:
    new = _jwt(300)
    _auth.store_credentials(jwt_token=_jwt(-60), refresh_handle=H1, api_url=LOCAL)
    api = _Api(monkeypatch, valid={new}, refresh=_reply(200, {"access_token": new, "refresh_handle": H2}))
    api_request("POST", f"{LOCAL}/api/v1/artifacts", headers=_auth.get_api_headers(LOCAL),
                files={"file": io.BytesIO(b"payload")})
    assert [s["files"] for s in api.sent] == [{"file": b"payload"}, {"file": b"payload"}]


def test_a_sign_in_without_a_refresh_handle_is_not_renewed(monkeypatch, store) -> None:
    _auth.store_credentials(jwt_token=_jwt(-60), api_url=LOCAL)  # auth store-token: no handle
    api = _Api(monkeypatch, valid=set(), refresh=_reply(200, {"access_token": _jwt(300), "refresh_handle": H2}))
    with pytest.raises(CliError, match="has expired"):
        api_request("GET", f"{LOCAL}/api/v1/agents", headers=_auth.get_api_headers(LOCAL))
    assert api.refreshes == []


def test_a_new_sign_in_replaces_the_handle_and_the_replaced_hash(store) -> None:
    _auth.store_credentials(jwt_token=_jwt(300), refresh_handle=H1, api_url=LOCAL)
    with _auth.sign_in_for_update(LOCAL) as entry:
        entry["replaced_jwt_sha256"] = "old"
    _auth.store_credentials(jwt_token=_jwt(300), api_url=LOCAL)
    entry = _auth._stack(LOCAL)
    assert "refresh_handle" not in entry and "replaced_jwt_sha256" not in entry


def test_refresh_disabled_for_the_auth_endpoints(monkeypatch, store) -> None:
    _auth.store_credentials(jwt_token=_jwt(-60), refresh_handle=H1, api_url=LOCAL)
    api = _Api(monkeypatch, valid=set(), refresh=_reply(200, {"access_token": _jwt(300)}))
    with pytest.raises(CliError):
        api_request("GET", f"{LOCAL}/api/v1/auth/logout", headers=_auth.get_api_headers(LOCAL),
                    retry_on_401_refresh=False)
    assert api.refreshes == []


def _response(status_code: int = 200) -> requests.Response:
    """Create a minimal requests response for api_request tests."""
    response = requests.Response()
    response.status_code = status_code
    response._content = b"{}"
    response.headers["content-type"] = "application/json"
    return response


def test_api_request_removes_content_type_for_multipart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multipart uploads let requests set Content-Type with the boundary."""
    captured: dict[str, Any] = {}

    def fake_request(method: str, url: str, **kwargs: Any) -> requests.Response:
        captured.update({"method": method, "url": url, **kwargs})
        return _response()

    monkeypatch.setattr("requests.request", fake_request)

    api_request(
        "POST",
        "https://example.test/api/v1/deploy/upload",
        headers={
            "Authorization": "Bearer token",
            "Content-Type": "application/json",
        },
        files={"bundle": ("bundle.zip", b"zip", "application/zip")},
    )

    assert captured["headers"] == {"Authorization": "Bearer token"}


def test_api_request_preserves_content_type_for_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """JSON requests still use application/json headers."""
    captured: dict[str, Any] = {}

    def fake_request(method: str, url: str, **kwargs: Any) -> requests.Response:
        captured.update({"method": method, "url": url, **kwargs})
        return _response()

    monkeypatch.setattr("requests.request", fake_request)

    api_request(
        "POST",
        "https://example.test/api/v1/deploy",
        headers={"Authorization": "Bearer token"},
        json={"repo_url": "https://example.test/repo.git"},
    )

    assert captured["headers"] == {
        "Authorization": "Bearer token",
        "Content-Type": "application/json",
    }
