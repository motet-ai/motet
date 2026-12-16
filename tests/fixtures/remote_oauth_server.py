"""
Motet - Fake OAuth MCP Server for unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-31

Description:
    One ``aiohttp`` test server that is both a remote MCP server asking for
    OAuth and its authorization server, the way MCP authorization expects:
    ``POST /mcp`` answers ``401`` with ``WWW-Authenticate: Bearer
    resource_metadata=...`` until it gets a token it issued; the
    protected-resource metadata (RFC 9728) names the authorization server
    ``<base>/auth``, whose metadata (RFC 8414) names its endpoints. The
    authorization endpoint consents at once and sends the browser back with
    a code; the token endpoint checks PKCE (S256), the client and the
    ``resource``, and issues and refreshes tokens; registration (RFC 7591)
    and revocation (RFC 7009) are recorded.

Dependencies:
    - aiohttp.web and aiohttp.test_utils.TestServer

Usage:
    from tests.fixtures.remote_oauth_server import OAuthWorld

    world = await OAuthWorld.start(registration=True)
    url = world.mcp_url        # http://127.0.0.1:<port>/mcp
    await world.close()

Notes:
    - It listens on loopback, so tests turn on
      ``MOTET_MCP_REMOTE_ALLOW_PRIVATE``.
    - ``registration=False`` leaves out the registration endpoint (a server
      that needs a manual client); ``s256=False`` lists no PKCE method;
      ``metadata_document=True`` advertises client ID metadata documents.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

from aiohttp import web
from aiohttp.test_utils import TestServer

TOOLS = [{"name": "list_issues", "description": "List issues", "inputSchema": {"type": "object"},
          "annotations": {"readOnlyHint": True}}]


@dataclass
class OAuthWorld:
    server: TestServer
    registration: bool = True
    s256: bool = True
    metadata_document: bool = False
    expires_in: int = 3600
    clients: Dict[str, str] = field(default_factory=dict)  # client id -> secret ("" for a public client)
    codes: Dict[str, Dict[str, str]] = field(default_factory=dict)
    access: Dict[str, str] = field(default_factory=dict)  # access token -> client id
    refresh: Dict[str, str] = field(default_factory=dict)
    authorize_requests: List[Dict[str, str]] = field(default_factory=list)
    token_requests: List[Dict[str, Any]] = field(default_factory=list)
    registrations: List[Dict[str, Any]] = field(default_factory=list)
    revoked: List[Dict[str, str]] = field(default_factory=list)
    mcp_headers: List[str] = field(default_factory=list)

    @property
    def base(self) -> str:
        return str(self.server.make_url("")).rstrip("/")

    @property
    def mcp_url(self) -> str:
        return f"{self.base}/mcp"

    @property
    def issuer(self) -> str:
        return f"{self.base}/auth"

    @classmethod
    async def start(cls, **options: Any) -> "OAuthWorld":
        app = web.Application()
        world = cls(server=TestServer(app, host="127.0.0.1"), **options)
        app.router.add_post("/mcp", world._mcp)
        app.router.add_get("/.well-known/oauth-protected-resource/mcp", world._resource_metadata)
        app.router.add_get("/.well-known/oauth-authorization-server/auth", world._server_metadata)
        app.router.add_get("/auth/authorize", world._authorize)
        app.router.add_post("/auth/token", world._token)
        app.router.add_post("/auth/register", world._register)
        app.router.add_post("/auth/revoke", world._revoke)
        await world.server.start_server()
        return world

    async def close(self) -> None:
        await self.server.close()

    async def _mcp(self, request: web.Request) -> web.StreamResponse:
        header = request.headers.get("Authorization", "")
        self.mcp_headers.append(header)
        if header.removeprefix("Bearer ") not in self.access:
            challenge = f'Bearer resource_metadata="{self.base}/.well-known/oauth-protected-resource/mcp"'
            return web.Response(status=401, headers={"WWW-Authenticate": challenge})
        body = await request.json()
        if body.get("id") is None:
            return web.Response(status=202)
        if body["method"] == "initialize":
            return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": {"serverInfo": {"name": "t"}}},
                                     headers={"mcp-session-id": "s"})
        return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": {"tools": TOOLS}})

    async def _resource_metadata(self, request: web.Request) -> web.Response:
        return web.json_response({"resource": self.mcp_url, "authorization_servers": [self.issuer],
                                  "scopes_supported": ["issues:read"]})

    async def _server_metadata(self, request: web.Request) -> web.Response:
        found: Dict[str, Any] = {
            "issuer": self.issuer, "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/token", "revocation_endpoint": f"{self.issuer}/revoke",
            "code_challenge_methods_supported": ["S256"] if self.s256 else [],
        }
        if self.registration:
            found["registration_endpoint"] = f"{self.issuer}/register"
        if self.metadata_document:
            found["client_id_metadata_document_supported"] = True
        return web.json_response(found)

    async def _authorize(self, request: web.Request) -> web.Response:
        params = dict(request.query)
        self.authorize_requests.append(params)
        code = secrets.token_urlsafe(8)
        self.codes[code] = params
        target = f"{params['redirect_uri']}?{urlencode({'code': code, 'state': params['state'], 'iss': self.issuer})}"
        raise web.HTTPFound(target)

    def _client(self, request: web.Request, form: Dict[str, str]) -> Optional[str]:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Basic "):
            client_id, _, secret = base64.b64decode(auth[6:]).decode().partition(":")
        else:
            client_id, secret = form.get("client_id", ""), form.get("client_secret", "")
        if client_id not in self.clients or self.clients[client_id] != secret:
            return None
        return client_id

    def _issue(self, client_id: str) -> Dict[str, Any]:
        access, refresh = f"at-{secrets.token_urlsafe(6)}", f"rt-{secrets.token_urlsafe(6)}"
        self.access[access], self.refresh[refresh] = client_id, client_id
        return {"access_token": access, "refresh_token": refresh, "token_type": "Bearer",
                "expires_in": self.expires_in, "scope": "issues:read"}

    async def _token(self, request: web.Request) -> web.Response:
        form = dict(await request.post())
        self.token_requests.append({**form, "authorization": request.headers.get("Authorization", "")})
        client_id = self._client(request, form)
        if client_id is None:
            return web.json_response({"error": "invalid_client"}, status=401)
        if form.get("resource") != self.mcp_url:
            return web.json_response({"error": "invalid_target"}, status=400)
        if form.get("grant_type") == "authorization_code":
            asked = self.codes.pop(form.get("code", ""), None)
            verifier = form.get("code_verifier", "").encode()
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier).digest()).decode().rstrip("=")
            if asked is None or asked.get("code_challenge") != challenge or \
                    asked.get("redirect_uri") != form.get("redirect_uri"):
                return web.json_response({"error": "invalid_grant"}, status=400)
            return web.json_response(self._issue(client_id))
        if form.get("grant_type") == "refresh_token":
            if self.refresh.pop(form.get("refresh_token", ""), None) != client_id:
                return web.json_response({"error": "invalid_grant"}, status=400)
            return web.json_response(self._issue(client_id))
        return web.json_response({"error": "unsupported_grant_type"}, status=400)

    async def _register(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.registrations.append(body)
        client_id = f"dyn-{len(self.clients) + 1}"
        self.clients[client_id] = ""
        return web.json_response({"client_id": client_id, "token_endpoint_auth_method": "none"}, status=201)

    async def _revoke(self, request: web.Request) -> web.Response:
        form = dict(await request.post())
        self.revoked.append(form)
        self.refresh.pop(form.get("token", ""), None)
        return web.Response(status=200)
