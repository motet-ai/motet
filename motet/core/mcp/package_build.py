"""
Motet - An Organization's MCP Server Built from a Registry Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    Publish of a tenant's ``mcp`` server whose ``source`` is a PyPI or npm
    package (``{kind: pypi | npm, package, version, bin}``) builds its
    image here, on the platform worker's engine:
    ``docker/images/mcp-package/Dockerfile``, target ``pypi`` or ``npm``,
    over a scratch context holding only that folder's two build scripts
    and the SDK's bytecode step (``motet_sdk/bundle_build/python_bytecode.py``).
    The build resolves the exact version with hashes, installs it into
    ``/opt/mcp`` with no package code running (wheels only; npm install
    scripts off), and writes the installed packages, the package's
    executables and a CycloneDX SBOM to ``/opt/mcp.meta``. A PyPI server's
    image carries unchecked-hash bytecode for ``/opt/mcp`` and the standard
    library, checked at build, so the server compiles nothing at start.

    Then, before the image is pushed: its size against the cap a server's
    image has (``MOTET_MCP_IMAGE_MAX_BYTES``), and an OSV audit of its
    packages (``bundles.reaudit.osv_audit``, the same audit the daily
    re-audit runs): a finding with a fixed version and HIGH or CRITICAL
    severity refuses the publish. The image is pushed as
    ``motet-mcp-{server}:{version}`` and pinned by digest.

    The build is recorded in the publisher's image index under its content
    key (the server, the package and version, the recipe's bytes and the
    bytecode step's), so a version whose source did not change (a review
    change, Turn on after a draft) reuses the pin with no build; a recorded pin this engine cannot
    get is logged (``mcp_package_build_reuse_unavailable``) and rebuilt.
    ``MOTET_MCP_PACKAGE_BUILDS_PER_DAY``
    (20) caps how many builds a tenant starts a day.

Dependencies:
    - motet.core.bundles.bundle_image_build: the Docker backend, the build registry, the server's image name
    - motet.core.bundles.reaudit: the OSV audit and which findings refuse an image
    - motet.core.distributed.redis_manager: the daily build count
    - motet_sdk.bundle_build: the bytecode step the recipe runs (``BYTECODE_SCRIPT``)

Usage:
    from motet.core.mcp.package_build import build_package_server

    server, build = build_package_server(bundle_id="sentry", bundle_version="3", publisher="acme",
                                         server=server, image_index=index)
    server["exec_image"], server["command"]   # the pinned image and /opt/mcp/node_modules/.bin/<bin>
    build                                     # the catalog's server_build: packages, bins, findings, content_key

Notes:
    - ``bin`` chooses the executable; without it a package with one
      executable, or one named after the package, runs that one, and
      otherwise publish fails naming the ones it has.
    - A private registry and npm install scripts are not supported.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Tuple

import structlog

from motet_sdk.bundle_types import PACKAGE_SOURCE_KINDS

from motet.core.utils.env import env_int

logger = structlog.get_logger(__name__)

RECIPE_DIR = Path("docker/images/mcp-package")
RECIPE_FILES = ("Dockerfile", "build_pypi.py", "build_npm.mjs")
CONTEXT_FILES = ("build_pypi.py", "build_npm.mjs")
SUMMARY_PATH = "/opt/mcp.meta/summary.json"
SBOM_PATH = "/opt/mcp.meta/sbom.cdx.json"
BIN_DIRS = {"pypi": "/opt/mcp/bin", "npm": "/opt/mcp/node_modules/.bin"}
ENV_BUILDS_PER_DAY = "MOTET_MCP_PACKAGE_BUILDS_PER_DAY"
DEFAULT_BUILDS_PER_DAY = 20
KEY_VERSION = 1


def _recipe_dir() -> Path:
    from motet.core.bundles.bundle_image_build import project_root

    return project_root() / RECIPE_DIR


def _context_sources() -> Dict[str, Path]:
    """The build context's files by name: the recipe's two build scripts and the SDK's bytecode step."""
    from motet_sdk.bundle_build import BYTECODE_SCRIPT

    return {**{name: _recipe_dir() / name for name in CONTEXT_FILES}, BYTECODE_SCRIPT.name: BYTECODE_SCRIPT}


