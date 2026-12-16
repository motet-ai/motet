"""
Motet - A Tenant's Stdio MCP Servers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A tenant's own stdio MCP server is an ``mcp`` bundle the tenant
    publishes whose ``server.yaml`` names a ``source`` (where publish takes
    the server's image from) instead of an image: an OCI image by digest
    (``source: {kind: image, ref: "ghcr.io/x/y@sha256:..."}``), or an exact
    version of a PyPI or npm package that publish builds
    (``{kind: pypi | npm, package, version, bin}``, ``mcp.package_build``).
    Its server runs in an MCP server seat from that image as an operator's
    server does, held in its seat to its reviewed tools.

    A tenant chooses only what is safe to choose, and
    ``tenant_server_problems`` refuses anything else (a key outside
    ``TENANT_SERVER_KEYS`` included): the command and its arguments, plain
    environment values (no name that reads as a credential), the server's
    own key or none (``auth: {type: api_key, env_var: NAME}``), who shares
    an instance and how long it lives (``visibility``: tenant, project or
    user; ``lifecycle_duration``: idle_timeout or conversation), a seat class (``small``, ``medium``, ``large``),
    a call timeout, and the reviewed tools. ``compile_tenant_server`` turns
    that into the service its seat runs: the image from the source
    (until publish pins it), the key compiled to ``mcp_server:<id>:key``
    (a tenant names no vault id), its scope (shared by the organization
    and released when idle unless it chose otherwise) and a stored tool
    list.

Dependencies:
    - motet.core.mcp.remote_servers: the key auth a tenant's own server signs in with (``key_auth``)
    - motet.core.security.endpoint_urls: what reads as a credential name
    - motet.core.bundles.bundle_image_build: whether an image is the platform's pin of the server

Usage:
    from motet.core.mcp.tenant_servers import compile_tenant_server, is_tenant_stdio, tenant_server_problems

    if is_tenant_stdio(server):
        problems = tenant_server_problems("sentry", server)    # [] when the tenant may publish it
        service = compile_tenant_server("sentry", server)      # what its seat runs

Notes:
    - ``exec_image`` in a tenant's ``server.yaml`` is refused unless it is
      the platform's own pin of this server (a stored version published
      again): publish copies every tenant image into the stack's build
      registry and sets it.
    - The image's entrypoint is never run: an MCP server seat runs
      ``command``. A package server names no command: publish sets it to
      the package's executable (``source.bin``) in ``/opt/mcp``.
    - An image source names a registry the operator allows
      (``MOTET_MCP_IMAGE_REGISTRIES``; unset, the public ones in
      ``DEFAULT_IMAGE_REGISTRIES``), or the stack's own build registry.
      Publish refuses an image larger than ``MOTET_MCP_IMAGE_MAX_BYTES`` or
      built for another architecture or OS than the stack's engine.
    - ``source.signed_by`` (a certificate identity and OIDC issuer) asks
      publish to verify the image's keyless signature from that signer
      (``bundles.image_signatures``); without it the signature is recorded,
      not required.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from motet_sdk.bundle_types import PACKAGE_SOURCE_KINDS

if TYPE_CHECKING:
    from motet.core.mcp.instance_scope import InstanceScope

SOURCE_KINDS = ("image", *PACKAGE_SOURCE_KINDS)
_PYPI_NAME = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$")
_PYPI_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+!_-]{0,63}$")
_NPM_NAME = re.compile(r"^(@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]{0,213}$")
_NPM_VERSION = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$")
_BIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
DEFAULT_IMAGE_REGISTRIES = ("docker.io", "ghcr.io", "quay.io", "public.ecr.aws")
SIZE_CLASSES = ("small", "medium", "large")
TENANT_SERVER_KEYS = frozenset({
    "transport", "source", "command", "args", "env", "auth", "visibility", "lifecycle_duration", "x-seat", "tools",
    "call_timeout_seconds", "exec_image", "image_source",
})
MAX_ARGS = 64
MAX_ARG_CHARS = 1024
MAX_ENV = 50
MAX_ENV_VALUE_CHARS = 4096
MAX_CALL_TIMEOUT_SECONDS = 300
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


def is_tenant_stdio(server: Optional[Dict[str, Any]]) -> bool:
    """Whether a server definition is a tenant's stdio server (it names a ``source``)."""
    return isinstance((server or {}).get("source"), dict)


def source_block(server: Dict[str, Any]) -> Dict[str, Any]:
    found = server.get("source")
    return dict(found) if isinstance(found, dict) else {}


def source_image(server: Dict[str, Any]) -> str:
    """The image an ``image`` source names ("" for another kind)."""
    source = source_block(server)
    return str(source.get("ref") or "").strip() if source.get("kind") == "image" else ""


