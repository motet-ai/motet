"""
Motet - CLI Authentication Helper

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Credentials for CLI commands: the request headers for the API a command
    talks to, and the store of sign-ins in ~/.motet/credentials.json. The
    store keeps one sign-in per API base URL (a "stack"), so a local stack
    and a hosted one stay signed in side by side.

Dependencies:
    - pathlib / json / os: the credentials file
    - fcntl: an advisory lock so concurrent CLI processes do not lose writes
      (skipped where the platform has none)
    - click: the --api-url of the running command; ClickException when no
      credentials can be built

Usage:
    from motet_sdk.cli._auth import get_api_headers, store_credentials, stack_key

    headers = get_api_headers()                  # the running command's --api-url
    headers = get_api_headers("https://motet.example.com")
    store_credentials(jwt_token=token, api_url="http://localhost:8000")
    stack_key("HTTPS://Motet.Example.com:443/")  # "https://motet.example.com"

Notes:
    - Priority: MOTET_JWT_TOKEN > MOTET_SERVICE_ACCOUNT_TOKEN > the stored
      sign-in for the API URL > dev header auth (needs MOTET_TENANT_ID)
    - The API URL is the argument, else the running command's ``--api-url``,
      else the default from ``motet setup`` / MOTET_API_URL
    - ``stack_key`` normalizes a URL to ``scheme://host[:port][/path]``:
      lower-case scheme and host, default ports (80, 443) dropped, no
      trailing slash, query or fragment
    - File layout: ``{"stacks": {"<stack_key>": {"jwt_token": ...,
      "refresh_handle": ..., "service_account_token": ...,
      "replaced_jwt_sha256": ..., "organization": ...}}}``. A file
      without ``stacks`` holds no sign-ins; the next store writes the layout.
      ``refresh_handle`` is the sign-in's refresh credential: each refresh
      replaces it, and the server ends the sign-in when a replaced one is
      sent again, so it is read and rewritten under the lock
      (``sign_in_for_update``). ``replaced_jwt_sha256`` is the hash of the
      token the last refresh replaced, so a request another process sent
      with it still counts as this sign-in
    - The file is written whole to a temporary file created 0600 and renamed
      into place, under an advisory lock on ``credentials.json.lock``
    - X-Project-Id is sent with every kind of credential when
      MOTET_PROJECT_ID is set; without it the API uses the token's project,
      else ``default``
    - X-Motet-Organization (the organization a request acts in) is the
      root ``--org`` / ``MOTET_ORGANIZATION``, else, with the stored sign-in,
      the stack's default from ``motet org use`` (the ``organization``
      field of its entry). A person in several organizations needs one of
      them; the API answers 400 ``organization_required`` otherwise
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterator, Optional
from urllib.parse import urlsplit

import click
import structlog

try:  # POSIX; elsewhere writes go unlocked
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

logger = structlog.get_logger(__name__)

_DEFAULT_PORTS = {"http": 80, "https": 443}
ORGANIZATION_HEADER = "X-Motet-Organization"


def get_credentials_path() -> Path:
    """Path to the stored credentials file."""
    return Path.home() / ".motet" / "credentials.json"


def stack_key(api_url: str) -> str:
    """The key a sign-in is stored under: ``scheme://host[:port][/path]``, normalized."""
    raw = (api_url or "").strip()
    if "://" not in raw:
        raw = f"http://{raw}"
    parts = urlsplit(raw)
    scheme = (parts.scheme or "http").lower()
    host = (parts.hostname or "").lower()
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host if port is None or _DEFAULT_PORTS.get(scheme) == port else f"{host}:{port}"
    path = parts.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def current_api_url() -> str:
    """The running command's ``--api-url``, else the configured default."""
    ctx = click.get_current_context(silent=True)
    while ctx is not None:
        value = ctx.params.get("api_url") if ctx.params else None
        if isinstance(value, str) and value.strip():
            return value.strip()
        ctx = ctx.parent
    from ._config import get_default_api_url

    return get_default_api_url()


def _read_store() -> Dict[str, Any]:
    path = get_credentials_path()
    if not path.exists():
        return {"stacks": {}}
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        logger.debug("Failed to read stored credentials", error=str(exc))
        return {"stacks": {}}
    stacks = data.get("stacks") if isinstance(data, dict) else None
    return {"stacks": stacks if isinstance(stacks, dict) else {}}


def _write_store(store: Dict[str, Any]) -> None:
    path = get_credentials_path()
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(store, f, indent=2)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    path.chmod(0o600)


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    """Hold the credentials lock (advisory, POSIX only) around a read-modify-write."""
    path = get_credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        yield
        return
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _stack(api_url: Optional[str]) -> Dict[str, Any]:
    entry = _read_store()["stacks"].get(stack_key(api_url or current_api_url()))
    return entry if isinstance(entry, dict) else {}


