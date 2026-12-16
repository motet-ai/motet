#!/usr/bin/env python3
"""
Motet SDK - Skill Scripts' Inline Dependencies Build (PEP 723)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    The step a skills bundle's exec image build runs for its scripts'
    ``# /// script`` blocks, so ``uv run scripts/x.py`` in a workspace
    installs from the image and fetches nothing. Two modes:

    ``--build`` (the ``resolve`` stage of
    docker/images/bundle-exec-from-requirements/Dockerfile, on the bundle's
    image stack, with the network). For each script in ``inline.json`` (its
    path, its block and its lockfile, no line of its code):

    0. A script ``inline.json`` names a Python for (``"python": "3.13"``,
       when its ``requires-python`` excludes the stack's) gets it installed
       once with ``uv python install`` into the Python directory
       (``/opt/bundle.python``); uv checks the download. Every later step
       for that script runs on it.
    1. Resolve the block the way ``uv run`` does, with uv's script mode:
       ``uv lock --script`` on a copy holding only the block (``--locked``
       when the author shipped a lockfile, so a stale one fails), for the
       stack's interpreter, wheels only (``UV_NO_BUILD``); then
       ``uv export --script --frozen`` to a hash-pinned list.
    2. Download those wheels by hash (``pip download --require-hashes
       --only-binary :all: --no-deps``) into the wheel directory
       (``/opt/bundle.wheels``), shared by every script.
    3. Install the script's set from that directory alone into a throwaway
       environment, ``pip check`` it, audit it with pip-audit (a fixable
       HIGH or CRITICAL finding in one of the script's packages fails the
       build, as for ``requirements_path``; the environment's own pip and
       setuptools are not the script's)
       and record what it installed; then delete the environment.
    4. Write ``inline/summary.json`` and a CycloneDX SBOM per script into the
       meta directory, with ``index_sha256`` (the hash of ``inline.json``),
       which the deployer checks against the index it wrote.

    ``--check`` (the ``exec-inline`` stage, on the finished image, offline).
    For each script, ask the stack's own ``uv`` what ``uv run`` would install
    (``uv sync --script <block copy> --dry-run``, offline, from the wheel
    directory only) and fail unless it is exactly the set step 3 audited.
    Without it, the shared directory could let a script resolve to a
    combination audited for none.

Dependencies:
    - build_bundle_env.py beside this file: ``_run``, ``_norm``, ``audit``, ``BuildFailed``
    - uv and pip-audit, cyclonedx-py from the tools venv (``bundle-build.txt``)
    - uv on the image stack's PATH for ``--check`` (the ``code`` and ``python-office`` stacks)

Usage:
    python build_inline_env.py --build --tools /opt/bundle-tools/bin --work /work \\
        --wheels /opt/bundle.wheels --pythons /opt/bundle.python --meta /opt/bundle.meta
    python build_inline_env.py --check --meta /opt/bundle.meta --wheels /opt/bundle.wheels

Notes:
    - stdlib only, copied into the build context; it imports
      ``build_bundle_env`` from its own directory.
    - ``inline.json`` with no scripts makes ``--build`` a no-op that records
      an empty ``inline/summary.json``; the image stage that checks and sets
      uv offline (``exec-inline``) is built only for a bundle with scripts.
    - A script's packages are not constrained to the stack's: ``uv run``
      builds an isolated environment that never sees them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_bundle_env import BuildFailed, _norm, _run, audit  # noqa: E402

INDEX_NAME = "inline.json"
SUMMARY_DIR = "inline"
_SYNC_LINE = re.compile(r"^\s*\+\s*([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s]+)\s*$")
# Installed in every environment and never one of a script's packages.
_ENV_PACKAGES = frozenset({"pip", "setuptools", "wheel"})


def _write_copy(directory: Path, index: int, script: Dict[str, Any]) -> Path:
    """A copy of the script holding only its block, with its lockfile beside it when it has one."""
    copy = directory / f"script{index}.py"
    copy.write_text(str(script["block"]).rstrip("\n") + "\n", encoding="utf-8")
    if script.get("lock"):
        (directory / f"script{index}.py.lock").write_text(str(script["lock"]), encoding="utf-8")
    return copy


def _uv_env(cache: Path, **extra: str) -> Dict[str, str]:
    env = {**os.environ, "UV_CACHE_DIR": str(cache), "UV_NO_BUILD": "1", "UV_NO_CONFIG": "1",
           "UV_PYTHON": sys.executable, "UV_PYTHON_DOWNLOADS": "never", "UV_PYTHON_PREFERENCE": "only-system"}
    env.update(extra)
    return env


def _install_python(uv: str, minor: str, pythons: Path, cache: Path) -> Path:
    """Install ``minor`` (a uv-managed CPython) into ``pythons`` once; its interpreter's path."""
    env = _uv_env(cache, UV_PYTHON_INSTALL_DIR=str(pythons), UV_PYTHON_DOWNLOADS="automatic",
                  UV_PYTHON_PREFERENCE="only-managed")
    env.pop("UV_PYTHON", None)
    _run([uv, "python", "install", minor], env=env)
    found = _run([uv, "python", "find", minor], env=env).stdout.strip()
    if not found:
        raise BuildFailed(f"uv installed Python {minor} but cannot find it")
    return Path(found)