def image_registry(ref: str) -> str:
    """The registry host an image reference names (``docker.io`` for a bare ``name`` or ``owner/name``)."""
    name = str(ref or "").split("@", 1)[0]
    first, _, rest = name.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        return first.lower()
    return "docker.io"


def allowed_image_registries() -> List[str]:
    """The registries a tenant's image source may name: the operator's list, else the public defaults; the stack's
    own build registry always."""
    from motet.core.bundles.bundle_image_build import build_registry_host
    from motet.core.config import get_config

    configured = get_config().mcp_image_registries
    hosts = [h.strip().lower() for h in (configured or "").split(",") if h.strip()] or list(DEFAULT_IMAGE_REGISTRIES)
    own = build_registry_host()
    return hosts + ([own] if own and own not in hosts else [])


def is_package_source(server: Dict[str, Any]) -> bool:
    """Whether the server comes from a PyPI or npm package, which publish builds."""
    return source_block(server).get("kind") in PACKAGE_SOURCE_KINDS


def package_source_problems(source: Dict[str, Any]) -> List[str]:
    """Why a package source cannot be built: an exact version of a package by its registry's name rules."""
    kind = source.get("kind")
    name, version, wanted = (str(source.get(k) or "") for k in ("package", "version", "bin"))
    problems: List[str] = []
    extra = sorted(k for k in source if k not in ("kind", "package", "version", "bin"))
    if extra:
        problems.append(f"source sets {', '.join(extra)}, which a package source does not have")
    name_rule, version_rule = (_PYPI_NAME, _PYPI_VERSION) if kind == "pypi" else (_NPM_NAME, _NPM_VERSION)
    if not name_rule.match(name):
        problems.append(f"source.package {name!r} is not a {kind} package name")
    if not version_rule.match(version):
        problems.append(f"source.version names one exact version of the package ({version!r} is not one)")
    if wanted and not _BIN.match(wanted):
        problems.append("source.bin names one of the package's executables")
    return problems


