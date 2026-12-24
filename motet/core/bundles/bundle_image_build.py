"""
Motet - Deployer-side bundle image builds

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Builds the images a published bundle needs, on the deployer worker (the
    platform worker, the platform component) at publish time, pushes
    them to ``MOTET_DEPLOYER_BUILD_REGISTRY`` and pins them into the catalog
    ``exec`` block by digest. Runtime workers never build images.

    - Exec image (``build_and_pin_exec_image``): a skill workspace runs
      it. A bundle with ``config/exec.yaml`` ``requirements_path`` and no
      ``oci_image_ref`` of its own gets its image stack (``base_image_stack``
      / ``runtime_capabilities``, else ``python:3.14-slim``) plus its packages
      in ``/opt/bundle``, built from
      ``docker/images/bundle-exec-from-requirements/Dockerfile``. The catalog
      ``exec`` block gains ``oci_image_ref`` and ``exec_build``. An
      ``oci_image_ref`` the bundle declares always wins.

      A skills bundle whose scripts declare packages in ``# /// script``
      blocks (PEP 723) is built too, with or without ``requirements_path``:
      the context adds ``inline.json`` (each script's path, block and
      lockfile, never its code) and the build resolves each block with uv's
      script mode, downloads its wheels by hash into ``/opt/bundle.wheels``,
      checks and audits each script's set, and builds the ``exec-inline``
      target, which holds uv offline on those wheels and checks that
      ``uv run`` would install exactly the audited set. Such a bundle with
      no stack named builds on ``code``; ``runtime_capabilities`` also ask
      for ``uv``. ``exec_build.inline`` records each script's packages and
      findings. A script whose ``requires-python`` excludes the stack's
      Python gets the newest offered one it admits
      (``image_stacks.script_python``, ``MOTET_SKILL_SCRIPT_PYTHONS``),
      named in ``inline.json`` and installed by the build with
      ``uv python install`` into ``/opt/bundle.python``.

      Publish passes the publisher's image index: the exec image's content
      key (``exec_content_key``: the bundle, its requirements' bytes, its
      ``inline.json``, the stack's name and image id, the exec build
      tooling) is looked up first, and a pin this engine holds or can pull
      is reused without a build (``exec_build.reused``), so the image, its
      Firecracker disk and the packages the last version was tested with
      stay. A miss builds and indexes the pin with ``exec_build``, which
      the scheduled re-audit reads.
    - Worker image (``build_and_pin_worker_image``): a hosted bundle's
      bundle process runs on it. A hosted bundle (it ships command or tool
      modules, or declares ``worker_requirements_path``) on a Python
      runtime gets its runtime's interpreter-only base (beside the
      ``MOTET_BUNDLE_BASE_IMAGE`` ref: ``bundle-base:py3.14-<tag>`` for
      ``python3.14``; or the runtime's own variable) plus everything its
      process imports in ``/opt/bundle``: this release's SDK (packed from
      the platform's own, never fetched from a package index), the SDK's
      dependencies and the bundle's requirements, built with the SDK's
      recipe (``motet_sdk.bundle_build``: ``bundle.Dockerfile``, the one
      ``motet bundle check`` builds on a laptop or in CI). The image
      names no bundle and its content key (the requirement set, the SDK
      wheel, the base's identity, the recipe) names none either, so
      bundles with the same requirement set share one pin: every bundle
      that declares no requirements runs on the same image. The catalog
      ``exec`` block gains ``worker_image_ref`` and ``worker_build`` (with
      the SDK and Python the image holds as ``sdk`` and ``python``).
      Hosting is off unless ``MOTET_BUNDLE_HOSTING_ENABLED`` is set.

      A Node runtime's worker image is its runtime's ``bundle-base-node``
      (beside the bundle-base ref: ``bundle-base-node:26-<tag>`` for
      ``node26``; or the runtime's own variable,
      ``MOTET_BUNDLE_BASE_IMAGE_NODE26``) plus its lockfile installed
      in ``/opt/bundle`` with ``npm ci --omit=dev --ignore-scripts`` and the
      release's ``@motet/sdk`` frozen in beside it
      (``motet_sdk.bundle_build``'s ``bundle-node.Dockerfile``). Its
      packages are audited with OSV's npm ecosystem after the build (a
      fixable HIGH or CRITICAL finding fails it), and its record names the
      ``npm`` registry, which the daily re-audit reads. It is always built:
      its packages hold its SDK.

    - MCP server image (``pin_mcp_server_image``): an ``mcp`` bundle names
      its server's image in ``server.yaml``; publish copies it into the
      build registry as ``motet-mcp-{server}:{version}`` and pins
      ``exec_image`` to the pushed digest (a tenant's image is copied even
      when it names a digest, and refused when larger than
      ``MOTET_MCP_IMAGE_MAX_BYTES`` or built for another platform than the
      engine; ``platform_pinned_mcp_image`` tells the platform's own pin).
      Nothing is built.

    Both Python builds run the same step (``build_bundle_env.py`` with the tools in
    ``bundle-build.txt``, both shipped in ``motet_sdk.bundle_build``) on the base image's
    own interpreter: resolution (an exec image's constrained to its
    stack's packages, a worker image's together with the SDK wheel),
    hash-pinned, wheels only; ``pip check``; pip-audit (a HIGH or CRITICAL
    finding with a fixed version fails the build); a CycloneDX SBOM. The
    record lands in ``/opt/bundle.meta``, and the deployer copies its
    ``summary.json`` (packages, findings, SBOM hash) into the catalog.

    Only in-repo Dockerfiles run, over a scratch context that holds the
    requirements file and the build's own inputs; bundle-supplied Dockerfiles
    and bundle code never run at build time. A failed build is a failed
    publish, and the image is pinned by digest.

    The pin is a function of the image's content: builds run with
    ``--provenance=false`` (the audit record and SBOM live in the image and
    the catalog, not in an attestation), so identical inputs on one builder
    give an identical digest, and a code-only publish (code is not in the
    image) keeps the pin, the packages disk and the seats. Worker and exec
    images are also indexed by their content key in the publisher's
    registry, and a publish whose key is there reuses the pin without
    building.

Dependencies:
    - docker CLI with BuildKit and an engine socket (build, tag, push, inspect, create, cp)
    - motet_sdk.bundle_build: the hosted bundle recipe, the build context, the build command line
    - motet.core.execution.image_stacks: exec image base resolution

Usage:
    updated = build_and_pin_exec_image(bundle_id=..., bundle_version=...,
                                       bundle_files=files, exec_meta=exec_meta, image_index=index)
    updated = build_and_pin_worker_image(bundle_id=..., bundle_version=...,
                                         bundle_files=files, exec_meta=exec_meta, hosted=True)
    server = pin_mcp_server_image(bundle_id="weather", bundle_version=..., server=catalog["server"])
    key = current_worker_content_key(bundle_id=..., bundle_files=files, exec_meta=exec_meta)   # nothing built
    # Each returns exec_meta with the pinned ref and build record added, or
    # None when it does not apply; a failure raises BundleImageBuildError.

Notes:
    - Settings: MOTET_DEPLOYER_BUILD_ENABLED, MOTET_DEPLOYER_BUILD_REGISTRY,
      MOTET_DEPLOYER_BUILD_TAG_PREFIX, MOTET_DEPLOYER_BUILD_TIMEOUT_SECONDS,
      MOTET_DEPLOYER_PUSH_TIMEOUT_SECONDS, MOTET_BUNDLE_HOSTING_ENABLED,
      MOTET_BUNDLE_BASE_IMAGE.
    - ``reuse_or_build`` is the one content-key lookup the exec, worker,
      Node worker and MCP package builds share: reuse a pin this engine
      holds or can pull (``*_reused``), log one it cannot
      (``*_reuse_unavailable``), else build and index the pin.
      ``fixable_vulnerabilities`` words the refusal a fixable HIGH or
      CRITICAL finding gives.
    - ``current_worker_content_key`` is the key a publish of the files would
      give a worker image now, without building: the installed-bundles
      rebuild compares it with a version's recorded key to skip one already
      on this release's base and SDK.
    - ``_DockerCliBackend`` is the only backend; subprocesses run with
      timeouts and capped output, off the command portal's loop
      (``run_blocking_io``): a build that held the platform loop would stop
      its member re-claiming the deploy's stream entry, and a peer would fail
      the deploy as lost. Its build command line is
      ``motet_sdk.bundle_build.build_argv``, the one the SDK's check uses,
      and it reads the build summary out of the image with
      ``motet_sdk.bundle_build.read_image_file``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

import structlog

from motet_sdk import bundle_build as sdk_build

from motet.core.utils.async_helpers import run_blocking_io
from motet.core.utils.env import env_flag, env_int
from motet.core.utils.tool_environment import tool_environment

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Configuration surface (env-driven)
# ---------------------------------------------------------------------------

ENV_ENABLED = "MOTET_DEPLOYER_BUILD_ENABLED"
ENV_REGISTRY = "MOTET_DEPLOYER_BUILD_REGISTRY"
ENV_TAG_PREFIX = "MOTET_DEPLOYER_BUILD_TAG_PREFIX"
ENV_BUILD_TIMEOUT = "MOTET_DEPLOYER_BUILD_TIMEOUT_SECONDS"
ENV_PUSH_TIMEOUT = "MOTET_DEPLOYER_PUSH_TIMEOUT_SECONDS"

ENV_HOSTING_ENABLED = "MOTET_BUNDLE_HOSTING_ENABLED"
ENV_BUNDLE_BASE_IMAGE = "MOTET_BUNDLE_BASE_IMAGE"
WORKER_IMAGE_PREFIX = "motet-bundle-worker"
MCP_IMAGE_PREFIX = "motet-mcp"
WORKER_DOCKERFILE = sdk_build.BUNDLE_DOCKERFILE
WORKER_TARGET = sdk_build.BUNDLE_TARGET
EXEC_DOCKERFILE = Path("docker/images/bundle-exec-from-requirements/Dockerfile")
EXEC_TARGET = "exec"
EXEC_INLINE_TARGET = "exec-inline"
INLINE_SUMMARY_PATH = "/opt/bundle.meta/inline/summary.json"
# The exec image's base when the bundle's stack does not resolve to a pinned image.
EXEC_DEFAULT_BASE_IMAGE = "python:3.14-slim"
# Raised when what goes into an exec image's content key changes meaning.
EXEC_KEY_VERSION = 1
BUILD_SUMMARY_PATH = sdk_build.SUMMARY_PATH
BUILD_SBOM_PATH = sdk_build.SBOM_PATH

DEFAULT_BUILD_TIMEOUT_SECONDS = 600
DEFAULT_PUSH_TIMEOUT_SECONDS = 300
SUBPROCESS_OUTPUT_CAP_BYTES = 16 * 1024

# What ``docker push`` prints for the tag it pushed: ``<tag>: digest: sha256:... size: ...``.
_PUSHED_DIGEST = re.compile(r"^\S+: digest: (sha256:[0-9a-f]{64})\b", re.MULTILINE)


def _enabled() -> bool:
    """Whether the deployer-side build orchestrator is active.

    Defaults to ``true`` to make early-stage Motet installs work without a
    separate CI pipeline. Operators standing up SaaS-shaped deployments should
    set ``MOTET_DEPLOYER_BUILD_ENABLED=false`` and front the build with their
    own CI (the original ADR-0100 §rule 7 story).
    """
    return env_flag(ENV_ENABLED, default=True)


def hosting_enabled() -> bool:
    """Whether this deployment hosts bundles on bundle worker seats.

    Off by default: a bundle that declares ``worker_requirements_path`` fails
    validation until the operator turns hosting on.
    """
    return env_flag(ENV_HOSTING_ENABLED)


def _registry() -> Optional[str]:
    raw = os.environ.get(ENV_REGISTRY, "").strip().rstrip("/")
    return raw or None


def _tag_prefix() -> str:
    return os.environ.get(ENV_TAG_PREFIX, "motet-bundle-exec").strip() or "motet-bundle-exec"


def image_name_prefixes() -> Tuple[str, ...]:
    """What the names of the images built or pinned here start with, each followed by ``-``."""
    return WORKER_IMAGE_PREFIX, MCP_IMAGE_PREFIX, _tag_prefix().lower()


def _build_timeout() -> int:
    return max(1, env_int(ENV_BUILD_TIMEOUT, DEFAULT_BUILD_TIMEOUT_SECONDS))


def _push_timeout() -> int:
    return max(1, env_int(ENV_PUSH_TIMEOUT, DEFAULT_PUSH_TIMEOUT_SECONDS))


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class BundleImageBuildError(Exception):
    """Raised when the deployer-side build orchestrator cannot produce a pinned
    ``image@sha256:...`` ref. Callers in ``deploy.publish_bundle`` SHOULD wrap
    this in :class:`BundleDeployError` so it surfaces through the standard
    ADR-0029 error envelope. Half-publishing a bundle whose declared
    dependencies couldn't be baked would silently fall back to runtime
    ``pip install`` (banned by ADR-0100 §rule 1), so the failure must be hard.

    The optional ``details`` mapping mirrors the convention used by
    :class:`motet.core.bundles.deploy_models.BundleDeployError` so the
    wrapping site can pass it straight through.
    """

    def __init__(self, message: str, *, details: Optional[Dict[str, object]] = None) -> None:
        super().__init__(message)
        self.details = dict(details or {})


# ---------------------------------------------------------------------------
# Backend abstraction (so a future BuildKit/kaniko swap doesn't ripple)
# ---------------------------------------------------------------------------

# {base image id: identity}: one identity read per base per process.
_BASE_IDENTITIES: Dict[str, str] = {}


class ImageIndex(Protocol):
    """The publisher's index of its built images by content key (``bundle_registry`` image entries): worker,
    exec and MCP server images."""

    def get(self, content_key: str) -> Optional[Dict[str, Any]]: ...

    def put(self, content_key: str, entry: Dict[str, Any]) -> None: ...


def reuse_or_build(
    *,
    backend: Any,
    image_index: Optional[ImageIndex],
    key: str,
    ref_field: str,
    build_field: str,
    event: str,
    bundle_id: str,
    bundle_version: str,
    build: Callable[[], Tuple[str, Dict[str, Any], Dict[str, Any]]],
    log_ref_as: str = "",
    log_fields: Optional[Dict[str, Any]] = None,
) -> Tuple[str, Dict[str, Any], bool]:
    """The image a content key names in the publisher's index when this engine holds or can pull it, else a build.

    Looks ``key`` up in ``image_index``: an entry whose ``ref_field`` pin
    ``backend.ensure_local`` can get is reused (``{event}_reused``), with
    its ``build_field`` record. A pin it cannot get is logged
    (``{event}_reuse_unavailable``) and rebuilt. ``build`` returns the pin,
    its record and any extra index fields (an audit); the pin is indexed
    under ``key`` with ``built_at``. Returns ``(pin, record, reused)``; the
    caller stamps the content key and ``reused`` onto its block. No index
    or no key always builds and indexes nothing.
    """
    log_key = log_ref_as or ref_field
    extra = dict(log_fields or {})
    entry = image_index.get(key) if (image_index is not None and key) else None
    found = str((entry or {}).get(ref_field) or "")
    if found and backend.ensure_local(found):
        logger.info(f"{event}_reused", bundle_id=bundle_id, bundle_version=bundle_version,
                    content_key=key, **{log_key: found}, **extra)
        return found, dict((entry or {}).get(build_field) or {}), True
    if found:
        logger.warning(f"{event}_reuse_unavailable", bundle_id=bundle_id, content_key=key, **{log_key: found})
    pinned, record, index_extra = build()
    if image_index is not None and key:
        image_index.put(key, {"bundle_id": bundle_id, "bundle_version": bundle_version, ref_field: pinned,
                              build_field: record, **index_extra, "built_at": time.time()})
    return pinned, record, False


def fixable_vulnerabilities(fixable: List[Dict[str, Any]]) -> str:
    """The fixable HIGH or CRITICAL findings that refuse an image, as the refusal says them."""
    return "vulnerabilities with a fix, HIGH or CRITICAL: " + ", ".join(
        f"{f['package']} {f['version']} {f['id']} (fixed in {', '.join(f['fix_versions'])})" for f in fixable)


class _DockerCliBackend:
    """Default backend: shells out to ``docker build`` (BuildKit), ``docker
    push`` and ``docker pull``. Requires a reachable docker engine (host
    socket mount or DinD); see ADR-0100 §"Deployer build orchestration" for
    the security posture this implies."""

    def __init__(self, build_timeout_s: int, push_timeout_s: int) -> None:
        self.build_timeout_s = build_timeout_s
        self.push_timeout_s = push_timeout_s

    def _run(
        self,
        argv: list[str],
        *,
        timeout_s: int,
        env: Optional[Dict[str, str]] = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run one docker command; ``env`` adds to ``tool_environment`` (no platform secret reaches it)."""
        # Off the loop: a build runs for minutes, and the platform member that
        # runs it re-claims its stream entries from the loop (a peer reclaims
        # and fails an entry left idle past the reclaim idle).
        try:
            return run_blocking_io(subprocess.run, argv, capture_output=True, text=True, timeout=timeout_s,
                                   check=False, env=tool_environment(env))
        except subprocess.TimeoutExpired as e:
            raise BundleImageBuildError(
                f"Subprocess {argv[0]!r} exceeded {timeout_s}s timeout",
                details={"argv": argv, "timeout_seconds": timeout_s, "stderr": str(e)[:SUBPROCESS_OUTPUT_CAP_BYTES]},
            ) from e
        except FileNotFoundError as e:
            raise BundleImageBuildError(
                f"Required binary not found on PATH: {argv[0]!r}",
                details={"argv": argv, "error": str(e)},
            ) from e

    def push_and_pin(self, image_ref: str) -> str:
        """Push ``image_ref`` and return the pushed ``name@sha256:...``; waits for a clean-up of the registry."""
        from motet.core.bundles.registry_images import RegistryBusy, guarded_push

        try:
            return guarded_push(lambda: self._push_and_pin(image_ref), push_seconds=2 * self.push_timeout_s)
        except RegistryBusy as e:
            raise BundleImageBuildError(str(e), details={"image_ref": image_ref}) from e

    def _push_and_pin(self, image_ref: str) -> str:
        # --- push ------------------------------------------------------------
        push_cmd = ["docker", "push", image_ref]
        logger.info("deployer_push_start", argv=push_cmd)
        proc = self._run(push_cmd, timeout_s=self.push_timeout_s)
        if proc.returncode != 0:
            raise BundleImageBuildError(
                f"docker push {image_ref!r} failed with exit code {proc.returncode}",
                details={
                    "exit_code": proc.returncode,
                    "stdout_tail": (proc.stdout or "")[-SUBPROCESS_OUTPUT_CAP_BYTES:],
                    "stderr_tail": (proc.stderr or "")[-SUBPROCESS_OUTPUT_CAP_BYTES:],
                },
            )

        # The digest the registry stored, from the push's own output. The engine's RepoDigests cannot say: of a
        # multi-platform image it holds in part, the push stores this platform's image under a digest of its own.
        stored = _PUSHED_DIGEST.search(proc.stdout or "")
        if stored is None:
            raise BundleImageBuildError(
                f"docker push {image_ref!r} named no digest: the push may have failed despite exit code 0",
                details={"image_ref": image_ref, "stdout_tail": (proc.stdout or "")[-SUBPROCESS_OUTPUT_CAP_BYTES:]},
            )
        pin = f"{image_ref.rpartition(':')[0]}@{stored.group(1)}"
        if not self.ensure_local(pin):
            raise BundleImageBuildError(f"the pushed image {pin!r} cannot be pulled back", details={"image_ref": image_ref})
        return pin

    def build_dockerfile(
        self,
        *,
        context_dir: Path,
        dockerfile: Path,
        image_ref: str,
        build_args: Dict[str, str],
        target: Optional[str] = None,
    ) -> str:
        """``docker build -f dockerfile [--target]`` over ``context_dir`` with BuildKit; returns the output tail.

        BuildKit builds only the stages ``target`` needs, so a multi-target
        Dockerfile's other stages (and their COPY sources) stay out of the build.
        The command line is ``motet_sdk.bundle_build.build_argv`` (with
        ``--provenance=false``: an attestation would give two builds of the
        same image two digests and every publish a new pin).
        """
        argv = sdk_build.build_argv(context_dir=context_dir, image_ref=image_ref, build_args=build_args,
                                    dockerfile=dockerfile, target=target)
        logger.info("deployer_build_start", argv=argv, image_ref=image_ref)
        proc = self._run(argv, timeout_s=self.build_timeout_s, env={"DOCKER_BUILDKIT": "1"})
        output = ((proc.stdout or "") + (proc.stderr or ""))[-SUBPROCESS_OUTPUT_CAP_BYTES:]
        if proc.returncode != 0:
            reason = sdk_build.build_failure_reason(output)
            raise BundleImageBuildError(
                f"docker build failed with exit code {proc.returncode}" + (f": {reason}" if reason else ""),
                details={"image_ref": image_ref, "exit_code": proc.returncode, "output_tail": output},
            )
        return output

    def tag(self, source_ref: str, target_ref: str) -> None:
        """``docker tag source target``; a failure raises."""
        proc = self._run(["docker", "tag", source_ref, target_ref], timeout_s=30)
        if proc.returncode != 0:
            raise BundleImageBuildError(
                f"docker tag {source_ref!r} {target_ref!r} failed with exit code {proc.returncode}",
                details={"source_ref": source_ref, "target_ref": target_ref,
                         "stderr_tail": (proc.stderr or "")[-SUBPROCESS_OUTPUT_CAP_BYTES:]},
            )

    def image_id(self, image_ref: str) -> str:
        """The local image's id, or "" when the engine does not hold it."""
        proc = self._run(["docker", "image", "inspect", "--format", "{{.Id}}", image_ref], timeout_s=30)
        return (proc.stdout or "").strip() if proc.returncode == 0 else ""

    def image_facts(self, image_ref: str) -> Tuple[str, str, int]:
        """A local image's architecture, OS and size in bytes; ("", "", 0) when the engine does not hold it."""
        proc = self._run(["docker", "image", "inspect", "--format", "{{.Architecture}} {{.Os}} {{.Size}}", image_ref],
                         timeout_s=30)
        parts = (proc.stdout or "").split() if proc.returncode == 0 else []
        if len(parts) != 3 or not parts[2].isdigit():
            return "", "", 0
        return parts[0], parts[1], int(parts[2])

    def engine_platform(self) -> Tuple[str, str]:
        """The engine's architecture and OS as images name them (``amd64``, ``linux``)."""
        proc = self._run(["docker", "version", "--format", "{{.Server.Arch}} {{.Server.Os}}"], timeout_s=30)
        parts = (proc.stdout or "").split() if proc.returncode == 0 else []
        return (parts[0], parts[1]) if len(parts) == 2 else ("", "")

    def container_on_port(self, port: str) -> str:
        """The container of this engine published on ``port``, or ""."""
        proc = self._run(["docker", "ps", "--quiet", "--filter", f"publish={port}"], timeout_s=30)
        found = (proc.stdout or "").split() if proc.returncode == 0 else []
        return found[0] if len(found) == 1 else ""

    def exec_in(self, container: str, argv: List[str], *, timeout_s: int) -> str:
        """The output of a command run in ``container``, stopped there after ``timeout_s``."""
        proc = self._run(["docker", "exec", container, "timeout", str(timeout_s), *argv], timeout_s=timeout_s + 30)
        if proc.returncode != 0:
            raise BundleImageBuildError(f"{' '.join(argv)} failed with exit code {proc.returncode}",
                                        details={"container": container,
                                                 "stderr_tail": (proc.stderr or "")[-SUBPROCESS_OUTPUT_CAP_BYTES:]})
        return proc.stdout or ""

    def ensure_local(self, image_ref: str) -> bool:
        """Whether ``image_ref`` is on this engine, pulling it when it is not."""
        if self.image_id(image_ref):
            return True
        proc = self._run(["docker", "pull", image_ref], timeout_s=self.push_timeout_s)
        if proc.returncode != 0:
            logger.warning("deployer_image_pull_failed", image_ref=image_ref,
                           stderr_tail=(proc.stderr or "")[-500:])
        return proc.returncode == 0

    def base_identity(self, base_image: str) -> str:
        """The base's identity (``motet_sdk.bundle_build.identity`` run inside it), cached by image id."""
        image_id = self.image_id(base_image)
        if image_id and image_id in _BASE_IDENTITIES:
            return _BASE_IDENTITIES[image_id]
        try:
            identity = str(run_blocking_io(sdk_build.read_base_identity, base_image)["identity"])
        except (sdk_build.BuildError, KeyError, ValueError) as e:
            raise BundleImageBuildError(f"could not read the identity of {base_image}: {e}",
                                        details={"base_image": base_image, **getattr(e, "details", {})}) from e
        image_id = image_id or self.image_id(base_image)
        if image_id:
            _BASE_IDENTITIES[image_id] = identity
        return identity

    def read_image_file(self, image_ref: str, path: str) -> bytes:
        """One file out of a local image (``motet_sdk.bundle_build.read_image_file``)."""
        try:
            return run_blocking_io(sdk_build.read_image_file, image_ref, path)
        except sdk_build.BuildError as e:
            raise BundleImageBuildError(str(e), details={"image_ref": image_ref, "path": path, **e.details}) from e


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def default_backend() -> "_DockerCliBackend":
    """The Docker backend with the deployer's build and push timeouts."""
    return _DockerCliBackend(build_timeout_s=_build_timeout(), push_timeout_s=_push_timeout())


