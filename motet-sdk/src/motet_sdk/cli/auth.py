"""
Motet - Auth CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-15

Description:
    CLI for signing the CLI in to a Motet API and managing that sign-in:
    login (browser sign-in received by the CLI itself, or a device sign-in
    for a machine without a browser), store-token, logout, status and
    check. Each API URL keeps its own sign-in
    (``_auth.stack_key``); every command acts on the one for ``--api-url``.

Dependencies:
    - click: CLI framework
    - http.server: the one-shot listener on 127.0.0.1 that receives the
      sign-in code from the browser
    - motet_sdk.cli._auth: the per-URL credential store and request headers
    - motet_sdk.cli._api: api_request (refresh on an expired sign-in)
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet auth login --api-url https://motet.example.com
    motet auth login --device           # no browser here: enter a code on any device
    motet auth store-token --api-url https://motet.example.com --stdin
    motet auth status
    motet auth logout
    export MOTET_JWT_TOKEN=$(motet auth token)

Notes:
    - ``login`` listens on 127.0.0.1 on a random port and keeps a random
      verifier in memory. It sends the port and the verifier's SHA-256 to
      ``GET /api/v1/auth/login``. After sign-in the API sends the browser to
      ``http://127.0.0.1:<port>/callback?code=...`` with a one-time code
      (two minutes, single use); the CLI redeems it with the verifier at
      ``POST /api/v1/auth/cli-token`` for the access token and the
      sign-in's refresh handle (both stored; the handle renews the sign-in
      and is replaced at each renewal), lists its organizations
      (``/api/v1/identity/organizations``), checks it with
      ``/api/v1/identity/me`` in one of them, stores it for that URL and
      prints "Signed in to <url> as <principal>". With several
      organizations it says which one commands act in, or how to choose
      one (``motet org use``). The token never appears in a URL, the
      browser or a server log; the callback page clears the code from the
      address bar. The listener logs no requests and stops after one
      callback or ``--timeout``
    - ``login --device`` asks ``POST /api/v1/auth/device`` for a code with
      the challenge of a secret it keeps in memory, prints where to enter
      the code (any browser, any device), and polls
      ``POST /api/v1/auth/device/token`` with the secret at the interval it
      was given until the person has signed in; it stores the token and
      refresh handle as ``login`` does. For a machine without a browser
      (SSH) or a coding agent's person to approve; CI uses a ``deploy``
      service account
    - ``store-token`` stores a token it is given; it has no refresh handle
      and works until it expires
    - ``logout`` renews an expired sign-in first, so the server ends its
      refresh sessions
    - ``token`` prints the stored JWT for scripts; an expired one is
      refreshed first through ``api_request`` (one identity call)
"""

from __future__ import annotations

import base64
import hashlib
import html
import os
import secrets
import socketserver
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlsplit

import click
import requests

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import (
    ORGANIZATION_HEADER,
    clear_credentials,
    default_organization,
    get_api_headers,
    get_stored_jwt,
    get_stored_token,
    jwt_expired,
    requested_organization,
    stack_key,
    store_credentials,
    stored_stacks,
)
from ._output import CliError, emit_json, json_option
from .org import list_organizations

API_TIMEOUT = 15
LOGIN_WAIT_SECONDS = 300
LOOPBACK_HOST = "127.0.0.1"


@click.group("auth")
def auth_group() -> None:
    """Sign the CLI in to a Motet API and manage that sign-in."""
    pass