def get_api_headers(api_url: Optional[str] = None) -> Dict[str, str]:
    """
    Request headers for the API at ``api_url`` (default: the running command's ``--api-url``).

    ``MOTET_PROJECT_ID`` adds ``X-Project-Id`` whichever credential is used.

    Priority:
    1. MOTET_JWT_TOKEN environment variable
    2. MOTET_SERVICE_ACCOUNT_TOKEN environment variable
    3. The sign-in stored for that API URL
    4. MOTET_TENANT_ID (required), MOTET_PRINCIPAL_ID (dev mode headers)

    Raises:
        click.ClickException: No token is available and MOTET_TENANT_ID is unset
    """
    headers = _credential_headers(api_url)
    project_id = (os.getenv("MOTET_PROJECT_ID") or "").strip()
    if project_id:
        headers["X-Project-Id"] = project_id
    organization = requested_organization()
    if not organization:
        url = api_url or current_api_url()
        stored = get_stored_jwt(url)
        if stored and headers.get("Authorization") == f"Bearer {stored}":
            organization = default_organization(url)
    if organization:
        headers[ORGANIZATION_HEADER] = organization
    return headers


def requested_organization() -> Optional[str]:
    """The running command's root ``--org``, else ``MOTET_ORGANIZATION``, normalized; None when neither is set."""
    ctx = click.get_current_context(silent=True)
    while ctx is not None:
        value = ctx.params.get("org") if ctx.params else None
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
        ctx = ctx.parent
    return (os.getenv("MOTET_ORGANIZATION") or "").strip().lower() or None


def default_organization(api_url: Optional[str] = None) -> Optional[str]:
    """The organization ``motet org use`` chose for the stored sign-in at ``api_url``, if any."""
    value = _stack(api_url).get("organization")
    return value.strip().lower() if isinstance(value, str) and value.strip() else None


def set_default_organization(organization: Optional[str], api_url: Optional[str] = None) -> str:
    """Store (or with None, clear) the stack's default organization; returns the stack key."""
    key = stack_key(api_url or current_api_url())
    with _locked():
        store = _read_store()
        entry = dict(store["stacks"].get(key) or {})
        if organization:
            entry["organization"] = organization.strip().lower()
        else:
            entry.pop("organization", None)
        store["stacks"][key] = entry
        _write_store(store)
    return key


def _credential_headers(api_url: Optional[str]) -> Dict[str, str]:
    """The content type, API key and the first credential found (see ``get_api_headers``)."""
    headers = {"Content-Type": "application/json"}

    api_key = os.getenv("MOTET_API_KEY") or "dev-key"
    if api_key:
        headers["X-API-Key"] = api_key

    jwt_token = os.getenv("MOTET_JWT_TOKEN")
    if jwt_token:
        headers["Authorization"] = f"Bearer {jwt_token}"
        logger.debug("Using JWT token from MOTET_JWT_TOKEN environment variable")
        return headers

    sa_token = os.getenv("MOTET_SERVICE_ACCOUNT_TOKEN")
    if sa_token:
        headers["Authorization"] = f"Bearer {sa_token}"
        logger.debug("Using service account token from MOTET_SERVICE_ACCOUNT_TOKEN environment variable")
        return headers

    url = api_url or current_api_url()
    token = get_stored_token(url)
    if token:
        headers["Authorization"] = f"Bearer {token}"
        logger.debug("Using stored credentials", api_url=stack_key(url))
        return headers

    # Dev header auth. The tenant is never guessed.
    tenant_id = (os.getenv("MOTET_TENANT_ID") or "").strip()
    if not tenant_id:
        key = stack_key(url)
        raise click.ClickException(
            f"Not signed in to {key}. Run 'motet auth login --api-url {key}', set MOTET_JWT_TOKEN or "
            "MOTET_SERVICE_ACCOUNT_TOKEN, or for dev header auth set MOTET_TENANT_ID "
            "(and optionally MOTET_PRINCIPAL_ID / MOTET_PROJECT_ID)."
        )
    principal_id = (os.getenv("MOTET_PRINCIPAL_ID") or "").strip() or "cli-user"

    headers["X-Principal-Id"] = principal_id
    headers["X-Tenant-Id"] = tenant_id

    logger.debug("Using header-based authentication (dev mode)", principal_id=principal_id, tenant_id=tenant_id)
    return headers


