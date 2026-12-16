"""
Motet - Tool Schema Exporter

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    Export tool registry entries as CanonicalToolSchema.
    Converts Pydantic tool schemas to JSON Schema for native function calling.
    Includes caching and semantic pre-filtering.
    ``presentation.drop_arguments`` is removed from exported properties.

    Provider JSON (OpenAI / Anthropic / Gemini) is adapter-owned. This module
    does not sanitize names or render provider wire formats.

    A parameter is shown as its tool declares it, except one marked
    ``x-imf-hide-from-llm``, which the model never sees.

    Selecting one MCP tool never adds the rest of its service; the model reaches
    same-service tools through ``core.tools_search`` and ``core.tool_call``.

    The export is cached for everyone and then fitted to the context's user:
    the MCP tools the user's own server does not list are dropped, and a tool
    it lists is shown with the parameters and description that user's view
    holds (``motet.core.mcp.user_tool_views``). A tool only the user's own
    server lists is exported when the caller names it in
    ``preselected_tools``, for that user and within ``max_tools``.

Dependencies:
    - pydantic: Data validation and JSON Schema generation
    - structlog: Structured logging
    - typing: Type hints and annotations
    - Tool registry for accessing tool definitions

Usage:
    from motet.core.tools.schema_exporter import ToolSchemaExporter

    exporter = ToolSchemaExporter(tool_registry)
    tools = exporter.export_canonical(max_tools=20)

Notes:
    - Uses Pydantic's model_json_schema() for JSON Schema generation
    - Caches canonical schemas to avoid repeated conversions
    - Filters tools by relevance score if requested
    - Every value in a tool call's arguments is the model's; the runtime fills
      none of them
    - Inside a command, tools come from the registry's scoped ``list_visible``;
      a failed scoped listing exports no registry tools, and a user whose MCP
      tool views cannot be read is offered no MCP tools (both log a warning)
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, cast
import structlog

from ..types import CanonicalToolSchema
from ..registry import RegistryProtocol
from .presentation import (
    apply_drop_arguments_to_schema,
    drop_arguments_from_presentation,
)
from .schema_normalizer import tool_parameter_schema
from motet.log_safety import content_shape

logger = structlog.get_logger(__name__)


def _schema_with_defs(result: Dict[str, Any], source: Dict[str, Any]) -> Dict[str, Any]:
    """
    Copy ``$defs`` / ``definitions`` from *source* onto *result* when present.

    Pydantic nests sub-models under ``$defs`` and references them via ``$ref``.
    Stripping defs while leaving refs makes provider schema validators fail
    (xAI: ``unresolvable $ref '#/$defs/ArtifactInput'``).
    """
    for key in ("$defs", "definitions"):
        defs = source.get(key)
        if isinstance(defs, dict) and defs:
            result[key] = defs
    return result


def _current_motet_context() -> Any:
    """The running command's MotetContext, or None outside a command (its documented RuntimeError)."""
    from motet.core.commands.decorator import get_motet_context

    try:
        return get_motet_context()
    except RuntimeError:
        return None


