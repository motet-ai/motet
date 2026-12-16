"""
Motet SDK - The identity of a bundle image's base

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    What a bundle's resolution and import depend on in its base image: the
    interpreter (version, implementation, machine) and every installed
    distribution with its version. A Python runtime's interpreter-only
    base has no distributions, so its identity is its interpreter. A
    bundle-base-node's interpreter is its Python root, and its identity also
    names the distributions at ``/opt/motet/sdk-python`` (the Python SDK and
    its dependencies, which its container's init runs from), the SDK's
    version and a hash of its files (a development SDK changes without a
    version bump), its platform Node (``/opt/node/<major>``, its version) and the packed
    TypeScript SDK's files (``/opt/motet/sdk-typescript``), which a Node
    bundle's image installs. Run inside the base, so it reads the base and
    not the caller, from this file's source on stdin:

        docker run --rm -i --network none --entrypoint python3 <base> -I - < identity.py

    It prints one JSON object; ``identity`` is the hash the content key uses.

Dependencies:
    - importlib.metadata, importlib.util, platform, sys: stdlib only, so it
      runs on a base that has no SDK

Usage:
    from motet_sdk import bundle_build
    bundle_build.read_base_identity(base_image)["identity"]
"""

from __future__ import annotations

import hashlib
import importlib.metadata as metadata
import importlib.util
import json
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

NODE_ROOT = Path("/opt/node")
TYPESCRIPT_SDK = Path("/opt/motet/sdk-typescript")
# A Node base's Python SDK and its dependencies (bundle_runtimes.NODE_BASE_PYTHON_PACKAGES;
# this file runs alone, so it imports nothing of the SDK).
PYTHON_SDK_PACKAGES = Path("/opt/motet/sdk-python")


def _files_sha256(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
            continue
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _sdk() -> Dict[str, str]:
    """The Python SDK this base carries (version, files hash); {} for a base without one. Nothing is imported."""
    spec = importlib.util.find_spec("motet_sdk")
    if spec is None or not spec.origin:
        return {}
    try:
        version = metadata.version("motet-sdk")
    except metadata.PackageNotFoundError:
        version = ""
    return {"version": version, "files_sha256": _files_sha256(Path(spec.origin).resolve().parent)}


def _node_versions() -> Dict[str, str]:
    """``{major: version}`` for each platform Node under ``/opt/node``."""
    found: Dict[str, str] = {}
    for binary in sorted(NODE_ROOT.glob("*/bin/node")) if NODE_ROOT.is_dir() else []:
        ran = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=30, check=False)
        found[binary.parent.parent.name] = (ran.stdout or "").strip() or f"exit {ran.returncode}"
    return found


def base_identity() -> Dict[str, Any]:
    """This interpreter's identity as a bundle image base."""
    if PYTHON_SDK_PACKAGES.is_dir() and str(PYTHON_SDK_PACKAGES) not in sys.path:
        sys.path.insert(0, str(PYTHON_SDK_PACKAGES))
    packages = sorted({
        f"{(dist.metadata['Name'] or '').strip().lower().replace('_', '-')}=={dist.version}"
        for dist in metadata.distributions()
        if dist.metadata["Name"]
    })
    described: Dict[str, Any] = {
        "python": sys.version.split()[0],
        "implementation": sys.implementation.name,
        "machine": platform.machine(),
        "packages": packages,
    }
    sdk = _sdk()
    if sdk:
        described["sdk"] = sdk
    nodes = _node_versions()
    if nodes:
        described["node"] = nodes
    if TYPESCRIPT_SDK.is_dir():
        version = json.loads((TYPESCRIPT_SDK / "package.json").read_text(encoding="utf-8")).get("version")
        described["sdk_typescript"] = {"version": version, "files_sha256": _files_sha256(TYPESCRIPT_SDK)}
    described["identity"] = hashlib.sha256(json.dumps(described, sort_keys=True).encode()).hexdigest()
    return described


def main() -> int:
    print(json.dumps(base_identity(), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
