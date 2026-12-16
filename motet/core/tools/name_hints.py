"""
Motet - Tool Name Hints for Model-Facing Errors

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-08

Description:
    Tool names inside the text Motet itself writes into tool results. Tool
    and parameter descriptions are converted to wire form outbound in
    ``model.py``; tool results are data and are not rewritten, so Motet's
    own hints there (the clip pointer, "tool not found", ``core.help`` next
    steps) name tools through ``model_tool_name``, the name the model's tool
    list shows (``core__tools_search``).

    ``tool_not_found_message`` names the closest known tools, if any, and
    says what to call next, so an unknown name is an instruction rather than
    a dead end. Given catalog matches (what a search for the name found,
    whose schemas the caller returns alongside), it names those and says to
    call ``core.tool_call`` with one of them, so the repair is one step.

Dependencies:
    - difflib: close-match suggestions over the known tool names
    - motet.core.models.adapters.provider_builtin_tools.tool_canonical_to_wire:
      the one canonical-to-wire name rule

Usage:
    from motet.core.tools.name_hints import model_tool_name, tool_not_found_message

    model_tool_name("core.artifact_read")  # "core__artifact_read"

    tool_not_found_message("core.math_evl", ["core.math_eval", "core.http_get"])
    # "tool 'core.math_evl' not found. Closest names: core.math_eval. ..."

    tool_not_found_message("echo", [], catalog_matches=["mcp.everything_http_test.echo"])
    # "tool 'echo' not found. Catalog matches (schemas in 'matches'): ..."

Notes:
    - Suggestions are canonical names: they are argument values for
      ``core.tool_call`` / ``core.tool_describe``, which accept either form.
    - The tool to call next is written with ``model_tool_name``.
"""

from __future__ import annotations

import difflib
from typing import Iterable, List, Sequence


def model_tool_name(name: str) -> str:
    """The name the model's tool list shows for a canonical tool name."""
    from motet.core.models.adapters.provider_builtin_tools import tool_canonical_to_wire

    return tool_canonical_to_wire(name)


def _search_hint() -> str:
    return (
        f"Call {model_tool_name('core.tools_search')} with a short phrase for what "
        "you are trying to do, then use a name it returns exactly."
    )


def close_tool_names(name: str, known: Iterable[str], limit: int = 3) -> List[str]:
    """Up to ``limit`` known names closest to ``name`` (full name or the part after the namespace)."""
    names = [n for n in known if n]
    if not name or not names:
        return []
    picks = difflib.get_close_matches(name, names, n=limit, cutoff=0.6)
    local = name.rsplit(".", 1)[-1]
    by_local = {n.rsplit(".", 1)[-1]: n for n in names}
    for match in difflib.get_close_matches(local, list(by_local), n=limit, cutoff=0.7):
        full = by_local[match]
        if full not in picks:
            picks.append(full)
    return picks[:limit]


def tool_not_found_message(
    name: str, known: Iterable[str], *, catalog_matches: Sequence[str] = ()
) -> str:
    """A not-found error that says what to try next.

    ``catalog_matches`` are names a catalog search for ``name`` returned; the
    caller puts their schemas in the error's ``matches``. Without them the
    message falls back to the closest ``known`` names.
    """
    hint = _search_hint()
    if catalog_matches:
        return (
            f"tool {name!r} not found. Catalog matches (schemas in 'matches'): "
            f"{', '.join(catalog_matches)}. Call {model_tool_name('core.tool_call')} "
            "with one of these exact names and parameters matching its schema. "
            f"If none of these is the one, {hint[0].lower()}{hint[1:]}"
        )
    close = close_tool_names(name, known)
    if close:
        return (
            f"tool {name!r} not found. Closest names: {', '.join(close)}. "
            f"If none of these is the one, {hint[0].lower()}{hint[1:]}"
        )
    return f"tool {name!r} not found. {hint}"


__all__ = ["close_tool_names", "model_tool_name", "tool_not_found_message"]
