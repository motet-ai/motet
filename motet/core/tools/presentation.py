"""
Motet - Tool Presentation Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-08

Description:
    Readers and appliers for RegisteredTool.presentation keys that are not
    clip or media. drop_arguments removes caller-only parameters from the
    LLM-visible JSON schema and from last-mile execution params so the
    model cannot send an argument Motet must not forward (for example
    Playwright browser_take_screenshot filename, which writes a file and
    omits in-band image content).

Dependencies:
    - typing: Type hints

Usage:
    from motet.core.tools.presentation import (
        apply_drop_arguments,
        apply_drop_arguments_to_schema,
        drop_arguments_from_presentation,
    )

    names = drop_arguments_from_presentation(tool.presentation)
    schema = apply_drop_arguments_to_schema(schema, names)
    params = apply_drop_arguments(params, names)

Notes:
    - Helpers take a merged presentation dict, not a registry lookup.
    - MCP YAML and @motet.tool / register() share the same keys.
    - Schema apply handles a flat JSON Schema or an MCP inputSchema wrapper.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple

_DROP_ARGUMENTS_KEY = "drop_arguments"


def drop_arguments_from_presentation(
    presentation: Optional[Mapping[str, Any]],
) -> Tuple[str, ...]:
    """Read ``presentation.drop_arguments`` as a de-duplicated name tuple."""
    if not isinstance(presentation, Mapping):
        return ()
    raw = presentation.get(_DROP_ARGUMENTS_KEY)
    if isinstance(raw, str):
        name = raw.strip()
        return (name,) if name else ()
    if not isinstance(raw, (list, tuple)):
        return ()
    names: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return tuple(names)


def apply_drop_arguments(
    params: Any,
    names: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Return params without the named keys. Does not mutate ``params``."""
    if not isinstance(params, dict):
        return {}
    drop = {name for name in (names or ()) if isinstance(name, str) and name}
    if not drop or drop.isdisjoint(params):
        return params
    return {key: value for key, value in params.items() if key not in drop}


def _drop_from_object_schema(
    schema: Dict[str, Any],
    drop: Iterable[str],
) -> Dict[str, Any]:
    names = {name for name in drop if isinstance(name, str) and name}
    if not names:
        return schema
    props = schema.get("properties")
    required = schema.get("required")
    props_hit = isinstance(props, dict) and bool(names.intersection(props))
    req_hit = isinstance(required, list) and any(item in names for item in required)
    if not props_hit and not req_hit:
        return schema
    out = dict(schema)
    if props_hit:
        out["properties"] = {
            key: value for key, value in props.items() if key not in names
        }
    if req_hit:
        out["required"] = [item for item in required if item not in names]
    return out


def apply_drop_arguments_to_schema(
    schema: Any,
    names: Optional[Sequence[str]] = None,
) -> Any:
    """Remove named properties and required entries from a JSON Schema.

    Accepts a flat object schema or an MCP tool dict with ``inputSchema``.
    Returns ``schema`` unchanged when there is nothing to drop.
    """
    if not isinstance(schema, dict):
        return schema
    drop = [name for name in (names or ()) if isinstance(name, str) and name]
    if not drop:
        return schema
    if isinstance(schema.get("inputSchema"), dict):
        inner = _drop_from_object_schema(dict(schema["inputSchema"]), drop)
        if inner is schema["inputSchema"]:
            return schema
        out = dict(schema)
        out["inputSchema"] = inner
        return out
    return _drop_from_object_schema(schema, drop)


__all__ = [
    "apply_drop_arguments",
    "apply_drop_arguments_to_schema",
    "drop_arguments_from_presentation",
]
