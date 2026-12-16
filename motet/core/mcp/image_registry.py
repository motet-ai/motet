"""
Motet - OCI Image Registry Reads

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    What the API reads from a public image registry for a tenant's image
    server before anything is pulled: the digest a tag names, and the
    entrypoint and command the image declares (an MCP server seat runs the
    server's own command, never the image's entrypoint, so the drawer and
    a ``server.json`` import offer them as the default program).

    ``resolve_image`` speaks the OCI distribution API anonymously: it asks
    for the manifest (an index or a single manifest, Docker's or OCI's
    media types), answers a ``401`` with the registry's own token service
    (``WWW-Authenticate: Bearer realm=...,service=...,scope=...``, pull
    scope, no credentials), takes the digest from ``Docker-Content-Digest``
    (else the body's sha256), picks the platform's manifest from an index
    and reads its config blob. Only registries this stack pulls from are
    asked (``tenant_servers.allowed_image_registries``), every connect goes
    through the pinned session (public addresses only), and each answer is
    capped in size and time.

Dependencies:
    - aiohttp: the requests
    - motet.core.security.endpoint_urls: the pinned session (public addresses only)
    - motet.core.mcp.tenant_servers: the registry an image names and the ones allowed
    - motet.core.mcp.http_reads: the token challenge and the capped body read

Usage:
    found = await resolve_image("ghcr.io/acme/crm-mcp:1.2.0")
    # {"ref": "ghcr.io/acme/crm-mcp@sha256:...", "digest": "sha256:...", "tag": "1.2.0",
    #  "entrypoint": ["crm-mcp"], "cmd": ["--stdio"]}

Notes:
    - A reference that already names a digest is checked the same way, so
      a digest that does not exist is refused before a publish tries it.
    - ``docker.io`` is read at ``registry-1.docker.io``, a one-part name as
      ``library/<name>``.
    - A blob may redirect to the registry's storage; redirects are
      followed through the same pinned session.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from motet.core.mcp.http_reads import parse_bearer_challenge, read_capped

MANIFEST_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
INDEX_TYPES = MANIFEST_TYPES[:2]
MAX_BYTES = 4 * 1024 * 1024
TIMEOUT_SECONDS = 15
DOCKER_HUB = "docker.io"
DOCKER_HUB_HOST = "registry-1.docker.io"
DEFAULT_PLATFORM = ("linux", "amd64")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
# Registries are read over https only; tests point it at a local server.
_SCHEME = "https"


class ImageRegistryError(Exception):
    """The image could not be read from its registry; the message says why."""


@dataclass(frozen=True)
class ImageName:
    """An image reference split into its registry, repository, and tag or digest."""

    registry: str
    repository: str
    tag: str = ""
    digest: str = ""

    @property
    def host(self) -> str:
        return DOCKER_HUB_HOST if self.registry == DOCKER_HUB else self.registry

    @property
    def reference(self) -> str:
        """What the manifest is asked for: the digest when named, else the tag (``latest`` when neither)."""
        return self.digest or self.tag or "latest"


def parse_image_ref(ref: str) -> ImageName:
    """Split ``registry/repo:tag`` or ``registry/repo@sha256:...``; a bare ``name`` or ``owner/name`` is docker.io."""
    from motet.core.mcp.tenant_servers import image_registry

    text = str(ref or "").strip()
    if not text or any(c.isspace() for c in text):
        raise ImageRegistryError("An image reference names a repository, with no spaces")
    name, _, digest = text.partition("@")
    if digest and not _DIGEST.match(digest):
        raise ImageRegistryError(f"{digest!r} is not a sha256 digest")
    registry = image_registry(text)
    path = name[len(registry) + 1:] if name.lower().startswith(registry + "/") else name
    last = path.rsplit("/", 1)[-1]
    tag = ""
    if ":" in last:
        path, tag = path.rsplit(":", 1)
    if registry == DOCKER_HUB and "/" not in path:
        path = f"library/{path}"
    if not path or not re.match(r"^[a-z0-9]+([._/-][a-z0-9]+)*$", path):
        raise ImageRegistryError(f"{text!r} does not name a repository (lowercase letters, digits, ., _, - and /)")
    return ImageName(registry=registry, repository=path, tag=tag, digest=digest)


async def _read(response: aiohttp.ClientResponse) -> bytes:
    """The whole body, at most ``MAX_BYTES``."""
    return await read_capped(response, MAX_BYTES, lambda: ImageRegistryError(
        f"The registry answered with more than {MAX_BYTES // (1024 * 1024)} MiB"))


class _RegistryClient:
    """One repository's reads, with the anonymous pull token its registry hands out on the first ``401``."""

    def __init__(self, session: aiohttp.ClientSession, name: ImageName) -> None:
        self.session = session
        self.name = name
        self.token = ""

    async def get(self, path: str, accept: str = "") -> Tuple[aiohttp.ClientResponse, bytes]:
        url = f"{_SCHEME}://{self.name.host}/v2/{self.name.repository}/{path}"
        for attempt in (1, 2):
            headers = {"Accept": accept} if accept else {}
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            async with self.session.get(url, headers=headers,
                                        timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)) as response:
                if response.status == 401 and attempt == 1 and not self.token:
                    await self._fetch_token(response.headers.get("WWW-Authenticate", ""))
                    continue
                if response.status == 404:
                    raise ImageRegistryError(f"{self.name.registry}/{self.name.repository} has no "
                                             f"{self.name.reference!r}")
                if response.status != 200:
                    raise ImageRegistryError(f"The registry answered {response.status} for {path.split('/')[0]}")
                return response, await _read(response)
        raise ImageRegistryError("The registry refused an anonymous read: the image is not public")

    async def _fetch_token(self, challenge: str) -> None:
        fields = parse_bearer_challenge(challenge)
        realm = fields.get("realm", "")
        if not realm.startswith(f"{_SCHEME}://"):
            raise ImageRegistryError("The registry refused an anonymous read: the image is not public")
        params = {"scope": fields.get("scope") or f"repository:{self.name.repository}:pull"}
        if fields.get("service"):
            params["service"] = fields["service"]
        async with self.session.get(realm, params=params,
                                    timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)) as response:
            if response.status != 200:
                raise ImageRegistryError(f"The registry's token service answered {response.status}")
            found = json.loads(await _read(response) or b"{}")
        self.token = str(found.get("token") or found.get("access_token") or "")
        if not self.token:
            raise ImageRegistryError("The registry's token service gave no token")


