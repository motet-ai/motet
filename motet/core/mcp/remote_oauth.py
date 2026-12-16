"""
Motet - Remote MCP Server Sign-In

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    How Motet signs in to a tenant's remote MCP server that asks for OAuth
    (MCP authorization): find its authorization server, choose a client,
    and talk to the token, registration and revocation endpoints. Every
    fetch runs in the API's own process, which reaches Valkey, Postgres and
    its internal listener, so each one goes through the endpoint rule and
    the pinned connect (``endpoint_urls``), with no redirects, a timeout
    and a size cap.

    Discovery: the server's ``401`` names its protected-resource metadata
    (``WWW-Authenticate: Bearer resource_metadata=...``, RFC 9728), or the
    well-known URLs beside the server's URL answer it. That metadata names
    the authorization server, whose own metadata (RFC 8414, then OpenID
    discovery) names its endpoints. An authorization server that does not
    list ``S256`` among its PKCE methods is refused.

    The client, in order: the stack's client ID metadata document when the
    authorization server takes one (``client_id`` is that document's
    ``https`` URL, on a stack served over ``https`` only), dynamic
    registration (RFC 7591) when it has a registration endpoint, else a
    client the admin enters. The sign-in record (the metadata and the
    client) is the tenant's vault row ``mcp_server:<server>:client``.

Dependencies:
    - aiohttp: the requests, on a pinned session
    - motet.core.security.endpoint_urls: the endpoint rule and the pinned connect
    - motet.core.mcp.remote_bridge: the local-only private-address setting (allow_private)
    - motet.core.mcp.http_reads: the Bearer challenge and the capped body read

Usage:
    from motet.core.mcp import remote_oauth

    found = await remote_oauth.discover("https://mcp.linear.app/mcp", challenge)
    client = await remote_oauth.choose_client(found, base_url="https://motet.example.com")
    record = remote_oauth.sign_in_record(found, client, base_url="https://motet.example.com")
    answer = await remote_oauth.token_request(record, {"grant_type": "refresh_token", "refresh_token": rt})

Notes:
    - The callback every remote server's sign-in returns to is
      ``<base>/api/v1/oauth/callback``; the metadata document is
      ``<base>/api/v1/oauth/client-metadata.json``.
    - Authorization and token requests carry ``resource`` (RFC 8707): the
      resource the server's metadata names.
    - The protected-resource metadata URL may carry a query (a server whose
      own URL carries its settings names its metadata with them), held to
      the same rule as the server's URL; the authorization server's
      metadata and endpoints carry none.
    - A token request authenticates the client as the record says
      (``client_secret_basic``, ``client_secret_post`` or ``none``).
    - ``post_form`` is the guarded form POST under every token, revocation
      and token-info request, a catalog server's included; secrets go in the
      form or headers, never the URL.
"""

from __future__ import annotations

import base64
import json
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple
from urllib.parse import quote, urlsplit, urlunsplit

import aiohttp
import structlog

from motet.core.mcp.http_reads import parse_bearer_challenge, read_capped

logger = structlog.get_logger(__name__)

CALLBACK_PATH = "/api/v1/oauth/callback"
CLIENT_METADATA_PATH = "/api/v1/oauth/client-metadata.json"
CLIENT_NAME = "Motet"

CLIENT_METADATA_DOCUMENT = "metadata_document"
CLIENT_DYNAMIC = "dynamic"
CLIENT_MANUAL = "manual"

FETCH_TIMEOUT_SECONDS = 10.0
TOKEN_TIMEOUT_SECONDS = 15.0
MAX_RESPONSE_BYTES = 1024 * 1024


class SignInError(Exception):
    """A remote server's sign-in cannot go on; the message says why, in words an admin can act on."""


class ManualClientNeeded(SignInError):
    """The authorization server takes neither a metadata document nor dynamic registration."""


@dataclass
class ServerSignIn:
    """What discovery found: the resource, its authorization server and that server's endpoints."""

    resource: str
    resource_metadata_url: str
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str = ""
    revocation_endpoint: str = ""
    scopes: List[str] = field(default_factory=list)
    client_id_metadata_document_supported: bool = False
    token_endpoint_auth_methods: List[str] = field(default_factory=list)


def _refusal(url: str, *, resolve: bool = True, allow_query: bool = False) -> Optional[str]:
    from motet.core.mcp.remote_bridge import allow_private
    from motet.core.security.endpoint_urls import endpoint_url_refusal

    return endpoint_url_refusal(url, allow_private=allow_private(), resolve=resolve, allow_query=allow_query)


