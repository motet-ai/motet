"""
Motet - Tool Schema Normalizer

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    The one reader of a registered tool's parameter schema. A tool's
    ``tool_schema`` is either a Pydantic model class (native and bundle
    tools) or a dict (MCP tools register the tool as MCP spells it, with the
    parameters under ``inputSchema``; a few callers register a flat JSON
    Schema). ``tool_parameter_schema`` turns either form into the
    parameters' JSON Schema; ``ToolSchemaNormalizer`` builds the parameter
    names and the normalized ``type`` / ``properties`` / ``required`` shape
    on top of it.

Dependencies:
    - pydantic: model classes turned into JSON Schema
    - structlog: Structured logging

Usage:
    from motet.core.tools.schema_normalizer import (
        ToolSchemaNormalizer, tool_parameter_schema,
    )

    params = tool_parameter_schema(tool_info.tool_schema)
    param_names = ToolSchemaNormalizer.get_parameter_names(tool_info)
    schema = ToolSchemaNormalizer.get_full_schema(tool_info)

Notes:
    - ``RegisteredTool.json_schema`` (the descriptor ``motet.tools`` reports),
      the LLM schema exporter and discovery indexing all
      read schemas through ``tool_parameter_schema``.
    - Parameter names of a Pydantic tool are its field names (not aliases):
      the names its function is called with.
    - Stateless static methods; safe from any thread.
"""

from __future__ import annotations

from typing import Any, Dict, Set

import structlog
from pydantic import BaseModel

logger = structlog.get_logger(__name__)


def tool_parameter_schema(tool_schema: Any) -> Dict[str, Any]:
    """
    A tool's parameters as JSON Schema; empty when it declares none.

    A dict with ``inputSchema`` is an MCP tool and yields that inner schema;
    any other dict is the schema itself. A Pydantic model class yields
    ``model_json_schema()`` (errors propagate to the caller). The result is a
    shallow copy the caller may change.
    """
    if isinstance(tool_schema, dict):
        inner = tool_schema.get("inputSchema")
        return dict(inner) if isinstance(inner, dict) else dict(tool_schema)
    if isinstance(tool_schema, type) and issubclass(tool_schema, BaseModel):
        return tool_schema.model_json_schema()
    return {}


class ToolSchemaNormalizer:
    """Parameter names and a normalized JSON Schema for any registered tool."""

    @staticmethod
    def get_parameter_names(tool_info: Any) -> Set[str]:
        """
        Parameter names the tool accepts; empty for a tool with no schema.

        Example:
            tool_info = registry.get("gmail_send")
            params = ToolSchemaNormalizer.get_parameter_names(tool_info)
            # params = {"to", "subject", "body", "user_google_email"}
        """
        schema = getattr(tool_info, "tool_schema", None)
        if isinstance(schema, type) and issubclass(schema, BaseModel):
            return set(schema.model_fields.keys())
        if isinstance(schema, dict):
            properties = tool_parameter_schema(schema).get("properties")
            return set(properties.keys()) if isinstance(properties, dict) else set()
        if schema is not None:
            logger.warning(
                "schema_normalizer_unknown_format",
                tool=getattr(tool_info, "name", None),
                schema_type=type(schema).__name__,
            )
        return set()

    @staticmethod
    def get_full_schema(tool_info: Any) -> Dict[str, Any]:
        """
        Normalized JSON Schema: ``type``, ``properties``, ``required``, and
        ``$defs`` / ``definitions`` when the schema has them.

        Example:
            schema = ToolSchemaNormalizer.get_full_schema(tool_info)
            # {"type": "object", "properties": {"to": {...}}, "required": ["to"]}
        """
        try:
            json_schema = tool_parameter_schema(getattr(tool_info, "tool_schema", None))
        except Exception as e:
            logger.error(
                "schema_normalizer_schema_failed",
                tool=getattr(tool_info, "name", None),
                error=str(e),
                exc_info=True,
            )
            json_schema = {}
        out: Dict[str, Any] = {
            "type": json_schema.get("type", "object"),
            "properties": json_schema.get("properties", {}),
            "required": json_schema.get("required", []),
        }
        for key in ("$defs", "definitions"):
            defs = json_schema.get(key)
            if isinstance(defs, dict) and defs:
                out[key] = defs
        return out


__all__ = ["ToolSchemaNormalizer", "tool_parameter_schema"]
