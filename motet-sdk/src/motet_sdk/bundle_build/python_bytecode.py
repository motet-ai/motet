"""
Motet SDK - Image Python bytecode: compile and check

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    Bakes bytecode into an image so no process compiles Python source at
    start. The official Python image ships its standard library without
    ``.pyc`` files and the images run with ``PYTHONDONTWRITEBYTECODE=1``
    (a bundle's packages are read-only where its process runs), so without
    this every process start (and every module first imported after a seat
    is restored from its snapshot) compiles the standard library, the
    packages and Motet's own source again.

    One file serves every recipe: Motet's runtime images copy it from the
    SDK's source tree, and the bundle recipes beside it (``bundle.Dockerfile``
    and the exec image's) carry it in their build context, so a bundle's
    ``/opt/bundle`` is compiled by the bundle's own interpreter.

    ``compile`` writes an unchecked-hash ``.pyc`` (PEP 552) beside every
    ``.py`` under the interpreter's standard library and site-packages, plus
    any trees named on the command line, whose cache file is missing, from
    another interpreter, timestamp-based (pip writes those) or made from
    other source bytes. Everything else is left untouched, so a child stage
    that installs packages writes only the bytecode for what it added.
    Unchecked-hash bytecode never looks at the source's timestamp, so it
    stays valid when a tree is copied (a Firecracker root filesystem bake).

    ``check`` fails the build when bytecode is missing or stale: every
    ``.py`` under the same trees must have an unchecked-hash ``.pyc`` whose
    source hash matches the file's bytes (a later ``sed`` or ``COPY`` over a
    compiled file fails here), and importing the image's entry modules must
    not compile a single module from source.

Dependencies:
    - Python standard library only (importlib, py_compile, sysconfig); it is
      run as a file and never imported from the SDK package

Usage:
    # In the stage that installs packages, in the same RUN as the install:
    python /usr/local/share/motet/python_bytecode.py compile
    # In a runtime stage, after the source is copied and the SDK installed:
    python /usr/local/share/motet/python_bytecode.py compile /app/motet
    python /usr/local/share/motet/python_bytecode.py check --tree /app/motet \\
        motet.core.workers.taskiq_app
    # A bundle's packages, on the bundle's interpreter (bundle.Dockerfile):
    python3 /work/python_bytecode.py compile --only-trees /opt/bundle
    python3 python_bytecode.py check --tree /opt/bundle --sys-path /opt/bundle motet_sdk.process.host

Notes:
    - Run it with the image's own interpreter and no ``-O``: bytecode is
      written for that interpreter's cache tag at optimization level 0.
    - Files that do not compile (Python 2 sources or templates some packages
      ship) cannot be imported either; both modes skip them and print a count.
    - ``--only-trees`` leaves the interpreter's own trees out of either mode
      (the unit tests run it on a temporary tree, not on a developer's venv).
    - ``check`` puts the working directory first on ``sys.path``, as
      ``python -m`` does; ``--sys-path`` adds more entries before it.
    - Unchecked-hash bytecode is never revalidated against its source, so
      nothing may edit a compiled ``.py`` in a later layer without compiling
      again; ``check`` at the end of each runtime stage enforces that.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import py_compile
import sys
import sysconfig
import time
from concurrent.futures import ProcessPoolExecutor
from typing import Iterable, Iterator, List, Optional, Sequence, Tuple

# PEP 552 flags word: bit 0 hash-based, bit 1 check_source.
_UNCHECKED_HASH_FLAGS = 0b01
_MAGIC = importlib.util.MAGIC_NUMBER
_CHUNK = 256


def interpreter_roots() -> List[str]:
    """The interpreter's standard library and site-packages directories."""
    paths = sysconfig.get_paths()
    return [paths[key] for key in ("stdlib", "platstdlib", "purelib", "platlib") if key in paths]