def _pkce_pair() -> tuple[str, str]:
    """A random verifier and its base64url SHA-256 challenge (no padding)."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    return verifier, challenge


class _LoopbackServer(HTTPServer):
    """One-shot listener on 127.0.0.1 for the sign-in callback."""

    def __init__(self, on_code: Callable[[str], str]) -> None:
        self.on_code = on_code
        self.outcome: Optional[tuple[str, Any]] = None
        super().__init__((LOOPBACK_HOST, 0), _CallbackHandler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind resolves the host name; a loopback listener needs no lookup.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = LOOPBACK_HOST, self.server_address[1]


class _CallbackHandler(BaseHTTPRequestHandler):
    """Answers ``GET /callback?code=...`` once; anything else is 404."""

    server: _LoopbackServer
    timeout = 10  # a connection that sends nothing cannot hold the login

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        parts = urlsplit(self.path)
        if parts.path != "/callback":
            self._page(404, "Not found.")
            return
        codes = parse_qs(parts.query).get("code") or []
        if self.server.outcome is not None or len(codes) != 1 or not codes[0]:
            self._page(400, "This link is not for a sign-in this motet is waiting for.")
            return
        try:
            label = self.server.on_code(codes[0])
        except Exception as exc:  # reported in the terminal by login
            self.server.outcome = ("error", exc)
            self._page(400, "Sign-in did not complete. See your terminal.")
            return
        self.server.outcome = ("ok", label)
        self._page(200, f"Signed in as {label}. You can close this tab and return to your terminal.")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Log nothing: the request line holds the one-time code."""

    def _page(self, status: int, message: str) -> None:
        body = (
            "<!doctype html><html><head><meta charset=\"utf-8\"><title>motet sign-in</title></head>"
            "<body style=\"font-family:system-ui,sans-serif;padding:2rem\">"
            f"<p>{html.escape(message)}</p>"
            "<script>history.replaceState(null,'','/callback');</script></body></html>"
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)


def _login_location(base: str, params: dict[str, Any]) -> str:
    """Start sign-in at ``GET /api/v1/auth/login`` and return the identity provider URL it redirects to."""
    try:
        r = requests.get(f"{base}/api/v1/auth/login", params=params, allow_redirects=False, timeout=API_TIMEOUT)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
        from ._output import connection_error

        raise connection_error(exc, base) from exc
    if r.status_code not in (301, 302, 303, 307, 308):
        detail: Any = r.text
        if r.headers.get("content-type", "").startswith("application/json"):
            try:
                detail = r.json().get("detail", r.text)
                if isinstance(detail, list):
                    detail = "; ".join(str(x) for x in detail)
            except ValueError:
                pass
        msg = f"Login start failed ({r.status_code}): {detail}"
        if r.status_code == 500:
            msg += "\nCheck API server logs for the traceback (e.g. Redis, Keycloak/MOTET_JWT_* config)."
        raise click.ClickException(msg)
    location = r.headers.get("Location")
    if not location:
        raise click.ClickException("API did not return a login redirect (no Location header).")
    return location


def _open_browser(location: str, no_browser: bool) -> None:
    if not no_browser:
        try:
            import webbrowser

            if webbrowser.open(location):
                click.echo("Opened sign-in in your browser.")
                return
        except Exception as exc:  # no browser on this machine
            click.echo(f"Could not open browser: {exc}", err=True)
    click.echo(f"Open this URL in a browser on this machine:\n  {location}")


def _principal_label(me: dict[str, Any]) -> str:
    who = me.get("email") or me.get("display_name") or me.get("id") or "unknown principal"
    tenant = me.get("tenant_id")
    return f"{who} (tenant {tenant})" if tenant else str(who)


def _redeem(base: str, code: str, verifier: str) -> tuple[str, Optional[str]]:
    """Exchange the one-time code for the access token and refresh handle."""
    r = api_request(
        "POST",
        f"{base}/api/v1/auth/cli-token",
        headers={"Content-Type": "application/json"},
        json={"code": code, "code_verifier": verifier},
        timeout=API_TIMEOUT,
        retry_on_401_refresh=False,
    )
    redeemed = r.json() or {}
    token = redeemed.get("access_token")
    if not token:
        raise CliError("The API returned no access token for this sign-in.", kind="auth")
    return str(token), redeemed.get("refresh_handle") or None


def _who(base: str, token: str) -> dict[str, Any]:
    """Who a new sign-in is, read in one of its organizations.

    The sign-in serves every organization the person belongs to: ``--org`` /
    ``MOTET_ORGANIZATION``, else the stack's default when still a
    membership, else the first. The answer carries the list as
    ``organizations``.
    """
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    organizations = [o["id"] for o in list_organizations(base, headers)]
    wanted = requested_organization() or default_organization(base)
    chosen = wanted if wanted in organizations else (organizations[0] if organizations else None)
    if chosen:
        headers[ORGANIZATION_HEADER] = chosen
    me = api_request(
        "GET",
        f"{base}/api/v1/identity/me",
        headers=headers,
        timeout=API_TIMEOUT,
        retry_on_401_refresh=False,
    ).json()
    me = me if isinstance(me, dict) else {}
    me["organizations"] = organizations
    return me


