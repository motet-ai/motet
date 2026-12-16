"""
Motet SDK - Strip a TypeScript bundle's types inside bundle-base-node

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    A ``runtime: node26`` bundle's ``.ts`` / ``.mts`` files run on its seat
    as ``.js`` / ``.mjs``: publish (and ``motet bundle check``) strips
    their types with the release's TypeScript SDK (``@motet/sdk/strip``,
    Node's own ``module.stripTypeScriptTypes``) inside bundle-base-node,
    with no network and no mounts, and stores the package with the
    JavaScript in place of the sources. A relative import of a ``.ts`` file
    becomes the ``.js`` one, and each file keeps its lines and columns, so
    a stack trace needs no source map.

    What strips: every ``.ts`` / ``.mts`` outside ``tests/``,
    ``node_modules/`` and dot folders, except ``.d.ts``. ``tests/`` stays
    as the author wrote it (tests run on the author's Node, never on a
    seat). Syntax Node cannot erase (``enum``, ``namespace``, parameter
    properties, decorators) fails with Node's message and the file.

Dependencies:
    - subprocess: the Docker CLI
    - motet_sdk.bundle_build: NODE_SDK_PATH, where bundle-base-node keeps the packed SDK

Usage:
    from motet_sdk.bundle_build.strip import sources, strip_in_image
    if sources(files):
        files = strip_in_image(node_base_image, files)

Notes:
    - ``MOTET_BUNDLE_STRIP_TIMEOUT_SECONDS`` (default 120) bounds the run.
    - A bundle that ships both ``x.ts`` and ``x.js`` is refused: the strip
      would overwrite the author's file.
    - Stripping the same sources on the same Node gives the same bytes, so
      a package published again keeps its digest.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import Dict, List

from motet_sdk.bundle_build import NODE_SDK_PATH

ENV_TIMEOUT = "MOTET_BUNDLE_STRIP_TIMEOUT_SECONDS"
DEFAULT_TIMEOUT_S = 120
SUFFIXES = {".ts": ".js", ".mts": ".mjs"}
KEPT_FOLDERS = ("tests", "node_modules")
CONTAINER_ROOT = "/work"


class StripError(RuntimeError):
    """A file did not strip, or the strip could not run; ``details`` carries the container's stderr tail."""

    def __init__(self, message: str, details: Dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.details = dict(details or {})


def _stripped_name(rel: str) -> str:
    path = PurePosixPath(rel)
    return str(path.with_suffix(SUFFIXES[path.suffix]))


def sources(files: Dict[str, bytes]) -> List[str]:
    """The bundle's TypeScript sources that strip (sorted relative paths)."""
    out: List[str] = []
    for rel in files:
        path = PurePosixPath(rel)
        if path.suffix not in SUFFIXES or rel.endswith(".d.ts"):
            continue
        if path.parts[0] in KEPT_FOLDERS or any(p.startswith(".") or p == "node_modules" for p in path.parts[:-1]):
            continue
        out.append(rel)
    return sorted(out)


def _run(args: List[str], *, timeout: float) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise StripError(f"{' '.join(args[:3])} timed out after {timeout:.0f}s") from exc
    except FileNotFoundError as exc:
        raise StripError("the docker CLI is not on PATH") from exc


def strip_in_image(image_ref: str, files: Dict[str, bytes], *, timeout: float | None = None) -> Dict[str, bytes]:
    """``files`` with each TypeScript source (``sources``) replaced by its stripped JavaScript.

    Runs ``node <NODE_SDK_PATH>/dist/strip.js`` in a container of
    ``image_ref`` (bundle-base-node). Files that do not strip are unchanged;
    a bundle with no sources is returned as it is, with no container run.
    """
    todo = sources(files)
    if not todo:
        return dict(files)
    clashes = [rel for rel in todo if _stripped_name(rel) in files]
    if clashes:
        raise StripError(f"the bundle ships both {clashes[0]} and {_stripped_name(clashes[0])}; "
                         "keep one: publish strips the .ts into the .js", details={"files": clashes})
    timeout = float(os.environ.get(ENV_TIMEOUT) or DEFAULT_TIMEOUT_S) if timeout is None else timeout
    create = _run(["docker", "create", "--network", "none", "--label", "dev.motet.strip=1", image_ref,
                   "node", f"{NODE_SDK_PATH}/dist/strip.js", f"{CONTAINER_ROOT}/bundle"], timeout=60)
    if create.returncode != 0:
        raise StripError(f"docker create {image_ref!r} failed", details={"stderr_tail": (create.stderr or "")[-2000:]})
    container = (create.stdout or "").strip()
    try:
        with tempfile.TemporaryDirectory(prefix="motet-strip-") as tmp:
            staged = Path(tmp) / "in"
            for rel in todo:
                target = staged / "bundle" / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                raw = files[rel]
                target.write_bytes(raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8"))
            # A directory copied to a path the container lacks lands as that path: /work/bundle/<rel>.
            copied = _run(["docker", "cp", str(staged), f"{container}:{CONTAINER_ROOT}"], timeout=60)
            if copied.returncode != 0:
                raise StripError("copying the sources into the strip container failed",
                                 details={"stderr_tail": (copied.stderr or "")[-2000:]})
            ran = _run(["docker", "start", "-a", container], timeout=timeout)
            if ran.returncode != 0:
                reason = (ran.stderr or "").strip().splitlines()
                raise StripError(f"stripping the bundle's types failed: {reason[-1] if reason else f'exit {ran.returncode}'}",
                                 details={"stderr_tail": (ran.stderr or "")[-3000:], "exit_code": ran.returncode})
            out = Path(tmp) / "out"
            got = _run(["docker", "cp", f"{container}:{CONTAINER_ROOT}/bundle", str(out)], timeout=60)
            if got.returncode != 0:
                raise StripError("reading the stripped files back failed", details={"stderr_tail": (got.stderr or "")[-2000:]})
            result = {rel: content for rel, content in files.items() if rel not in set(todo)}
            for rel in todo:
                js = _stripped_name(rel)
                written = out / js
                if not written.is_file():
                    raise StripError(f"the strip wrote no {js}", details={"source": rel})
                result[js] = written.read_bytes()
            return result
    finally:
        _run(["docker", "rm", "-f", container], timeout=60)


__all__ = ["StripError", "sources", "strip_in_image"]
