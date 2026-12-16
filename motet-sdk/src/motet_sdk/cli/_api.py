"""
Motet - CLI API Request Helper

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    The one HTTP path for CLI commands that call the REST API. Ensures
    consistent error handling (``CliError`` with ``kind="api"``, the status
    and the API's public error body as ``details`` on 4xx/5xx,
    ``kind="connection"`` when the API cannot be reached), refresh of an
    expired stored sign-in, and timeout behavior. All exit 1; with ``--json``
    the root group prints them as the JSON error document (``_output``).

Dependencies:
    - requests: HTTP client
    - click: the --api-url option
    - motet_sdk.cli._auth: the stored sign-in for the API a request goes to
    - motet_sdk.cli._output: CliError and the connection error wording

Usage:
    from motet_sdk.cli._api import api_request, tenant_params
    r = api_request("GET", f"{base}/api/v1/schedules", headers=headers, params=tenant_params(tenant_id))
    data = r.json()

Notes:
    - A 401 is refreshed only when the request carried the JWT stored for
      its API (the URL before ``/api/``) and the 401 says the token expired
      (``WWW-Authenticate`` or detail) or its ``exp`` is past. One refresh,
      one retry, never a loop.
    - A refused refresh (4xx) or a 401 on the retry is ``kind="auth"``:
      "Your sign-in to <url> has expired: run motet auth login
      --api-url <url>". A connection error or a 5xx on refresh is not an
      expiry and fails as such.
    - The refresh sends the sign-in's stored refresh handle
      (``refresh_handle``), never the access token, and stores the new
      token and the new handle it answers. It runs under the credentials
      lock: if another CLI process refreshed the same sign-in first (the
      store keeps the hash of the token it replaced), its stored token is
      used and no handle is sent twice. A sign-in without a handle (one
      stored with ``auth store-token``) is not renewed.
"""

from __future__ import annotations

from typing import Any, Optional

import click
import requests

from ._auth import is_stored_sign_in, jwt_expired, sha256_text, sign_in_for_update, stack_key
from ._output import CliError, base_url, connection_error

DEFAULT_TIMEOUT_SECONDS = 30


def _headers_for_request(
    headers: Optional[dict[str, str]],
    kwargs: dict[str, Any],
) -> dict[str, str]:
    """Return request headers adjusted for the body encoding."""
    request_headers = dict(headers or {})
    if kwargs.get("files") is not None:
        # Let requests add multipart/form-data with the generated boundary.
        request_headers.pop("Content-Type", None)
    elif kwargs.get("json") is not None:
        request_headers.setdefault("Content-Type", "application/json")
    return request_headers


def _api_base(url: str) -> str:
    """The API base URL of a request URL: everything before ``/api/`` (else ``scheme://host[:port]``)."""
    marker = url.find("/api/")
    return url[:marker] if marker > 0 else base_url(url)


def _bearer(headers: Optional[dict[str, str]]) -> str:
    auth = (headers or {}).get("Authorization") or ""
    return auth[len("Bearer "):].strip() if auth.startswith("Bearer ") else ""


def _says_token_expired(response: requests.Response) -> bool:
    """True when a 401 names an expired token (``WWW-Authenticate`` or the error detail)."""
    if "expired" in (response.headers.get("WWW-Authenticate") or "").lower():
        return True
    try:
        body = response.json()
    except ValueError:
        return False
    detail = body.get("detail") if isinstance(body, dict) else None
    return isinstance(detail, str) and "expired" in detail.lower()


def sign_in_expired(api_base: str) -> CliError:
    """The one-line failure for a stored sign-in that can no longer be refreshed."""
    key = stack_key(api_base)
    return CliError(f"Your sign-in to {key} has expired: run motet auth login --api-url {key}",
                    kind="auth", status=401)


def _refreshed_token(api_base: str, token: str, timeout: int) -> Optional[str]:
    """A new access token for the sign-in stored for ``api_base``, or None when the session has ended.

    One ``POST /api/v1/auth/refresh`` with the stored refresh handle, under
    the credentials lock; the new token and handle replace the stored ones.
    When another CLI process already refreshed this sign-in, its token is
    used and no refresh is sent. A refused refresh forgets the handle. A
    connection error or a 5xx is not an expiry and raises as usual, with
    the stored sign-in unchanged.
    """
    with sign_in_for_update(api_base) as entry:
        current = entry.get("jwt_token")
        if not current:
            return None
        if current != token and not jwt_expired(current):
            return str(current)
        handle = entry.get("refresh_handle")
        if not handle:
            return None
        refresh_url = f"{api_base}/api/v1/auth/refresh"
        try:
            r = requests.post(refresh_url, json={"refresh_handle": handle}, timeout=timeout)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            raise connection_error(exc, refresh_url) from exc
        if r.status_code >= 500:
            raise api_error(r)
        try:
            body = r.json() if r.status_code == 200 else {}
        except ValueError:
            body = {}
        new_token = body.get("access_token") if isinstance(body, dict) else None
        new_handle = body.get("refresh_handle") if isinstance(body, dict) else None
        if not new_token or not new_handle:
            entry.pop("refresh_handle", None)
            return None
        entry["jwt_token"] = str(new_token)
        entry["refresh_handle"] = str(new_handle)
        entry["replaced_jwt_sha256"] = sha256_text(str(current))
        return str(new_token)


