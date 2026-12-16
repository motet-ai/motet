"""
Motet - Built-in Tool Description Standard Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-08

Description:
    Holds every built-in tool to the model-facing description standard
    (``motet_sdk.tool_description``): the description says what
    the tool does, when to use it, when not to, and what it returns; every
    parameter the model sees has a description; other tools are named by
    their canonical names; and, rendered through ``model.py``, the model
    reads each of those names in the wire form its tool list shows.
    Also covers the checker itself on short, known inputs.

Dependencies:
    - motet.core.tools.builtin.register_all_builtin_tools: the built-in set
    - motet_sdk.tool_description: the checks

Usage:
    pytest tests/unit/core/tools/test_builtin_description_standard.py -q

Notes:
    - Pure unit test: no Redis or distributed stack.
    - Checks the agent audience of ``ToolRegistry.describe`` (the schemas the
      model sees, with ``drop_arguments`` already applied).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List

import pytest

from motet.core.commands.builtin.model import _apply_wire_names
from motet.core.tools.builtin import register_all_builtin_tools
from motet.core.tools.registry import ToolRegistry
from motet.core.types import CanonicalToolSchema
from motet_sdk.tool_description import (
    canonical_name,
    description_problems,
    model_tool_name,
    undescribed_parameters,
    wire_tool_references,
)


def _builtin_items() -> List[Dict[str, Any]]:
    registry = ToolRegistry()
    register_all_builtin_tools(registry, strict=True)
    return sorted(registry.describe(audience="agent"), key=lambda item: item["name"])


_ITEMS = _builtin_items()
_NAMES = [item["name"] for item in _ITEMS]


def _schema_texts(schema: Any) -> List[str]:
    """Every description string in a JSON schema, nested ones included."""
    out: List[str] = []
    if isinstance(schema, dict):
        desc = schema.get("description")
        if isinstance(desc, str):
            out.append(desc)
        for value in schema.values():
            out.extend(_schema_texts(value))
    elif isinstance(schema, list):
        for value in schema:
            out.extend(_schema_texts(value))
    return out


@pytest.mark.parametrize("item", _ITEMS, ids=_NAMES)
def test_builtin_description_states_what_when_when_not_and_returns(item: Dict[str, Any]) -> None:
    problems = description_problems(item.get("description"))
    assert not problems, f"{item['name']} description: " + "; ".join(problems)


@pytest.mark.parametrize("item", _ITEMS, ids=_NAMES)
def test_builtin_parameters_are_all_described(item: Dict[str, Any]) -> None:
    missing = undescribed_parameters(item.get("schema"))
    assert not missing, f"{item['name']} parameters without a description: {missing}"


@pytest.mark.parametrize("item", _ITEMS, ids=_NAMES)
def test_builtin_text_names_tools_canonically(item: Dict[str, Any]) -> None:
    texts = [item.get("description") or ""] + _schema_texts(item.get("schema"))
    wire = sorted({name for text in texts for name in wire_tool_references(text)})
    assert not wire, (
        f"{item['name']} names tools in wire form; write "
        + ", ".join(f"{canonical_name(name)} for {name}" for name in wire)
        + " (model.py converts known tool names for the model)"
    )


def _unquoted_dotted_tool_names(text: str) -> List[str]:
    return [
        name
        for name in _NAMES
        if re.search(r"(?<![\w.'\"/-])" + re.escape(name) + r"(?![\w-])", text)
    ]


def test_the_model_sees_wire_names_in_builtin_text() -> None:
    """Rendered for the provider, built-in text names callable tools as the tool list does."""
    schemas = [
        CanonicalToolSchema(
            name=item["name"],
            description=item.get("description") or "",
            json_schema=item.get("schema") or {"type": "object", "properties": {}},
        )
        for item in _ITEMS
    ]
    leftovers = {}
    for tool in _apply_wire_names(schemas) or []:
        texts = [tool.description] + _schema_texts(tool.json_schema)
        dotted = sorted({name for text in texts for name in _unquoted_dotted_tool_names(text)})
        if dotted:
            leftovers[tool.name] = dotted
    assert leftovers == {}
    rendered = {tool.name: tool.description for tool in _apply_wire_names(schemas) or []}
    assert "call core__tool_call" in rendered["core__tools_search"]


def _bare_local_names(text: str) -> List[str]:
    """Built-in local names (``manage_schedule``) written with no namespace at all."""
    found = []
    for name in _NAMES:
        local = name.split(".", 1)[1]
        if "_" not in local:
            continue  # one-word names ("help") are ordinary words
        if re.search(r"(?<![\w.])" + re.escape(local) + r"(?![\w])", text):
            found.append(name)
    return found


@pytest.mark.parametrize("item", _ITEMS, ids=_NAMES)
def test_builtin_description_does_not_name_tools_bare(item: Dict[str, Any]) -> None:
    bare = _bare_local_names(item.get("description") or "")
    assert not bare, (
        f"{item['name']} names tools without their namespace; write "
        + ", ".join(f"{name} for {name.split('.', 1)[1]}" for name in bare)
    )


def test_description_problems_flags_a_bare_clause() -> None:
    problems = description_problems("POST to a URL with optional form or JSON body")
    assert len(problems) == 4


def test_description_problems_accepts_a_full_description() -> None:
    text = (
        "Evaluate an arithmetic expression. Use for exact sums the model should not "
        "do in its head. Do not use for symbolic math. Returns the value."
    )
    assert description_problems(text) == []


def test_undescribed_parameters_lists_missing_names() -> None:
    schema = {"properties": {"url": {"type": "string"}, "timeout": {"description": "Seconds"}}}
    assert undescribed_parameters(schema) == ["url"]


def test_wire_tool_references_finds_wire_names_only() -> None:
    text = "call core__tool_call or mcp__github__list_issues, not core.web_search or __init__"
    assert wire_tool_references(text) == ["core__tool_call", "mcp__github__list_issues"]


def test_model_tool_name_is_the_wire_form() -> None:
    assert model_tool_name("plan-mode.approve_plan") == "plan-mode__approve_plan"
    assert model_tool_name("mcp.github.list_issues") == "mcp__github__list_issues"
    assert canonical_name(model_tool_name("mcp.github.list_issues")) == "mcp.github.list_issues"


def test_canonical_name_reverses_the_wire_form() -> None:
    assert canonical_name("mcp__github__list_issues") == "mcp.github.list_issues"
    assert canonical_name("my-bundle__lookup") == "my-bundle.lookup"