def mcp_server_registry(what: str, details: Dict[str, object]) -> str:
    """The build registry an MCP server's image is pinned in; raises when the deployer is off or names none."""
    if not _enabled():
        raise BundleImageBuildError(f"{what} is pinned by the deployer; {ENV_ENABLED} is off", details=details)
    registry = _registry()
    if not registry:
        raise BundleImageBuildError(f"{ENV_REGISTRY} is not set", details=details)
    return registry


def project_root() -> Path:
    """Locate the repo root so we can reach the in-repo Dockerfiles and build inputs.

    This module lives at ``motet/core/bundles/bundle_image_build.py``, so the
    project root is three parents up. The index tracks this file's directory
    depth — moving this module to a different nesting level silently resolves
    to the wrong root, surfacing as "build inputs missing".
    """
    return Path(__file__).resolve().parents[3]


def _normalize_tag_segment(s: str) -> str:
    """Make a string OCI-tag-safe (alnum, ``_``, ``.``, ``-``; max 128 chars)."""
    safe = re.sub(r"[^A-Za-z0-9_.\-]", "-", s).strip("-.")
    return (safe or "untagged")[:128]


def _resolve_image_ref(*, registry: str, bundle_id: str, bundle_version: str) -> str:
    """Compose ``{registry}/{prefix}-{bundle_id}:{version}`` (tag form, pre-digest)."""
    name = _normalize_tag_segment(f"{_tag_prefix()}-{bundle_id}").lower()
    tag = _normalize_tag_segment(bundle_version) or "latest"
    return f"{registry}/{name}:{tag}"


