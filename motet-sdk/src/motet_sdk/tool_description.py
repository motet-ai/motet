"""
Motet SDK - Model-facing tool description standard

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    The check behind the model-facing description standard. A tool's
    description is read by a model that has nothing else to go on, so it
    must say four things: what the tool does, when to use it, when not to
    (or what to use instead), and what it returns. Every parameter the model
    sees carries its own description. Other tools are named canonically
    (``core.tools_search``, ``mcp.github.list_issues``): Motet converts known
    tool names in descriptions to the wire form the model's tool list shows
    (``core__tools_search``) on the way to the model, so authors write one
    form everywhere. A quoted name stays as written, as an argument value.

    The checks are cue-word floors, not a grammar: they find descriptions
    that skip a part outright. The cues are documented so an author (person
    or coding agent) knows what the check looks for:

    - when to use: "Use when", "Use for", "Use to", "Use after", "Use this",
      "Call this when", "Prefer this"
    - when not to: "Do not", "not", "never", "instead", "rather than", "only"
    - returns: "Returns", "result"

Dependencies:
    - re: cue-word and wire-name matching

Usage:
    from motet_sdk.tool_description import (
        description_problems, undescribed_parameters, wire_tool_references,
    )

    problems = description_problems("Fetch a URL")
    # ['say when to use it (e.g. "Use when ...")', ...]
    missing = undescribed_parameters({"properties": {"url": {"type": "string"}}})
    # ['url']
    wire_tool_references("call core__tool_call next")
    # ['core__tool_call']

Notes:
    - Standard library only, so a bundle's own tests and the SDK CLI can run
      it without the runtime. The runtime's built-in tool test applies every
      check to every built-in tool; ``motet bundle lint`` applies them to
      ``@motet.tool`` as warnings.
    - ``model_tool_name`` gives the wire form for a tool name inside text a
      tool returns, which Motet does not convert (results are data).
    - ``wire_tool_references`` finds names written in wire form
      (``core__tools_search``) so they can be written canonically instead;
      ``canonical_name`` gives that form.
    - ``normalize_tool_name`` is the registry name for a tool name a model
      wrote as an argument (the wire form, or with a ``functions.`` prefix);
      the runtime's dispatcher (``DISPATCH_TOOL_NAME``) and the bundle
      permission policy both resolve its target with it.
"""

from __future__ import annotations

import re
from typing import Any, List, Mapping, Optional

_WHEN_RE = re.compile(
    r"\b(?:use|call)\s+(?:this\s+|it\s+)?(?:when|for|to|after|before|if|once|only)\b"
    r"|\bprefer\s+(?:this|it)\b",
    re.IGNORECASE,
)
_WHEN_NOT_RE = re.compile(
    r"\b(?:do\s+not|don't|not|never|instead|rather\s+than|only)\b",
    re.IGNORECASE,
)
_RETURNS_RE = re.compile(r"\breturns?\b|\bresults?\b", re.IGNORECASE)

#: Shortest description that can carry what, when, when-not and returns.
MIN_DESCRIPTION_CHARS = 80

WHEN_PROBLEM = 'say when to use it (e.g. "Use when ...", "Use for ...")'
WHEN_NOT_PROBLEM = 'say when not to use it or what to use instead (e.g. "Do not use for ...", "... instead")'
RETURNS_PROBLEM = 'say what it returns (e.g. "Returns ...")'
SHORT_PROBLEM = (
    f"is under {MIN_DESCRIPTION_CHARS} characters; say what it does, when to use it, "
    "when not to, and what it returns"
)

# A name with a "__" separator, starting with a letter (so not ``__init__``).
_WIRE_NAME_RE = re.compile(r"(?<![\w.])[A-Za-z][A-Za-z0-9-]*(?:_[A-Za-z0-9-]+)*__[A-Za-z0-9_-]+")


def description_problems(description: Optional[str]) -> List[str]:
    """What a model-facing tool description is missing, as fixes to make.

    Empty when the description has a when-to-use cue, a when-not cue, a
    returns cue and at least ``MIN_DESCRIPTION_CHARS`` characters.
    """
    text = (description or "").strip()
    if not text:
        return ["is empty; say what it does, when to use it, when not to, and what it returns"]
    problems: List[str] = []
    if len(text) < MIN_DESCRIPTION_CHARS:
        problems.append(SHORT_PROBLEM)
    if not _WHEN_RE.search(text):
        problems.append(WHEN_PROBLEM)
    if not _WHEN_NOT_RE.search(text):
        problems.append(WHEN_NOT_PROBLEM)
    if not _RETURNS_RE.search(text):
        problems.append(RETURNS_PROBLEM)
    return problems


def undescribed_parameters(schema: Optional[Mapping[str, Any]]) -> List[str]:
    """Top-level properties of a JSON schema that have no description."""
    props = (schema or {}).get("properties") or {}
    if not isinstance(props, Mapping):
        return []
    missing: List[str] = []
    for name, spec in props.items():
        desc = spec.get("description") if isinstance(spec, Mapping) else None
        if not (isinstance(desc, str) and desc.strip()):
            missing.append(str(name))
    return missing


def wire_tool_references(text: Optional[str]) -> List[str]:
    """Tool names written in wire form (``core__tools_search``), each once, in order."""
    seen: List[str] = []
    for match in _WIRE_NAME_RE.finditer(text or ""):
        if match.group(0) not in seen:
            seen.append(match.group(0))
    return seen


def model_tool_name(name: str) -> str:
    """The name the model's tool list shows for a canonical tool name.

    Use it where bundle code writes a tool name into text a tool *returns*
    (an error that says what to call next): results are data, so Motet does
    not convert names in them. Descriptions and agent prompts need no wrapper.
    """
    return name.replace(".", "__")


def canonical_name(wire: str) -> str:
    """The canonical name for a wire name: ``mcp__github__list_issues`` → ``mcp.github.list_issues``."""
    return ".".join(wire.split("__", 2))


#: The dispatcher tool: a call to it is a call to the tool its ``tool_name`` names.
DISPATCH_TOOL_NAME = "core.tool_call"

_MODEL_NAME_PREFIXES = ("functions.", "function.", "tools.", "tool.")


def normalize_tool_name(raw: Optional[str]) -> str:
    """A tool name as the registry knows it.

    Trimmed, without a model-added prefix (``functions.``), and canonical: the
    model's tool list shows wire names (``core__web_search``), so a model that
    passes a name as an argument often writes that form.
    """
    name = (raw or "").strip()
    for prefix in _MODEL_NAME_PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    # A wire name has no dots; a canonical one may still contain "__" in its tool part.
    return name if "." in name else canonical_name(name)


__all__ = [
    "DISPATCH_TOOL_NAME",
    "MIN_DESCRIPTION_CHARS",
    "canonical_name",
    "description_problems",
    "model_tool_name",
    "normalize_tool_name",
    "undescribed_parameters",
    "wire_tool_references",
]