def _signed_in(base: str, token: str, handle: Optional[str]) -> dict[str, Any]:
    """Read who a new sign-in is, then store it for ``base``."""
    me = _who(base, token)
    store_credentials(jwt_token=token, refresh_handle=handle, api_url=base)
    return me


def _device_sign_in(base: str, wait_seconds: int) -> tuple[str, Optional[str]]:
    """A device sign-in: print where to enter the code, poll until the person has; (token, refresh handle)."""
    verifier, challenge = _pkce_pair()
    started = api_request("POST", f"{base}/api/v1/auth/device", headers={}, json={"code_challenge": challenge},
                          timeout=API_TIMEOUT, retry_on_401_refresh=False).json()
    click.echo(f"On any device, open {started['verification_uri']} and enter the code {started['user_code']}")
    if started.get("verification_uri_complete"):
        click.echo(f"  (or open {started['verification_uri_complete']})")
    interval = max(1, int(started.get("interval") or 5))
    deadline = time.monotonic() + max(1, min(wait_seconds, int(started.get("expires_in") or wait_seconds)))
    click.echo(f"Waiting for the sign-in to {stack_key(base)} (Ctrl-C to stop)…")
    poll_url = f"{base}/api/v1/auth/device/token"
    while time.monotonic() < deadline:
        time.sleep(interval)
        try:
            r = requests.post(poll_url, json={"device_code": started["device_code"], "code_verifier": verifier},
                              timeout=API_TIMEOUT)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            from ._output import connection_error

            raise connection_error(exc, poll_url) from exc
        if r.status_code == 200:
            body = r.json()
            return str(body["access_token"]), body.get("refresh_handle") or None
        try:
            answered = r.json()
        except ValueError:
            answered = {}
        error = answered.get("error") if isinstance(answered, dict) else None
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            interval += 5
            continue
        if r.status_code == 400:
            raise CliError(f"The device sign-in ended: {error or 'refused'}.", kind="auth",
                           hint=f"Run 'motet auth login --device --api-url {stack_key(base)}' again.")
        from ._api import api_error

        raise api_error(r)
    raise CliError(f"No sign-in within {wait_seconds} s.", kind="auth",
                   hint=f"Run 'motet auth login --device --api-url {stack_key(base)}' again.")


def _organization_note(base: str, organizations: list[str]) -> None:
    """Say which organization commands act in when the sign-in serves several."""
    if len(organizations) < 2:
        return
    default = default_organization(base)
    if default in organizations:
        click.echo(f"Commands act in '{default}' (motet org use); your organizations: {', '.join(organizations)}.")
        return
    click.echo(f"You belong to {len(organizations)} organizations: {', '.join(organizations)}.")
    click.echo("Choose the one commands act in: motet org use <org> (or --org <org> on one command).")


def _env_token_note() -> None:
    for name in ("MOTET_JWT_TOKEN", "MOTET_SERVICE_ACCOUNT_TOKEN"):
        if os.getenv(name):
            click.echo(f"Note: {name} is set and is used instead of this sign-in until you unset it.", err=True)


@auth_group.command("login")
@click.option("--device", "device", is_flag=True,
              help="No browser on this machine (SSH, a coding agent): enter a code at the sign-in page on any device.")
@click.option("--no-browser", is_flag=True, help="Print the sign-in URL instead of opening a browser.")
@click.option("--force-login", is_flag=True,
              help="Always show the identity provider's form (to sign in as a different user).")
@click.option("--timeout", "wait_seconds", type=int, default=LOGIN_WAIT_SECONDS, show_default=True,
              help="Seconds to wait for the sign-in.")