def _pick_platform(index: Dict[str, Any], platform: Tuple[str, str]) -> str:
    for entry in index.get("manifests") or []:
        found = entry.get("platform") or {}
        if (found.get("os"), found.get("architecture")) == platform and _DIGEST.match(str(entry.get("digest") or "")):
            return str(entry["digest"])
    raise ImageRegistryError(f"The image has no {platform[0]}/{platform[1]} build")


async def resolve_image(ref: str, *, platform: Tuple[str, str] = DEFAULT_PLATFORM,
                        session: Optional[aiohttp.ClientSession] = None,
                        allow_private: bool = False) -> Dict[str, Any]:
    """The digest ``ref`` names on its registry and the entrypoint and command its ``platform`` build declares."""
    from motet.core.mcp.tenant_servers import allowed_image_registries
    from motet.core.security.endpoint_urls import pinned_session

    name = parse_image_ref(ref)
    allowed = allowed_image_registries()
    if name.registry not in allowed:
        raise ImageRegistryError(f"{name.registry} is not a registry this stack pulls from "
                                 f"(it pulls from {', '.join(allowed)})")
    owned = session is None
    session = session or pinned_session(allow_private=allow_private)
    try:
        client = _RegistryClient(session, name)
        response, body = await client.get(f"manifests/{name.reference}", ", ".join(MANIFEST_TYPES))
        digest = str(response.headers.get("Docker-Content-Digest") or "") or \
            "sha256:" + hashlib.sha256(body).hexdigest()
        if name.digest and digest != name.digest:
            raise ImageRegistryError(f"The registry answered {digest} for {name.digest}")
        manifest = json.loads(body or b"{}")
        if str(manifest.get("mediaType") or response.headers.get("Content-Type", "")).split(";")[0] in INDEX_TYPES \
                or "manifests" in manifest:
            _resp, body = await client.get(f"manifests/{_pick_platform(manifest, platform)}",
                                           ", ".join(MANIFEST_TYPES[2:]))
            manifest = json.loads(body or b"{}")
        config_digest = str((manifest.get("config") or {}).get("digest") or "")
        if not _DIGEST.match(config_digest):
            raise ImageRegistryError("The image's manifest names no config")
        _resp, body = await client.get(f"blobs/{config_digest}")
        config = (json.loads(body or b"{}").get("config") or {})
    except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError) as exc:
        raise ImageRegistryError(f"The registry could not be read: {exc}") from exc
    finally:
        if owned:
            await session.close()
    entrypoint: List[str] = [str(a) for a in config.get("Entrypoint") or []]
    cmd: List[str] = [str(a) for a in config.get("Cmd") or []]
    return {"ref": f"{name.registry}/{name.repository}@{digest}", "digest": digest, "tag": name.tag,
            "entrypoint": entrypoint, "cmd": cmd}


def default_program(entrypoint: List[str], cmd: List[str]) -> Tuple[str, List[str]]:
    """The command and arguments a seat would run for what the image declares (its entrypoint, then its command)."""
    words = list(entrypoint) + list(cmd)
    return (words[0], words[1:]) if words else ("", [])


__all__ = ["ImageName", "ImageRegistryError", "default_program", "parse_image_ref", "resolve_image"]