def exec_tooling_sha256() -> str:
    """Hash of the exec image's recipe: its Dockerfile, the build steps and the locked build tools."""
    return sdk_build.tooling_sha256((project_root() / EXEC_DOCKERFILE, *sdk_build.EXEC_CONTEXT_FILES))


def exec_content_key(*, bundle_id: str, requirements: bytes, inline_index: bytes, stack_name: str,
                     stack_identity: str, tooling: Optional[str] = None) -> str:
    """The content key of a bundle's exec image (64 hex characters).

    It names what decides the image: the bundle, its requirements' bytes,
    its ``inline.json`` (each script's block, lockfile and the Python chosen
    for it; ``b""`` without blocks), the stack's name and image id, and the
    exec build tooling. ``kind`` keeps it apart from worker image keys in
    the one image index.
    """
    material = {
        "key_version": EXEC_KEY_VERSION,
        "kind": "exec",
        "bundle_id": str(bundle_id),
        "requirements_sha256": hashlib.sha256(requirements).hexdigest(),
        "inline_index_sha256": hashlib.sha256(inline_index).hexdigest(),
        "stack": str(stack_name),
        "stack_identity": str(stack_identity),
        "tooling_sha256": tooling or exec_tooling_sha256(),
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def _exec_key(backend: Any, *, bundle_id: str, requirements: bytes, inline_index: bytes, base_image: str,
              stack_name: str, details: Dict[str, object]) -> str:
    """The exec image's content key, or "" when the base's image id cannot be read (the build then goes unindexed)."""
    identity = backend.image_id(base_image) if backend.ensure_local(base_image) else ""
    if not identity:
        logger.warning("deployer_exec_key_unavailable", base_image=base_image, **details)
        return ""
    return exec_content_key(bundle_id=bundle_id, requirements=requirements, inline_index=inline_index,
                            stack_name=stack_name, stack_identity=identity)


def _build_audited_image(
    *,
    backend: _DockerCliBackend,
    dockerfile: Path,
    target: str,
    build_args: Dict[str, str],
    image_ref: str,
    requirements: bytes,
    catalog_sha256: Optional[str],
    details: Dict[str, object],
    inline_index: Optional[bytes] = None,
    sdk: bool = False,
) -> tuple[str, Dict[str, Any]]:
    """Build ``target`` of an in-repo Dockerfile, read its build summary, push and pin.

    The context holds the requirements (as ``requirements.in``) and the
    SDK's build inputs, nothing else from the bundle, so no bundle code
    runs at build time. With ``sdk`` (a worker image) it also holds this
    release's SDK wheel (``motet_sdk.bundle_build.write_context``). ``dockerfile`` is
    relative to the project root (the exec image's) or absolute (the SDK's
    bundle recipe). Before the push, the requirements hash the build recorded must
    match the bundle's bytes and ``catalog_sha256`` (what validate recorded).
    With ``inline_index`` (an exec image), the context also holds the inline
    build step and ``inline.json``, and the build's inline record must name
    that index's hash; ``summary.json`` then carries it as ``inline``.
    Returns ``(name@sha256:..., summary.json)``.
    """
    dockerfile = project_root() / dockerfile
    context_files = sdk_build.CONTEXT_FILES if sdk else sdk_build.EXEC_CONTEXT_FILES
    missing = [str(p) for p in [dockerfile, *context_files] if not p.is_file()]
    if missing:
        raise BundleImageBuildError(f"Bundle image build inputs missing: {missing}", details=details)
    slug = _normalize_tag_segment(str(details.get("bundle_id") or "bundle"))
    with tempfile.TemporaryDirectory(prefix=f"motet-{target}-build-{slug}-") as tmp:
        ctx = Path(tmp)
        if sdk:
            sdk_build.write_context(ctx, requirements)
        else:
            sdk_build.write_exec_context(ctx, requirements, inline_index)
        backend.build_dockerfile(
            context_dir=ctx, dockerfile=dockerfile, image_ref=image_ref, build_args=build_args, target=target
        )
    raw = backend.read_image_file(image_ref, BUILD_SUMMARY_PATH)
    try:
        summary = json.loads(raw.decode("utf-8"))
    except ValueError as e:
        raise BundleImageBuildError(f"{BUILD_SUMMARY_PATH} in {image_ref} is not JSON", details=details) from e
    built_sha = summary.get("requirements_sha256")
    for label, expected in (("bundle", hashlib.sha256(requirements).hexdigest()), ("catalog", catalog_sha256)):
        if expected and built_sha != expected:
            raise BundleImageBuildError(
                f"requirements_sha256 mismatch between {label} and built image",
                details={**details, f"{label}_sha256": expected, "build_sha256": built_sha},
            )
    if inline_index is not None:
        try:
            inline = json.loads(backend.read_image_file(image_ref, INLINE_SUMMARY_PATH).decode("utf-8"))
        except ValueError as e:
            raise BundleImageBuildError(f"{INLINE_SUMMARY_PATH} in {image_ref} is not JSON", details=details) from e
        want = hashlib.sha256(inline_index).hexdigest()
        if inline.get("index_sha256") != want:
            raise BundleImageBuildError(
                "inline.json hash mismatch between the build context and the built image",
                details={**details, "index_sha256": want, "build_index_sha256": inline.get("index_sha256")},
            )
        summary = {**summary, "inline": inline}
    return backend.push_and_pin(image_ref), summary


def _build_record(summary: Dict[str, Any], *, base_image: str) -> Dict[str, Any]:
    """The catalog's record of one audited bundle image build."""
    return {
        "base_image": base_image,
        "packages": list(summary.get("packages") or []),
        "findings": list(summary.get("findings") or []),
        "sbom_sha256": summary.get("sbom_sha256"),
        "sbom_path": BUILD_SBOM_PATH,
    }


def _resolve_exec_base(
    bundle_id: str, exec_meta: Dict[str, Any], *, inline: bool = False,
) -> tuple[Optional[str], Optional[str]]:
    """``(stack image ref, stack name)`` for the exec image's base.

    ``base_image_stack`` wins over ``runtime_capabilities``. An unknown or
    unpinned stack, or capabilities no pinned stack satisfies, give no image
    ref (the caller uses ``EXEC_DEFAULT_BASE_IMAGE``); validate has already
    warned about it, and a working image is better than a blocked publish.
    With ``inline`` (the bundle's scripts have ``# /// script`` blocks, which
    run with ``uv``), a bundle that names neither builds on ``code``, and
    ``runtime_capabilities`` also ask for ``uv``. Lint refuses a named stack
    without ``uv``.
    """
    from motet.core.execution.image_stacks import (
        CODE_STACK,
        resolve_image_stack,
        resolve_image_stack_for_capabilities,
    )

    declared_stack = str(exec_meta.get("base_image_stack") or "").strip() or None
    runtime_capabilities = exec_meta.get("runtime_capabilities")
    if inline and declared_stack is None:
        if isinstance(runtime_capabilities, list) and runtime_capabilities:
            runtime_capabilities = sorted({*(str(c) for c in runtime_capabilities), "uv"})
        else:
            declared_stack = CODE_STACK
    if declared_stack is not None:
        stack = resolve_image_stack(declared_stack)
        if stack is None:
            logger.warning("deployer_build_unknown_stack", bundle_id=bundle_id, base_image_stack=declared_stack,
                           fallback=EXEC_DEFAULT_BASE_IMAGE)
            return None, declared_stack
        if not stack.is_pinned:
            logger.warning("deployer_build_unpinned_stack", bundle_id=bundle_id, base_image_stack=declared_stack,
                           fallback=EXEC_DEFAULT_BASE_IMAGE)
            return None, declared_stack
        return stack.oci_image_ref, declared_stack
    if isinstance(runtime_capabilities, list) and runtime_capabilities:
        resolution = resolve_image_stack_for_capabilities([str(c) for c in runtime_capabilities])
        if resolution.matched and resolution.stack is not None:
            logger.info("deployer_build_stack_resolved_from_capabilities", bundle_id=bundle_id,
                        image_stack=resolution.stack.name, runtime_capabilities=runtime_capabilities)
            return resolution.stack.oci_image_ref, resolution.stack.name
        logger.warning("deployer_build_capability_stack_unresolved", bundle_id=bundle_id,
                       runtime_capabilities=runtime_capabilities,
                       missing_capabilities=resolution.missing_capabilities, fallback=EXEC_DEFAULT_BASE_IMAGE)
    return None, None


def _with_script_pythons(index: bytes, scripts: Any, details: Dict[str, object]) -> bytes:
    """``inline.json`` with each script's Python: "" for the stack's own, else the minor version to install."""
    from motet.core.execution.image_stacks import script_python

    data = json.loads(index)
    by_path = {s.path: s for s in scripts}
    for entry in data.get("scripts") or []:
        script = by_path.get(entry.get("path"))
        python = script_python(script.requires_python if script is not None else "")
        if python is None:
            raise BundleImageBuildError(
                f"{entry.get('path')}: requires-python admits no Python a skill script can run on",
                details={**details, "requires_python": getattr(script, "requires_python", "")},
            )
        entry["python"] = python
    return json.dumps(data, indent=2, sort_keys=True).encode("utf-8")


def build_and_pin_exec_image(
    *,
    bundle_id: str,
    bundle_version: str,
    bundle_files: Dict[str, bytes],
    exec_meta: Optional[Dict[str, Any]],
    backend: Optional[_DockerCliBackend] = None,
    image_index: Optional[ImageIndex] = None,
) -> Optional[Dict[str, Any]]:
    """Build (or reuse) the bundle exec image and return ``exec_meta`` with it pinned.

    Returns ``None`` (no change) when:

    - The orchestrator is disabled (``MOTET_DEPLOYER_BUILD_ENABLED=false``).
    - The bundle has no ``exec`` block (no ``config/exec.yaml`` and no
      skill script with a ``# /// script`` block).
    - The bundle declared ``oci_image_ref`` itself: its pin always wins.
    - The bundle declared no ``requirements_path`` and its scripts have no
      ``# /// script`` block: there is nothing to install, so the image
      stack is sufficient on its own.

    Scripts with blocks add ``inline.json`` to the context and build the
    ``exec-inline`` target (see the module notes); their hash must match
    the catalog's ``inline_dependencies_sha256``, and ``exec_build`` gains
    ``inline`` (each script's installed packages and findings).

    With ``image_index`` (the publisher's), the content key
    (``exec_content_key``) is looked up after those checks: a pin this
    engine holds or can pull is reused with its build record (no build;
    ``exec_build.reused``), and a miss builds and records the pin under
    the key. Either way the block gains ``exec_content_key``.

    Otherwise the image is the bundle's image stack (``_resolve_exec_base``,
    else ``EXEC_DEFAULT_BASE_IMAGE``) plus the requirements in ``/opt/bundle``:
    resolved against the stack's packages, hash-pinned, wheels only, audited
    (a fixable HIGH or CRITICAL finding fails the build) and recorded with a
    CycloneDX SBOM in ``/opt/bundle.meta``. The returned ``exec_meta`` gains
    ``oci_image_ref`` (``name@sha256:...``) and ``exec_build`` (base image,
    stack, installed packages, audit findings, SBOM hash).

    Raises :class:`BundleImageBuildError` when the build, audit, push or
    digest resolution fails, or when the built requirements hash differs from
    the bundle's file or the catalog's. Callers MUST treat this as a publish failure (never fall
    back to runtime ``pip install``).
    """
    if not _enabled():
        logger.debug("deployer_build_skipped_disabled", bundle_id=bundle_id)
        return None
    if not exec_meta:
        logger.debug("deployer_build_skipped_no_exec_meta", bundle_id=bundle_id)
        return None
    if exec_meta.get("oci_image_ref"):
        logger.info("deployer_build_skipped_bundle_pinned", bundle_id=bundle_id,
                    oci_image_ref=exec_meta["oci_image_ref"])
        return None
    from motet_sdk.inline_script import inline_dependencies_sha256, inline_scripts

    requirements_path = exec_meta.get("requirements_path")
    scripts = inline_scripts(bundle_files)
    if not requirements_path and not scripts:
        logger.debug("deployer_build_skipped_no_requirements", bundle_id=bundle_id)
        return None

    details: Dict[str, object] = {"bundle_id": bundle_id, "requirements_path": requirements_path or ""}
    req_blob = b""
    if requirements_path:
        # Defensive: lint should have caught these, but a build crash must not
        # look like an arbitrary subprocess failure.
        if requirements_path.startswith("/") or ".." in requirements_path.split("/"):
            raise BundleImageBuildError("Unsafe requirements_path rejected at build time", details=details)
        found = bundle_files.get(requirements_path)
        if found is None:
            raise BundleImageBuildError(
                f"requirements_path {requirements_path!r} not present in bundle files", details=details
            )
        req_blob = found
    inline_index: Optional[bytes] = None
    if scripts:
        inline_sha = inline_dependencies_sha256(scripts, bundle_files)
        catalog_inline = str(exec_meta.get("inline_dependencies_sha256") or "")
        if inline_sha != catalog_inline:
            raise BundleImageBuildError(
                "inline_dependencies_sha256 mismatch between catalog and bundle",
                details={**details, "catalog_sha256": catalog_inline, "bundle_sha256": inline_sha},
            )
        inline_index = _with_script_pythons(sdk_build.inline_index(bundle_files), scripts, details)
        details["inline_scripts"] = [s.path for s in scripts]
    registry = _registry()
    if not registry:
        raise BundleImageBuildError(
            f"Deployer build is enabled but {ENV_REGISTRY} is not set — refusing "
            "to build an image with no destination registry",
            details={**details, "env_var": ENV_REGISTRY},
        )
    if backend is None:
        backend = default_backend()

    stack_image, stack_name = _resolve_exec_base(bundle_id, exec_meta, inline=bool(scripts))
    base_image = stack_image or EXEC_DEFAULT_BASE_IMAGE
    key = ""
    if image_index is not None:
        key = _exec_key(backend, bundle_id=bundle_id, requirements=req_blob, inline_index=inline_index or b"",
                        base_image=base_image, stack_name=stack_name or "", details=details)
    requirements_sha256 = hashlib.sha256(req_blob).hexdigest()

    def _build() -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
        image_ref = _resolve_image_ref(registry=registry, bundle_id=bundle_id, bundle_version=bundle_version)
        pinned, summary = _build_audited_image(
            backend=backend,
            dockerfile=EXEC_DOCKERFILE,
            target=EXEC_INLINE_TARGET if scripts else EXEC_TARGET,
            build_args={
                "BASE_IMAGE": base_image,
                "BASE_IMAGE_STACK": stack_name or "",
                "REQUIREMENTS_SHA256": requirements_sha256,
            },
            image_ref=image_ref,
            requirements=req_blob,
            catalog_sha256=exec_meta.get("requirements_sha256"),
            details=details,
            inline_index=inline_index,
        )
        record: Dict[str, Any] = {**_build_record(summary, base_image=base_image), "base_image_stack": stack_name}
        if scripts:
            record["inline"] = [
                {"path": s.get("path"), "lockfile": bool(s.get("lockfile")), "python": s.get("python") or "",
                 "packages": [f"{name}=={version}" for name, version in sorted((s.get("installed") or {}).items())],
                 "findings": list(s.get("findings") or []), "sbom_sha256": s.get("sbom_sha256")}
                for s in (summary.get("inline") or {}).get("scripts") or []
            ]
        return pinned, record, {}

    pinned, record, reused = reuse_or_build(
        backend=backend, image_index=image_index, key=key, ref_field="oci_image_ref", build_field="exec_build",
        event="deployer_exec_build", bundle_id=bundle_id, bundle_version=bundle_version, build=_build)
    updated = _pinned_exec_meta(exec_meta, pinned, record, stack_name=stack_name, inline=bool(scripts))
    if key and image_index is not None:
        updated["exec_content_key"] = key
        updated["exec_build"].update({"content_key": key, "reused": reused})
    if reused:
        return updated
    logger.info(
        "deployer_build_complete",
        bundle_id=bundle_id,
        bundle_version=bundle_version,
        oci_image_ref=pinned,
        base_image=base_image,
        packages=len(updated["exec_build"]["packages"]),
        findings=len(updated["exec_build"]["findings"]),
        content_key=key,
    )
    return updated


def _pinned_exec_meta(exec_meta: Dict[str, Any], ref: str, record: Dict[str, Any], *, stack_name: Optional[str],
                      inline: bool) -> Dict[str, Any]:
    """``exec_meta`` with its image pinned to ``ref`` and its build record; a block-only bundle names its stack."""
    updated = dict(exec_meta)
    updated["oci_image_ref"] = ref
    updated["exec_build"] = dict(record)
    if inline and stack_name and not exec_meta.get("base_image_stack") and not exec_meta.get("runtime_capabilities"):
        updated["base_image_stack"] = stack_name
    return updated


def mcp_server_image_ref(*, registry: str, bundle_id: str, bundle_version: str) -> str:
    """``{registry}/motet-mcp-{server}:{version}`` (tag form, pre-digest)."""
    name = _normalize_tag_segment(f"{MCP_IMAGE_PREFIX}-{bundle_id}").lower().replace("_", "-")
    tag = _normalize_tag_segment(bundle_version) or "latest"
    return f"{registry}/{name}:{tag}"


def build_registry_host() -> str:
    """The stack's build registry host ("" when unset)."""
    return (_registry() or "").split("/", 1)[0].lower()


def tenant_image_refusal(backend: Any, image_ref: str) -> str:
    """Why a tenant's image is not copied: larger than the cap, or another architecture or OS than the engine."""
    from motet.core.config import get_config

    arch, os_name, size = backend.image_facts(image_ref)
    engine_arch, engine_os = backend.engine_platform()
    limit = int(get_config().mcp_image_max_bytes)
    if size > limit:
        return f"the image is {size / 2**30:.1f} GiB, more than the {limit / 2**30:.1f} GiB a server's image may be"
    if not arch or (engine_arch and (arch, os_name) != (engine_arch, engine_os)):
        return (f"the image is built for {os_name or '?'}/{arch or '?'}; this stack runs "
                f"{engine_os or '?'}/{engine_arch or '?'}")
    return ""


def platform_pinned_mcp_image(bundle_id: str, image_ref: str) -> bool:
    """Whether ``image_ref`` is the platform's own pin of this server (``{registry}/motet-mcp-{server}@sha256:...``)."""
    registry = _registry()
    if not registry:
        return False
    repo = mcp_server_image_ref(registry=registry, bundle_id=bundle_id, bundle_version="x").rsplit(":", 1)[0]
    return str(image_ref or "").startswith(f"{repo}@sha256:")


def pin_mcp_server_image(
    *,
    bundle_id: str,
    bundle_version: str,
    server: Dict[str, Any],
    copy_digest: bool = False,
    backend: Optional[_DockerCliBackend] = None,
) -> Dict[str, Any]:
    """An ``mcp`` bundle's server with its image pinned by digest in the stack's build registry.

    The image ``server.yaml`` names (``exec_image``) is pulled when this
    engine does not hold it, tagged ``{registry}/motet-mcp-{server}:{version}``
    and pushed, and ``exec_image`` becomes the pushed ``name@sha256:...``: one
    image per package version, in a registry every host of the stack reads.
    A ref that is already a digest (a stored version published again) is
    kept when the engine holds or can pull it, unless ``copy_digest`` asks
    for it in the stack's registry too (a tenant's image: the platform
    holds what its seats run); the platform's own pin is always kept.
    Nothing is built.

    Returns the server with ``exec_image`` pinned; the first pin also adds
    ``image_source`` (the ref the bundle named). Raises
    :class:`BundleImageBuildError` on any failure; publish fails with it.
    """
    declared = str((server or {}).get("exec_image") or "").strip()
    details: Dict[str, object] = {"bundle_id": bundle_id, "exec_image": declared}
    if not declared:
        raise BundleImageBuildError(f"MCP server '{bundle_id}' names no exec_image", details=details)
    registry = mcp_server_registry("An mcp bundle's image", details)
    if backend is None:
        backend = default_backend()
    if not backend.ensure_local(declared):
        raise BundleImageBuildError(f"MCP server image {declared!r} is not reachable", details=details)
    pinned = dict(server)
    if copy_digest and not platform_pinned_mcp_image(bundle_id, declared):
        refusal = tenant_image_refusal(backend, declared)
        if refusal:
            raise BundleImageBuildError(f"MCP server '{bundle_id}': {refusal}", details=details)
    if "@sha256:" in declared and (not copy_digest or platform_pinned_mcp_image(bundle_id, declared)):
        logger.info("deployer_mcp_server_image_kept", bundle_id=bundle_id, bundle_version=bundle_version,
                    exec_image=declared)
        return pinned
    target = mcp_server_image_ref(registry=registry, bundle_id=bundle_id, bundle_version=bundle_version)
    backend.tag(declared, target)
    pinned["exec_image"] = backend.push_and_pin(target)
    pinned["image_source"] = declared
    logger.info("deployer_mcp_server_image_pinned", bundle_id=bundle_id, bundle_version=bundle_version,
                image_source=declared, exec_image=pinned["exec_image"])
    return pinned


def _worker_image_ref(*, registry: str, bundle_id: str, bundle_version: str) -> str:
    """``{registry}/motet-bundle-worker-{bundle_id}:{version}`` (tag form, pre-digest): a Node runtime's image."""
    name = _normalize_tag_segment(f"{WORKER_IMAGE_PREFIX}-{bundle_id}").lower()
    tag = _normalize_tag_segment(bundle_version) or "latest"
    return f"{registry}/{name}:{tag}"


def _python_image_ref(*, registry: str, runtime: str, content_key: str) -> str:
    """``{registry}/motet-bundle-worker-{runtime}:{key prefix}`` (tag form, pre-digest): a Python runtime's image
    belongs to its content, not to one bundle."""
    name = _normalize_tag_segment(f"{WORKER_IMAGE_PREFIX}-{runtime}").lower()
    return f"{registry}/{name}:{content_key[:24]}"


def runtime_base_image(runtime: str) -> str:
    """A runtime's base image: the runtime's own variable (``MOTET_BUNDLE_BASE_IMAGE_NODE26``), else beside
    ``MOTET_BUNDLE_BASE_IMAGE``; "" when neither names it."""
    base = os.environ.get(ENV_BUNDLE_BASE_IMAGE, "").strip()
    if not base:
        return os.environ.get(sdk_build.runtime_base_env(runtime), "").strip()
    return sdk_build.default_runtime_base_image(runtime, base)


def _python_content_key(backend: Any, base_image: str, requirement_set: bytes, sdk_sha256: str) -> str:
    """A Python runtime's worker image content key: the requirement set, the SDK wheel, the base's identity."""
    return sdk_build.content_key(requirements=requirement_set, base_identity=backend.base_identity(base_image),
                                 sdk_sha256=sdk_sha256)


def _node_content_key(backend: Any, base_image: str, bundle_id: str, dependencies: bytes) -> str:
    """A Node runtime's worker image content key: the bundle, its dependencies, the base's identity, the recipe."""
    return sdk_build.content_key(bundle_id=bundle_id, requirements=dependencies,
                                 base_identity=backend.base_identity(base_image),
                                 tooling=sdk_build.tooling_sha256(sdk_build.NODE_TOOLING_FILES))


def current_worker_content_key(
    *,
    bundle_id: str,
    bundle_files: Dict[str, bytes],
    exec_meta: Optional[Dict[str, Any]],
    backend: Optional[_DockerCliBackend] = None,
) -> str:
    """The content key ``build_and_pin_worker_image`` would give a hosted bundle's files on this release.

    The key of the image a publish would build or reuse now: this
    release's SDK and the runtime's deployed base, with the bundle's
    requirement set (a Node runtime's ``package.json`` and lockfile). A
    version whose recorded ``worker_content_key`` equals it already runs
    on this release's base and SDK. Nothing is built. Raises
    :class:`BundleImageBuildError` when the key cannot be told: no base
    named or reachable, a requirements file or lockfile the files lack,
    an SDK that cannot be packed.
    """
    from motet_sdk.bundle_runtimes import DEFAULT_RUNTIME, LANGUAGE_NODE, RUNTIME_KEY, runtime_language

    runtime = str((exec_meta or {}).get(RUNTIME_KEY) or DEFAULT_RUNTIME)
    details: Dict[str, object] = {"bundle_id": bundle_id, "runtime": runtime}
    base_image = runtime_base_image(runtime)
    if not base_image:
        raise BundleImageBuildError(f"{sdk_build.runtime_base_env(runtime)} is not set and {ENV_BUNDLE_BASE_IMAGE} "
                                    f"names no bundle-base ref to find {runtime}'s base beside", details=details)
    if backend is None:
        backend = default_backend()
    if not backend.ensure_local(base_image):
        raise BundleImageBuildError(f"{runtime}'s base image {base_image!r} is not reachable",
                                    details={**details, "base_image": base_image})
    if runtime_language(runtime) == LANGUAGE_NODE:
        try:
            package_json, lockfile = sdk_build.node_dependencies_of(bundle_files)
        except KeyError as e:
            raise BundleImageBuildError(f"a {runtime} bundle needs worker_lockfile_path and its package.json; "
                                        f"{e.args[0]!r} is missing", details=details) from e
        return _node_content_key(backend, base_image, bundle_id,
                                 sdk_build.node_dependencies_bytes(package_json, lockfile))
    requirements_path = str((exec_meta or {}).get("worker_requirements_path") or "").strip()
    req_blob = bundle_files.get(requirements_path) if requirements_path else b""
    if req_blob is None:
        raise BundleImageBuildError(
            f"worker_requirements_path {requirements_path!r} not present in bundle files", details=details)
    try:
        wheel = sdk_build.sdk_wheel()
    except RuntimeError as e:
        raise BundleImageBuildError(f"this release's SDK could not be packed for the image: {e}", details=details) from e
    return _python_content_key(backend, base_image, sdk_build.requirement_set(req_blob), wheel.sha256)


def build_and_pin_worker_image(
    *,
    bundle_id: str,
    bundle_version: str,
    bundle_files: Dict[str, bytes],
    exec_meta: Optional[Dict[str, Any]],
    backend: Optional[_DockerCliBackend] = None,
    image_index: Optional[ImageIndex] = None,
    stored_pin: str = "",
    hosted: bool = False,
) -> Optional[Dict[str, Any]]:
    """Build (or reuse) a hosted bundle's worker image and return ``exec_meta`` with it pinned.

    A bundle is hosted when its catalog says so (``hosted``: it ships
    command or tool modules) or its ``config/exec.yaml`` declares
    ``worker_requirements_path``. A Python runtime's image is the
    runtime's interpreter-only base plus ``/opt/bundle``: this release's
    SDK, the SDK's dependencies and the packages that file names, built
    from the SDK's ``bundle.Dockerfile`` (``motet_sdk.bundle_build``):
    resolved together, hash-pinned, wheels only, audited (a fixable HIGH or
    CRITICAL finding fails the build) and recorded with a CycloneDX SBOM in
    ``/opt/bundle.meta``. A bundle that declares no requirements gets the
    SDK and its dependencies alone.

    ``stored_pin`` is the image a stored package version was published
    with (an install or rollback publishes the version again): it is kept
    when this engine holds or can pull it, so every tenant runs the image
    the version was tested with, whatever the platform's base is now; a
    pin the engine cannot get is a failure, never a rebuild.

    The content key (``motet_sdk.bundle_build.content_key``: the
    requirement set, the SDK wheel's hash, the base's identity, the build
    tooling; no bundle) is looked up in ``image_index`` (the publisher's)
    first. A hit whose image this engine holds or can pull reuses that pin
    and its build record, whichever of the publisher's bundles built it: no
    build, no new packages disk, no seat re-minted. A miss builds and
    records the pin under the key.

    Returns ``None`` when the bundle is not hosted. The returned ``exec_meta``
    gains ``worker_image_ref`` (``name@sha256:...``), ``worker_content_key``
    and ``worker_build`` (the installed packages, audit findings, SBOM hash,
    the ``runtime``, the ``sdk`` and ``python`` the image holds, the
    content key and whether it was ``reused``). Raises
    :class:`BundleImageBuildError` on any failure; publish must fail with it.
    """
    requirements_path = str((exec_meta or {}).get("worker_requirements_path") or "").strip()
    if not (hosted or requirements_path):
        return None
    details: Dict[str, object] = {"bundle_id": bundle_id, "worker_requirements_path": requirements_path}
    if not hosting_enabled():
        raise BundleImageBuildError(
            f"Bundle '{bundle_id}' is hosted (it has code or worker requirements) but {ENV_HOSTING_ENABLED} is off",
            details=details,
        )
    if not _enabled():
        raise BundleImageBuildError(
            f"A hosted bundle needs deployer builds; {ENV_ENABLED} is off", details=details
        )
    from motet_sdk.bundle_runtimes import DEFAULT_RUNTIME, LANGUAGE_NODE, RUNTIME_KEY, runtime_language

    runtime = str((exec_meta or {}).get(RUNTIME_KEY) or DEFAULT_RUNTIME)
    if runtime_language(runtime) == LANGUAGE_NODE:
        return _build_and_pin_node_image(
            bundle_id=bundle_id, bundle_version=bundle_version, bundle_files=bundle_files, exec_meta=exec_meta,
            runtime=runtime, backend=backend, image_index=image_index, stored_pin=stored_pin)
    details["runtime"] = runtime
    if requirements_path.startswith("/") or ".." in requirements_path.split("/"):
        raise BundleImageBuildError("Unsafe worker_requirements_path rejected at build time", details=details)
    # A hosted bundle that declares no requirements gets the SDK and its dependencies alone.
    req_blob = bundle_files.get(requirements_path) if requirements_path else b""
    if req_blob is None:
        raise BundleImageBuildError(
            f"worker_requirements_path {requirements_path!r} not present in bundle files", details=details
        )
    registry = _registry()
    if not registry:
        raise BundleImageBuildError(f"{ENV_REGISTRY} is not set", details=details)
    base_image = runtime_base_image(runtime)
    if not base_image:
        raise BundleImageBuildError(f"{sdk_build.runtime_base_env(runtime)} is not set and {ENV_BUNDLE_BASE_IMAGE} "
                                    f"names no bundle-base ref to find {runtime}'s base beside", details=details)
    catalog_sha256 = str((exec_meta or {}).get("worker_requirements_sha256") or "")
    if catalog_sha256 and catalog_sha256 != hashlib.sha256(req_blob).hexdigest():
        raise BundleImageBuildError("requirements_sha256 mismatch between catalog and bundle",
                                    details={**details, "catalog_sha256": catalog_sha256})
    if backend is None:
        backend = default_backend()

    if stored_pin:
        return _keep_stored_pin(backend, exec_meta, stored_pin, bundle_id=bundle_id, bundle_version=bundle_version,
                                details=details)
    if not backend.ensure_local(base_image):
        raise BundleImageBuildError(f"{runtime}'s base image {base_image!r} is not reachable",
                                    details={**details, "base_image": base_image})
    # What is built and keyed is the requirement set, so files that ask for the same packages share an image.
    requirement_set = sdk_build.requirement_set(req_blob)
    try:
        wheel = sdk_build.sdk_wheel()
    except RuntimeError as e:
        raise BundleImageBuildError(f"this release's SDK could not be packed for the image: {e}", details=details) from e
    key = _python_content_key(backend, base_image, requirement_set, wheel.sha256)
    updated = dict(exec_meta or {})
    updated["worker_content_key"] = key

    def _build() -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
        pinned, summary = _build_audited_image(
            backend=backend,
            dockerfile=WORKER_DOCKERFILE,
            target=WORKER_TARGET,
            build_args={"BUNDLE_BASE_IMAGE": base_image, "BUNDLE_RUNTIME": runtime},
            image_ref=_python_image_ref(registry=registry, runtime=runtime, content_key=key),
            requirements=requirement_set,
            catalog_sha256=None,
            details=details,
            sdk=True,
        )
        built_sdk = dict(summary.get("sdk") or {})
        if built_sdk.get("sha256") != wheel.sha256:
            raise BundleImageBuildError("the built image's SDK is not this release's",
                                        details={**details, "sdk_sha256": wheel.sha256, "build_sdk": built_sdk})
        record = {**_build_record(summary, base_image=base_image), "runtime": runtime, "sdk": built_sdk,
                  "python": summary.get("python")}
        return pinned, record, {}

    pinned, record, reused = reuse_or_build(
        backend=backend, image_index=image_index, key=key, ref_field="worker_image_ref", build_field="worker_build",
        event="deployer_worker_build", bundle_id=bundle_id, bundle_version=bundle_version, build=_build,
        log_fields={"runtime": runtime})
    updated["worker_image_ref"] = pinned
    updated["worker_build"] = {**record, "content_key": key, "reused": reused}
    if reused:
        return updated
    logger.info(
        "deployer_worker_build_complete",
        bundle_id=bundle_id,
        bundle_version=bundle_version,
        content_key=key,
        worker_image_ref=pinned,
        runtime=runtime,
        packages=len(updated["worker_build"]["packages"]),
        findings=len(updated["worker_build"]["findings"]),
        sdk=record.get("sdk"),
    )
    return updated


def _keep_stored_pin(backend: _DockerCliBackend, exec_meta: Optional[Dict[str, Any]], stored_pin: str, *,
                     bundle_id: str, bundle_version: str, details: Dict[str, object]) -> Dict[str, Any]:
    """``exec_meta`` with the version's stored pin, which this engine holds or can pull; raises when it cannot."""
    if not backend.ensure_local(stored_pin):
        raise BundleImageBuildError(f"the version's pinned image {stored_pin} is not reachable",
                                    details={**details, "worker_image_ref": stored_pin})
    kept = dict(exec_meta or {})
    kept["worker_image_ref"] = stored_pin
    kept["worker_build"] = {**dict(kept.get("worker_build") or {}), "reused": True}
    logger.info("deployer_worker_image_kept", bundle_id=bundle_id, bundle_version=bundle_version,
                worker_image_ref=stored_pin)
    return kept


def _audit_npm(summary: Dict[str, Any], details: Dict[str, object]) -> Dict[str, Any]:
    """The OSV npm audit of a Node build's packages; a fixable HIGH or CRITICAL finding raises."""
    from motet.core.bundles.reaudit import fixable_high, osv_audit

    packages = [p for p in summary.get("packages") or [] if not str(p).startswith("@motet/sdk==")]
    try:
        findings = osv_audit(packages, ecosystem="npm") if packages else []
    except Exception as e:
        logger.error("deployer_node_audit_failed", error=str(e), error_type=type(e).__name__, **details)
        raise BundleImageBuildError(f"the npm audit could not run: {e}", details=details) from e
    blocking = fixable_high(findings)
    if blocking:
        raise BundleImageBuildError(f"the bundle's packages have {fixable_vulnerabilities(blocking)}",
                                    details={**details, "fixable": blocking})
    return {"at": time.time(), "source": "osv", "findings": findings, "fixable": blocking}


def _build_and_pin_node_image(
    *,
    bundle_id: str,
    bundle_version: str,
    bundle_files: Dict[str, bytes],
    exec_meta: Optional[Dict[str, Any]],
    runtime: str,
    backend: Optional[_DockerCliBackend],
    image_index: Optional[ImageIndex],
    stored_pin: str,
) -> Dict[str, Any]:
    """A Node runtime's worker image: bundle-base-node plus its lockfile and the release's SDK, audited, pinned.

    The content key covers the bundle, its ``package.json`` and lockfile,
    bundle-base-node's identity (its Node and packed SDK included) and the
    Node recipe. Raises :class:`BundleImageBuildError` on any failure.
    """
    from motet.core.bundles.bundle_catalog import NODE_DEPENDENCIES_SHA_KEY

    details: Dict[str, object] = {"bundle_id": bundle_id, "runtime": runtime,
                                  "worker_lockfile_path": str((exec_meta or {}).get("worker_lockfile_path") or "")}
    if not hosting_enabled():
        raise BundleImageBuildError(
            f"Bundle '{bundle_id}' is hosted (it has code) but {ENV_HOSTING_ENABLED} is off", details=details)
    if not _enabled():
        raise BundleImageBuildError(f"A hosted bundle needs deployer builds; {ENV_ENABLED} is off", details=details)
    try:
        package_json, lockfile = sdk_build.node_dependencies_of(bundle_files)
    except KeyError as e:
        raise BundleImageBuildError(f"a {runtime} bundle needs worker_lockfile_path and its package.json; "
                                    f"{e.args[0]!r} is missing", details=details) from e
    dependencies = sdk_build.node_dependencies_bytes(package_json, lockfile)
    dependencies_sha = hashlib.sha256(dependencies).hexdigest()
    catalog_sha = str((exec_meta or {}).get(NODE_DEPENDENCIES_SHA_KEY) or "")
    if catalog_sha and catalog_sha != dependencies_sha:
        raise BundleImageBuildError("dependencies_sha256 mismatch between catalog and bundle",
                                    details={**details, "catalog_sha256": catalog_sha})
    registry = _registry()
    if not registry:
        raise BundleImageBuildError(f"{ENV_REGISTRY} is not set", details=details)
    base_image = runtime_base_image(runtime)
    if not base_image:
        raise BundleImageBuildError(f"{sdk_build.runtime_base_env(runtime)} is not set and {ENV_BUNDLE_BASE_IMAGE} "
                                    "names no bundle-base to find bundle-base-node beside", details=details)
    if backend is None:
        backend = default_backend()
    if stored_pin:
        return _keep_stored_pin(backend, exec_meta, stored_pin, bundle_id=bundle_id, bundle_version=bundle_version,
                                details=details)
    if not backend.ensure_local(base_image):
        raise BundleImageBuildError(f"bundle-base-node {base_image!r} is not reachable",
                                    details={**details, "base_image": base_image})
    key = _node_content_key(backend, base_image, bundle_id, dependencies)
    updated = dict(exec_meta or {})
    updated["worker_content_key"] = key

    def _build() -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
        image_ref = _worker_image_ref(registry=registry, bundle_id=bundle_id, bundle_version=bundle_version)
        slug = _normalize_tag_segment(bundle_id)
        with tempfile.TemporaryDirectory(prefix=f"motet-node-build-{slug}-") as tmp:
            sdk_build.write_node_context(Path(tmp), package_json, lockfile)
            backend.build_dockerfile(context_dir=Path(tmp), dockerfile=sdk_build.NODE_DOCKERFILE,
                                     image_ref=image_ref,
                                     build_args={"BUNDLE_BASE_IMAGE": base_image, "BUNDLE_ID": bundle_id,
                                                 "BUNDLE_RUNTIME": runtime},
                                     target=WORKER_TARGET)
        raw = backend.read_image_file(image_ref, BUILD_SUMMARY_PATH)
        try:
            summary = json.loads(raw.decode("utf-8"))
        except ValueError as e:
            raise BundleImageBuildError(f"{BUILD_SUMMARY_PATH} in {image_ref} is not JSON", details=details) from e
        if summary.get("dependencies_sha256") != dependencies_sha:
            raise BundleImageBuildError("dependencies_sha256 mismatch between bundle and built image",
                                        details={**details, "build_sha256": summary.get("dependencies_sha256")})
        audit = _audit_npm(summary, details)
        pinned = backend.push_and_pin(image_ref)
        record = {**_build_record(summary, base_image=base_image), "registry": "npm", "runtime": runtime,
                  "findings": audit["findings"], "sdk": summary.get("sdk"), "node": summary.get("node")}
        return pinned, record, {"audit": audit}

    pinned, record, reused = reuse_or_build(
        backend=backend, image_index=image_index, key=key, ref_field="worker_image_ref", build_field="worker_build",
        event="deployer_worker_build", bundle_id=bundle_id, bundle_version=bundle_version, build=_build,
        log_fields={"runtime": runtime})
    updated["worker_image_ref"] = pinned
    updated["worker_build"] = {**record, "content_key": key, "reused": reused}
    if reused:
        return updated
    logger.info("deployer_worker_build_complete", bundle_id=bundle_id, bundle_version=bundle_version, content_key=key,
                worker_image_ref=pinned, runtime=runtime, packages=len(record["packages"]),
                findings=len(record["findings"]), sdk=record.get("sdk"))
    return updated