def content_key(server_id: str, kind: str, package: str, version: str) -> str:
    """What decides a package server's image: the server, the package and version, the recipe's bytes."""
    digest = hashlib.sha256()
    digest.update(json.dumps({"v": KEY_VERSION, "server": server_id, "kind": kind, "package": package,
                              "version": version}, sort_keys=True).encode())
    for name in RECIPE_FILES:
        digest.update(name.encode() + b"\0" + (_recipe_dir() / name).read_bytes())
    for name, path in sorted(_context_sources().items()):
        if name not in RECIPE_FILES:
            digest.update(name.encode() + b"\0" + path.read_bytes())
    return f"mcp-{digest.hexdigest()[:40]}"


def package_command(kind: str, executable: str) -> str:
    """Where a package's executable is in its image: the command a package server runs."""
    return f"{BIN_DIRS[kind]}/{executable}"


def choose_bin(build: Dict[str, Any], wanted: str) -> str:
    """The executable the server runs: ``wanted`` when the package has it, else its only one or the one named
    after the package. Raises ``ValueError`` saying which it has."""
    from motet.core.bundles.bundle_image_build import BundleImageBuildError

    bins = [str(b) for b in build.get("bins") or []]
    package = str(build.get("package") or "")
    if wanted:
        if wanted in bins:
            return wanted
        raise BundleImageBuildError(f"{package} has no executable {wanted!r}; it has {', '.join(bins) or 'none'}")
    if len(bins) == 1:
        return bins[0]
    named = package.rsplit("/", 1)[-1]
    if named in bins:
        return named
    if not bins:
        raise BundleImageBuildError(f"{package} has no executable to run as a server")
    raise BundleImageBuildError(f"{package} has more than one executable ({', '.join(bins)}); choose one as its bin")


def _count_build(tenant_id: str) -> None:
    """Count one build for the tenant today; refuse past the daily cap."""
    from motet.core.bundles.bundle_image_build import BundleImageBuildError
    from motet.core.distributed.redis_manager import get_sync_redis_client

    limit = env_int(ENV_BUILDS_PER_DAY, DEFAULT_BUILDS_PER_DAY)
    key = f"{tenant_id}:mcp:package_builds:{time.strftime('%Y%m%d', time.gmtime())}"
    client = get_sync_redis_client()
    count = int(client.incr(key))
    if count == 1:
        client.expire(key, 2 * 86400)
    if count > limit:
        raise BundleImageBuildError(f"the organization has started {limit} package builds today, as many as it may; "
                                    "try again tomorrow", details={"tenant_id": tenant_id, "limit": limit})


def _audit(build: Dict[str, Any]) -> Dict[str, Any]:
    """The OSV audit of the build's packages: ``findings`` and the ``fixable`` HIGH or CRITICAL ones."""
    from motet.core.bundles.reaudit import MCP_ECOSYSTEMS, fixable_high, osv_audit

    findings = osv_audit(list(build.get("packages") or []), ecosystem=MCP_ECOSYSTEMS[str(build["registry"])])
    return {"at": time.time(), "source": "osv", "findings": findings, "fixable": fixable_high(findings)}


