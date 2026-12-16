"""
Motet - Bundle Lint: Model-Facing Tool Description Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-08

Description:
    The bundle linter holds ``@motet.tool`` to the model-facing description
    standard: a description that misses when to use the tool, when not to,
    or what it returns is a warning; so is a schema field with no
    ``Field(description=...)`` and another tool named in wire form. A
    ``@motet.tool`` with no description is an error, because the decorator
    requires one and the bundle would not import.

Dependencies:
    - motet.core.bundles.bundle_lint: _lint_python_file

Usage:
    pytest tests/unit/core/orchestration/test_bundle_lint_tool_descriptions.py -q

Notes:
    - Pure unit test: no Redis or distributed stack.
"""

from __future__ import annotations

from typing import List

from motet.core.bundles.bundle_lint import _lint_python_file

_GOOD = '''
from motet_sdk import motet
from pydantic import BaseModel, Field


class GreetParams(BaseModel):
    """Who to greet."""

    name: str = Field(default="World", description="Name to greet")


@motet.tool(
    description=(
        "Return a greeting for one name. Use when the user asks to be greeted. "
        "Do not use it for messages to other people. Returns the greeting text."
    ),
    name="greet",
    schema=GreetParams,
)
def greet(params: dict) -> dict:
    """Greet someone."""
    return {"message": f"Hello, {params.get('name', 'World')}!"}
'''


def _findings(source: str, severity: str) -> List[str]:
    return [
        e.message
        for e in _lint_python_file("tools/x.py", source)
        if e.severity == severity and "@motet.tool" in e.message
    ]


def test_a_tool_that_meets_the_standard_has_no_findings() -> None:
    assert _findings(_GOOD, "warning") == []
    assert _findings(_GOOD, "error") == []


def test_a_bare_clause_description_is_a_warning_naming_what_is_missing() -> None:
    source = _GOOD.replace(
        '''description=(
        "Return a greeting for one name. Use when the user asks to be greeted. "
        "Do not use it for messages to other people. Returns the greeting text."
    ),''',
        'description="Greet someone",',
    )
    warnings = _findings(source, "warning")
    assert len(warnings) == 1
    assert "'greet' description" in warnings[0]
    assert "when to use" in warnings[0]
    assert "what it returns" in warnings[0]
    assert _findings(source, "error") == []


def test_a_positional_description_is_read() -> None:
    source = _GOOD.replace("description=(", "(", 1)
    assert _findings(source, "warning") == []
    assert _findings(source, "error") == []


def test_a_missing_description_is_an_error() -> None:
    source = '''
from motet_sdk import motet


@motet.tool(name="greet")
def greet(params: dict) -> dict:
    """Greet someone."""
    return {}
'''
    errors = _findings(source, "error")
    assert len(errors) == 1
    assert "has no description" in errors[0]


def test_an_undescribed_schema_field_is_a_warning() -> None:
    source = _GOOD.replace(
        'name: str = Field(default="World", description="Name to greet")',
        "name: str = 'World'",
    )
    warnings = _findings(source, "warning")
    assert any("parameter 'name' (GreetParams)" in w for w in warnings)


def test_a_wire_form_tool_name_is_a_warning_with_the_canonical_name() -> None:
    source = _GOOD.replace(
        "Returns the greeting text.",
        "Returns the greeting text; then call core__memory_store.",
    )
    warnings = _findings(source, "warning")
    assert any("write core.memory_store" in w for w in warnings)


def test_a_canonical_tool_name_is_fine() -> None:
    source = _GOOD.replace(
        "Returns the greeting text.",
        "Returns the greeting text; then call core.memory_store.",
    )
    assert _findings(source, "warning") == []
