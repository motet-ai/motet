"""
Motet — SKILL.md parsing

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    Parses Agent Skills ``SKILL.md`` files: YAML frontmatter with ``name`` and
    ``description`` plus the markdown body that activation loads.

    Parsing is lenient, as the public client guide advises, so skills written
    for other clients load. Each departure from the public constraints is
    recorded in ``ParsedSkillDoc.issues`` and the skill still parses:

    - a name over 64 characters, or outside lowercase letters, digits and
      single hyphens;
    - a description over 1024 characters, or ``compatibility`` over 500;
    - ``metadata`` values that are not strings (scalars become strings;
      lists and mappings are dropped), or ``metadata`` that is not a mapping;
    - a non-string ``compatibility`` or ``allowed-tools`` (dropped);
    - YAML that only parses once unquoted values holding a colon are quoted.

    A leading byte-order mark, ``\\r\\n`` line ends and a file that is only
    frontmatter (an empty body) are read without an issue.

    Parsing raises ``ValueError``, so the caller skips the skill, only when
    there is no frontmatter, the YAML still cannot be parsed, the description
    is missing or empty, or the name is missing or cannot be an id or a
    folder name (a dot, a slash, whitespace or other punctuation).

Dependencies:
    - motet_sdk.skill_frontmatter: splitting the frontmatter off, reading its YAML (the colon retry) and the
      name rule, shared with the skills importer
    - PyYAML for the frontmatter's parse errors
    - dataclasses, pathlib, re, typing

Usage:
    from motet.core.skills.parser import parse_skill_markdown, parse_skill_markdown_text

    doc = parse_skill_markdown(path)
    for issue in doc.issues:
        logger.warning("skill_frontmatter_issue", path=str(path), issue=issue)

Notes:
    - Loaders (bundle load, filesystem discovery) log ``issues`` at warning and
      register the skill. Bundle lint reports each issue as an error, except
      the warnings it names (``UNQUOTED_COLON_ISSUE``, the length and
      ``metadata`` issues), so a bundle publishes with strict frontmatter.
    - ``metadata`` and ``compatibility`` on the result are the normalized
      values; ``raw_frontmatter`` is the mapping YAML produced.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml  # type: ignore[import]

from motet_sdk.skill_frontmatter import SKILL_NAME_MAX, SKILL_NAME_RE, load_frontmatter, split_frontmatter


@dataclass(frozen=True)
class ParsedSkillDoc:
    """Materialized SKILL.md: frontmatter fields, body and the issues found while parsing."""

    name: str
    description: str
    body: str
    raw_frontmatter: Dict[str, Any]
    compatibility: Optional[str] = None
    metadata: Dict[str, str] = field(default_factory=dict)
    issues: Tuple[str, ...] = ()


_SKILL_NAME_RE = SKILL_NAME_RE
# A name becomes an id suffix and a folder name, so it never holds a dot, a slash or whitespace.
_SKILL_NAME_LOADABLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_SKILL_NAME_MAX_LEN = SKILL_NAME_MAX
_SKILL_DESCRIPTION_MAX_LEN = 1024
_SKILL_COMPATIBILITY_MAX_LEN = 500


# Lint reports this one as a warning: the platform and the skills importer read the value.
UNQUOTED_COLON_ISSUE = "SKILL frontmatter has unquoted values containing ': '"


def _load_frontmatter(fm_raw: str, *, source: str, issues: List[str]) -> Dict[str, Any]:
    """The frontmatter mapping, read once more with colon values quoted when it does not parse as written."""
    try:
        loaded, quoted = load_frontmatter(fm_raw)
    except yaml.YAMLError as e:
        raise ValueError(f"Invalid YAML frontmatter in {source}: {e}") from e
    if quoted:
        issues.append(f"{UNQUOTED_COLON_ISSUE} in {source}; Motet reads them, but quote them so the skill "
                      "reads as YAML outside Motet")
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        raise ValueError(f"SKILL frontmatter must be a mapping in {source}")
    return loaded


def _scalar_text(value: Any) -> Optional[str]:
    """A YAML scalar as text (``true`` stays ``true``, dates are ISO); None for lists, mappings and null."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return None


def _required_text(loaded: Dict[str, Any], key: str, *, source: str, issues: List[str]) -> str:
    raw = loaded.get(key)
    text = _scalar_text(raw)
    if text is None or not text.strip():
        raise ValueError(f"SKILL frontmatter requires non-empty '{key}' in {source}")
    if not isinstance(raw, str):
        issues.append(f"SKILL frontmatter field '{key}' must be a string in {source}")
    return text.strip()


