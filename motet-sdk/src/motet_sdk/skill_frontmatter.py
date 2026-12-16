"""
Motet SDK - SKILL.md frontmatter: splitting it off and reading its YAML

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    An Agent Skills ``SKILL.md`` starts with YAML frontmatter between two
    ``---`` lines, then the markdown body. This module is the one reading of
    that frontmatter, shared by the skills importer (``motet bundle init
    --from`` and the platform's import) and the platform's skill parser, so
    a folder the importer takes is one the platform loads.

    The reading is lenient, as the public client guide advises, so skills
    written for other clients load:

    - a leading byte-order mark and surrounding whitespace are ignored;
    - lines may end in ``\\r\\n``;
    - a file that is only frontmatter has an empty body;
    - YAML that only parses once top-level plain values holding ``: `` are
      double-quoted (``description: Use when: the user asks``) is read that
      way, and the caller is told so it can report it.

    ``SKILL_NAME_RE`` and ``SKILL_NAME_MAX`` are the format's name rule:
    lowercase letters, digits and single hyphens, at most 64 characters.

Dependencies:
    - pyyaml: the frontmatter

Usage:
    from motet_sdk.skill_frontmatter import load_frontmatter, read_frontmatter, split_frontmatter

    parts = split_frontmatter(text)          # ("name: pdf\\n...", "# PDF\\n...") or None
    loaded, quoted = load_frontmatter(parts[0])   # raises yaml.YAMLError when it does not parse
    read_frontmatter(text)                   # the mapping, or {} when there is none that reads

Notes:
    - Stdlib and pyyaml only: the CLI imports it on an author's machine and
      the runtime on its workers.
    - What a field must hold (a description, a loadable name) is the
      caller's rule; this module only reads.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

import yaml

# The Agent Skills name: an id and a folder name.
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SKILL_NAME_MAX = 64

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n(.*))?\Z", re.DOTALL)
# A top-level ``key: value`` line whose plain value may hold a colon.
_TOP_LEVEL_SCALAR_RE = re.compile(r"^([A-Za-z0-9_-]+):[ \t]+(\S.*?)[ \t]*$")
# A plain scalar's comment starts at whitespace followed by '#'.
_YAML_COMMENT_RE = re.compile(r"\s+#")
_YAML_VALUE_STARTS = ("'", '"', "|", ">", "[", "{", "&", "*", "!", "#")


def split_frontmatter(text: str) -> Optional[Tuple[str, str]]:
    """(the frontmatter's YAML, the body) of a SKILL.md, or None when it does not start with a ``---`` block."""
    match = _FRONTMATTER_RE.match(text.lstrip("﻿").strip())
    if not match:
        return None
    return match.group(1), match.group(2) or ""


def quote_colon_values(fm_raw: str) -> Tuple[str, bool]:
    """``fm_raw`` with each top-level plain value that holds ``: `` double-quoted, and whether any was."""
    changed = False
    lines: List[str] = []
    for line in fm_raw.splitlines():
        m = _TOP_LEVEL_SCALAR_RE.match(line)
        value = _YAML_COMMENT_RE.split(m.group(2), maxsplit=1)[0] if m else ""
        if m and ": " in value and not value.startswith(_YAML_VALUE_STARTS):
            escaped = value.replace("\\", "\\\\").replace('"', '\\"')
            line = f'{m.group(1)}: "{escaped}"'
            changed = True
        lines.append(line)
    return "\n".join(lines), changed


def load_frontmatter(fm_raw: str) -> Tuple[Any, bool]:
    """The frontmatter's YAML value, and whether it parsed only once values holding ``: `` were quoted.

    Raises the first ``yaml.YAMLError`` when it parses neither as written
    nor quoted.
    """
    try:
        return yaml.safe_load(fm_raw), False
    except yaml.YAMLError as first_error:
        quoted, changed = quote_colon_values(fm_raw)
        if not changed:
            raise
        try:
            return yaml.safe_load(quoted), True
        except yaml.YAMLError as second_error:
            raise first_error from second_error


def read_frontmatter(text: str) -> Dict[str, Any]:
    """A SKILL.md's frontmatter mapping; {} when it has none, or none that reads as a YAML mapping."""
    parts = split_frontmatter(text)
    if parts is None:
        return {}
    try:
        loaded, _ = load_frontmatter(parts[0])
    except yaml.YAMLError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


__all__ = ["SKILL_NAME_MAX", "SKILL_NAME_RE", "load_frontmatter", "quote_colon_values", "read_frontmatter",
           "split_frontmatter"]