def _unique_roots(roots: Iterable[str]) -> List[str]:
    """Existing roots, resolved, with any root inside another dropped."""
    resolved = sorted({os.path.realpath(r) for r in roots if os.path.isdir(r)})
    kept: List[str] = []
    for root in resolved:
        if not any(root == k or root.startswith(k + os.sep) for k in kept):
            kept.append(root)
    return kept


def python_sources(roots: Iterable[str]) -> Iterator[str]:
    """Every ``.py`` file under ``roots``; ``__pycache__`` and symlinked directories are not walked."""
    for root in _unique_roots(roots):
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for name in filenames:
                if name.endswith(".py"):
                    yield os.path.join(dirpath, name)


def bytecode_state(source: str) -> str:
    """``ok`` when ``source`` has current unchecked-hash bytecode, else why not."""
    cfile = importlib.util.cache_from_source(source)
    try:
        with open(cfile, "rb") as handle:
            header = handle.read(16)
    except OSError:
        return "missing"
    if len(header) < 16 or header[:4] != _MAGIC:
        return "other-interpreter"
    if int.from_bytes(header[4:8], "little") != _UNCHECKED_HASH_FLAGS:
        return "not-unchecked-hash"
    with open(source, "rb") as handle:
        data = handle.read()
    if header[8:16] != importlib.util.source_hash(data):
        return "stale"
    return "ok"


def _compiles(source: str) -> bool:
    """Whether ``source`` compiles at all (a file that does not can never be imported)."""
    try:
        with open(source, "rb") as handle:
            compile(handle.read(), source, "exec", dont_inherit=True)
    except (SyntaxError, ValueError):
        return False
    return True


def _compile_chunk(sources: Sequence[str]) -> Tuple[int, int, List[str]]:
    """Compile what needs it in ``sources``: (written, kept, uncompilable paths)."""
    written, kept, bad = 0, 0, []
    for source in sources:
        if bytecode_state(source) == "ok":
            kept += 1
            continue
        try:
            py_compile.compile(
                source,
                cfile=importlib.util.cache_from_source(source),
                doraise=True,
                invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
            )
            written += 1
        except py_compile.PyCompileError:
            bad.append(source)
    return written, kept, bad


def _check_chunk(sources: Sequence[str]) -> Tuple[int, List[str], List[str]]:
    """(ok count, problems as "state path", uncompilable paths) for ``sources``."""
    ok, problems, bad = 0, [], []
    for source in sources:
        state = bytecode_state(source)
        if state == "ok":
            ok += 1
        elif _compiles(source):
            problems.append(f"{state} {source}")
        else:
            bad.append(source)
    return ok, problems, bad


def _chunks(items: List[str]) -> List[List[str]]:
    return [items[i:i + _CHUNK] for i in range(0, len(items), _CHUNK)]


def _map(fn, sources: List[str]) -> list:  # type: ignore[no-untyped-def]
    chunks = _chunks(sources)
    workers = min(len(chunks), os.cpu_count() or 1)
    if workers <= 1:
        return [fn(c) for c in chunks]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(fn, chunks))


def _require_plain_interpreter() -> None:
    if sys.flags.optimize:
        raise SystemExit("python_bytecode: run without -O; the images import at optimization level 0")
    if sys.pycache_prefix:
        raise SystemExit("python_bytecode: PYTHONPYCACHEPREFIX is set; bytecode must sit beside its source")


def _roots(trees: Sequence[str], only_trees: bool) -> List[str]:
    return [*trees] if only_trees else [*interpreter_roots(), *trees]


def run_compile(trees: Sequence[str], only_trees: bool = False) -> int:
    _require_plain_interpreter()
    t0 = time.perf_counter()
    sources = list(python_sources(_roots(trees, only_trees)))
    written = kept = 0
    bad: List[str] = []
    for w, k, b in _map(_compile_chunk, sources):
        written, kept, bad = written + w, kept + k, bad + b
    print(f"python_bytecode compile: {written} written, {kept} already current, "
          f"{len(bad)} not compilable (skipped) in {time.perf_counter() - t0:.1f}s")
    return 0


