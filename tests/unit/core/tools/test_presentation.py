"""
Motet - Presentation drop_arguments tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-08

Description:
    Unit tests for presentation.drop_arguments helpers and the describe /
    schema-export surfaces that hide those parameters from the model.

Usage:
    pytest tests/unit/core/tools/test_presentation.py -q
"""

from __future__ import annotations

from typing import Any, Dict

from pydantic import BaseModel, Field

from motet.core.tools.presentation import (
    apply_drop_arguments,
    apply_drop_arguments_to_schema,
    drop_arguments_from_presentation,
)
from motet.core.tools.registry import ToolRegistry
from motet.core.tools.schema_exporter import ToolSchemaExporter


def test_drop_arguments_from_presentation() -> None:
    assert drop_arguments_from_presentation(None) == ()
    assert drop_arguments_from_presentation({}) == ()
    assert drop_arguments_from_presentation({"drop_arguments": "filename"}) == (
        "filename",
    )
    assert drop_arguments_from_presentation(
        {"drop_arguments": ["filename", " filename ", "path", "filename"]}
    ) == ("filename", "path")
    assert drop_arguments_from_presentation({"drop_arguments": [1, None, ""]}) == ()


def test_apply_drop_arguments_returns_same_when_untouched() -> None:
    params = {"type": "png", "scale": "css"}
    assert apply_drop_arguments(params, ()) is params
    assert apply_drop_arguments(params, ["filename"]) is params
    stripped = apply_drop_arguments(
        {"type": "png", "filename": "cantina-co.png"},
        ["filename"],
    )
    assert stripped == {"type": "png"}
    assert apply_drop_arguments("not-a-dict", ["filename"]) == {}


def test_apply_drop_arguments_to_flat_and_mcp_schema() -> None:
    flat = {
        "type": "object",
        "properties": {
            "type": {"type": "string"},
            "filename": {"type": "string"},
        },
        "required": ["type", "filename"],
    }
    dropped = apply_drop_arguments_to_schema(flat, ["filename"])
    assert "filename" not in dropped["properties"]
    assert dropped["required"] == ["type"]
    assert apply_drop_arguments_to_schema(flat, ["missing"]) is flat

    mcp = {
        "name": "browser_take_screenshot",
        "inputSchema": {
            "type": "object",
            "properties": {
                "type": {"type": "string"},
                "filename": {"type": "string"},
            },
            "required": ["type"],
        },
    }
    mcp_dropped = apply_drop_arguments_to_schema(mcp, ["filename"])
    assert "filename" not in mcp_dropped["inputSchema"]["properties"]
    assert "filename" in mcp["inputSchema"]["properties"]


class _ShotParams(BaseModel):
    type: str = Field(default="png")
    filename: str = Field(default="")


def test_describe_and_export_hide_drop_arguments() -> None:
    registry = ToolRegistry()

    def _shot(**kwargs: Any) -> Dict[str, Any]:
        return {"ok": True}

    registry.register(
        name="mcp.playwright.browser_take_screenshot",
        description="Take a screenshot",
        func=_shot,
        tool_schema={
            "name": "browser_take_screenshot",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "type": {"type": "string"},
                    "filename": {"type": "string"},
                    "scale": {"type": "string"},
                },
                "required": ["type", "scale"],
            },
        },
        presentation={
            "observation_media": "image",
            "drop_arguments": ["filename"],
        },
        required_capabilities=["TOOL_EXECUTION"],
    )
    described = next(
        item
        for item in registry.describe()
        if item["name"] == "mcp.playwright.browser_take_screenshot"
    )
    props = described["schema"]["inputSchema"]["properties"]
    assert "filename" not in props
    assert "type" in props
    assert "scale" in props

    registry.register(
        name="core.fake_shot",
        description="Pydantic screenshot",
        func=_shot,
        tool_schema=_ShotParams,
        presentation={"drop_arguments": ["filename"]},
        required_capabilities=["TOOL_EXECUTION"],
    )
    exporter = ToolSchemaExporter(registry)
    exported = {tool.name: tool for tool in exporter.export_canonical()}
    pydantic_schema = exported["core.fake_shot"].json_schema
    assert "filename" not in pydantic_schema["properties"]
    assert "type" in pydantic_schema["properties"]