def source_signer(server: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The signer an image source names (``signed_by``: identity and issuer), or None."""
    found = source_block(server).get("signed_by")
    return dict(found) if isinstance(found, dict) else None


def _plain(value: Any, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit and "\n" not in value and "\x00" not in value


def tenant_server_problems(server_id: str, server: Dict[str, Any], *, draft_ok: bool = False) -> List[str]:
    """Why a tenant may not publish this stdio server; [] when it may (``draft_ok``: with no tools, as a draft)."""
    from motet.core.bundles.bundle_image_build import platform_pinned_mcp_image
    from motet.core.security.endpoint_urls import credential_like_name

    problems: List[str] = []
    unknown = sorted(k for k in server if k not in TENANT_SERVER_KEYS)
    if unknown:
        problems.append(f"server.yaml sets {', '.join(unknown)}, which a tenant's server does not choose")
    if str(server.get("transport") or "stdio") != "stdio":
        problems.append("a tenant's server with a source runs over stdio (transport: stdio)")
    source = source_block(server)
    kind = source.get("kind")
    if kind not in SOURCE_KINDS:
        problems.append(f"source.kind is {kind!r}; a tenant's server comes from {', '.join(SOURCE_KINDS)}")
    elif kind == "image":
        ref = source_image(server)
        if "@sha256:" not in ref or not _plain(ref, 512):
            problems.append("source.ref names an image by digest (name@sha256:...), never by tag alone")
        elif image_registry(ref) not in allowed_image_registries():
            problems.append(f"source.ref is on {image_registry(ref)}, which this stack does not pull from "
                            f"(it pulls from {', '.join(allowed_image_registries())})")
        extra = sorted(k for k in source if k not in ("kind", "ref", "signed_by"))
        if extra:
            problems.append(f"source sets {', '.join(extra)}, which an image source does not have")
        signed_by = source.get("signed_by")
        if signed_by is not None and (
                not isinstance(signed_by, dict) or set(signed_by) != {"identity", "issuer"}
                or not all(_plain(signed_by.get(k), 512) and signed_by.get(k) for k in ("identity", "issuer"))
                or not str(signed_by.get("issuer")).startswith("https://")):
            problems.append("source.signed_by names the signer: its certificate identity and its OIDC issuer "
                            "(an https URL)")
    elif kind in PACKAGE_SOURCE_KINDS:
        problems.extend(package_source_problems(source))
    pinned = str(server.get("exec_image") or "").strip()
    if pinned and not platform_pinned_mcp_image(server_id, pinned):
        problems.append("server.yaml sets exec_image; publish pins the source's image and sets it")
    if kind in PACKAGE_SOURCE_KINDS:
        from motet.core.mcp.package_build import BIN_DIRS

        command = str(server.get("command") or "")
        if command and not (pinned and command.startswith(f"{BIN_DIRS[kind]}/")):
            problems.append("a server from a package runs its executable (source.bin); publish sets its command")
    elif not _plain(server.get("command"), MAX_ARG_CHARS) or not str(server.get("command") or "").strip():
        problems.append("command is the program the server's image runs: one line of text")
    args = server.get("args", [])
    if not isinstance(args, list) or len(args) > MAX_ARGS or not all(_plain(a, MAX_ARG_CHARS) for a in args):
        problems.append(f"args is a list of at most {MAX_ARGS} lines of text, each at most {MAX_ARG_CHARS} "
                        "characters")
    env = server.get("env", {})
    if not isinstance(env, dict) or len(env) > MAX_ENV:
        problems.append(f"env is a mapping of at most {MAX_ENV} names to plain values")
    else:
        for name, value in env.items():
            if not _ENV_NAME.match(str(name)) or not _plain(value, MAX_ENV_VALUE_CHARS):
                problems.append(f"env {name!r}: a name of letters, digits and _ with one line of text")
            elif credential_like_name(str(name)):
                problems.append(f"env {name!r} reads as a credential; store it as the server's key "
                                "(auth: {type: api_key, env_var: ...}) instead")
    problems.extend(_auth_problems(server.get("auth")))
    problem = own_scope_problem(server)
    if problem:
        problems.append(problem)
    seat = server.get("x-seat", {})
    if not isinstance(seat, dict) or set(seat) - {"size_class"} \
            or str(seat.get("size_class") or "small") not in SIZE_CLASSES:
        problems.append(f"x-seat names only size_class: {', '.join(SIZE_CLASSES)}")
    timeout = server.get("call_timeout_seconds")
    if timeout is not None and not (isinstance(timeout, int) and 1 <= timeout <= MAX_CALL_TIMEOUT_SECONDS):
        problems.append(f"call_timeout_seconds is 1 to {MAX_CALL_TIMEOUT_SECONDS}")
    if server.get("tools") is None and not draft_ok:
        problems.append("a tenant's server is installed with its reviewed tools (server.yaml names no tools: a draft)")
    return problems


def _auth_problems(auth: Any) -> List[str]:
    if auth is None:
        return []
    if not isinstance(auth, dict) or auth.get("type") != "api_key" or set(auth) - {"type", "env_var"} \
            or not _ENV_NAME.match(str(auth.get("env_var") or "")):
        return ["auth is the server's own key (type: api_key, env_var: NAME) or none"]
    return []


def tenant_auth_config(service_id: str, server: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The ``auth`` a tenant's stdio server runs with: its own key into the env var it named, or None for none."""
    from motet.core.mcp.remote_servers import key_auth

    auth = server.get("auth")
    if not isinstance(auth, dict) or auth.get("type") != "api_key":
        return None
    return key_auth(service_id, str(auth.get("env_var") or ""))


def own_scope(server: Dict[str, Any]) -> "InstanceScope":
    """The instance scope an organization's own server runs with: its choice, else shared by the organization and
    released when idle."""
    from motet.core.mcp.instance_scope import OWN_SERVER_FLOOR_SHARE, OWN_SERVER_LIFETIME, InstanceScope

    return InstanceScope.of(server, share=OWN_SERVER_FLOOR_SHARE, lifetime=OWN_SERVER_LIFETIME)


def own_scope_problem(server: Dict[str, Any]) -> str:
    """Why an organization's own server (remote or image) may not run with the scope it names ("" when it may)."""
    from motet.core.mcp.instance_scope import InstanceScope, scope_problem

    return scope_problem(own_scope(server), InstanceScope.own_server_floor(), server)


def compile_tenant_server(service_id: str, server: Dict[str, Any]) -> Dict[str, Any]:
    """A tenant's stdio server.yaml as the service its seat runs."""
    compiled = {k: v for k, v in server.items() if k not in ("source", "tools")}
    compiled["transport"] = "stdio"
    compiled["exec_image"] = str(server.get("exec_image") or "").strip() or source_image(server)
    compiled.update(own_scope(server).as_config())
    auth = tenant_auth_config(service_id, server)
    if auth is None:
        compiled.pop("auth", None)
    else:
        compiled["auth"] = auth
    return compiled


__all__ = [
    "DEFAULT_IMAGE_REGISTRIES", "MAX_ARGS", "MAX_ENV", "SIZE_CLASSES", "SOURCE_KINDS", "TENANT_SERVER_KEYS",
    "PACKAGE_SOURCE_KINDS", "allowed_image_registries", "compile_tenant_server", "image_registry",
    "is_package_source", "own_scope", "own_scope_problem", "package_source_problems", "source_signer",
    "is_tenant_stdio", "source_block", "source_image", "tenant_auth_config", "tenant_server_problems",
]
