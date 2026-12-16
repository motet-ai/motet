"""
Motet SDK - A skill script's inline dependencies (PEP 723)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    A skill script declares the packages it needs in a ``# /// script``
    block (PEP 723, inline script metadata)::

        # /// script
        # requires-python = ">=3.12"
        # dependencies = ["pypdf>=5", "pdfplumber"]
        # ///

    Publish resolves each block into the skills bundle's exec image, so
    ``uv run scripts/fill.py`` in a workspace installs from the image and
    fetches nothing. This module finds and reads the blocks of a bundle's
    skill scripts and says what publish would refuse; the platform's lint,
    the catalog and ``motet bundle check`` read them through it.

    A script is a ``*.py`` file in a skill folder (``skills/<name>/…``), or
    any file there whose first line is a shebang that runs ``uv run``. A
    lockfile beside it (``<script>.lock``, written by ``uv lock --script``)
    is part of the script: publish installs exactly what it pins.

    What publish holds a block to (``InlineScript.problems``):

    - at most one ``script`` block per file (PEP 723 makes two an error);
    - TOML that parses, ``requires-python`` a string, ``dependencies`` a list
      of strings;
    - each dependency a plain requirement: a name, optional extras, version
      specifiers and markers; no direct URL (``name @ https://…``), path,
      option or editable, the rule a ``requirements_path`` file follows;
    - no ``[tool.uv]`` key that says where packages come from (``sources``,
      ``index``, ``index-url``, ``extra-index-url``, ``find-links``,
      ``no-index``): the exec image is the only source. Other ``[tool]``
      keys pass, and publish resolves with them.

    Whether ``requires-python`` admits a Python the platform runs is the
    platform's check, since it knows its stacks.

Dependencies:
    - re, tomllib (stdlib only, so a bundle author's checks need nothing else)

Usage:
    from motet_sdk.inline_script import inline_scripts, inline_dependencies_sha256

    scripts = inline_scripts(bundle_files)            # every skill script with a block
    for script in scripts:
        script.path, script.requires_python, script.dependencies, script.problems
    digest = inline_dependencies_sha256(scripts)      # "" when there is none

Notes:
    - Only ``script`` blocks are read; a block of another type is ignored,
      as PEP 723 says a tool does with a type it does not know.
    - ``block`` is the block's own text, markers included: publish builds
      from a copy holding only it, so no line of a script's code enters the
      build.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

# PEP 723's reference expression for a metadata block.
BLOCK_RE = re.compile(r"(?m)^# /// (?P<type>[a-zA-Z0-9-]+)$\s(?P<content>(^#(| .*)$\s)+)^# ///$")

SCRIPT_TYPE = "script"
SKILLS_DIR = "skills/"
LOCK_SUFFIX = ".lock"

# A plain requirement: name, extras, specifiers, markers. The rule a requirements_path line follows.
REQUIREMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9._,\s-]+\])?\s*([<>=!~][^;#@]*)?(;[^#@]*)?$")

# [tool.uv] keys that say where packages come from; the exec image is the only source.
SOURCE_KEYS = frozenset({"sources", "index", "index-url", "extra-index-url", "find-links", "no-index"})


@dataclass(frozen=True)
class InlineScript:
    """One skill script's ``# /// script`` block, as publish reads it."""

    path: str
    block: str
    requires_python: str = ""
    dependencies: Tuple[str, ...] = ()
    tool: Dict[str, Any] = field(default_factory=dict)
    lockfile: str = ""
    problems: Tuple[str, ...] = ()

    def catalog_entry(self) -> Dict[str, Any]:
        """What the catalog records for the script."""
        out: Dict[str, Any] = {"path": self.path, "requires_python": self.requires_python,
                               "dependencies": list(self.dependencies)}
        if self.lockfile:
            out["lockfile"] = self.lockfile
        return out