@api_url_option()
def login(device: bool, no_browser: bool, force_login: bool, wait_seconds: int, api_url: str) -> None:
    """Sign the CLI in to --api-url (in the browser, or with --device on any device) and store the sign-in."""
    base = normalize_base_url(api_url)
    key = stack_key(base)
    signed_in: dict[str, Any] = {}

    if device:
        token, handle = _device_sign_in(base, wait_seconds)
        me = _signed_in(base, token, handle)
        click.echo(f"Signed in to {key} as {_principal_label(me)}")
        _organization_note(base, list(me.get("organizations") or []))
        _env_token_note()
        return

    params: dict[str, Any] = {"prompt": "login"} if force_login else {}
    verifier, challenge = _pkce_pair()

    def on_code(code: str) -> str:
        token, handle = _redeem(base, code, verifier)
        signed_in["me"] = _signed_in(base, token, handle)
        return _principal_label(signed_in["me"])

    server = _LoopbackServer(on_code)
    try:
        params.update({"cli_port": server.server_port, "cli_code_challenge": challenge})
        _open_browser(_login_location(base, params), no_browser)
        click.echo(f"Waiting for the sign-in to {key} (Ctrl-C to stop)…")
        server.timeout = 1
        deadline = time.monotonic() + max(1, wait_seconds)
        while server.outcome is None and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()

    if server.outcome is None:
        raise CliError(
            f"No sign-in arrived from the browser within {wait_seconds} s.",
            kind="auth",
            hint=f"On a machine without a browser, use 'motet auth login --device --api-url {key}'.",
        )
    kind, value = server.outcome
    if kind == "error":
        if isinstance(value, click.ClickException):
            raise value
        raise CliError(f"Sign-in failed: {type(value).__name__}: {value}", kind="auth")
    click.echo(f"Signed in to {key} as {value}")
    _organization_note(base, list((signed_in.get("me") or {}).get("organizations") or []))
    _env_token_note()


@auth_group.command("store-token")
@click.argument("token", required=False)
@click.option("--stdin", "from_stdin", is_flag=True,
              help="Read token from stdin (e.g. echo $TOKEN | motet auth store-token --stdin)")
@api_url_option()
def store_token(token: Optional[str], from_stdin: bool, api_url: str) -> None:
    """Store a JWT as the sign-in for --api-url; it has no refresh handle and is not renewed."""
    if from_stdin:
        token = sys.stdin.read().strip()
    if not token:
        raise click.UsageError("Provide TOKEN as argument or use --stdin to read from stdin.")
    key = store_credentials(jwt_token=token, api_url=api_url)
    click.echo(f"Token stored for {key}. Commands with that --api-url use it.")
    _env_token_note()


@auth_group.command("token")
@api_url_option()
def print_token(api_url: str) -> None:
    """Print the stored sign-in's access token for --api-url (refreshed first when expired), for curl and scripts.

    Example: export MOTET_JWT_TOKEN=$(motet auth token)
    """
    base = normalize_base_url(api_url)
    key = stack_key(base)
    token = get_stored_jwt(base)
    if not token:
        raise CliError(f"Not signed in to {key}.", kind="auth", hint=f"Run 'motet auth login --api-url {key}'.")
    if jwt_expired(token, skew_seconds=60):
        api_request(
            "GET",
            f"{base}/api/v1/identity/me",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            timeout=API_TIMEOUT,
        )
        token = get_stored_jwt(base) or token
    click.echo(token)


@auth_group.command("check")
@api_url_option()
def check(api_url: str) -> None:
    """Check why login might fail (JWT config, Keycloak, Redis). No auth required."""
    base = normalize_base_url(api_url)
    r = api_request(
        "GET",
        f"{base}/api/v1/auth/check",
        headers={},
        timeout=API_TIMEOUT,
        retry_on_401_refresh=False,
    )
    data = r.json()
    click.echo("Auth login preflight:")
    click.echo(f"  JWT configured:    {data.get('jwt_configured', False)}")
    click.echo(f"  Keycloak resolved: {data.get('keycloak_resolved', False)}")
    click.echo(f"  Redis OK:          {data.get('redis_ok', False)}")
    click.echo(f"  Login ready:       {data.get('login_ready', False)}")
    errors = data.get("errors") or []
    if errors:
        click.echo("")
        for err in errors:
            click.echo(f"  ⚠ {err}", err=True)
        click.echo("")
        click.echo("Fix the issues above, then run: motet auth login", err=True)
    else:
        click.echo("")
        click.echo("All checks passed. Run: motet auth login")


