"""
Motet - Docker seat runtime pack script

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Packs the seat runtime a Docker MCP server seat mounts into its
    server's image: the seat-runtime image's Python (``/usr/local``), every
    shared library its ELF files link against outside ``/usr/local``
    (glibc and the dynamic loader included), and Motet's code. The result
    runs on any Linux image whatever its libc, because it is started
    through its own loader (``ld-linux --library-path <runtime>/lib``).
    The platform pipes this file into the seat-runtime image's own ``python3``
    with the runtime volume mounted at ``/out``; it prints the volume's
    manifest as its last line.

Dependencies:
    - Python standard library only: it runs in the seat-runtime image, before
      Motet is importable there
    - ``ldd`` from the image's glibc, to find each ELF file's libraries

Usage:
    docker run --rm -i --network none --entrypoint python3 \\
        -v <volume>:/out <seat-runtime image> - /out < docker_seat_runtime_pack.py

Notes:
    - Layout under the volume: ``runtime/`` (``bin``, ``lib`` with glibc
      and the loader, Python's stdlib and site-packages), ``app/``
      (``motet``, ``config``, ``pyproject.toml``,
      ``motet-sdk/src`` and its ``pyproject.toml``) and ``manifest.json``.
    - ``manifest.json`` is written last, by rename, under an exclusive
      ``flock`` on ``.pack.lock``: a second packer of the same volume waits,
      then finds the manifest and prints it. A pack that died midway left
      no manifest, so the next one clears ``runtime/`` and ``app/`` and
      packs again.
    - ``libgcc_s.so.1`` is copied though no ELF file names it: glibc opens
      it at thread cancellation. NSS and the resolver are part of
      ``libc.so.6`` from glibc 2.34.
    - The seat runtime makes no outbound TLS call, so the server image's
      CA store (or its absence) does not matter to it.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

MANIFEST = "manifest.json"
LOCK = ".pack.lock"
FORMAT = 1
# Libraries glibc opens at run time that no ELF file names in its NEEDED list.
DLOPENED = ("libgcc_s.so.1",)
# What of the image's /app the seat runtime imports.
APP_MEMBERS = ("motet", "config", "pyproject.toml", "motet-sdk/src", "motet-sdk/pyproject.toml")
_IGNORED = shutil.ignore_patterns("__pycache__", "*.pyc")
# ``libssl.so.3 => /usr/lib/aarch64-linux-gnu/libssl.so.3 (0x…)``
_LDD_LIB = re.compile(r"^\s*(\S+)\s+=>\s+(/\S+)\s+\(0x[0-9a-fA-F]+\)\s*$")
# ``/lib/ld-linux-aarch64.so.1 (0x…)``: the loader, named by its own path.
_LDD_LOADER = re.compile(r"^\s*(/\S*ld-linux[^\s/]*\.so\.\d+)\s+\(0x[0-9a-fA-F]+\)\s*$")

Ldd = Callable[[str], str]


def parse_ldd(text: str) -> Tuple[Dict[str, str], Optional[str]]:
    """``ldd`` output as {soname: path} and the loader's path; vdso and unresolved names are left out."""
    libs: Dict[str, str] = {}
    loader: Optional[str] = None
    for line in text.splitlines():
        match = _LDD_LIB.match(line)
        if match:
            libs[match.group(1)] = match.group(2)
            continue
        match = _LDD_LOADER.match(line)
        if match:
            loader = match.group(1)
    return libs, loader


def is_elf(path: Path) -> bool:
    """True for a regular file that starts with the ELF magic."""
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as handle:
            return handle.read(4) == b"\x7fELF"
    except OSError:
        return False


