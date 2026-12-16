"""
Motet SDK - Describe a bundle inside its built image

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    Runs the bundle process in describe mode inside a bundle's built image:
    ``docker create`` of the image running ``motet_sdk.process.host
    describe`` (or the Node SDK's host) on the runtime's interpreter from
    the image's own packages (``describe_argv``), the bundle's files copied
    in, ``docker start -a`` for its stdout. The reply is the bundle's command and tool descriptors (with
    their schemas) and the protocol version its SDK speaks. With
    ``packages_from`` it runs on another base image (its runtime's base from a newer release)
    with the bundle image's own packages copied in, as a Firecracker seat
    runs the bundle process: the platform checks every installed bundle
    against a new base before its goldens are cut. The container
    has no network and no mounts; the image's own interpreter and packages
    run the import. The platform runs it at publish and hot deploy, and
    ``motet bundle check`` runs it on a laptop or in CI.
    A bundle without code has nothing to describe and no image.

    A ``runtime: node26`` bundle is described by its own TypeScript host
    (``/opt/bundle/node_modules/@motet/sdk/dist/host.js``, the SDK frozen
    into its image) on the platform's Node (``/opt/node/<major>``), with its
    packages always given as ``--packages``; the files it is given are the
    stripped ones publish stores.

Dependencies:
    - subprocess: the Docker CLI
    - motet_sdk.process.wire / interface: the protocol and interface versions

Usage:
    from motet_sdk.bundle_build.describe import describe_in_image
    described = describe_in_image(image_ref, bundle_id, bundle_files)

Notes:
    - ``MOTET_BUNDLE_DESCRIBE_TIMEOUT_SECONDS`` (default 180) bounds the run.
    - A bundle image without the SDK's process host fails with the
      container's stderr tail.
    - A describe that imported none of the bundle's command and tool modules
      is refused (``check_complete``): the tree was not where the process
      looked, and an empty descriptor list must never reach a catalog.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from motet_sdk.bundle_build import NODE_HOST_ENTRY, PACKAGES_PATH, runtime_of
from motet_sdk.bundle_runtimes import (
    LANGUAGE_NODE, PYTHON_HOST_MODULE, node_binary_path, python_argv, runtime_language,
)
from motet_sdk.process import wire
from motet_sdk.process.interface import interface

ENV_TIMEOUT = "MOTET_BUNDLE_DESCRIBE_TIMEOUT_SECONDS"
DEFAULT_TIMEOUT_S = 180
CONTAINER_BUNDLE_ROOT = "/bundle"


class DescribeError(RuntimeError):
    """The describe run failed; ``details`` carries the container's stderr tail."""

    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.details = dict(details or {})


_IMPORT_FAILED = re.compile(r"^BUNDLE_PROCESS import_failed\b.*\berror=(\".*\")\s*$")
_CAUSE_MAX = 400


def failure_cause(stderr: str) -> str:
    """What a failed describe run said went wrong, in one line: the host's ``import_failed`` error
    (``ModuleNotFoundError: No module named 'x'``), else the last line it wrote; "" when it wrote nothing."""
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    for line in reversed(lines):
        found = _IMPORT_FAILED.match(line)
        if found:
            try:
                return str(json.loads(found.group(1)))[:_CAUSE_MAX]
            except ValueError:
                break
    return lines[-1][:_CAUSE_MAX] if lines else ""


def _run(args: List[str], *, timeout: float) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise DescribeError(f"{' '.join(args[:3])} timed out after {timeout:.0f}s") from exc


def _write_files(root: Path, bundle_files: Dict[str, bytes]) -> None:
    for relative, content in bundle_files.items():
        rel = str(relative).lstrip("/")
        if not rel or ".." in Path(rel).parts:
            continue
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, (bytes, bytearray)) else str(content).encode("utf-8"))


def check_protocol(described: Dict[str, Any], bundle_id: str) -> None:
    """Refuse a describe whose SDK speaks a protocol or interface this SDK's runtime side does not serve."""
    protocol = described.get("protocol") if isinstance(described.get("protocol"), dict) else {}
    name = str(protocol.get("name") or "")
    version = int(protocol.get("version") or 0)
    iface = int(protocol.get("interface") or 0)
    served = interface().version
    if name != wire.PROTOCOL_NAME or version != wire.PROTOCOL_VERSION or iface != served:
        sdk = described.get("sdk") if isinstance(described.get("sdk"), dict) else {}
        raise DescribeError(
            f"bundle '{bundle_id}' speaks {name or '?'} v{version} (interface {iface}) through "
            f"{sdk.get('name') or 'its SDK'} {sdk.get('version') or ''}; this runtime serves "
            f"{wire.PROTOCOL_NAME} v{wire.PROTOCOL_VERSION} (interface {served})",
            details={"protocol": protocol, "sdk": sdk},
        )


def check_complete(described: Dict[str, Any], bundle_id: str, bundle_files: Dict[str, bytes]) -> None:
    """Refuse a describe that imported nothing of a bundle that ships command or tool modules.

    An empty answer means the tree was not where the process looked, not a
    bundle without code; storing it would publish a bundle no standard
    worker can reach.
    """
    from motet_sdk.bundle_build import code_files

    code = code_files(bundle_files)
    modules = list(described.get("modules") or [])
    if code and not modules:
        raise DescribeError(
            f"describe imported none of bundle '{bundle_id}''s {len(code)} command and tool modules "
            f"({', '.join(code[:4])}{', ...' if len(code) > 4 else ''}): the tree was not where the process looked",
            details={"code_files": code, "described_commands": len(described.get("commands") or []),
                     "described_tools": len(described.get("tools") or [])},
        )