@asynccontextmanager
async def _session(given: Optional[aiohttp.ClientSession] = None) -> AsyncIterator[aiohttp.ClientSession]:
    """``given`` as it is, else a pinned session of its own, closed when the block ends."""
    if given is not None:
        yield given
        return
    from motet.core.mcp.remote_bridge import allow_private
    from motet.core.security.endpoint_urls import pinned_session

    async with pinned_session(allow_private=allow_private()) as own:
        yield own


def _origin_and_path(url: str) -> Tuple[str, str]:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "", "", "")), parts.path.rstrip("/")


def resource_metadata_urls(server_url: str) -> List[str]:
    """Where a server's protected-resource metadata may be, when its challenge does not say (RFC 9728 §3)."""
    origin, path = _origin_and_path(server_url)
    urls = [f"{origin}/.well-known/oauth-protected-resource{path}"] if path else []
    return urls + [f"{origin}/.well-known/oauth-protected-resource"]


def authorization_server_metadata_urls(issuer: str) -> List[str]:
    """Where an authorization server's metadata may be: RFC 8414 first, then OpenID discovery."""
    origin, path = _origin_and_path(issuer)
    if not path:
        return [f"{origin}/.well-known/oauth-authorization-server", f"{origin}/.well-known/openid-configuration"]
    return [f"{origin}/.well-known/oauth-authorization-server{path}",
            f"{origin}/.well-known/openid-configuration{path}",
            f"{origin}{path}/.well-known/openid-configuration"]


async def _read_capped(response: aiohttp.ClientResponse) -> bytes:
    return await read_capped(response, MAX_RESPONSE_BYTES, lambda: SignInError(
        f"{response.url} answered more than {MAX_RESPONSE_BYTES // 1024} KiB"))


async def _fetch_json(session: aiohttp.ClientSession, url: str, *,
                      allow_query: bool = False) -> Optional[Dict[str, Any]]:
    """A JSON object from ``url``, None when it answers anything but 200; raises when the URL is refused."""
    refusal = _refusal(url, allow_query=allow_query)
    if refusal:
        raise SignInError(f"{url} is refused: {refusal}")
    timeout = aiohttp.ClientTimeout(total=FETCH_TIMEOUT_SECONDS)
    async with session.get(url, allow_redirects=False, timeout=timeout,
                           headers={"Accept": "application/json"}) as response:
        if response.status != 200:
            return None
        raw = await _read_capped(response)
    try:
        found = json.loads(raw)
    except ValueError as exc:
        raise SignInError(f"{url} did not answer JSON") from exc
    if not isinstance(found, dict):
        raise SignInError(f"{url} did not answer a JSON object")
    return found


def _same_resource(named: str, server_url: str) -> bool:
    """Whether the resource a server's metadata names covers its URL: the URL itself or a path above it."""
    named_origin, named_path = _origin_and_path(named)
    origin, path = _origin_and_path(server_url)
    return named_origin == origin and (path == named_path or path.startswith(f"{named_path}/"))


def _strings(value: Any) -> List[str]:
    if isinstance(value, str):
        return [s for s in value.split() if s]
    return [str(v) for v in value or [] if str(v).strip()] if isinstance(value, list) else []


async def discover(server_url: str, challenge: str = "", *,
                   session: Optional[aiohttp.ClientSession] = None) -> ServerSignIn:
    """Find the server's authorization server and its endpoints; ``SignInError`` with the reason when it cannot."""
    params = parse_bearer_challenge(challenge)
    async with _session(session) as session:
        metadata, metadata_url = None, ""
        for url in ([params["resource_metadata"]] if params.get("resource_metadata") else
                    resource_metadata_urls(server_url)):
            # The server's own URL may carry its settings, and its challenge names its metadata with them.
            metadata = await _fetch_json(session, url, allow_query=True)
            if metadata is not None:
                metadata_url = url
                break
        if metadata is None:
            raise SignInError("the server names no protected-resource metadata, so its sign-in cannot be found")
        resource = str(metadata.get("resource") or "").strip()
        if not resource or not _same_resource(resource, server_url):
            raise SignInError(f"the server's metadata names another resource ({resource or 'none'})")
        issuers = _strings(metadata.get("authorization_servers"))
        if not issuers:
            raise SignInError("the server's metadata names no authorization server")
        issuer = issuers[0].rstrip("/")
        server_metadata: Optional[Dict[str, Any]] = None
        for url in authorization_server_metadata_urls(issuer):
            server_metadata = await _fetch_json(session, url)
            if server_metadata is not None:
                break
        if server_metadata is None:
            raise SignInError(f"the authorization server {issuer} publishes no metadata")
    named_issuer = str(server_metadata.get("issuer") or "").rstrip("/")
    if named_issuer != issuer:
        raise SignInError(f"the authorization server's metadata names another issuer ({named_issuer or 'none'})")
    if "S256" not in _strings(server_metadata.get("code_challenge_methods_supported")):
        raise SignInError("the authorization server does not support PKCE with S256")
    found = ServerSignIn(
        resource=resource, resource_metadata_url=metadata_url, issuer=issuer,
        authorization_endpoint=str(server_metadata.get("authorization_endpoint") or ""),
        token_endpoint=str(server_metadata.get("token_endpoint") or ""),
        registration_endpoint=str(server_metadata.get("registration_endpoint") or ""),
        revocation_endpoint=str(server_metadata.get("revocation_endpoint") or ""),
        scopes=_strings(params.get("scope")) or _strings(metadata.get("scopes_supported")),
        client_id_metadata_document_supported=server_metadata.get("client_id_metadata_document_supported") is True,
        token_endpoint_auth_methods=_strings(server_metadata.get("token_endpoint_auth_methods_supported")),
    )
    for name in ("authorization_endpoint", "token_endpoint"):
        if not getattr(found, name):
            raise SignInError(f"the authorization server's metadata names no {name.replace('_', ' ')}")
    for name in ("authorization_endpoint", "token_endpoint", "registration_endpoint", "revocation_endpoint"):
        url = getattr(found, name)
        # The browser goes to the authorization endpoint, so only its shape is held to the rule here.
        refusal = url and _refusal(url, resolve=name != "authorization_endpoint")
        if refusal:
            raise SignInError(f"the authorization server's {name.replace('_', ' ')} is refused: {refusal}")
    return found