class _CompileRecorder:
    """Records every module the import system compiles from source."""

    def __init__(self) -> None:
        self.compiled: List[str] = []

    def install(self) -> None:
        import _frozen_importlib_external as external  # the loader the import system runs

        original = external.SourceLoader.source_to_code
        recorder = self

        def source_to_code(self, data, path, *args, **kwargs):  # type: ignore[no-untyped-def]
            recorder.compiled.append(str(path))
            return original(self, data, path, *args, **kwargs)

        external.SourceLoader.source_to_code = source_to_code  # type: ignore[method-assign]


def _loaded_without_bytecode() -> List[str]:
    """Source modules already in ``sys.modules`` whose cache file is not current."""
    found = []
    for name, module in list(sys.modules.items()):
        spec = getattr(module, "__spec__", None)
        origin = getattr(spec, "origin", None) if spec else None
        if not spec or not spec.has_location or not origin or not origin.endswith(".py"):
            continue
        if name == "__main__":
            continue
        if bytecode_state(origin) != "ok":
            found.append(origin)
    return found


def run_check(trees: Sequence[str], modules: Sequence[str], sys_paths: Sequence[str],
              only_trees: bool = False) -> int:
    _require_plain_interpreter()
    t0 = time.perf_counter()
    recorder = _CompileRecorder()
    recorder.install()

    roots = _roots(trees, only_trees)
    sources = list(python_sources(roots))
    ok = 0
    problems: List[str] = []
    bad: List[str] = []
    for o, p, b in _map(_check_chunk, sources):
        ok, problems, bad = ok + o, problems + p, bad + b

    # Import as `python -m` would: the working directory first, not this script's.
    sys.path[0:1] = [*sys_paths, os.getcwd()]
    for module in modules:
        importlib.import_module(module)
    compiled = sorted(set(recorder.compiled) | set(_loaded_without_bytecode()))
    if only_trees:
        scope = _unique_roots(roots)
        compiled = [p for p in compiled
                    if any(os.path.realpath(p).startswith(r + os.sep) for r in scope)]

    print(f"python_bytecode check: {ok} sources with current bytecode, {len(bad)} not compilable, "
          f"{len(modules)} entry module(s) imported in {time.perf_counter() - t0:.1f}s")
    failed = False
    if problems:
        failed = True
        print(f"python_bytecode check: {len(problems)} source(s) without current unchecked-hash bytecode:",
              file=sys.stderr)
        for line in problems[:50]:
            print(f"  {line}", file=sys.stderr)
    if compiled:
        failed = True
        print(f"python_bytecode check: importing {' '.join(modules)} loaded {len(compiled)} module(s) "
              "without current bytecode (compiled from source, or stale):", file=sys.stderr)
        for path in compiled[:50]:
            print(f"  {path}", file=sys.stderr)
    return 1 if failed else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python_bytecode", description=__doc__.split("Dependencies:")[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    p_compile = sub.add_parser("compile", help="write unchecked-hash bytecode where it is missing or not current")
    p_compile.add_argument("trees", nargs="*", help="source trees beyond the standard library and site-packages")
    p_compile.add_argument("--only-trees", action="store_true", help="leave the interpreter's own trees out")
    p_check = sub.add_parser("check", help="fail if bytecode is missing or stale, or an entry import compiles")
    p_check.add_argument("--tree", action="append", default=[], help="a source tree to hold to its bytecode")
    p_check.add_argument("--sys-path", action="append", default=[], help="a sys.path entry for the imports")
    p_check.add_argument("--only-trees", action="store_true",
                         help="hold only the named trees (and imports from them), not the interpreter's own")
    p_check.add_argument("modules", nargs="*", help="the image's entry modules")
    args = parser.parse_args(argv)
    if args.mode == "compile":
        return run_compile(args.trees, args.only_trees)
    return run_check(args.tree, args.modules, args.sys_path, args.only_trees)


if __name__ == "__main__":
    sys.exit(main())