def is_script(path: str, data: bytes) -> bool:
    """A file publish reads a block from: a ``*.py`` file, or one whose shebang runs ``uv run``."""
    if path.endswith(".py"):
        return True
    first = data.split(b"\n", 1)[0]
    return first.startswith(b"#!") and b"uv run" in first


def skill_script_paths(bundle_files: Mapping[str, bytes]) -> List[str]:
    """The paths of every script in a skill folder (``skills/<name>/…``), sorted."""
    return sorted(p for p, data in bundle_files.items()
                  if p.startswith(SKILLS_DIR) and p.count("/") >= 2 and is_script(p, data))


def _block_text(content: str) -> str:
    """A block's TOML: each line without its ``#`` and the one space after it."""
    return "".join(line[2:] if line.startswith("# ") else line[1:] for line in content.splitlines(keepends=True))


def read_block(path: str, text: str, *, lockfile: str = "") -> Optional[InlineScript]:
    """The script's ``script`` block, with what publish would refuse in it; None when it has none."""
    blocks = [m for m in BLOCK_RE.finditer(text) if m.group("type") == SCRIPT_TYPE]
    if not blocks:
        return None
    first = blocks[0]
    problems: List[str] = []
    if len(blocks) > 1:
        problems.append(f"{path}: more than one '# /// script' block (PEP 723 allows one)")
    try:
        meta = tomllib.loads(_block_text(first.group("content")))
    except tomllib.TOMLDecodeError as exc:
        return InlineScript(path=path, block=first.group(0), lockfile=lockfile,
                            problems=(*problems, f"{path}: the '# /// script' block is not valid TOML ({exc})"))
    requires = meta.get("requires-python", "")
    if not isinstance(requires, str):
        problems.append(f"{path}: requires-python must be a string")
        requires = ""
    raw_deps = meta.get("dependencies", [])
    deps: List[str] = []
    if not isinstance(raw_deps, list) or not all(isinstance(d, str) for d in raw_deps):
        problems.append(f"{path}: dependencies must be a list of strings")
    else:
        for dep in raw_deps:
            line = dep.strip()
            if not REQUIREMENT_RE.match(line):
                problems.append(f"{path}: dependency {dep!r} must be a plain package requirement (name, extras, "
                                "version specifiers, markers); no URL, path or option, since the exec image is "
                                "built from the package index")
            deps.append(line)
    tool = meta.get("tool", {})
    if not isinstance(tool, dict):
        problems.append(f"{path}: [tool] must be a table")
        tool = {}
    uv = tool.get("uv", {})
    if isinstance(uv, dict):
        sourced = sorted(SOURCE_KEYS & set(uv))
        if sourced:
            problems.append(f"{path}: [tool.uv] {', '.join(sourced)} says where packages come from; the exec image "
                            "is the only source, so leave it out")
    return InlineScript(path=path, block=first.group(0), requires_python=requires.strip(),
                        dependencies=tuple(deps), tool=dict(tool), lockfile=lockfile, problems=tuple(problems))


def inline_scripts(bundle_files: Mapping[str, bytes]) -> List[InlineScript]:
    """Every skill script in the bundle that has a ``# /// script`` block, by path."""
    out: List[InlineScript] = []
    for path in skill_script_paths(bundle_files):
        text = bundle_files[path].decode("utf-8", errors="replace")
        lock = path + LOCK_SUFFIX
        found = read_block(path, text, lockfile=lock if lock in bundle_files else "")
        if found is not None:
            out.append(found)
    return out


def inline_dependencies_sha256(scripts: List[InlineScript], bundle_files: Optional[Mapping[str, bytes]] = None) -> str:
    """The hash of what decides the scripts' packages: each path, its block and its lockfile's bytes; "" for none."""
    if not scripts:
        return ""
    files = bundle_files or {}
    payload = [[s.path, s.block, hashlib.sha256(files.get(s.lockfile, b"")).hexdigest() if s.lockfile else ""]
               for s in sorted(scripts, key=lambda s: s.path)]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()
