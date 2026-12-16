"""
Motet - OCI Image Registry Reads Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    Against a registry running in the test (``aiohttp.web`` on loopback):
    an anonymous read answers the ``401`` with the registry's token service
    and asks again; a tag resolves to the index's digest, the platform's
    manifest and its config's entrypoint and command (the config sent in
    pieces, so a read goes to the body's end); a digest that is not
    there, a registry this stack does not pull from and an image with no
    build for the platform are refused. References parse into registry,
    repository and tag or digest (docker.io's one-part names under
    ``library/``).

Dependencies:
    - pytest (asyncio auto mode), aiohttp.test_utils.TestServer
    - motet.core.mcp.image_registry: the module under test

Usage:
    pytest tests/unit/core/mcp/test_image_registry.py -q
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any, Dict, List

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from motet.core.mcp import image_registry as reg

pytestmark = pytest.mark.unit

# Large enough that the fake registry sends it in pieces (see ``v2``).
CONFIG = json.dumps({"config": {"Entrypoint": ["crm-mcp"], "Cmd": ["--stdio"],
                                "Labels": {f"label.{i}": "x" * 64 for i in range(400)}}}).encode()
CONFIG_DIGEST = "sha256:" + hashlib.sha256(CONFIG).hexdigest()
MANIFEST = json.dumps({"mediaType": "application/vnd.oci.image.manifest.v1+json",
                       "config": {"digest": CONFIG_DIGEST}}).encode()
MANIFEST_DIGEST = "sha256:" + hashlib.sha256(MANIFEST).hexdigest()
INDEX = json.dumps({"mediaType": "application/vnd.oci.image.index.v1+json", "manifests": [
    {"digest": "sha256:" + "0" * 64, "platform": {"os": "linux", "architecture": "arm64"}},
    {"digest": MANIFEST_DIGEST, "platform": {"os": "linux", "architecture": "amd64"}}]}).encode()
INDEX_DIGEST = "sha256:" + hashlib.sha256(INDEX).hexdigest()


class FakeRegistry:
    def __init__(self) -> None:
        self.seen: List[Dict[str, Any]] = []

    async def token(self, request: web.Request) -> web.Response:
        self.seen.append({"token_scope": request.query.get("scope")})
        return web.json_response({"token": "anon"})

    async def v2(self, request: web.Request) -> web.Response:
        self.seen.append({"path": request.path, "auth": request.headers.get("Authorization")})
        if request.headers.get("Authorization") != "Bearer anon":
            realm = f"http://{request.host}/token"
            return web.Response(status=401, headers={
                "WWW-Authenticate": f'Bearer realm="{realm}",service="fake",scope="repository:acme/crm:pull"'})
        ref = request.match_info["ref"]
        if request.match_info["kind"] == "blobs":
            if ref != CONFIG_DIGEST:
                return web.Response(status=404)
            # In pieces with pauses between, as a real registry's body arrives: a read must go to the end.
            streamed = web.StreamResponse()
            streamed.content_length = len(CONFIG)
            await streamed.prepare(request)
            for start in range(0, len(CONFIG), 4096):
                await streamed.write(CONFIG[start:start + 4096])
                await asyncio.sleep(0.01)
            await streamed.write_eof()
            return streamed
        bodies = {"1.2.0": INDEX, INDEX_DIGEST: INDEX, MANIFEST_DIGEST: MANIFEST}
        if ref not in bodies:
            return web.Response(status=404)
        body = bodies[ref]
        return web.Response(body=body, headers={"Docker-Content-Digest": "sha256:" + hashlib.sha256(body).hexdigest(),
                                                "Content-Type": json.loads(body)["mediaType"]})


@pytest.fixture
async def registry(monkeypatch: pytest.MonkeyPatch):
    fake = FakeRegistry()
    app = web.Application()
    app.router.add_get("/token", fake.token)
    app.router.add_get(r"/v2/{repo:.+}/{kind:manifests|blobs}/{ref}", fake.v2)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    host = f"127.0.0.1:{server.port}"
    monkeypatch.setattr(reg, "_SCHEME", "http")
    monkeypatch.setenv("MOTET_MCP_IMAGE_REGISTRIES", host)
    fake.host = host
    yield fake
    await server.close()


async def test_a_tag_resolves_to_its_digest_and_the_platforms_program(registry: FakeRegistry) -> None:
    found = await reg.resolve_image(f"{registry.host}/acme/crm:1.2.0", allow_private=True)
    assert found == {"ref": f"{registry.host}/acme/crm@{INDEX_DIGEST}", "digest": INDEX_DIGEST, "tag": "1.2.0",
                     "entrypoint": ["crm-mcp"], "cmd": ["--stdio"]}
    assert registry.seen[0]["auth"] is None and registry.seen[1] == {"token_scope": "repository:acme/crm:pull"}
    assert reg.default_program(found["entrypoint"], found["cmd"]) == ("crm-mcp", ["--stdio"])
    again = await reg.resolve_image(found["ref"], allow_private=True)
    assert again["digest"] == INDEX_DIGEST


async def test_what_is_not_there_or_not_allowed_is_refused(registry: FakeRegistry) -> None:
    with pytest.raises(reg.ImageRegistryError, match="has no '9.9.9'"):
        await reg.resolve_image(f"{registry.host}/acme/crm:9.9.9", allow_private=True)
    with pytest.raises(reg.ImageRegistryError, match="has no 'arm64'|no linux/riscv64 build"):
        await reg.resolve_image(f"{registry.host}/acme/crm:1.2.0", platform=("linux", "riscv64"), allow_private=True)
    with pytest.raises(reg.ImageRegistryError, match="not a registry this stack pulls from"):
        await reg.resolve_image("quay.io/acme/crm:1.2.0", allow_private=True)


def test_references_parse_into_registry_repository_and_tag_or_digest() -> None:
    assert reg.parse_image_ref("mcp/time:1.0") == reg.ImageName("docker.io", "mcp/time", "1.0", "")
    assert reg.parse_image_ref("redis").repository == "library/redis"
    found = reg.parse_image_ref("localhost:5050/motet-mcp-weather@sha256:" + "ab" * 32)
    assert (found.registry, found.repository, found.digest) == ("localhost:5050", "motet-mcp-weather",
                                                                "sha256:" + "ab" * 32)
    assert reg.parse_image_ref("ghcr.io/acme/crm").reference == "latest"
    with pytest.raises(reg.ImageRegistryError):
        reg.parse_image_ref("ghcr.io/Acme/CRM:1")
