"""
Motet - Tool Schema Exporter Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    Unit tests for ToolSchemaExporter: canonical schema export, caching,
    and JSON Schema extraction from Pydantic parameter models (including
    nested models emitted under $defs).

Dependencies:
    - pytest: test framework
    - pydantic: parameter models the exporter reads
    - motet.core.tools.schema_exporter: ToolSchemaExporter under test

Usage:
    pytest tests/unit/test_schema_exporter.py -q

Notes:
    - The exporter emits canonical tool names only; provider adapters own
      wire-format rendering.
"""

import pytest
from pydantic import BaseModel, Field
from typing import List, Optional
from unittest.mock import Mock

from motet.core.tools.schema_exporter import ToolSchemaExporter
from motet.core.tools.registry import RegisteredTool
from motet.core.types import CanonicalToolSchema


class MockToolParams(BaseModel):
    """Mock Pydantic model for tool parameters."""
    location: str = Field(description="Location name")
    unit: Optional[str] = Field(default="fahrenheit", description="Temperature unit")


class NestedItem(BaseModel):
    """Nested model that Pydantic emits under $defs."""
    artifact_id: str = Field(description="Artifact id")
    path: Optional[str] = Field(default=None, description="Path")


class NestedToolParams(BaseModel):
    """Params with a nested list — triggers $ref + $defs in model_json_schema()."""
    command: str = Field(description="Command")
    input_artifacts: List[NestedItem] = Field(
        default_factory=list,
        description="Nested inputs",
    )


class TestToolSchemaExporter:
    """Test suite for ToolSchemaExporter."""

    @pytest.fixture
    def mock_registry(self):
        """Create mock tool registry."""
        registry = Mock()

        def mock_tool_func(params):
            return {"result": "success"}

        mock_tool = RegisteredTool(
            name="get_weather",
            description="Get weather for a location",
            func=mock_tool_func,
            schema=MockToolParams,
            triggers=["weather:"],
            category="external"
        )

        registry.list_items.return_value = {"get_weather": mock_tool}
        registry.get.return_value = mock_tool

        return registry

    @pytest.fixture
    def exporter(self, mock_registry):
        """Create ToolSchemaExporter instance."""
        return ToolSchemaExporter(mock_registry)

    def test_export_canonical(self, exporter):
        """Export is CanonicalToolSchema only (ADR-0137)."""
        tools = exporter.export_canonical()

        assert len(tools) == 1
        assert isinstance(tools[0], CanonicalToolSchema)
        assert tools[0].name == "get_weather"
        assert tools[0].description == "Get weather for a location"
        assert tools[0].json_schema["type"] == "object"
        assert "location" in tools[0].json_schema["properties"]
        assert "unit" in tools[0].json_schema["properties"]

    def test_export_with_max_tools(self, mock_registry):
        """Test limiting number of tools exported."""
        mock_registry.list_items.return_value = {"tool1": object(), "tool2": object(), "tool3": object()}

        def mock_get(name):
            def mock_func(params):
                return {}
            return RegisteredTool(
                name=name,
                description=f"Description for {name}",
                func=mock_func,
                schema=None
            )

        mock_registry.get.side_effect = mock_get

        exporter = ToolSchemaExporter(mock_registry)
        tools = exporter.export_canonical(max_tools=2)

        assert len(tools) == 2

    def test_failed_scoped_listing_exports_no_tools(self, mock_registry, monkeypatch):
        """Inside a command a failed scoped listing never falls back to the unscoped registry list."""
        from types import SimpleNamespace

        from motet.core.commands import decorator

        monkeypatch.setattr(decorator, "get_motet_context", lambda: SimpleNamespace(
            tenant_id="acme", project_id="p1", principal_id="u1"))
        mock_registry.list_visible.side_effect = ConnectionError("scope index unreadable")

        tools = ToolSchemaExporter(mock_registry).export_canonical()

        assert tools == []
        mock_registry.list_items.assert_not_called()

    def test_export_caching(self, exporter):
        """Test schema export caching."""
        tools1 = exporter.export_canonical()
        tools2 = exporter.export_canonical()

        assert tools1 == tools2
        assert exporter.registry.list_items.call_count == 1

    def test_cache_clear(self, exporter):
        """Test clearing the cache."""
        exporter.export_canonical()
        exporter.clear_cache()
        exporter.export_canonical()

        assert exporter.registry.list_items.call_count == 2

    def test_cache_ttl(self, exporter):
        """Test cache TTL."""
        import time

        exporter._cache_ttl = 1
        exporter.export_canonical()
        time.sleep(1.1)
        exporter.export_canonical()

        assert exporter.registry.list_items.call_count == 2

    def test_extract_json_schema_with_pydantic_model(self, exporter):
        """Test JSON Schema extraction from Pydantic model."""
        schema = exporter._extract_json_schema(MockToolParams)

        assert schema["type"] == "object"
        assert "properties" in schema
        assert "location" in schema["properties"]
        assert "unit" in schema["properties"]

    def test_extract_json_schema_preserves_defs_for_nested_models(self, exporter):
        """Nested Pydantic models must keep $defs so $ref targets resolve (xAI)."""
        schema = exporter._extract_json_schema(NestedToolParams)

        items = schema["properties"]["input_artifacts"]["items"]
        assert items.get("$ref") == "#/$defs/NestedItem"
        assert "$defs" in schema
        assert "NestedItem" in schema["$defs"]
        assert "artifact_id" in schema["$defs"]["NestedItem"]["properties"]

    def test_extract_json_schema_with_none(self, exporter):
        """Test JSON Schema extraction with no model."""
        schema = exporter._extract_json_schema(None)

        assert schema["type"] == "object"
        assert schema["properties"] == {}
        assert schema["required"] == []