class ToolSchemaExporter:
    """
    Export tool registry entries as CanonicalToolSchema (ADR-0064 / ADR-0137).

    Provider JSON (OpenAI / Anthropic / Gemini) is adapter-owned. This class
    does not sanitize names or render provider wire formats.
    """
    
    def __init__(
        self,
        registry: RegistryProtocol[Any],
        function_discovery_store: Optional[Any] = None,
    ):
        """
        Initialize schema exporter.
        
        Args:
            registry: Registry-like instance implementing RegistryProtocol
            function_discovery_store: Optional FunctionDiscoveryVectorStore for semantic search (ADR-0051)
        """
        self.registry = registry
        self.function_discovery_store = function_discovery_store
        # Values are provider tool lists (List[Dict]) or canonical dumps (list of model_dump dicts)
        self._cache: Dict[str, Any] = {}
        self._cache_timestamps: Dict[str, float] = {}
        self._cache_ttl = 3600  # 1 hour default

    def export_canonical(
        self,
        *,
        max_tools: Optional[int] = None,
        filter_query: Optional[str] = None,
        preselected_tools: Optional[List[str]] = None,
        tool_audience: str = "agent",
    ) -> List[CanonicalToolSchema]:
        """
        Export tools in canonical provider-agnostic format (ADR-0064).

        This is the preferred export for adapter-based model calls. Provider adapters then map:
        - OpenAI Chat Completions: {"type":"function","function":{"name",...,"parameters"}}
        - OpenAI Responses: {"type":"function","name",...,"parameters"}
        - Anthropic: {"name","description","input_schema":...}

        Args:
            max_tools: Maximum number of tools to export
            filter_query: Optional query for relevance filtering (ADR-0051)
            preselected_tools: Optional explicit list from semantic search (ADR-0051)

        Returns:
            List[CanonicalToolSchema]
        """
        preselected_key = ",".join(sorted(preselected_tools)) if preselected_tools else None
        cache_key = f"canonical:{max_tools}:{filter_query}:{preselected_key}:{tool_audience}"

        if cache_key in self._cache:
            timestamp = self._cache_timestamps.get(cache_key, 0)
            if time.time() - timestamp < self._cache_ttl:
                cached = self._cache[cache_key]
                if isinstance(cached, list):
                    # Cache stores JSON-serializable objects; ensure we return CanonicalToolSchema objects
                    try:
                        out: List[CanonicalToolSchema] = []
                        for t in cached:
                            if isinstance(t, CanonicalToolSchema):
                                out.append(t)
                            else:
                                out.append(CanonicalToolSchema.model_validate(cast(Dict[str, Any], t)))
                        return self._offered_to_user(out, preselected_tools, max_tools)
                    except Exception:
                        # Fall through to recompute
                        pass

        internal_tools = self._get_internal_definitions(
            max_tools=max_tools,
            filter_query=filter_query,
            preselected_tools=preselected_tools,
            tool_audience=tool_audience,
        )

        exported: List[CanonicalToolSchema] = [
            CanonicalToolSchema(name=t["name"], description=t.get("description", "") or "", json_schema=t.get("parameters") or {})
            for t in internal_tools
            if isinstance(t, dict) and isinstance(t.get("name"), str)
        ]

        # Cache a list of dicts to avoid pydantic object issues in the cache store
        self._cache[cache_key] = [t.model_dump() for t in exported]
        self._cache_timestamps[cache_key] = time.time()
        return self._offered_to_user(exported, preselected_tools, max_tools)

    def _offered_to_user(self, tools: List[CanonicalToolSchema], preselected_tools: Optional[List[str]] = None,
                         max_tools: Optional[int] = None) -> List[CanonicalToolSchema]:
        """The export as the context's user is offered it (after the cache, which is shared).

        The MCP tools the user's own server does not list are dropped, and
        a tool it lists is shown with that server's parameters (the allowed
        values of that user's account) and the description the user's view
        holds for it. A tool only the user's own server lists (an added
        tool) is exported when ``preselected_tools`` names it, within
        ``max_tools``: like any MCP tool it joins a turn by name, after the
        search found it. Outside a command there is no user and nothing
        changes. When the user's views cannot be read every MCP tool is
        dropped.
        """
        from motet.core.mcp.user_tool_views import user_tool_filter_from_context

        flt = user_tool_filter_from_context(_current_motet_context())
        if not flt.filters:
            return tools
        offered = [self._as_users_server_lists(t, flt) for t in tools if flt.permits(t.name)]
        return offered + self._users_added_tools(flt, preselected_tools, max_tools, offered)

    def _as_users_server_lists(self, tool: CanonicalToolSchema, flt: Any) -> CanonicalToolSchema:
        """``tool`` with the parameters and description the user's view holds for it, shown as the registry's are."""
        update: Dict[str, Any] = {}
        listed = flt.schema_for(tool.name)
        if listed is not None:
            info = self.registry.get(tool.name)
            parameters = apply_drop_arguments_to_schema(
                self._extract_json_schema({"inputSchema": listed}),
                drop_arguments_from_presentation(getattr(info, "presentation", None)),
            )
            if parameters != tool.json_schema:
                update["json_schema"] = parameters
        description = flt.description_for(tool.name)
        if description and description != tool.description:
            update["description"] = description
        return tool.model_copy(update=update) if update else tool

    def _users_added_tools(self, flt: Any, preselected_tools: Optional[List[str]], max_tools: Optional[int],
                           exported: List[CanonicalToolSchema]) -> List[CanonicalToolSchema]:
        """The preselected tools only the user's own server lists, as that server lists them, within ``max_tools``."""
        if not preselected_tools or flt.unavailable:
            return []
        have = {t.name for t in exported}
        room = None if not max_tools else max(0, max_tools - len(exported))
        out: List[CanonicalToolSchema] = []
        for name in preselected_tools:
            if room is not None and len(out) >= room:
                break
            if name in have or self.registry.get(name) is not None:
                continue
            tool = flt.added_tool(name)
            if tool is None:
                continue
            have.add(name)
            out.append(CanonicalToolSchema(
                name=name, description=str(tool.get("description") or ""),
                json_schema=self._extract_json_schema({"inputSchema": tool.get("inputSchema") or {}})))
        return out

    def _get_internal_definitions(
        self,
        max_tools: Optional[int],
        filter_query: Optional[str],
        preselected_tools: Optional[List[str]] = None,
        tool_audience: str = "agent",
    ) -> List[Dict[str, Any]]:
        """
        Get tools in internal standard format with relevance ranking.
        
        ADR-0051: Supports semantic search via FunctionDiscoveryVectorStore and
        preselected tools from semantic search.
        """
        tools = []
        
        # Get all tool names from registry
        listed = None
        # Inside a command, list only the tools visible to its scope. Outside
        # one (no context) the whole registry is listed. A failed scoped
        # listing exports no registry tools: it never falls back to the
        # unscoped list.
        from ..registry import ScopeFilter

        motet = _current_motet_context()
        if motet is not None and callable(getattr(self.registry, "list_visible", None)):
            try:
                listed = self.registry.list_visible(
                    ScopeFilter(
                        tenant_id=getattr(motet, "tenant_id", "") or "*",
                        project_id=getattr(motet, "project_id", "") or "*",
                        role="*",
                        principal_id=getattr(motet, "principal_id", "") or "*",
                    )
                )
            except Exception as e:
                logger.warning(
                    "schema_export_scoped_listing_failed",
                    tenant_id=getattr(motet, "tenant_id", None),
                    project_id=getattr(motet, "project_id", None),
                    principal_id=getattr(motet, "principal_id", None),
                    error=str(e),
                    error_type=type(e).__name__,
                    note="no registry tools exported (not the unscoped list)",
                    exc_info=True,
                )
                listed = {}

        if listed is None:
            listed = self.registry.list_items()

        if isinstance(listed, dict):
            tool_names = list(listed.keys())
        else:
            try:
                tool_names = list(listed or [])
            except Exception:
                tool_names = []
        
        # Use preselected tools if provided (from semantic search)
        if preselected_tools:
            # Filter to only tools that exist in registry
            available_tools = [name for name in preselected_tools if name in tool_names]
            missing_tools = [name for name in preselected_tools if name not in tool_names]
            if missing_tools:
                logger.warning(
                    "schema_export_preselected_tools_not_in_registry",
                    missing_tools=missing_tools,
                    note="These tools were preselected but are not registered. Workers may need to be restarted."
                )
            tool_names = available_tools
            # Apply max_tools limit
            if max_tools:
                tool_names = tool_names[:max_tools]
        elif filter_query:
            # ADR-0075 hard cutover: semantic discovery is required for filtered export.
            if not self.function_discovery_store:
                logger.warning(
                    "schema_export_semantic_search_unavailable",
                    query=content_shape(filter_query),
                    note="No function discovery store configured; returning no filtered tools",
                )
                tool_names = []
            else:
                semantic_results = self.function_discovery_store.search_functions(
                    query=filter_query,
                    top_k=max_tools or 20,
                    search_types=["tool"],
                )
                tool_names = [
                    result["name"] for result in semantic_results
                    if result["type"] == "tool" and result["name"] in tool_names
                ]
                logger.info(
                    "schema_export_semantic_search",
                    query=content_shape(filter_query),
                    semantic_results=len(semantic_results),
                    tool_results=len(tool_names)
                )
        elif max_tools:
            # No query provided - use priority and limit
            tool_names = self._rank_tools_by_priority(tool_names)[:max_tools]
        
        # No MCP service grouping (ADR-0074 Rule 11): selecting one tool of a service
        # does not pull in the rest. Same-service follow-ons are found through
        # tools_search -> tool_call, and a whole service would crowd workflow schemas
        # out of the max_tools budget (ADR-0074 Rule 12).

        for tool_name in tool_names:
            tool_info = self.registry.get(tool_name)
            if not tool_info:
                continue
            if tool_audience == "agent" and not bool(getattr(tool_info, "expose_to_agents", True)):
                continue
            if tool_audience == "prep_planner" and getattr(tool_info, "prep_manifest", None) is None:
                continue
            
            parameters_schema = apply_drop_arguments_to_schema(
                self._extract_json_schema(tool_info.tool_schema),
                drop_arguments_from_presentation(
                    getattr(tool_info, "presentation", None)
                ),
            )
            
            tools.append({
                "name": tool_name,
                "description": tool_info.description,
                "parameters": parameters_schema
            })
        
        return tools
    
    def _extract_json_schema(self, schema_or_model: Optional[Any]) -> Dict[str, Any]:
        """
        The JSON Schema the model sees for a tool's parameters.

        Takes a Pydantic model (a built-in tool) or a JSON Schema dict (an MCP
        tool's ``inputSchema`` or a bundle tool's schema). A property marked
        ``x-imf-hide-from-llm`` is left out, and so is its ``required`` entry;
        every other property is shown as the tool declares it.
        """
        empty: Dict[str, Any] = {"type": "object", "properties": {}, "required": []}
        if not schema_or_model:
            return empty
        if not isinstance(schema_or_model, dict) and not hasattr(schema_or_model, "model_json_schema"):
            logger.warning("schema_extraction_no_method", model=getattr(schema_or_model, "__name__", None))
            return empty
        try:
            schema = tool_parameter_schema(schema_or_model)
        except Exception as e:
            logger.error(
                "schema_extraction_failed",
                model=getattr(schema_or_model, "__name__", type(schema_or_model).__name__),
                error=str(e),
                exc_info=True,
            )
            return empty

        properties = {
            name: prop
            for name, prop in (schema.get("properties") or {}).items()
            if not (isinstance(prop, dict) and prop.get("x-imf-hide-from-llm"))
        }
        required = [name for name in (schema.get("required") or []) if name in properties]
        # Keep $defs/definitions so nested $ref targets stay resolvable
        # (xAI/OpenAI Responses reject unresolvable refs).
        return _schema_with_defs(
            {"type": schema.get("type", "object"), "properties": properties, "required": required},
            schema,
        )

    def _rank_tools_by_priority(self, tool_names: List[str]) -> List[str]:
        """
        Rank tools by priority (lower priority number = higher precedence).
        
        Args:
            tool_names: List of tool names to rank
            
        Returns:
            List of tool names sorted by priority
        """
        tools_with_priority = []
        
        for tool_name in tool_names:
            tool_info = self.registry.get(tool_name)
            if not tool_info:
                continue
            
            # Use priority value (default to 10 if not set)
            priority = tool_info.priority if tool_info.priority else 10
            tools_with_priority.append((tool_name, priority))
        
        # Sort by priority (ascending - lower is better)
        tools_with_priority.sort(key=lambda x: x[1])
        
        return [name for name, priority in tools_with_priority]

    def clear_cache(self) -> None:
        """Clear the schema cache."""
        self._cache.clear()
        self._cache_timestamps.clear()
        logger.info("schema_cache_cleared")
