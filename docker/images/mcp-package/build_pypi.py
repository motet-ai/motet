#!/usr/bin/env python3
"""
Motet - Build an MCP server's environment from a PyPI package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    The build step of the ``pypi`` target in this folder's Dockerfile. It
    turns ``package==version`` into a venv at the prefix (``/opt/mcp``)
    with no code of the package's running:

    1. ``uv pip compile`` resolves it for this interpreter, hash-pinned and
       wheels only (``--only-binary :all:``), so no package build runs.
    2. A venv without pip, and ``uv pip install --require-hashes --no-deps``
       of exactly that list into it, then ``uv pip check``.
    3. The package's console scripts (its ``console_scripts`` entry
       points), each in ``/opt/mcp/bin``: the executables the server's
       command may name.
    4. A CycloneDX SBOM of the installed packages and ``summary.json``.

Dependencies:
    - uv (copied into the stage from its pinned image)
    - pypi.org for the resolve and the wheels

Usage:
    python build_pypi.py --package mcp-server-time --version 2025.9.25 --work /work \\
        --prefix /opt/mcp --meta /opt/mcp.meta

Notes:
    - stdlib only: it runs on the base interpreter.
    - The platform audits ``summary.json``'s packages with OSV after the
      build (``motet.core.bundles.reaudit.osv_audit``); nothing is audited here.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

_NAME = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+!_-]*$")
_ENTRY = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)")


class BuildFailed(Exception):
    """The package cannot become a server's environment."""


def _run(argv: List[str]) -> str:
    proc = subprocess.run(argv, capture_output=True, text=True)
    if proc.returncode != 0:
        raise BuildFailed(f"{' '.join(argv[:3])} failed ({proc.returncode}):\n"
                          f"{proc.stderr[-6000:] or proc.stdout[-6000:]}")
    return proc.stdout


def resolved_entries(text: str) -> List[Dict[str, str]]:
    """``name``, ``version`` and ``sha256`` (its first hash) of each entry of a hash-pinned requirements file."""
    entries: List[Dict[str, str]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENTRY.match(stripped)
        if match:
            entries.append({"name": match.group(1), "version": match.group(2), "sha256": ""})
        elif stripped.startswith("--hash=sha256:") and entries and not entries[-1]["sha256"]:
            entries[-1]["sha256"] = stripped.split(":", 1)[1].rstrip(" \\")
    return entries


def console_scripts(python: Path, package: str) -> List[str]:
    """The package's ``console_scripts`` entry points, as installed."""
    code = ("import importlib.metadata as m, json, sys; "
            "print(json.dumps(sorted(e.name for e in m.distribution(sys.argv[1]).entry_points "
            "if e.group == 'console_scripts')))")
    return list(json.loads(_run([str(python), "-c", code, package])))


def sbom(entries: List[Dict[str, str]], package: str, version: str) -> Dict[str, object]:
    """A CycloneDX 1.5 SBOM of the installed packages."""
    def component(e: Dict[str, str]) -> Dict[str, object]:
        out: Dict[str, object] = {"type": "library", "name": e["name"], "version": e["version"],
                                  "purl": f"pkg:pypi/{e['name'].lower()}@{e['version']}"}
        if e["sha256"]:
            out["hashes"] = [{"alg": "SHA-256", "content": e["sha256"]}]
        return out

    return {"bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
            "metadata": {"component": {"type": "application", "name": package, "version": version}},
            "components": [component(e) for e in entries]}


def build(package: str, version: str, work: Path, prefix: Path, meta: Path) -> Dict[str, object]:
    if not _NAME.match(package) or not _VERSION.match(version):
        raise BuildFailed(f"{package}=={version} is not a package name and an exact version")
    work.mkdir(parents=True, exist_ok=True)
    (work / "requirements.in").write_text(f"{package}=={version}\n")
    _run(["uv", "pip", "compile", str(work / "requirements.in"), "--python", sys.executable, "--generate-hashes",
          "--only-binary", ":all:", "--no-header", "--no-annotate", "--quiet",
          "--output-file", str(work / "resolved.txt")])
    entries = resolved_entries((work / "resolved.txt").read_text())
    if not entries:
        raise BuildFailed(f"{package}=={version} resolved to nothing")
    _run([sys.executable, "-m", "venv", "--without-pip", str(prefix)])
    python = prefix / "bin" / "python"
    _run(["uv", "pip", "install", "--python", str(python), "--require-hashes", "--no-deps", "--only-binary",
          ":all:", "--no-cache", "-r", str(work / "resolved.txt")])
    _run(["uv", "pip", "check", "--python", str(python)])
    bins = [b for b in console_scripts(python, package) if (prefix / "bin" / b).is_file()]

    meta.mkdir(parents=True, exist_ok=True)
    for name in ("requirements.in", "resolved.txt"):
        (meta / name).write_text((work / name).read_text())
    sbom_bytes = json.dumps(sbom(entries, package, version), indent=2, sort_keys=True).encode()
    (meta / "sbom.cdx.json").write_bytes(sbom_bytes)
    summary = {
        "registry": "pypi", "package": package, "version": version,
        "packages": [f"{e['name']}=={e['version']}" for e in entries],
        "bins": bins,
        "sbom_sha256": hashlib.sha256(sbom_bytes).hexdigest(),
    }
    (meta / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True))
    print("MCP_PACKAGE_BUILD_SUMMARY " + json.dumps({k: summary[k] for k in ("packages", "bins")}), flush=True)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Build an MCP server's venv from a PyPI package")
    parser.add_argument("--package", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--prefix", type=Path, required=True)
    parser.add_argument("--meta", type=Path, required=True)
    args = parser.parse_args()
    try:
        build(args.package, args.version, args.work, args.prefix, args.meta)
    except BuildFailed as e:
        print(f"BUNDLE_BUILD_FAILED {e}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