def build_package_image(*, bundle_id: str, bundle_version: str, publisher: str, kind: str, package: str,
                        version: str, image_index: Any = None, backend: Any = None) -> Dict[str, Any]:
    """The package's image, built or reused: ``image`` (pinned) and ``build`` (the record the catalog keeps)."""
    from motet.core.bundles.bundle_image_build import (
        BundleImageBuildError, default_backend, fixable_vulnerabilities, mcp_server_image_ref, mcp_server_registry,
        reuse_or_build, tenant_image_refusal,
    )

    details: Dict[str, object] = {"bundle_id": bundle_id, "kind": kind, "package": package, "version": version}
    if kind not in PACKAGE_SOURCE_KINDS:
        raise BundleImageBuildError(f"source.kind {kind!r} is not a package registry", details=details)
    registry = mcp_server_registry("A server from a package", details)
    if backend is None:
        backend = default_backend()
    key = content_key(bundle_id, kind, package, version)

    def _build() -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
        _count_build(publisher)
        image_ref = mcp_server_image_ref(registry=registry, bundle_id=bundle_id, bundle_version=bundle_version)
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix=f"motet-mcp-package-{bundle_id}-") as tmp:
            for name, path in _context_sources().items():
                (Path(tmp) / name).write_bytes(path.read_bytes())
            backend.build_dockerfile(context_dir=Path(tmp), dockerfile=_recipe_dir() / "Dockerfile",
                                     image_ref=image_ref, build_args={"PACKAGE": package, "VERSION": version},
                                     target=kind)
        try:
            summary = json.loads(backend.read_image_file(image_ref, SUMMARY_PATH).decode("utf-8"))
        except ValueError as e:
            raise BundleImageBuildError(f"{SUMMARY_PATH} in {image_ref} is not JSON", details=details) from e
        refusal = tenant_image_refusal(backend, image_ref)
        if refusal:
            raise BundleImageBuildError(f"{package} {version}: {refusal}", details=details)
        audit = _audit(summary)
        if audit["fixable"]:
            raise BundleImageBuildError(f"{package} {version} has {fixable_vulnerabilities(audit['fixable'])}",
                                        details={**details, "fixable": audit["fixable"]})
        pinned = backend.push_and_pin(image_ref)
        build = {"registry": kind, "package": package, "version": version,
                 "packages": list(summary.get("packages") or []), "bins": list(summary.get("bins") or []),
                 "findings": audit["findings"], "sbom_sha256": summary.get("sbom_sha256"), "sbom_path": SBOM_PATH}
        logger.info("mcp_package_build_complete", bundle_id=bundle_id, bundle_version=bundle_version, image=pinned,
                    content_key=key, packages=len(build["packages"]), findings=len(build["findings"]),
                    seconds=round(time.monotonic() - started, 1))
        return pinned, build, {"audit": audit}

    image, build, reused = reuse_or_build(
        backend=backend, image_index=image_index, key=key, ref_field="mcp_image_ref", build_field="mcp_build",
        event="mcp_package_build", bundle_id=bundle_id, bundle_version=bundle_version, build=_build,
        log_ref_as="image")
    return {"image": image, "build": {**build, "content_key": key, "reused": reused}}


def build_package_server(*, bundle_id: str, bundle_version: str, publisher: str, server: Dict[str, Any],
                         image_index: Any = None, backend: Any = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """A package server's ``server.yaml`` with its image pinned and its command the chosen executable, and the
    build (the catalog's ``server_build``)."""
    from motet.core.mcp.tenant_servers import source_block

    source = source_block(server)
    kind = str(source.get("kind") or "")
    built = build_package_image(bundle_id=bundle_id, bundle_version=bundle_version, publisher=publisher, kind=kind,
                                package=str(source.get("package") or ""), version=str(source.get("version") or ""),
                                image_index=image_index, backend=backend)
    executable = choose_bin(built["build"], str(source.get("bin") or ""))
    return ({**server, "exec_image": built["image"], "command": package_command(kind, executable)},
            {**built["build"], "bin": executable})


def package_label(source: Dict[str, Any]) -> str:
    """A package source as people read it: ``pypi mcp-server-time 2026.10.28``."""
    return f"{source.get('kind')} {source.get('package')} {source.get('version')}"


__all__ = [
    "BIN_DIRS", "ENV_BUILDS_PER_DAY", "build_package_image", "build_package_server", "choose_bin", "content_key",
    "package_command", "package_label",
]
