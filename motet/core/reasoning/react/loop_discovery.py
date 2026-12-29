"""
Motet - Agentic Loop Discovery Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    Discovery and shortlist helpers for the agentic loop (issue #147).
    Context-query enrichment, discovery filters, keyword pin tables
    for intent-critical core tools, sticky shortlist schema merge, and the
    bundle catalog's skill-id-to-bundle mapping used before tool execution.
    ``offer_saved_result_reader`` offers ``core.artifact_read`` to a turn
    whose history holds a tool result with a saved copy.
    Memory has no phrase pins: background extraction stores and forgets
    facts in any language, and the turn's memory prompt section
    (``motet.core.memory.prompt``) says how to reach core.conversation_search.
    With ``memory_tools_starting`` (``MOTET_MEMORY_TOOLS_STARTING``) store and
    recall are in every turn's tools.

Dependencies:
    - structlog: Structured logging for distributed tracing
    - tool_shortlist: merge_sticky_tool_names for frozen meta-bag membership
    - ToolSchemaExporter / WorkflowRegistry: resolve schemas by name
    - AgenticLoopData: skill_refs for the bundle catalog's bundle_id mapping
    - Message: conversation history typing for context-query enrichment

Usage:
    from motet.core.reasoning.react.loop_discovery import (
        merge_sticky_tool_schemas,
        _keyword_pinned_tool_names,
        _apply_discovery_filters,
    )

    schemas = merge_sticky_tool_schemas(
        sticky_names=["core.help"],
        motet=motet,
        max_tools=10,
        query="remind me tomorrow",
    )

Notes:
    - This module is the home of these symbols: import and patch them here.
      agentic_loop imports only the few it calls, so patching via agentic_loop
      is not a supported path.
    - Naming: helpers crossing a module boundary are public; keyword-pin tables
      and single-module helpers keep the leading underscore. A leading underscore
      on a cross-module name makes Pyright report the definition as unaccessed
      and the importer as reportPrivateUsage.
    - ``tool_schema_name`` is imported from ``motet.core.types``, next to the
      ``CanonicalToolSchema`` it reads. ``types.py`` is the home because it is a
      stdlib-only leaf; putting the helper in orchestration would point
      ``reasoning`` at ``orchestration``.
    - Keyword pin phrases stay specific enough to avoid pinning on everyday
      language; pins are the only non-permanent names admitted into the frozen
      meta bag.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import structlog

from ...orchestration.context.prompt_fit import CLEARED_KEY
from ...types import RUN_STEP_KEY, TOOL_ARTIFACT_KEY, Message, is_from_agent, tool_schema_name
from .agentic_loop_data import AgenticLoopData

logger = structlog.get_logger(__name__)


def build_context_query(
    query: str,
    conversation_history: Optional[List[Message]],
    *,
    short_word_threshold: int = 4,
    context_chars: int = 300,
) -> str:
    """
    Enrich a short/affirmative query (e.g. "yes", "ok", "go ahead") with context from
    recent conversation history so that the embedding search has meaningful signal.

    When the user's reply is a brief confirmation, the prior user intent and assistant plan
    carry far more semantic content than the current message. This prevents the embedding
    store from returning random high-popularity tools instead of the one the model just
    announced it would use.

    Strategy:
    - If query has `short_word_threshold` or more words, return it unchanged.
    - Otherwise walk conversation history in reverse to collect:
        1. The most recent prior user message (original intent).
        2. The most recent assistant message content (planned action / tool announcement).
    - Blend: "{prior_user_intent} | {assistant_plan} | {query}"

    Only non-empty parts are included; the current query is always kept.
    """
    if not conversation_history or len(query.split()) >= short_word_threshold:
        return query

    prior_user: str = ""
    assistant_plan: str = ""
    current_user_seen = False

    for msg in reversed(conversation_history):
        role = getattr(msg, "role", None) if not isinstance(msg, dict) else msg.get("role")
        content = getattr(msg, "content", "") if not isinstance(msg, dict) else msg.get("content", "")
        content = str(content or "").strip()

        if role == "user" and is_from_agent(msg):
            continue  # a sub-agent's result or a parent agent's message says nothing of what the person asked
        if role == "user":
            if not current_user_seen:
                # Skip the current user message (same text as query, already included).
                current_user_seen = True
                continue
            prior_user = content[:context_chars]
            break
        elif role == "assistant" and not assistant_plan:
            assistant_plan = content[:context_chars]

    parts = [p for p in [prior_user, assistant_plan, query] if p]
    return " | ".join(parts) if len(parts) > 1 else query


def normalize_catalog_parameters(
    unique_tool_calls: List[Dict[str, Any]],
    data: AgenticLoopData,
) -> None:
    """
    Map a skill id the model passed as ``motet_admin.get_bundle_catalog``'s
    ``bundle_id`` to its bundle: through the turn's skill_refs when listed,
    else the text before the first dot of a ``bundle.skill`` id.
    """
    skill_to_bundle: Dict[str, str] = {}
    for ref in list(data.skill_refs or []):
        skill_id = str(getattr(ref, "skill_id", "") or "").strip()
        bundle_id = str(getattr(ref, "bundle_id", "") or "").strip()
        if skill_id and bundle_id:
            skill_to_bundle[skill_id] = bundle_id

    for tool_call in unique_tool_calls:
        params = tool_call.get("parameters")
        if str(tool_call.get("tool_name") or "") != "motet_admin.get_bundle_catalog" or not isinstance(params, dict):
            continue
        raw = params.get("bundle_id")
        candidate = raw.strip() if isinstance(raw, str) else ""
        if not candidate:
            continue
        mapped = skill_to_bundle.get(candidate)
        if mapped is None and "." in candidate:
            mapped = candidate.split(".", 1)[0].strip() or None
        params["bundle_id"] = mapped or candidate


def _apply_discovery_filters(
    schemas: List[Any],
    tool_filter_metadata: Dict[str, Any],
    motet: Any,
) -> List[Any]:
    """
    ADR-0093: Apply exclude/prefix/category filters and add required tools/workflows.
    """
    from ...tools.schema_exporter import ToolSchemaExporter
    from ...workflow import WorkflowRegistry

    tool_registry = getattr(motet, "tools", None)
    all_tools = (tool_registry.list_items() or {}) if tool_registry else {}

    result: List[Any] = list(schemas)
    name_set = {tool_schema_name(s) for s in result}

    exclude_tools = list(tool_filter_metadata.get("exclude_tools") or [])
    exclude_workflows = tool_filter_metadata.get("exclude_workflows")
    no_workflows = bool(tool_filter_metadata.get("no_workflows"))
    prefix_list = list(tool_filter_metadata.get("prefix") or [])
    category_list = list(tool_filter_metadata.get("category") or [])
    required_tools = list(tool_filter_metadata.get("required_tools") or [])
    required_workflows = list(tool_filter_metadata.get("required_workflows") or [])

    exclude_set: set = set(exclude_tools)
    if no_workflows:
        exclude_set.update(n for n in name_set if n.startswith("workflow_"))
    for wf_id in exclude_workflows or []:
        exclude_set.add(f"workflow_{wf_id}")

    result = [s for s in result if tool_schema_name(s) not in exclude_set]
    name_set = {tool_schema_name(s) for s in result}

    if prefix_list:
        result = [s for s in result if any(tool_schema_name(s).startswith(p) for p in prefix_list)]
        name_set = {tool_schema_name(s) for s in result}

    if category_list:
        cats = set(category_list)
        filtered: List[Any] = []
        for s in result:
            n = tool_schema_name(s)
            if n.startswith("workflow_"):
                filtered.append(s)
            elif n in all_tools:
                t = all_tools.get(n)
                if t and getattr(t, "category", "general") in cats:
                    filtered.append(s)
        result = filtered
        name_set = {tool_schema_name(s) for s in result}

    for n in required_tools:
        if n not in name_set and tool_registry:
            schema_exporter = ToolSchemaExporter(
                registry=tool_registry,
                function_discovery_store=getattr(motet, "function_discovery_store", None),
            )
            extra = schema_exporter.export_canonical(preselected_tools=[n], max_tools=1)
            if extra:
                result.append(extra[0])
                name_set.add(n)

    for wf_id in required_workflows:
        wf_name = f"workflow_{wf_id}"
        if wf_name not in name_set:
            all_wf = WorkflowRegistry.export_canonical_schemas() or []
            for s in all_wf:
                if getattr(s, "name", "") == wf_name:
                    result.append(s)
                    name_set.add(wf_name)
                    break

    return result


def ensure_tool_filter_required_tools(
    metadata: Optional[Dict[str, Any]],
    tool_names: List[str],
) -> Dict[str, Any]:
    out = dict(metadata or {})
    required = list(out.get("required_tools") or [])
    for name in tool_names:
        if name not in required:
            required.append(name)
    out["required_tools"] = required
    return out


# Keyword force-include tables for intent-critical core tools (issue #131 / scheduling).
# Keep phrases specific enough to avoid pinning on unrelated everyday language.
_OAUTH_PIN_KEYWORDS = (
    "login",
    "logout",
    "sign in",
    "sign out",
    "connect",
    "disconnect",
    "authenticate",
    "authorize",
    "oauth",
    "lockbox",
    "token",
    "credential",
)
_OAUTH_PIN_TOOLS = ("core.lockbox_ask", "core.lockbox_remove", "core.lockbox_list")

_EXEC_PIN_KEYWORDS = (
    "run ",
    "execute ",
    "python ",
    "python3 ",
    "script",
    "shell command",
    "bash ",
    "sh ",
    "terminal",
)
# The conversation workspace's shell arrives with its file tools, its process tool and its preview tool.
_EXEC_PIN_TOOLS = ("core.code_shell", "core.code_file_read", "core.code_file_write", "core.code_file_edit",
                   "core.code_process", "core.code_preview", "core.device_shell")

_NEW_CHAT_PIN_KEYWORDS = (
    "new chat",
    "new conversation",
    "new thread",
    "separate chat",
    "separate conversation",
    "another chat",
    "another conversation",
)
_NEW_CHAT_PIN_TOOLS = ("core.start_conversation",)

_ASK_PIN_KEYWORDS = (
    "sub-agent",
    "subagent",
    "other chat",
    "other conversation",
    "that chat",
    "that conversation",
    "ask the chat",
    "ask my chat",
)
#: Also offered whenever the person mentions a conversation (``with_ask_tool``).
_ASK_PIN_TOOLS = ("core.ask_agent",)

_TEMPORAL_PIN_KEYWORDS = (
    "current time",
    "what time",
    "wall clock",
    "timezone",
    "time zone",
    "utc",
    "iso 8601",
    "iso8601",
    "datetime",
    "date and time",
    "what day",
    "what date",
    "today's date",
    "todays date",
    "schedule",
    "scheduled",
    "scheduling",
    "cron",
    "timer",
    "delay",
    "delayed",
    "remind",
    "reminder",
    "in a minute",
    "in an hour",
    "seconds from",
    "minutes from",
    "hours from",
    "later today",
    "tomorrow",
)
_TEMPORAL_PIN_TOOLS = (
    "core.current_time",
    "core.schedule_command",
    "core.scheduled_commands_list",
    "core.manage_schedule",
)


# Memory tools in every turn's tools when ``memory_tools_starting`` is on.
_MEMORY_STARTING_TOOLS = ("core.memory_store", "core.memory_recall")


def _memory_tools_starting(motet: Any) -> bool:
    """``memory_tools_starting``: the turn's metadata (the API stamps it), the stack's Config, or the env."""
    metadata = getattr(motet, "metadata", None)
    if isinstance(metadata, dict) and isinstance(metadata.get("memory_tools_starting"), bool):
        return bool(metadata["memory_tools_starting"])
    cfg = getattr(getattr(motet, "stack", None), "config", None)
    value = getattr(cfg, "memory_tools_starting", None)
    if isinstance(value, bool):
        return value
    from motet.core.utils.env import env_flag

    return env_flag("MOTET_MEMORY_TOOLS_STARTING", False)


#: The largest group one keyword intent pins. An agent's ``max_tools`` at or above the permanent shortlist
#: members plus this keeps a pinned group whole for the rest of the conversation.
LARGEST_PIN_GROUP = max(len(_OAUTH_PIN_TOOLS), len(_EXEC_PIN_TOOLS), len(_TEMPORAL_PIN_TOOLS),
                        len(_MEMORY_STARTING_TOOLS))


def _keyword_pinned_tool_names(query: str) -> List[str]:
    """
    Tool names force-included for the query's keyword intent.
    Used by the sticky-shortlist merge: pins are the only non-permanent names
    allowed to enter the frozen meta bag.

    Memory has no phrase pins: background extraction stores and forgets, and
    the turn's memory prompt section says how to reach core.conversation_search.
    """
    query_lower = (query or "").lower()
    pinned: List[str] = []
    if any(kw in query_lower for kw in _OAUTH_PIN_KEYWORDS):
        pinned.extend(_OAUTH_PIN_TOOLS)
    if any(kw in query_lower for kw in _EXEC_PIN_KEYWORDS):
        pinned.extend(_EXEC_PIN_TOOLS)
    if any(kw in query_lower for kw in _TEMPORAL_PIN_KEYWORDS):
        pinned.extend(_TEMPORAL_PIN_TOOLS)
    if any(kw in query_lower for kw in _NEW_CHAT_PIN_KEYWORDS):
        pinned.extend(_NEW_CHAT_PIN_TOOLS)
    if any(kw in query_lower for kw in _ASK_PIN_KEYWORDS):
        pinned.extend(_ASK_PIN_TOOLS)
    return pinned


def _resolve_tool_schemas_by_name(names: List[str], motet: Any) -> Dict[str, Any]:
    """
    Resolve canonical schemas for tool/workflow names outside this turn's fresh
    discovery results (i.e. sticky shortlist carry-overs). Names that no longer
    resolve (deregistered tools, removed workflows) are silently dropped, which
    is the natural eviction path for stale shortlist entries.
    """
    from ...tools.schema_exporter import ToolSchemaExporter
    from ...workflow import WorkflowRegistry

    resolved: Dict[str, Any] = {}
    if not names:
        return resolved

    workflow_names = {n for n in names if n.startswith("workflow_")}
    if workflow_names:
        for s in WorkflowRegistry.export_canonical_schemas() or []:
            s_name = tool_schema_name(s)
            if s_name in workflow_names:
                resolved[s_name] = s

    tool_names = [n for n in names if n not in workflow_names]
    if tool_names and motet.tools:
        exporter = ToolSchemaExporter(
            registry=motet.tools,
            function_discovery_store=getattr(motet, "function_discovery_store", None),
        )
        for name in tool_names:
            try:
                for s in exporter.export_canonical(preselected_tools=[name], max_tools=1) or []:
                    if tool_schema_name(s) == name:
                        resolved[name] = s
            except Exception as e:  # the turn goes on without this tool's schema
                logger.warning("agentic_loop_sticky_schema_resolve_failed", tool=name, error_type=type(e).__name__,
                               error=str(e))
    return resolved


def with_ask_tool(
    tool_schemas: List[Any], motet: Any, tool_filter_metadata: Optional[Dict[str, Any]] = None,
) -> List[Any]:
    """``tool_schemas`` with ``core.ask_agent``, for a turn in which the person mentioned a conversation: a mention
    that joins a running turn finds its tools already chosen."""
    if any(tool_schema_name(s) in _ASK_PIN_TOOLS for s in tool_schemas):
        return tool_schemas
    added = list(_resolve_tool_schemas_by_name(list(_ASK_PIN_TOOLS), motet).values())
    if tool_filter_metadata:
        # The filter also adds the tools it always keeps, which the list already holds.
        added = [s for s in _apply_discovery_filters(added, tool_filter_metadata, motet)
                 if tool_schema_name(s) in _ASK_PIN_TOOLS]
    return [*tool_schemas, *added]


#: Reads a stored tool result back.
SAVED_RESULT_READ_TOOL = "core.artifact_read"


def offer_saved_result_reader(data: AgenticLoopData, motet: Any) -> None:
    """Offer ``core.artifact_read`` when the history holds a shortened tool result that has a saved copy.

    The history names that tool beside a result it holds only a preview or a
    note of. A sub-agent's whole results do not add it, so its tool list, and
    with it the provider's cached prefix, stays as it was.
    It joins the tools a discovery agent is given and a fixed tool list (a
    sub-agent's declared tools), but not an empty list, and not an agent
    whose ToolFilter excludes it.
    """
    if not any(msg.role == "tool" and (msg.metadata or {}).get(TOOL_ARTIFACT_KEY)
               and ((msg.metadata or {}).get(CLEARED_KEY) or not (msg.metadata or {}).get(RUN_STEP_KEY))
               for msg in data.conversation_history or []):
        return
    if SAVED_RESULT_READ_TOOL in ((data.tool_filter_metadata or {}).get("exclude_tools") or []):
        return
    if data.tools is None:
        data.tool_filter_metadata = ensure_tool_filter_required_tools(data.tool_filter_metadata,
                                                                      [SAVED_RESULT_READ_TOOL])
    elif data.tools and SAVED_RESULT_READ_TOOL not in {tool_schema_name(t) for t in data.tools}:
        data.tools = [*data.tools, *_resolve_tool_schemas_by_name([SAVED_RESULT_READ_TOOL], motet).values()]


def merge_sticky_tool_schemas(
    sticky_names: List[str],
    motet: Any,
    max_tools: int,
    tool_filter_metadata: Optional[Dict[str, Any]] = None,
    query: str = "",
) -> List[Any]:
    """
    Build the frozen meta-disclosure shortlist for this turn.

    Membership is sticky + always-sticky meta tools + keyword pins (see
    merge_sticky_tool_names). Schemas are resolved from the registry so
    deregistered sticky entries drop out. ADR-0093 filters / required_tools
    are applied afterward.
    """
    from .tool_shortlist import merge_sticky_tool_names

    pinned = _keyword_pinned_tool_names(query)
    if _memory_tools_starting(motet):
        pinned = [*pinned, *(n for n in _MEMORY_STARTING_TOOLS if n not in pinned)]
    final_names = merge_sticky_tool_names(
        sticky_names,
        max_tools,
        pinned_names=pinned,
    )
    resolved = _resolve_tool_schemas_by_name(final_names, motet)

    merged: List[Any] = []
    for name in final_names:
        schema = resolved.get(name)
        if schema is not None:
            merged.append(schema)

    if tool_filter_metadata:
        merged = _apply_discovery_filters(merged, tool_filter_metadata, motet)
    from motet.core.devices.presence import drop_unoffered_for

    # Device tools only when the person has a connected device that offers them.
    merged = drop_unoffered_for(motet, merged, name_of=tool_schema_name)

    logger.debug(
        "agentic_loop_sticky_shortlist_merged",
        sticky_count=len(sticky_names),
        merged_count=len(merged),
        carried_over=len(resolved),
        dropped_unresolvable=len(final_names) - len(resolved),
    )
    return merged