def store_credentials(
    jwt_token: Optional[str] = None,
    sa_token: Optional[str] = None,
    *,
    refresh_handle: Optional[str] = None,
    api_url: Optional[str] = None,
) -> str:
    """
    Store a sign-in for one API URL (default: the running command's ``--api-url``).

    A new ``jwt_token`` replaces the stored sign-in whole: its refresh handle
    is ``refresh_handle`` (none: the sign-in is not renewed). Other stacks'
    sign-ins are kept. Returns the stack key written.
    """
    key = stack_key(api_url or current_api_url())
    with _locked():
        store = _read_store()
        entry = dict(store["stacks"].get(key) or {})
        if jwt_token:
            entry["jwt_token"] = jwt_token
            entry.pop("replaced_jwt_sha256", None)
            if refresh_handle:
                entry["refresh_handle"] = refresh_handle
            else:
                entry.pop("refresh_handle", None)
        if sa_token:
            entry["service_account_token"] = sa_token
        store["stacks"][key] = entry
        _write_store(store)
    logger.debug("Credentials stored", api_url=key, has_jwt=bool(jwt_token), has_sa=bool(sa_token))
    return key


@contextlib.contextmanager
def sign_in_for_update(api_url: str) -> Iterator[Dict[str, Any]]:
    """Hold the credentials lock and yield the stored sign-in for ``api_url`` (a copy, possibly empty).

    What the block leaves in the dict is written back when it exits without
    an error; an error writes nothing. A refresh runs inside it, so two CLI
    processes never send the same refresh handle.
    """
    key = stack_key(api_url)
    with _locked():
        store = _read_store()
        entry = dict(store["stacks"].get(key) or {})
        yield entry
        if entry:
            store["stacks"][key] = entry
        else:
            store["stacks"].pop(key, None)
        _write_store(store)


def sha256_text(value: str) -> str:
    """Hex SHA-256 of ``value`` (what ``replaced_jwt_sha256`` holds)."""
    return _sha256(value)


def clear_credentials(api_url: Optional[str] = None) -> bool:
    """Remove the sign-in for one API URL (default: the running command's ``--api-url``). True when one was removed."""
    key = stack_key(api_url or current_api_url())
    path = get_credentials_path()
    if not path.exists():
        return False
    with _locked():
        store = _read_store()
        if key not in store["stacks"]:
            return False
        del store["stacks"][key]
        _write_store(store)
    logger.debug("Credentials cleared", api_url=key)
    return True


def forget_service_account_token(token: str, api_url: Optional[str] = None) -> bool:
    """Drop ``token`` from one API URL's sign-in when it is the stored service-account token. True when it was."""
    key = stack_key(api_url or current_api_url())
    if not get_credentials_path().exists():
        return False
    with _locked():
        store = _read_store()
        entry = store["stacks"].get(key)
        if not isinstance(entry, dict) or entry.get("service_account_token") != token:
            return False
        entry.pop("service_account_token", None)
        if not entry:
            del store["stacks"][key]
        _write_store(store)
    return True


def get_stored_token(api_url: Optional[str] = None) -> Optional[str]:
    """The stored token (JWT, else service account) for one API URL, or None."""
    entry = _stack(api_url)
    token = entry.get("jwt_token") or entry.get("service_account_token")
    return str(token) if token else None


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def is_stored_sign_in(api_url: str, token: str) -> bool:
    """True when ``token`` is the JWT stored for ``api_url``, or the one its last refresh replaced (another process may have refreshed it)."""
    entry = _stack(api_url)
    if not token or not entry.get("jwt_token"):
        return False
    return token == entry["jwt_token"] or _sha256(token) == entry.get("replaced_jwt_sha256")


def get_stored_jwt(api_url: Optional[str] = None) -> Optional[str]:
    """The stored user sign-in (JWT) for one API URL, or None. Only this kind is refreshed."""
    token = _stack(api_url).get("jwt_token")
    return str(token) if token else None


def stored_stacks() -> list[str]:
    """The API URLs (stack keys) that have a stored sign-in."""
    return sorted(_read_store()["stacks"])


def jwt_expiry(token: str) -> Optional[float]:
    """The ``exp`` claim of a JWT, read without verifying it (the API verifies), or None."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload.encode("ascii"))).get("exp")
    except (IndexError, ValueError, UnicodeError, AttributeError):
        return None
    return float(exp) if isinstance(exp, (int, float)) else None


def jwt_expired(token: str, *, skew_seconds: float = 30.0) -> bool:
    """True when the JWT's ``exp`` is past (allowing ``skew_seconds`` of clock skew)."""
    exp = jwt_expiry(token)
    return exp is not None and exp <= time.time() + skew_seconds


__all__ = [
    "ORGANIZATION_HEADER",
    "clear_credentials",
    "current_api_url",
    "default_organization",
    "forget_service_account_token",
    "get_api_headers",
    "get_credentials_path",
    "get_stored_jwt",
    "get_stored_token",
    "is_stored_sign_in",
    "jwt_expired",
    "jwt_expiry",
    "requested_organization",
    "set_default_organization",
    "sha256_text",
    "sign_in_for_update",
    "stack_key",
    "store_credentials",
    "stored_stacks",
]