@auth_group.command("logout")
@api_url_option()
def logout(api_url: str) -> None:
    """Sign out of --api-url: end the server session (GET /api/v1/auth/logout) and forget its stored sign-in.

    Sign-ins stored for other API URLs are kept.
    """
    base = normalize_base_url(api_url)
    key = stack_key(base)
    token = (
        get_stored_token(base)
        or os.environ.get("MOTET_JWT_TOKEN")
        or os.environ.get("MOTET_SERVICE_ACCOUNT_TOKEN")
    )
    if token:
        try:
            api_request(
                "GET",
                f"{base}/api/v1/auth/logout",
                headers=get_api_headers(base),
                timeout=API_TIMEOUT,
            )
            click.echo(f"Server session at {key} cleared.")
        except click.ClickException as e:
            click.echo(f"Warning: could not clear server session: {e.format_message()}", err=True)
    else:
        click.echo(f"No token for {key}; skipping server logout.")

    if clear_credentials(base):
        click.echo(f"Stored sign-in for {key} removed.")
    else:
        click.echo(f"No stored sign-in for {key}.")


@auth_group.command("status")
@json_option()
@api_url_option()
def status(as_json: bool, api_url: str) -> None:
    """Show who the CLI acts as at --api-url (stored sign-in, MOTET_JWT_TOKEN or service account).

    An expired stored sign-in is refreshed. Exits 1 when the API refuses the credentials.
    """
    base = normalize_base_url(api_url)
    key = stack_key(base)
    has_stored = bool(get_stored_token(base))
    headers = get_api_headers(base)
    try:
        r = api_request("GET", f"{base}/api/v1/identity/me", headers=headers, timeout=API_TIMEOUT)
    except CliError as e:
        if e.kind == "api" and (e.details or {}).get("code") == "organization_required":
            organizations = [o["id"] for o in list_organizations(base, headers)]
            if as_json:
                emit_json({"api_url": key, "organizations": organizations, "organization": None,
                           "stored_credentials": has_stored})
                return
            click.echo(f"Signed in to {key}; no organization chosen.")
            _organization_note(base, organizations)
            return
        if e.kind == "api" and e.status in (401, 403):
            raise CliError(f"Not signed in to {key} (the API refused the credentials): {e.message}", kind="auth",
                           status=e.status,
                           hint=f"Run 'motet auth login --api-url {key}' or set MOTET_JWT_TOKEN / "
                                "MOTET_SERVICE_ACCOUNT_TOKEN.") from e
        raise
    data = r.json()
    others = [s for s in stored_stacks() if s != key]
    if as_json:
        emit_json({**data, "api_url": key, "stored_credentials": has_stored, "other_stored_sign_ins": others})
        return
    click.echo(f"Signed in to {key} as:")
    click.echo(f"  id:          {data.get('id', '—')}")
    click.echo(f"  tenant_id:   {data.get('tenant_id', '—')}")
    if headers.get(ORGANIZATION_HEADER):
        click.echo(f"  organization: {headers[ORGANIZATION_HEADER]} (--org, MOTET_ORGANIZATION or 'motet org use')")
    click.echo(f"  roles:       {data.get('roles', [])}")
    if data.get("is_platform_admin"):
        click.echo("  admin:       platform (every tenant)")
    elif data.get("is_tenant_admin"):
        click.echo("  admin:       this tenant")
    for item in data.get("ignored_roles") or []:
        click.echo(f"  ignored:     {item.get('role')}: {item.get('reason')}")
    if data.get("display_name"):
        click.echo(f"  display_name: {data['display_name']}")
    if data.get("email"):
        click.echo(f"  email:       {data['email']}")
    if has_stored and not (os.getenv("MOTET_JWT_TOKEN") or os.getenv("MOTET_SERVICE_ACCOUNT_TOKEN")):
        click.echo("  (using the stored sign-in)")
    if others:
        click.echo(f"Also signed in to: {', '.join(others)}")


__all__ = ["auth_group"]