def _version(python: Path) -> str:
    return _run([str(python), "-c", "import platform; print(platform.python_version())"]).stdout.strip()


def _installed(python: Path) -> Dict[str, str]:
    out = _run([str(python), "-m", "pip", "list", "--format=json", "--disable-pip-version-check"]).stdout
    return {_norm(d["name"]): d["version"] for d in json.loads(out) if _norm(d["name"]) not in _ENV_PACKAGES}


def script_findings(result: Dict[str, Any], installed: Dict[str, str]) -> Dict[str, Any]:
    """The audit's findings for the script's own packages: the throwaway environment's pip and setuptools are not one."""
    def mine(item: Dict[str, Any]) -> bool:
        return _norm(str(item.get("package") or "")) in installed

    return {"findings": [f for f in result["findings"] if mine(f)],
            "blocking": [b for b in result["blocking"] if mine(b)]}


def _sbom(tools: Path, requirements: Path, out: Path) -> str:
    _run([str(tools / "cyclonedx-py"), "requirements", "--output-format", "JSON", "--output-file", str(out),
          str(requirements)])
    return hashlib.sha256(out.read_bytes()).hexdigest()


def build(tools: Path, work: Path, wheels: Path, meta: Path, pythons: Path = Path("/opt/bundle.python")) -> Dict[str, Any]:
    raw = (work / INDEX_NAME).read_bytes()
    scripts = list(json.loads(raw).get("scripts") or [])
    record: Dict[str, Any] = {"index_sha256": hashlib.sha256(raw).hexdigest(), "scripts": []}
    out_dir = meta / SUMMARY_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    blocking: List[Dict[str, Any]] = []
    if scripts:
        wheels.mkdir(parents=True, exist_ok=True)
        copies = work / "inline-scripts"
        copies.mkdir(exist_ok=True)
        cache = work / "uv-cache"
        uv = str(tools / "uv")
        interpreters: Dict[str, Path] = {}
        for i, script in enumerate(scripts):
            path = str(script["path"])
            copy = _write_copy(copies, i, script)
            minor = str(script.get("python") or "")
            if minor and minor not in interpreters:
                interpreters[minor] = _install_python(uv, minor, pythons, cache)
            python = interpreters[minor] if minor else Path(sys.executable)
            env = _uv_env(cache, UV_PYTHON=str(python), UV_PYTHON_INSTALL_DIR=str(pythons))
            try:
                _run([uv, "lock", "--script", str(copy), *(["--locked"] if script.get("lock") else [])], env=env)
                pinned = _run([uv, "export", "--script", str(copy), "--frozen", "--format", "requirements-txt",
                               "--no-header", "--no-annotate"], env=env).stdout
            except BuildFailed as e:
                raise BuildFailed(f"{path}: its '# /// script' block does not resolve for this stack:\n{e}") from e
            pins = work / f"inline-{i}.txt"
            pins.write_text(pinned)
            if pinned.strip():
                _run([str(python), "-m", "pip", "download", "--disable-pip-version-check", "--no-cache-dir",
                      "--require-hashes", "--only-binary", ":all:", "--no-deps", "--dest", str(wheels), "-r", str(pins)])
            venv = Path(tempfile.mkdtemp(prefix=f"inline-{i}-", dir=work))
            try:
                _run([str(python), "-m", "venv", str(venv)])
                vpy = venv / "bin" / "python"
                if pinned.strip():
                    _run([str(vpy), "-m", "pip", "install", "--disable-pip-version-check", "--no-cache-dir",
                          "--no-index", "--find-links", str(wheels), "--require-hashes", "--no-deps",
                          "--only-binary", ":all:", "-r", str(pins)])
                    _run([str(vpy), "-m", "pip", "check", "--disable-pip-version-check"])
                installed = _installed(vpy)
                site = next(venv.glob("lib/python*/site-packages"))
                result = script_findings(audit(tools, site, work), installed) if installed else {"findings": [], "blocking": []}
            finally:
                shutil.rmtree(venv, ignore_errors=True)
            shutil.copy2(pins, out_dir / f"script{i}.txt")
            sbom_sha = _sbom(tools, pins, out_dir / f"script{i}.cdx.json")
            blocking.extend({**b, "script": path} for b in result["blocking"])
            record["scripts"].append({
                "path": path, "lockfile": bool(script.get("lock")), "python": _version(python), "installed": installed,
                "findings": result["findings"], "blocking": result["blocking"], "sbom_sha256": sbom_sha,
            })
    (out_dir / "summary.json").write_text(json.dumps(record, indent=2, sort_keys=True))
    print("BUNDLE_INLINE_SUMMARY " + json.dumps({"scripts": [s["path"] for s in record["scripts"]],
                                                 "blocking": blocking}), flush=True)
    if blocking:
        raise BuildFailed("pip-audit: fixable HIGH/CRITICAL vulnerabilities in skill scripts' packages: " + ", ".join(
            f"{b['script']}: {b['package']}=={b['version']} {b['id']} (fixed in {', '.join(b['fix_versions'])})"
            for b in blocking))
    return record