def callback_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}{CALLBACK_PATH}"


def client_metadata_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}{CLIENT_METADATA_PATH}"


def _client_fields(base_url: str) -> Dict[str, Any]:
    """The client Motet is, as a metadata document and a registration both describe it: public, returning here."""
    return {"client_name": CLIENT_NAME, "redirect_uris": [callback_url(base_url)],
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "token_endpoint_auth_method": "none"}


def client_metadata_document(base_url: str) -> Dict[str, Any]:
    """The stack's client ID metadata document: a public client whose id is the document's own URL."""
    return {"client_id": client_metadata_url(base_url), **_client_fields(base_url)}


def serves_metadata_document(base_url: str) -> bool:
    """Whether an authorization server can fetch this stack's document: ``https`` on a host that is not local."""
    parts = urlsplit(base_url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and host not in ("localhost", "127.0.0.1", "::1") and \
        not host.endswith(".localhost")


def client_method(found: ServerSignIn, base_url: str) -> str:
    """The client a sign-in would use: the metadata document, dynamic registration, or one the admin enters."""
    if found.client_id_metadata_document_supported and serves_metadata_document(base_url):
        return CLIENT_METADATA_DOCUMENT
    if found.registration_endpoint:
        return CLIENT_DYNAMIC
    return CLIENT_MANUAL


async def register_client(found: ServerSignIn, base_url: str, *,
                          session: Optional[aiohttp.ClientSession] = None) -> Dict[str, Any]:
    """Register a client with the authorization server (RFC 7591); its id, secret and how it authenticates."""
    body = _client_fields(base_url)
    if found.scopes:
        body["scope"] = " ".join(found.scopes)
    refusal = _refusal(found.registration_endpoint)
    if refusal:
        raise SignInError(f"the registration endpoint is refused: {refusal}")
    async with _session(session) as session:
        async with session.post(found.registration_endpoint, json=body, allow_redirects=False,
                                timeout=aiohttp.ClientTimeout(total=TOKEN_TIMEOUT_SECONDS)) as response:
            raw = await _read_capped(response)
            if response.status not in (200, 201):
                raise SignInError(f"the authorization server refused to register a client "
                                  f"({response.status}: {raw[:300].decode('utf-8', 'replace')})")
    try:
        answer = json.loads(raw)
    except ValueError as exc:
        raise SignInError("the registration endpoint did not answer JSON") from exc
    client_id = str((answer or {}).get("client_id") or "") if isinstance(answer, dict) else ""
    if not client_id:
        raise SignInError("the registration endpoint answered no client id")
    secret = str(answer.get("client_secret") or "")
    method = str(answer.get("token_endpoint_auth_method") or ("client_secret_basic" if secret else "none"))
    return {"method": CLIENT_DYNAMIC, "client_id": client_id, "client_secret": secret,
            "token_endpoint_auth_method": method}


def manual_client(client_id: str, client_secret: str = "", auth_method: str = "") -> Dict[str, Any]:
    """A client the admin registered with the provider themselves."""
    if not (client_id or "").strip():
        raise SignInError("a client id is needed: this authorization server registers no clients itself")
    method = auth_method or ("client_secret_basic" if client_secret else "none")
    if method not in ("client_secret_basic", "client_secret_post", "none"):
        raise SignInError(f"the client authentication method {method!r} is not one Motet uses")
    return {"method": CLIENT_MANUAL, "client_id": client_id.strip(), "client_secret": client_secret or "",
            "token_endpoint_auth_method": method}


async def choose_client(found: ServerSignIn, base_url: str, *, manual: Optional[Dict[str, Any]] = None,
                        session: Optional[aiohttp.ClientSession] = None) -> Dict[str, Any]:
    """The client to sign in with: the admin's when given, else the metadata document, else a registered one."""
    if manual is not None:
        return manual
    method = client_method(found, base_url)
    if method == CLIENT_METADATA_DOCUMENT:
        return {"method": method, "client_id": client_metadata_url(base_url), "client_secret": "",
                "token_endpoint_auth_method": "none"}
    if method == CLIENT_DYNAMIC:
        return await register_client(found, base_url, session=session)
    raise ManualClientNeeded("this authorization server registers no clients and takes no client metadata "
                             "document: register a client with the provider and enter its client id")


def sign_in_record(found: ServerSignIn, client: Dict[str, Any], *, base_url: str,
                   scopes: Optional[List[str]] = None) -> Dict[str, Any]:
    """The tenant's sign-in record for one server: the endpoints, the scopes, the client and its callback."""
    record = asdict(found)
    if scopes is not None:
        record["scopes"] = list(scopes)
    record.update(client=dict(client), redirect_uri=callback_url(base_url))
    return record


def _client_auth(record: Dict[str, Any], data: Dict[str, str]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """The form and headers a token-endpoint request authenticates the record's client with."""
    client = dict(record.get("client") or {})
    form, headers = {**data, "client_id": str(client.get("client_id") or "")}, {"Accept": "application/json"}
    secret, method = str(client.get("client_secret") or ""), str(client.get("token_endpoint_auth_method") or "none")
    if secret and method == "client_secret_post":
        form["client_secret"] = secret
    elif secret:
        pair = f"{quote(form['client_id'], safe='')}:{quote(secret, safe='')}".encode()
        headers["Authorization"] = f"Basic {base64.b64encode(pair).decode()}"
    return form, headers


async def post_form(url: str, form: Dict[str, str], headers: Dict[str, str], *,
                    session: Optional[aiohttp.ClientSession] = None) -> Tuple[int, bytes]:
    """POST a form to an OAuth endpoint under the endpoint rule: (status, body), the body capped. Secrets go in the
    form or headers, never the URL, which a refusal names."""
    refusal = _refusal(url)
    if refusal:
        raise SignInError(f"{url} is refused: {refusal}")
    async with _session(session) as session:
        async with session.post(url, data=form, headers=headers, allow_redirects=False,
                                timeout=aiohttp.ClientTimeout(total=TOKEN_TIMEOUT_SECONDS)) as response:
            return response.status, await _read_capped(response)


async def token_request(record: Dict[str, Any], data: Dict[str, str], *,
                        session: Optional[aiohttp.ClientSession] = None) -> Tuple[int, Dict[str, Any], str]:
    """POST to the record's token endpoint as its client, with its ``resource`` when it names one: (status, JSON
    answer, raw text)."""
    resource = str(record.get("resource") or "")
    form, headers = _client_auth(record, {**data, "resource": resource} if resource else dict(data))
    status, raw = await post_form(str(record.get("token_endpoint") or ""), form, headers, session=session)
    text = raw.decode("utf-8", "replace")
    try:
        answer = json.loads(raw) if raw else {}
    except ValueError:
        answer = {}
    return status, answer if isinstance(answer, dict) else {}, text


async def revoke_token(record: Dict[str, Any], token: str, hint: str, *,
                       session: Optional[aiohttp.ClientSession] = None) -> bool:
    """Revoke a token at the record's revocation endpoint (RFC 7009); False when it names none or refuses."""
    url = str(record.get("revocation_endpoint") or "")
    if not url or not token:
        return False
    form, headers = _client_auth(record, {"token": token, "token_type_hint": hint})
    status, _raw = await post_form(url, form, headers, session=session)
    return status == 200


__all__ = [
    "CALLBACK_PATH", "CLIENT_DYNAMIC", "CLIENT_MANUAL", "CLIENT_METADATA_DOCUMENT", "CLIENT_METADATA_PATH",
    "ManualClientNeeded", "ServerSignIn", "SignInError", "authorization_server_metadata_urls", "callback_url",
    "choose_client", "client_metadata_document", "client_metadata_url", "client_method", "discover",
    "manual_client", "post_form", "register_client", "resource_metadata_urls", "revoke_token",
    "serves_metadata_document", "sign_in_record", "token_request",
]
