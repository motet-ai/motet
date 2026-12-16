"""
Motet SDK - Links between a bundle's skills, and the programs a skill needs

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    Published skill sets are written to run from a checkout of the whole
    set. A skill reads a sibling by a relative path ("Read
    ``../gws-shared/SKILL.md`` for auth"), and names the programs it runs in
    its metadata (``metadata.openclaw.requires.bins: [gws]``). This module
    reads both, so they keep working when the set is a Motet bundle:

    - ``skill_links``: the sibling skills a skill links to, from its
      ``SKILL.md`` and its other text files (Markdown links, and backticked
      paths, that start ``../``), plus the links that leave the bundle or
      name no skill. The workspace places a skill's linked siblings beside
      it (transitively, at most ``MAX_LINKED``), so the paths work as
      written; lint warns on a broken link.
    - ``generates_skills``: whether the skill tells the agent to generate
      skills (``generate-skills``), which lint warns on: a workspace has the
      skills the bundle publishes, not ones a CLI writes.
    - ``required_programs``: the programs a skill needs, from
      ``metadata.openclaw.requires.bins`` (as published sets write it) and
      Motet's own spec-conformant ``metadata: {requires-bins: "gws git"}``.
      Lint refuses a program the bundle's image stack does not carry (a
      program or capability of that name on the stack).

Dependencies:
    - posixpath, re (stdlib only)

Usage:
    from motet_sdk.skill_links import skill_links, required_programs

    links, broken = skill_links(bundle_files, "skills/gws-drive")   # (["gws-shared"], [])
    required_programs(frontmatter)                                   # ["gws"]

Notes:
    - Paths are bundle-relative POSIX paths; ``skill_dir`` is
      ``skills/<folder>``. A link is to a sibling when it resolves inside
      ``skills/<other>/`` and that folder has a ``SKILL.md``.
    - Only text files are read (``TEXT_SUFFIXES``), each at most 1 MiB.
"""

from __future__ import annotations

import posixpath
import re
from typing import Any, Iterable, List, Mapping, Tuple

SKILLS_DIR = "skills"
MAX_LINKED = 16
TEXT_SUFFIXES = (".md", ".markdown", ".txt", ".rst")
_MAX_TEXT_BYTES = 1024 * 1024
# A Markdown link or image whose target starts ../ ; a backticked path that does.
_MD_LINK_RE = re.compile(r"!?\[[^\]]*]\((\.\./[^)\s#]+)(?:#[^)\s]*)?(?:\s+\"[^\"]*\")?\)")
_TICK_PATH_RE = re.compile(r"`(\.\./[^`\s]+)`")
_GENERATE_RE = re.compile(r"\bgenerate-skills\b")
# Motet's own key for a skill's programs, a string as the spec's metadata values are.
REQUIRES_BINS_KEY = "requires-bins"
_PROGRAM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")


def _text_files(bundle_files: Mapping[str, bytes], skill_dir: str) -> Iterable[Tuple[str, str]]:
    prefix = skill_dir.rstrip("/") + "/"
    for path in sorted(bundle_files):
        if path.startswith(prefix) and path.lower().endswith(TEXT_SUFFIXES):
            raw = bundle_files[path]
            if len(raw) <= _MAX_TEXT_BYTES:
                yield path, raw.decode("utf-8", errors="replace")


def _link_targets(text: str) -> List[str]:
    """Every ``../`` target in the text, in the order it appears."""
    found = [(m.start(), m.group(1)) for m in _MD_LINK_RE.finditer(text)]
    found += [(m.start(), m.group(1)) for m in _TICK_PATH_RE.finditer(text)]
    return [target for _pos, target in sorted(found)]


def skill_links(bundle_files: Mapping[str, bytes], skill_dir: str) -> Tuple[List[str], List[Tuple[str, str]]]:
    """``(sibling skill folders it links to, [(file, target) of links that leave the bundle or name no skill]))``."""
    root = skill_dir.rstrip("/")
    linked: List[str] = []
    broken: List[Tuple[str, str]] = []
    for path, text in _text_files(bundle_files, root):
        here = posixpath.dirname(path)
        for target in _link_targets(text):
            resolved = posixpath.normpath(posixpath.join(here, target))
            if resolved == root or resolved.startswith(root + "/"):
                continue  # a ../ that comes back into the skill's own folder
            parts = resolved.split("/")
            if len(parts) >= 2 and parts[0] == SKILLS_DIR and f"{SKILLS_DIR}/{parts[1]}/SKILL.md" in bundle_files:
                if parts[1] not in linked:
                    linked.append(parts[1])
            else:
                broken.append((path, target))
    return linked, broken


def linked_closure(direct: Mapping[str, List[str]], start: str, *, limit: int = MAX_LINKED) -> List[str]:
    """The sibling folders ``start`` reaches through links, transitively, in order found, at most ``limit``."""
    out: List[str] = []
    queue = list(direct.get(start, []))
    while queue and len(out) < limit:
        name = queue.pop(0)
        if name == start or name in out:
            continue
        out.append(name)
        queue.extend(direct.get(name, []))
    return out


def generates_skills(bundle_files: Mapping[str, bytes], skill_dir: str) -> bool:
    """Whether the skill's text tells the agent to generate skills (``generate-skills``)."""
    return any(_GENERATE_RE.search(text) for _path, text in _text_files(bundle_files, skill_dir))


def required_programs(frontmatter: Mapping[str, Any]) -> List[str]:
    """The programs a skill names: ``metadata.openclaw.requires.bins`` and ``metadata.requires-bins``, in order."""
    metadata = frontmatter.get("metadata")
    if not isinstance(metadata, dict):
        return []
    found: List[Any] = []
    openclaw = metadata.get("openclaw")
    if isinstance(openclaw, dict):
        requires = openclaw.get("requires")
        if isinstance(requires, dict) and isinstance(requires.get("bins"), list):
            found.extend(requires["bins"])
    own = metadata.get(REQUIRES_BINS_KEY)
    if isinstance(own, str):
        found.extend(own.replace(",", " ").split())
    out: List[str] = []
    for item in found:
        name = str(item).strip()
        if _PROGRAM_RE.match(name) and name not in out:
            out.append(name)
    return out