def check(meta: Path, wheels: Path, index: Path) -> None:
    """Fail unless ``uv run``'s own offline resolution of each script is exactly the audited set."""
    record = json.loads((meta / SUMMARY_DIR / "summary.json").read_text())
    scripts = list(json.loads(index.read_text()).get("scripts") or [])
    by_path = {s["path"]: s for s in record.get("scripts") or []}
    work = Path(tempfile.mkdtemp(prefix="motet-inline-check-"))
    try:
        for i, script in enumerate(scripts):
            copy = _write_copy(work, i, script)
            env = {**os.environ, "UV_OFFLINE": "1", "UV_NO_INDEX": "1", "UV_FIND_LINKS": str(wheels),
                   "UV_CACHE_DIR": str(work / "uv-cache"), "UV_NO_CONFIG": "1"}
            proc = _run(["uv", "sync", "--script", str(copy), "--dry-run"], env=env)
            would = {}
            for line in (proc.stdout + "\n" + proc.stderr).splitlines():
                m = _SYNC_LINE.match(line)
                if m:
                    would[_norm(m.group(1))] = m.group(2)
            audited = {k: v for k, v in (by_path.get(script["path"], {}).get("installed") or {}).items()}
            if would != audited:
                raise BuildFailed(f"{script['path']}: uv run would install {sorted(would.items())} from the image, "
                                  f"not the audited {sorted(audited.items())}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"BUNDLE_INLINE_CHECKED {len(scripts)}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build or check skill scripts' inline (PEP 723) dependencies")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--build", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--tools", type=Path)
    parser.add_argument("--work", type=Path)
    parser.add_argument("--wheels", type=Path, required=True)
    parser.add_argument("--pythons", type=Path, default=Path("/opt/bundle.python"),
                        help="where --build installs a Python a script names")
    parser.add_argument("--meta", type=Path, required=True)
    parser.add_argument("--index", type=Path, help="inline.json for --check (default: <meta>/inline/inline.json)")
    args = parser.parse_args()
    try:
        if args.build:
            if args.tools is None or args.work is None:
                parser.error("--build needs --tools and --work")
            build(args.tools, args.work, args.wheels, args.meta, args.pythons)
            shutil.copy2(args.work / INDEX_NAME, args.meta / SUMMARY_DIR / INDEX_NAME)
        else:
            check(args.meta, args.wheels, args.index or args.meta / SUMMARY_DIR / INDEX_NAME)
    except BuildFailed as e:
        print(f"BUNDLE_BUILD_FAILED {e}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