def elf_files(root: Path) -> Iterable[Path]:
    """Every ELF file under ``root``, in a stable order."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if is_elf(path):
                yield path


def run_ldd(path: str) -> str:
    """``ldd`` of one file; its output is empty for a static file or one ldd refuses."""
    result = subprocess.run(["ldd", path], capture_output=True, text=True, check=False)
    return result.stdout if result.returncode == 0 else ""


def library_closure(usr_local: Path, image_path: Callable[[str], Path], ldd: Ldd) -> Tuple[Dict[str, Path], str]:
    """The libraries outside ``/usr/local`` the runtime's ELF files load, by soname, and the loader's soname.

    ``ldd`` already resolves the whole tree of each file, so one pass over
    the files is the closure. A library under ``/usr/local`` is in the
    runtime already.
    """
    libs: Dict[str, Path] = {}
    loader = ""
    for elf in elf_files(usr_local):
        found, found_loader = parse_ldd(ldd(str(elf)))
        for soname, path in found.items():
            if not path.startswith("/usr/local/"):
                libs.setdefault(soname, image_path(path))
        if found_loader and not loader:
            loader = found_loader
            libs.setdefault(Path(found_loader).name, image_path(found_loader))
    if not loader:
        raise RuntimeError(f"no ELF file under {usr_local} names a dynamic loader")
    return libs, Path(loader).name


def _find_library(soname: str, image_root: Path, near: Iterable[Path]) -> Optional[Path]:
    """Where the image keeps ``soname``: beside the libraries already found, else under its lib dirs."""
    for directory in near:
        candidate = directory / soname
        if candidate.exists():
            return candidate
    for lib_dir in ("lib", "usr/lib"):
        base = image_root / lib_dir
        for candidate in sorted(base.glob(f"*/{soname}")) + [base / soname]:
            if candidate.exists():
                return candidate
    return None


def python_name(usr_local: Path) -> str:
    """The runtime's interpreter, by its versioned name (``python3.14``), relative to ``/usr/local``."""
    link = usr_local / "bin" / "python3"
    target = Path(os.path.realpath(link))
    try:
        return str(target.relative_to(Path(os.path.realpath(usr_local))))
    except ValueError as exc:
        raise RuntimeError(f"{link} resolves outside {usr_local}: {target}") from exc


def _copy_member(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dest, symlinks=True, ignore=_IGNORED)
    else:
        shutil.copy2(src, dest)


def pack(out: Path, *, image_root: Path = Path("/"), ldd: Ldd = run_ldd, image_id: str = "") -> Dict[str, object]:
    """Pack the runtime and the app into ``out`` and return the manifest written last."""
    usr_local = image_root / "usr" / "local"
    app = image_root / "app"

    def image_path(path: str) -> Path:
        return image_root / path.lstrip("/")

    for leftover in ("runtime", "app"):
        shutil.rmtree(out / leftover, ignore_errors=True)
    runtime = out / "runtime"
    shutil.copytree(usr_local, runtime, symlinks=True, ignore=_IGNORED)
    libs, loader = library_closure(usr_local, image_path, ldd)
    for soname in DLOPENED:
        if soname not in libs:
            found = _find_library(soname, image_root, {path.parent for path in libs.values()})
            if found is None:
                raise RuntimeError(f"the image has no {soname}, which glibc opens at run time")
            libs[soname] = found
    lib_out = runtime / "lib"
    lib_out.mkdir(parents=True, exist_ok=True)
    for soname, path in sorted(libs.items()):
        # By soname, the file itself: the volume needs no symlink chain into the image.
        shutil.copy2(path, lib_out / soname, follow_symlinks=True)
    missing: List[str] = []
    for member in APP_MEMBERS:
        src = app / member
        if src.exists():
            _copy_member(src, out / "app" / member)
        else:
            missing.append(member)
    if "motet" in missing or "motet-sdk/src" in missing:
        raise RuntimeError(f"the image's /app has no {', '.join(missing)}")
    manifest: Dict[str, object] = {
        "format": FORMAT,
        "image_id": image_id,
        "loader": f"runtime/lib/{loader}",
        "library_path": "runtime/lib",
        "python": f"runtime/{python_name(usr_local)}",
        "app": "app",
        "pythonpath": ["app", "app/motet-sdk/src"],
        "libraries": sorted(libs),
    }
    tmp = out / f".{MANIFEST}.tmp"
    tmp.write_text(json.dumps(manifest, sort_keys=True))
    os.replace(tmp, out / MANIFEST)
    return manifest


def main(argv: List[str]) -> int:
    """Pack ``argv[0]`` (the mounted volume) once, under its lock, and print its manifest."""
    if not argv:
        print("usage: python3 - <out dir> [image id]", file=sys.stderr)
        return 2
    out = Path(argv[0])
    image_id = argv[1] if len(argv) > 1 else ""
    out.mkdir(parents=True, exist_ok=True)
    with (out / LOCK).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        manifest_path = out / MANIFEST
        if manifest_path.is_file():
            print(manifest_path.read_text())
            return 0
        print(json.dumps(pack(out, image_id=image_id), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
