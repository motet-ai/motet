"""
Motet - Auth Login Parameter Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    Unit tests for SSO storage-prefix and OpenID prompt normalization used by
    GET /api/v1/auth/login so Chat Explorer and Manage can keep separate
    Keycloak sessions on the same origin, and for the prefix inferred from
    redirect_uri so a same-tab sign-in replaces the app's session (no
    redirect_uri means Chat Explorer; other targets get no prefix). Checks that
    login accepts only a same-origin redirect_uri and refuses any other with
    400 invalid_redirect_uri before storing OAuth state.

Dependencies:
    - motet.interfaces.api.v1.auth: normalize_storage_prefix, normalize_login_prompt,
      storage_prefix_for_redirect, same_origin_redirect
    - fastapi.testclient: the login endpoint's refusal (Redis is patched)

Usage:
    pytest tests/unit/interfaces/api/test_auth_login_params.py -q

Notes:
    Invalid prefixes are ignored so a bad query cannot write arbitrary
    localStorage keys from the callback page.
"""

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from motet.interfaces.api.shared.errors import PublicHTTPException
from motet.interfaces.api.v1.auth import (
    normalize_login_prompt,
    normalize_storage_prefix,
    same_origin_redirect,
    storage_prefix_for_redirect,
)


def test_normalize_storage_prefix_accepts_app_prefixes() -> None:
    assert normalize_storage_prefix("chat_explorer") == "chat_explorer"
    assert normalize_storage_prefix("admin_dashboard") == "admin_dashboard"


def test_normalize_storage_prefix_rejects_unsafe_values() -> None:
    assert normalize_storage_prefix("") == ""
    assert normalize_storage_prefix(None) == ""
    assert normalize_storage_prefix("Chat_Explorer") == ""
    assert normalize_storage_prefix("chat-explorer") == ""
    assert normalize_storage_prefix("../etc") == ""


def test_normalize_login_prompt_passthrough_and_prefix_default() -> None:
    assert normalize_login_prompt("login") == "login"
    assert normalize_login_prompt("select_account") == "select_account"
    assert normalize_login_prompt(None) is None
    assert normalize_login_prompt("bogus") is None
    assert normalize_login_prompt(None, storage_prefix="chat_explorer") == "login"


def test_storage_prefix_for_redirect_matches_bundled_apps() -> None:
    assert storage_prefix_for_redirect("/chat") == "motet"
    assert storage_prefix_for_redirect("/chat/") == "motet"
    assert storage_prefix_for_redirect("/chat/?c=1") == "motet"
    assert storage_prefix_for_redirect("http://localhost:8000/chat") == "motet"
    assert storage_prefix_for_redirect("/manage") == "motet"
    assert storage_prefix_for_redirect("/manage/workers") == "motet"


def test_storage_prefix_for_redirect_defaults_to_the_shared_ui_sign_in() -> None:
    assert storage_prefix_for_redirect(None) == "motet"
    assert storage_prefix_for_redirect("") == "motet"


def test_storage_prefix_for_redirect_gives_other_targets_no_prefix() -> None:
    assert storage_prefix_for_redirect("/") == ""
    assert storage_prefix_for_redirect("/api/v1/auth/cli-success") == ""
    assert storage_prefix_for_redirect("/chat-old") == ""
    assert storage_prefix_for_redirect("/managers") == ""


BASE = "http://localhost:8000"


def test_same_origin_redirect_keeps_paths() -> None:
    assert same_origin_redirect(None, BASE) is None
    assert same_origin_redirect("  ", BASE) is None
    assert same_origin_redirect("/chat", BASE) == "/chat"
    assert same_origin_redirect("/manage/workers?tab=1#x", BASE) == "/manage/workers?tab=1#x"
    assert same_origin_redirect("/", BASE) == "/"


def test_same_origin_redirect_reduces_own_origin_to_path() -> None:
    assert same_origin_redirect(f"{BASE}/api/v1/auth/cli-success", BASE) == "/api/v1/auth/cli-success"
    assert same_origin_redirect("HTTP://LOCALHOST:8000/manage", BASE) == "/manage"
    assert same_origin_redirect(BASE, BASE) == "/"


@pytest.mark.parametrize(
    "value",
    [
        "https://myapp.example.com/after-login",
        "https://evil.example/api/v1/auth/cli-success",
        "https://localhost:8000/chat",  # same host, other scheme
        "http://localhost:9000/chat",  # same host, other port
        "//evil.example/path",
        "/\\evil.example",
        "javascript:alert(1)",
        "chat-explorer",
        "/chat\nexplorer",
    ],
)
def test_same_origin_redirect_refuses_other_origins(value: str) -> None:
    with pytest.raises(PublicHTTPException) as exc:
        same_origin_redirect(value, BASE)
    assert exc.value.status_code == 400
    assert exc.value.error.code.value == "invalid_redirect_uri"
    assert exc.value.error.retryable is False


def test_login_refuses_cross_origin_redirect_without_storing_state() -> None:
    from motet.interfaces.http import app

    redis = MagicMock()
    with patch("motet.interfaces.api.v1.auth.get_sync_redis_client", return_value=redis):
        response = TestClient(app).get(
            "/api/v1/auth/login",
            params={"redirect_uri": "https://myapp.example.com/after-login"},
            follow_redirects=False,
        )
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["code"] == "invalid_redirect_uri"
    assert body["retryable"] is False
    assert "path on this server" in body["detail"]
    redis.setex.assert_not_called()