def _checked_name(loaded: Dict[str, Any], *, source: str, issues: List[str]) -> str:
    name = _required_text(loaded, "name", source=source, issues=issues)
    if not _SKILL_NAME_LOADABLE_RE.match(name):
        raise ValueError(
            "SKILL frontmatter field 'name' must be letters, digits, '-' or '_' "
            f"(it is the skill id and folder name) in {source}"
        )
    if len(name) > _SKILL_NAME_MAX_LEN:
        issues.append(f"SKILL frontmatter field 'name' exceeds {_SKILL_NAME_MAX_LEN} characters in {source}")
    if not _SKILL_NAME_RE.match(name):
        issues.append(
            "SKILL frontmatter field 'name' must use lowercase letters, numbers, and single hyphens only "
            f"in {source}"
        )
    return name


def _checked_compatibility(loaded: Dict[str, Any], *, source: str, issues: List[str]) -> Optional[str]:
    raw = loaded.get("compatibility")
    if raw is None:
        return None
    if not isinstance(raw, str):
        issues.append(f"SKILL frontmatter field 'compatibility' must be a string in {source}")
        return None
    text = raw.strip()
    if len(text) > _SKILL_COMPATIBILITY_MAX_LEN:
        issues.append(
            f"SKILL frontmatter field 'compatibility' exceeds {_SKILL_COMPATIBILITY_MAX_LEN} characters in {source}"
        )
    return text or None


# Issues bundle lint warns on rather than refusing. A description or
# compatibility past the format's length is loaded whole; the prompt catalog
# and search use ``catalog_description``. Published sets run past them
# (anthropics/skills' claude-api description is 1068 characters).
DESCRIPTION_TOO_LONG_ISSUE = "SKILL frontmatter field 'description' exceeds"
COMPATIBILITY_TOO_LONG_ISSUE = "SKILL frontmatter field 'compatibility' exceeds"


def catalog_description(text: str, limit: int = _SKILL_DESCRIPTION_MAX_LEN) -> str:
    """``text`` held to ``limit`` characters for the prompt catalog and search, cut at a word with an ellipsis."""
    value = (text or "").strip()
    if len(value) <= limit:
        return value
    cut = value[: limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:.") + "…"


# The issue for a ``metadata`` value that is not a string. Published skill sets
# nest metadata (``metadata.openclaw.requires.bins``), so bundle lint warns on
# it rather than refusing; loading drops the nested values either way.
METADATA_NOT_STRINGS_ISSUE = "SKILL frontmatter field 'metadata' must be string-to-string"


def _checked_metadata(loaded: Dict[str, Any], *, source: str, issues: List[str]) -> Dict[str, str]:
    raw = loaded.get("metadata")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        issues.append(f"SKILL frontmatter field 'metadata' must be a mapping in {source}")
        return {}
    out: Dict[str, str] = {}
    coerced = False
    for k, v in raw.items():
        text = _scalar_text(v)
        if not isinstance(k, str) or not isinstance(v, str):
            coerced = True
        if text is not None:
            out[str(k)] = text
    if coerced:
        issues.append(f"{METADATA_NOT_STRINGS_ISSUE} in {source}")
    return out


def parse_skill_markdown(path: Path) -> ParsedSkillDoc:
    """
    Read ``path`` and extract frontmatter + body.

    Raises:
        ValueError: no frontmatter, unparseable YAML, no description, or a name
        that cannot be an id.
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    return parse_skill_markdown_text(text, source_hint=str(path))


def parse_skill_markdown_text(text: str, source_hint: str = "") -> ParsedSkillDoc:
    """Parse SKILL.md content from a string (bundle files, tests)."""
    source = source_hint or "document"
    parts = split_frontmatter(text)
    if parts is None:
        raise ValueError(f"SKILL.md must start with YAML frontmatter (---) in {source}")
    fm_raw, body = parts[0], parts[1].lstrip("\n")
    issues: List[str] = []
    loaded = _load_frontmatter(fm_raw, source=source, issues=issues)
    name = _checked_name(loaded, source=source, issues=issues)
    description = _required_text(loaded, "description", source=source, issues=issues)
    if len(description) > _SKILL_DESCRIPTION_MAX_LEN:
        issues.append(
            f"SKILL frontmatter field 'description' exceeds {_SKILL_DESCRIPTION_MAX_LEN} characters in {source}"
        )
    compatibility = _checked_compatibility(loaded, source=source, issues=issues)
    metadata = _checked_metadata(loaded, source=source, issues=issues)
    allowed_tools = loaded.get("allowed-tools")
    if allowed_tools is not None and not isinstance(allowed_tools, str):
        issues.append(f"SKILL frontmatter field 'allowed-tools' must be a string in {source}")
    return ParsedSkillDoc(
        name=name,
        description=description,
        body=body.strip(),
        raw_frontmatter=dict(loaded),
        compatibility=compatibility,
        metadata=metadata,
        issues=tuple(issues),
    )


def skill_dir_matches_name(skill_dir_name: str, frontmatter_name: str) -> bool:
    """Directory segment under ``skills/`` should match the declared slug (lint helper)."""
    return skill_dir_name.strip() == frontmatter_name.strip()