def describe_in_image(image_ref: str, bundle_id: str, bundle_files: Dict[str, bytes], *,
                      timeout: Optional[float] = None, packages_from: Optional[str] = None) -> Dict[str, Any]:
    """Run describe inside ``image_ref`` on ``bundle_files``; the parsed reply, protocol checked.

    With ``packages_from`` (a bundle image) the bundle's own packages, that
    image's ``/opt/bundle``, are copied in first: the bundle process as a
    Firecracker seat runs it, its own packages and SDK on ``image_ref``'s
    interpreter.
    """
    timeout = float(os.environ.get(ENV_TIMEOUT) or DEFAULT_TIMEOUT_S) if timeout is None else timeout
    target = f"{CONTAINER_BUNDLE_ROOT}/{bundle_id}"
    argv = describe_argv(runtime_of(bundle_files), target, bundle_id)
    create = _run([
        "docker", "create", "--network", "none", "--label", "dev.motet.describe=1",
        "-e", f"MOTET_WORKER_BUNDLE_ID={bundle_id}", image_ref, *argv,
    ], timeout=60)
    if create.returncode != 0:
        raise DescribeError(f"docker create {image_ref!r} failed", details={"stderr_tail": (create.stderr or "")[-2000:]})
    container = (create.stdout or "").strip()
    try:
        with tempfile.TemporaryDirectory(prefix="motet-describe-") as tmp:
            # ``docker cp`` of a directory into a path the image lacks puts the
            # directory's contents there: copying the staging root (which holds
            # ``<bundle_id>/``) to ``/bundle`` lands the tree at ``/bundle/<id>``.
            root = Path(tmp) / bundle_id
            root.mkdir()
            _write_files(root, bundle_files)
            copied = _run(["docker", "cp", tmp, f"{container}:{CONTAINER_BUNDLE_ROOT}"], timeout=60)
            if copied.returncode != 0:
                raise DescribeError("copying the bundle into the describe container failed",
                                    details={"stderr_tail": (copied.stderr or "")[-2000:]})
        if packages_from:
            _copy_packages(packages_from, container)
        ran = _run(["docker", "start", "-a", container], timeout=timeout)
        if ran.returncode != 0:
            cause = failure_cause(ran.stderr or "")
            raise DescribeError(
                f"describe failed in {image_ref} (exit {ran.returncode})" + (f": {cause}" if cause else ""),
                details={"stderr_tail": (ran.stderr or "")[-3000:], "exit_code": ran.returncode, "cause": cause},
            )
        described = parse_reply(ran.stdout, ran.stderr)
    finally:
        _run(["docker", "rm", "-f", container], timeout=60)
    check_protocol(described, bundle_id)
    check_complete(described, bundle_id, bundle_files)
    return described


def describe_argv(runtime: str, bundle_dir: str, bundle_id: str) -> List[str]:
    """The describe command for a runtime: the host of the bundle's own SDK, from its packages (``PACKAGES_PATH``),
    on the runtime's interpreter. A Python runtime's is isolated to those packages (``python_argv``)."""
    serve = ["describe", "--bundle", bundle_dir, "--bundle-id", bundle_id]
    if runtime_language(runtime) == LANGUAGE_NODE:
        return [node_binary_path(runtime), "--disable-warning=ExperimentalWarning", "--disable-proto=throw",
                f"{PACKAGES_PATH}/{NODE_HOST_ENTRY}", *serve, "--packages", PACKAGES_PATH]
    return [*python_argv(runtime, PYTHON_HOST_MODULE), *serve]


def _copy_packages(source_image: str, container: str) -> None:
    """Copy ``source_image``'s packages (``PACKAGES_PATH``) to the same path in ``container``; raises when it cannot."""
    create = _run(["docker", "create", "--network", "none", "--label", "dev.motet.describe=1", source_image, "true"],
                  timeout=60)
    if create.returncode != 0:
        raise DescribeError(f"docker create {source_image!r} failed",
                            details={"stderr_tail": (create.stderr or "")[-2000:]})
    source = (create.stdout or "").strip()
    try:
        with tempfile.TemporaryDirectory(prefix="motet-describe-packages-") as tmp:
            staged = str(Path(tmp) / "packages")
            got = _run(["docker", "cp", f"{source}:{PACKAGES_PATH}", staged], timeout=120)
            if got.returncode != 0:
                raise DescribeError(f"reading the bundle's packages from {source_image} failed",
                                    details={"stderr_tail": (got.stderr or "")[-2000:]})
            put = _run(["docker", "cp", staged, f"{container}:{PACKAGES_PATH}"], timeout=120)
            if put.returncode != 0:
                raise DescribeError("copying the bundle's packages into the describe container failed",
                                    details={"stderr_tail": (put.stderr or "")[-2000:]})
    finally:
        _run(["docker", "rm", "-f", source], timeout=60)


def parse_reply(stdout: str, stderr: str = "") -> Dict[str, Any]:
    """The describe reply: the last JSON object the process printed."""
    from motet_sdk.bundle_build import last_json_line

    line = last_json_line(stdout)
    if not line:
        raise DescribeError("describe printed no JSON", details={"stdout_tail": (stdout or "")[-1000:],
                                                                 "stderr_tail": (stderr or "")[-2000:]})
    try:
        described = json.loads(line)
    except json.JSONDecodeError as exc:
        raise DescribeError(f"describe printed invalid JSON: {exc}") from exc
    if not isinstance(described, dict):
        raise DescribeError("describe printed something other than an object")
    return described


__all__ = ["DescribeError", "check_complete", "check_protocol", "describe_argv", "describe_in_image", "parse_reply"]