def _rewind(kwargs: dict[str, Any]) -> None:
    """Seek file bodies back to the start so a retried request sends them whole."""
    bodies = list((kwargs.get("files") or {}).values()) if isinstance(kwargs.get("files"), dict) else []
    bodies.append(kwargs.get("data"))
    for body in bodies:
        handle = body[1] if isinstance(body, tuple) and len(body) > 1 else body
        if hasattr(handle, "seek"):
            try:
                handle.seek(0)
            except (OSError, ValueError):
                pass


def _send(method: str, url: str, headers: dict[str, str], timeout: int, kwargs: dict[str, Any]) -> requests.Response:
    try:
        return requests.request(method, url, headers=headers, timeout=timeout, **kwargs)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
        raise connection_error(exc, url) from exc


def api_request(
    method: str,
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    retry_on_401_refresh: bool = True,
    **kwargs: Any,
) -> requests.Response:
    """
    Perform an API request; raise ``CliError`` on 4xx/5xx (``kind="api"``) or when the
    API cannot be reached (``kind="connection"``).

    When the request carries the sign-in stored for its API and gets a 401 for an
    expired token, the token is refreshed once (``POST /api/v1/auth/refresh``),
    stored, and the request is sent once more. A refused refresh, or a 401 on the
    retry, raises ``sign_in_expired`` (``kind="auth"``). Tokens from the
    environment and service-account tokens are never refreshed.
    """
    request_headers = _headers_for_request(headers, kwargs)
    response = _send(method, url, request_headers, timeout, kwargs)
    if response.status_code == 401 and retry_on_401_refresh:
        token = _bearer(headers)
        api_base = _api_base(url)
        if is_stored_sign_in(api_base, token) and (_says_token_expired(response) or jwt_expired(token)):
            response.close()
            new_token = _refreshed_token(api_base, token, timeout)
            if not new_token:
                raise sign_in_expired(api_base)
            retry_headers = {**request_headers, "Authorization": f"Bearer {new_token}"}
            _rewind(kwargs)
            response = _send(method, url, retry_headers, timeout, kwargs)
            if response.status_code == 401:
                raise sign_in_expired(api_base)
    if response.status_code >= 400:
        raise api_error(response)
    return response


def api_error(response: requests.Response) -> CliError:
    """The ``CliError`` for a 4xx/5xx answer.

    The message is the API's ``detail``. A public error body (``code``,
    ``retryable``, ``retry_after_seconds``, ``error_type``, and for a command
    its ``result``) is kept whole as ``details``, and a retryable one says
    when to retry.
    """
    body: Any = None
    if response.headers.get("content-type", "").startswith("application/json"):
        try:
            body = response.json()
        except ValueError:
            body = None
    detail: Any = body.get("detail", body.get("message", response.text)) if isinstance(body, dict) else response.text
    if isinstance(detail, list):
        detail = "; ".join(str(d) for d in detail)
    hint = None
    if response.status_code == 401:
        where = _api_base(str(getattr(response, "url", "") or ""))
        login = f"motet auth login --api-url {stack_key(where)}" if where else "motet auth login"
        hint = f"Sign in with '{login}', or check MOTET_JWT_TOKEN / MOTET_SERVICE_ACCOUNT_TOKEN."
    code = body.get("code") if isinstance(body, dict) else None
    if code in ("organization_required", "organization_not_member"):
        hint = ("Name the organization with 'motet --org <org> ...' or MOTET_ORGANIZATION, or set a default "
                "with 'motet org use <org>'; 'motet org list' shows yours.")
    if isinstance(body, dict) and body.get("retryable"):
        wait = body.get("retry_after_seconds")
        hint = f"Retry in {wait} s." if wait else "Retrying may succeed."
    return CliError(f"API error {response.status_code}: {detail}", kind="api", status=response.status_code,
                    hint=hint, details=body if isinstance(body, dict) else None)


def tenant_params(tenant_id: Optional[str]) -> dict[str, str]:
    """The query parameters a command's ``--tenant-id`` adds: ``{"tenant_id": ...}``, or none without it."""
    return {"tenant_id": tenant_id} if tenant_id else {}


def normalize_base_url(api_url: str) -> str:
    """Strip trailing slash from API base URL."""
    return api_url.rstrip("/")


def get_default_api_url() -> str:
    """Default API URL: env MOTET_API_URL, then ~/.motet/config.json, then http://localhost:8000."""
    from ._config import get_default_api_url as _get
    return _get()


def api_url_option():
    """Click option for --api-url with default from setup/env."""
    return click.option(
        "--api-url",
        default=get_default_api_url,
        help="API base URL (default: from 'motet setup' or MOTET_API_URL or http://localhost:8000)",
    )
